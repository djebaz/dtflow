"""Shared saved-image matching and Discovery vote records for LoRA Study."""

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import random
import re
import sqlite3
import stat

from . import discovery, refinement

FIELD_MAP = {
    "seed": "seed",
    "width_px": "width",
    "height_px": "height",
    "steps": "steps",
    "model_id": "model",
    "guidance": "guidance",
    "strength": "strength",
    "batch_size": "batch_size",
    "batch_count": "batch_count",
}

WIRE_REQUIRED = (
    "config_source",
    "sampler",
    "sampler_wire_value",
    "seed_mode",
    "controls",
    "hires_fix",
    "shift",
    "resolution_dependent_shift",
    "clip_skip",
    "guidance_embed",
    "speed_up_with_guidance_embed",
    "zero_negative_prompt",
)

SCAN_FILTER = "FROM attempts WHERE state='succeeded'"


@dataclass(frozen=True)
class LoRA:
    name: str
    wire: str
    digest: str
    weight: float


@dataclass
class Output:
    identity: str
    image: Path
    stack: tuple[LoRA, ...]
    key: str
    settings: dict


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def local_path(path):
    if path.drive.startswith(("\\\\", "//")):
        raise ValueError("Network and device paths are not supported.")
    resolved = path.resolve()
    if resolved.drive.startswith(("\\\\", "//")):
        raise ValueError("Redirected network and device paths are not supported.")
    return resolved


def parse_stack(request, wire):
    entries = request["loras"]
    sent = wire["loras"].split(",")
    if not 1 <= len(entries) <= 4 or len(entries) != len(sent):
        raise ValueError
    assets = {asset["identifier"]: asset for asset in request["prepared_assets"]}
    stack = []
    for entry, item in zip(entries, sent, strict=True):
        name, weight = entry["identifier"], entry["weight"]
        wire_id, wire_weight = item.rsplit("@", 1)
        digest = assets[name]["sha256"]
        if (
            not isinstance(name, str)
            or not name
            or not wire_id
            or not re.fullmatch(r"[a-fA-F0-9]{64}", digest)
            or type(weight) not in (float, int)
            or not math.isfinite(weight)
            or weight < 0
            or weight != float(wire_weight)
        ):
            raise ValueError
        stack.append(LoRA(name, wire_id, digest.lower(), weight))
    if len({item.name for item in stack}) != len(stack) or len({item.wire for item in stack}) != len(stack):
        raise ValueError
    return tuple(stack)


def read_output(attempt, backend, stored, image, sidecar):
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    request, wire = data["request"], data["effective_configuration"]
    if data["attempt_id"] != attempt or data["backend_id"] != backend or stored != request:
        raise ValueError
    if not data["server_identity"] or data["completion"]["required_outputs_valid"] is not True:
        raise ValueError
    finals = [item for item in data["artifacts"] if item["designation"] == "final"]
    if len(finals) != 1:
        raise ValueError
    declared_final = Path(finals[0]["path"])
    if local_path(declared_final) != image:
        raise ValueError
    if any(not isinstance(request[key], str) for key in ("prompt", "negative_prompt", "sampler_id")):
        raise ValueError
    if type(request["seed"]) is not int or request["seed"] < 0:
        raise ValueError
    if any(wire[key] in ("", None) for key in WIRE_REQUIRED) or wire["controls"] != "[]":
        raise ValueError
    for field, sent in FIELD_MAP.items():
        value = request[field]
        if field in {"guidance", "strength"}:
            if not math.isclose(float(wire[sent]), value, rel_tol=1e-7, abs_tol=1e-9):
                raise ValueError
        elif value is None or value == "" or str(value) != wire[sent]:
            raise ValueError
    for sidecar_key, request_key in (("width_px", "width_px"), ("height_px", "height_px")):
        if finals[0][sidecar_key] != request[request_key]:
            raise ValueError
    stack = parse_stack(request, wire)
    # Keep every recorded field except the separately compared stack and authoring provenance.
    settings = {
        "backend": backend,
        "server": data["server_identity"],
        "metadata_schema": data["schema_version"],
        "build": data["build"],
        "request": {
            k: v
            for k, v in request.items()
            if k
            not in {
                "request_id",
                "loras",
                "prepared_assets",
                "resolution_evidence",
            }
        },
        "effective": {k: v for k, v in wire.items() if k != "loras"},
    }
    return Output(f"{attempt}:0", image, stack, canonical(settings), settings), declared_final


def scan_input(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError
    return [str(path), info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino]


def scan_fingerprint(db_fingerprint, image, sidecar, counts):
    inputs = []
    for path, missing in ((sidecar, "missing_sidecar"), (image, "missing_image")):
        try:
            inputs.append(scan_input(path))
        except (FileNotFoundError, NotADirectoryError):
            counts[missing] += 1
            return None
    return [db_fingerprint, *inputs]


def cached_output(entry, attempt, image, fingerprint):
    if entry is None or entry.get("fingerprint") != fingerprint:
        return None
    try:
        declared_final = Path(entry["declared_final"])
        if declared_final != image and local_path(declared_final) != image:
            return None
        settings = entry["settings"]
        stack = tuple(LoRA(*values) for values in entry["stack"])
        return Output(f"{attempt}:0", image, stack, canonical(settings), settings)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return None


def outputs(state, counts, progress, previous_cache, refreshed_cache, *, refinement_rows=None):
    """Scan eligible Discovery outputs; optionally collect follow-ups for exact reuse only."""
    if refinement_rows is not None and (previous_cache or refreshed_cache is not None):
        raise ValueError("The Discovery scan cache does not include refinement outputs.")
    root = (state / "outputs").resolve()
    if root != state / "outputs" or not root.is_dir():
        raise ValueError("Expected a non-redirected outputs directory.")
    db = (state / "attempts.sqlite3").resolve()
    if db != state / "attempts.sqlite3" or not db.is_file():
        raise ValueError("Expected a non-redirected attempts.sqlite3.")
    # Use the same committed artifact ordering as the gallery: outputs, then sidecar.
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        counts["scan_total"] = connection.execute(f"SELECT COUNT(*) {SCAN_FILTER}").fetchone()[0]
        progress()
        for attempt, backend, raw_request, artifacts in connection.execute(
            f"SELECT attempt_id, backend_id, request_json, artifacts_json {SCAN_FILTER}"
        ):
            counts["successful"] += 1
            try:
                db_fingerprint = None
                if refreshed_cache is not None and all(
                    isinstance(value, str) for value in (backend, raw_request, artifacts)
                ):
                    consumed = canonical([backend, raw_request, artifacts])
                    db_fingerprint = hashlib.sha256(consumed.encode("utf-8")).hexdigest()
                entry = previous_cache.get(attempt)
                if entry is not None and entry["fingerprint"][0] != db_fingerprint:
                    entry = None
                request = None
                refinement_output = False
                if entry is None:
                    request = json.loads(raw_request)
                    refinement_output = any(
                        key == "config_file" and value.startswith(refinement.PREFIX)
                        for key, value in request.get("resolution_evidence", [])
                    )
                    if refinement_output and refinement_rows is None:
                        continue
                    if (
                        request["operation"] != "txt2img"
                        or request["image_inputs"] is not None
                        or any(request.get(k) is not None for k in ("pose_control", "start_image", "num_frames"))
                        or request["batch_size"] != 1
                        or request["batch_count"] != 1
                        or not 1 <= len(request["loras"]) <= 4
                    ):
                        counts["out_of_scope"] += 1
                        continue
                paths = json.loads(artifacts)
                if not isinstance(paths, list) or len(paths) != 2:
                    raise ValueError
                image, sidecar = (local_path(Path(path)) for path in paths)
                if not all(path.is_relative_to(root) for path in (image, sidecar)) or sidecar.suffix != ".json":
                    raise ValueError
                fingerprint = scan_fingerprint(db_fingerprint, image, sidecar, counts)
                if fingerprint is None:
                    continue
                if image.suffix.lower() != ".png":
                    raise ValueError
                row = cached_output(entry, attempt, image, fingerprint)
                if row is not None:
                    refreshed_cache[attempt] = entry
                    counts["cache_hits"] += 1
                    counts["usable"] += 1
                    yield row
                    continue
                with image.open("rb") as stream:
                    if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                        raise ValueError
                if request is None:
                    request = json.loads(raw_request)
                row, declared_final = read_output(attempt, backend, request, image, sidecar)
                if refreshed_cache is not None and db_fingerprint is not None:
                    try:
                        unchanged = fingerprint[1:] == [scan_input(sidecar), scan_input(image)]
                    except OSError:
                        unchanged = False
                    if unchanged:
                        refreshed_cache[attempt] = {
                            "fingerprint": fingerprint,
                            "declared_final": str(declared_final),
                            "settings": row.settings,
                            "stack": [[item.name, item.wire, item.digest, item.weight] for item in row.stack],
                        }
                counts["usable"] += 1
                if refinement_output:
                    refinement_rows.append(row)
                else:
                    yield row
            except (KeyError, TypeError, ValueError, OSError, AttributeError, OverflowError):
                counts["incomplete"] += 1
            finally:
                progress()


def eligible_weights(weights):
    return all(weight is None or 0 <= weight <= refinement.MAX_STACK_WEIGHT for weight in weights)


def comparisons(rows, target):
    full, sweeps = defaultdict(list), defaultdict(lambda: defaultdict(list))
    for row in rows:
        full[row.key, row.stack].append(row)
        if len(row.stack) < 2:
            continue
        for index, item in enumerate(row.stack):
            if target and target.casefold() != item.name.casefold():
                continue
            rest = row.stack[:index] + row.stack[index + 1 :]
            sweeps[row.key, rest, index, item.name, item.wire, item.digest][item.weight].append(row)
    for (key, rest, _index, name, _wire, _digest), variants in sweeps.items():
        positive = sorted((w for w in variants if w > 0), reverse=True)
        if not positive:
            continue
        off = variants.get(0) or full.get((key, rest))
        chosen = [(w, min(variants[w], key=lambda row: row.identity)) for w in positive[:2]]
        if off:
            row = min(off, key=lambda row: row.identity)
            chosen.append((0 if variants.get(0) else None, row))
        if len(chosen) >= 2:
            yield name, chosen


VOTE_CHOICES = {
    "prompt_fidelity": {"tie", "none_fit", "cannot_tell", "skip"},
    "other_loras": {"tie", "none_visible", "cannot_tell", "skip"},
}


def stable_case_id(target, output_ids):
    identity = canonical([target, sorted(output_ids)])
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]


def case_id(case):
    target, variants = case
    return stable_case_id(target, (row.identity for _, row in variants))


def valid_selection(values, offered):
    return (
        isinstance(values, list)
        and 0 < len(values) <= len(offered)
        and all(isinstance(value, str) and value in offered for value in values)
        and len(set(values)) == len(values)
    )


def validate_answers(answers, labels):
    if not isinstance(answers, dict) or answers.keys() != VOTE_CHOICES.keys():
        raise ValueError("invalid question set")
    for key, answer in answers.items():
        if not isinstance(answer, dict):
            raise ValueError("invalid answer fields")
        fields = {"choice", "revealed_before_vote"}
        if answer.get("choice") == "set":
            if answer.keys() != fields | {"offered", "selected"}:
                raise ValueError("invalid selection answer fields")
            offered = {entry["output_id"] for entry in labels.values()}
            if (
                not valid_selection(answer["offered"], offered)
                or len(answer["offered"]) != len(offered)
                or not valid_selection(answer["selected"], offered)
                or type(answer["revealed_before_vote"]) is not bool
            ):
                raise ValueError("invalid recorded image selection")
            continue
        if answer.keys() != fields:
            raise ValueError("invalid answer fields")
        choice, revealed = answer["choice"], answer["revealed_before_vote"]
        if choice is None:
            if revealed is not None:
                raise ValueError("unanswered question has a reveal flag")
        elif choice not in (labels.keys() | VOTE_CHOICES[key]) or type(revealed) is not bool:
            raise ValueError("invalid choice or reveal flag")


def order_cases(cases):
    def priority(item):
        identity, (_, variants) = item
        return -len(variants), variants[0][1].settings["request"]["seed"] == 0, identity

    first, varied, repeats = [], [], []
    seen = {}
    for identity, (target, variants) in sorted(cases.items(), key=priority):
        row = variants[0][1]
        request = row.settings["request"]
        features = (
            tuple(lora for lora in row.stack if lora.name != target),
            (request["prompt"], request["negative_prompt"]),
            request["seed"],
        )
        if target not in seen:
            seen[target] = tuple({value} for value in features)
            first.append(identity)
        else:
            prior = seen[target]
            queue = (
                varied if any(value not in values for value, values in zip(features, prior, strict=True)) else repeats
            )
            queue.append(identity)
            for value, values in zip(features, prior, strict=True):
                values.add(value)
    return first + varied + repeats


REVIEW_DB_NAME = "lora-stack-pilot-review.sqlite3"

REVIEW_DB_VERSION = 1

REVIEW_DB_APP = 0x44544652  # DTFR


def review_connection(path, *, create=False, read_only=False, check_create=None):
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = path.with_name(path.name + suffix)
        if candidate.is_symlink() or candidate.resolve() != candidate:
            raise ValueError("Redirected review state is not supported.")
        if candidate.exists() and (not candidate.is_file() or candidate.stat().st_nlink != 1):
            raise ValueError("Review state must use regular, unlinked files.")
        if create and check_create is not None:
            check_create(candidate)
    mode = "ro" if read_only else "rwc" if create else "rw"
    return sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=5)


def read_lora_selection(path):
    if not path.exists():
        return None
    with closing(review_connection(path, read_only=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='pilot_results_preferences'").fetchone():
            return None
        row = db.execute("SELECT value FROM pilot_results_preferences WHERE key='lora_selection'").fetchone()
    if row is None:
        return None
    selected = json.loads(row[0])
    if not isinstance(selected, list) or not all(isinstance(name, str) for name in selected):
        raise ValueError("Invalid saved LoRA selection.")
    return frozenset(selected)


def restore_discovery_cases(db, session, fresh, cases, metadata, rows, keys, target):
    """Restore opened comparison identity and scope, even when a candidate ID still exists."""
    by_id = {row.identity: row for row in rows}
    restored = set()
    records = db.execute(
        "SELECT case_id, data FROM votes WHERE session=? OR (?=0 AND complete=1) "
        "ORDER BY session=? DESC, session, case_id",
        (session, int(fresh), session),
    )
    for identity, data in records:
        if identity in restored:
            continue
        saved = json.loads(data)
        name = saved["target_lora"]
        if target and name.casefold() != target.casefold():
            continue
        images = saved["display_to_output"].values()
        if any(image["output_id"] not in by_id for image in images):
            continue
        variants = [(image["target_weight"], by_id[image["output_id"]]) for image in images]
        if len(variants) < 2 or len({keys[row.identity] for _, row in variants}) != 1:
            continue
        kind = saved.get("comparison_kind", "exact")
        if kind not in ("exact", "relaxed", "stack"):
            continue
        if any(
            (weight is None and any(entry.name == name for entry in row.stack))
            or (weight is not None and not any(entry.name == name and entry.weight == weight for entry in row.stack))
            for weight, row in variants
        ):
            continue
        variants.sort(key=lambda item: (item[0] is None, -(item[0] or 0), item[1].identity))
        case = name, variants
        if case_id(case) != identity:
            continue
        shared = ()
        if kind == "stack":
            common = set.intersection(*(set(row.stack) for _, row in variants))
            available = tuple(entry.name for entry in variants[0][1].stack if entry in common and entry.weight > 0)
            shared = tuple(saved.get("comparison_shared", available))
            if not shared or not set(shared).issubset(available):
                continue
        elif not any(weight is not None and weight > 0 for weight, _ in variants):
            continue
        cases[identity] = case
        metadata[identity] = discovery.case_info(case, keys, kind, shared)
        restored.add(identity)


def prepare_review(
    path,
    session,
    cases,
    reviewed,
    limit,
    fresh,
    discovery_info=None,
    *,
    rows=(),
    keys=None,
    target=None,
    priority_reasons=None,
    check_create=None,
    application_id=REVIEW_DB_APP,
):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(review_connection(path, create=True, check_create=check_create)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        app = db.execute("PRAGMA application_id").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if (app, version) == (0, 0) and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            db.execute(f"PRAGMA application_id={application_id}")
            db.execute(f"PRAGMA user_version={REVIEW_DB_VERSION}")
            db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, queue TEXT NOT NULL)")
            db.execute("""CREATE TABLE votes (
                session TEXT NOT NULL, case_id TEXT NOT NULL, data TEXT NOT NULL,
                revision INTEGER NOT NULL, complete INTEGER NOT NULL,
                last_action TEXT, PRIMARY KEY (session, case_id)
            )""")
            db.execute("CREATE INDEX votes_completed ON votes (complete, case_id)")
        elif (app, version) != (application_id, REVIEW_DB_VERSION):
            raise ValueError("Unrecognized review database; existing state was left untouched.")
        if discovery_info is not None and keys is not None:
            restore_discovery_cases(db, session, fresh, cases, discovery_info, rows, keys, target)
        saved = db.execute("SELECT queue FROM sessions WHERE id=?", (session,)).fetchone()
        own = dict(db.execute("SELECT case_id, complete FROM votes WHERE session=?", (session,)))
        if not fresh:
            reviewed.update(
                row[0]
                for row in db.execute("SELECT DISTINCT case_id FROM votes WHERE complete=1 AND session!=?", (session,))
            )
        pending = {key: case for key, case in cases.items() if key not in reviewed and not own.get(key)}
        prior = json.loads(saved[0]) if saved else []
        if discovery_info is not None:
            seen = {
                discovery_info[key]["query"]
                for key in reviewed | {key for key, complete in own.items() if complete}
                if key in discovery_info
            }
            unique_pending = {}

            def preference(key):
                return key not in own, discovery_info[key]["kind"] != "exact", key

            for key in sorted(pending, key=preference):
                query = discovery_info[key]["query"]
                if key in own or query not in seen:
                    unique_pending[key] = pending[key]
                    seen.add(query)
            pending = unique_pending
        unavailable = sum(key not in cases for key in prior)
        # A partial row never overrides completed history. Completed rows in
        # the current batch can still be revisited while that batch is active.
        queue = [key for key in prior if key in cases and (key in pending or own.get(key))]
        if limit is not None and not any(key in pending for key in queue):
            # Start the next capped batch without charging old completions to its limit.
            queue.clear()
        prior_ids = set(queue)
        if discovery_info is None:
            queue.extend(key for key in order_cases(pending) if key not in prior_ids)
        else:
            ranked, reasons = discovery.rank_cases(
                pending, discovery_info, discovery_history(db, session, fresh), explain=queue
            )
            if priority_reasons is not None:
                priority_reasons.update(reasons)
            # Restore every opened slot at its saved position among the retained cases.
            pinned = {index: key for index, key in enumerate(queue) if key in own}
            fixed = set(pinned.values())
            remaining = [key for key in ranked if key not in fixed]
            unseen = iter(remaining)
            queue = [
                pinned[index] if index in pinned else next(unseen) for index in range(len(pinned) + len(remaining))
            ]
        queue = queue[:limit]
        db.execute(
            "INSERT INTO sessions VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET queue=excluded.queue",
            (session, canonical(queue)),
        )
    excluded = sum(key not in pending and key not in prior_ids for key in cases)
    return queue, excluded, unavailable, any(key in pending for key in queue)


def discovery_history(db, session, fresh):
    rows = db.execute(
        "SELECT case_id, data FROM votes WHERE complete=1 AND (?=0 OR session=?) ORDER BY session, case_id",
        (int(fresh), session),
    )
    return [(identity, json.loads(data)) for identity, data in rows]


def new_record(identity, case):
    target, variants = case
    shuffled = list(variants)
    random.SystemRandom().shuffle(shuffled)
    return {
        "case_id": identity,
        "target_lora": target,
        "display_to_output": {
            chr(65 + i): {"output_id": row.identity, "target_weight": weight, "target_removed": weight is None}
            for i, (weight, row) in enumerate(shuffled)
        },
        "answers": {key: {"choice": None, "revealed_before_vote": None} for key in VOTE_CHOICES},
        "note": "",
        "revealed": False,
    }


def case_companions(case, info=None):
    if info and info["kind"] == "stack":
        return [[name, False] for name in info["shared"]]
    target, variants = case
    return [[item.name, item.weight == 0] for item in variants[0][1].stack if item.name != target]


def case_view(case, record, revision, index, total, images, info=None, priority_reason=None):
    target, variants = case
    baseline = variants[0][1]
    by_id = {row.identity: (weight, row) for weight, row in variants}
    labels = record["display_to_output"]
    if target != record["target_lora"] or {entry["output_id"] for entry in labels.values()} != by_id.keys():
        raise ValueError("Saved case no longer matches the current output set.")
    previews, details = [], []
    for label, saved in sorted(labels.items()):
        weight, row = by_id[saved["output_id"]]
        if weight != saved["target_weight"] or (weight is None) != saved["target_removed"]:
            raise ValueError("Saved case no longer matches the current target weights.")
        url = f"/images/{record['case_id']}/{label}.png"
        images[url] = row.image
        previews.append({"label": label, "url": url})
        if record["revealed"]:
            details.append(
                {
                    "label": label,
                    "file": row.image.name,
                    "target_weight": weight if weight is not None else "removed",
                    "stack": [[item.name, item.weight, item.digest] for item in row.stack],
                    "controls": {
                        key: row.settings["request"].get(key)
                        for key in ("seed", "sampler_id", "width_px", "height_px", "guidance", "steps")
                    },
                }
            )
    settings = None
    if record["revealed"]:
        request = {key: value for key, value in baseline.settings["request"].items() if key != "prompt"}
        settings = {"target": target, "images": details, "settings": {**baseline.settings, "request": request}}
    return {
        "index": index,
        "total": total,
        "case": {
            "id": record["case_id"],
            "target": target,
            "prompt": baseline.settings["request"]["prompt"],
            "companions": case_companions(case, info),
            "discovery_kind": info["kind"] if info else "exact",
            "priority_reason": priority_reason,
            "images": previews,
        },
        "state": {
            "answers": {
                question: answer
                if answer["choice"] != "set"
                else {
                    "choice": "set",
                    "revealed_before_vote": answer["revealed_before_vote"],
                    "selected": [
                        label for label, saved in sorted(labels.items()) if saved["output_id"] in answer["selected"]
                    ],
                }
                for question, answer in record["answers"].items()
            },
            "note": record["note"],
            "revealed": record["revealed"],
            "revision": revision,
        },
        "details": settings,
    }


def stored_record(db, session, identity):
    stored = db.execute(
        "SELECT data, revision, complete, last_action FROM votes WHERE session=? AND case_id=?",
        (session, identity),
    ).fetchone()
    return (json.loads(stored[0]), *stored[1:]) if stored else None


def parse_action(action):
    keys = {"case_id", "revision", "kind", "note"}
    if not isinstance(action, dict) or action.get("kind") not in ("answer", "reveal", "note"):
        raise ValueError("Invalid review action.")
    if action["kind"] == "answer":
        keys |= {"question", "choice"}
        if action.get("choice") == "set":
            keys.add("selected")
    if (
        action.keys() != keys
        or not isinstance(action["case_id"], str)
        or type(action["revision"]) is not int
        or not isinstance(action["note"], str)
        or len(action["note"]) > 400
    ):
        raise ValueError("Review action does not match this queue.")
    identity = action["case_id"]
    encoded = canonical(action)
    return identity, encoded


def apply_discovery_action(record, revision, action, companions):
    if action["revision"] != revision:
        raise ValueError("This case changed in another tab. Reload to see the saved answers.")
    if action["kind"] == "answer":
        question, choice = action["question"], action["choice"]
        if (
            not isinstance(question, str)
            or question not in VOTE_CHOICES
            or not isinstance(choice, str)
            or choice not in (record["display_to_output"].keys() | VOTE_CHOICES[question] | {"set"})
        ):
            raise ValueError("Invalid answer for this question.")
        if choice == "none_visible" and not any(not inactive for _, inactive in companions):
            raise ValueError("None visible requires an active companion LoRA.")
        answer = {"choice": choice, "revealed_before_vote": record["revealed"]}
        if choice == "set":
            labels = record["display_to_output"]
            if not valid_selection(action["selected"], labels):
                raise ValueError("Select one or more images from this case.")
            answer["offered"] = [image["output_id"] for _, image in sorted(labels.items())]
            answer["selected"] = [labels[label]["output_id"] for label in sorted(action["selected"])]
        record["answers"][question] = answer
    elif action["kind"] == "reveal":
        record["revealed"] = True
    record["note"] = action["note"]
    revision += 1
    complete = all(answer["choice"] is not None for answer in record["answers"].values())
    return revision, complete


def build_cases(rows, target=None):
    """Use the original pilot's exact and exploratory Discovery candidates."""
    cases, metadata = {}, {}
    keys = {row.identity: discovery.comparison_key(row) for row in rows}
    for case in comparisons(rows, target):
        identity = case_id(case)
        cases[identity] = case
        metadata[identity] = discovery.case_info(case, keys)
    for case, kind, shared in discovery.extra_cases(rows, keys, target):
        identity = case_id(case)
        if identity not in cases:
            cases[identity] = case
            metadata[identity] = discovery.case_info(case, keys, kind, shared)
    return cases, metadata, keys
