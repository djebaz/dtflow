"""Native LoRA refinement handoffs. Queue creation is paused; this module never dispatches."""

import asyncio
from contextlib import closing
from dataclasses import asdict, replace
import hashlib
import json
import random
import sqlite3

from dtflow.persistence.queues import QueueError, read_queues
from dtflow.persistence.settings import load_dtplus_concurrency
from dtflow.services.queue_session import REFINEMENT_ORIGIN, create_queue

from . import matching as rules
from . import refinement as refine
from .refinement_requests import validated_config

TABLE = "native_refinement_handoffs"
MODES = {"refine", "grid", "boundary"}
PENDING = "refinement_threshold_pending"


def _table(db, table):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE name=? AND type='table'", (table,)).fetchone()


def _key(value):
    return hashlib.sha256(rules.canonical(value).encode()).hexdigest()[:32]


def _config_name(pair, position):
    return f"{refine.PREFIX}{pair}-{position + 1}.json"


def _plan_data(offer, ready, records):
    graded = refine.evidence(records)
    slots = [{"weight": weight, "output": ready.get(weight)} for weight in offer["weights"]]
    random.SystemRandom().shuffle(slots)
    return {
        "pair": offer["pair"],
        "anchor": offer["anchor"],
        "reason": offer["reason"],
        "ready": True,
        "zero_control": True,
        "fixed_anchors": True,
        "variants": slots,
        "grade_slots": {
            criterion: [
                i
                for i, slot in enumerate(slots)
                if (slot["weight"] > 0 or criterion == "prompt")
                and refine.status(graded, criterion, slot["weight"]) == "untested"
            ]
            for criterion in refine.criteria
        },
    }


class RefinementQueues:
    def __init__(self, review):
        self.review = review
        self.state = review.state
        self.path = review.path

    def _db(self, *, write=False):
        return rules.review_connection(self.path, read_only=not write)

    def _attempts(self):
        path = self.state / "attempts.sqlite3"
        if path.resolve() != path or not path.is_file():
            raise ValueError("The original attempts database is unavailable.")
        return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)

    def _descriptor(self, context):
        for anchor, descriptor in self.review._contexts():
            if descriptor[-1] == context:
                return anchor, descriptor
        raise ValueError("This controlled context is no longer available in the active LoRA scope.")

    def _handoffs(self, db, context=None):
        if not _table(db, TABLE):
            return []
        rows = db.execute(
            f"SELECT data FROM {TABLE} WHERE session=? AND (? IS NULL OR context=?) ORDER BY rowid",
            (self.review.session, context, context),
        )
        return [json.loads(data) for (data,) in rows]

    @staticmethod
    def _init(db):
        db.execute(
            f"CREATE TABLE IF NOT EXISTS {TABLE} ("
            "session TEXT NOT NULL, context TEXT NOT NULL, pair TEXT NOT NULL, data TEXT NOT NULL,"
            " PRIMARY KEY(session, context, pair))"
        )

    def _write(self, db, record):
        self._init(db)
        db.execute(
            f"INSERT INTO {TABLE} VALUES (?, ?, ?, ?) ON CONFLICT(session, context, pair) DO UPDATE SET data=excluded.data",
            (self.review.session, record["context"], record["pair"], rules.canonical(record)),
        )

    def _queue(self, queue_id):
        if not queue_id:
            return None
        try:
            return read_queues(self.state, queue_id)[0]
        except QueueError as error:
            if str(error) == "Unknown queue.":
                return None
            raise

    def _verified(self, descriptor, handoff, source, queue):
        """Trust committed matching attempts only, tied to the exact handoff IDs."""
        found, states = {}, {}
        _, base, index, _, _, _ = descriptor
        by_request = {item["request_id"]: item for item in queue["items"]} if queue else {}
        for slot in handoff.get("slots", []):
            rid, name = slot.get("request_id"), slot["config"]
            item = by_request.get(rid, {})
            attempts = source.execute(
                """SELECT a.attempt_id, a.backend_id, a.request_json, a.artifacts_json, a.state, a.request_id,
                          a.remote_outcome
                   FROM attempts a WHERE
                    (? IS NOT NULL AND a.request_id=?) OR (? IS NOT NULL AND a.attempt_id=?)
                    OR (? IS NULL AND EXISTS (SELECT 1 FROM json_each(a.request_json, '$.resolution_evidence') entry
                        WHERE json_extract(entry.value, '$[0]')='config_file'
                        AND json_extract(entry.value, '$[1]')=?))
                   ORDER BY a.updated_at_utc DESC, a.attempt_id""",
                (rid, rid, item.get("attempt_id"), item.get("attempt_id"), rid, name),
            ).fetchall()
            states[slot["weight"]] = item.get("state", "unsubmitted")
            if handoff["kind"] == "queue" and queue is None:
                states[slot["weight"]] = "queue unavailable"
            for attempt in attempts:
                if attempt[4] != "succeeded":
                    if not item:
                        states[slot["weight"]] = attempt[4]
                    continue
                evidence = json.loads(attempt[2]).get("resolution_evidence", [])
                if ["config_file", name] not in evidence:
                    continue
                if rid and attempt[5] != rid and not item.get("attempt_id") == attempt[0]:
                    continue
                if rid and attempt[5] != rid and ["retry.automatic_of_request", rid] not in evidence:
                    continue
                try:
                    row, exploratory, _ = refine.linked_output(self.state, attempt, base, index, slot)
                except (ValueError, KeyError, TypeError, OSError):
                    states[slot["weight"]] = "saved output did not match"
                    continue
                if exploratory:
                    states[slot["weight"]] = "saved controls did not match"
                    continue
                found[slot["weight"]] = row
                states[slot["weight"]] = "ready"
                break
        return found, states

    def context_snapshot(self, descriptor, history, *, include_queue=True):
        """Sketch readiness from saved artifacts, not age or UI presence."""
        variants = self.review._matching_variants(descriptor)
        active = []
        if not history:
            return variants, active
        with closing(self._attempts()) as source:
            for handoff in history:
                queue = self._queue(handoff.get("queue")) if include_queue else None
                if queue and queue.get("origin") != REFINEMENT_ORIGIN:
                    raise ValueError("The recorded queue does not belong to LoRA refinement.")
                verified, states = self._verified(descriptor, handoff, source, queue)
                variants.update(verified)
                ready = {weight: row.identity for weight, row in verified.items()}
                ready.update({weight: output for weight, output in handoff["saved"]})
                active.append(
                    {
                        **handoff,
                        "status": queue["status"]
                        if queue
                        else ("commands prepared" if handoff["kind"] == "manual" else "queue unavailable"),
                        "verified": ready,
                        "states": states,
                        "complete": all(
                            weight in ready and weight in variants and variants[weight].identity == ready[weight]
                            for weight in handoff["weights"]
                        ),
                    }
                )
        return variants, active

    def _proposal(self, context, mode, db):
        if mode not in MODES:
            raise ValueError("Invalid refinement action.")
        anchor, descriptor = self._descriptor(context)
        target, base, _, _, _, _ = descriptor
        if base.settings["backend"] != "drawthings-cloud":
            raise ValueError("This recorded engine has no verified exact-asset refinement handoff.")
        history = self._handoffs(db, context)
        variants, active = self.context_snapshot(descriptor, history)
        records = self.review._refine_records(db, context)
        if mode == "grid":
            weights = list(refine.REFINEMENT_GRID)
            reason = "Plan the standard refinement grid."
        elif mode == "boundary":
            weights, reason = refine.boundary_weights(variants, records)
        else:
            weights, reason = refine.refinement_offer(variants, records)
        if not weights:
            raise ValueError(reason)
        saved = [(weight, variants[weight].identity) for weight in weights if weight in variants]
        missing = [weight for weight in weights if weight not in variants]
        # An unresolved previous submission is not permission to create a
        # second queue, even if its queue was removed or its outcome is unknown.
        reserved = {
            float(slot["weight"]) for job in active for slot in job["slots"] if slot["weight"] not in job["verified"]
        }
        overlap = reserved.intersection(missing)
        if overlap:
            raise ValueError("These missing variants already have a queue or prepared commands. Check that handoff.")
        if any(
            refine.below_generation_gap(weight, other) for weight in missing for other in weights if other != weight
        ):
            raise ValueError(refine.FINE_ENOUGH)
        if _table(db, PENDING):
            old = db.execute(
                f"SELECT data FROM {PENDING} WHERE session=? AND context=?", (self.review.session, context)
            ).fetchone()
            if old and missing:
                raise ValueError("Finish the active saved-image comparison before preparing another one.")
        slots = {
            "context": context,
            "mode": mode,
            "anchor": anchor,
            "weights": weights,
            "missing": missing,
            "saved": saved,
            "reason": reason,
            "target": target,
            "cap": min(load_dtplus_concurrency(self.state), len(missing)),
        }
        return {**slots, "pair": _key([self.review.session, slots])}, descriptor

    def proposal(self, context, mode):
        with closing(self._db()) as db:
            db.execute("BEGIN")
            offer, _ = self._proposal(context, mode, db)
            return offer

    def _requests(self, offer, descriptor, kind):
        target, base, _, _, _, _ = descriptor
        with closing(self._attempts()) as db:
            row = db.execute(
                "SELECT request_json FROM attempts WHERE attempt_id=? AND state='succeeded'",
                (base.identity.rsplit(":", 1)[0],),
            ).fetchone()
        if row is None:
            raise ValueError("The original saved generation no longer matches this comparison.")
        raw = json.loads(row[0])
        slots, requests, bodies = [], [], []
        for position, weight in enumerate(offer["missing"]):
            name = _config_name(offer["pair"], position)
            content, request, assets = validated_config(
                raw, target, weight, base.settings["backend"], self.state, name, exact_queue=kind == "queue"
            )
            slot = {"weight": weight, "config": name}
            if kind == "queue":
                rid = _key([offer["pair"], weight, "native-refinement"])
                request = replace(request, request_id=rid)
                slot.update(
                    request_id=rid,
                    asset_identity_digest=refine.asset_identity_digest(
                        [asdict(item) for item in request.prepared_assets]
                    ),
                )
            slots.append(slot)
            requests.append(request)
            bodies.append((name, content, assets))
        return slots, requests, bodies

    def _reserve(self, offer, kind):
        if not offer["missing"]:
            raise ValueError("All variants are saved. Open the vote instead of making another queue.")
        with closing(self._db(write=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = next(
                (record for record in self._handoffs(db, offer["context"]) if record["pair"] == offer["pair"]), None
            )
            if prior:
                if prior["kind"] != kind:
                    raise ValueError("This proposal already has a different handoff.")
                if kind == "manual" or self._queue(prior["queue"]) is not None:
                    return prior, (), ()
                with closing(self._attempts()) as source:
                    seen = any(
                        source.execute("SELECT 1 FROM attempts WHERE request_id=?", (slot["request_id"],)).fetchone()
                        for slot in prior["slots"]
                    )
                if prior.get("queued") or seen:
                    raise ValueError(
                        "The earlier queue is unavailable. Reconcile it in Queues; no replacement was created."
                    )
                _, descriptor = self._descriptor(prior["context"])
                slots, requests, bodies = self._requests(prior, descriptor, kind)
                if slots != prior["slots"]:
                    raise ValueError("The original reservation no longer matches the recorded configuration.")
                return prior, requests, bodies
            current, descriptor = self._proposal(offer["context"], offer["mode"], db)
            if current["pair"] != offer["pair"]:
                raise ValueError("Saved variants or concurrency changed. Review the new proposal before confirming.")
            slots, requests, bodies = self._requests(current, descriptor, kind)
            record = {
                **current,
                "kind": kind,
                "slots": slots,
                "queue": _key([current["pair"], "paused-queue"]) if kind == "queue" else None,
            }
            self._write(db, record)
        return record, requests, bodies

    async def create_paused(self, offer):
        record, requests, _ = await asyncio.to_thread(self._reserve, offer, "queue")
        if requests:
            try:
                await create_queue(
                    self.state,
                    {"name": "cloud", "concurrency": record["cap"]},
                    requests,
                    up_next=False,
                    origin=REFINEMENT_ORIGIN,
                    queue_id=record["queue"],
                )
            except Exception:
                # The durable ID also resolves a lost acknowledgement/concurrent submit.
                existing = await asyncio.to_thread(self._queue, record["queue"])
                if not existing or existing.get("origin") != REFINEMENT_ORIGIN:
                    raise

        def remember():
            with closing(self._db(write=True)) as db, db:
                self._write(db, {**record, "queued": True})

        await asyncio.to_thread(remember)
        return record["queue"]

    def prepare_manual(self, offer):
        record, _, bodies = self._reserve(offer, "manual")
        directory = self.state / "lora-study-refinement"
        if directory.resolve() != directory:
            raise ValueError("Cannot write prepared commands through a redirected folder.")
        directory.mkdir(mode=0o700, exist_ok=True)
        for name, content, _ in bodies:
            path = directory / name
            if path.resolve() != path:
                raise ValueError("Cannot replace a redirected refinement configuration.")
            with path.open("xb") as file:
                file.write(content)

        def quote(value):
            if "\n" in str(value) or "\r" in str(value):
                raise ValueError("This path cannot be safely represented on one command line.")
            return "'" + str(value).replace("'", "''") + "'"

        commands = []
        receipt_sets = {name: assets for name, _, assets in bodies}
        if not receipt_sets:
            _, descriptor = self._descriptor(record["context"])
            _, _, existing = self._requests(record, descriptor, "manual")
            receipt_sets = {name: assets for name, _, assets in existing}
        for slot in record["slots"]:
            name = slot["config"]
            path = directory / name
            if not path.is_file() or path.resolve() != path:
                raise ValueError("A prepared configuration is missing. No replacement command was issued.")
            assets = receipt_sets[name]
            flags = " ".join(f"--asset {quote(f'{identifier}={receipt}')}" for identifier, receipt in assets.items())
            commands.append(
                f"uv run dtflow generate --backend cloud --state {quote(self.state)} --config {quote(path)} {flags}"
            )
        return commands

    def open_ready(self, context, pair):
        """Resume the original blinded order, or pin it exactly once after verification."""
        _, descriptor = self._descriptor(context)
        with closing(self._db(write=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.review._refine_records(db, context)
            if pair in records and all(key in refine.judgments(records[pair]) for key in refine.criteria):
                raise ValueError("This controlled comparison was already reviewed.")
            pending = (
                db.execute(
                    f"SELECT data FROM {PENDING} WHERE session=? AND context=?", (self.review.session, context)
                ).fetchone()
                if _table(db, PENDING)
                else None
            )
            if pending:
                plan = json.loads(pending[0])
                if plan["pair"] != pair:
                    raise ValueError("Finish the existing blind comparison first.")
                view = self.review._open_refine_plan(descriptor, plan, db)
                if view is None:
                    raise ValueError("The original comparison images are no longer verified.")
                return view
            handoffs = self._handoffs(db, context)
            _, states = self.context_snapshot(descriptor, handoffs)
            ready = next((item for item in states if item["pair"] == pair and item["complete"]), None)
            if not ready:
                raise ValueError("The required saved images are not ready.")
            plan = _plan_data(ready, ready["verified"], records)
            handoff_slots = {slot["weight"]: slot for slot in ready["slots"]}
            for slot in plan["variants"]:
                if source := handoff_slots.get(slot["weight"]):
                    slot.update(source)
            view = self.review._open_refine_plan(descriptor, plan, db)
            if view is None:
                raise ValueError("The original comparison images are no longer verified.")
            db.execute(f"CREATE TABLE IF NOT EXISTS {PENDING} ({self.review.refine_pending_schema})")
            db.execute(f"INSERT INTO {PENDING} VALUES (?, ?, ?)", (self.review.session, context, rules.canonical(plan)))
            return view
