"""Pilot-local blind refinement plans and canonical CLI configuration handoffs."""

from contextlib import closing
from dataclasses import fields, replace
from decimal import Decimal
from itertools import pairwise
import json
import re
import sqlite3


from dtflow.services.lora_study.refinement import MAX_STACK_WEIGHT as MAX_STACK_WEIGHT, PREFIX as PREFIX

STACK_WEIGHT_NOTICE = "The pilot requires every LoRA weight to be 1.0 or below."
QUEUE_SOURCE = "pilot-refinement"
QUESTIONS = ("prompt_fidelity", "target_effect")
NON_IMAGE = {"tie", "cannot_tell", "skip"}
ENGINES = {"drawthings-cloud": ("DT+ Cloud", "cloud"), "drawthings-grpc": ("Draw Things Local", "local")}


def engine_name(backend):
    return ENGINES.get(backend, (backend, None))[0]


def config_name(test_id, index):
    return f"{PREFIX}{test_id}-{index + 1}.json"


def check_cloud_bindings(state, bindings, *, exact_queue=False):
    path = state / "assets.sqlite3"
    if path.resolve() != path or not path.is_file():
        raise ValueError("The original state's LoRA receipt database is unavailable.")
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            for item in bindings:
                if exact_queue:
                    # The verified original attempt pins the bytes. A refreshed or
                    # missing receipt is resolved by the active account at dispatch.
                    matched = db.execute(
                        """SELECT 1 FROM assets a WHERE a.asset_id=? AND a.kind='lora'
                        AND a.backend_id=? AND a.origin=? AND a.sha256=? AND a.size=? AND (
                            a.identifier=? OR EXISTS (SELECT 1 FROM asset_key_receipts k
                            WHERE k.asset_id=a.asset_id AND k.identifier=?)
                        )""",
                        (
                            item.receipt_id,
                            item.backend_id,
                            item.origin,
                            item.sha256,
                            item.size,
                            item.identifier,
                            item.identifier,
                        ),
                    ).fetchone()
                    if matched is None:
                        raise ValueError(f"No matching local receipt record for LoRA {item.identifier}.")
                    continue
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
    if all(value is not None for value in hints) and hints[0] != hints[1]:
        low, high = sorted(hints)
        candidate = intermediate(low, high, matching, set())
        if candidate:
            return [(high, weights[high]), (low, weights[low]), candidate]
    return variants


def intermediate(low, high, matching, tested):
    midpoint = (Decimal(str(low)) + Decimal(str(high))) / 2
    existing = [value for value in matching if low < value < high and value not in tested]
    if existing:
        weight = min(existing, key=lambda value: (abs(Decimal(str(value)) - midpoint), value))
        return weight, matching[weight]
    bounds = sorted({low, high, *(value for value in tested if value is not None and low < value < high)})
    for left, right in sorted(pairwise(bounds), key=lambda gap: (-(gap[1] - gap[0]), gap[0])):
        mid = (Decimal(str(left)) + Decimal(str(right))) / 2
        if mid <= 3:
            weight = float(mid.quantize(Decimal("0.01")))
            if left < weight < right:
                return weight, None
    return None


def picks(test):
    return {
        question: test["variants"][test["order"][ord(choice) - ord("A")]] if choice in ("A", "B", "C") else None
        for question, choice in test["answers"].items()
    }


def pending_question(test):
    return next((question for question in QUESTIONS if question not in test["answers"]), None)


def next_plan(case, catalog, test):
    """Keep the useful anchors, and add at most one new weight to a controlled comparison."""
    if test["exploratory"]:
        return None, "Exploratory results can't define a controlled follow-up."
    selected = list(picks(test).values())
    if any(item is None or item["weight"] is None for item in selected):
        return None, "The last comparison did not pick two numeric reference weights."
    low, high = sorted(selected, key=lambda item: item["weight"])
    if low["weight"] == high["weight"] == 0:
        return None, "Both questions preferred the image at explicit zero; there is no lower positive weight to try."
    target, variants = case
    baseline = variants[0][1]
    index = next(i for i, item in enumerate(baseline.stack) if item.name == target)
    context, _ = catalog.keys(baseline, index)
    tested = {item["weight"] for run in [*test.get("history", []), test] for item in run["variants"]}
    matching = catalog.matching.get(context, {})
    if low["weight"] == high["weight"]:
        lower = [item for item in test["variants"] if item["weight"] is not None and item["weight"] < high["weight"]]
        if not lower:
            lighter = [weight for weight in matching if 0 < weight < high["weight"] and weight not in tested]
            if not lighter:
                return (
                    None,
                    "Both questions picked the lightest tested weight, and no new lower positive match is saved.",
                )
            weight = max(lighter)
            return [dict(high), {"weight": weight, "output": matching[weight].identity}], None
        low = max(lower, key=lambda item: item["weight"])
    candidate = intermediate(low["weight"], high["weight"], matching, tested)
    if candidate is None:
        return (
            None,
            "No distinct unused weight or matching saved image fits between these references at the pilot's precision.",
        )
    weight, row = candidate
    return [dict(high), dict(low), {"weight": weight, "output": row.identity if row else None}], None


def validated_config(raw, target, weight, backend, state, name, *, exact_queue=False):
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
    if not 0 <= weight <= MAX_STACK_WEIGHT or any(item.weight > MAX_STACK_WEIGHT for item in original.loras):
        raise ValueError(STACK_WEIGHT_NOTICE)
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
    replay = resolve_request(parse_document(document), {}, config_name=name)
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
    check_cloud_bindings(state, original.prepared_assets, exact_queue=exact_queue)
    request = replace(
        replay,
        prepared_assets=proposed.prepared_assets,
        resolution_evidence=(*replay.resolution_evidence, ("source", QUEUE_SOURCE)),
    )
    return (json.dumps(document, indent=2, allow_nan=False) + "\n").encode("utf-8"), request, assets


def config_command(raw, target, weight, backend, state, path, *, exact_queue=False):
    content, _, assets = validated_config(raw, target, weight, backend, state, path.name, exact_queue=exact_queue)

    def quote(value):
        return "'" + str(value).replace("'", "''") + "'"

    command = f"uv run dtflow generate --backend cloud --state {quote(state)} --config {quote(path)}"
    command += "".join(f" --asset {quote(receipt)}" for receipt in dict.fromkeys(assets.values()))
    return content, command
