"""Pilot-local blind refinement plans and canonical CLI configuration handoffs."""

from decimal import Decimal
from itertools import pairwise


from dtflow.services.lora_study.refinement_requests import (
    check_cloud_bindings as check_cloud_bindings,
    validated_config as validated_config,
)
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


def config_command(raw, target, weight, backend, state, path, *, exact_queue=False):
    content, _, assets = validated_config(raw, target, weight, backend, state, path.name, exact_queue=exact_queue)

    def quote(value):
        return "'" + str(value).replace("'", "''") + "'"

    command = f"uv run dtflow generate --backend cloud --state {quote(state)} --config {quote(path)}"
    command += "".join(f" --asset {quote(receipt)}" for receipt in dict.fromkeys(assets.values()))
    return content, command
