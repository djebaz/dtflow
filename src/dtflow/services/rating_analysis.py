"""Explicit, bounded read-only comparisons over live Gallery evidence."""

import asyncio
import json
import sqlite3
from threading import Event
from time import monotonic

from dtflow.core.rating_analysis import ComparisonRow, RatingReport, bounded_label, comparison_keys, group_path
from dtflow.persistence import gallery
from dtflow.persistence.assets import read_lora_trigger_metadata
from dtflow.persistence.store import PersistenceError
from dtflow.services.gallery import item_from_record, load_detail, safe_metadata

MAX_OUTPUTS = 2000
MAX_GROUPS = 300
CONTROL_FIELDS = ("prompt", "negative_prompt", "seed", "width_px", "height_px")
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_METADATA_BYTES = 16 * 1024 * 1024
SECONDS = 15


class AnalysisCancelled(Exception):
    """Cooperative worker cancellation, delivered through the ordinary runner callback."""


async def analyze_ratings(state, query, grouping: str, cancelled: Event) -> RatingReport:
    mode = group_path(grouping)
    return await asyncio.to_thread(_analyze, state, query, mode, cancelled)


def _analyze(state, query, mode, cancelled):
    deadline = monotonic() + SECONDS
    records, request_bytes, partial = [], 0, ""
    with gallery.reader(state, read_budget_seconds=SECONDS) as db:
        if db is not None:
            for row in gallery.rating_records(db, query, MAX_OUTPUTS):
                if cancelled.is_set():
                    raise AnalysisCancelled
                if len(records) == MAX_OUTPUTS:
                    partial = f"Output limit ({MAX_OUTPUTS:,}); remaining matches were not analyzed."
                    break
                request_bytes += len(row["request_json"].encode("utf-8"))
                if request_bytes > MAX_REQUEST_BYTES or monotonic() > deadline:
                    partial = "Request-byte or time limit; remaining matches were not analyzed."
                    break
                records.append(dict(row))
    triggers, trigger_unavailable = {}, False
    if mode == "trigger":
        contents = set()
        for row in records:
            request = json.loads(row["request_json"])
            assets = request.get("prepared_assets", []) if isinstance(request, dict) else []
            for asset in assets if isinstance(assets, list) else []:
                if isinstance(asset, dict) and isinstance(asset.get("sha256"), str) and type(asset.get("size")) is int:
                    contents.add((asset["sha256"], asset["size"]))
        try:
            # Unknown or unbound names never borrow another file's trigger words.
            triggers = read_lora_trigger_metadata(state, tuple(sorted(contents)))
        except (PersistenceError, sqlite3.Error, OSError, ValueError):
            trigger_unavailable = True
    groups, metadata_bytes, scanned, missing = {}, 0, 0, 0
    signatures = set()
    for row in records:
        if cancelled.is_set():
            raise AnalysisCancelled
        if monotonic() > deadline:
            partial = "Time limit; remaining matches were not analyzed."
            break
        request = json.loads(row["request_json"])
        request = request if isinstance(request, dict) else {}
        # Reuse identity/schema/artifact validation and redaction, never decode images.
        detail = load_detail(item_from_record(row, state=state), state=state)
        metadata_bytes += len(detail.metadata_json.encode("utf-8"))
        if metadata_bytes > MAX_METADATA_BYTES:
            partial = "Metadata-byte limit; remaining matches were not analyzed."
            break
        metadata = json.loads(detail.metadata_json)
        unavailable = "metadata_status" in metadata
        effective = metadata.get("effective_configuration")
        effective = effective if isinstance(effective, dict) else {}
        artifacts = metadata.get("artifacts", [])
        artifacts = artifacts if isinstance(artifacts, list) else []
        output = next(
            (x.get("metadata", {}) for x in artifacts if isinstance(x, dict) and x.get("path") == row["path"]), {}
        )
        output = output if isinstance(output, dict) else {}
        keys = comparison_keys(safe_metadata(request), effective, output, mode, triggers)
        new_keys = set(keys) - groups.keys()
        if len(groups) + len(new_keys) > MAX_GROUPS:
            partial = f"Group limit ({MAX_GROUPS}); remaining matches were not analyzed."
            break
        scanned += 1
        signatures.add(tuple(json.dumps(request.get(k), sort_keys=True) for k in CONTROL_FIELDS))
        missing += unavailable
        for key in keys:
            group = groups.setdefault(key, [0, set(), [0] * 6, [0] * 6, 0])
            group[0] += 1
            group[1].add(row["attempt_id"])
            group[4] += unavailable
            for index, dimension in ((2, "adherence"), (3, "quality")):
                score = row[dimension]
                group[index][score if type(score) is int and 1 <= score <= 5 else 0] += 1
    rows = tuple(
        ComparisonRow(bounded_label(key), data[0], len(data[1]), tuple(data[2]), tuple(data[3]), data[4])
        for key, data in sorted(groups.items(), key=lambda pair: (-pair[1][0], pair[0]))
    )
    controlled = "same prompt, negative prompt, seed and size" if len(signatures) == 1 and len(rows) > 1 else ""
    return RatingReport(rows, scanned, missing, partial, trigger_unavailable, controlled)
