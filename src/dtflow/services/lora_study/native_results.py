"""Read-only native LoRA Study projection; never opens the standalone store."""

import json
from contextlib import closing
from collections import defaultdict

from . import analysis, matching, refinement
from .results import summarize_votes


def _case_order(contexts, by_context, selected, signals, support, records, plans):
    visible = dict(selected)
    scores = {target: (0, 0, 0) for target in visible}
    for context, lanes in signals.items():
        identity = by_context[context]
        target = contexts[identity][0]
        matches = [seen for seen in support[target].values() if context in seen]
        score = (
            sum(len(seen) for seen in matches),
            sum(bool(seen[context]["plum"]) for seen in matches),
            sum(analysis.unique_images(sources) for weights in lanes.values() for sources in weights.values()),
        )
        if score > scores.get(target, (0, 0, 0)):
            scores[target] = score
            visible[target] = identity
    for known in (records, plans):
        for context in known:
            if context not in by_context:
                continue
            preferred = known[context].get("anchor") if known is plans else None
            identity = (
                preferred if preferred in contexts and contexts[preferred][-1] == context else by_context[context]
            )
            visible[contexts[identity][0]] = identity
        for target, identity in selected.items():
            if contexts[identity][-1] in known:
                visible[target] = identity
    return visible


def _table(db, table):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE name=? AND type='table'", (table,)).fetchone()


def _with_readiness(card, variants, records, plan):
    saved = set(variants)
    weights, reason = refinement.refinement_offer(variants, records)
    if plan:
        weights = [slot["weight"] for slot in plan["variants"]]
    supported = card["settings"]["backend"] == "drawthings-cloud"
    if supported:
        grid = list(refinement.REFINEMENT_GRID)
        card["grid_available"] = any(weight not in saved for weight in grid)
        card["grid_weights"] = grid
    if not weights:
        if supported and refinement.confirmed_weights(refinement.evidence(records), variants):
            boundary, explanation = refinement.boundary_weights(variants, records)
            if boundary:
                card["explore_boundary"] = True
                card["boundary_weights"] = boundary
                card["boundary_reason"] = explanation
        return {**card, "analysis_group": "complete", "notice": reason}
    missing = [weight for weight in weights if weight not in saved]
    if missing:
        if not supported:
            return {
                **card,
                "analysis_group": "blocked",
                "notice": "Generation unavailable. This recorded engine has no verified handoff.",
            }
        return {
            **card,
            "analysis_group": "missing",
            "action": "View missing images",
            "required": weights,
            "missing": missing,
        }
    estimated = set(card["estimated_weights"])
    grades = refinement.evidence(records)
    positive = [weight for weight in weights if weight is not None and weight > 0]
    direct = [
        [refinement.status(grades, criterion, weight) for criterion in refinement.criteria] for weight in positive
    ]
    if any(w in estimated and "untested" in marks for w, marks in zip(positive, direct, strict=True)):
        priority, hint = 3, "Check an estimated Sweet Spot"
    elif any("accepted" in marks and "untested" in marks for marks in direct):
        priority, hint = 2, "Complete a partially judged weight"
    else:
        priority, hint = 0, "Compare saved images"
    return {
        **card,
        "analysis_group": "vote",
        "analysis_priority": priority,
        "analysis_hint": hint,
        "action": "Vote on saved images",
        "required": weights,
    }


def snapshot(review):
    """Project the same evidence from a stable read snapshot, off the UI thread."""
    table, pending = "refinement_thresholds", "refinement_threshold_pending"
    with closing(matching.review_connection(review.path, read_only=True)) as db:
        db.execute("BEGIN")
        prefs = review.read_results_preferences(db)
        plans = (
            {
                context: json.loads(raw)
                for context, raw in db.execute(
                    f"SELECT context, data FROM {pending} WHERE session=?", (review.session,)
                )
            }
            if _table(db, pending)
            else {}
        )
        history = defaultdict(list)
        for handoff in review.refinement_queues._handoffs(db):
            history[handoff["context"]].append(handoff)
        anchors = {key: rows[-1]["anchor"] for key, rows in history.items()}
        anchors.update({key: value.get("anchor") for key, value in plans.items()})
        selected, contexts, by_context, attribution = analysis.index_contexts(
            review.cases, review.metadata, review.rows, anchors
        )
        records = defaultdict(dict)
        if _table(db, table):
            for context, pair, raw in db.execute(
                f"SELECT context, pair, data FROM {table} WHERE session=?", (review.session,)
            ):
                if context in by_context:
                    records[context][pair] = json.loads(raw)
        signals, signed, sets = analysis.discovery_signals(
            db, review.session, review.cases, review.metadata, contexts, attribution
        )
        summary = summarize_votes(
            db,
            review.session,
            positions={case: pos for pos, case in enumerate(review.queue, 1)},
            companion_count=lambda identity, record: analysis.companion_count(
                identity, record, review.cases, review.metadata
            ),
            eligible_cases=review.cases if prefs["selected"] is not None else None,
        )
    support, blocked = analysis.estimate_support(signals, signed, records, contexts, by_context)
    display_plans = {key: rows[-1] for key, rows in history.items()}
    display_plans.update(plans)
    visible = _case_order(contexts, by_context, selected, signals, support, records, display_plans)
    cards = []
    for target, identity in visible.items():
        descriptor = contexts[identity]
        context = descriptor[-1]
        variants, handoffs = review.refinement_queues.context_snapshot(descriptor, history.get(context, ()))
        judgments = records.get(context, {})
        card = analysis.projection(
            identity,
            judgments,
            variants,
            signals.get(context, {}),
            support.get(target, {}),
            signed.get(context, {}),
            blocked.get(context, {}),
            sets.get(context, []),
            contexts,
        )
        card["context"] = context
        card["saved_weights"] = sorted(variants, key=lambda value: (value is None, value))
        card = _with_readiness(card, variants, judgments, plans.get(context))
        for handoff in reversed(handoffs):
            pair = handoff["pair"]
            if pair in judgments and all(key in refinement.judgments(judgments[pair]) for key in refinement.criteria):
                continue
            card["handoff"] = handoff
            card["grid_available"] = card["explore_boundary"] = False
            if handoff["complete"]:
                card.update(
                    analysis_group="vote",
                    action="Vote on saved images",
                    analysis_priority=4,
                    analysis_hint="All requested variants are verified",
                    notice="",
                )
            elif handoff["kind"] == "manual":
                card.update(analysis_group="missing", action="View commands", notice="")
            elif handoff["queue"]:
                status = handoff["status"]
                card.update(
                    analysis_group="batch",
                    action="View in Queues"
                    if status != "queue unavailable"
                    else ("Resume queue setup" if handoff.get("recover_setup") else "Check for saved images"),
                    notice=(
                        f"Queue: {status} · {len(handoff['verified'])} of {len(handoff['weights'])} variants verified"
                    ),
                )
            break
        cards.append(card)
    return {**summary, "targets": cards, "order": prefs["order"], "session": review.session}
