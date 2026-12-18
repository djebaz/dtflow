"""Read-only Discovery matching and vote priority for the LoRA pilot."""

import hashlib
import json
from collections import Counter, defaultdict
from itertools import combinations


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def comparison_key(row):
    """Ignore seed/sampler, not model, prompt, effective CFG, or the other controls."""
    settings = row.settings
    ignored = {"seed", "seed_mode", "sampler", "sampler_id", "sampler_wire_id", "sampler_wire_value"}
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


def case_info(case, keys, kind="exact", shared=()):
    target, variants = case
    base = variants[0][1]
    stacks = {row.identity: tuple(map(entry_key, row.stack)) for _, row in variants}
    options = sorted(set(stacks.values()))
    query = fingerprint([target, keys[base.identity], options])
    return {"query": query, "subject": target, "kind": kind, "shared": shared, "stacks": stacks}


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
        primary = next(
            (asset[0] for asset in additions[0] if not target or asset[0].casefold() == target),
            additions[0][0][0],
        )
        choices = [variations[key] for key in additions[:2]]
        if baseline:
            choices.append(baseline)
        signature = tuple(sorted(row.identity for row in choices))
        if signature in seen:
            continue
        seen.add(signature)
        yield (
            (
                primary,
                [(next((entry.weight for entry in row.stack if entry.name == primary), None), row) for row in choices],
            ),
            "stack",
            tuple(entry[0] for entry in anchor if entry[3] > 0),
        )


def rank_cases(ids, metadata, history):
    """Rank unresolved questions, not differences in seed or sampler."""
    coverage = Counter()
    seen_variants = defaultdict(lambda: defaultdict(set))
    strength = defaultdict(set)
    for identity, record in history:
        info = metadata.get(identity)
        if not info or record.get("target_lora") != info["subject"]:
            continue
        answers = record["answers"]
        if any(answer["revealed_before_vote"] is not False for answer in answers.values()):
            continue
        coverage[info["subject"]] += 1
        images = record["display_to_output"]
        for question, answer in answers.items():
            ids_by_label = {key: value["output_id"] for key, value in images.items()}
            selected = (
                answer["selected"]
                if answer["choice"] == "set"
                else [ids_by_label[answer["choice"]]]
                if answer["choice"] in ids_by_label
                else []
            )
            if selected:
                observed = frozenset(info["stacks"][key] for key in selected if key in info["stacks"])
                if observed:
                    seen_variants[info["subject"]][question, info["query"]].add(observed)
                    strength[info["subject"]].add(info["query"])

    def priority(identity):
        info = metadata[identity]
        subject = info["subject"]
        if not coverage[subject]:
            return (0, 0, info["kind"] != "stack", identity), "First blind evidence for this target"
        if any(len(variants) > 1 for variants in seen_variants[subject].values()):
            return (1, coverage[subject], info["kind"] != "stack", identity), "Check differing preferences"
        if strength[subject] and info["query"] not in strength[subject]:
            return (2, coverage[subject], info["kind"] != "stack", identity), "Check a preference in another context"
        return (3, coverage[subject], info["kind"] != "stack", identity), "Add evidence from saved images"

    ranked = sorted((priority(identity), identity) for identity in ids)
    return [identity for _, identity in ranked], {identity: reason for (_, reason), identity in ranked}
