"""Native review storage, separate from the standalone pilot’s files."""

from collections import Counter, defaultdict
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import random
import uuid

from . import analysis, discovery, native_results
from . import matching as rules
from .refinement_queues import RefinementQueues
from . import refinement as refine

NATIVE_DB = "lora-study.sqlite3"
NATIVE_APP_ID = 0x4454464C  # DTFL
DEFAULT_SESSION = "native"
REFINE_RECORDS = "refinement_thresholds"
REFINE_PENDING = "refinement_threshold_pending"
DISCOVERY_REFRESH_INTERVAL = 5

REFINE_TABLES = {
    REFINE_RECORDS: (
        "session TEXT NOT NULL, context TEXT NOT NULL, pair TEXT NOT NULL, data TEXT NOT NULL,"
        " PRIMARY KEY(session, context, pair)",
        "context, pair, data",
    ),
    REFINE_PENDING: (
        "session TEXT NOT NULL, context TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(session, context)",
        "context, data",
    ),
}


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE name=? AND type='table'", (name,)).fetchone()


class ReviewSession:
    """One desktop review at a time; call disk-bound methods off the GUI thread."""

    def __init__(self, state: Path):
        self.state = rules.local_path(state)
        self.path = self.state / NATIVE_DB
        self.queue = []
        self.cases = {}
        self.metadata = {}
        self.session = DEFAULT_SESSION
        self.image_paths = {}
        self.rows = []
        self.all_rows = []
        self.refinement_rows = []
        self.rows_by_context = {}
        self.keys = {}
        self.refine_plan = None
        self.votes_since_refresh = 0
        self.refine_pending_schema = REFINE_TABLES[REFINE_PENDING][0]
        self.refinement_queues = RefinementQueues(self)

    def _prepare(self):
        self.refinement_rows = []
        if (self.state / "attempts.sqlite3").exists() and (self.state / "outputs").exists():
            scanned = rules.outputs(self.state, Counter(), lambda: None, {}, None, refinement_rows=self.refinement_rows)
            self.all_rows = [row for row in scanned if rules.eligible_weights(item.weight for item in row.stack)]
        else:
            self.all_rows = []
        selection = None
        if self.path.is_file():
            with closing(rules.review_connection(self.path, read_only=True)) as db:
                selection = self.read_results_preferences(db)["selected"]
        self._prepare_scope(selection)

    def _prepare_scope(self, selection):
        self.rows = [
            row for row in self.all_rows if selection is None or all(item.name in selection for item in row.stack)
        ]
        self.rows_by_context = defaultdict(list)
        for row in self.rows:
            self.rows_by_context[row.key].append(row)
        for row in self.refinement_rows:
            if rules.eligible_weights(item.weight for item in row.stack) and (
                selection is None or all(item.name in selection for item in row.stack)
            ):
                self.rows_by_context[row.key].append(row)
        self.cases, self.metadata, self.keys = rules.build_cases(self.rows)
        self.queue, _, _, _ = rules.prepare_review(
            self.path,
            self.session,
            self.cases,
            set(),
            None,
            False,
            self.metadata,
            rows=self.rows,
            keys=self.keys,
            application_id=NATIVE_APP_ID,
        )
        self.refine_plan = None
        self.votes_since_refresh = 0

    def load(self):
        self._prepare()
        pending = self.resume_refinement()
        return pending if pending is not None else self.open()

    def _view(self, record, revision, position):
        self.image_paths = {}
        identity = record["case_id"]
        return rules.case_view(
            self.cases[identity], record, revision, position, len(self.queue), self.image_paths, self.metadata[identity]
        )

    def open(self, position=None):
        self.refine_plan = None
        with closing(rules.review_connection(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if position is None:
                complete = {
                    case
                    for (case,) in db.execute(
                        "SELECT case_id FROM votes WHERE session=? AND complete=1", (self.session,)
                    )
                }
                position = next((i for i, key in enumerate(self.queue) if key not in complete), len(self.queue))
            if not 0 <= position <= len(self.queue):
                raise ValueError("The case is no longer in this review.")
            if position == len(self.queue):
                self.image_paths = {}
                return {"case": None, "index": position, "total": len(self.queue)}
            identity = self.queue[position]
            saved = rules.stored_record(db, self.session, identity)
            if saved is not None:
                record, revision, _, _ = saved
            else:
                record = rules.new_record(identity, self.cases[identity])
                kind = self.metadata[identity]["kind"]
                if kind != "exact":
                    record["comparison_kind"] = kind
                if kind == "stack":
                    record["comparison_shared"] = list(self.metadata[identity]["shared"])
                db.execute(
                    "INSERT INTO votes VALUES (?, ?, ?, 0, 0, NULL)", (self.session, identity, rules.canonical(record))
                )
                revision = 0
            return self._view(record, revision, position)

    def save(self, action):
        identity, encoded = rules.parse_action(action)
        if identity not in self.queue:
            raise ValueError("This case is no longer in this review.")
        with closing(rules.review_connection(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = rules.stored_record(db, self.session, identity)
            if saved is None:
                raise ValueError("Open the case before voting.")
            record, revision, was_complete, last = saved
            newly_completed = False
            if encoded != last:
                revision, complete = rules.apply_discovery_action(
                    record, revision, action, rules.case_companions(self.cases[identity], self.metadata[identity])
                )
                db.execute(
                    "UPDATE votes SET data=?, revision=?, complete=?, last_action=? WHERE session=? AND case_id=?",
                    (rules.canonical(record), revision, int(complete), encoded, self.session, identity),
                )
                newly_completed = complete and not was_complete
            view = self._view(record, revision, self.queue.index(identity))
        if newly_completed:
            self.votes_since_refresh += 1
            if self.votes_since_refresh >= DISCOVERY_REFRESH_INTERVAL:
                self._refresh_priority()
                self.votes_since_refresh = 0
        return view

    def _refresh_priority(self):
        # The worker serializes all native actions. Keep opened slots and the
        # next prepared group fixed, just as the standalone review does.
        with closing(rules.review_connection(self.path, read_only=True)) as db:
            opened = {key for (key,) in db.execute("SELECT case_id FROM votes WHERE session=?", (self.session,))}
            history = rules.discovery_history(db, self.session, False)
        start = max((i for i, key in enumerate(self.queue) if key in opened), default=-1)
        start += 1 + DISCOVERY_REFRESH_INTERVAL
        movable = [i for i in range(start, len(self.queue)) if self.queue[i] not in opened]
        if not movable:
            return
        ranked, _ = discovery.rank_cases(
            [self.queue[i] for i in movable], self.metadata, history, previous=self.queue[start - 1]
        )
        updated = self.queue.copy()
        for index, key in zip(movable, ranked, strict=True):
            updated[index] = key
        if updated != self.queue:
            with closing(rules.review_connection(self.path)) as db, db:
                db.execute("UPDATE sessions SET queue=? WHERE id=?", (rules.canonical(updated), self.session))
            self.queue = updated

    def _contexts(self):
        _, contexts, _, _ = analysis.index_contexts(self.cases, self.metadata, self.rows, {})
        return contexts.items()

    def read_results_preferences(self, db):
        result = {"order": "priority", "selected": None}
        if _has_table(db, "native_results_preferences"):
            prefs = dict(db.execute("SELECT key, value FROM native_results_preferences"))
            if prefs.get("order") in ("priority", "alphabetical"):
                result["order"] = prefs["order"]
            if "selected" in prefs:
                selection = json.loads(prefs["selected"])
                if not isinstance(selection, list) or not all(isinstance(item, str) for item in selection):
                    raise ValueError("Invalid native LoRA scope.")
                result["selected"] = set(selection)
        return result

    @staticmethod
    def _save_preference(db, key, value):
        db.execute("CREATE TABLE IF NOT EXISTS native_results_preferences (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute(
            "INSERT INTO native_results_preferences VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def save_result_order(self, order):
        if order not in ("priority", "alphabetical"):
            raise ValueError("Invalid Results order.")
        with closing(rules.review_connection(self.path)) as db, db:
            self._save_preference(db, "order", order)

    def available_targets(self):
        names = sorted(
            {item.name for row in self.all_rows for item in row.stack}, key=lambda name: (name.casefold(), name)
        )
        with closing(rules.review_connection(self.path, read_only=True)) as db:
            selected = self.read_results_preferences(db)["selected"]
        return {name: selected is None or name in selected for name in names}

    def apply_target_scope(self, choices):
        offered = self.available_targets()
        if offered.keys() != choices.keys() or any(type(value) is not bool for value in choices.values()):
            raise ValueError("The saved LoRA scope changed. Refresh before applying.")
        if offered == choices:
            return offered
        with closing(rules.review_connection(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior = self.read_results_preferences(db)["selected"] or set()
            selection = prior - choices.keys() | {key for key, checked in choices.items() if checked}
            self._save_preference(db, "selected", rules.canonical(sorted(selection)))
        self._prepare_scope(selection)
        return self.available_targets()

    def results(self, *, refresh=False):
        if refresh or not self.path.exists():
            self._prepare()
        return native_results.snapshot(self)

    def completed_case(self, identity):
        with closing(rules.review_connection(self.path, read_only=True)) as db:
            saved = rules.stored_record(db, self.session, identity)
            if saved is None or not saved[2]:
                raise ValueError("Only completed comparisons can be inspected from Results.")
            record, revision, _, _ = saved
            case = self.cases.get(identity)
            if case is None:
                return {"id": identity, "target": record["target_lora"], "note": record["note"], "available": False}
            position = self.queue.index(identity) if identity in self.queue else -1
            view = rules.case_view(case, record, revision, position, len(self.queue), {}, self.metadata[identity])
            return {**view, "available": True}

    def _matching_variants(self, descriptor):
        _, base, index, asset, stack, _ = descriptor
        variants = {}
        for row in self.rows_by_context.get(base.key, []):
            # Unlike exploratory Discovery, this evidence is attributable to a
            # target weight only if every other recorded control agrees.
            if row.stack == stack:
                current = variants.get(None)
                if current is None or row.identity < current.identity:
                    variants[None] = row
                continue
            if len(row.stack) != len(base.stack):
                continue
            entry = row.stack[index]
            if (
                row.stack[:index] != stack[:index]
                or row.stack[index + 1 :] != stack[index:]
                or (entry.name, entry.wire, entry.digest) != (asset.name, asset.wire, asset.digest)
            ):
                continue
            current = variants.get(entry.weight)
            if current is None or row.identity < current.identity:
                variants[entry.weight] = row
        return variants

    def _refine_records(self, db, context):
        if not _has_table(db, REFINE_RECORDS):
            return {}
        return {
            pair: json.loads(data)
            for pair, data in db.execute(
                f"SELECT pair, data FROM {REFINE_RECORDS} WHERE session=? AND context=?", (self.session, context)
            )
        }

    def _linked(self, descriptor, slot):
        if not slot.get("output") or not slot.get("config"):
            return None
        attempt_id, separator, final = slot["output"].rpartition(":")
        if not separator or final != "0":
            return None
        path = self.state / "attempts.sqlite3"
        if path.resolve() != path:
            return None
        _, base, index, _, _, _ = descriptor
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            attempt = db.execute(
                "SELECT attempt_id, backend_id, request_json, artifacts_json, request_id "
                "FROM attempts WHERE attempt_id=? AND state='succeeded'",
                (attempt_id,),
            ).fetchone()
        if not attempt:
            return None
        evidence = json.loads(attempt[2]).get("resolution_evidence", [])
        if ["config_file", slot["config"]] not in evidence:
            return None
        requested = slot.get("request_id")
        if (
            requested
            and attempt[4] != requested
            and ("asset_identity_digest" not in slot or ["retry.automatic_of_request", requested] not in evidence)
        ):
            return None
        try:
            row, exploratory, _ = refine.linked_output(self.state, attempt, base, index, slot)
        except (ValueError, KeyError, TypeError, OSError):
            return None
        return row, exploratory

    def _open_refine_plan(self, descriptor, plan, db):
        variants = []
        offered = plan["variants"]
        weights = [slot["weight"] for slot in offered]
        if not 2 <= len(weights) <= refine.max_refine_images or not rules.eligible_weights(weights):
            return None
        rows = {row.identity: row for row in self.rows_by_context.get(descriptor[1].key, ())}
        matches = self._matching_variants(descriptor)
        exploratory = False
        for slot in offered:
            output, weight = slot["output"], slot["weight"]
            if slot.get("config"):
                linked = self._linked(descriptor, slot)
                if linked is None:
                    return None
                row, loose = linked
                exploratory = exploratory or loose
            else:
                row = rows.get(output) if output else matches.get(weight)
                first = matches.get(weight)
                if row is None or first is None or row.key != first.key or row.stack != first.stack:
                    return None
            if row.image.resolve() != row.image or not row.image.is_file():
                return None
            slot["output"] = row.identity
            variants.append(row)
        if len({row.identity for row in variants}) != len(variants):
            return None
        pair = plan["pair"]
        records = self._refine_records(db, descriptor[-1])
        old = records.get(pair, {})
        answers = refine.judgments(old) if old else {}
        if old and old["outputs"] != [row.identity for row in variants]:
            return None
        if refine.pending_criterion(records, pair, plan) is None:
            return None
        plan["ready"] = True
        self.refine_plan = (descriptor, plan, variants, exploratory)
        return self._refine_view(answers, old.get("prompt_revision", 0))

    def resume_refinement(self, target=None, context_id=None):
        with closing(rules.review_connection(self.path, read_only=True)) as db:
            if not _has_table(db, REFINE_PENDING):
                return None
            descriptors = {value[-1]: value for _, value in self._contexts()}
            for context, raw in db.execute(
                f"SELECT context, data FROM {REFINE_PENDING} WHERE session=? ORDER BY rowid DESC", (self.session,)
            ):
                if (
                    (context_id is None or context_id == context)
                    and (descriptor := descriptors.get(context))
                    and (target is None or target == descriptor[0])
                ):
                    view = self._open_refine_plan(descriptor, json.loads(raw), db)
                    if view is not None:
                        return view
        return None

    def _refine_offers(self, db, target=None, context_id=None):
        pending = set()
        if _has_table(db, REFINE_PENDING):
            pending = {
                context
                for (context,) in db.execute(f"SELECT context FROM {REFINE_PENDING} WHERE session=?", (self.session,))
            }
        active_contexts = {
            record["context"]
            for record in self.refinement_queues._handoffs(db)
            if record["pair"] not in self._refine_records(db, record["context"])
        }
        seen = set()
        for identity, descriptor in self._contexts():
            name, *_, context = descriptor
            if (
                (context_id is not None and context != context_id)
                or name in seen
                or (target is not None and name != target)
            ):
                continue
            seen.add(name)
            if context in pending or context in active_contexts:
                continue  # existing native queue or frozen comparison stays authoritative
            variants = self._matching_variants(descriptor)
            records = self._refine_records(db, context)
            weights, reason = refine.refinement_offer(variants, records)
            if weights and all(weight in variants for weight in weights):
                yield identity, descriptor, variants, records, weights, reason

    def refinement_targets(self):
        """List only targets with validated saved variants; never start a case."""
        with closing(rules.review_connection(self.path, read_only=True)) as db:
            targets = {offer[1][0] for offer in self._refine_offers(db)}
            descriptors = {value[-1]: value for _, value in self._contexts()}
            original, image_paths = self.refine_plan, self.image_paths
            try:
                if _has_table(db, REFINE_PENDING):
                    for context, raw in db.execute(
                        f"SELECT context, data FROM {REFINE_PENDING} WHERE session=?", (self.session,)
                    ):
                        descriptor = descriptors.get(context)
                        if descriptor and self._open_refine_plan(descriptor, json.loads(raw), db):
                            targets.add(descriptor[0])
            finally:
                self.refine_plan, self.image_paths = original, image_paths
            return sorted(targets, key=lambda name: (name.casefold(), name))

    def start_refinement(self, target=None, context_id=None):
        """Open a ready refinement or saved-image offer for the selected target."""
        if resumed := self.resume_refinement(target, context_id):
            return resumed
        with closing(rules.review_connection(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(f"CREATE TABLE IF NOT EXISTS {REFINE_PENDING} ({REFINE_TABLES[REFINE_PENDING][0]})")
            for identity, descriptor, variants, records, weights, reason in self._refine_offers(db, target, context_id):
                context = descriptor[-1]
                random.SystemRandom().shuffle(weights)
                grades = refine.evidence(records)
                plan = {
                    "pair": uuid.uuid4().hex,
                    "anchor": identity,
                    "reason": reason,
                    "zero_control": True,
                    "fixed_anchors": True,
                    "grade_slots": {
                        criterion: [
                            i
                            for i, weight in enumerate(weights)
                            if (weight > 0 or criterion == "prompt")
                            and refine.status(grades, criterion, weight) == "untested"
                        ]
                        for criterion in refine.criteria
                    },
                    "variants": [{"weight": weight, "output": variants[weight].identity} for weight in weights],
                }
                if view := self._open_refine_plan(descriptor, plan, db):
                    db.execute(
                        f"INSERT INTO {REFINE_PENDING} VALUES (?, ?, ?)",
                        (self.session, context, rules.canonical(plan)),
                    )
                    return view
        return None

    def _refine_view(self, answers, revision, *, complete=False):
        descriptor, plan, rows, exploratory = self.refine_plan
        target, base, _, _, stack, _ = descriptor
        self.image_paths = {}
        images = []
        for i, row in enumerate(rows):
            letter = chr(65 + i)
            token = f"{plan['pair']}/{letter}"
            self.image_paths[token] = row.image
            images.append({"label": letter, "url": token})
        return {
            "index": 0,
            "total": 1,
            "case": {
                "id": plan["pair"],
                "target": target,
                "prompt": base.settings["request"]["prompt"],
                "companions": [(item.name, False) for item in stack if item.weight != 0],
                "images": images,
            },
            "state": {"answers": answers, "revision": revision, "note": "", "revealed": False},
            "refine": True,
            "multi": "grade_slots" in plan,
            "questions": [name for name in refine.criteria if plan.get("grade_slots", {}).get(name, True)],
            "control": refine.control_label(plan),
            "exploratory": exploratory,
            "complete": complete,
        }

    def save_refinement(self, question, choice, selected, revision, *, edit=False):
        if self.refine_plan is None:
            raise ValueError("Open a saved refinement before voting.")
        descriptor, plan, rows, exploratory = self.refine_plan
        pair, context = plan["pair"], descriptor[-1]
        multi = "grade_slots" in plan
        if multi:
            if (
                choice not in ("set", "uncertain")
                or (selected and choice != "set")
                or (selected and not rules.valid_selection(selected, {chr(65 + i) for i in range(len(rows))}))
                or (question == "effect" and refine.control_label(plan) in selected)
            ):
                raise ValueError("Invalid refinement selection.")
        elif choice not in refine.choices:
            raise ValueError("Invalid pair judgment.")
        for row in rows:
            if row.image.resolve() != row.image or not row.image.is_file():
                raise ValueError("All the original comparison images must still be available.")
        with closing(rules.review_connection(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute(
                f"SELECT data FROM {REFINE_PENDING} WHERE session=? AND context=?", (self.session, context)
            ).fetchone()
            if not pending or json.loads(pending[0])["pair"] != pair:
                raise ValueError("The refinement changed. Reopen it before voting.")
            records = self._refine_records(db, context)
            old = records.get(pair, {})
            answers = refine.judgments(old) if old else {}
            if revision != old.get("prompt_revision", 0):
                raise ValueError("The prompt answer changed. Reopen the refinement.")
            remaining = refine.pending_criterion(records, pair, plan)
            if edit:
                if question != "prompt" or remaining != "effect" or "prompt" not in answers:
                    raise ValueError("Edit the prompt only before answering the target-effect question.")
                revision += 1
            elif question != remaining:
                raise ValueError("Answer the active refinement question first.")
            answer = {"choice": choice, "exploratory": exploratory}
            if multi:
                answer.update(selected=sorted(selected), graded=plan["grade_slots"][question])
            answers = {**answers, question: answer}
            if multi:
                for criterion, slots in plan["grade_slots"].items():
                    if not slots:
                        answers.setdefault(criterion, {"choice": "set", "selected": [], "graded": []})
            complete = all(key in answers for key in refine.criteria)
            record = {
                "answers": answers,
                "prompt_revision": revision,
                "weights": [slot["weight"] for slot in plan["variants"]],
                "outputs": [row.identity for row in rows],
                "linked": [slot for slot in plan["variants"] if slot.get("config")],
            }
            db.execute(f"CREATE TABLE IF NOT EXISTS {REFINE_RECORDS} ({REFINE_TABLES[REFINE_RECORDS][0]})")
            db.execute(
                f"INSERT INTO {REFINE_RECORDS} VALUES (?, ?, ?, ?) "
                "ON CONFLICT(session, context, pair) DO UPDATE SET data=excluded.data",
                (self.session, context, pair, rules.canonical(record)),
            )
            if complete:
                db.execute(f"DELETE FROM {REFINE_PENDING} WHERE session=? AND context=?", (self.session, context))
            else:
                db.execute(
                    f"UPDATE {REFINE_PENDING} SET data=? WHERE session=? AND context=?",
                    (rules.canonical(plan), self.session, context),
                )
        return self._refine_view(answers, revision, complete=complete)
