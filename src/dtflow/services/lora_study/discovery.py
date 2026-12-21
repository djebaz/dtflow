"""Read-only Discovery matching and vote priority for the LoRA pilot."""

import hashlib
import json
from collections import Counter, defaultdict, deque
from itertools import combinations, islice


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def comparison_key(row):
    """Ignore seed, sampler and canvas size for saved-image matching."""
    settings = row.settings
    ignored = {
        "seed",
        "seed_mode",
        "sampler",
        "sampler_id",
        "sampler_wire_id",
        "sampler_wire_value",
        "width",
        "height",
        "width_px",
        "height_px",
    }
    return fingerprint(
        [
            settings["backend"],
            settings["server"],
            {key: value for key, value in settings["request"].items() if key not in ignored},
            {key: value for key, value in settings["effective"].items() if key not in ignored},
        ]
    )


def entry_key(entry):
    return entry.name, entry.wire, entry.digest, float(entry.weight)


def is_substack(smaller, larger):
    """Match ordered, unchanged entries; a swap or a different weight is not a removal."""
    remaining = iter(larger)
    return len(smaller) < len(larger) and all(entry in remaining for entry in smaller)


def case_info(case, keys, kind="exact", shared=()):
    target, variants = case
    base = variants[0][1]
    stacks = {row.identity: tuple(map(entry_key, row.stack)) for _, row in variants}
    options = sorted(set(stacks.values()))
    removal = False
    # Use exact asset identities for evidence and omit weight-only differences
    # from the diversity keys. A shared stack is its own evidence subject.
    common = set.intersection(*(set(stack) for stack in options))
    anchor = tuple(entry for entry in options[0] if entry in common and entry[3] > 0 and entry[0] in shared)
    if kind == "stack":
        subject = ("stack", anchor)
        companions = tuple(entry[:3] for entry in anchor)
        ordered = sorted(options, key=len)
        removal = (
            len(ordered) > 1
            and len(ordered[-1]) - len(ordered[0]) <= 2
            and all(is_substack(smaller, larger) for smaller, larger in zip(ordered, ordered[1:], strict=False))
        )
        query = fingerprint([subject, keys[base.identity], options])
    else:
        query = fingerprint([target, keys[base.identity], options])
        assets = sorted({entry[:3] for stack in options for entry in stack if entry[0] == target})
        subject = ("weight", tuple(assets))
        companions = tuple(entry[:3] for entry in options[0] if entry[0] != target and entry[3] > 0)
    focus = frozenset(entry[:3] for stack in options for entry in stack if entry not in common)
    request = base.settings["request"]
    context = fingerprint([request.get(key) for key in ("model_id", "prompt", "negative_prompt")])
    return {
        "query": query,
        "subject": target,
        "evidence_subject": subject,
        "kind": kind,
        "removal": removal,
        "shared": shared,
        "stacks": stacks,
        "companions": companions,
        "focus": focus,
        "context": context,
    }


def extra_cases(rows, keys, target):
    """Index fixed-stack weight runs and positive shared-stack subsets; never cross checkpoints."""
    by_stack, weights, branches = {}, defaultdict(dict), defaultdict(dict)
    target = target.casefold() if target else None
    for row in sorted(rows, key=lambda value: value.identity):
        key = keys[row.identity]
        stack = tuple(map(entry_key, row.stack))
        by_stack.setdefault((key, stack), row)
        for index, asset in enumerate(stack):
            if target and target != asset[0].casefold():
                continue
            rest = stack[:index] + stack[index + 1 :]
            weights[key, rest, index, asset[:3]].setdefault(asset[3], row)
        active = [index for index, entry in enumerate(stack) if entry[3] > 0]
        for removed_count in (0, 1, 2):
            for removed_indices in combinations(active, removed_count):
                removed = set(removed_indices)
                shared = tuple(entry for index, entry in enumerate(stack) if index not in removed)
                if not any(entry[3] > 0 for entry in shared):
                    continue
                extra = tuple(stack[index][:3] for index in removed_indices)
                branches[key, shared].setdefault(extra, row)

    for (key, rest, _index, asset), variants in sorted(weights.items()):
        positives = sorted((weight for weight in variants if weight > 0), reverse=True)
        chosen = [(weight, variants[weight]) for weight in positives[:2]]
        if 0 in variants:
            chosen.append((0, variants[0]))
        elif baseline := by_stack.get((key, rest)):
            chosen.append((None, baseline))
        if len(chosen) >= 2:
            yield (asset[0], chosen), "relaxed", ()

    seen = set()
    for (_key, anchor), variations in sorted(branches.items(), key=lambda item: (-len(item[0][1]), item[0])):
        baseline = variations.get(())
        additions = sorted(extra for extra in variations if extra)
        if target:
            additions.sort(key=lambda entries: not any(asset[0].casefold() == target for asset in entries))
        if not additions or (baseline is None and len(additions) < 2):
            continue
        if target and not any(asset[0].casefold() == target for asset in additions[0]):
            continue
        selections = [additions[:2]]
        if baseline:
            # Prefer one saved full stack plus its one- and two-removal
            # variants over unrelated additions around the same anchor.
            ladders = []
            full_stacks = {extra: tuple(map(entry_key, variations[extra].stack)) for extra in additions}
            for extra, full in full_stacks.items():
                if target and not any(asset[0].casefold() == target for asset in extra):
                    continue
                if not is_substack(anchor, full):
                    continue
                middle = None
                if len(extra) == 2:
                    for asset in sorted(extra):
                        middle_stack = full_stacks.get((asset,))
                        if middle_stack and is_substack(anchor, middle_stack) and is_substack(middle_stack, full):
                            middle = (asset,)
                            break
                ladders.append((middle is None, -len(extra), extra, middle))
            if ladders:
                _, _, extra, middle = min(ladders)
                ladder = [extra, middle] if middle else [extra]
                if not set(selections[0]).issubset(ladder):
                    selections.insert(0, ladder)
                else:
                    selections[0] = ladder
        for selected in selections:
            primary = next(
                (asset[0] for asset in selected[0] if not target or asset[0].casefold() == target),
                selected[0][0][0],
            )
            choices = [variations[key] for key in selected]
            if baseline:
                choices.append(baseline)
            signature = tuple(sorted(row.identity for row in choices))
            if signature in seen:
                continue
            seen.add(signature)
            yield (
                (
                    primary,
                    [
                        (next((entry.weight for entry in row.stack if entry.name == primary), None), row)
                        for row in choices
                    ],
                ),
                "stack",
                tuple(entry[0] for entry in anchor if entry[3] > 0),
            )


def rank_cases(ids, metadata, history, previous=None, *, explain=()):
    """Interleave subjects and contexts before using informative evidence to break ties."""
    coverage = Counter()
    observations = defaultdict(lambda: defaultdict(set))
    strength = defaultdict(set)
    for identity, record in history:
        info = metadata.get(identity)
        if (
            not info
            or record.get("target_lora") != info["subject"]
            or record.get("comparison_kind", "exact") != info["kind"]
        ):
            continue
        subject = info["evidence_subject"]
        labels = {key: value["output_id"] for key, value in record["display_to_output"].items()}
        offered = tuple(sorted(set(info["stacks"].values())))
        informative = False
        for question, answer in record["answers"].items():
            choice = answer["choice"]
            if answer["revealed_before_vote"] is not False or choice in (None, "skip", "cannot_tell"):
                continue
            if choice == "set" or choice in labels:
                selected = answer["selected"] if choice == "set" else [labels[choice]]
                observed = frozenset(info["stacks"][key] for key in selected if key in info["stacks"])
                if not observed:
                    continue
                outcome = ("selected", observed)
            elif choice in ("none_fit", "none_visible", "tie"):
                outcome = (choice, frozenset())
            else:
                continue
            informative = True
            # Compare the same offered weight/stack alternatives across contexts,
            # not identical image fingerprints. Context-dependent preferences
            # are a reason to explore, not proof that either vote was wrong.
            mode = "set" if choice == "set" else "preference"
            observations[subject][question, offered, mode].add(outcome)
        if informative:
            coverage[subject] += 1
            strength[subject].add(info["query"])

    differing = {
        (subject, offered)
        for subject, questions in observations.items()
        for (_, offered, _), outcomes in questions.items()
        if len(outcomes) > 1
    }

    def priority(identity):
        info = metadata[identity]
        subject = info["evidence_subject"]
        addition_or_swap = info["kind"] == "stack" and not info["removal"]
        if not coverage[subject]:
            bucket, reason = 0, "Explore a subject with no informative blind evidence"
        elif (subject, tuple(sorted(set(info["stacks"].values())))) in differing:
            bucket, reason = 1, "Explore differing preferences in comparable alternatives"
        elif info["query"] not in strength[subject]:
            bucket, reason = 2, "Explore a new comparison context"
        else:
            bucket, reason = 3, "Diversify evidence from saved images"
        if info["removal"]:
            reason = "Check whether a simpler stack is enough"
        removal_options = len(info["stacks"]) if info["removal"] else 0
        return (addition_or_swap, -removal_options, bucket, coverage[subject], identity), reason

    ids = tuple(dict.fromkeys(ids))
    priorities = {identity: priority(identity) for identity in dict.fromkeys((*ids, *explain))}
    buckets = defaultdict(lambda: defaultdict(deque))
    for identity in sorted(ids, key=lambda key: priorities[key][0]):
        info = metadata[identity]
        buckets[info["evidence_subject"]][info["companions"], info["context"]].append(identity)

    # Each round visits every remaining subject once. Within each subject,
    # rotate through distinct companion/context groups before repeating one.
    groups = {
        subject: deque(sorted(by_context.values(), key=lambda items: priorities[items[0]][0]))
        for subject, by_context in buckets.items()
    }
    ranked = []
    last = metadata.get(previous)
    while groups:
        subjects = deque(sorted(groups, key=lambda subject: priorities[groups[subject][0][0]][0]))
        while subjects:
            # Bounded lookahead avoids consecutive contexts where alternatives
            # exist without repeatedly sorting the entire remaining library.
            def diversity(subject, previous_info=last):
                info = metadata[groups[subject][0][0]]
                return (
                    priorities[groups[subject][0][0]][0][0],
                    bool(previous_info and info["evidence_subject"] == previous_info["evidence_subject"]),
                    bool(previous_info and info["focus"] & previous_info["focus"]),
                    bool(previous_info and info["context"] == previous_info["context"]),
                    bool(previous_info and info["companions"] == previous_info["companions"]),
                    priorities[groups[subject][0][0]][0],
                )

            subject = min(islice(subjects, 8), key=diversity)
            subjects.remove(subject)
            contexts = groups[subject]
            options = contexts.popleft()
            identity = options.popleft()
            ranked.append(identity)
            last = metadata[identity]
            if options:
                contexts.append(options)
            if not contexts:
                del groups[subject]
    return ranked, {identity: reason for identity, (_, reason) in priorities.items()}
