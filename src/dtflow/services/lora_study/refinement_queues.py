"""Native LoRA refinement handoffs. Queue creation is paused; this module never dispatches."""

import asyncio
from collections import defaultdict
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


class RefinementError(ValueError):
    """An expected refinement refusal with an actionable local message."""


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
            raise RefinementError("The original attempts database is unavailable.")
        return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)

    def _descriptor(self, context):
        for anchor, descriptor in self.review._contexts():
            if descriptor[-1] == context:
                return anchor, descriptor
        raise RefinementError("This controlled context is no longer available in the active LoRA scope.")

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

    @staticmethod
    def _verify_queue_link(record, queue):
        if queue is None:
            return
        if (
            queue.get("origin") != REFINEMENT_ORIGIN
            or queue.get("backend", {}).get("name") != "cloud"
            or len(queue["items"]) != len(record["slots"])
        ):
            raise RefinementError("The recorded queue no longer matches this refinement. No new batch was submitted.")
        transitions = defaultdict(list)
        for event in queue["events"]:
            detail = event["detail"]
            if event["kind"] in {"item_retried", "item_returned"}:
                transitions[detail.get("item_id")].append(detail)

        def refuse():
            return RefinementError("The recorded queue items changed outside the allowed retry or pause flow.")

        for position, (slot, item) in enumerate(zip(record["slots"], queue["items"], strict=True), start=1):
            if item["position"] != position:
                raise refuse()
            events = transitions.pop(item["item_id"], [])
            expected = slot["request_id"]
            visited = {expected}
            for index, event in enumerate(events):
                if event.get("position") != position or event.get("previous_request_id") != expected:
                    raise refuse()
                # Older events record only the outgoing ID. The next event's outgoing
                # ID (or the current queue item for the last event) closes that edge.
                if "request_id" in event:
                    next_id = event["request_id"]
                elif index + 1 < len(events):
                    next_id = events[index + 1].get("previous_request_id")
                else:
                    next_id = item["request_id"]
                if not isinstance(next_id, str) or not next_id or next_id in visited:
                    raise refuse()
                visited.add(next_id)
                expected = next_id
            if item["request_id"] != expected:
                raise refuse()
        if transitions:
            raise refuse()

    def _verified(self, descriptor, handoff, source, queue):
        """Trust committed matching attempts only, tied to the exact handoff IDs."""
        found, states, matched_requests = {}, {}, {}
        _, base, index, _, _, _ = descriptor
        by_position = {item["position"]: item for item in queue["items"]} if queue else {}
        for position, slot in enumerate(handoff.get("slots", []), 1):
            rid, name = slot.get("request_id"), slot["config"]
            item = by_position.get(position, {})
            current_rid = item.get("request_id", rid)
            attempts = source.execute(
                """SELECT a.attempt_id, a.backend_id, a.request_json, a.artifacts_json, a.state, a.request_id,
                          a.remote_outcome
                   FROM attempts a WHERE
                    (? IS NOT NULL AND a.request_id=?) OR (? IS NOT NULL AND a.attempt_id=?)
                    OR (? IS NULL AND EXISTS (SELECT 1 FROM json_each(a.request_json, '$.resolution_evidence') entry
                        WHERE json_extract(entry.value, '$[0]')='config_file'
                        AND json_extract(entry.value, '$[1]')=?))
                   ORDER BY a.updated_at_utc DESC, a.attempt_id""",
                (current_rid, current_rid, item.get("attempt_id"), item.get("attempt_id"), rid, name),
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
                if rid and attempt[5] != current_rid:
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
                matched_requests[slot["weight"]] = attempt[5]
                states[slot["weight"]] = "ready"
                break
        return found, states, matched_requests

    def context_snapshot(self, descriptor, history, *, include_queue=True):
        """Sketch readiness from saved artifacts, not age or UI presence."""
        variants = self.review._matching_variants(descriptor)
        active = []
        if not history:
            return variants, active
        saved_by_id = {row.identity: row for row in self.review.rows_by_context.get(descriptor[1].key, ())}
        with closing(self._attempts()) as source:
            for handoff in history:
                queue = self._queue(handoff.get("queue")) if include_queue else None
                self._verify_queue_link(handoff, queue)
                verified, states, matched_requests = self._verified(descriptor, handoff, source, queue)
                variants.update(verified)
                ready = {weight: row.identity for weight, row in verified.items()}
                for weight, output in handoff["saved"]:
                    row, exemplar = saved_by_id.get(output), variants.get(weight)
                    if (
                        row
                        and exemplar
                        and row.key == exemplar.key
                        and row.stack == exemplar.stack
                        and row.image.is_file()
                    ):
                        ready[weight] = output
                active.append(
                    {
                        **handoff,
                        "status": queue["status"]
                        if queue
                        else ("commands prepared" if handoff["kind"] == "manual" else "queue unavailable"),
                        "recover_setup": bool(
                            handoff["kind"] == "queue" and not handoff.get("queued") and queue is None
                        ),
                        "verified": ready,
                        "states": states,
                        "matched_requests": matched_requests,
                        "complete": all(weight in ready for weight in handoff["weights"]),
                    }
                )
        return variants, active

    def _proposal(self, context, mode, db):
        if mode not in MODES:
            raise RefinementError("Invalid refinement action.")
        anchor, descriptor = self._descriptor(context)
        target, base, _, _, _, _ = descriptor
        if base.settings["backend"] != "drawthings-cloud":
            raise RefinementError("This recorded engine has no verified exact-asset refinement handoff.")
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
            raise RefinementError(reason)
        saved = [(weight, variants[weight].identity) for weight in weights if weight in variants]
        missing = [weight for weight in weights if weight not in variants]
        # An unresolved previous submission is not permission to create a
        # second queue, even if its queue was removed or its outcome is unknown.
        reserved = {
            float(slot["weight"]) for job in active for slot in job["slots"] if slot["weight"] not in job["verified"]
        }
        if reserved and missing:
            raise RefinementError(
                "These missing variants already have a queue or prepared commands. Check that handoff."
            )
        if any(
            refine.below_generation_gap(weight, other) for weight in missing for other in weights if other != weight
        ):
            raise RefinementError(refine.FINE_ENOUGH)
        if _table(db, PENDING):
            old = db.execute(
                f"SELECT data FROM {PENDING} WHERE session=? AND context=?", (self.review.session, context)
            ).fetchone()
            if old and missing:
                raise RefinementError("Finish the active saved-image comparison before preparing another one.")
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
        self.review._prepare()
        with closing(self._db()) as db:
            db.execute("BEGIN")
            offer, descriptor = self._proposal(context, mode, db)
        if not offer["missing"]:
            return {**offer, "manual_eligible": False}
        try:
            self._requests(offer, descriptor, "queue")
        except (ValueError, TypeError, KeyError) as error:
            raise RefinementError(
                "The saved request or exact LoRA receipts cannot be replayed. No queue was created."
            ) from error
        try:
            self._requests({**offer, "missing": offer["missing"][:1]}, descriptor, "manual")
        except (ValueError, TypeError, KeyError):
            manual = False
        else:
            manual = True
        return {**offer, "manual_eligible": manual}

    def _requests(self, offer, descriptor, kind):
        target, base, _, _, _, _ = descriptor
        with closing(self._attempts()) as db:
            row = db.execute(
                "SELECT request_json FROM attempts WHERE attempt_id=? AND state='succeeded'",
                (base.identity.rsplit(":", 1)[0],),
            ).fetchone()
        if row is None:
            raise RefinementError("The original saved generation no longer matches this comparison.")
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
        self.review._prepare()
        if not offer["missing"]:
            raise RefinementError("All variants are saved. Open the vote instead of making another queue.")
        with closing(self._db(write=True)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = next(
                (record for record in self._handoffs(db, offer["context"]) if record["pair"] == offer["pair"]), None
            )
            if prior:
                if prior["kind"] != kind:
                    raise RefinementError("This proposal already has a different handoff.")
                existing = self._queue(prior["queue"])
                self._verify_queue_link(prior, existing)
                if kind == "manual" or existing is not None:
                    return prior, (), ()
                with closing(self._attempts()) as source:
                    seen = any(
                        source.execute("SELECT 1 FROM attempts WHERE request_id=?", (slot["request_id"],)).fetchone()
                        for slot in prior["slots"]
                    )
                if prior.get("queued") or seen:
                    raise RefinementError(
                        "The earlier queue is unavailable. Reconcile it in Queues; no replacement was created."
                    )
                _, descriptor = self._descriptor(prior["context"])
                slots, requests, bodies = self._requests(prior, descriptor, kind)
                if slots != prior["slots"]:
                    raise RefinementError("The original reservation no longer matches the recorded configuration.")
                return prior, requests, bodies
            current, descriptor = self._proposal(offer["context"], offer["mode"], db)
            if current["pair"] != offer["pair"]:
                raise RefinementError(
                    "Saved variants or concurrency changed. Review the new proposal before confirming."
                )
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
                if existing is None:
                    raise
                self._verify_queue_link(record, existing)

        def remember():
            with closing(self._db(write=True)) as db, db:
                self._write(db, {**record, "queued": True})

        await asyncio.to_thread(remember)
        return record["queue"]

    def prepare_manual(self, offer):
        record, _, bodies = self._reserve(offer, "manual")
        directory = self.state / "lora-study-refinement"
        if directory.resolve() != directory:
            raise RefinementError("Cannot write prepared commands through a redirected folder.")
        directory.mkdir(mode=0o700, exist_ok=True)
        for name, content, _ in bodies:
            path = directory / name
            if path.resolve() != path:
                raise RefinementError("Cannot replace a redirected refinement configuration.")
            with path.open("xb") as file:
                file.write(content)

        return self.manual_commands(record["context"], record["pair"])

    def manual_commands(self, context, pair):
        with closing(self._db()) as db:
            record = next(
                (item for item in self._handoffs(db, context) if item["pair"] == pair and item["kind"] == "manual"),
                None,
            )
        if record is None:
            raise RefinementError("The prepared commands are no longer available.")
        directory = self.state / "lora-study-refinement"
        if directory.resolve() != directory:
            raise RefinementError("The refinement configuration folder is redirected.")
        _, descriptor = self._descriptor(context)
        _, _, original = self._requests(record, descriptor, "manual")

        def quote(value):
            if "\n" in str(value) or "\r" in str(value):
                raise RefinementError("This path cannot be safely represented on one command line.")
            return "'" + str(value).replace("'", "''") + "'"

        commands = []
        for name, content, assets in original:
            path = directory / name
            if not path.is_file() or path.resolve() != path or path.read_bytes() != content:
                raise RefinementError("A prepared configuration is missing or has changed; no command is offered.")
            flags = " ".join(f"--asset {quote(receipt)}" for receipt in dict.fromkeys(assets.values()))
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
                raise RefinementError("This controlled comparison was already reviewed.")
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
                    raise RefinementError("Finish the existing blind comparison first.")
                view = self.review._open_refine_plan(descriptor, plan, db)
                if view is None:
                    raise RefinementError("The original comparison images are no longer verified.")
                return view
            handoffs = self._handoffs(db, context)
            _, states = self.context_snapshot(descriptor, handoffs)
            ready = next((item for item in states if item["pair"] == pair and item["complete"]), None)
            if not ready:
                raise RefinementError("The required saved images are not ready.")
            plan = _plan_data(ready, ready["verified"], records)
            handoff_slots = {slot["weight"]: slot for slot in ready["slots"]}
            for slot in plan["variants"]:
                if source := handoff_slots.get(slot["weight"]):
                    slot.update(source)
                    if source.get("request_id"):
                        slot["request_id"] = ready["matched_requests"][slot["weight"]]
            view = self.review._open_refine_plan(descriptor, plan, db)
            if view is None:
                raise RefinementError("The original comparison images are no longer verified.")
            db.execute(f"CREATE TABLE IF NOT EXISTS {PENDING} ({self.review.refine_pending_schema})")
            db.execute(f"INSERT INTO {PENDING} VALUES (?, ?, ?)", (self.review.session, context, rules.canonical(plan)))
            return view
