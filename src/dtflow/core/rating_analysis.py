"""Qt-free, descriptive projections over compact per-output rating records; never predictions.

One scan turns every saved output into a small typed ``Record``. Every tab, sort, weight-bin width and minimum
sample count is then a pure in-memory projection of those records, so changing a control never reads the disk.
"""

import json
import math
import re
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from dtflow.core.models import is_finite_number

POOR = (1, 2)
MAX_TERMS_PER_OUTPUT = 200
MAX_TERM_ROWS = 60
MAX_PAIR_LORAS = 12
MAX_COMBINATIONS = 60
MAX_TRIGGER_ROWS = 40
MAX_TERM_WEIGHT_ROWS = 8
NO_LORA = ""  # key of outputs recorded without any LoRA

LoraKey = tuple[str, float]  # (recorded identifier, recorded weight)
Dist = tuple[int, ...]  # unrated, then 1..5 stars


@dataclass(frozen=True, slots=True)
class Record:
    identity: str
    attempt: str
    model: str
    loras: tuple[LoraKey, ...]  # sorted by identifier
    terms: frozenset[str]
    # (lora identifier, phrase, state, explicit weight): state is present, absent or unknown (phrase "")
    triggers: tuple[tuple[str, str, str, float | None], ...]
    fidelity: int  # 0 = unrated, else 1..5
    quality: int
    backend: str = ""
    operation: str = ""
    width: int | None = None
    height: int | None = None
    sampler: str = ""
    steps: int | None = None
    guidance: float | None = None
    advanced: str = ""  # canonical recorded settings; empty = unknown
    duration: float | None = None  # recorded backend-call elapsed seconds, never timestamp subtraction
    conditioning: str = ""  # matched editing configuration; source attempt identity is not a setting


class Tally:
    """Outputs and the two independent rating distributions of one group."""

    __slots__ = ("n", "f", "q", "attempts")

    def __init__(self, track_attempts: bool = False):
        self.n = 0
        self.f = [0] * 6
        self.q = [0] * 6
        self.attempts = set() if track_attempts else None

    def add(self, record: Record) -> None:
        self.n += 1
        self.f[record.fidelity] += 1
        self.q[record.quality] += 1
        if self.attempts is not None:
            self.attempts.add(record.attempt)

    def merge(self, other: "Tally") -> None:
        self.n += other.n
        for index in range(6):
            self.f[index] += other.f[index]
            self.q[index] += other.q[index]

    def minus(self, other: "Tally") -> "Tally":
        result = Tally()
        result.n = self.n - other.n
        result.f = [x - y for x, y in zip(self.f, other.f, strict=True)]
        result.q = [x - y for x, y in zip(self.q, other.q, strict=True)]
        return result

    def frozen(self) -> "Group":
        return Group(self.n, len(self.attempts) if self.attempts is not None else 0, tuple(self.f), tuple(self.q))


@dataclass(frozen=True, slots=True)
class Group:
    """Immutable result counts. ``attempts`` is 0 where distinct attempts were not tracked."""

    n: int = 0
    attempts: int = 0
    f: Dist = (0,) * 6
    q: Dist = (0,) * 6

    def rated(self, dimension: str) -> int:
        """Outputs rated in this dimension: the only sample size that supports its mean or distribution."""
        return sum(self.counts(dimension)[1:])

    def counts(self, dimension: str) -> Dist:
        return self.f if dimension == "fidelity" else self.q


def rated(counts: Dist) -> int:
    return sum(counts[1:])


def mean(counts: Dist) -> float | None:
    total = rated(counts)
    return sum(level * counts[level] for level in range(1, 6)) / total if total else None


def poor_share(counts: Dist) -> float | None:
    total = rated(counts)
    return sum(counts[level] for level in POOR) / total if total else None


def _group(tally: Tally) -> Group:
    return tally.frozen()


# ---------------------------------------------------------------------------------------------------- parsing

_WEIGHTED = re.compile(r"\(([^():]+):[+-]?(?:\d+(?:\.\d*)?|\.\d+)\)")
_CHUNKS = re.compile(r"[,;.\n|]+")
_WORD = re.compile(r"[^\W\d_](?:[^\W\d_]|['\-]){2,}")  # letters of any script; digits and underscores split words
_TAGS = re.compile(r"<[^<>]*>")  # <lora:name:0.8>-style blocks are not prompt words
_STOP = frozenset(
    "the and with for from into onto over under this that these those their its his her they them you your are was were "
    "has have had not but out off one two very more most than then also just like".split()
)


def tokenize(prompt: str) -> frozenset[str]:
    """Lower-cased words and adjacent two-word phrases of the recorded prompt; weight syntax and punctuation removed."""
    terms: set[str] = set()
    for chunk in _CHUNKS.split(_WEIGHTED.sub(r"\1", _TAGS.sub(" ", prompt.casefold()))):
        words = [word.strip("'-") for word in _WORD.findall(chunk)]
        previous = ""
        for word in words:
            if len(word) < 3 or word in _STOP:
                previous = ""
                continue
            terms.add(sys.intern(word))
            if previous:
                terms.add(sys.intern(previous + " " + word))
            previous = word
        if len(terms) >= MAX_TERMS_PER_OUTPUT:
            break
    return frozenset(terms)


def trigger_observations(prompt: str, words: str | None, lora: str) -> tuple[tuple[str, str, str, float | None], ...]:
    """Conservative literal phrase matching; explicit ``(phrase:number)`` is the only emphasis classified here."""
    if words is None or not isinstance(prompt, str):
        return ((lora, "", "unknown", None),)
    result = []
    for phrase in tuple(dict.fromkeys(p.strip() for p in words.split(",") if p.strip()))[:32]:
        # Do not call a substring inside another word a trigger match.
        if not re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", prompt, re.I):
            result.append((lora, phrase, "absent", None))
            continue
        weighted = re.findall(r"\(" + re.escape(phrase) + r":([+-]?(?:\d+(?:\.\d*)?|\.\d+))\)", prompt, re.I)
        values = sorted({round(float(x), 2) for x in weighted if math.isfinite(float(x))})
        # Other parenthesis/bracket grammars can change emphasis; never assume a unit weight.
        result.append((lora, phrase, "present", values[0] if len(values) == 1 else None))
    return tuple(result)


def _conditioning(request: dict) -> str:
    """Use the historical v1 defaults documented by request_records; v2 editing evidence stays explicit."""
    legacy = request.get("schema_version", 1) == 1
    operation = request.get("operation", "txt2img" if legacy else "")
    strength = request.get("strength", 1.0 if legacy else None)
    if operation not in ("txt2img", "img2img", "inpaint") or not is_finite_number(strength):
        return ""
    pose, inputs = request.get("pose_control"), request.get("image_inputs")
    if pose is not None and not isinstance(pose, dict):
        return ""
    if inputs is not None and not isinstance(inputs, dict):
        return ""
    if operation != "txt2img" and inputs is None:
        return ""
    # Input content/fitting/mask evidence is retained, but staging a new attempt does not create a new setting.
    inputs = {k: v for k, v in inputs.items() if k != "attempt_id"} if inputs is not None else None
    pose = {k: v for k, v in pose.items() if k != "evidence"} if pose is not None else None
    try:
        return json.dumps(
            {"strength": float(strength), "inputs": inputs, "control": pose},
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return ""


def parse_record(
    identity: str,
    attempt: str,
    request_json: str,
    fidelity,
    quality,
    trigger_words: dict[tuple[str, int], str],
    *,
    backend: str = "",
    duration: float | None = None,
    output_size: tuple | None = None,
) -> Record | None:
    """None when the recorded request lacks the model or valid LoRA fields (counted as missing metadata)."""
    try:
        request = json.loads(request_json)
    except ValueError:
        return None
    if not isinstance(request, dict):
        return None
    model, loras = request.get("model_id"), request.get("loras")
    if not isinstance(model, str) or not model or not isinstance(loras, list) or len(loras) > 64:
        return None
    parsed = []
    for item in loras:
        weight = item.get("weight") if isinstance(item, dict) else None
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("identifier"), str)
            or type(weight) not in (int, float)
            or not math.isfinite(weight)
            or abs(weight) > 1000
        ):
            return None
        parsed.append((item["identifier"], float(weight)))
    parsed.sort()
    prompt = request.get("prompt")
    assets = request.get("prepared_assets")
    assets = assets if isinstance(assets, list) else []
    triggers: list = []
    for name in dict.fromkeys(name for name, _ in parsed):
        bound = [x for x in assets if isinstance(x, dict) and x.get("identifier") == name]
        words = None
        if len(bound) == 1 and isinstance(bound[0].get("sha256"), str) and type(bound[0].get("size")) is int:
            words = trigger_words.get((bound[0]["sha256"], bound[0]["size"]))
        # An exact-content record with an empty list is known to have no trigger words: nothing to observe.
        if words is None or words.strip():
            triggers.extend(trigger_observations(prompt, words, name))
    return Record(
        identity,
        attempt,
        model,
        tuple(parsed),
        tokenize(prompt) if isinstance(prompt, str) else frozenset(),
        tuple(triggers),
        fidelity if type(fidelity) is int and 1 <= fidelity <= 5 else 0,
        quality if type(quality) is int and 1 <= quality <= 5 else 0,
        backend,
        request.get("operation", "txt2img" if request.get("schema_version", 1) == 1 else ""),
        output_size[0] if output_size is not None else request.get("width_px"),
        output_size[1] if output_size is not None else request.get("height_px"),
        request.get("sampler_id") if isinstance(request.get("sampler_id"), str) else "",
        request.get("steps") if type(request.get("steps")) is int and request["steps"] > 0 else None,
        float(request["guidance"]) if is_finite_number(request.get("guidance")) else None,
        json.dumps(request.get("advanced"), sort_keys=True, separators=(",", ":")),
        duration,
        _conditioning(request),
    )


def names(record: Record) -> tuple[str, ...]:
    return tuple(dict.fromkeys(name for name, _ in record.loras))


# ------------------------------------------------------------------------------------------------ view and results


@dataclass(frozen=True, slots=True)
class View:
    """Every in-memory projection control; changing one never rescans."""

    tab: str = "loras"
    lora: str = ""  # outputs containing this LoRA; "" = all
    bin_width: float = 0.25
    min_samples: int = 10
    sort: str = "poor"
    metric: str = "fidelity"
    phrase: str = ""  # trigger whose emphasis matrix is shown


@dataclass(frozen=True, slots=True)
class Summary:
    analyzed: int
    rated_f: int
    rated_q: int
    unrated_f: int
    unrated_q: int
    attempts: int
    unreadable: int  # recorded request missing model or valid LoRA fields


@dataclass(frozen=True, slots=True)
class Entry:
    key: tuple
    group: Group


@dataclass(frozen=True, slots=True)
class WeightBin:
    low: float
    high: float
    group: Group


@dataclass(frozen=True, slots=True)
class WeightResult:
    lora: str
    bins: tuple[WeightBin, ...]
    total: Group
    width: float


@dataclass(frozen=True, slots=True)
class PairResult:
    names: tuple[str, ...]  # LoRAs with the most rated outputs of the selected metric, at most MAX_PAIR_LORAS
    cells: dict  # (row index, column index) -> Group; the diagonal counts outputs with exactly that one LoRA
    combinations: tuple[Entry, ...]  # key ("combo", ((name, weight), ...))
    omitted: int  # LoRAs not shown in the matrix
    combo_total: int = 0  # distinct exact combinations before the display limit


@dataclass(frozen=True, slots=True)
class Comparison:
    key: tuple
    with_: Group
    without: Group
    used: int  # strata that qualify in at least one dimension
    strata: int  # strata containing the term or trigger
    ok_f: bool  # fidelity comparable: some stratum has the minimum rated fidelity on both sides
    ok_q: bool

    @property
    def comparable(self) -> bool:
        return self.ok_f or self.ok_q

    def ok(self, dimension: str) -> bool:
        return self.ok_f if dimension == "fidelity" else self.ok_q

    def delta(self, dimension: str) -> float | None:
        first, second = mean(self.with_.counts(dimension)), mean(self.without.counts(dimension))
        return None if not self.ok(dimension) or first is None or second is None else first - second


@dataclass(frozen=True, slots=True)
class TermResult:
    lora: str
    rows: tuple[Comparison, ...]
    columns: tuple[tuple[float, float], ...]  # LoRA weight bins of the term × weight matrix
    matrix: dict  # (term, bin index) -> Group
    matrix_terms: tuple[str, ...]
    total: int = 0  # terms with a row before the display limit


@dataclass(frozen=True, slots=True)
class TriggerRow:
    lora: str
    phrase: str
    comparison: Comparison
    unknown: Group  # LoRA used, trigger metadata unknown; never counted as absent


@dataclass(frozen=True, slots=True)
class TriggerResult:
    lora: str
    rows: tuple[TriggerRow, ...]
    emphasis: tuple[Entry, ...]  # key ("emph", lora, phrase, explicit weight)
    phrase: str
    columns: tuple[tuple[float, float], ...]
    matrix_rows: tuple[tuple[object, str], ...]  # ("absent" | "plain" | explicit weight, label)
    matrix: dict  # (row index, bin index) -> Group
    total: int = 0  # trigger rows before the display limit


def summarize(records: list[Record], unreadable: int) -> Summary:
    ra = sum(1 for r in records if r.fidelity)
    rq = sum(1 for r in records if r.quality)
    return Summary(
        len(records), ra, rq, len(records) - ra, len(records) - rq, len({r.attempt for r in records}), unreadable
    )


def in_scope(records: list[Record], view: View) -> list[Record]:
    return [r for r in records if view.lora in names(r)] if view.lora else records


def _bin(weight: float, width: float) -> tuple[float, float]:
    index = math.floor(weight / width + 1e-9)
    return round(index * width, 4), round((index + 1) * width, 4)


def lora_names(records: list[Record]) -> tuple[str, ...]:
    counts = Counter(name for r in records for name in names(r))
    return tuple(name for name, _ in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0].casefold())))


@dataclass(frozen=True, slots=True)
class RankResult:
    loras: tuple[Entry, ...]
    models: tuple[Entry, ...]  # one row per checkpoint of the scope


def _ranked(tallies: dict, kind: str, view: View) -> tuple[Entry, ...]:
    entries = [Entry((kind, name), _group(t)) for name, t in tallies.items()]

    def sparse(entry):
        group = entry.group
        return group.rated("fidelity") < view.min_samples and group.rated("quality") < view.min_samples

    def share(group):
        # A dimension below the minimum rated sample does not decide the order.
        values = [
            poor_share(counts) or 0
            for dim, counts in (("fidelity", group.f), ("quality", group.q))
            if group.rated(dim) >= view.min_samples
        ]
        return max(values, default=0)

    def order(entry):
        group = entry.group
        if view.sort == "n":
            value = -group.n
        elif view.sort == "mean_f":
            value = mean(group.f) if mean(group.f) is not None else 9
        elif view.sort == "mean_q":
            value = mean(group.q) if mean(group.q) is not None else 9
        else:  # highest poor share of either dimension first
            value = -share(group)
        return (sparse(entry), value, -group.n, entry.key[1].casefold())

    return tuple(sorted(entries, key=order))


def rank_loras(records: list[Record], view: View) -> RankResult:
    by_lora: dict[str, Tally] = {}
    by_model: dict[str, Tally] = {}
    for record in records:
        for name in names(record) or (NO_LORA,):
            by_lora.setdefault(name, Tally(True)).add(record)
        by_model.setdefault(record.model, Tally(True)).add(record)
    return RankResult(_ranked(by_lora, "lora", view), _ranked(by_model, "model", view))


def weight_curve(records: list[Record], view: View) -> WeightResult:
    lora = view.lora
    total, bins = Tally(), {}
    for record in records:
        for name, weight in record.loras:
            if name == lora:
                bins.setdefault(_bin(weight, view.bin_width), Tally()).add(record)
                total.add(record)
                break
    return WeightResult(
        lora,
        tuple(WeightBin(low, high, _group(t)) for (low, high), t in sorted(bins.items())),
        _group(total),
        view.bin_width,
    )


def _rated_counter(metric: str) -> Callable[[Record], bool]:
    if metric == "fidelity":
        return lambda record: record.fidelity > 0
    return lambda record: record.quality > 0


def pairs(records: list[Record], view: View) -> PairResult:
    rated = _rated_counter(view.metric)
    totals = Counter(name for r in records for name in names(r))
    counts = Counter(name for r in records if rated(r) for name in names(r))
    ranked = tuple(sorted(totals, key=lambda name: (-counts[name], -totals[name], name.casefold())))
    shown = ranked[:MAX_PAIR_LORAS]
    index = {name: i for i, name in enumerate(shown)}
    cells: dict[tuple[int, int], Tally] = {}
    combos: dict[tuple, Tally] = {}
    for record in records:
        present = names(record)
        combos.setdefault(record.loras, Tally(True)).add(record)
        if len(present) == 1 and present[0] in index:
            cells.setdefault((index[present[0]],) * 2, Tally()).add(record)
        shown_here = [index[n] for n in present if n in index]
        for i in shown_here:
            for j in shown_here:
                if i != j:  # every output containing both LoRAs, including larger combinations
                    cells.setdefault((i, j), Tally()).add(record)
    combo_rated = Counter()
    for record in records:
        if rated(record):
            combo_rated[record.loras] += 1
    ordered = sorted(combos.items(), key=lambda pair: (-combo_rated[pair[0]], -pair[1].n, pair[0]))[:MAX_COMBINATIONS]
    return PairResult(
        shown,
        {key: _group(t) for key, t in cells.items()},
        tuple(Entry(("combo", key), _group(t)) for key, t in ordered),
        len(ranked) - len(shown),
        len(combos),
    )


def stratum(record: Record) -> tuple[str, tuple[str, ...]]:
    """The checkpoint: the only outputs a with/without comparison may pool. A selected LoRA is already the scope."""
    return record.model


def _compare(strata: dict, key: tuple, minimum: int) -> tuple[Comparison, set]:
    """``strata`` maps stratum -> (with tally, all tally).

    Each rating dimension is pooled independently over the strata that have the minimum rated outputs of that
    dimension on both sides. A dimension with no such stratum shows its raw totals over every stratum that contains
    the term or trigger and is not comparable (shown dark). The returned set holds the strata behind the shown
    counts (qualifying strata per comparable dimension, every stratum otherwise): drill-down selects from it.
    """
    pools = {}
    for dimension in ("fidelity", "quality"):
        slot = "f" if dimension == "fidelity" else "q"
        with_, without, raw_with, raw_without, used = [0] * 6, [0] * 6, [0] * 6, [0] * 6, set()
        counts = {"with": 0, "without": 0, "raw_with": 0, "raw_without": 0}
        for name, (w, total) in strata.items():
            other = total.minus(w)
            w_dist, o_dist = getattr(w, slot), getattr(other, slot)
            raw_with = [x + y for x, y in zip(raw_with, w_dist, strict=True)]
            raw_without = [x + y for x, y in zip(raw_without, o_dist, strict=True)]
            counts["raw_with"] += w.n
            counts["raw_without"] += other.n
            if sum(w_dist[1:]) >= minimum and sum(o_dist[1:]) >= minimum:
                with_ = [x + y for x, y in zip(with_, w_dist, strict=True)]
                without = [x + y for x, y in zip(without, o_dist, strict=True)]
                counts["with"] += w.n
                counts["without"] += other.n
                used.add(name)
        ok = bool(used)
        pools[slot] = (
            ok,
            used,
            tuple(with_ if ok else raw_with),
            tuple(without if ok else raw_without),
            counts["with"] if ok else counts["raw_with"],
            counts["without"] if ok else counts["raw_without"],
        )
    ok_f, used_f, wa, oa, nwa, nowa = pools["f"]
    ok_q, used_q, wq, oq, nwq, nowq = pools["q"]
    everything = set(strata)
    chosen = (used_f if ok_f else everything) | (used_q if ok_q else everything)
    comparison = Comparison(
        key,
        Group(max(nwa, nwq), 0, wa, wq),
        Group(max(nowa, nowq), 0, oa, oq),
        len(used_f | used_q),
        len(strata),
        ok_f,
        ok_q,
    )
    return comparison, chosen


def _term_strata(records: list[Record], minimum: int) -> dict[str, dict]:
    # Count each term once first: only terms that reach the minimum get a tally per set.
    counts: Counter = Counter()
    for record in records:
        counts.update(record.terms)
    wanted = frozenset(term for term, count in counts.items() if count >= minimum)
    totals: dict[tuple, Tally] = {}
    withs: dict[str, dict[tuple, Tally]] = {}
    for record in records:
        key = stratum(record)
        totals.setdefault(key, Tally()).add(record)
        for term in record.terms & wanted:
            withs.setdefault(term, {}).setdefault(key, Tally()).add(record)
    return {term: {key: (t, totals[key]) for key, t in by_stratum.items()} for term, by_stratum in withs.items()}


def _strata_of_term(records: list[Record], term: str) -> dict:
    """The strata of one term, without tallying every other term (drill-down)."""
    totals: dict[tuple, Tally] = {}
    withs: dict[tuple, Tally] = {}
    for record in records:
        key = stratum(record)
        totals.setdefault(key, Tally()).add(record)
        if term in record.terms:
            withs.setdefault(key, Tally()).add(record)
    return {key: (t, totals[key]) for key, t in withs.items()}


def _sorted_terms(rows: list[Comparison], view: View) -> list[Comparison]:
    def drop(row):
        values = [d for d in (row.delta("fidelity"), row.delta("quality")) if d is not None]
        return sum(values) / len(values) if values else 0.0

    def order(row):
        if view.sort == "n":
            return (not row.comparable, -row.with_.n, row.key[1])
        sign = 1 if view.sort == "drop" else -1
        return (not row.comparable, sign * drop(row), -row.with_.n, row.key[1])

    return sorted(rows, key=order)


def _lora_weight(record: Record, lora: str) -> float | None:
    """The recorded weight of ``lora`` (its first listing): the one weight every bin and drill-down agrees on."""
    return next((w for n, w in record.loras if n == lora), None)


def terms(records: list[Record], view: View) -> TermResult:
    compared = {
        term: _compare(strata, ("term", term), view.min_samples)
        for term, strata in _term_strata(records, view.min_samples).items()
    }
    ordered = _sorted_terms([row for row, _ in compared.values()], view)
    rows = ordered[:MAX_TERM_ROWS]
    columns: tuple = ()
    matrix: dict = {}
    shown: tuple[str, ...] = ()
    if view.lora:
        shown = tuple(row.key[1] for row in rows[:MAX_TERM_WEIGHT_ROWS])
        edges = {}
        for record in records:
            weight = _lora_weight(record, view.lora)
            if weight is not None:
                edges.setdefault(_bin(weight, view.bin_width), len(edges))
        columns = tuple(sorted(edges))
        position = {edge: i for i, edge in enumerate(columns)}
        tallies: dict[tuple, Tally] = {}
        chosen = {term: compared[term][1] for term in shown}
        for record in records:
            weight = _lora_weight(record, view.lora)
            if weight is None:
                continue
            column = position[_bin(weight, view.bin_width)]
            key = stratum(record)
            for term in record.terms.intersection(chosen):
                if key in chosen[term]:  # the same strata the term row and its drill-down use
                    tallies.setdefault((term, column), Tally()).add(record)
        matrix = {key: _group(t) for key, t in tallies.items()}
    return TermResult(view.lora, tuple(rows), columns, matrix, shown, len(ordered))


def _trigger_index(records: list[Record], lora: str | None = None, phrase: str | None = None):
    """One pass over the records: observations per (LoRA, phrase) and the outputs whose trigger metadata is unknown."""
    entries: dict[tuple, list] = {}
    unknown: dict[str, list] = {}
    for record in records:
        for t in record.triggers:
            if lora is not None and t[0] != lora:
                continue
            if t[2] == "unknown":
                unknown.setdefault(t[0], []).append(record)
            elif phrase is None or t[1] == phrase:
                entries.setdefault((t[0], t[1]), []).append((record, t))
    return entries, unknown


def _trigger_strata(entries: list, unknown_records: list):
    totals: dict[tuple, Tally] = {}
    withs: dict[tuple, Tally] = {}
    unknown = Tally()
    for record in unknown_records:
        unknown.add(record)
    for record, state in entries:
        key = stratum(record)
        totals.setdefault(key, Tally()).add(record)
        if state[2] == "present":
            withs.setdefault(key, Tally()).add(record)
    return {key: (withs.get(key, Tally()), total) for key, total in totals.items()}, unknown


ABSENT, PLAIN = "absent", "plain"  # emphasis-matrix rows besides the explicit weights


def _emphasis_row(state: str, weight: float | None):
    """Row of one observation: absent, present without an explicit weight (plain or ambiguous), or its weight."""
    if state == "absent":
        return ABSENT
    return PLAIN if weight is None else weight


def triggers(records: list[Record], view: View) -> TriggerResult:
    index, unknown_index = _trigger_index(records, view.lora or None)
    rows, used_by = [], {}
    for (name, phrase), seen in sorted(index.items(), key=lambda p: (-len(p[1]), p[0])):
        if not phrase:
            continue
        strata, unknown = _trigger_strata(seen, unknown_index.get(name, []))
        comparison, used = _compare(strata, ("trigger", name, phrase), view.min_samples)
        rows.append(TriggerRow(name, phrase, comparison, _group(unknown)))
        used_by[name, phrase] = used
    rows.sort(key=lambda r: (not r.comparison.comparable, -r.comparison.with_.n, r.lora, r.phrase))
    total = len(rows)
    rows = rows[:MAX_TRIGGER_ROWS]
    phrase = (
        view.phrase
        if any(r.phrase == view.phrase and (not view.lora or r.lora == view.lora) for r in rows)
        else (rows[0].phrase if rows else "")
    )
    emphasis: dict[tuple, Tally] = {}
    for row in rows:
        used = used_by[row.lora, row.phrase]
        for record, (name, p, state, weight) in index[row.lora, row.phrase]:
            if state == "present" and weight is not None and stratum(record) in used:
                emphasis.setdefault(("emph", name, p, weight), Tally()).add(record)
    entries = tuple(
        Entry(key, _group(t)) for key, t in sorted(emphasis.items(), key=lambda p: (p[0][1], p[0][2], p[0][3]))
    )
    columns: tuple = ()
    matrix: dict = {}
    matrix_rows: tuple = ()
    if view.lora and phrase:
        used = used_by.get((view.lora, phrase), set())
        weights = sorted({k[3] for k in emphasis if k[1] == view.lora and k[2] == phrase})
        matrix_rows = (
            (ABSENT, "absent"),
            (PLAIN, "present, no explicit weight"),
            *((w, f"w = {w:.2f}") for w in weights),
        )
        seen = index.get((view.lora, phrase), [])
        edges = sorted(
            {
                _bin(w, view.bin_width)
                for r, _t in seen
                if stratum(r) in used and (w := _lora_weight(r, view.lora)) is not None
            }
        )
        columns = tuple(edges)
        position = {edge: i for i, edge in enumerate(columns)}
        row_index = {key: i for i, (key, _) in enumerate(matrix_rows)}
        tallies: dict[tuple, Tally] = {}
        for record, state in seen:
            if stratum(record) not in used:
                continue
            weight = _lora_weight(record, view.lora)
            if weight is None:
                continue
            row = _emphasis_row(state[2], state[3])
            if row in row_index:
                tallies.setdefault((row_index[row], position[_bin(weight, view.bin_width)]), Tally()).add(record)
        matrix = {key: _group(t) for key, t in tallies.items()}
    return TriggerResult(view.lora, tuple(rows), entries, phrase, columns, matrix_rows, matrix, total)


def project(records: list[Record], view: View):
    """The single in-memory projection for the active tab over the LoRA-scoped records."""
    scoped = in_scope(records, view)
    if view.tab == "overview":
        from dtflow.core.rating_insights import overview

        return overview(scoped, view)
    if view.tab == "weights":
        return weight_curve(scoped, view)
    if view.tab == "combinations":
        return pairs(scoped, view)
    if view.tab == "terms":
        return terms(scoped, view)
    if view.tab == "triggers":
        return triggers(scoped, view)
    return rank_loras(scoped, view)


# ------------------------------------------------------------------------------------------------- drill-down


def select(records: list[Record], view: View, key: tuple) -> tuple[str, ...]:
    """Identities of the saved outputs behind one bar, point, cell or row.

    Only rated outputs are ever scanned, so the set matches the charts: term and trigger rows select from the same
    strata their counts were pooled over.
    """
    scoped = in_scope(records, view)
    kind = key[0]
    if kind == "insight":
        from dtflow.core.rating_insights import matching

        return tuple(r.identity for r in scoped if matching(r, key))
    if kind == "lora":
        picked = [r for r in scoped if (key[1] in names(r) if key[1] else not r.loras)]
    elif kind == "model":
        picked = [r for r in scoped if r.model == key[1]]
    elif kind == "weight":
        picked = [r for r in scoped if (w := _lora_weight(r, key[1])) is not None and key[2] <= w < key[3]]
    elif kind == "pair":
        picked = [r for r in scoped if key[1] in names(r) and key[2] in names(r)]
    elif kind == "single":
        picked = [r for r in scoped if names(r) == (key[1],)]
    elif kind == "combo":
        picked = [r for r in scoped if r.loras == key[1]]
    elif kind in ("term", "termweight"):
        term, side = key[1], key[2]
        chosen = _compare(_strata_of_term(scoped, term), ("term", term), view.min_samples)[1]
        picked = []
        for r in scoped:
            if stratum(r) not in chosen or (term in r.terms) != (side == "with"):
                continue
            if kind == "termweight":
                weight = _lora_weight(r, view.lora)
                if weight is None or not key[3] <= weight < key[4]:
                    continue
            picked.append(r)
    elif kind in ("trigger", "emph", "emphweight"):
        name, phrase, state = key[1], key[2], key[3]
        if state == "unknown":
            picked = [
                r for r in scoped if (t := next((t for t in r.triggers if t[0] == name), None)) and t[2] == "unknown"
            ]
        else:
            index, _ = _trigger_index(scoped, name, phrase)
            strata, _ = _trigger_strata(index.get((name, phrase), []), [])
            chosen = _compare(strata, ("trigger", name, phrase), view.min_samples)[1]
            picked = []
            for r in scoped:
                observed = next((t for t in r.triggers if t[0] == name and t[1] in (phrase, "")), None)
                if observed is None or observed[2] == "unknown" or stratum(r) not in chosen:
                    continue
                if kind == "trigger":
                    ok = observed[2] == state
                elif kind == "emph":
                    ok = observed[2] == "present" and observed[3] == state
                else:
                    weight = _lora_weight(r, name)
                    ok = (
                        _emphasis_row(observed[2], observed[3]) == state
                        and weight is not None
                        and key[4] <= weight < key[5]
                    )
                if ok:
                    picked.append(r)
    else:
        picked = []
    return tuple(r.identity for r in picked)
