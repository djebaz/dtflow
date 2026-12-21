"""Shared LoRA Study result and attribution rules for native and standalone views."""

import json
from collections import defaultdict

from .matching import case_companions
from .refinement import criteria, describe_context, evidence, status
from .results import QUESTIONS


def index_contexts(cases, discovery_info, rows, pending_anchors):
    selected = {}
    contexts = {}
    by_context = {}
    for identity, (target, original) in cases.items():
        if discovery_info.get(identity, {}).get("kind") == "stack":
            continue
        _, base = original[0]
        descriptor = describe_context(base, next(i for i, item in enumerate(base.stack) if item.name == target))
        context = descriptor[-1]
        contexts[identity] = descriptor
        by_context.setdefault(context, identity)
        previous = selected.get(target)
        prefer = context in pending_anchors and (
            previous is None or contexts[previous][-1] not in pending_anchors or pending_anchors[context] == identity
        )
        if previous is None or prefer:
            selected[target] = identity

    # A companion can have valid discovery evidence even if it never headed a
    # discovery case in this exact stack. Give that projection a stable identity.
    attribution = {}
    for row in rows:
        for index, entry in enumerate(row.stack):
            if entry.weight <= 0:
                continue
            descriptor = describe_context(row, index)
            context = descriptor[-1]
            if context not in by_context:
                identity = "d-" + context
                contexts[identity] = descriptor
                by_context[context] = identity
            attribution[row.identity, index] = context

    return selected, contexts, by_context, attribution


def companion_count(identity, record, cases, discovery_info):
    case = cases.get(identity)
    if case is None or case[0] != record["target_lora"]:
        return None
    expected = {(row.identity, weight, weight is None) for weight, row in case[1]}
    saved = {
        (image["output_id"], image["target_weight"], image["target_removed"])
        for image in record["display_to_output"].values()
    }
    if saved != expected:
        return None
    return sum(not inactive for _, inactive in case_companions(case, discovery_info.get(identity)))


def discovery_signals(db, session, cases, discovery_info, contexts, attribution):
    signals = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    signed = defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))
    answered_sets = defaultdict(list)
    for identity, data in db.execute("SELECT case_id, data FROM votes WHERE session=?", (session,)):
        record = json.loads(data)
        companion_total = companion_count(identity, record, cases, discovery_info)
        if companion_total is None or discovery_info.get(identity, {}).get("kind", "exact") != "exact":
            # These votes rank Discovery comparisons but cannot attribute an effect to one LoRA.
            continue
        target, original = cases[identity]
        by_label = record["display_to_output"]
        outputs = {row.identity: row for _, row in original}
        for question in QUESTIONS:
            answer = record["answers"][question]
            if answer["revealed_before_vote"] is not False:
                continue
            is_set = answer["choice"] == "set"
            if is_set:
                selected = set(answer["selected"])
                picks = [(output, output in selected) for output in answer["offered"] if output in outputs]
                weights = {row.identity: weight for weight, row in original}
                answered_sets[contexts[identity][-1]].append(
                    {
                        "case": identity,
                        "question": question,
                        "outputs": [
                            {"output": output, "weight": weights[output], "passed": passed} for output, passed in picks
                        ],
                    }
                )
            else:
                picked = by_label.get(answer["choice"])
                picks = ((picked["output_id"], True),) if picked else ()
            for output, passed in picks:
                row = outputs[output]
                for index, entry in enumerate(row.stack):
                    context = attribution.get((row.identity, index))
                    if context is None:
                        continue
                    if question == "prompt_fidelity":
                        lane = "prompt"
                    elif entry.name == target:
                        lane = "plum"
                    else:
                        # A group failure cannot identify the failing companion or the target's own effect.
                        lane = "lavender" if passed else "companion_group"
                    key = (identity, row.identity)
                    if passed and (not is_set or question == "prompt_fidelity" or companion_total):
                        signals[context][lane][entry.weight].add(key)
                    if is_set and (question == "prompt_fidelity" or companion_total):
                        signed[context][lane][entry.weight][key] = passed
    return signals, signed, answered_sets


def estimate_support(signals, signed, records, contexts, by_context):
    support = defaultdict(lambda: defaultdict(dict))
    blocked = defaultdict(dict)
    for context, lanes in signals.items():
        prompt, lavender = lanes.get("prompt", {}), lanes.get("lavender", {})
        target = contexts[by_context[context]][0]
        grades = evidence(records.get(context, {}))
        marks = signed.get(context, {})
        for weight in (prompt.keys() | marks.get("prompt", {}).keys()) & lavender.keys():
            prompt_marks = marks.get("prompt", {}).get(weight, {})
            group_marks = marks.get("companion_group", {}).get(weight, {})
            lavender_marks = marks.get("lavender", {}).get(weight, {})
            if False in prompt_marks.values():
                blocked[context][weight] = (
                    "Conflicting Discovery prompt judgments" if prompt.get(weight) else "Discovery prompt rejected"
                )
                continue
            if any(False in grades.get((criterion, weight), ()) for criterion in criteria):
                blocked[context][weight] = "Direct refinement rejected at least one criterion"
                continue
            allowed_prompt, allowed_effect = prompt.get(weight, set()), lavender[weight]
            if prompt_marks or lavender_marks or group_marks:
                rejected = {output for (_, output), passed in group_marks.items() if not passed}
                joint = {output for _, output in allowed_prompt} & {output for _, output in allowed_effect}
                if not (joint - rejected):
                    blocked[context][weight] = (
                        "Companion effects rejected on the matching output"
                        if joint
                        else "No saved output passed both Discovery questions"
                    )
                    continue
                joint -= rejected
                allowed_prompt = {key for key in allowed_prompt if key[1] in joint}
                allowed_effect = {key for key in allowed_effect if key[1] in joint}
            support[target][weight][context] = {
                "prompt": sorted(allowed_prompt),
                "lavender": sorted(allowed_effect),
                "plum": sorted(lanes.get("plum", {}).get(weight, ())),
            }
    return support, blocked


def unique_images(sources):
    return len({output for _, output in sources})


def projection(identity, records, variants, signals, support, signed, blocked, answered_sets, contexts):
    target, base, _, _, stack, context = contexts[identity]
    grades = evidence(records)
    weights = (
        set(variants)
        | {weight for _, weight in grades}
        | {weight for counts in signals.values() for weight in counts}
        | {weight for counts in signed.values() for weight in counts}
    )
    stops = {
        lane: sorted(
            weight
            for (key, weight), marks in grades.items()
            if key == criterion and weight is not None and False in marks
        )
        for lane, criterion in (("prompt", "prompt"), ("lavender", "effect"))
    }
    for lane in ("prompt", "plum"):
        rejected = {weight for weight, marks in signed.get(lane, {}).items() if False in marks.values()}
        stops[lane] = sorted(set(stops.get(lane, [])) | rejected)
    estimate = [
        {"weight": weight, "local": context in contexts_at_weight, "contexts": contexts_at_weight}
        for weight, contexts_at_weight in sorted(support.items())
    ]
    estimated = [
        item["weight"]
        for item in estimate
        if item["local"] and not all(status(grades, criterion, item["weight"]) == "accepted" for criterion in criteria)
    ]
    points = [
        {"weight": weight, **{criterion: status(grades, criterion, weight) for criterion in criteria}}
        for weight in sorted(weights, key=lambda value: (value is None, value))
    ]
    return {
        "id": identity,
        "target": target,
        "stack": [[item.name, item.weight] for item in stack],
        "model": base.settings["request"]["model_id"],
        "settings": base.settings,
        "points": points,
        "discovery_signals": {
            lane: [(weight, unique_images(sources)) for weight, sources in sorted(counts.items())]
            for lane, counts in signals.items()
        },
        "discovery_stops": stops,
        "discovery_context": context[:12],
        "discovery_answered_sets": answered_sets,
        "discovery_set_details": [
            {"lane": lane, "weight": weight, "case": case, "output": output, "passed": passed}
            for lane, counts in sorted(signed.items())
            for weight, marks in sorted(counts.items())
            for (case, output), passed in sorted(marks.items())
        ],
        "discovery_estimate_blocks": sorted(blocked.items()),
        "estimated_weights": estimated,
        "estimate_support": estimate,
        "judgments": list(records.values()),
    }
