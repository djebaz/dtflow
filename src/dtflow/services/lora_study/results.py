"""Read-only vote analysis for one private LoRA stack pilot pass."""

from collections import Counter, defaultdict
import json


QUESTIONS = ("prompt_fidelity", "other_loras")
ROLES = ("highest", "lighter", "zero", "removed")


class Followups:
    """Look up candidate variants in the already scanned outputs, never on disk."""

    def __init__(self, rows, targets):
        self.matching = defaultdict(dict)
        self.examples = {}
        for row in rows:
            for index, item in enumerate(row.stack):
                if item.name not in targets:
                    continue
                context, _ = self.keys(row, index)
                self.keep_first(self.matching[context], item.weight, row)
                self.keep_first(self.examples, (row.settings["backend"], item.name, item.digest, item.weight), row)

    @staticmethod
    def keep_first(mapping, key, row):
        if key not in mapping or row.identity < mapping[key].identity:
            mapping[key] = row

    @staticmethod
    def keys(row, index):
        item = row.stack[index]
        asset = (item.name, item.wire, item.digest)
        return (row.key, row.stack[:index], row.stack[index + 1 :], asset), asset


def _role(image, highest):
    if image["target_removed"]:
        return "removed"
    weight = image["target_weight"]
    if weight == 0:
        return "zero"
    return "highest" if weight == highest else "lighter"


def summarize_votes(db, session_id, *, positions=None, companion_count=None, eligible_cases=None):
    """Project saved votes; optional case context comes from the already loaded pilot."""
    positions = positions or {}
    coverage = dict.fromkeys(("blind", "other_completed", "partial", "opened_only", "inconsistent"), 0)
    agreement = dict.fromkeys(("same_image", "different_image", "without_two_images"), 0)
    groups, completed = {}, []
    blind_kinds = Counter()
    set_stats = {question: Counter() for question in QUESTIONS}
    for identity, raw, complete in db.execute(
        "SELECT case_id, data, complete FROM votes WHERE session=?", (session_id,)
    ):
        if eligible_cases is not None and identity not in eligible_cases:
            continue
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
        kind = record.get("comparison_kind", "exact")
        stack_comparison = kind == "stack"
        if blind:
            blind_kinds[kind] += 1
        if stack_comparison:
            roles = {label: label for label in images}
        else:
            highest = max(
                image["target_weight"]
                for image in images.values()
                if not image["target_removed"] and image["target_weight"] > 0
            )
            roles = {label: _role(image, highest) for label, image in images.items()}
        options = tuple(role for role in ROLES if role in roles.values())
        picks = {question: roles.get(choice, choice) for question, choice in choices.items()}
        set_answers = {}
        for question, answer in answers.items():
            if answer["choice"] != "set":
                continue
            accepted = set(answer["selected"])
            set_answers[question] = [
                {
                    "label": label,
                    "weight": image["target_weight"],
                    "output": image["output_id"],
                    "passed": image["output_id"] in accepted,
                }
                for label, image in sorted(images.items())
            ]
        winners = [images[choice]["output_id"] for choice in choices.values() if choice in images]
        comparison = (
            ("same_image" if winners[0] == winners[1] else "different_image")
            if len(winners) == len(QUESTIONS)
            else "without_two_images"
        )
        if set_answers:
            comparison = "set_answer"
        companions = companion_count(identity, record) if companion_count is not None else None
        completed.append(
            {
                "id": identity,
                "position": positions.get(identity),
                "target": record["target_lora"],
                "companions": companions,
                "stack_comparison": stack_comparison,
                "weights": (
                    {}
                    if stack_comparison
                    else {roles[label]: image["target_weight"] for label, image in images.items()}
                ),
                "answers": picks,
                "set_answers": set_answers,
                "blind": blind,
                "comparison": comparison,
            }
        )
        if not blind:
            continue

        if not set_answers:
            agreement[comparison] += 1
        for question, outcomes in set_answers.items():
            stats = set_stats[question]
            stats["answers"] += 1
            stats["offered"] += len(outcomes)
            stats["passed"] += sum(choice["passed"] for choice in outcomes)
            stats["failed"] += sum(not choice["passed"] for choice in outcomes)
        if stack_comparison or len(set_answers) == len(QUESTIONS):
            continue
        group = groups.setdefault(
            (len(images), options),
            {
                "size": len(images),
                "options": options,
                "cases": 0,
                "answers": {question: Counter() for question in QUESTIONS},
                "legacy_denominators": Counter(),
            },
        )
        group["cases"] += 1
        for question, pick in picks.items():
            if question not in set_answers:
                group["answers"][question][pick] += 1
                group["legacy_denominators"][question] += 1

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
        "blind_kinds": blind_kinds,
        "option_groups": [group for _, group in sorted(groups.items())],
        "agreement": agreement,
        "set_stats": set_stats,
        "completed": completed,
    }
