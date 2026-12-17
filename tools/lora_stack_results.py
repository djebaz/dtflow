"""Read-only vote analysis for one private LoRA stack pilot pass."""

from collections import Counter
import json


QUESTIONS = ("prompt_fidelity", "other_loras")
ROLES = ("highest", "lighter", "zero", "removed")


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
                "none_visible_available": 0,
                "none_visible_unknown": 0,
                "answers": {question: Counter() for question in QUESTIONS},
            },
        )
        group["cases"] += 1
        for question, pick in picks.items():
            group["answers"][question][pick] += 1
        if companions or picks["other_loras"] == "none_visible":
            # A saved None visible answer also proves that the option was offered.
            group["none_visible_available"] += 1
        elif companions is None:
            group["none_visible_unknown"] += 1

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
