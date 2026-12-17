"""Pilot-local blind refinement plans and canonical CLI configuration handoffs."""

from dataclasses import replace
from decimal import Decimal
import json
import re


PREFIX = "dtflow-pilot-refine-"
QUESTIONS = ("target_effect", "prompt_fidelity")
NON_IMAGE = {"tie", "cannot_tell", "skip"}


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
    if backend != "cloud":
        raise ValueError("The CLI cannot bind the recorded prepared assets on this backend.")
    if not original.seed or not 0 <= weight <= 3:
        raise ValueError("The recorded seed or proposed weight cannot be replayed faithfully by the CLI.")
    assets = {item.identifier: item.receipt_id for item in original.prepared_assets}
    if set(assets) != {item.identifier for item in original.loras} or not all(
        re.fullmatch(r"[a-zA-Z0-9_-]+", receipt) for receipt in assets.values()
    ):
        raise ValueError("Confirmed recorded asset receipts are missing or unsupported.")
    proposed = replace(
        original,
        loras=tuple(replace(item, weight=weight) if item.identifier == target else item for item in original.loras),
    )
    document = export_config(proposed)
    replay = resolve_request(parse_document(document), {})
    if (
        replace(
            replay,
            request_id=proposed.request_id,
            prepared_assets=proposed.prepared_assets,
            resolution_evidence=proposed.resolution_evidence,
        )
        != proposed
    ):
        raise ValueError("Some recorded request settings cannot be preserved by the CLI configuration.")

    def quote(value):
        return "'" + str(value).replace("'", "''") + "'"

    command = f"uv run dtflow generate --backend cloud --state {quote(state)} --config {quote(path)}"
    command += "".join(f" --asset {quote(receipt)}" for receipt in dict.fromkeys(assets.values()))
    return (json.dumps(document, indent=2, allow_nan=False) + "\n").encode("utf-8"), command
