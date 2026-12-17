"""Read-only vote analysis for one private LoRA stack pilot pass."""

from collections import Counter, defaultdict
from decimal import Decimal
import json


QUESTIONS = ("prompt_fidelity", "other_loras")
ROLES = ("highest", "lighter", "zero", "removed")


class Followups:
    """Look up candidate variants in the already scanned outputs, never on disk."""

    def __init__(self, rows, targets):
        self.matching = defaultdict(dict)
        self.same_asset = {}
        for row in rows:
            for index, item in enumerate(row.stack):
                if item.name not in targets or item.weight <= 0:
                    continue
                context, asset = self.keys(row, index)
                self.keep_first(self.matching[context], item.weight, row)
                self.keep_first(self.same_asset, (asset, item.weight), row)

    @staticmethod
    def keep_first(mapping, key, row):
        if key not in mapping or row.identity < mapping[key].identity:
            mapping[key] = row

    @staticmethod
    def keys(row, index):
        item = row.stack[index]
        asset = (item.name, item.wire, item.digest)
        return (row.key, row.stack[:index], row.stack[index + 1 :], asset), asset

    def plan(self, case, fidelity, companions):
        """One next step for two different image picks in a completed blind case."""
        target, variants = case
        baseline = variants[0][1]
        index = next(i for i, item in enumerate(baseline.stack) if item.name == target)
        if fidelity is None or companions is None:
            # Removal is not an explicit zero and must not anchor interpolation.
            return "removal", None, None
        low, high = sorted((fidelity, companions))
        tested = [weight for weight, _ in variants if weight is not None and low < weight < high]
        midpoint = (Decimal(str(low)) + Decimal(str(high))) / 2
        if tested:
            return "tested", tested[0], None

        context, asset = self.keys(baseline, index)
        matching = self.matching.get(context, {})
        between = [weight for weight in matching if low < weight < high]
        if between:
            weight = min(between, key=lambda value: (abs(Decimal(str(value)) - midpoint), value))
            return "matching", weight, matching[weight]
        # Propose one midpoint only if the desktop's editable range and precision can represent it.
        if midpoint > 3:
            return "no_editable_midpoint", None, None
        weight = float(midpoint.quantize(Decimal("0.01")))
        if not (low < weight < high and 0 < weight <= 3):
            return "no_editable_midpoint", None, None
        exploratory = self.same_asset.get((asset, weight))
        if exploratory is not None:
            return "exploratory", weight, exploratory
        return "prepare", weight, None


def _role(image, highest):
    if image["target_removed"]:
        return "removed"
    weight = image["target_weight"]
    if weight == 0:
        return "zero"
    return "highest" if weight == highest else "lighter"


def summarize_votes(db, session_id, *, positions=None, companion_count=None):
    """Project saved votes; optional case context comes from the already loaded pilot."""
    positions = positions or {}
    coverage = dict.fromkeys(("blind", "other_completed", "partial", "opened_only", "inconsistent"), 0)
    agreement = dict.fromkeys(("same_image", "different_image", "without_two_images"), 0)
    groups, completed = {}, []
    for identity, raw, complete in db.execute(
        "SELECT case_id, data, complete FROM votes WHERE session=?", (session_id,)
    ):
        record = json.loads(raw)
        answers = record["answers"]
        choices = {question: answers[question]["choice"] for question in QUESTIONS}
        answered = sum(choice is not None for choice in choices.values())
        if bool(complete) != (answered == len(QUESTIONS)):
            coverage["inconsistent"] += 1
            continue
        if not complete:
            coverage["partial" if answered else "opened_only"] += 1
            continue

        blind = all(answers[question]["revealed_before_vote"] is False for question in QUESTIONS)
        coverage["blind" if blind else "other_completed"] += 1
        images = record["display_to_output"]
        highest = max(
            image["target_weight"]
            for image in images.values()
            if not image["target_removed"] and image["target_weight"] > 0
        )
        roles = {label: _role(image, highest) for label, image in images.items()}
        options = tuple(role for role in ROLES if role in roles.values())
        picks = {question: roles.get(choice, choice) for question, choice in choices.items()}
        winners = [images[choice]["output_id"] for choice in choices.values() if choice in images]
        comparison = (
            ("same_image" if winners[0] == winners[1] else "different_image")
            if len(winners) == len(QUESTIONS)
            else "without_two_images"
        )
        companions = companion_count(identity, record) if companion_count is not None else None
        completed.append(
            {
                "id": identity,
                "position": positions.get(identity),
                "target": record["target_lora"],
                "companions": companions,
                "weights": {roles[label]: image["target_weight"] for label, image in images.items()},
                "answers": picks,
                "blind": blind,
                "comparison": comparison,
            }
        )
        if not blind:
            continue

        agreement[comparison] += 1
        group = groups.setdefault(
            (len(images), options),
            {
                "size": len(images),
                "options": options,
                "cases": 0,
                "answers": {question: Counter() for question in QUESTIONS},
            },
        )
        group["cases"] += 1
        for question, pick in picks.items():
            group["answers"][question][pick] += 1

    completed.sort(
        key=lambda case: (
            case["comparison"] != "different_image",
            not case["blind"],
            case["position"] is None,
            case["position"],
            case["id"],
        )
    )
    return {
        "coverage": coverage,
        "option_groups": [group for _, group in sorted(groups.items())],
        "agreement": agreement,
        "completed": completed,
    }
