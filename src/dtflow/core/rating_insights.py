"""Conservative observed-setting ranges over the existing scanned rating records.

No fitting, extrapolation or disk reads. Every result carries the exact typed membership rule used by Inspect.
"""

import math
import json
from collections import defaultdict
from dataclasses import dataclass, replace

from dtflow.core.rating_analysis import Group, Record, Tally, mean, names

TOLERANCE = 0.10
# Resolutions are grouped, not listed by exact size: the nearest common ratio within RATIO_TOLERANCE
# (relative), else the exact ratio; then a size band by megapixels. One place, no user setting.
RATIOS = ((1, 1), (4, 5), (5, 4), (2, 3), (3, 2), (3, 4), (4, 3), (9, 16), (16, 9))
RATIO_TOLERANCE = 0.03
SIZE_CUTS_MP = (0.7, 1.4)
SIZE_BANDS = ("Small", "Medium", "Large")
MAX_ROWS = 12


@dataclass(frozen=True, slots=True)
class Evidence:
    group: Group
    paired: int
    balanced: float | None
    duration: float | None
    timed_attempts: int
    context_note: str = ""

    def score(self, metric: str, minimum: int) -> float | None:
        if metric == "balanced":
            return self.balanced if self.paired >= minimum else None
        return mean(self.group.counts(metric)) if self.group.rated(metric) >= minimum else None

    def support(self, metric: str) -> int:
        return self.paired if metric == "balanced" else self.group.rated(metric)


@dataclass(frozen=True, slots=True)
class Setting:
    feature: str
    context: tuple
    name: str
    values: tuple  # exact observed values, never an interval's unobserved interior
    evidence: Evidence
    points: tuple["Setting", ...] = ()
    note: str = ""
    tied: bool = False
    point_total: int = 0
    domain: tuple = ()
    observed_values: int = 0
    step: float = 0.0
    outside: Evidence | None = None
    duration_bounds: tuple = ()
    best_f: float | None = None
    best_q: float | None = None
    supported_values: int = 0
    weight_marks: tuple = ()
    poor_weight_runs: tuple = ()
    joint_poor_weights: tuple = ()
    joint_weight_set_count: int = 0
    sizes: tuple = ()  # resolution groups: the most frequent exact (width, height, images)
    size_count: int = 0  # resolution groups: distinct exact sizes, including those beyond `sizes`
    mean_pixels: float = 0.0  # resolution groups: mean pixel count of the group's images

    @property
    def key(self) -> tuple:
        # A run is contiguous in the fixed scan. Its inclusive bounds select exactly those recorded values.
        # Joint runs vary only one coordinate, so this never expands to an unobserved Cartesian product.
        mode = (
            "span"
            if self.feature in ("weight", "steps", "guidance")
            else "joint"
            if self.feature == "combination"
            else "exact"
        )
        values = (self.values[0], self.values[-1]) if mode != "exact" else self.values
        return ("insight", self.feature, self.context, self.name, values, mode)


@dataclass(frozen=True, slots=True)
class Sampling:
    setting: Setting
    steps: Setting | None
    guidance: Setting | None
    observed_steps: tuple
    observed_guidance: tuple


@dataclass(frozen=True, slots=True)
class Overview:
    weights: tuple[Setting, ...]
    combinations: tuple[Setting, ...]
    resolutions: tuple[Setting, ...]
    sampling: tuple[Sampling, ...]
    unknown: int
    omitted: tuple[int, int, int, int]
    metric: str
    minimum: int
    images: int = 0  # records in the scope
    rated_f: int = 0
    rated_q: int = 0


def evidence(records: list[Record]) -> Evidence:
    tally = Tally(track_attempts=True)
    paired, total, timings = 0, 0.0, {}
    for record in records:
        tally.add(record)
        if record.fidelity and record.quality:
            paired += 1
            total += (record.fidelity + record.quality) / 2
        if record.duration is not None:
            timings[record.attempt] = record.duration
    return Evidence(
        tally.frozen(),
        paired,
        total / paired if paired else None,
        sum(timings.values()) / len(timings) if timings else None,
        len(timings),
        _context_note(records),
    )


def _context_note(records: list[Record]) -> str:
    """Visible descriptive context; nuisance settings are allowed to vary, not falsely called controlled."""
    if not records:
        return "No observed context"

    def numeric(label, values):
        known = sorted({x for x in values if type(x) in (int, float)})
        text = f"{label} {known[0]:g}–{known[-1]:g}" if known else f"{label} unknown"
        missing = sum(x is None for x in values)
        return text + (f" ({missing} unknown)" if known and missing else "")

    samplers = {r.sampler for r in records if r.sampler}
    sizes = {(r.width, r.height) for r in records if r.width is not None and r.height is not None}
    loras = {r.loras for r in records}
    advanced = {r.advanced for r in records}
    editing = json.loads(records[0].conditioning) if records and records[0].conditioning else {}
    control = editing.get("control") or {}
    editing_text = "editing strength " + str(editing.get("strength", "unknown"))
    if control:
        editing_text += f" · ControlNet {control.get('input_type', 'unknown')} / {control.get('checkpoint', 'unknown')} strength {control.get('strength', 'unknown')}"
    return " · ".join(
        (
            f"backend {records[0].backend}",
            editing_text,
            "Sampler "
            + (next(iter(samplers)) if len(samplers) == 1 else f"mixed ({len(samplers)})" if samplers else "unknown"),
            numeric("steps", [r.steps for r in records]),
            numeric("CFG", [r.guidance for r in records]),
            "resolution "
            + (
                f"{next(iter(sizes))[0]}×{next(iter(sizes))[1]}"
                if len(sizes) == 1
                else f"mixed ({len(sizes)})"
                if sizes
                else "unknown"
            ),
            f"LoRA configurations {len(loras)}",
            f"advanced configurations {len(advanced)}",
        )
    )


def size_group(width: int, height: int) -> tuple[str, int]:
    """(ratio label, size band index) of an image size; the ratio snaps to a common one within the tolerance."""
    ratio = width / height
    near = min(RATIOS, key=lambda r: abs(ratio * r[1] / r[0] - 1))
    if abs(ratio * near[1] / near[0] - 1) <= RATIO_TOLERANCE:
        label = f"{near[0]}:{near[1]}"
    else:
        label = f"≈{ratio:.2f}:1"
    return label, sum(width * height / 1e6 >= cut for cut in SIZE_CUTS_MP)


def ratio_value(label: str) -> float:
    """Width over height of a ratio label from `size_group`."""
    wide, high = label.removeprefix("≈").split(":")
    return float(wide) / float(high)


def size_band_label(band: int) -> str:
    low, high = SIZE_CUTS_MP[0], SIZE_CUTS_MP[-1]
    span = (
        f"<{low:g} MP"
        if band == 0
        else f">{high:g} MP"
        if band == len(SIZE_CUTS_MP)
        else f"{SIZE_CUTS_MP[band - 1]:g}–{SIZE_CUTS_MP[band]:g} MP"
    )
    return f"{SIZE_BANDS[band]} · {span}"


def context(record: Record, feature: str, name: str = "") -> tuple | None:
    """Descriptive aggregation: checkpoint/backend/editing semantics stay separate; nuisance settings may vary."""
    if not (record.backend and record.operation and record.conditioning):
        return None
    base = (record.model, record.backend, record.operation, record.conditioning)
    if feature == "combination":
        return base + (names(record),)
    if feature == "steps":
        return base + (record.sampler, record.guidance) if record.sampler and record.guidance is not None else None
    if feature == "guidance":
        return base + (record.sampler, record.steps) if record.sampler and record.steps is not None else None
    return base


def value_of(record: Record, feature: str, name: str = ""):
    if feature == "weight":
        weights = [weight for identifier, weight in record.loras if identifier == name]
        return weights[0] if len(weights) == 1 else None
    if feature == "combination":
        return (
            tuple(weight for _, weight in record.loras)
            if len(record.loras) >= 2 and len(names(record)) == len(record.loras)
            else None
        )
    if feature == "resolution":
        return (
            (record.width, record.height)
            if type(record.width) is int and type(record.height) is int and record.width > 0 and record.height > 0
            else None
        )
    if feature == "sampler":
        return record.sampler or None
    return getattr(record, feature)


def matching(record: Record, key: tuple) -> bool:
    _, feature, wanted, name, values, mode = key
    if context(record, feature, name) != wanted:
        return False
    value = value_of(record, feature, name)
    if value is None:
        return False
    if feature == "resolution":
        value = size_group(*value)
    if mode == "outside":
        return not values[0] <= value <= values[1]
    if mode == "span":
        return values[0] <= value <= values[1]
    if mode == "joint":
        return len(value) == len(values[0]) and all(
            min(a, b) <= x <= max(a, b) for x, a, b in zip(value, values[0], values[1], strict=True)
        )
    return value in values


def _points(records: list[Record], feature: str, name: str = "") -> dict[tuple, dict]:
    groups = defaultdict(lambda: defaultdict(list))
    for record in records:
        scoped = context(record, feature, name)
        value = value_of(record, feature, name)
        if scoped is not None and value is not None:
            groups[scoped][value].append(record)
    return dict(groups)


def _order(setting: Setting, metric: str, minimum: int):
    score = setting.evidence.score(metric, minimum)
    return (-(score if score is not None else -1), -setting.evidence.support(metric), repr(setting.key))


def _numeric(points: dict, feature: str, scoped: tuple, name: str, metric: str, minimum: int) -> Setting | None:
    rows = tuple(Setting(feature, scoped, name, (x,), evidence(records)) for x, records in sorted(points.items()))
    supported = [row for row in rows if row.evidence.score(metric, minimum) is not None]
    if not supported:
        return None
    best = max(row.evidence.score(metric, minimum) for row in supported)
    tied = sum(math.isclose(row.evidence.score(metric, minimum), best, abs_tol=1e-9) for row in supported) > 1
    xs = [row.values[0] for row in rows]
    gaps = [b - a for a, b in zip(xs, xs[1:], strict=False) if b > a]
    gap = min(gaps) * 1.5 if gaps else 0
    if feature == "weight":
        gap = min(gap, 0.25)
    supported_span = supported[-1].values[0] - supported[0].values[0]
    enough = (
        len(supported) >= 3
        and (feature != "guidance" or supported_span > 0.10)
        and (feature != "steps" or supported_span >= 4)
    )
    runs, run = [], []
    for row in rows:
        score = row.evidence.score(metric, minimum)
        if score is None or score < best - TOLERANCE - 1e-9:
            if run:
                runs.append(run)
            run = []
            continue
        if run and (not enough or row.values[0] - run[-1].values[0] > gap + 1e-9):
            runs.append(run)
            run = []
        run.append(row)
    if run:
        runs.append(run)
    anchored = [
        run for run in runs if any(math.isclose(r.evidence.score(metric, minimum), best, abs_tol=1e-9) for r in run)
    ]

    def range_order(run):
        merged = evidence([record for row in run for record in points[row.values[0]]])
        return merged.score(metric, minimum), merged.support(metric), len(run), -run[0].values[0]

    chosen = max(anchored, key=range_order)
    values = tuple(row.values[0] for row in chosen)
    selected = [record for x in values for record in points[x]]
    note = "Supported observed values only; no interpolation."
    if len(rows) == 1:
        note = "Only one weight or parameter value observed in this context."
    elif len(supported) == 1:
        note = "Only one observed value meets the minimum rated sample count."
    elif len(values) == 1:
        note = "Best observed value; no supported neighbouring range."
    # A poor zone requires actual supported mean ratings of at most two stars.
    # Do not mark merely suboptimal or unrated observations as poor.
    weight_marks, poor_runs = (), []
    if feature == "weight":
        marks = []
        poor = []
        for row in rows:
            x = row.values[0]
            score = row.evidence.score(metric, minimum)
            state = "unknown" if score is None else "poor" if score <= 2 else "rated"
            marks.append((x, state))
            if state == "poor":
                if poor and x - poor[-1] > gap + 1e-9:
                    poor_runs.append((poor[0], poor[-1]))
                    poor = []
                poor.append(x)
            elif poor:
                poor_runs.append((poor[0], poor[-1]))
                poor = []
        if poor:
            poor_runs.append((poor[0], poor[-1]))
        weight_marks = tuple(marks)
    outside = (
        evidence([record for x, items in points.items() if not values[0] <= x <= values[-1] for record in items])
        if feature == "guidance" and len(values) > 1
        else None
    )
    durations = [row.evidence.duration for row in chosen if row.evidence.duration is not None]
    best_means = tuple(
        max(
            (
                mean(row.evidence.group.counts(dimension))
                for row in rows
                if row.evidence.group.rated(dimension) >= minimum
            ),
            default=None,
        )
        for dimension in ("fidelity", "quality")
    )
    return Setting(
        feature,
        scoped,
        name,
        values,
        evidence(selected),
        rows,
        note,
        tied,
        outside=outside,
        duration_bounds=(min(durations), max(durations)) if durations else (),
        best_f=best_means[0],
        best_q=best_means[1],
        supported_values=len(supported),
        weight_marks=weight_marks,
        poor_weight_runs=tuple(poor_runs),
    )


def _joint(points: dict, scoped: tuple, metric: str, minimum: int) -> Setting | None:
    supported = [(vector, evidence(records)) for vector, records in points.items()]
    supported = [(vector, ev) for vector, ev in supported if ev.score(metric, minimum) is not None]
    if not supported:
        return None
    best = max(ev.score(metric, minimum) for _, ev in supported)
    anchors = {vector for vector, ev in supported if math.isclose(ev.score(metric, minimum), best, abs_tol=1e-9)}
    candidates = []
    # One coordinate may vary; every other LoRA stays at its jointly observed exact weight.
    for axis in range(len(next(iter(points)))):
        lines = defaultdict(dict)
        for vector, records in points.items():
            lines[vector[:axis] + vector[axis + 1 :]][vector[axis]] = records
        for fixed, line in lines.items():
            row = _numeric(line, "weight", scoped, "", metric, minimum)
            if row is None:
                continue
            vectors = tuple(fixed[:axis] + (x,) + fixed[axis:] for x in row.values)
            if not anchors.intersection(vectors):
                continue
            selected = [record for vector in vectors for record in points[vector]]
            candidates.append(
                Setting("combination", scoped, "", vectors, evidence(selected), (), row.note, len(anchors) > 1)
            )
    if not candidates:
        return None
    chosen = max(
        candidates,
        key=lambda r: (
            r.evidence.score(metric, minimum),
            r.evidence.support(metric),
            len(r.values),
            repr(r.values),
        ),
    )
    # A red weight must belong to a poor joint vector differing from a
    # selected observed vector in only that coordinate. Never attribute a
    # multi-coordinate change to an individual LoRA.
    selected_vectors = set(chosen.values)
    fixed_contexts = [
        {vector[:axis] + vector[axis + 1 :] for vector in selected_vectors} for axis in range(len(chosen.values[0]))
    ]
    poor = [set() for _ in fixed_contexts]
    for vector, ev in supported:
        if vector in selected_vectors or ev.score(metric, minimum) > 2:
            continue
        for axis, contexts in enumerate(fixed_contexts):
            if vector[:axis] + vector[axis + 1 :] in contexts:
                poor[axis].add(vector[axis])
    return replace(
        chosen,
        joint_poor_weights=tuple(tuple(sorted(values)) for values in poor),
        joint_weight_set_count=len(points),
    )


def overview(records: list[Record], view) -> Overview:
    metric, minimum = view.metric, view.min_samples
    weight_rows = []
    weight_groups = defaultdict(lambda: defaultdict(list))
    for record in records:
        for name in names(record):
            scoped, value = context(record, "weight", name), value_of(record, "weight", name)
            if scoped is not None and value is not None:
                weight_groups[scoped, name][value].append(record)
    for (scoped, name), points in weight_groups.items():
        if row := _numeric(points, "weight", scoped, name, metric, minimum):
            weight_rows.append(row)
    # Preserve checkpoint-specific optima rather than discarding every checkpoint except a LoRA's global winner.
    ranked_weights = sorted(weight_rows, key=lambda r: _order(r, metric, minimum))
    by_name = {}
    for row in ranked_weights:
        by_name.setdefault((row.context[0], row.name), row)
    weights = tuple(by_name.values())
    combinations = tuple(
        sorted(
            (
                row
                for scoped, points in _points(records, "combination").items()
                if (row := _joint(points, scoped, metric, minimum))
            ),
            key=lambda r: (-r.joint_weight_set_count, _order(r, metric, minimum)),
        )
    )
    resolutions = []
    for scoped, points in _points(records, "resolution").items():
        groups = defaultdict(list)
        for size, items in points.items():
            groups[size_group(*size)].append((size, items))
        for group, parts in groups.items():
            images = sum(len(items) for _, items in parts)
            sizes = sorted(((w, h, len(items)) for (w, h), items in parts), key=lambda x: -x[2])
            resolutions.append(
                Setting(
                    "resolution",
                    scoped,
                    "",
                    (group,),
                    evidence([r for _, items in parts for r in items]),
                    sizes=tuple(sizes[:8]),
                    size_count=len(sizes),
                    mean_pixels=sum(w * h * n for w, h, n in sizes) / images,
                )
            )
    resolutions.sort(key=lambda r: _order(r, metric, minimum))
    samplers = []
    sampler_points = _points(records, "sampler")
    for scoped, points in sampler_points.items():
        samplers.extend(Setting("sampler", scoped, "", (value,), evidence(items)) for value, items in points.items())
    # Choose one shared editing context per checkpoint by support, NOT each sampler's best-scoring context.
    common, eligible_contexts = defaultdict(list), defaultdict(list)
    for row in samplers:
        if row.evidence.score(metric, minimum) is not None:
            eligible_contexts[row.context].append(row)
    for scoped, eligible in eligible_contexts.items():
        common[scoped[0]].append((scoped, len(eligible), sum(r.evidence.support(metric) for r in eligible)))
    chosen_contexts = {
        model: max(options, key=lambda x: (x[1], x[2], repr(x[0])))[0] for model, options in common.items()
    }
    samplers = [row for row in samplers if row.context == chosen_contexts.get(row.context[0])]
    samplers.sort(key=lambda r: _order(r, metric, minimum))
    per_model, seen, sampling = defaultdict(int), set(), []
    for row in samplers:
        model, sampler = row.context[0], row.values[0]
        if row.evidence.score(metric, minimum) is None or per_model[model] == 3 or (model, sampler) in seen:
            continue
        seen.add((model, sampler))
        per_model[model] += 1
        subset = sampler_points[row.context][sampler]
        curves = []
        for feature in ("steps", "guidance"):
            options = [
                curve
                for scoped, points in _points(subset, feature).items()
                if (curve := _numeric(points, feature, scoped, "", metric, minimum))
            ]
            curves.append(min(options, key=lambda r: _order(r, metric, minimum)) if options else None)
        sampling.append(
            Sampling(
                row,
                *curves,
                tuple(sorted({r.steps for r in subset if r.steps is not None})),
                tuple(sorted({r.guidance for r in subset if r.guidance is not None})),
            )
        )
    unknown = sum(context(r, "sampler") is None for r in records)
    return Overview(
        tuple(_compact(r) for r in weights[:MAX_ROWS]),
        tuple(_compact(r) for r in combinations[:MAX_ROWS]),
        tuple(_compact(r) for r in resolutions[:MAX_ROWS]),
        tuple(
            Sampling(
                _compact(r.setting),
                _compact(r.steps) if r.steps else None,
                _compact(r.guidance) if r.guidance else None,
                _endpoints(r.observed_steps),
                _endpoints(r.observed_guidance),
            )
            for r in sampling[:MAX_ROWS]
        ),
        unknown,
        (
            max(0, len(weights) - MAX_ROWS),
            max(0, len(combinations) - MAX_ROWS),
            max(0, len(resolutions) - MAX_ROWS),
            max(0, len(sampling) - MAX_ROWS),
        ),
        metric,
        minimum,
        len(records),
        sum(1 for r in records if r.fidelity),
        sum(1 for r in records if r.quality),
    )


def _endpoints(values):
    return values if len(values) <= 1 else (values[0], values[-1])


def _compact(setting: Setting) -> Setting:
    """Bound the GUI projection while the selection rule retains the exact fixed-scan run membership."""
    points = setting.points
    if not points:
        return replace(setting, values=_endpoints(setting.values), observed_values=len(setting.values))
    xs = [p.values[0] for p in points]
    indices = {round(i * (len(points) - 1) / 77) for i in range(78)}
    indices.update((xs.index(setting.values[0]), xs.index(setting.values[-1])))
    display = tuple(points[i] for i in sorted(indices))
    gaps = [b - a for a, b in zip(xs, xs[1:], strict=False) if b > a]
    return replace(
        setting,
        values=_endpoints(setting.values),
        points=display,
        point_total=len(points),
        domain=(xs[0], xs[-1]),
        observed_values=len(setting.values),
        step=min(gaps) if gaps else 0,
    )
