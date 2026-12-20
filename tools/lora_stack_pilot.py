"""Build a local blind-review gallery from committed DTFlow image sidecars."""

import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import closing, nullcontext
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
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
from threading import Event, Lock, Thread
import time
from urllib.parse import parse_qs
import uuid
import webbrowser

if __package__:
    from . import lora_stack_discovery as discovery
    from . import lora_stack_refine as refine
    from .lora_stack_results import QUESTIONS, summarize_votes
else:
    import lora_stack_discovery as discovery
    import lora_stack_refine as refine
    from lora_stack_results import QUESTIONS, summarize_votes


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
# Bump only for format changes or changes to cached extraction, normalization, or eligibility.
# Version 1 entries were validated against script hashes, not a shared compatibility contract.
SCAN_CACHE_VERSION = 2
MIN_GENERATED_REFINEMENT_GAP = Decimal("0.08")
REFINEMENT_GRID = (0, 0.2, 0.5, 0.8, 1)
PREFERRED_REFINEMENT_MIDPOINTS = {0.25: 0.2, 0.75: 0.8}
REFINEMENT_ANCHORS = (0.5, 1)
REFINEMENT_COVERAGE = ((0.2, 0.3, 0.2), (0.7, 0.8, 0.8))
CLOUD_KEY_DISPATCH_NOTICE = "No image was sent to DT+. Set DRAWTHINGS_API_KEY before starting the pilot."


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


def asset_identity_digest(assets):
    fields = ("backend_id", "origin", "identifier", "sha256", "size", "family")
    return hashlib.sha256(canonical([[asset[key] for key in fields] for asset in assets]).encode("utf-8")).hexdigest()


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


def eligible_weights(weights):
    return all(weight is None or 0 <= weight <= refine.MAX_STACK_WEIGHT for weight in weights)


def eligible_plan(plan):
    return eligible_weights(slot["weight"] for slot in plan["variants"])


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
            if not isinstance(labels, dict) or set(labels) not in ({"A", "B"}, {"A", "B", "C"}, {"A", "B", "C", "D"}):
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


class PilotHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False
    allow_reuse_port = False
    # Let any in-flight save complete its cleanup on shutdown.
    daemon_threads = False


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
):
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


def gallery(destination, token):
    data = canonical({"save_token": token, "vote_directory": str(destination.parent)}).replace("<", "\\u003c")
    template = Path(__file__).with_name("lora_stack_pilot.html").read_text(encoding="utf-8")
    tokens_path = Path(__file__).resolve().parents[1] / "src/dtflow/resources/styles/tokens.json"
    tokens = json.loads(tokens_path.read_text(encoding="utf-8"))
    html = re.sub(r"\$\{((?:color|type|size)\.\w+)\}", lambda match: tokens[match[1]], template)
    copy_icon = (tokens_path.parents[1] / "images/gallery/copy.svg").read_text(encoding="utf-8").strip()
    html = html.replace("<!-- COPY_ICON -->", copy_icon).replace("<!-- CASE_DATA -->", data).encode("utf-8")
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


def open_gallery_browser(url):
    try:
        if webbrowser.open(url):
            return
    except (OSError, webbrowser.Error):
        pass
    print("Could not open the default browser. Open the printed gallery URL manually.", flush=True)


def serve_gallery(
    review_path,
    session,
    queue,
    cases,
    html,
    token,
    *,
    open_browser,
    state,
    fresh=False,
    rows=(),
    log_enabled=False,
    diagnostic_dev=False,
    discovery_info=None,
    comparison_keys=None,
    priority_reasons=None,
    listener=None,
    lora_names=(),
    lora_selection=None,
):
    images = {}
    changing_scope = Event()
    action_lock = Lock()

    def selection_view():
        return {
            "names": lora_names,
            "checked": "".join("1" if lora_selection is None or name in lora_selection else "0" for name in lora_names),
        }

    def save_lora_selection(action):
        if not isinstance(action, dict) or set(action) != {"checked"}:
            raise ValueError("Invalid LoRA selection.")
        checked = action["checked"]
        if not isinstance(checked, str) or len(checked) != len(lora_names) or set(checked) - {"0", "1"}:
            raise ValueError("The LoRA list changed. Reopen it before applying your choices.")
        if checked == selection_view()["checked"]:
            return False
        with launch_lock:
            if any(worker.is_alive() for worker in workers.values()):
                raise ValueError("Wait for the current batch before changing the LoRA selection.")
            selected = set(lora_selection or ()).difference(lora_names)
            selected.update(name for name, enabled in zip(lora_names, checked, strict=True) if enabled == "1")
            with closing(review_connection(review_path)) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS pilot_results_preferences (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
                db.execute(
                    "INSERT INTO pilot_results_preferences VALUES ('lora_selection', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (canonical(sorted(selected)),),
                )
            changing_scope.set()
        return True

    def record(event_name, *, level=logging.INFO, **data):
        if log_enabled:
            from dtflow.diagnostics import event

            event(logging.getLogger("dtflow.pilot"), f"pilot.{event_name}", level=level, data=data)

    def record_failure(event_name, exc, **data):
        if not log_enabled:
            return
        # The exception text may contain paths, prompts, or provider data. Keep only fixed diagnostic fields.
        trace = exc.__traceback__
        while trace and trace.tb_next:
            trace = trace.tb_next
        if trace:
            data.update(function=trace.tb_frame.f_code.co_name, line=trace.tb_lineno)
        if isinstance(exc, sqlite3.Error):
            data.update(
                sqlite_code=getattr(exc, "sqlite_errorcode", None),
                sqlite_name=getattr(exc, "sqlite_errorname", None),
            )
        elif isinstance(exc, OSError):
            data.update(errno=exc.errno, winerror=getattr(exc, "winerror", None))
        record(event_name, level=logging.ERROR, error_type=type(exc).__name__, **data)

    discovery_info = discovery_info or {}
    comparison_keys = comparison_keys or {row.identity: discovery.comparison_key(row) for row in rows}
    if priority_reasons is None:
        with closing(review_connection(review_path, read_only=True)) as db:
            _, priority_reasons = discovery.rank_cases(
                (),
                discovery_info,
                discovery_history(db, session, fresh),
                explain=(key for key in queue if key in discovery_info),
            )

    positions = {key: i for i, key in enumerate(queue)}
    result_positions = {key: i + 1 for key, i in positions.items()}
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

    # Freeze one exact recorded context per target for this gallery. A grade is
    # scoped to the context identity, not to the LoRA name or discovery verdict.
    pending_anchors = {}
    with closing(review_connection(review_path, read_only=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='refinement_threshold_pending'").fetchone():
            pending_anchors = {
                context: json.loads(data).get("anchor")
                for context, data in db.execute(
                    "SELECT context, data FROM refinement_threshold_pending WHERE session=?", (session,)
                )
            }

    def describe_context(row, index):
        entry = row.stack[index]
        asset = replace(entry, weight=0)
        stack = row.stack[:index] + row.stack[index + 1 :]
        context = hashlib.sha256(
            canonical([row.key, index, repr(asset), [repr(item) for item in stack]]).encode()
        ).hexdigest()
        return entry.name, row, index, asset, stack, context

    selected = {}
    contexts = {}
    by_context = {}
    for identity, (target, original) in cases.items():
        if discovery_info.get(identity, {}).get("kind") == "stack":
            continue
        _, base = original[0]
        descriptor = describe_context(base, next(i for i, item in enumerate(base.stack) if item.name == target))
        context = descriptor[-1]
        contexts[identity] = descriptor
        by_context.setdefault(context, identity)
        previous = selected.get(target)
        prefer = context in pending_anchors and (
            previous is None or contexts[previous][-1] not in pending_anchors or pending_anchors[context] == identity
        )
        if previous is None or prefer:
            selected[target] = identity

    # A companion can have valid discovery evidence even if it never headed a
    # discovery case in this exact stack. Give that projection a stable identity.
    attribution = {}
    for row in rows:
        for index, entry in enumerate(row.stack):
            if entry.weight <= 0:
                continue
            descriptor = describe_context(row, index)
            context = descriptor[-1]
            if context not in by_context:
                identity = "d-" + context
                contexts[identity] = descriptor
                by_context[context] = identity
            attribution[row.identity, index] = context

    by_output = {row.identity: row for row in rows}
    rows_by_settings = defaultdict(list)
    for row in rows:
        rows_by_settings[comparison_keys[row.identity]].append(row)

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
        return sum(not inactive for _, inactive in case_companions(case, discovery_info.get(identity)))

    def discovery_signals(db):
        signals = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
        signed = defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))
        answered_sets = defaultdict(list)
        for identity, data in db.execute("SELECT case_id, data FROM votes WHERE session=?", (session,)):
            record = json.loads(data)
            companion_total = companion_count(identity, record)
            if companion_total is None or discovery_info.get(identity, {}).get("kind", "exact") != "exact":
                # These votes rank Discovery comparisons but cannot attribute an effect to one LoRA.
                continue
            target, original = cases[identity]
            by_label = record["display_to_output"]
            outputs = {row.identity: row for _, row in original}
            for question in QUESTIONS:
                answer = record["answers"][question]
                if answer["revealed_before_vote"] is not False:
                    continue
                is_set = answer["choice"] == "set"
                if is_set:
                    selected = set(answer["selected"])
                    picks = [(output, output in selected) for output in answer["offered"] if output in outputs]
                    weights = {row.identity: weight for weight, row in original}
                    answered_sets[contexts[identity][-1]].append(
                        {
                            "case": identity,
                            "question": question,
                            "outputs": [
                                {"output": output, "weight": weights[output], "passed": passed}
                                for output, passed in picks
                            ],
                        }
                    )
                else:
                    picked = by_label.get(answer["choice"])
                    picks = ((picked["output_id"], True),) if picked else ()
                for output, passed in picks:
                    row = outputs[output]
                    for index, entry in enumerate(row.stack):
                        context = attribution.get((row.identity, index))
                        if context is None:
                            continue
                        if question == "prompt_fidelity":
                            lane = "prompt"
                        elif entry.name == target:
                            lane = "plum"
                        else:
                            # A group failure cannot identify the failing companion or the target's own effect.
                            lane = "lavender" if passed else "companion_group"
                        key = (identity, row.identity)
                        if passed and (not is_set or question == "prompt_fidelity" or companion_total):
                            signals[context][lane][entry.weight].add(key)
                        if is_set and (question == "prompt_fidelity" or companion_total):
                            signed[context][lane][entry.weight][key] = passed
        return signals, signed, answered_sets

    criteria = ("prompt", "effect")
    choices = {"a": (True, False), "b": (False, True), "both": (True, True), "neither": (False, False), "uncertain": ()}
    grade_table = "refinement_thresholds"
    blockers = {}
    no_pair = "No untested positive weights remain in saved images."
    no_valid_weight = "No weight passed both criteria in this context. No further generation is suggested."
    max_refine_images = 10

    refinement_fine_enough = "Refinement is fine enough. New images require a weight difference of at least 0.08."

    def below_generation_gap(left, right):
        return (
            left is not None
            and right is not None
            and abs(Decimal(str(right)) - Decimal(str(left))) < MIN_GENERATED_REFINEMENT_GAP
        )

    def narrow_plan(plan):
        slots = plan["variants"]
        if len(slots) == 2:
            return below_generation_gap(slots[0]["weight"], slots[1]["weight"])
        return any(
            below_generation_gap(slot["weight"], other["weight"])
            for index, slot in enumerate(slots)
            for other in slots[index + 1 :]
            if slot["output"] is None or other["output"] is None
        )

    def threshold_records(db, *, include_history=False):
        records = defaultdict(dict)
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (grade_table,)).fetchone():
            for context, pair, data in db.execute(
                "SELECT context, pair, data FROM refinement_thresholds WHERE session=?", (session,)
            ):
                record = json.loads(data)
                if include_history or (
                    eligible_weights(record["weights"]) and (lora_selection is None or context in by_context)
                ):
                    records[context][pair] = record
        return records

    def candidates(identity):
        _, base, index, asset, stack, _ = contexts[identity]
        variants = {}
        for row in rows_by_settings[comparison_keys[base.identity]]:
            if row.stack == stack:
                weight = None
            elif (
                len(row.stack) == len(stack) + 1
                and row.stack[:index] + row.stack[index + 1 :] == stack
                and replace(row.stack[index], weight=0) == asset
            ):
                weight = row.stack[index].weight
            else:
                continue
            current = variants.get(weight)
            if current is not None and current.identity <= row.identity:
                continue
            # Check disk only for a matching candidate that could win this weight.
            if local_path(row.image) == row.image and row.image.is_file():
                variants[weight] = row
        return variants

    def judgments(record):
        if "answers" in record:
            return record["answers"]
        # Legacy single-question records remain evidence for that question only.
        return {record["criterion"]: {"choice": record["choice"], "exploratory": record.get("exploratory", False)}}

    def pending_criterion(records, pair, plan=None):
        answers = judgments(records[pair]) if pair in records else {}
        slots = plan.get("grade_slots") if plan else None
        return next(
            (criterion for criterion in criteria if criterion not in answers and (slots is None or slots[criterion])),
            None,
        )

    def evidence(records):
        grades = {}
        for record in records.values():
            for criterion, answer in judgments(record).items():
                if answer.get("exploratory"):
                    continue
                if "graded" in answer:
                    selected = set(answer.get("selected", []))
                    for i in answer["graded"]:
                        marks = grades.setdefault((criterion, record["weights"][i]), set())
                        if answer["choice"] == "set":
                            marks.add(chr(65 + i) in selected)
                else:
                    values = choices[answer["choice"]]
                    for i, weight in enumerate(record["weights"]):
                        marks = grades.setdefault((criterion, weight), set())
                        if values:
                            marks.add(values[i])
        return grades

    def status(grades, criterion, weight):
        marks = grades.get((criterion, weight))
        if criterion == "effect" and (weight is None or weight == 0):
            return "not applicable"
        if marks == {True}:
            return "accepted"
        if marks == {False}:
            return "rejected"
        return "untested" if marks is None else "uncertain"

    def estimate_support(signals, signed, records):
        support = defaultdict(lambda: defaultdict(dict))
        blocked = defaultdict(dict)
        for context, lanes in signals.items():
            prompt, lavender = lanes.get("prompt", {}), lanes.get("lavender", {})
            target = contexts[by_context[context]][0]
            grades = evidence(records.get(context, {}))
            marks = signed.get(context, {})
            for weight in (prompt.keys() | marks.get("prompt", {}).keys()) & lavender.keys():
                prompt_marks = marks.get("prompt", {}).get(weight, {})
                group_marks = marks.get("companion_group", {}).get(weight, {})
                lavender_marks = marks.get("lavender", {}).get(weight, {})
                if False in prompt_marks.values():
                    blocked[context][weight] = (
                        "Conflicting Discovery prompt judgments" if prompt.get(weight) else "Discovery prompt rejected"
                    )
                    continue
                if any(False in grades.get((criterion, weight), ()) for criterion in criteria):
                    blocked[context][weight] = "Direct refinement rejected at least one criterion"
                    continue
                allowed_prompt, allowed_effect = prompt.get(weight, set()), lavender[weight]
                if prompt_marks or lavender_marks or group_marks:
                    rejected = {output for (_, output), passed in group_marks.items() if not passed}
                    joint = {output for _, output in allowed_prompt} & {output for _, output in allowed_effect}
                    if not (joint - rejected):
                        blocked[context][weight] = (
                            "Companion effects rejected on the matching output"
                            if joint
                            else "No saved output passed both Discovery questions"
                        )
                        continue
                    joint -= rejected
                    allowed_prompt = {key for key in allowed_prompt if key[1] in joint}
                    allowed_effect = {key for key in allowed_effect if key[1] in joint}
                support[target][weight][context] = {
                    "prompt": sorted(allowed_prompt),
                    "lavender": sorted(allowed_effect),
                    "plum": sorted(lanes.get("plum", {}).get(weight, ())),
                }
        return support, blocked

    def unique_images(sources):
        return len({output for _, output in sources})

    def projection(identity, records, variants, signals, support, signed, blocked, answered_sets):
        target, base, _, _, stack, context = contexts[identity]
        grades = evidence(records)
        weights = (
            set(variants)
            | {weight for _, weight in grades}
            | {weight for counts in signals.values() for weight in counts}
            | {weight for counts in signed.values() for weight in counts}
        )
        stops = {
            lane: sorted(
                weight
                for (key, weight), marks in grades.items()
                if key == criterion and weight is not None and False in marks
            )
            for lane, criterion in (("prompt", "prompt"), ("lavender", "effect"))
        }
        for lane in ("prompt", "plum"):
            rejected = {weight for weight, marks in signed.get(lane, {}).items() if False in marks.values()}
            stops[lane] = sorted(set(stops.get(lane, [])) | rejected)
        estimate = [
            {"weight": weight, "local": context in contexts_at_weight, "contexts": contexts_at_weight}
            for weight, contexts_at_weight in sorted(support.items())
        ]
        estimated = [
            item["weight"]
            for item in estimate
            if item["local"]
            and not all(status(grades, criterion, item["weight"]) == "accepted" for criterion in criteria)
        ]
        points = [
            {"weight": weight, **{criterion: status(grades, criterion, weight) for criterion in criteria}}
            for weight in sorted(weights, key=lambda value: (value is None, value))
        ]
        return {
            "id": identity,
            "target": target,
            "stack": [[item.name, item.weight] for item in stack],
            "model": base.settings["request"]["model_id"],
            "settings": base.settings,
            "points": points,
            "discovery_signals": {
                lane: [(weight, unique_images(sources)) for weight, sources in sorted(counts.items())]
                for lane, counts in signals.items()
            },
            "discovery_stops": stops,
            "discovery_context": context[:12],
            "discovery_answered_sets": answered_sets,
            "discovery_set_details": [
                {"lane": lane, "weight": weight, "case": case, "output": output, "passed": passed}
                for lane, counts in sorted(signed.items())
                for weight, marks in sorted(counts.items())
                for (case, output), passed in sorted(marks.items())
            ],
            "discovery_estimate_blocks": sorted(blocked.items()),
            "estimated_weights": estimated,
            "estimate_support": estimate,
            "judgments": list(records.values()),
        }

    def grid_entries(db):
        grids = defaultdict(dict)
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='refinement_batches'").fetchone():
            for (raw,) in db.execute(
                "SELECT slots FROM refinement_batches WHERE session=? AND EXISTS "
                "(SELECT 1 FROM json_each(slots) WHERE json_type(value, '$.grid')='object') ORDER BY rowid",
                (session,),
            ):
                for entry in json.loads(raw):
                    if grid := entry.get("grid"):
                        grids[grid["context"]][entry["weight"]] = entry
        return grids

    def grid_output(source, base, index, entry, *, saved_attempts=None):
        grid = entry["grid"]
        variant = {"weight": entry["weight"], "request_id": entry["request_id"], **grid}
        match = reconcile(source, base, index, variant, grid["config"], saved_attempts=saved_attempts)
        return match[0] if match and not match[1] else None

    def refinement_candidates(identity, records, source, grid, *, scanned=None, saved_attempts=None):
        _, base, index, _, _, _ = contexts[identity]
        variants = candidates(identity) if scanned is None else scanned
        # Controlled handoff outputs belong to this refinement context, not the discovery scan.
        for record in records.values():
            for variant in record.get("linked", []):
                weight = variant["weight"]
                if weight not in variants:
                    match = reconcile(source, base, index, variant, variant["config"], saved_attempts=saved_attempts)
                    if match and not match[1]:
                        variants[weight] = match[0]
        for weight, entry in grid.items():
            if (
                eligible_weights((weight,))
                and weight not in variants
                and (saved := grid_output(source, base, index, entry, saved_attempts=saved_attempts))
            ):
                variants[weight] = saved
        return variants

    def readiness(identity, variants, records, plan):
        _, base, _, _, _, context = contexts[identity]
        if obsolete_plan(plan, records):
            plan = None
        if plan:
            if not eligible_plan(plan):
                return {"notice": refine.STACK_WEIGHT_NOTICE}
            if not useful_plan(plan, records):
                return {"notice": no_pair}
            if plan.get("ready"):
                return {"action": "Vote on saved images"}
            if any(variant.get("request_id") for variant in plan["variants"]):
                return {"action": "View batch progress"}
            if all(variant["weight"] in variants for variant in plan["variants"]):
                return {"action": "Vote on saved images"}
            if narrow_plan(plan):
                return {
                    "notice": refinement_fine_enough,
                    "action": "Check for saved images",
                    "check_pair": plan["pair"],
                }
            if blocker := blockers.get(context):
                if blocker["recoverable"]:
                    return {
                        "notice": blocker["reason"],
                        "action": "Check for saved images",
                        "check_pair": plan["pair"],
                    }
                return {"notice": "Generation unavailable. " + blocker["reason"]}
            if any(variant.get("config") for variant in plan["variants"]):
                return {"action": "View commands"}
            return {"action": "View missing images"}
        weights, reason = refinement_offer(variants, records)
        if weights is not None:
            if all(weight in variants for weight in weights):
                return {"action": "Vote on saved images"}
            if refine.ENGINES.get(base.settings["backend"], (None, None))[1] != "cloud":
                return {"notice": "Generation unavailable. This recorded engine has no verified CLI handoff."}
            return {"action": "View missing images"}
        state = {"notice": reason}
        if (
            refine.ENGINES.get(base.settings["backend"], (None, None))[1] == "cloud"
            and confirmed_weights(evidence(records), variants)
            and boundary_weights(variants, records)[0] is not None
        ):
            state["explore_boundary"] = True
        return state

    result_orders = ("priority", "alphabetical")

    def get_result_order(db):
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='pilot_results_preferences'").fetchone():
            return "priority"
        row = db.execute("SELECT value FROM pilot_results_preferences WHERE key='order'").fetchone()
        return row[0] if row and row[0] in result_orders else "priority"

    def save_result_order(action):
        if not isinstance(action, dict) or set(action) != {"order"} or action["order"] not in result_orders:
            raise ValueError("Invalid Results order.")
        order = action["order"]
        with closing(review_connection(review_path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS pilot_results_preferences (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            db.execute(
                "INSERT INTO pilot_results_preferences VALUES ('order', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (order,),
            )
        return {"order": order}

    def card_readiness(identity, variants, records, plan, card):
        if obsolete_plan(plan, records):
            plan = None
        state = readiness(identity, variants, records, plan)
        action = state.get("action")
        if action == "Vote on saved images":
            weights = (
                [slot["weight"] for slot in plan["variants"]] if plan else refinement_offer(variants, records)[0] or []
            )
            estimates = set(card["estimated_weights"])
            grades = evidence(records)
            unresolved = {"untested"}
            positive = [weight for weight in weights if weight is not None and weight > 0]
            direct = [[status(grades, criterion, weight) for criterion in criteria] for weight in positive]
            if any(
                weight in estimates and any(mark in unresolved for mark in marks)
                for weight, marks in zip(positive, direct, strict=True)
            ):
                score, hint = 3, "Check an estimated Sweet Spot"
            elif any("accepted" in marks and any(mark in unresolved for mark in marks) for marks in direct):
                score, hint = 2, "Complete a partially judged weight"
            else:
                score, hint = 0, "Compare saved images"
            return {**state, "analysis_group": "vote", "analysis_priority": score, "analysis_hint": hint}
        if action == "View batch progress":
            group = "batch"
        elif action in ("View missing images", "View commands"):
            group = "missing"
        elif state.get("notice") in (no_pair, no_valid_weight, refinement_fine_enough):
            group = "complete"
        else:
            group = "blocked"
        return {**state, "analysis_group": group}

    def results(only_targets=None):
        started = time.monotonic()
        with review_lock:
            position_snapshot = result_positions.copy()
        with closing(review_connection(review_path, read_only=True)) as db:
            db.execute("BEGIN")
            order = get_result_order(db)
            summary = {}
            if only_targets is None:
                summary = summarize_votes(
                    db,
                    session,
                    positions=position_snapshot,
                    companion_count=companion_count,
                    eligible_cases=cases if lora_selection is not None else None,
                )
            signals, signed, answered_sets = discovery_signals(db)
            plans = {}
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='refinement_threshold_pending'").fetchone():
                plans = {
                    context: json.loads(data)
                    for context, data in db.execute(
                        "SELECT context, data FROM refinement_threshold_pending WHERE session=?", (session,)
                    )
                }
            records = threshold_records(db)
            grids = grid_entries(db)
        snapshot_done = time.monotonic()
        support, blocked = estimate_support(signals, signed, records)

        # For an unjudged LoRA, show its strongest discovery context.
        # Pending plans and existing judgments keep their own context.
        visible = dict(selected)
        scores = {target: (0, 0, 0) for target in visible}
        for context, lanes in signals.items():
            identity = by_context[context]
            target = contexts[identity][0]
            matches = [seen for seen in support[target].values() if context in seen]
            score = (
                sum(len(seen) for seen in matches),
                sum(bool(seen[context]["plum"]) for seen in matches),
                sum(unique_images(sources) for weights in lanes.values() for sources in weights.values()),
            )
            if score > scores.get(target, (0, 0, 0)):
                scores[target] = score
                visible[target] = identity
        for known in (records, plans):
            for context in known:
                if context not in by_context:
                    continue
                preferred = known[context].get("anchor") if known is plans else None
                identity = (
                    preferred if preferred in contexts and contexts[preferred][-1] == context else by_context[context]
                )
                visible[contexts[identity][0]] = identity
            for target, identity in selected.items():
                if contexts[identity][-1] in known:
                    visible[target] = identity
        targets = []
        projected = [
            (target, identity) for target, identity in visible.items() if only_targets is None or target in only_targets
        ]
        scanned = {identity: candidates(identity) for _, identity in projected}
        configs = set()
        for _, identity in projected:
            context = contexts[identity][-1]
            available = scanned[identity]
            configs.update(
                variant["config"]
                for judgment in records.get(context, {}).values()
                for variant in judgment.get("linked", [])
                if variant["weight"] not in available
            )
            configs.update(
                entry["grid"]["config"]
                for weight, entry in grids[context].items()
                if eligible_weights((weight,)) and weight not in available
            )
        # Review reads are closed before opening the attempts database or checking files.
        with closing(attempts_connection()) as source, source:
            source.execute("BEGIN")
            lookup_started = time.monotonic()
            saved_attempts = successful_attempts_by_config(source, configs)
            lookup_done = time.monotonic()
            for target, identity in projected:
                context = contexts[identity][-1]
                judgments = records.get(context, {})
                variants = refinement_candidates(
                    identity,
                    judgments,
                    source,
                    grids[context],
                    scanned=scanned[identity],
                    saved_attempts=saved_attempts,
                )
                card = projection(
                    identity,
                    judgments,
                    variants,
                    signals.get(context, {}),
                    support.get(target, {}),
                    signed.get(context, {}),
                    blocked.get(context, {}),
                    answered_sets.get(context, []),
                )
                card.update(card_readiness(identity, variants, judgments, plans.get(context), card))
                base = contexts[identity][1]
                card["grid_available"] = (
                    config_allowed
                    and refine.ENGINES.get(base.settings["backend"], (None, None))[1] == "cloud"
                    and any(weight not in variants and weight not in grids[context] for weight in REFINEMENT_GRID)
                )
                targets.append(card)
        finished = time.monotonic()
        record(
            "results.prepared",
            cards=len(targets),
            scoped=only_targets is not None,
            handoff_configs=len(configs),
            handoff_lookup_ms=round((lookup_done - lookup_started) * 1000),
            snapshot_ms=round((snapshot_done - started) * 1000),
            projection_ms=round((finished - snapshot_done) * 1000),
            elapsed_ms=round((finished - started) * 1000),
        )
        return {**summary, "targets": targets, "order": order, "pass_id": session[:8], "fresh": fresh}

    def untested_weight(grades, weight):
        return (
            weight is not None
            and weight > 0
            and any(status(grades, criterion, weight) == "untested" for criterion in criteria)
        )

    def confirmed_weights(grades, weights):
        return sorted(
            weight
            for weight in weights
            if weight is not None
            and weight > 0
            and all(status(grades, criterion, weight) == "accepted" for criterion in criteria)
        )

    def with_control(weights):
        return [0, *(weight for weight in weights if weight is not None and weight > 0)][:max_refine_images]

    def control_label(plan):
        if plan and plan.get("zero_control"):
            return next((chr(65 + i) for i, slot in enumerate(plan["variants"]) if slot["weight"] == 0), None)
        return None

    def refinement_offer(variants, records, *, explore=False):
        """Require explicit zero, fixed anchors and a low/high sample before stopping."""
        grades = evidence(records)
        known = set(variants) | {weight for _, weight in grades}
        tested = {weight for weight in known if weight and not untested_weight(grades, weight)}
        coverage = [weight for weight in REFINEMENT_ANCHORS if weight in variants or weight not in tested]
        complete = status(grades, "prompt", 0) != "untested" and set(REFINEMENT_ANCHORS) <= tested
        for lower, upper, default in REFINEMENT_COVERAGE:
            saved = {weight for weight in variants if weight is not None and lower <= weight <= upper}
            reviewed = {weight for weight in tested if lower <= weight <= upper}
            complete = complete and bool(reviewed)
            options = (reviewed & saved) or saved
            if options:
                coverage.append(min(options, key=lambda weight: (abs(weight - default), weight)))
            elif not reviewed:
                coverage.append(default)
        if not complete:
            return with_control(coverage), "Review zero, 0.5, 1 and at least one low and one high weight."

        if not confirmed_weights(grades, known):
            return None, no_valid_weight

        weights = sorted(weight for weight in variants if untested_weight(grades, weight))
        if weights:
            return with_control(weights), "Review untested positive weights from saved images."
        if explore:
            return boundary_weights(variants, records)
        return None, no_pair

    def useful_plan(plan, records):
        if plan["pair"] in records:
            return True
        grades = evidence(records)
        if plan.get("zero_control"):
            return any(plan["grade_slots"].values())
        return any(untested_weight(grades, slot["weight"]) for slot in plan["variants"])

    def obsolete_plan(plan, records):
        if plan is not None and not eligible_plan(plan):
            return not any(slot.get("request_id") for slot in plan["variants"])
        # Never discard a saved answer, dispatched request or prepared manual command.
        return (
            plan is not None
            and plan["pair"] not in records
            and not any(slot.get("request_id") or slot.get("config") for slot in plan["variants"])
            and (
                ("grade_slots" not in plan and (not plan.get("ready") or not useful_plan(plan, records)))
                or (plan.get("zero_control") and not plan.get("fixed_anchors") and not plan.get("ready"))
            )
        )

    def comparable_settings(output):
        # Older text-to-image records omit these optional fields. The CLI
        # materializes their None defaults; non-null values still must match.
        request = dict(output.settings["request"])
        for field in ("advanced", "num_frames", "pose_control", "start_image", "start_image_sha256"):
            if request.get(field) is None:
                request.pop(field, None)
        if isinstance(advanced := request.get("advanced"), dict) and advanced:
            # Older image records predate the optional video Shift controls.
            request["advanced"] = {
                key: value
                for key, value in advanced.items()
                if key not in ("shift", "resolution_dependent_shift") or value is not None
            }
            if not request["advanced"]:
                request.pop("advanced")
        return {**output.settings, "request": request}

    def linked_output(attempt, base, index, variant):
        paths = json.loads(attempt[3])
        if not isinstance(paths, list) or len(paths) != 2:
            raise ValueError("The attempt did not record one image and one sidecar.")
        image, sidecar = (local_path(Path(path)) for path in paths)
        root = state / "outputs"
        if local_path(root) != root or not all(path.is_relative_to(root) for path in (image, sidecar)):
            raise ValueError("The recorded artifacts are outside the original outputs folder.")
        if image.suffix.lower() != ".png" or not image.is_file():
            raise ValueError("The recorded PNG is missing or is not a regular file.")
        if sidecar.suffix.lower() != ".json" or not sidecar.is_file():
            raise ValueError("The recorded JSON sidecar is missing or is not a regular file.")
        request = json.loads(attempt[2])
        expected_source = refine.QUEUE_SOURCE if variant.get("request_id") else "cli"
        if dict(request.get("resolution_evidence", [])).get("source") != expected_source:
            raise ValueError("The attempt does not record the expected refinement submission.")
        if expected_source == refine.QUEUE_SOURCE:
            assets = request["prepared_assets"]
            if "asset_identity_digest" in variant:
                matches = asset_identity_digest(assets) == variant["asset_identity_digest"]
            else:
                # The earlier pilot did not allow receipt changes.
                matches = hashlib.sha256(canonical(assets).encode("utf-8")).hexdigest() == variant["receipt_digest"]
            if not matches:
                raise ValueError("The saved attempt does not use the recorded exact LoRA content.")
        with image.open("rb") as stream:
            if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                raise ValueError("The recorded image is not a PNG.")
        try:
            row, _ = read_output(attempt[0], attempt[1], request, image, sidecar)
        except (KeyError, OSError, TypeError, ValueError, OverflowError):
            raise ValueError("The sidecar does not validate against the saved attempt and final image.") from None
        expected = (
            base.stack[:index] + (replace(base.stack[index], weight=variant["weight"]),) + base.stack[index + 1 :]
        )
        wanted = [(item.name, item.digest, item.weight) for item in expected]
        actual = [(item.name, item.digest, item.weight) for item in row.stack]
        if actual != wanted:
            raise ValueError("The saved LoRA versions, order or weights do not match the pending pair.")
        observed, original = comparable_settings(row), comparable_settings(base)
        if observed["backend"] != original["backend"]:
            raise ValueError("The saved attempt used a different generation engine.")
        if observed["request"] != original["request"]:
            fields = sorted(
                key
                for key in observed["request"].keys() | original["request"].keys()
                if (key in observed["request"]) != (key in original["request"])
                or observed["request"].get(key) != original["request"].get(key)
            )
            raise ValueError("The saved request differs from the original in: " + ", ".join(fields) + ".")
        # Build is technical provenance, not a comparison control.
        differences = [
            label
            for key, label in (
                ("server", "server identity"),
                ("metadata_schema", "metadata schema"),
                ("effective", "effective controls"),
            )
            if observed[key] != original[key]
        ]
        if row.stack != expected:
            differences.append("wire LoRA identifiers")
        return row, bool(differences), differences

    def successful_attempts_by_config(source, names):
        """Read the scoped Results handoffs with one scan instead of one scan per config."""
        grouped = defaultdict(dict)
        if names:
            for name, *attempt in source.execute(
                """SELECT json_extract(evidence.value, '$[1]'), a.attempt_id, a.backend_id,
                          a.request_json, a.artifacts_json, a.state, a.request_id
                   FROM attempts AS a CROSS JOIN json_each(a.request_json, '$.resolution_evidence') AS evidence
                   WHERE a.state='succeeded' AND json_extract(evidence.value, '$[0]')='config_file'
                     AND json_extract(evidence.value, '$[1]') IN (SELECT value FROM json_each(?))
                   ORDER BY a.attempt_id""",
                (canonical(sorted(names)),),
            ):
                grouped[name][attempt[0]] = attempt
        return grouped

    def indexed_attempts(saved_attempts, name, variant):
        output = variant.get("output")
        wanted_attempt = output.rsplit(":", 1)[0] if output else None
        wanted_request = variant.get("request_id")
        for attempt in saved_attempts.get(name, {}).values():
            if wanted_attempt is not None and attempt[0] != wanted_attempt:
                continue
            if wanted_request is not None and attempt[5] != wanted_request:
                if "asset_identity_digest" not in variant:
                    continue
                evidence = json.loads(attempt[2]).get("resolution_evidence", [])
                if ["retry.automatic_of_request", wanted_request] not in evidence:
                    continue
            yield attempt[:5]

    def reconcile(source, base, index, variant, name, report=None, *, saved_attempts=None):
        output = variant.get("output")
        if saved_attempts is not None:
            attempts = indexed_attempts(saved_attempts, name, variant)
        else:
            attempts = source.execute(
                """SELECT attempt_id, backend_id, request_json, artifacts_json, state FROM attempts
                WHERE (? IS NULL OR attempt_id=?) AND (? IS NULL OR request_id=? OR EXISTS (
                    SELECT 1 FROM json_each(request_json, '$.resolution_evidence') AS retry
                    WHERE json_extract(retry.value, '$[0]')='retry.automatic_of_request'
                    AND json_extract(retry.value, '$[1]')=?
                )) AND EXISTS (
                    SELECT 1 FROM json_each(request_json, '$.resolution_evidence') AS evidence
                    WHERE json_extract(evidence.value, '$[0]')='config_file'
                    AND json_extract(evidence.value, '$[1]')=?
                ) ORDER BY attempt_id""",
                (
                    output and output.rsplit(":", 1)[0],
                    output and output.rsplit(":", 1)[0],
                    variant.get("request_id"),
                    variant.get("request_id"),
                    variant.get("request_id") if "asset_identity_digest" in variant else None,
                    name,
                ),
            )
        exploratory = None
        failed = unfinished = save_failed = unknown = False
        rejected = None
        for attempt in attempts:
            if attempt[4] != "succeeded":
                failed |= attempt[4] in {"failed", "cancelled", "stopped", "interrupted"}
                save_failed |= attempt[4] == "save_failed"
                unknown |= attempt[4] == "unknown"
                unfinished |= attempt[4] in {"queued", "running", "pending"}
                continue
            try:
                match = linked_output(attempt, base, index, variant)
            except (KeyError, OSError, TypeError, ValueError) as exc:
                rejected = str(exc) if type(exc) is ValueError else "The recorded artifacts could not be read."
                continue
            if not match[1]:
                return match
            if variant.get("request_id"):
                rejected = "Effective settings differ in " + ", ".join(match[2]) + "."
                continue
            exploratory = exploratory or match
        if report is not None and exploratory is None:
            if rejected:
                report.update(state="Not linked", message="Output found but not linked: " + rejected)
            elif unfinished:
                report.update(state="Waiting", message="Matching attempt has not reported success yet.")
            elif save_failed:
                report.update(state="Not linked", message="Matching attempt could not save its final image.")
            elif unknown:
                report.update(state="Not linked", message="Matching attempt's outcome is unknown.")
            elif failed:
                report.update(
                    state="Not linked", message="Matching attempt failed or stopped; no valid output was linked."
                )
            else:
                report.update(state="Waiting", message="No matching CLI attempt yet.")
        return exploratory

    def boundary_weights(variants, records):
        """Optionally explore accepted/rejected boundaries after initial coverage."""
        grades = evidence(records)
        positive = sorted(weight for weight in variants if weight is not None and weight > 0)
        confirmed = confirmed_weights(grades, positive)
        rejected = {
            weight
            for weight in positive
            if any(status(grades, criterion, weight) == "rejected" for criterion in criteria)
        }
        brackets = []
        for left, right in zip(positive, positive[1:], strict=False):
            if left in rejected and right in confirmed:
                brackets.append((left, right, right))
            elif left in confirmed and right in rejected:
                brackets.append((left, right, left))
        if not brackets:
            return None, no_pair

        tested = set(variants) | {weight for _, weight in grades}
        missing = []
        reference = brackets[0][2]
        for low, high, anchor in brackets:
            candidate = refine.intermediate(low, high, {}, tested | set(missing))
            preferred = [weight for weight in REFINEMENT_GRID if low < weight < high and weight not in tested]
            if candidate:
                weight = candidate[0]
                preferred.append(PREFERRED_REFINEMENT_MIDPOINTS.get(weight, weight))
            for weight in preferred:
                if (
                    len(missing) >= max_refine_images - 2
                    or weight <= 0
                    or not low < weight < high
                    or weight in tested
                    or weight in missing
                    or below_generation_gap(0, weight)
                    or below_generation_gap(anchor, weight)
                    or below_generation_gap(reference, weight)
                    or any(below_generation_gap(other, weight) for other in missing)
                ):
                    continue
                missing.append(weight)
        if missing:
            return with_control([reference, *missing]), "Explore the boundaries of usable weights."
        return None, refinement_fine_enough

    def threshold_action(action):
        if not isinstance(action, dict):
            raise ValueError("Invalid refinement action.")
        identity, kind = action.get("case_id"), action.get("kind")
        if (
            not isinstance(identity, str)
            or identity not in contexts
            or kind not in ("open", "refresh", "prepare", "start", "answer", "revote_prompt", "observe")
        ):
            raise ValueError("Open the refinement from its Results card.")
        target, base, index, _, stack, context = contexts[identity]
        with closing(review_connection(review_path)) as db, db, closing(attempts_connection()) as source:
            db.execute("BEGIN IMMEDIATE")
            all_records = threshold_records(db)
            records = all_records[context]
            grid = grid_entries(db)[context]
            variants = refinement_candidates(identity, records, source, grid)
            available = {row.identity: row for row in variants.values()}
            db.execute(
                "CREATE TABLE IF NOT EXISTS refinement_threshold_pending (session TEXT NOT NULL, "
                "context TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(session, context))"
            )
            row = db.execute(
                "SELECT data FROM refinement_threshold_pending WHERE session=? AND context=?", (session, context)
            ).fetchone()
            plan = json.loads(row[0]) if row else None

            def store(value):
                db.execute(
                    "INSERT INTO refinement_threshold_pending VALUES (?, ?, ?) "
                    "ON CONFLICT(session, context) DO UPDATE SET data=excluded.data",
                    (session, context, canonical(value)),
                )

            if kind == "open" and obsolete_plan(plan, records):
                db.execute("DELETE FROM refinement_threshold_pending WHERE session=? AND context=?", (session, context))
                plan = None
            if plan is not None and not eligible_plan(plan):
                raise ValueError(refine.STACK_WEIGHT_NOTICE)

            slot_status = []

            def locate(plan, *, frozen=False):
                located = []
                slot_status.clear()
                for slot, variant in enumerate(plan["variants"]):
                    output, weight = variant["output"], variant["weight"]
                    report = {"slot": slot, "weight": weight, "state": "Waiting", "message": "Matching image needed."}
                    saved = available.get(output) or by_output.get(output)
                    if variant.get("config"):
                        found = reconcile(source, base, index, variant, variant["config"], report)
                        if (
                            found is None
                            and not frozen
                            and not output
                            and not variant.get("request_id")
                            and weight in grid
                            and (saved_grid := variants.get(weight))
                        ):
                            found = (saved_grid, False, [])
                            variant.pop("config", None)
                    elif saved and local_path(saved.image) == saved.image and saved.image.is_file():
                        found = (saved, False, [])
                    elif not frozen and output is None and (saved := variants.get(weight)):
                        found = (saved, False, [])
                    else:
                        found = None
                    if found:
                        variant["output"] = found[0].identity
                        report.update(
                            state="Image ready",
                            message=(
                                "Exploratory only; differs in " + ", ".join(found[2]) + "."
                                if found[1]
                                else "Image linked."
                            ),
                        )
                    elif output and not variant.get("config"):
                        report.update(
                            state="Not linked", message="The original saved reference is no longer available."
                        )
                    slot_status.append(report)
                    located.append(found)
                return located

            batch_completed = False
            if kind in ("refresh", "prepare", "start", "answer", "revote_prompt", "observe"):
                pair = action.get("pair")
                if not isinstance(pair, str):
                    raise ValueError("Invalid refinement identity.")
                criterion, choice = action.get("criterion"), action.get("choice")
                previous = judgments(records[pair]) if pair in records else {}
                prompt_revision = records.get(pair, {}).get("prompt_revision", 0)
                multi = (plan is not None and plan["pair"] == pair and "grade_slots" in plan) or any(
                    "graded" in answer for answer in previous.values()
                )
                selected = action.get("selected", [])
                if kind in ("answer", "revote_prompt"):
                    if criterion not in criteria or not isinstance(choice, str):
                        raise ValueError("Invalid refinement judgment.")
                    if multi:
                        count = len(records[pair]["weights"]) if pair in records else len(plan["variants"])
                        labels = {chr(65 + i) for i in range(count)}
                        if (
                            choice not in ("set", "uncertain")
                            or not isinstance(selected, list)
                            or any(not isinstance(label, str) or label not in labels for label in selected)
                            or len(selected) != len(set(selected))
                            or (choice == "uncertain" and selected)
                            or (criterion == "effect" and control_label(plan) in selected)
                        ):
                            raise ValueError("Invalid refinement selection.")
                        selected = sorted(selected)
                    elif choice not in choices:
                        raise ValueError("Invalid refinement judgment.")

                def same_answer(answer):
                    return answer["choice"] == choice and (not multi or answer.get("selected", []) == selected)

                if kind == "answer" and criterion in previous:
                    if not same_answer(previous[criterion]):
                        raise ValueError("This question already has a different judgment.")
                elif not plan or pair != plan["pair"]:
                    raise ValueError("This comparison changed. Reopen refinement from Results.")
                elif kind in ("answer", "revote_prompt"):
                    pending = pending_criterion(records, pair, plan)
                    editing = kind == "revote_prompt"
                    if editing:
                        if criterion != "prompt" or pending != "effect" or "prompt" not in previous:
                            raise ValueError("The prompt answer can only change before the target-effect answer.")
                    elif criterion != pending:
                        raise ValueError("Answer the prompt question before judging the target effect.")
                    revision_increment = 0
                    if editing or criterion == "effect":
                        expected = action.get("prompt_revision", None if editing else 0)
                        if type(expected) is not int:
                            raise ValueError("Invalid prompt revision.")
                        duplicate_edit = editing and expected + 1 == prompt_revision and same_answer(previous["prompt"])
                        if expected != prompt_revision and not duplicate_edit:
                            raise ValueError("The prompt answer changed. Reopen refinement before voting.")
                        revision_increment = int(editing and not duplicate_edit)
                    located = locate(plan, frozen=True)
                    if not plan.get("ready") or not all(located):
                        raise ValueError("All original comparison images must still be available.")
                    outputs = [found[0].identity for found in located]
                    if previous and records[pair]["outputs"] != outputs:
                        raise ValueError("The original comparison images are no longer available.")
                    answer = {"choice": choice, "exploratory": any(found[1] for found in located)}
                    answers = {**previous, criterion: answer}
                    if multi:
                        answer.update(selected=selected, graded=plan["grade_slots"][criterion])
                        # Empty criteria need no user vote; keep both keys for legacy completion readers.
                        for question in criteria:
                            if not plan["grade_slots"][question]:
                                answers.setdefault(question, {"choice": "set", "selected": [], "graded": []})
                    record = {
                        "answers": answers,
                        "prompt_revision": prompt_revision + revision_increment,
                        "weights": [variant["weight"] for variant in plan["variants"]],
                        "outputs": outputs,
                        "linked": [variant for variant in plan["variants"] if variant.get("config")],
                    }
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS refinement_thresholds (session TEXT NOT NULL, "
                        "context TEXT NOT NULL, pair TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(session, context, pair))"
                    )
                    db.execute(
                        "INSERT INTO refinement_thresholds VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(session, context, pair) DO UPDATE SET data=excluded.data",
                        (session, context, pair, canonical(record)),
                    )
                    records[pair] = record
                    for variant, found in zip(plan["variants"], located, strict=True):
                        if not found[1]:
                            variants[variant["weight"]] = found[0]
                            available[found[0].identity] = found[0]
                    if pending_criterion(records, pair) is None:
                        batch_completed = any(variant.get("request_id") for variant in plan["variants"])
                        db.execute(
                            "DELETE FROM refinement_threshold_pending WHERE session=? AND context=?", (session, context)
                        )
                        plan = None

            signals, signed, answered_sets = discovery_signals(db)
            support, estimate_blocks = estimate_support(signals, signed, all_records)
            card = projection(
                identity,
                records,
                variants,
                signals.get(context, {}),
                support.get(target, {}),
                signed.get(context, {}),
                estimate_blocks.get(context, {}),
                answered_sets.get(context, []),
            )
            if batch_completed:
                card.update(card_readiness(identity, variants, records, None, card))
                return {"card": card, "completed": True, "reason": "Refinement judgments saved."}
            if plan is None:
                weights, reason = refinement_offer(
                    variants, records, explore=kind == "open" and action.get("explore") is True
                )
                if weights is None:
                    card.update(card_readiness(identity, variants, records, None, card))
                    return {"card": card, "reason": reason}
                pair = uuid.uuid4().hex
                random.SystemRandom().shuffle(weights)
                grades = evidence(records)
                plan = {
                    "pair": pair,
                    "anchor": identity,
                    "reason": reason,
                    "zero_control": True,
                    "fixed_anchors": True,
                    "grade_slots": {
                        criterion: [
                            i
                            for i, weight in enumerate(weights)
                            if (weight > 0 or criterion == "prompt") and status(grades, criterion, weight) == "untested"
                        ]
                        for criterion in criteria
                    },
                    "variants": [
                        {"weight": weight, "output": variants[weight].identity if weight in variants else None}
                        for weight in weights
                    ],
                }
            located = locate(plan, frozen=plan.get("ready", False))
            if not all(located):
                plan["ready"] = False
                below_minimum = narrow_plan(plan)
                if below_minimum and not any(variant.get("request_id") for variant in plan["variants"]):
                    store(plan)
                    card.update(card_readiness(identity, variants, records, plan, card))
                    return {
                        "card": card,
                        "pending": plan["pair"],
                        "reason": refinement_fine_enough,
                        "slots": slot_status,
                        "can_check": True,
                    }
                missing, commands = [], []
                blocked = None
                raw = source.execute(
                    "SELECT request_json FROM attempts WHERE attempt_id=?", (base.identity.rsplit(":", 1)[0],)
                ).fetchone()
                pending_configs = []
                generatable = []
                for slot, (variant, found) in enumerate(zip(plan["variants"], located, strict=True)):
                    if found:
                        continue
                    weight = variant["weight"]
                    reference = variant["output"] is not None
                    missing.append({"weight": weight, "reference": reference})
                    if variant.get("request_id") or below_minimum:
                        continue
                    if weight in grid:
                        blocked = "This weight already belongs to a grid batch. Check Batch history and saved images."
                        continue
                    if reference:
                        blocked = "Restore the original saved reference, then use Check for saved images."
                        continue
                    name = variant.get("config") or refine.config_name(plan["pair"], slot)
                    path = config_dir / name
                    try:
                        if not raw or not config_allowed or local_path(path) != path:
                            raise ValueError("The original request or a safe config destination is unavailable.")
                        content, command = refine.config_command(
                            json.loads(raw[0]), target, weight, base.settings["backend"], state, path, exact_queue=True
                        )
                        if path.exists():
                            if not path.is_file() or path.read_bytes() != content:
                                raise ValueError(
                                    "A different command config already exists and will not be overwritten."
                                )
                            variant["config"] = name
                            commands.append({"weight": weight, "command": command})
                        else:
                            pending_configs.append((variant, path, content, command))
                        if slot_status[slot]["state"] == "Waiting" and (
                            not variant.get("config") or slot_status[slot]["message"] == "No matching CLI attempt yet."
                        ):
                            generatable.append(slot)
                    except (OSError, ValueError) as exc:
                        blocked = blocked or str(exc)
                if kind == "prepare" and not blocked and pending_configs:
                    config_dir.mkdir(exist_ok=True)
                    for variant, path, content, command in pending_configs:
                        try:
                            with path.open("xb") as stream:
                                stream.write(content)
                        except FileExistsError:
                            if local_path(path) != path or not path.is_file() or path.read_bytes() != content:
                                raise ValueError("A different command config exists; it was not overwritten.") from None
                        variant["config"] = path.name
                        commands.append({"weight": variant["weight"], "command": command})
                    pending_configs.clear()
                recoverable = any(variant["reference"] or variant["weight"] in grid for variant in missing)
                if blocked:
                    blockers[context] = {"reason": blocked, "recoverable": recoverable}
                else:
                    blockers.pop(context, None)
                store(plan)
                return {
                    "card": {**card, **card_readiness(identity, variants, records, plan, card)},
                    "pending": plan["pair"],
                    "reason": plan["reason"],
                    "missing": missing,
                    "slots": slot_status,
                    "blocked": blocked,
                    "can_check": not blocked or recoverable,
                    "commands": commands if not blocked else [],
                    "prepare_count": len(pending_configs) if not blocked else 0,
                    "engine": refine.engine_name(base.settings["backend"]),
                    "generation_case": plan["anchor"],
                    "generate_slots": generatable if not blocked else [],
                }

            was_ready = plan.get("ready", False)
            plan["ready"] = True
            blockers.pop(context, None)
            card.update(card_readiness(identity, variants, records, plan, card))
            store(plan)
            if kind in ("refresh", "prepare") or (
                kind in ("open", "answer")
                and not was_ready
                and any(variant.get("config") for variant in plan["variants"])
                and not (kind == "open" and any(variant.get("request_id") for variant in plan["variants"]))
            ):
                return {
                    "card": card,
                    "pending": plan["pair"],
                    "slots": slot_status,
                    "start_ready": True,
                    "reason": "All saved images are linked to this comparison.",
                }
            previews = []
            for i, found in enumerate(located):
                label = chr(65 + i)
                url = f"/refinement-images/{plan['pair']}/{label}.png"
                images[url] = found[0].image
                previews.append({"label": label, "url": url})
            saved_answers = judgments(records[plan["pair"]]) if plan["pair"] in records else {}
            prompt_answer = saved_answers.get("prompt", {})
            questions = [criterion for criterion in criteria if plan.get("grade_slots", {}).get(criterion, True)]
            return {
                "card": card,
                "pair": plan["pair"],
                "multi": "grade_slots" in plan,
                "effect_control": control_label(plan),
                "questions": questions,
                "criterion": pending_criterion(records, plan["pair"], plan),
                "prompt_revision": records.get(plan["pair"], {}).get("prompt_revision", 0),
                "prompt_answer": prompt_answer.get("choice"),
                "prompt_selected": prompt_answer.get("selected", []),
                "images": previews,
                "exploratory": any(found[1] for found in located),
                "prompt": base.settings["request"]["prompt"],
                "companions": [item.name for item in stack if item.weight != 0],
            }

    workers = {}
    quotes = {}
    launch_lock = Lock()
    progress_lock = Lock()
    live_progress = {}

    def remember_progress(batch, item, event):
        if not item or item == "_assets":
            return
        with progress_lock:
            if (model := live_progress.get(batch)) is not None:
                model.observe(batch, item, event)

    def batch_table(db):
        db.execute(
            "CREATE TABLE IF NOT EXISTS refinement_batches (session TEXT NOT NULL, "
            "batch TEXT PRIMARY KEY, selection TEXT NOT NULL, slots TEXT NOT NULL, "
            "cap INTEGER NOT NULL, outcome TEXT)"
        )

    def run_batch(batch, cap, requests, resume_entries=None):
        from dtflow.composition import MissingCloudCredentialError
        from dtflow.core.models import BackendError
        from dtflow.persistence.store import StateBusyError
        from dtflow.services.queue_session import REFINEMENT_ORIGIN, create_queue, dispatch_queue
        from dtflow.ui.progress_model import ProgressModel

        def update(*, actual=None, outcome=None):
            with closing(review_connection(review_path)) as db, db:
                db.execute(
                    "UPDATE refinement_batches SET cap=coalesce(?, cap), outcome=? WHERE batch=?",
                    (actual, outcome, batch),
                )

        def recheck_pending():
            from dtflow.persistence.queues import QueueError, read_queues

            try:
                view = read_queues(state, batch)[0]
            except QueueError as exc:
                raise ValueError("The pending queue can no longer be verified. No image was submitted.") from exc
            with closing(review_connection(review_path, read_only=True)) as db:
                plans = {
                    plan["pair"]: plan
                    for (data,) in db.execute(
                        "SELECT data FROM refinement_threshold_pending WHERE session=?", (session,)
                    )
                    if (plan := json.loads(data))
                }
            with closing(attempts_connection()) as source:
                if not never_started_batch(source, resume_entries, plans, view):
                    raise ValueError("The pending batch changed before dispatch. No image was submitted by this retry.")

        async def run():
            if resume_entries is None:
                await create_queue(
                    state,
                    {"name": "cloud", "concurrency": cap},
                    requests,
                    origin=REFINEMENT_ORIGIN,
                    queue_id=batch,
                )
            record("batch.dispatch", batch_id=batch, existing_queue=resume_entries is not None)
            final = await dispatch_queue(
                state,
                batch,
                auto_play=False,
                on_event=remember_progress,
                on_capacity=lambda actual: update(actual=actual),
                before_start=recheck_pending if resume_entries is not None else None,
                diagnostic_dev=diagnostic_dev,
            )
            summary = final["summary"]
            counts = {
                key: summary[key]
                for key in ("pending", "succeeded", "failed", "cancelled", "unknown")
                if key in summary
            }
            record("batch.settled", batch_id=batch, **counts)
            return "Dispatch stopped with images still missing. No automatic retry." if summary["pending"] else ""

        with progress_lock:
            live_progress[batch] = ProgressModel()
        try:
            outcome = asyncio.run(run())
        except StateBusyError as exc:
            record_failure("batch.dispatch_failed", exc, batch_id=batch, reason="state_busy")
            outcome = "Another DTFlow process owns dispatch. This batch was not started. No automatic retry."
        except MissingCloudCredentialError as exc:
            record_failure("batch.dispatch_failed", exc, batch_id=batch, reason="cloud_key_missing")
            outcome = CLOUD_KEY_DISPATCH_NOTICE
        except BackendError as exc:
            record_failure("batch.dispatch_failed", exc, batch_id=batch, category=exc.failure.category.value)
            outcome = f"DT+ could not finish dispatch ({exc.failure.category.value}). Check DTFlow diagnostics."
        except Exception as exc:
            record_failure("batch.dispatch_failed", exc, batch_id=batch)
            outcome = "DTFlow could not finish dispatch. Check the state directory, credentials and DTFlow diagnostics."
        try:
            update(outcome=outcome)
        except (OSError, sqlite3.Error) as exc:
            record_failure("batch.outcome_write_failed", exc, batch_id=batch)
            raise
        finally:
            with progress_lock:
                live_progress.pop(batch, None)

    def manage_batch(action):
        from dtflow.persistence.queues import QueueError, post_control, read_queues

        if set(action) != {"kind", "batch"}:
            raise ValueError("Expected a refinement batch action.")
        batch, kind = action["batch"], action["kind"]
        if not isinstance(batch, str) or not re.fullmatch(r"[a-f0-9]{32}", batch):
            raise ValueError("Invalid refinement batch.")
        with closing(review_connection(review_path)) as db, db:
            batch_table(db)
            if not db.execute(
                "SELECT 1 FROM refinement_batches WHERE session=? AND batch=?", (session, batch)
            ).fetchone():
                raise ValueError("This batch does not belong to the current review pass.")
            try:
                view = read_queues(state, batch)[0]
            except QueueError:
                view = {}
            active = batch in workers and workers[batch].is_alive()
            queue_active = view.get("status") == "queued" or (active and view.get("status") in {"paused", "running"})
            if kind == "cancel":
                if not queue_active:
                    raise ValueError("This batch is not running or queued.")
                if "cancel" not in view.get("pending_controls", []):
                    try:
                        post_control(state, batch, "cancel")
                    except QueueError as exc:
                        raise ValueError("DTFlow could not cancel this batch. Check its current status.") from exc
            else:
                if active or queue_active:
                    raise ValueError("Only completed or stopped batches can be dismissed.")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS refinement_dismissed_batches ("
                    "session TEXT NOT NULL, batch TEXT NOT NULL, PRIMARY KEY(session, batch))"
                )
                if kind == "dismiss":
                    db.execute("INSERT OR IGNORE INTO refinement_dismissed_batches VALUES (?, ?)", (session, batch))
                else:
                    db.execute("DELETE FROM refinement_dismissed_batches WHERE session=? AND batch=?", (session, batch))
        record("batch.control", batch_id=batch, action=kind)
        return {"batch": batch}

    def never_started_batch(source, entries, plans, view):
        from dtflow.services.queue_session import REFINEMENT_ORIGIN

        if (
            view.get("status") != "paused"
            or view.get("origin") != REFINEMENT_ORIGIN
            or view.get("pending_controls")
            or not entries
            or len(entries) != len(view["items"])
            or {event["kind"] for event in view.get("events", [])} != {"created", "origin"}
        ):
            return False
        items = {item["request_id"]: item for item in view["items"]}
        requests = {entry["request_id"] for entry in entries}
        if len(requests) != len(entries) or requests != items.keys():
            return False
        for entry in entries:
            request = entry["request_id"]
            item = items[request]
            if item["state"] != "pending" or item.get("attempt_id") or item.get("failure"):
                return False
            plan = plans.get(entry["pair"])
            if (
                entry["case_id"] not in contexts
                or not plan
                or not eligible_plan(plan)
                or plan["anchor"] != entry["case_id"]
                or plan.get("ready")
            ):
                return False
            variant = plan["variants"][entry["slot"]]
            if variant.get("request_id") != request or variant["output"] is not None:
                return False
        for request in requests:
            if source.execute("SELECT 1 FROM attempts WHERE request_id=? LIMIT 1", (request,)).fetchone():
                return False
        return True

    def retryable_slots(source, entries, plans, view):
        """Only retry a settled slot still owned by this batch, never an unknown or saved attempt."""
        if view.get("status") in ("queued", "running"):
            return {}
        items = {item["request_id"]: item for item in view["items"]}
        by_item = {item["item_id"]: item for item in view["items"]}
        for event in view.get("events", []):
            detail = event["detail"]
            if event["kind"] == "item_retried" and detail.get("automatic") and detail.get("previous_request_id"):
                items[detail["previous_request_id"]] = by_item.get(detail["item_id"], {})

        selected = {}
        for entry in entries:
            identity, pair, slot = entry["case_id"], entry["pair"], entry["slot"]
            plan = plans.get(pair)
            request_id = entry["request_id"]
            item = items.get(request_id, {})
            if (
                identity not in contexts
                or not plan
                or not eligible_plan(plan)
                or plan["anchor"] != identity
                or plan.get("ready")
                or item.get("state") not in ("failed", "cancelled")
            ):
                continue
            variant = plan["variants"][slot]
            if variant.get("request_id") != request_id or variant["output"] is not None:
                continue
            outcomes = source.execute(
                "SELECT state, remote_outcome FROM attempts WHERE request_id IN (?, ?)",
                (request_id, item["request_id"]),
            )
            if any(
                attempt_state not in ("failed", "cancelled", "interrupted_before_submission")
                or remote not in ("failed", "not_started")
                for attempt_state, remote in outcomes
            ):
                continue
            selected[pair, slot] = identity
        return selected

    def grid_action(action):
        from dtflow.persistence.settings import load_dtplus_concurrency

        kind = action.get("kind")
        fields = {"kind", "grid_case"} | ({"quote"} if kind == "confirm" else set())
        identity = action.get("grid_case")
        if (
            kind not in ("quote", "confirm")
            or action.keys() != fields
            or not isinstance(identity, str)
            or identity not in contexts
        ):
            raise ValueError("Invalid refinement grid action.")
        token = uuid.uuid4().hex if kind == "quote" else action["quote"]
        if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{32}", token):
            raise ValueError("Invalid refinement grid confirmation.")
        target, base, index, _, _, context = contexts[identity]
        if not config_allowed or refine.ENGINES.get(base.settings["backend"], (None, None))[1] != "cloud":
            raise ValueError("Grid generation is unavailable for this recorded context.")
        selection = canonical(("grid", context, token))
        with closing(review_connection(review_path)) as db, db, closing(attempts_connection()) as source:
            db.execute("BEGIN IMMEDIATE")
            batch_table(db)
            prior = db.execute(
                "SELECT batch FROM refinement_batches WHERE session=? AND selection=?", (session, selection)
            ).fetchone()
            if prior:
                return {"batch": prior[0]}
            if any(worker.is_alive() for worker in workers.values()):
                raise ValueError("A batch is already running. Wait for it to finish before launching another.")
            existing = grid_entries(db)[context]
            records = threshold_records(db)[context]
            variants = refinement_candidates(identity, records, source, existing)
            owned = set(existing)
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='refinement_threshold_pending'").fetchone():
                row = db.execute(
                    "SELECT data FROM refinement_threshold_pending WHERE session=? AND context=?", (session, context)
                ).fetchone()
                if row:
                    for variant in json.loads(row[0])["variants"]:
                        weight = variant["weight"]
                        if variant.get("request_id"):
                            owned.add(weight)
                        elif (name := variant.get("config")) and weight not in variants:
                            report = {}
                            found = reconcile(source, base, index, variant, name, report)
                            if found and not found[1]:
                                variants[weight] = found[0]
                            elif found or report.get("message") != "No matching CLI attempt yet.":
                                owned.add(weight)
            saved = [weight for weight in REFINEMENT_GRID if weight in variants]
            reserved = [weight for weight in REFINEMENT_GRID if weight not in variants and weight in owned]
            missing = [weight for weight in REFINEMENT_GRID if weight not in variants and weight not in owned]
            cap = min(load_dtplus_concurrency(state), len(missing))
            snapshot = (identity, saved, reserved, missing, cap)
            if kind == "quote":
                if len(quotes) >= 24:
                    quotes.pop(next(iter(quotes)))
                quotes[selection] = (time.monotonic() + 300, snapshot)
                return {
                    "quote": token,
                    "engine": "DT+ Cloud",
                    "cap": cap,
                    "saved": saved,
                    "reserved": reserved,
                    "slots": [{"target": target, "weight": weight} for weight in missing],
                }
            expires, reviewed = quotes.pop(selection, (0, None))
            if not missing or time.monotonic() > expires or snapshot != reviewed:
                raise ValueError("The saved images, reservation or parallelism changed. Preview the grid again.")
            raw = source.execute(
                "SELECT request_json FROM attempts WHERE attempt_id=?", (base.identity.rsplit(":", 1)[0],)
            ).fetchone()
            if not raw:
                raise ValueError("The original generation request is unavailable.")
            batch = uuid.uuid4().hex
            entries, requests = [], []
            for slot, weight in enumerate(missing):
                name = refine.config_name(batch, slot)
                path = config_dir / name
                if local_path(path) != path or path.exists():
                    raise ValueError("A safe grid configuration destination is unavailable.")
                _, request, _ = refine.validated_config(
                    json.loads(raw[0]), target, weight, base.settings["backend"], state, name, exact_queue=True
                )
                requests.append(request)
                entries.append(
                    {
                        "case_id": identity,
                        "pair": batch,
                        "slot": slot,
                        "target": target,
                        "weight": weight,
                        "request_id": request.request_id,
                        "loras": [asset.identifier for asset in request.prepared_assets],
                        "grid": {
                            "context": context,
                            "config": name,
                            "asset_identity_digest": asset_identity_digest(
                                [asdict(asset) for asset in request.prepared_assets]
                            ),
                        },
                    }
                )
            db.execute(
                "INSERT INTO refinement_batches VALUES (?, ?, ?, ?, ?, NULL)",
                (session, batch, selection, canonical(entries), cap),
            )
        worker = Thread(target=run_batch, args=(batch, cap, requests), daemon=False)
        workers[batch] = worker
        record("batch.confirmed", batch_id=batch, images=len(entries), cap=cap, grid=True)
        worker.start()
        return {"batch": batch}

    def batch_action(action):
        from dtflow.persistence.settings import load_dtplus_concurrency

        if isinstance(action, dict) and "grid_case" in action:
            return grid_action(action)

        if isinstance(action, dict) and action.get("kind") in ("cancel", "dismiss", "restore"):
            return manage_batch(action)
        if not isinstance(action, dict) or action.get("kind") not in ("quote", "confirm"):
            raise ValueError("Invalid refinement generation action.")
        kind = action["kind"]
        selected = {}
        retry = action.get("retry_batch")
        retry_sources = {}
        quote_id = None
        retry_slot = action.get("retry_slot")
        quote_fields = {"kind"} if kind == "quote" else {"kind", "quote"}
        retry_fields = quote_fields | {"retry_batch"}
        if set(action) in (retry_fields, retry_fields | {"retry_slot"}):
            if not isinstance(retry, str) or not re.fullmatch(r"[a-f0-9]{32}", retry):
                raise ValueError("Invalid refinement batch.")
            if "retry_slot" in action:
                if not isinstance(retry_slot, dict) or set(retry_slot) != {"pair", "slot"}:
                    raise ValueError("Invalid refinement slot.")
                pair, slot = retry_slot["pair"], retry_slot["slot"]
                if (
                    not isinstance(pair, str)
                    or not re.fullmatch(r"[a-f0-9]{32}", pair)
                    or type(slot) is not int
                    or not 0 <= slot < max_refine_images
                ):
                    raise ValueError("Invalid refinement slot.")
            selection = canonical(("retry", retry, pair, slot) if retry_slot else ("retry", retry))
            retry_sources[retry] = {(pair, slot)} if retry_slot else None
        elif set(action) == quote_fields | {"retry_pair"}:
            retry_pair = action["retry_pair"]
            if not isinstance(retry_pair, dict) or set(retry_pair) != {"pair", "batches"}:
                raise ValueError("Invalid comparison to retry.")
            pair, batches = retry_pair["pair"], retry_pair["batches"]
            if (
                not isinstance(pair, str)
                or not re.fullmatch(r"[a-f0-9]{32}", pair)
                or not isinstance(batches, list)
                or len(batches) != 2
                or any(not isinstance(batch, str) or not re.fullmatch(r"[a-f0-9]{32}", batch) for batch in batches)
            ):
                raise ValueError("Invalid comparison to retry.")
            for slot, batch in enumerate(batches):
                retry_sources.setdefault(batch, set()).add((pair, slot))
            selection = canonical(("retry_pair", pair, batches))
        else:
            if set(action) != {"kind", "slots"}:
                raise ValueError("Expected selected slots or a refinement batch to retry.")
            slots = action["slots"]
            if not isinstance(slots, list) or not 1 <= len(slots) <= 40:
                raise ValueError("Select between 1 and 40 missing images.")
            for item in slots:
                if not isinstance(item, dict) or set(item) != {"case_id", "pair", "slot"}:
                    raise ValueError("Invalid refinement slot.")
                identity, pair, slot = item["case_id"], item["pair"], item["slot"]
                if (
                    not isinstance(identity, str)
                    or identity not in contexts
                    or not isinstance(pair, str)
                    or not re.fullmatch(r"[a-f0-9]{32}", pair)
                    or type(slot) is not int
                    or not 0 <= slot < max_refine_images
                ):
                    raise ValueError("Invalid refinement slot.")
                key = (pair, slot)
                if key in selected:
                    raise ValueError("A refinement slot was selected twice.")
                selected[key] = identity
            selection = canonical(sorted((pair, slot, identity) for (pair, slot), identity in selected.items()))
        if retry_sources:
            quote_id = uuid.uuid4().hex if kind == "quote" else action["quote"]
            if not isinstance(quote_id, str) or not re.fullmatch(r"[a-f0-9]{32}", quote_id):
                raise ValueError("Invalid retry confirmation.")
        entries, requests, plans = [], [], {}
        resume_batch = None
        resume_entries = None
        resume_cap = None
        with closing(review_connection(review_path)) as db, db, closing(attempts_connection()) as source:
            db.execute("BEGIN IMMEDIATE")
            batch_table(db)
            old = db.execute(
                "SELECT batch, outcome, selection FROM refinement_batches WHERE session=? ORDER BY rowid DESC",
                (session,),
            ).fetchall()
            for batch, outcome, previous in old:
                if previous == selection:
                    return {"batch": batch}
                if outcome is None and batch in workers and workers[batch].is_alive():
                    raise ValueError("A batch is already running. Wait for it to finish before launching another.")
            if not config_allowed:
                raise ValueError("A safe configuration destination is unavailable.")
            if retry_sources:
                from dtflow.persistence.queues import QueueError, read_queues

                pending = {
                    plan["pair"]: plan
                    for (data,) in db.execute(
                        "SELECT data FROM refinement_threshold_pending WHERE session=?", (session,)
                    )
                    if (plan := json.loads(data))
                }
                for batch, keys in retry_sources.items():
                    history = db.execute(
                        "SELECT slots, outcome FROM refinement_batches WHERE session=? AND batch=?", (session, batch)
                    ).fetchone()
                    if not history:
                        raise ValueError("This batch does not belong to the current review pass.")
                    try:
                        view = read_queues(state, batch)[0]
                    except QueueError as exc:
                        raise ValueError("Unable to confirm the previous results. No images were retried.") from exc
                    recorded_entries = json.loads(history[0])
                    if history[1] and never_started_batch(source, recorded_entries, pending, view):
                        eligible = {(entry["pair"], entry["slot"]): entry["case_id"] for entry in recorded_entries}
                        if (
                            len(retry_sources) != 1
                            or len(eligible) != len(recorded_entries)
                            or (keys is not None and keys != eligible.keys())
                        ):
                            raise ValueError("Retry the entire not-started batch together.")
                        resume_batch, resume_entries, resume_cap = batch, recorded_entries, view["cap"]
                    else:
                        eligible = retryable_slots(source, recorded_entries, pending, view)
                    if keys is not None:
                        if not keys.issubset(eligible):
                            raise ValueError("An image is no longer eligible for retry. Check the comparison again.")
                        eligible = {key: identity for key, identity in eligible.items() if key in keys}
                    selected.update(eligible)
                if not selected:
                    raise ValueError("There are no confirmed failures to retry in this batch.")
            grids = grid_entries(db) if not retry_sources else {}
            for (pair, slot), identity in selected.items():
                target, base, index, _, _, context = contexts[identity]
                if context not in plans:
                    row = db.execute(
                        "SELECT data FROM refinement_threshold_pending WHERE session=? AND context=?",
                        (session, context),
                    ).fetchone()
                    plans[context] = json.loads(row[0]) if row else None
                plan = plans[context]
                if (
                    not plan
                    or plan["pair"] != pair
                    or plan["anchor"] != identity
                    or plan.get("ready")
                    or slot >= len(plan["variants"])
                ):
                    raise ValueError("A selected comparison changed. Reopen it before confirming.")
                if not eligible_plan(plan):
                    raise ValueError(refine.STACK_WEIGHT_NOTICE)
                if not retry_sources and narrow_plan(plan):
                    raise ValueError(refinement_fine_enough)
                variant = plan["variants"][slot]
                weight = variant["weight"]
                if not retry_sources and weight in grids[context]:
                    raise ValueError("This weight already belongs to a grid batch. Check saved images first.")
                name = refine.config_name(pair, slot)
                report = {"state": "Waiting"}
                found = reconcile(source, base, index, variant, name, report)
                if (
                    variant["output"] is not None
                    or found
                    or (
                        not retry_sources
                        and (
                            variant.get("request_id")
                            or report["state"] != "Waiting"
                            or report.get("message") != "No matching CLI attempt yet."
                            or (not variant.get("config") and weight in candidates(identity))
                        )
                    )
                ):
                    raise ValueError("A selected slot is no longer missing or already has an attempt. Reopen the pair.")
                if resume_entries is not None:
                    continue
                raw = source.execute(
                    "SELECT request_json FROM attempts WHERE attempt_id=?", (base.identity.rsplit(":", 1)[0],)
                ).fetchone()
                path = config_dir / name
                if not raw or local_path(path) != path:
                    raise ValueError("The original request or safe configuration is unavailable.")
                content, request, _ = refine.validated_config(
                    json.loads(raw[0]), target, weight, base.settings["backend"], state, name, exact_queue=True
                )
                if path.exists() and (not path.is_file() or path.read_bytes() != content):
                    raise ValueError("A different command config already exists and will not be overwritten.")
                requests.append(request)
                entries.append(
                    {
                        "case_id": identity,
                        "pair": pair,
                        "slot": slot,
                        "target": target,
                        "weight": weight,
                        "request_id": request.request_id,
                        "loras": [asset.identifier for asset in request.prepared_assets],
                    }
                )
                variant.update(
                    config=name,
                    request_id=request.request_id,
                    asset_identity_digest=asset_identity_digest([asdict(asset) for asset in request.prepared_assets]),
                )
            if resume_entries is not None:
                entries = resume_entries
            cap = min(load_dtplus_concurrency(state), len(entries))
            if resume_cap is not None:
                cap = min(cap, resume_cap)
            confirmed_slots = sorted((pair, slot, identity) for (pair, slot), identity in selected.items())
            quote_key = (selection, quote_id) if quote_id else selection
            if kind == "quote":
                if len(quotes) >= 24:
                    quotes.pop(next(iter(quotes)))
                quotes[quote_key] = (cap, time.monotonic() + 300, confirmed_slots)
                return {
                    "quote": quote_id,
                    "engine": "DT+ Cloud",
                    "cap": cap,
                    "slots": [{key: value for key, value in entry.items() if key != "request_id"} for entry in entries],
                }
            quoted_cap, expires, quoted_slots = quotes.pop(quote_key, (0, 0, []))
            if cap != quoted_cap or time.monotonic() > expires or quoted_slots != confirmed_slots:
                raise ValueError("The confirmation expired or the images or parallelism changed. Confirm again.")
            batch = resume_batch or uuid.uuid4().hex
            if resume_batch:
                db.execute("UPDATE refinement_batches SET outcome=NULL WHERE session=? AND batch=?", (session, batch))
            else:
                db.execute(
                    "INSERT INTO refinement_batches VALUES (?, ?, ?, ?, ?, NULL)",
                    (session, batch, selection, canonical(entries), cap),
                )
                for context, plan in plans.items():
                    db.execute(
                        "UPDATE refinement_threshold_pending SET data=? WHERE session=? AND context=?",
                        (canonical(plan), session, context),
                    )
        # The reservation and slot bindings are durable before the one dispatch can start.
        # A crash in this gap can leave an interrupted reservation, never a replay.
        worker = Thread(target=run_batch, args=(batch, cap, requests, resume_entries), daemon=False)
        workers[batch] = worker
        record("batch.confirmed", batch_id=batch, images=len(entries), cap=cap, retry=bool(retry_sources))
        worker.start()
        return {"batch": batch}

    def batch_progress(*, include_history=False, awaited_batch=None):
        from dtflow.core.models import BackendEvent
        from dtflow.persistence.queues import QueueError, read_queues
        from dtflow.ui.progress_model import totals_from_view
        from dtflow.ui.progress_text import aggregate_text

        def verified(source, base, index, variant, records, saved_attempts):
            if name := variant.get("config"):
                return reconcile(source, base, index, variant, name, saved_attempts=saved_attempts) is not None
            output = variant["output"]
            if saved := by_output.get(output):
                return local_path(saved.image) == saved.image and saved.image.is_file()
            if output is None:
                return False
            # A previously voted refinement can supply a reference for a later
            # pair without being admitted into the discovery scan.
            for record in records.values():
                for linked in record.get("linked", []):
                    if linked["output"] == output and linked["weight"] == variant["weight"]:
                        found = reconcile(
                            source, base, index, linked, linked["config"], saved_attempts=saved_attempts
                        )
                        if found and not found[1]:
                            return True
            return False

        batches = []
        with closing(review_connection(review_path, read_only=True)) as db:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='refinement_batches'").fetchone():
                return {"batches": [], "has_history": False}
            dismissed = set()
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='refinement_dismissed_batches'").fetchone():
                dismissed = {
                    batch
                    for (batch,) in db.execute(
                        "SELECT batch FROM refinement_dismissed_batches WHERE session=?", (session,)
                    )
                }
            has_history = False
            plans = {}
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='refinement_threshold_pending'").fetchone():
                plans = {
                    pair["pair"]: pair
                    for (raw,) in db.execute(
                        "SELECT data FROM refinement_threshold_pending WHERE session=?", (session,)
                    )
                    if (pair := json.loads(raw))
                }
            records = threshold_records(db, include_history=True)
            batch_rows = db.execute(
                "SELECT batch, slots, cap, outcome FROM refinement_batches WHERE session=? ORDER BY rowid DESC",
                (session,),
            ).fetchall()

        # Release the review snapshot before reading other databases or verifying image files.
        with closing(attempts_connection()) as source:
            rows = [(batch, json.loads(data), cap, outcome) for batch, data, cap, outcome in batch_rows]
            verified_by_pair = {}
            saved_attempts = None
            for position, (batch, entries, cap, outcome) in enumerate(rows):
                ready, counts = {}, dict.fromkeys(("queued", "running", "saved", "failed", "unknown"), 0)
                active = batch in workers and workers[batch].is_alive()
                has_pending_pair = any(entry["pair"] in plans for entry in entries)
                show_batch = include_history or batch == awaited_batch or not position or has_pending_pair
                if not show_batch and not active and outcome is not None:
                    has_history = True
                    continue
                try:
                    view = read_queues(state, batch)[0]
                except QueueError:
                    view = {"items": []}
                can_cancel = view.get("status") == "queued" or (active and view.get("status") in {"paused", "running"})
                active = active or can_cancel
                if not active:
                    has_history = True
                    if not show_batch:
                        continue
                items = {item["request_id"]: item for item in view["items"]}
                by_item = {item["item_id"]: item for item in view["items"]}
                progress = {}
                live = None
                with progress_lock:
                    if active and by_item and (model := live_progress.get(batch)) is not None:
                        for item_id, item in by_item.items():
                            item_state = item.get("state")
                            if item_state == "running" and model.get(batch, item_id) is None:
                                # A durable running item is preparing locally even before any backend event.
                                request_id = item["request_id"]
                                if request_id:
                                    model.observe(
                                        batch,
                                        item_id,
                                        BackendEvent(request_id, 0, "preparing", item["updated_at_utc"]),
                                    )
                            elif item_state not in ("pending", "running"):
                                model.discard(batch, item_id)
                        snapshot = model.snapshot((totals_from_view(view),))
                        if snapshot.queues[0].items:
                            live = {
                                "label": aggregate_text(snapshot).candidates[0],
                                "estimate": snapshot.fill,
                            }
                        for sample in snapshot.queues[0].items:
                            if (item := by_item.get(sample.item_id)) is None or (
                                item.get("state") != "running" or item["request_id"] != sample.request_id
                            ):
                                continue
                            detail = {
                                "label": sample.label or "Preparing image",
                                "estimate": sample.estimate,
                                "elapsed": int(sample.elapsed),
                                "early_activity": sample.stage in ("", "C"),
                            }
                            if sample.steps is not None:
                                detail["completed"], detail["total"] = sample.steps
                            progress[sample.item_id] = detail
                stages, asset_failures = {}, {}
                for event in view.get("events", []):
                    detail = event["detail"]
                    if event["kind"] == "item_retried" and detail.get("previous_request_id"):
                        items[detail["previous_request_id"]] = by_item.get(detail["item_id"], {})
                    if event["kind"] == "backend_preparing":
                        stages[detail["item_id"]] = detail.get("stage")
                    if event["kind"] == "refinement_asset_failed":
                        asset_failures[detail["item_id"]] = detail
                retry_slots = {} if active or not view.get("items") else retryable_slots(source, entries, plans, view)
                resumable = not active and bool(outcome) and never_started_batch(source, entries, plans, view)
                for entry in entries:
                    identity, pair, slot = entry["case_id"], entry["pair"], entry["slot"]
                    _, base, index, _, _, context = contexts.get(identity, (None,) * 6)
                    plan, item = plans.get(pair), items.get(entry["request_id"], {})
                    current, message = item.get("state"), ""
                    voted = context is not None and pending_criterion(records[context], pair) is None
                    grid = entry.get("grid")
                    if saved_attempts is None and (plan and context is not None or grid and current == "succeeded"):
                        names = {
                            variant["config"]
                            for pending in plans.values()
                            for variant in pending["variants"]
                            if variant.get("config")
                        }
                        names.update(
                            linked["config"]
                            for context_records in records.values()
                            for record in context_records.values()
                            for linked in record.get("linked", [])
                        )
                        names.update(
                            slot["grid"]["config"] for _, slots, _, _ in rows for slot in slots if slot.get("grid")
                        )
                        saved_attempts = successful_attempts_by_config(source, names)
                    if plan and context is not None:
                        if pair not in verified_by_pair:
                            verified_by_pair[pair] = [
                                verified(source, base, index, variant, records[context], saved_attempts)
                                for variant in plan["variants"]
                            ]
                        if all(verified_by_pair[pair]) and eligible_plan(plan) and useful_plan(plan, records[context]):
                            ready[pair] = {"id": identity, "target": entry["target"], "pair": pair}
                    grid_saved = (
                        grid
                        and current == "succeeded"
                        and base is not None
                        and grid_output(source, base, index, entry, saved_attempts=saved_attempts)
                    )
                    verified_slots = verified_by_pair.get(pair, ())
                    slot_saved = 0 <= slot < len(verified_slots) and verified_slots[slot]
                    if grid_saved or (not grid and (voted or slot_saved)):
                        status = "saved"
                    elif current == "running" and active:
                        status = "running"
                        if stages.get(item.get("item_id")) == "restoring_assets":
                            message = "Restoring LoRA on DT+"
                    elif current in (None, "pending") and active:
                        status = "queued"
                    elif current == "unknown" or (current == "running" and not active):
                        status = "unknown"
                        message = (
                            "DT+ may have received this image request, but its outcome is unknown. "
                            "Check the original queue item and saved images. Do not retry this slot."
                        )
                    else:
                        status = "failed"
                        if current == "succeeded":
                            message = "Saved output could not be verified for this slot."
                        elif current in (None, "pending"):
                            message = (
                                "This image was not sent to DT+. You can retry the batch."
                                if resumable and outcome != CLOUD_KEY_DISPATCH_NOTICE
                                else outcome or "Dispatch was interrupted or not started. No automatic retry."
                            )
                        else:
                            failure = item.get("failure") or {}
                            asset_failure = asset_failures.get(item.get("item_id"), {})
                            code = asset_failure.get("code") or failure.get("code") or ""
                            loras = entry.get("loras", [])
                            if "cloud_storage_limit_exceeded" in (failure.get("code"), asset_failure.get("code")):
                                message = "DT+ LoRA storage limit reached."
                                # Preserve the measured free space from DTFlow's public error, not free-form provider text.
                                space = re.search(
                                    r"\bAbout ([0-9]{1,8}(?:\.[0-9]{1,3})? (?:KB|MB|GB|TB)) (?:is|are) free\.",
                                    failure.get("message") or "",
                                )
                                if space:
                                    message += f" DT+ reports about {space[1]} free."
                                message += " Free up space in DT+ before retrying."
                                if failure.get("remote_outcome") == "not_started":
                                    message += " This image was not generated."
                            elif asset_failure or (code.startswith(("prepared_asset_", "asset_")) and loras):
                                names = asset_failure.get("identifier") or ", ".join(loras)
                                if code in ("prepared_asset_no_local_copy", "prepared_asset_local_copy_invalid"):
                                    message = (
                                        f"Could not restore a required LoRA ({names}). Find the exact original "
                                        "file and prepare it in DTFlow. Do not substitute another version."
                                    )
                                    if failure.get("remote_outcome") == "not_started":
                                        message += " This image was not sent to DT+."
                                else:
                                    message = f"Could not verify or restore the required LoRA(s): {names}. "
                                    message += "Check DT+ and the LoRA status in DTFlow before taking further action."
                            else:
                                message = f"DTFlow reported {current.replace('_', ' ')}"
                                if failure.get("category"):
                                    message += f" ({failure['category']})"
                                if re.fullmatch(r"[a-z0-9_]{1,60}", code):
                                    message += f": {code}"
                                message += ". Check the DTFlow queue for details."
                    counts[status] += 1
                    entry.pop("request_id")
                    entry["grid"] = bool(entry.get("grid"))
                    entry.update(
                        status=status,
                        message=message,
                        can_retry=status == "failed" and ((pair, slot) in retry_slots or resumable),
                        resume_count=len(entries) if resumable else 0,
                    )
                    if status == "running" and (sample := progress.get(item.get("item_id"))):
                        entry["progress"] = sample
                batches.append(
                    {
                        "id": batch,
                        "slots": entries,
                        "cap": cap,
                        "counts": counts,
                        "active": active,
                        "can_cancel": can_cancel,
                        "cancel_pending": "cancel" in view.get("pending_controls", []),
                        "dismissed": batch in dismissed,
                        "retry_count": sum(entry["can_retry"] for entry in entries),
                        "ready": list(ready.values()),
                        "outcome": outcome,
                        "live_progress": live,
                    }
                )
        return {"batches": batches, "has_history": has_history}

    refresh_lock = Lock()
    review_lock = Lock()
    refresh_thread = None
    votes_since_refresh = 0
    refresh_interval = 5

    def refresh_discovery():
        # Read a stable history snapshot, then rank outside any write transaction.
        try:
            with closing(review_connection(review_path, read_only=True)) as db:
                db.execute("BEGIN")
                opened = {key for (key,) in db.execute("SELECT case_id FROM votes WHERE session=?", (session,))}
                history = discovery_history(db, session, fresh)
            last_opened = max((positions[key] for key in opened if key in positions), default=-1)
            start = last_opened + 1 + refresh_interval
            candidates = [key for key in queue[start:] if key not in opened]
            if not candidates:
                return
            ranked, reasons = discovery.rank_cases(
                candidates, discovery_info, history, previous=queue[start - 1] if start else None
            )
            # A reviewer may have opened more cases while ranking was running.
            # Never move an opened case, or the next already-prepared group.
            with review_lock, closing(review_connection(review_path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                opened = {key for (key,) in db.execute("SELECT case_id FROM votes WHERE session=?", (session,))}
                last_opened = max((positions[key] for key in opened if key in positions), default=-1)
                start = max(start, last_opened + 1 + refresh_interval)
                movable = [i for i in range(start, len(queue)) if queue[i] not in opened]
                eligible = {queue[i] for i in movable}
                ordered = [key for key in ranked if key in eligible]
                updated = list(queue)
                for i, key in zip(movable, ordered, strict=True):
                    updated[i] = key
                if updated == queue:
                    return
                db.execute("UPDATE sessions SET queue=? WHERE id=?", (canonical(updated), session))
                # Publish only after the durable queue update succeeds, while
                # the review lock still serializes open/save requests.
                db.commit()
                queue[:] = updated
                for i in movable:
                    key = queue[i]
                    positions[key] = i
                    result_positions[key] = i + 1
                priority_reasons.update(reasons)
        except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
            record_failure("discovery.refresh_failed", exc)
            print("Could not refresh Discovery priority; continuing with the prepared queue.", flush=True)

    def request_discovery_refresh():
        nonlocal refresh_thread, votes_since_refresh
        if not discovery_info:
            return
        with refresh_lock:
            votes_since_refresh += 1
            if votes_since_refresh < refresh_interval or (refresh_thread and refresh_thread.is_alive()):
                return
            refresh_thread = Thread(target=refresh_discovery, name="discovery-priority")
            try:
                refresh_thread.start()
            except RuntimeError:
                print("Could not start Discovery refresh; continuing with the prepared queue.", flush=True)
                return
            votes_since_refresh = 0

    def open_case(position):
        with review_lock, closing(review_connection(review_path)) as db, db:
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
                comparison_kind = discovery_info.get(identity, {}).get("kind", "exact")
                if comparison_kind != "exact":
                    record["comparison_kind"] = comparison_kind
                if comparison_kind == "stack":
                    record["comparison_shared"] = list(discovery_info[identity]["shared"])
                db.execute("INSERT INTO votes VALUES (?, ?, ?, 0, 0, NULL)", (session, identity, canonical(record)))
                revision = 0
            else:
                record, revision, _, _ = saved
            return case_view(
                cases[identity],
                record,
                revision,
                position,
                len(queue),
                images,
                discovery_info.get(identity),
                priority_reasons.get(identity),
            )

    def save_action(action):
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
            or action["case_id"] not in positions
            or type(action["revision"]) is not int
            or not isinstance(action["note"], str)
            or len(action["note"]) > 400
        ):
            raise ValueError("Review action does not match this queue.")
        identity = action["case_id"]
        encoded = canonical(action)
        newly_completed = False
        with review_lock, closing(review_connection(review_path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = stored_record(db, session, identity)
            if saved is None:
                raise ValueError("Open the case before voting.")
            record, revision, was_complete, last_action = saved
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
                        or choice not in (record["display_to_output"].keys() | VOTE_CHOICES[question] | {"set"})
                    ):
                        raise ValueError("Invalid answer for this question.")
                    if choice == "none_visible" and not any(
                        not inactive for _, inactive in case_companions(cases[identity], discovery_info.get(identity))
                    ):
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
                db.execute(
                    "UPDATE votes SET data=?, revision=?, complete=?, last_action=? WHERE session=? AND case_id=?",
                    (canonical(record), revision, int(complete), encoded, session, identity),
                )
                newly_completed = complete and not was_complete
            view = case_view(
                cases[identity],
                record,
                revision,
                positions[identity],
                len(queue),
                images,
                discovery_info.get(identity),
                priority_reasons.get(identity),
            )
        if newly_completed:
            request_discovery_refresh()
        return view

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
                page = (
                    b'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="1">'
                    b"<title>Applying selection</title><p>Applying the LoRA selection&hellip;</p>"
                    if changing_scope.is_set()
                    else html
                )
                self.start_response(200, "text/html; charset=utf-8", len(page))
                self.wfile.write(page)
            elif changing_scope.is_set():
                self.reply(409, error="The LoRA selection changed. Reload this page.")
            elif self.path == "/lora-selection":
                if self.valid_token():
                    self.reply(200, **selection_view())
                else:
                    self.reply(403, error="Reopen the current gallery URL.")
            elif self.path == "/results" or self.path.startswith("/result-cards?"):
                if not self.valid_token():
                    self.reply(403, error="Reopen the current gallery URL.")
                    return
                only_targets = None
                if self.path != "/results":
                    try:
                        params = parse_qs(self.path.partition("?")[2], strict_parsing=True, max_num_fields=32)
                        names = params.get("target", [])
                        if set(params) != {"target"} or not names or any(len(name) > 1024 for name in names):
                            raise ValueError
                        only_targets = frozenset(names)
                    except ValueError:
                        self.reply(400, error="Invalid Results card selection.")
                        return
                try:
                    summary = results(only_targets)
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                    record_failure("http.failed", exc, method="GET", route="/results", status=500)
                    self.reply(500, error="Could not summarize the saved review. Check the output directory and retry.")
                else:
                    self.reply(200, **summary)
            elif (route := re.fullmatch(r"/refinement-batches(?:\?(history=1|batch=([0-9a-f]{32})))?", self.path)):
                if not self.valid_token():
                    self.reply(403, error="Reopen the current gallery URL.")
                    return
                try:
                    payload = batch_progress(include_history=route[1] == "history=1", awaited_batch=route[2])
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                    record_failure("http.failed", exc, method="GET", route="/refinement-batches", status=500)
                    status, payload = 500, {"error": "Could not read batch status. No work was resubmitted."}
                else:
                    status = 200
                try:
                    self.reply(status, **payload)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                    return  # the polling client left before its status response arrived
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
                except (OSError, sqlite3.Error) as exc:
                    record_failure("http.failed", exc, method="GET", route="/case", status=500)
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
            if self.path not in ("/save-votes", "/refine", "/refinement-batches", "/results-order", "/lora-selection"):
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
            limit = max(8192, len(lora_names) + 32) if self.path == "/lora-selection" else 8192
            if not 0 < size <= limit:
                self.reply(413, error="The gallery request is too large.")
                return
            try:
                raw = self.rfile.read(size)
                if len(raw) != size:
                    raise ValueError
                action = json.loads(raw)
            except (OSError, ValueError, TypeError, RecursionError):
                self.reply(400, error="Votes do not match this gallery or the answers are invalid.")
                return
            expect_vote = (
                self.path == "/refine"
                and isinstance(action, dict)
                and action.get("kind") == "open"
                and action.get("expect_vote") is True
                and isinstance(action.get("case_id"), str)
                and action["case_id"] in contexts
            )
            try:
                with action_lock:
                    if changing_scope.is_set():
                        raise ValueError("The LoRA selection changed. Reload this page.")
                    if self.path == "/refinement-batches":
                        with launch_lock:
                            saved = batch_action(action)
                    elif self.path == "/results-order":
                        saved = save_result_order(action)
                    elif self.path == "/lora-selection":
                        saved = {"reload": save_lora_selection(action)}
                        if saved["reload"]:
                            Thread(target=self.server.shutdown, daemon=True).start()
                    else:
                        saved = threshold_action(action) if self.path == "/refine" else save_action(action)
            except ValueError as exc:
                if expect_vote:
                    record("vote_not_opened", case_id=action["case_id"], reason="review_state_changed")
                self.reply(409, error=str(exc))
                return
            except (OSError, sqlite3.Error) as exc:
                record_failure("http.failed", exc, method="POST", route=self.path, status=500)
                message = (
                    "Could not save Results order."
                    if self.path == "/results-order"
                    else "Could not save the LoRA selection."
                    if self.path == "/lora-selection"
                    else "Could not write votes. Check the output directory and its permissions."
                )
                self.reply(500, error=message)
                return
            if expect_vote and not saved.get("pair"):
                reason = "no_pair_available" if saved.get("reason") == no_pair else "images_missing"
                record("vote_not_opened", case_id=action["case_id"], reason=reason)
            self.reply(200, **saved)

    scope = nullcontext(listener) if listener is not None else PilotHTTPServer(("127.0.0.1", 0), Handler)
    with scope as server:
        server.RequestHandlerClass = Handler
        host = f"127.0.0.1:{server.server_port}"
        origin = f"http://{host}"
        url = f"{origin}/"
        record("server.ready", cases=len(queue))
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
    if refresh_thread is not None:
        refresh_thread.join()
    return changing_scope.is_set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state", type=Path, default=Path(".dtflow"), help="DTFlow state directory (default: ./.dtflow)"
    )
    parser.add_argument("--target", help="exact LoRA identifier (case-insensitive)")
    parser.add_argument("--limit", type=int, metavar="N", help="cap the review queue (default: no cap)")
    parser.add_argument("--no-open", action="store_true", help="do not open the gallery in the default browser")
    parser.add_argument("-log", "--log", action="store_true", help="write shared DTFlow diagnostics under ./logs/")
    parser.add_argument("-x", "-dev", "--dev", action="store_true", help="also capture DTFlow development diagnostics")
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
    log_session = None
    if args.log or args.dev:
        from dtflow.logging_setup import LoggingSetupError, configure_logging

        try:
            directory = Path.cwd() / "logs"
            if local_path(directory) != directory:
                raise ValueError("Redirected log directory.")
            log_session = configure_logging(
                directory=directory,
                session=f"pilot-{uuid.uuid4().hex[:12]}",
                dev=args.dev,
                report_error=lambda _: print("Pilot log write failed; continuing without this entry.", file=sys.stderr),
            )
            print(f"Pilot log: {log_session.path}", flush=True)
        except (LoggingSetupError, OSError, ValueError):
            print("Could not start pilot logging in ./logs/; continuing without a log.", file=sys.stderr)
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
        eligible_rows = [row for row in rows if eligible_weights(item.weight for item in row.stack)]
        print(f"Excluded {len(rows) - len(eligible_rows)} saved images with a LoRA weight above 1.0.", flush=True)
        names = {item.name for row in eligible_rows for item in row.stack}
        lora_names = tuple(sorted(names, key=lambda name: (name.casefold(), name)))
        session = (
            uuid.uuid4().hex
            if args.ignore_history
            else hashlib.sha256(
                canonical([os.path.normcase(str(state)), (args.target or "").casefold(), args.limit]).encode("utf-8")
            ).hexdigest()
        )
        review_path = destination.with_name(REVIEW_DB_NAME)
        if not eligible_rows and not review_path.exists():
            print("No eligible saved images found; no gallery written.")
            return 0
        open_browser = not args.no_open
        with PilotHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as listener:
            while True:
                lora_selection = read_lora_selection(review_path)
                rows = [
                    row
                    for row in eligible_rows
                    if lora_selection is None or all(item.name in lora_selection for item in row.stack)
                ]
                print("Selecting cases…", flush=True)
                selection_start = time.monotonic()
                unique, metadata = {}, {}
                comparison_keys = {row.identity: discovery.comparison_key(row) for row in rows}
                for case in comparisons(rows, args.target):
                    identity = case_id(case)
                    unique[identity] = case
                    metadata[identity] = discovery.case_info(case, comparison_keys)
                for case, kind, shared in discovery.extra_cases(rows, comparison_keys, args.target):
                    identity = case_id(case)
                    if identity not in unique:
                        unique[identity] = case
                        metadata[identity] = discovery.case_info(case, comparison_keys, kind, shared)
                print(f"Case selection completed in {time.monotonic() - selection_start:.2f} s.", flush=True)
                print(
                    f"Successful attempts: {counts['successful']}; usable: {counts['usable']}; "
                    f"missing images: {counts['missing_image']}; missing sidecars: {counts['missing_sidecar']}; "
                    f"incomplete or unsupported metadata: {counts['incomplete']}; "
                    f"outside scope: {counts['out_of_scope']}."
                )
                queue_start = time.monotonic()
                priority_reasons = {}
                queue, excluded, unavailable, unfinished = prepare_review(
                    review_path,
                    session,
                    unique,
                    reviewed,
                    args.limit,
                    args.ignore_history,
                    metadata,
                    rows=rows,
                    keys=comparison_keys,
                    target=args.target,
                    priority_reasons=priority_reasons,
                )
                print(f"Review queue prepared in {time.monotonic() - queue_start:.2f} s.", flush=True)
                total = len(unique)
                print(f"Excluded {excluded} reviewed cases.", flush=True)
                if unavailable:
                    print(
                        f"{unavailable} saved queue cases are no longer available; their votes were kept.", flush=True
                    )
                if not unfinished:
                    print("No unfinished cases in this review queue; opening the gallery for Results.")
                targets = len({unique[key][0] for key in queue})
                kinds = Counter(metadata[key]["kind"] for key in queue)
                print(
                    f"Discovery queue: {kinds['exact']} exact-weight, {kinds['relaxed']} relaxed weight, "
                    f"{kinds['stack']} stack comparisons.",
                    flush=True,
                )
                print("Writing gallery…", flush=True)
                token = secrets.token_urlsafe(32)
                html = gallery(destination, token)
                print(
                    f"Queued {len(queue)} of {total} cases across {targets} distinct targets.\nGallery file: {destination}",
                    flush=True,
                )
                reloaded = serve_gallery(
                    review_path,
                    session,
                    queue,
                    unique,
                    html,
                    token,
                    open_browser=open_browser,
                    state=state,
                    fresh=args.ignore_history,
                    rows=rows,
                    log_enabled=log_session is not None,
                    diagnostic_dev=args.dev and log_session is not None,
                    discovery_info=metadata,
                    comparison_keys=comparison_keys,
                    priority_reasons=priority_reasons,
                    listener=listener,
                    lora_names=lora_names,
                    lora_selection=lora_selection,
                )
                if not reloaded:
                    break
                open_browser = False
    except (OSError, sqlite3.Error, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Could not build gallery: {exc}", file=sys.stderr)
        return 1
    finally:
        if log_session is not None:
            log_session.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
