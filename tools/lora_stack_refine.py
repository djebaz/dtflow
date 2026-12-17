"""Pilot-local blind refinement plans and canonical CLI configuration handoffs."""

from contextlib import closing
from dataclasses import fields, replace
from decimal import Decimal
import json
import re
import sqlite3


PREFIX = "dtflow-pilot-refine-"
QUESTIONS = ("target_effect", "prompt_fidelity")
NON_IMAGE = {"tie", "cannot_tell", "skip"}
ENGINES = {"drawthings-cloud": ("DT+ Cloud", "cloud"), "drawthings-grpc": ("Draw Things Local", "local")}


def engine_name(backend):
    return ENGINES.get(backend, (backend, None))[0]


def check_cloud_bindings(state, bindings):
    path = state / "assets.sqlite3"
    if path.resolve() != path or not path.is_file():
        raise ValueError("The original state's LoRA receipt database is unavailable.")
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            for item in bindings:
                matched = db.execute(
                    """SELECT 1 FROM assets AS a WHERE a.asset_id=? AND a.kind='lora'
                    AND a.backend_id=? AND a.origin=? AND a.sha256=? AND a.size=? AND (
                        (a.identifier=? AND a.state='confirmed' AND a.remote_id=?) OR EXISTS (
                            SELECT 1 FROM asset_key_receipts AS k WHERE k.asset_id=a.asset_id
                            AND k.state='confirmed' AND k.identifier=? AND k.remote_id=?
                        )
                    )""",
                    (
                        item.receipt_id,
                        item.backend_id,
                        item.origin,
                        item.sha256,
                        item.size,
                        item.identifier,
                        item.remote_id,
                        item.identifier,
                        item.remote_id,
                    ),
                ).fetchone()
                if matched is None:
                    raise ValueError(
                        "A LoRA used by the original image has no matching confirmed receipt in this state."
                    )
    except sqlite3.Error:
        raise ValueError("The original state's LoRA receipts could not be verified read-only.") from None


def variant_plan(case, catalog, hints):
    """Keep useful references and fill only the gaps needed by this comparison."""
    target, variants = case
    baseline = variants[0][1]
    index = next(i for i, item in enumerate(baseline.stack) if item.name == target)
    weights = dict(variants)
    context, _ = catalog.keys(baseline, index)
    matching = catalog.matching.get(context, {})
    if len(variants) == 2 and None in weights:
        # Compare actual numeric settings without equating omission with zero.
        high = variants[0][0]
        middle = float((Decimal(str(high)) / 2).quantize(Decimal("0.01")))
        if 0 < middle < high and middle <= 3:
            return [(high, baseline), (0, matching.get(0)), (middle, matching.get(middle))]
    if len(variants) == 2 and all(value is not None for value in hints) and hints[0] != hints[1]:
        low, high = sorted(hints)
        midpoint = (Decimal(str(low)) + Decimal(str(high))) / 2
        existing = [value for value in matching if low < value < high]
        if existing:
            weight = min(existing, key=lambda value: (abs(Decimal(str(value)) - midpoint), value))
            return [*variants, (weight, matching[weight])]
        if midpoint <= 3:
            weight = float(midpoint.quantize(Decimal("0.01")))
            if low < weight < high:
                return [*variants, (weight, None)]
    return variants


def config_command(raw, target, weight, backend, state, path):
    """Fail closed if the ordinary CLI config cannot round-trip the saved controls."""
    try:
        from dtflow.core.request_records import request_from_record
        from dtflow.services.config import export_config, parse_document, resolve_request
    except ImportError:
        raise ValueError("Launch the pilot with uv run to enable canonical DTFlow configs.") from None
    original = request_from_record(raw)
    selector = ENGINES.get(backend, (None, None))[1]
    if selector == "local" and original.prepared_assets:
        raise ValueError(
            "The Local CLI cannot pin the exact LoRA files recorded by this case; --asset is DT+ Cloud only."
        )
    if selector != "cloud":
        raise ValueError("The pilot has no verified CLI handoff for this recorded engine.")
    if not 0 <= weight <= 3:
        raise ValueError("The proposed weight is outside the pilot's supported range.")
    assets = {item.identifier: item.receipt_id for item in original.prepared_assets}
    if set(assets) != {item.identifier for item in original.loras} or not all(
        re.fullmatch(r"[a-zA-Z0-9_-]+", receipt) for receipt in assets.values()
    ):
        raise ValueError("The saved request does not identify a usable receipt for every LoRA.")
    if any(item.backend_id != backend or not item.family for item in original.prepared_assets):
        raise ValueError(
            "A saved LoRA receipt belongs to a different engine or is missing its Draw Things architecture."
        )
    proposed = replace(
        original,
        loras=tuple(replace(item, weight=weight) if item.identifier == target else item for item in original.loras),
    )
    document = export_config(proposed)
    replay = resolve_request(parse_document(document), {})
    restored = replace(
        replay,
        request_id=proposed.request_id,
        prepared_assets=proposed.prepared_assets,
        resolution_evidence=proposed.resolution_evidence,
    )
    if restored != proposed:
        changed = [
            field.name for field in fields(proposed) if getattr(restored, field.name) != getattr(proposed, field.name)
        ]
        raise ValueError("The CLI configuration cannot preserve: " + ", ".join(changed) + ".")
    check_cloud_bindings(state, original.prepared_assets)

    def quote(value):
        return "'" + str(value).replace("'", "''") + "'"

    command = f"uv run dtflow generate --backend {selector} --state {quote(state)} --config {quote(path)}"
    command += "".join(f" --asset {quote(receipt)}" for receipt in dict.fromkeys(assets.values()))
    return (json.dumps(document, indent=2, allow_nan=False) + "\n").encode("utf-8"), command
