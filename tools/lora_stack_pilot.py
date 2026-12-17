"""Build a local blind-review gallery from committed DTFlow image sidecars."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import re
import sqlite3
import sys
import tempfile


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
    if len(finals) != 1 or local_path(Path(finals[0]["path"])) != image:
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
    return Output(f"{attempt}:0", image, stack, canonical(settings), settings)


def outputs(state, counts):
    root = (state / "outputs").resolve()
    if root != state / "outputs" or not root.is_dir():
        raise ValueError("Expected a non-redirected outputs directory.")
    db = (state / "attempts.sqlite3").resolve()
    if db != state / "attempts.sqlite3" or not db.is_file():
        raise ValueError("Expected a non-redirected attempts.sqlite3.")
    # Use the same committed artifact ordering as the gallery: outputs, then sidecar.
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        for attempt, backend, raw_request, artifacts in connection.execute(
            "SELECT attempt_id, backend_id, request_json, artifacts_json FROM attempts WHERE state='succeeded'"
        ):
            counts["successful"] += 1
            try:
                request = json.loads(raw_request)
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
                if not sidecar.is_file():
                    counts["missing_sidecar"] += 1
                    continue
                if not image.is_file():
                    counts["missing_image"] += 1
                    continue
                if image.suffix.lower() != ".png":
                    raise ValueError
                with image.open("rb") as stream:
                    if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                        raise ValueError
                yield read_output(attempt, backend, request, image, sidecar)
                counts["usable"] += 1
            except (KeyError, TypeError, ValueError, OSError, AttributeError, OverflowError):
                counts["incomplete"] += 1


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


def gallery(cases, state):
    payload = []
    for target, variants in cases:
        identity = canonical([target, sorted(row.identity for _, row in variants)])
        shuffled = list(variants)
        random.SystemRandom().shuffle(shuffled)
        payload.append(
            {
                "id": hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20],
                "target": target,
                "settings": variants[0][1].settings,
                "images": [
                    {
                        "label": chr(65 + i),
                        "id": row.identity,
                        "url": row.image.as_uri(),
                        "file": row.image.name,
                        "weight": weight,
                        "stack": [[item.name, item.weight, item.digest] for item in row.stack],
                    }
                    for i, (weight, row) in enumerate(shuffled)
                ],
            }
        )
    # Prevent prompt text from terminating the inert JSON script element.
    data = canonical(payload).replace("<", "\\u003c")
    template = Path(__file__).with_name("lora_stack_pilot.html").read_text(encoding="utf-8")
    temp = local_path(Path(tempfile.gettempdir()))
    checkout = Path(__file__).resolve().parents[1]
    if (
        temp.is_relative_to(state)
        or temp.is_relative_to(checkout)
        or any((parent / ".git").exists() for parent in (temp, *temp.parents))
    ):
        raise ValueError("System temp must be outside DTFlow state and Git checkouts.")
    destination = Path(tempfile.mkdtemp(prefix="dtflow-lora-pilot-", dir=temp)) / "index.html"
    destination.write_text(template.replace("<!-- CASE_DATA -->", data), encoding="utf-8", newline="\n")
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--state", type=Path, default=Path(".dtflow"), help="DTFlow state directory (default: ./.dtflow)"
    )
    parser.add_argument("--target", help="exact LoRA identifier (case-insensitive)")
    parser.add_argument("--limit", type=int, default=5, choices=range(1, 21), metavar="1–20")
    args = parser.parse_args()
    counts = Counter()
    try:
        state = local_path(args.state)
        cases = sorted(
            comparisons(outputs(state, counts), args.target),
            key=lambda case: (
                -len(case[1]),
                case[1][0][1].settings["request"]["seed"] == 0,
                case[0],
                tuple(row.identity for _, row in case[1]),
            ),
        )
        print(
            f"Successful attempts: {counts['successful']}; usable: {counts['usable']}; "
            f"missing images: {counts['missing_image']}; missing sidecars: {counts['missing_sidecar']}; "
            f"incomplete or unsupported metadata: {counts['incomplete']}; "
            f"outside scope: {counts['out_of_scope']}."
        )
        # A removal can be compatible with more than one historical target position.
        unique = {}
        for name, variants in cases:
            key = name, tuple(sorted(row.identity for _, row in variants))
            unique.setdefault(key, (name, variants))
        selected = list(itertools.islice(unique.values(), args.limit))
        if not selected:
            print("No exact recorded-setting cases found; no gallery written.")
            return 0
        print(f"Selected {len(selected)} of {len(unique)} cases: {gallery(selected, state)}")
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Could not build gallery: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
