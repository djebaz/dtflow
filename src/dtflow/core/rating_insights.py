"""Conservative observed-setting ranges over the existing scanned rating records.

No fitting, extrapolation or disk reads. Every result carries the exact typed membership rule used by Inspect.
"""

import math
from collections import defaultdict
from dataclasses import dataclass

from dtflow.core.rating_analysis import Group, Record, Tally, mean, names

TOLERANCE = 0.10
MAX_ROWS = 12


@dataclass(frozen=True, slots=True)
class Evidence:
    group: Group
    paired: int
    balanced: float | None
    duration: float | None
    timed_attempts: int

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

    @property
    def key(self) -> tuple:
        return ("insight", self.feature, self.context, self.name, self.values)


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
    omitted: tuple[int, int, int]
    metric: str
    minimum: int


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
    )


def context(record: Record, feature: str, name: str = "") -> tuple | None:
    """Never combine checkpoints, backends, modes, advanced settings or unknown resolved context."""
    if not (record.backend and record.operation and record.advanced and record.sampler):
        return None
    if record.width is None or record.height is None or record.steps is None or record.guidance is None:
        return None
    base = (record.model, record.backend, record.operation, record.advanced)
    resolution = (record.width, record.height)
    if feature == "weight":
        others = tuple(x for x in record.loras if x[0] != name)
        return base + (record.sampler, record.steps, record.guidance, resolution, others)
    if feature == "combination":
        return base + (record.sampler, record.steps, record.guidance, resolution, names(record))
    if feature == "resolution":
        return base + (record.sampler, record.steps, record.guidance, record.loras)
    if feature == "sampler":
        return base + (resolution, record.loras)
    if feature == "steps":
        return base + (resolution, record.loras, record.sampler, record.guidance)
    return base + (resolution, record.loras, record.sampler, record.steps)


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
        return record.width, record.height
    return getattr(record, feature)


def matching(record: Record, key: tuple) -> bool:
    _, feature, wanted, name, values = key
    return context(record, feature, name) == wanted and value_of(record, feature, name) in values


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
    enough = len(supported) >= 3 and (feature != "guidance" or xs[-1] - xs[0] > 0.10)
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
    # All choices contain a best supported value. Evidence size breaks near-best range ties, not rating ranks.
    chosen = max(anchored, key=lambda run: (sum(r.evidence.support(metric) for r in run), len(run), -run[0].values[0]))
    values = tuple(row.values[0] for row in chosen)
    selected = [record for x in values for record in points[x]]
    note = "Supported observed values only; no interpolation."
    if not enough or len(values) == 1:
        note = "Fixed observed setting; insufficient supported variation to infer an optimum."
    return Setting(feature, scoped, name, values, evidence(selected), rows, note, tied)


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
    return (
        max(candidates, key=lambda r: (r.evidence.support(metric), len(r.values), repr(r.values)))
        if candidates
        else None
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
    # Keep one best-supported context per LoRA, without pooling those contexts.
    ranked_weights = sorted(weight_rows, key=lambda r: _order(r, metric, minimum))
    by_name = {}
    for row in ranked_weights:
        by_name.setdefault(row.name, row)
    weights = tuple(by_name.values())
    combinations = tuple(
        sorted(
            (
                row
                for scoped, points in _points(records, "combination").items()
                if (row := _joint(points, scoped, metric, minimum))
            ),
            key=lambda r: _order(r, metric, minimum),
        )
    )
    resolutions = []
    for scoped, points in _points(records, "resolution").items():
        resolutions.extend(
            Setting("resolution", scoped, "", (value,), evidence(items)) for value, items in points.items()
        )
    resolutions.sort(key=lambda r: _order(r, metric, minimum))
    samplers = []
    sampler_points = _points(records, "sampler")
    for scoped, points in sampler_points.items():
        samplers.extend(Setting("sampler", scoped, "", (value,), evidence(items)) for value, items in points.items())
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
                row, *curves, tuple(sorted({r.steps for r in subset})), tuple(sorted({r.guidance for r in subset}))
            )
        )
    unknown = sum(context(r, "sampler") is None for r in records)
    return Overview(
        weights[:MAX_ROWS],
        combinations[:MAX_ROWS],
        tuple(resolutions[:MAX_ROWS]),
        tuple(sampling),
        unknown,
        (max(0, len(weights) - MAX_ROWS), max(0, len(combinations) - MAX_ROWS), max(0, len(resolutions) - MAX_ROWS)),
        metric,
        minimum,
    )
