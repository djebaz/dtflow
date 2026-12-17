"""Build a local blind-review gallery from committed DTFlow image sidecars."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import random
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
from threading import Thread
import time
import uuid
import webbrowser

if __package__:
    from . import lora_stack_refine as refine
    from .lora_stack_results import QUESTIONS, Followups, summarize_votes
else:
    import lora_stack_refine as refine
    from lora_stack_results import QUESTIONS, Followups, summarize_votes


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
SCAN_CACHE_NAME = "lora-stack-pilot-scan-cache.jsonl"
SCAN_CACHE_VERSION = 1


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


def outputs(state, counts, progress, previous_cache, refreshed_cache):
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
                if entry is None:
                    request = json.loads(raw_request)
                    if any(
                        key == "config_file" and value.startswith(refine.PREFIX)
                        for key, value in request.get("resolution_evidence", [])
                    ):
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
                yield row
            except (KeyError, TypeError, ValueError, OSError, AttributeError, OverflowError):
                counts["incomplete"] += 1
            finally:
                progress()


def scan_progress(counts):
    interactive = sys.stdout.isatty()
    interval = 0.25 if interactive else 5
    last = time.monotonic()
    previous = ""

    def update(*, done=False):
        nonlocal last, previous
        now = time.monotonic()
        if not done and now - last < interval:
            return
        processed, total = counts["successful"], counts.get("scan_total")
        if total is None:
            return
        percent = processed * 100 // total if total else 100
        line = f"  {percent}% · {processed:,} / {total:,} attempts · {counts['usable']:,} usable images"
        if interactive:
            print("\r" + line.ljust(len(previous)), end="\n" if done else "", flush=True)
        elif line != previous:
            print(line, flush=True)
        last, previous = now, line

    return update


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


VOTE_STEM = "dtflow-lora-pilot-votes"
VOTE_NAME = re.compile(rf"{VOTE_STEM}(?:-[a-z0-9-]+)?(?: ?\([0-9]+\))*\.json", re.IGNORECASE)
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


def validate_answers(answers, labels):
    if not isinstance(answers, dict) or answers.keys() != VOTE_CHOICES.keys():
        raise ValueError("invalid question set")
    for key, answer in answers.items():
        if not isinstance(answer, dict) or answer.keys() != {"choice", "revealed_before_vote"}:
            raise ValueError("invalid answer fields")
        choice, revealed = answer["choice"], answer["revealed_before_vote"]
        if choice is None:
            if revealed is not None:
                raise ValueError("unanswered question has a reveal flag")
        elif choice not in (labels.keys() | VOTE_CHOICES[key]) or type(revealed) is not bool:
            raise ValueError("invalid choice or reveal flag")


def read_votes(path):
    """Validate a schema-2 export before using its case identities or answers."""
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("expected a local regular file")
        data = json.loads(local_path(path).read_text(encoding="utf-8-sig"))
        if type(data["schema_version"]) is not int or data["schema_version"] != 2:
            raise ValueError("expected vote schema 2")
        if not isinstance(data["cases"], list) or not data["cases"]:
            raise ValueError("expected a non-empty case list")
        seen, reviewed = set(), set()
        for item in data["cases"]:
            target, identity = item["target_lora"], item["case_id"]
            if not isinstance(target, str) or not target or identity in seen:
                raise ValueError("missing target or duplicate case ID")
            labels = item["display_to_output"]
            if not isinstance(labels, dict) or set(labels) not in ({"A", "B"}, {"A", "B", "C"}):
                raise ValueError("invalid display labels")
            output_ids = set()
            for entry in labels.values():
                output, weight, removed = entry["output_id"], entry["target_weight"], entry["target_removed"]
                if not isinstance(output, str) or not output or output in output_ids:
                    raise ValueError("invalid or duplicate output ID")
                if type(removed) is not bool or removed != (weight is None):
                    raise ValueError("invalid removal status")
                if not removed and (type(weight) not in (int, float) or not math.isfinite(weight) or weight < 0):
                    raise ValueError("invalid target weight")
                output_ids.add(output)
            if identity != stable_case_id(target, output_ids):
                raise ValueError("case ID does not match target and output IDs")
            answers = item["answers"]
            validate_answers(answers, labels)
            if not isinstance(item.get("note", ""), str):
                raise ValueError("invalid note")
            seen.add(identity)
            if all(answer["choice"] is not None for answer in answers.values()):
                reviewed.add(identity)
        return reviewed
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        # Malformed JSON or values may contain private text; report only known-safe details.
        reason = str(exc) if type(exc) is ValueError else "unreadable file or invalid vote structure"
        raise ValueError(f"{path.name}: {reason}") from None


def reviewed_cases(directory):
    reviewed = set()
    if directory.exists():
        for path in sorted(directory.iterdir()):
            if VOTE_NAME.fullmatch(path.name):
                reviewed.update(read_votes(path))
    return reviewed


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


def require_ignored_output(destination):
    checkout = next((p for p in destination.parents if (p / ".git").exists()), None)
    if checkout is None:
        return
    relative = destination.relative_to(checkout).as_posix()
    # Inspect the checkout's actual index and ignore rules, not an alternate index
    # or worktree inherited from a Git hook or another caller.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    command = ["git", "-C", str(checkout), "--literal-pathspecs"]
    tracked = subprocess.run(
        [*command, "ls-files", "-z", "--", relative],
        env=env,
        capture_output=True,
        check=True,
    )
    ignored = subprocess.run(
        ["git", "-C", str(checkout), "check-ignore", "-q", "--", relative],
        env=env,
        capture_output=True,
        check=False,
    )
    if tracked.stdout or ignored.returncode != 0:
        raise ValueError(f"{destination.name}: output paths inside a Git checkout must be ignored and untracked.")


def check_scan_cache(path):
    if path.resolve() != path or path.is_symlink():
        raise ValueError("redirected scan cache")
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("scan cache is not a private regular file")
    require_ignored_output(path)


def load_scan_cache(path, state):
    """Return a cache signature and valid records, or disable caching if unsafe."""
    try:
        check_scan_cache(path)
        signature = {
            "version": SCAN_CACHE_VERSION,
            "state": os.path.normcase(str(state)),
            # A change in the standalone scanner also invalidates its validation results.
            "scanner": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        }
    except (OSError, ValueError, subprocess.SubprocessError):
        print("Scan cache unavailable; scanning without cache.", flush=True)
        return None, None
    try:
        with path.open("rb") as stream:
            header = json.loads(stream.readline(65536))
            if not isinstance(header, dict) or any(header.get(key) != value for key, value in signature.items()):
                return signature, None
            body = stream.read()
        if hashlib.sha256(body).hexdigest() != header.get("sha256"):
            return signature, None
        records = json.loads(body)
        if not isinstance(records, dict) or any(
            not isinstance(entry, dict)
            or not isinstance(entry.get("fingerprint"), list)
            or len(entry["fingerprint"]) != 3
            for entry in records.values()
        ):
            return signature, None
        return signature, records
    except (OSError, ValueError, TypeError, RecursionError):
        return signature, None


def write_scan_cache(path, signature, records):
    pending = path.with_name(f".lora-stack-pilot-cache-{uuid.uuid4().hex}.tmp")
    try:
        check_scan_cache(path)
        require_ignored_output(pending)
        path.parent.mkdir(parents=True, exist_ok=True)
        body = canonical(records).encode("utf-8")
        header = canonical({**signature, "sha256": hashlib.sha256(body).hexdigest()}).encode("utf-8")
        stream = pending.open("xb")
        try:
            with stream:
                stream.write(header + b"\n")
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        print("Could not refresh the scan cache safely; continuing without saving it.", flush=True)


def gallery_destination(output_dir, state):
    requested = Path(os.path.abspath(output_dir))
    directory = local_path(requested)
    default_state = local_path(Path(".dtflow"))
    if (
        any(part.casefold() == ".dtflow" for path in (requested, directory) for part in path.parts)
        or directory.is_relative_to(state)
        or directory.is_relative_to(default_state)
    ):
        raise ValueError("The gallery cannot be written inside .dtflow or the selected state directory.")
    destination = directory / "index.html"
    if destination.is_symlink() or destination.resolve() != destination:
        raise ValueError("The gallery file must not be redirected.")
    if destination.exists() and (not destination.is_file() or destination.stat().st_nlink != 1):
        raise ValueError("The gallery file must be a regular file with no other hard links.")
    for path in {requested / "index.html", destination}:
        require_ignored_output(path)
    return destination


REVIEW_DB_NAME = "lora-stack-pilot-review.sqlite3"
REVIEW_DB_VERSION = 1
REVIEW_DB_APP = 0x44544652  # DTFR


def review_connection(path, *, create=False, read_only=False):
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = path.with_name(path.name + suffix)
        if candidate.is_symlink() or candidate.resolve() != candidate:
            raise ValueError("Redirected review state is not supported.")
        if candidate.exists() and (not candidate.is_file() or candidate.stat().st_nlink != 1):
            raise ValueError("Review state must use regular, unlinked files.")
        if create:
            require_ignored_output(candidate)
    mode = "ro" if read_only else "rwc" if create else "rw"
    return sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=5)


def prepare_review(path, session, cases, reviewed, limit, fresh):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(review_connection(path, create=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        app = db.execute("PRAGMA application_id").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if (app, version) == (0, 0) and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            db.execute(f"PRAGMA application_id={REVIEW_DB_APP}")
            db.execute(f"PRAGMA user_version={REVIEW_DB_VERSION}")
            db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, queue TEXT NOT NULL)")
            db.execute("""CREATE TABLE votes (
                session TEXT NOT NULL, case_id TEXT NOT NULL, data TEXT NOT NULL,
                revision INTEGER NOT NULL, complete INTEGER NOT NULL,
                last_action TEXT, PRIMARY KEY (session, case_id)
            )""")
            db.execute("CREATE INDEX votes_completed ON votes (complete, case_id)")
        elif (app, version) != (REVIEW_DB_APP, REVIEW_DB_VERSION):
            raise ValueError("Unrecognized review database; existing state was left untouched.")
        saved = db.execute("SELECT queue FROM sessions WHERE id=?", (session,)).fetchone()
        own = dict(db.execute("SELECT case_id, complete FROM votes WHERE session=?", (session,)))
        if not fresh:
            reviewed.update(
                row[0]
                for row in db.execute("SELECT DISTINCT case_id FROM votes WHERE complete=1 AND session!=?", (session,))
            )
        pending = {key: case for key, case in cases.items() if key not in reviewed and not own.get(key)}
        prior = json.loads(saved[0]) if saved else []
        unavailable = sum(key not in cases for key in prior)
        # A partial row never overrides completed history. Completed rows in
        # the current batch can still be revisited while that batch is active.
        queue = [key for key in prior if key in cases and (key in pending or own.get(key))]
        if limit is not None and not any(key in pending for key in queue):
            # Start the next capped batch without charging old completions to its limit.
            queue.clear()
        prior_ids = set(queue)
        queue.extend(key for key in order_cases(pending) if key not in prior_ids)
        queue = queue[:limit]
        db.execute(
            "INSERT INTO sessions VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET queue=excluded.queue",
            (session, canonical(queue)),
        )
    excluded = sum(key not in pending and key not in prior_ids for key in cases)
    return queue, excluded, unavailable, any(key in pending for key in queue)


def gallery(destination, token):
    data = canonical({"save_token": token, "vote_directory": str(destination.parent)}).replace("<", "\\u003c")
    template = Path(__file__).with_name("lora_stack_pilot.html").read_text(encoding="utf-8")
    html = template.replace("<!-- CASE_DATA -->", data).encode("utf-8")
    destination.write_bytes(html)
    return html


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


def case_companions(case):
    target, variants = case
    return [[item.name, item.weight == 0] for item in variants[0][1].stack if item.name != target]


def case_view(case, record, revision, index, total, images):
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
            "companions": case_companions(case),
            "images": previews,
        },
        "state": {
            "answers": record["answers"],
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


def open_gallery_browser(url):
    try:
        if webbrowser.open(url):
            return
    except (OSError, webbrowser.Error):
        pass
    print("Could not open the default browser. Open the printed gallery URL manually.", flush=True)


def serve_gallery(review_path, session, queue, cases, html, token, *, open_browser, state, fresh=False, rows=()):
    images = {}
    positions = {key: i for i, key in enumerate(queue)}
    result_positions = {key: i + 1 for key, i in positions.items()}
    by_output = {row.identity: row for row in rows}
    catalog = Followups(rows, {case[0] for case in cases.values()})
    config_dir = review_path.parent / "refinement-configs"
    try:
        require_ignored_output(config_dir)
        config_allowed = True
    except (ValueError, subprocess.CalledProcessError):
        config_allowed = False

    def attempts_connection():
        path = state / "attempts.sqlite3"
        if local_path(path) != path:
            raise ValueError("Redirected attempts database is not supported.")
        return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)

    def refinement_records(db):
        # Experimental positional answers remain in the old table untouched; they are not evidence.
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='refinements_keyed' AND type='table'").fetchone():
            return {}
        return {
            identity: json.loads(data)
            for identity, data in db.execute("SELECT case_id, data FROM refinements_keyed WHERE session=?", (session,))
        }

    def joined_case(identity, record):
        target = record["target_lora"]
        labels = record["display_to_output"]
        if set(labels) not in ({"A", "B"}, {"A", "B", "C"}):
            return None
        output_ids = {item["output_id"] for item in labels.values()}
        if len(output_ids) != len(labels) or stable_case_id(target, output_ids) != identity:
            return None
        variants = []
        for item in labels.values():
            row, weight = by_output.get(item["output_id"]), item["target_weight"]
            if row is None or item["target_removed"] != (weight is None):
                return None
            variants.append((weight, row))
        variants.sort(key=lambda variant: (variant[0] is not None, variant[0]), reverse=True)
        weight, base = variants[0]
        index = next((i for i, item in enumerate(base.stack) if item.name == target), None)
        if index is None or weight is None or weight <= 0:
            return None
        for weight, row in variants:
            target_entry = () if weight is None else (replace(base.stack[index], weight=weight),)
            if row.key != base.key or row.stack != base.stack[:index] + target_entry + base.stack[index + 1 :]:
                return None
        return target, variants

    def companion_count(identity, record):
        case = cases.get(identity)
        if case is None or case[0] != record["target_lora"]:
            return None
        expected = {(row.identity, weight, weight is None) for weight, row in case[1]}
        saved = {
            (image["output_id"], image["target_weight"], image["target_removed"])
            for image in record["display_to_output"].values()
        }
        if saved != expected:
            return None
        return sum(not inactive for _, inactive in case_companions(case))

    def results():
        with closing(review_connection(review_path, read_only=True)) as db:
            db.execute("BEGIN")
            summary = summarize_votes(db, session, positions=result_positions, companion_count=companion_count)
            records = dict(db.execute("SELECT case_id, data FROM votes WHERE session=? AND complete=1", (session,)))
            refinements = refinement_records(db)
        targets = {}
        for entry in sorted(summary["completed"], key=lambda item: not item["blind"]):
            target = entry["target"]
            directional = entry["blind"] and entry["comparison"] == "different_image"
            previous = targets.get(target)
            if previous and (
                previous["id"] in refinements
                or (entry["id"] not in refinements and (previous["step"] is not None or not directional))
            ):
                continue
            case = joined_case(entry["id"], json.loads(records[entry["id"]]))
            base = case[1][0][1] if case else None
            stack = [[lora.name, lora.weight] for lora in base.stack if lora.name != target] if base else None
            item = {**entry, "step": None, "stack": stack}
            if base is not None:
                request = base.settings["request"]
                item["settings"] = {
                    "engine": refine.engine_name(base.settings["backend"]),
                    **{key: request[key] for key in ("model_id", "seed", "width_px", "height_px", "sampler_id")},
                }
            if directional and case is not None:
                item["step"] = "directional"
            item["can_refine"] = case is not None
            test = refinements.get(entry["id"])
            if case is not None:
                hints = [entry["weights"].get(entry["answers"][q]) if entry["blind"] else None for q in QUESTIONS]
                if test and refine.pending_question(test) is None:
                    plan, _ = refine.next_plan(case, catalog, test)
                    item["action"] = (
                        "View result"
                        if plan is None
                        else "Prepare commands"
                        if any(not variant["output"] for variant in plan)
                        else "Vote"
                    )
                elif test:
                    item["action"] = (
                        "Refresh saved images"
                        if test.get("waiting")
                        else "Prepare commands"
                        if test.get("missing")
                        else "Resume vote"
                        if test["answers"]
                        else "Vote"
                    )
                else:
                    plan = refine.variant_plan(case, catalog, hints)
                    item["action"] = (
                        "Refresh saved images"
                        if any(row and not row.image.is_file() for _, row in plan)
                        else "Prepare commands"
                        if any(row is None for _, row in plan)
                        else "Vote"
                    )
            if test:
                complete = [run for run in [*test.get("history", []), test] if refine.pending_question(run) is None]
                finding = next(
                    (run for run in reversed(complete) if not run["exploratory"]), complete[-1] if complete else None
                )
                if finding:
                    weights = {
                        question: None if pick is None else "Removed" if pick["weight"] is None else pick["weight"]
                        for question, pick in refine.picks(finding).items()
                    }
                    item["refinement"] = {"weights": weights, "controlled": not finding["exploratory"]}
                item["refinement_count"] = len(complete)
            if previous is None or item["step"] is not None or test:
                targets[target] = item
        for target in {case[0] for case in cases.values()} - targets.keys():
            targets[target] = {"target": target, "can_refine": False}
        return {**summary, "targets": [targets[key] for key in sorted(targets)], "pass_id": session[:8], "fresh": fresh}

    def refinement_action(action):
        if not isinstance(action, dict):
            raise ValueError("Invalid refinement action.")
        kind, identity = action.get("kind"), action.get("case_id")
        if (
            kind not in ("open", "next", "refresh", "prepare", "explore", "answer")
            or not isinstance(identity, str)
            or not re.fullmatch(r"[a-f0-9]{20}", identity)
        ):
            raise ValueError("Invalid refinement action.")
        with closing(review_connection(review_path)) as db, db, closing(attempts_connection()) as source:
            db.execute("BEGIN IMMEDIATE")
            saved = stored_record(db, session, identity)
            if saved is None or not saved[2]:
                raise ValueError("Complete the original discovery case first.")
            record = saved[0]
            case = joined_case(identity, record)
            if case is None:
                raise ValueError("The original reference images or controls are no longer available.")
            target, original = case
            baseline = original[0][1]
            db.execute(
                "CREATE TABLE IF NOT EXISTS refinements_keyed (session TEXT NOT NULL, case_id TEXT NOT NULL,"
                " data TEXT NOT NULL, PRIMARY KEY (session, case_id))"
            )
            stored = db.execute(
                "SELECT data FROM refinements_keyed WHERE session=? AND case_id=?", (session, identity)
            ).fetchone()
            if stored:
                test = json.loads(stored[0])
                replayed_next = (
                    kind == "next" and test.get("history") and action.get("test_id") == test["history"][-1]["id"]
                )
                if kind != "open" and action.get("test_id") != test["id"] and not replayed_next:
                    raise ValueError("This refinement changed in another tab. Close it and reopen the card.")
                if not replayed_next and kind in ("open", "next") and refine.pending_question(test) is None:
                    plan, reason = refine.next_plan(case, catalog, test)
                    if plan is None:
                        return {"finished": True, "reason": reason, "test_id": test["id"]}
                    history = test.pop("history", [])
                    # Previously linked generations remain tied to their old config names.
                    for index, variant in enumerate(test["variants"]):
                        if variant["output"] not in by_output:
                            variant.setdefault("config", refine.config_name(test["id"], index))
                    for variant in plan[:2]:
                        previous = next(item for item in test["variants"] if item["output"] == variant["output"])
                        if "config" in previous:
                            variant["config"] = previous["config"]
                    test = {
                        "id": uuid.uuid4().hex,
                        "variants": plan,
                        "answers": {},
                        "order": None,
                        "exploratory": False,
                        "history": [*history, test],
                    }
            else:
                if kind != "open":
                    raise ValueError("Open the refinement from its card first.")
                labels, answers = record["display_to_output"], record["answers"]
                hints = [
                    labels.get(answers[q]["choice"], {}).get("target_weight")
                    if answers[q]["revealed_before_vote"] is False
                    else None
                    for q in QUESTIONS
                ]
                plan = refine.variant_plan(case, catalog, hints)
                test = {
                    "id": uuid.uuid4().hex,
                    "variants": [{"weight": weight, "output": row.identity if row else None} for weight, row in plan],
                    "answers": {},
                    "order": None,
                    "exploratory": False,
                }
            if kind == "answer" and test["order"] is None:
                raise ValueError("Open the ready blind comparison before answering.")

            def available(attempt, weight):
                paths = json.loads(attempt[3])
                if not isinstance(paths, list) or len(paths) != 2:
                    return None
                image, sidecar = (local_path(Path(path)) for path in paths)
                root = state / "outputs"
                if local_path(root) != root or not all(path.is_relative_to(root) for path in (image, sidecar)):
                    return None
                if image.suffix.lower() != ".png" or not image.is_file() or not sidecar.is_file():
                    return None
                request = json.loads(attempt[2])
                if dict(request.get("resolution_evidence", [])).get("source") != "cli":
                    return None
                row, _ = read_output(attempt[0], attempt[1], request, image, sidecar)
                expected = tuple(
                    replace(item, weight=weight) if item.name == target else item for item in baseline.stack
                )
                wanted = [(item.name, item.digest, item.weight) for item in expected]
                actual = [(item.name, item.digest, item.weight) for item in row.stack]
                if (
                    actual != wanted
                    or row.settings["request"] != baseline.settings["request"]
                    or row.settings["backend"] != baseline.settings["backend"]
                ):
                    return None
                return row, row.key != baseline.key or row.stack != expected

            columns = "attempt_id, backend_id, request_json, artifacts_json"
            raw = source.execute(
                "SELECT request_json FROM attempts WHERE attempt_id=?", (baseline.identity.rsplit(":", 1)[0],)
            ).fetchone()
            located, missing, commands, existing_commands = [], [], [], []
            blocked = None
            planned_outputs = {variant["output"] for variant in test["variants"]}
            for weight, row in original:
                if (
                    not test.get("history")
                    and row.identity not in planned_outputs
                    and (local_path(row.image) != row.image or not row.image.is_file())
                ):
                    missing.append({"weight": weight, "reference": True})
                    blocked = "Restore the missing saved reference; this pilot will not regenerate it."
            target_asset = next(item for item in baseline.stack if item.name == target)
            alternatives = {}
            for index, variant in enumerate(test["variants"]):
                weight, output = variant["weight"], variant["output"]
                name = variant.get("config", refine.config_name(test["id"], index))
                row = by_output.get(output)
                found = (
                    (row, variant.get("exploratory", False))
                    if row is not None and local_path(row.image) == row.image and row.image.is_file()
                    else None
                )
                if found is None and (output is None or output not in by_output):
                    candidates = source.execute(
                        f"""SELECT {columns} FROM attempts WHERE state='succeeded'
                        AND (? IS NULL OR attempt_id=?) AND EXISTS (
                            SELECT 1 FROM json_each(request_json, '$.resolution_evidence') AS evidence
                            WHERE json_extract(evidence.value, '$[0]')='config_file'
                            AND json_extract(evidence.value, '$[1]')=?
                        ) ORDER BY attempt_id""",
                        (output and output.rsplit(":", 1)[0], output and output.rsplit(":", 1)[0], name),
                    )
                    for attempt in candidates:
                        try:
                            candidate = available(attempt, weight)
                        except (KeyError, OSError, TypeError, ValueError):
                            continue
                        if candidate and (not found or (found[1] and not candidate[1])):
                            found = candidate
                        if found and not found[1]:
                            break
                located.append(found)
                if found:
                    continue
                missing.append({"weight": weight, "reference": output is not None})
                if output is not None:
                    blocked = "Restore the missing saved reference; this pilot will not regenerate it."
                    continue
                example = catalog.examples.get((baseline.settings["backend"], target, target_asset.digest, weight))
                if example is not None and local_path(example.image) == example.image and example.image.is_file():
                    alternatives[index] = example
                path = config_dir / name
                try:
                    if not raw or not config_allowed or local_path(path) != path:
                        raise ValueError("A safe ignored config directory or original request is unavailable.")
                    content, command = refine.config_command(
                        json.loads(raw[0]), target, weight, baseline.settings["backend"], state, path
                    )
                    if path.exists() and (not path.is_file() or path.read_bytes() != content):
                        raise ValueError("A different config already exists and will not be overwritten.")
                    if kind == "prepare":
                        commands.append((path, content, command))
                    elif path.is_file() and path.read_bytes() == content:
                        existing_commands.append(command)
                except ValueError as exc:
                    blocked = str(exc)
            can_explore = bool(missing) and len(alternatives) == len(missing) and test["order"] is None
            if kind == "explore" and can_explore:
                for index, row in alternatives.items():
                    located[index] = (row, True)
                    test["variants"][index]["exploratory"] = True
                missing.clear()
                blocked = None
                can_explore = False
            if commands and not blocked:
                config_dir.mkdir(exist_ok=True)
                for path, content, _ in commands:
                    try:
                        with path.open("xb") as stream:
                            stream.write(content)
                    except FileExistsError:
                        if local_path(path) != path or not path.is_file() or path.read_bytes() != content:
                            raise ValueError("A different config already exists; it was not overwritten.") from None
            if not missing and test["order"] is None:
                test["order"] = random.SystemRandom().sample(range(len(located)), len(located))
                test["exploratory"] = (
                    any(found[1] for found in located)
                    or len({found[0].settings["request"]["prompt"] for found in located}) != 1
                )
                for index, (variant, found) in enumerate(zip(test["variants"], located, strict=True)):
                    variant["output"] = found[0].identity
                    if variant["output"] not in by_output:
                        variant.setdefault("config", refine.config_name(test["id"], index))
            test["missing"] = bool(missing)
            test["waiting"] = bool(missing and (commands or existing_commands or blocked))
            answers = test["answers"]
            if kind == "answer":
                question, choice = action.get("question"), action.get("choice")
                if missing or question not in refine.QUESTIONS or not isinstance(choice, str):
                    raise ValueError("The refinement is not ready for this answer.")
                allowed = {chr(65 + i) for i in range(len(located))} | refine.NON_IMAGE
                if question == "prompt_fidelity":
                    allowed.add("none_fit")
                else:
                    allowed.add("none_useful")
                if choice not in allowed:
                    raise ValueError("Invalid refinement choice.")
                if question == refine.pending_question(test):
                    answers[question] = choice
                elif answers.get(question) != choice:
                    raise ValueError("An answer changed in another tab. Refresh the refinement.")
            db.execute(
                "INSERT INTO refinements_keyed VALUES (?, ?, ?) ON CONFLICT(session, case_id) DO UPDATE SET data=excluded.data",
                (session, identity, canonical(test)),
            )
        previews = []
        question = refine.pending_question(test)
        if kind != "answer" and question is None:
            return {"finished": True, "reason": "Both refinement answers are already saved.", "test_id": test["id"]}
        prompts, companion_context = {}, {}
        if not missing and question is not None:
            for i, index in enumerate(test["order"]):
                label = chr(65 + i)
                url = f"/refinement-images/{test['id']}/{label}.png"
                row = located[index][0]
                images[url] = row.image
                previews.append({"label": label, "url": url})
                prompts[label] = row.settings["request"]["prompt"]
                companion_context[label] = [item.name for item in row.stack if item.name != target and item.weight != 0]
        shared_prompt = next(iter(prompts.values())) if len(set(prompts.values())) == 1 else None
        return {
            "images": previews,
            "missing": missing,
            "question": question,
            "saved_answers": answers,
            "shared_prompt": shared_prompt,
            "different_prompts": prompts if shared_prompt is None else {},
            "companions": companion_context,
            "exploratory": test["exploratory"],
            "commands": (
                [command for _, _, command in commands]
                or (existing_commands if len(existing_commands) == len(missing) else [])
                if missing and not blocked
                else []
            ),
            "blocked": blocked,
            "engine": refine.engine_name(baseline.settings["backend"]),
            "test_id": test["id"],
            "can_explore": can_explore,
        }

    def open_case(position):
        with closing(review_connection(review_path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if position is None:
                complete = {
                    row[0] for row in db.execute("SELECT case_id FROM votes WHERE session=? AND complete=1", (session,))
                }
                position = next((i for i, key in enumerate(queue) if key not in complete), len(queue))
            if position == len(queue):
                return {"index": position, "total": len(queue), "case": None}
            identity = queue[position]
            saved = stored_record(db, session, identity)
            if saved is None:
                record = new_record(identity, cases[identity])
                db.execute("INSERT INTO votes VALUES (?, ?, ?, 0, 0, NULL)", (session, identity, canonical(record)))
                revision = 0
            else:
                record, revision, _, _ = saved
            return case_view(cases[identity], record, revision, position, len(queue), images)

    def save_action(action):
        keys = {"case_id", "revision", "kind", "note"}
        if not isinstance(action, dict) or action.get("kind") not in ("answer", "reveal", "note"):
            raise ValueError("Invalid review action.")
        if action["kind"] == "answer":
            keys |= {"question", "choice"}
        if (
            action.keys() != keys
            or not isinstance(action["case_id"], str)
            or action["case_id"] not in positions
            or type(action["revision"]) is not int
            or not isinstance(action["note"], str)
            or len(action["note"]) > 400
        ):
            raise ValueError("Review action does not match this queue.")
        identity = action["case_id"]
        encoded = canonical(action)
        with closing(review_connection(review_path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = stored_record(db, session, identity)
            if saved is None:
                raise ValueError("Open the case before voting.")
            record, revision, _, last_action = saved
            # A lost response can be retried verbatim. An older or different
            # request must never replace a newer answer from another tab.
            if encoded != last_action:
                if action["revision"] != revision:
                    raise ValueError("This case changed in another tab. Reload to see the saved answers.")
                if action["kind"] == "answer":
                    question, choice = action["question"], action["choice"]
                    if (
                        not isinstance(question, str)
                        or question not in VOTE_CHOICES
                        or not isinstance(choice, str)
                        or choice not in (record["display_to_output"].keys() | VOTE_CHOICES[question])
                    ):
                        raise ValueError("Invalid answer for this question.")
                    if choice == "none_visible" and not any(
                        not inactive for _, inactive in case_companions(cases[identity])
                    ):
                        raise ValueError("None visible requires an active companion LoRA.")
                    record["answers"][question] = {"choice": choice, "revealed_before_vote": record["revealed"]}
                elif action["kind"] == "reveal":
                    record["revealed"] = True
                record["note"] = action["note"]
                revision += 1
                complete = all(answer["choice"] is not None for answer in record["answers"].values())
                db.execute(
                    "UPDATE votes SET data=?, revision=?, complete=?, last_action=? WHERE session=? AND case_id=?",
                    (canonical(record), revision, int(complete), encoded, session, identity),
                )
            return case_view(cases[identity], record, revision, positions[identity], len(queue), images)

    class Server(ThreadingHTTPServer):
        allow_reuse_address = False
        allow_reuse_port = False
        # Let any in-flight save complete its cleanup on shutdown.
        daemon_threads = False

    class Handler(BaseHTTPRequestHandler):
        timeout = 8

        def log_message(self, _format, *_args):
            pass

        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            super().end_headers()

        def start_response(self, status, content_type, length):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.end_headers()

        def reply(self, status, **body):
            content = canonical(body).encode("utf-8")
            self.start_response(status, "application/json; charset=utf-8", len(content))
            self.wfile.write(content)

        def allowed_request(self, *, post=False):
            origins = self.headers.get_all("Origin", [])
            return (
                self.headers.get_all("Host") == [host]
                and (origins == [origin] or (not post and not origins))
                and self.headers.get("Sec-Fetch-Site") in (None, "none", "same-origin")
            )

        def valid_token(self):
            supplied = self.headers.get_all("X-DTFlow-Session", [])
            return len(supplied) == 1 and secrets.compare_digest(supplied[0].encode("utf-8"), token.encode("ascii"))

        def do_GET(self):
            if not self.allowed_request():
                self.reply(403, error="Open the printed loopback URL directly.")
            elif self.path in ("/", "/index.html"):
                self.start_response(200, "text/html; charset=utf-8", len(html))
                self.wfile.write(html)
            elif self.path == "/results":
                if not self.valid_token():
                    self.reply(403, error="Reopen the current gallery URL.")
                    return
                try:
                    summary = results()
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
                    self.reply(500, error="Could not summarize the saved review. Check the output directory and retry.")
                else:
                    self.reply(200, **summary)
            elif (route := re.fullmatch(r"/case(?:\?index=([0-9]{1,9}))?", self.path)) is not None:
                if not self.valid_token():
                    self.reply(403, error="Reopen the current gallery URL.")
                    return
                position = int(route[1]) if route[1] is not None else None
                if position is not None and position > len(queue):
                    self.reply(404, error="Case not found.")
                    return
                try:
                    case = open_case(position)
                except ValueError as exc:
                    self.reply(409, error=str(exc))
                except (OSError, sqlite3.Error):
                    self.reply(500, error="Could not open the saved review. Check the output directory and retry.")
                else:
                    self.reply(200, **case)
            elif (path := images.get(self.path)) is not None:
                try:
                    if local_path(path) != path or not path.is_file():
                        raise OSError
                    stream = path.open("rb")
                except (OSError, ValueError):
                    self.reply(404, error="The selected image is no longer available.")
                    return
                with stream:
                    self.start_response(200, "image/png", os.fstat(stream.fileno()).st_size)
                    shutil.copyfileobj(stream, self.wfile)
            else:
                self.reply(404, error="Not found.")

        def do_POST(self):
            if not self.allowed_request(post=True):
                self.reply(403, error="Save requests must come from this gallery.")
                return
            if self.path not in ("/save-votes", "/refine"):
                self.reply(404, error="Not found.")
                return
            if not self.valid_token():
                self.reply(403, error="Gallery session expired. Reopen the current gallery URL.")
                return
            lengths = self.headers.get_all("Content-Length", [])
            if (
                self.headers.get("Transfer-Encoding") is not None
                or self.headers.get_all("Content-Type") != ["application/json"]
                or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,9}", lengths[0])
            ):
                self.reply(400, error="Expected a bounded JSON request.")
                return
            size = int(lengths[0])
            if not 0 < size <= 8192:
                self.reply(413, error="Vote request exceeds the 8 KiB limit.")
                return
            try:
                raw = self.rfile.read(size)
                if len(raw) != size:
                    raise ValueError
                action = json.loads(raw)
            except (OSError, ValueError, TypeError, RecursionError):
                self.reply(400, error="Votes do not match this gallery or the answers are invalid.")
                return
            try:
                saved = refinement_action(action) if self.path == "/refine" else save_action(action)
            except ValueError as exc:
                self.reply(409, error=str(exc))
                return
            except (OSError, sqlite3.Error):
                self.reply(500, error="Could not write votes. Check the output directory and its permissions.")
                return
            self.reply(200, **saved)

    with Server(("127.0.0.1", 0), Handler) as server:
        host = f"127.0.0.1:{server.server_port}"
        origin = f"http://{host}"
        url = f"{origin}/"
        print(f"Open gallery: {url}\nPress Ctrl+C in this terminal to stop the server.", flush=True)
        if open_browser:
            try:
                Thread(target=open_gallery_browser, args=(url,), daemon=True).start()
            except RuntimeError:
                print("Could not start the browser launcher. Open the printed gallery URL manually.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopping the local gallery server.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state", type=Path, default=Path(".dtflow"), help="DTFlow state directory (default: ./.dtflow)"
    )
    parser.add_argument("--target", help="exact LoRA identifier (case-insensitive)")
    parser.add_argument("--limit", type=int, metavar="N", help="cap the review queue (default: no cap)")
    parser.add_argument("--no-open", action="store_true", help="do not open the gallery in the default browser")
    parser.add_argument(
        "-r",
        "--ignore-history",
        action="store_true",
        help="do not read local vote exports; allow previously reviewed cases",
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        default=Path("tmp/lora-stack-pilot"),
        metavar="DIR",
        help="write or replace DIR/index.html (default: ./tmp/lora-stack-pilot/)",
    )
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    counts = Counter()
    try:
        state = local_path(args.state)
        destination = gallery_destination(args.output_dir, state)
        if args.ignore_history:
            print("Skipping vote history (--ignore-history).", flush=True)
            reviewed = set()
        else:
            print("Reading local vote history…", flush=True)
            reviewed = reviewed_cases(destination.parent)
        print("Scanning DTFlow attempts…", flush=True)
        scan_start = time.monotonic()
        cache_path = destination.with_name(SCAN_CACHE_NAME)
        signature, previous_cache = load_scan_cache(cache_path, state)
        refreshed_cache = {} if signature is not None else None
        progress = scan_progress(counts)
        try:
            rows = list(outputs(state, counts, progress, previous_cache or {}, refreshed_cache))
        finally:
            progress(done=True)
        print(
            f"Scan completed in {time.monotonic() - scan_start:.2f} s · "
            f"{counts['cache_hits']:,} cache hits · {counts['successful'] - counts['cache_hits']:,} rows reprocessed.",
            flush=True,
        )
        if refreshed_cache is not None and refreshed_cache != previous_cache:
            write_scan_cache(cache_path, signature, refreshed_cache)
        print("Selecting cases…", flush=True)
        unique = {}
        for case in comparisons(rows, args.target):
            unique.setdefault(case_id(case), case)
        total = len(unique)
        print(
            f"Successful attempts: {counts['successful']}; usable: {counts['usable']}; "
            f"missing images: {counts['missing_image']}; missing sidecars: {counts['missing_sidecar']}; "
            f"incomplete or unsupported metadata: {counts['incomplete']}; "
            f"outside scope: {counts['out_of_scope']}."
        )
        if not unique:
            print("Selected 0 cases across 0 targets; no exact recorded-setting cases found, no gallery written.")
            return 0
        session = (
            uuid.uuid4().hex
            if args.ignore_history
            else hashlib.sha256(
                canonical([os.path.normcase(str(state)), (args.target or "").casefold(), args.limit]).encode("utf-8")
            ).hexdigest()
        )
        review_path = destination.with_name(REVIEW_DB_NAME)
        queue, excluded, unavailable, unfinished = prepare_review(
            review_path, session, unique, reviewed, args.limit, args.ignore_history
        )
        print(f"Excluded {excluded} reviewed cases.", flush=True)
        if unavailable:
            print(f"{unavailable} saved queue cases are no longer available; their votes were kept.", flush=True)
        if not unfinished:
            print("No unfinished cases in this review queue; opening the gallery for Results.")
        targets = len({unique[key][0] for key in queue})
        print("Writing gallery…", flush=True)
        token = secrets.token_urlsafe(32)
        html = gallery(destination, token)
        print(
            f"Queued {len(queue)} of {total} cases across {targets} distinct targets.\nGallery file: {destination}",
            flush=True,
        )
        serve_gallery(
            review_path,
            session,
            queue,
            unique,
            html,
            token,
            open_browser=not args.no_open,
            state=state,
            fresh=args.ignore_history,
            rows=rows,
        )
    except (OSError, sqlite3.Error, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Could not build gallery: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
