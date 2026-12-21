"""Shared saved-image refinement controls, grading and linked-output validation."""

from dataclasses import replace
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from itertools import pairwise

from . import matching as rules

PREFIX = "dtflow-pilot-refine-"
MAX_STACK_WEIGHT = 1.0
QUEUE_SOURCE = "pilot-refinement"
REFINEMENT_ANCHORS = (0.5, 1)
REFINEMENT_COVERAGE = ((0.2, 0.3, 0.2), (0.7, 0.8, 0.8))
criteria = ("prompt", "effect")
choices = {"a": (True, False), "b": (False, True), "both": (True, True), "neither": (False, False), "uncertain": ()}
no_pair = "No untested positive weights remain in saved images."
no_valid_weight = "No weight passed both criteria in this context. No further generation is suggested."
max_refine_images = 10


def describe_context(row, index):
    entry = row.stack[index]
    asset = replace(entry, weight=0)
    stack = row.stack[:index] + row.stack[index + 1 :]
    context = hashlib.sha256(
        rules.canonical([row.key, index, repr(asset), [repr(item) for item in stack]]).encode()
    ).hexdigest()
    return entry.name, row, index, asset, stack, context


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


def refinement_offer(variants, records, *, explore_boundary=None):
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
    if explore_boundary is not None:
        return explore_boundary(variants, records)
    return None, no_pair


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


def linked_output(state, attempt, base, index, variant):
    paths = json.loads(attempt[3])
    if not isinstance(paths, list) or len(paths) != 2:
        raise ValueError("The attempt did not record one image and one sidecar.")
    image, sidecar = (rules.local_path(Path(path)) for path in paths)
    root = state / "outputs"
    if rules.local_path(root) != root or not all(path.is_relative_to(root) for path in (image, sidecar)):
        raise ValueError("The recorded artifacts are outside the original outputs folder.")
    if image.suffix.lower() != ".png" or not image.is_file():
        raise ValueError("The recorded PNG is missing or is not a regular file.")
    if sidecar.suffix.lower() != ".json" or not sidecar.is_file():
        raise ValueError("The recorded JSON sidecar is missing or is not a regular file.")
    request = json.loads(attempt[2])
    expected_source = QUEUE_SOURCE if variant.get("request_id") else "cli"
    if dict(request.get("resolution_evidence", [])).get("source") != expected_source:
        raise ValueError("The attempt does not record the expected refinement submission.")
    if expected_source == QUEUE_SOURCE:
        assets = request["prepared_assets"]
        if "asset_identity_digest" in variant:
            matches = asset_identity_digest(assets) == variant["asset_identity_digest"]
        else:
            # The earlier pilot did not allow receipt changes.
            matches = hashlib.sha256(rules.canonical(assets).encode("utf-8")).hexdigest() == variant["receipt_digest"]
        if not matches:
            raise ValueError("The saved attempt does not use the recorded exact LoRA content.")
    with image.open("rb") as stream:
        if stream.read(8) != b"\x89PNG\r\n\x1a\n":
            raise ValueError("The recorded image is not a PNG.")
    try:
        row, _ = rules.read_output(attempt[0], attempt[1], request, image, sidecar)
    except (KeyError, OSError, TypeError, ValueError, OverflowError):
        raise ValueError("The sidecar does not validate against the saved attempt and final image.") from None
    expected = base.stack[:index] + (replace(base.stack[index], weight=variant["weight"]),) + base.stack[index + 1 :]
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


def asset_identity_digest(assets):
    fields = ("backend_id", "origin", "identifier", "sha256", "size", "family")
    return hashlib.sha256(
        rules.canonical([[asset[key] for key in fields] for asset in assets]).encode("utf-8")
    ).hexdigest()


MIN_GENERATED_REFINEMENT_GAP = Decimal("0.08")
REFINEMENT_GRID = (0, 0.2, 0.5, 0.8, 1)
PREFERRED_REFINEMENT_MIDPOINTS = {0.25: 0.2, 0.75: 0.8}
FINE_ENOUGH = "Refinement is fine enough. New images require a weight difference of at least 0.08."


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


def below_generation_gap(left, right):
    return (
        left is not None
        and right is not None
        and abs(Decimal(str(right)) - Decimal(str(left))) < MIN_GENERATED_REFINEMENT_GAP
    )


def boundary_weights(variants, records):
    """Optionally explore accepted/rejected boundaries after initial coverage."""
    grades = evidence(records)
    positive = sorted(weight for weight in variants if weight is not None and weight > 0)
    confirmed = confirmed_weights(grades, positive)
    rejected = {
        weight for weight in positive if any(status(grades, criterion, weight) == "rejected" for criterion in criteria)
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
        candidate = intermediate(low, high, {}, tested | set(missing))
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
    return None, FINE_ENOUGH
