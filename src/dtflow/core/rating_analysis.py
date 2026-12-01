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
    adherence: int  # 0 = unrated, else 1..5
    quality: int


class Tally:
    """Outputs and the two independent rating distributions of one group."""

    __slots__ = ("n", "a", "q", "attempts")

    def __init__(self, track_attempts: bool = False):
        self.n = 0
        self.a = [0] * 6
        self.q = [0] * 6
        self.attempts = set() if track_attempts else None

    def add(self, record: Record) -> None:
        self.n += 1
        self.a[record.adherence] += 1
        self.q[record.quality] += 1
        if self.attempts is not None:
            self.attempts.add(record.attempt)

    def merge(self, other: "Tally") -> None:
        self.n += other.n
        for index in range(6):
            self.a[index] += other.a[index]
            self.q[index] += other.q[index]

    def minus(self, other: "Tally") -> "Tally":
        result = Tally()
        result.n = self.n - other.n
        result.a = [x - y for x, y in zip(self.a, other.a, strict=True)]
        result.q = [x - y for x, y in zip(self.q, other.q, strict=True)]
        return result

    def frozen(self) -> "Group":
        return Group(self.n, len(self.attempts) if self.attempts is not None else 0, tuple(self.a), tuple(self.q))


@dataclass(frozen=True, slots=True)
class Group:
    """Immutable result counts. ``attempts`` is 0 where distinct attempts were not tracked."""

    n: int = 0
    attempts: int = 0
    a: Dist = (0,) * 6
    q: Dist = (0,) * 6

    def rated(self, dimension: str) -> int:
        """Outputs rated in this dimension: the only sample size that supports its mean or distribution."""
        return sum(self.counts(dimension)[1:])

    def counts(self, dimension: str) -> Dist:
        return self.a if dimension == "adherence" else self.q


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
_WORD = re.compile(r"[a-z][a-z'\-]{2,}")
_STOP = frozenset(
    "the and with for from into onto over under this that these those their its his her they them you your are was were "
    "has have had not but out off one two very more most than then also just like".split()
)


def tokenize(prompt: str) -> frozenset[str]:
    """Lower-cased words and adjacent two-word phrases of the recorded prompt; weight syntax and punctuation removed."""
    terms: set[str] = set()
    for chunk in _CHUNKS.split(_WEIGHTED.sub(r"\1", prompt.casefold())):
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


def parse_record(
    identity: str,
    attempt: str,
    request_json: str,
    adherence,
    quality,
    trigger_words: dict[tuple[str, int], str],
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
        adherence if type(adherence) is int and 1 <= adherence <= 5 else 0,
        quality if type(quality) is int and 1 <= quality <= 5 else 0,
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
    metric: str = "adherence"
    phrase: str = ""  # trigger whose emphasis matrix is shown


@dataclass(frozen=True, slots=True)
class Summary:
    analyzed: int
    rated_a: int
    rated_q: int
    unrated_a: int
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


@dataclass(frozen=True, slots=True)
class Comparison:
    key: tuple
    with_: Group
    without: Group
    used: int  # strata that qualify in at least one dimension
    strata: int  # strata containing the term or trigger
    ok_a: bool  # adherence comparable: some stratum has the minimum rated adherence on both sides
    ok_q: bool

    @property
    def comparable(self) -> bool:
        return self.ok_a or self.ok_q

    def ok(self, dimension: str) -> bool:
        return self.ok_a if dimension == "adherence" else self.ok_q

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
    matrix_rows: tuple[tuple[float | None, str], ...]  # explicit weight (None = absent) and its label
    matrix: dict  # (row index, bin index) -> Group


def summarize(records: list[Record], unreadable: int) -> Summary:
    ra = sum(1 for r in records if r.adherence)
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


def rank_loras(records: list[Record], view: View) -> tuple[Entry, ...]:
    tallies: dict[str, Tally] = {}
    for record in records:
        for name in names(record) or (NO_LORA,):
            tallies.setdefault(name, Tally(True)).add(record)
    entries = [Entry(("lora", name), _group(t)) for name, t in tallies.items()]

    def sparse(entry):
        group = entry.group
        return group.rated("adherence") < view.min_samples and group.rated("quality") < view.min_samples

    def order(entry):
        group = entry.group
        if view.sort == "n":
            value = -group.n
        elif view.sort == "mean_a":
            value = mean(group.a) if mean(group.a) is not None else 9
        elif view.sort == "mean_q":
            value = mean(group.q) if mean(group.q) is not None else 9
        else:  # highest poor share of either dimension first
            share = max(poor_share(group.a) or 0, poor_share(group.q) or 0)
            value = -share
        return (sparse(entry), value, -group.n, entry.key[1].casefold())

    return tuple(sorted(entries, key=order))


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
    if metric == "adherence":
        return lambda record: record.adherence > 0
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
    )


def stratum(record: Record) -> tuple[str, tuple[str, ...]]:
    """Same checkpoint and same LoRA set: the only outputs a with/without comparison may pool."""
    return record.model, names(record)


def _compare(strata: dict, key: tuple, minimum: int) -> tuple[Comparison, set]:
    """``strata`` maps stratum -> (with tally, all tally).

    Each rating dimension is pooled independently over the strata that have the minimum rated outputs of that
    dimension on both sides. A dimension with no such stratum shows its raw totals and is not comparable (shown dark).
    The returned set is the union of qualifying strata, used to select the outputs behind the counts.
    """
    pools = {}
    for dimension in ("adherence", "quality"):
        slot = "a" if dimension == "adherence" else "q"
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
    ok_a, used_a, wa, oa, nwa, nowa = pools["a"]
    ok_q, used_q, wq, oq, nwq, nowq = pools["q"]
    union = used_a | used_q
    comparison = Comparison(
        key,
        Group(max(nwa, nwq), 0, wa, wq),
        Group(max(nowa, nowq), 0, oa, oq),
        len(union),
        len(strata),
        ok_a,
        ok_q,
    )
    return comparison, union


def _term_strata(records: list[Record], minimum: int) -> dict[str, dict]:
    totals: dict[tuple, Tally] = {}
    withs: dict[str, dict[tuple, Tally]] = {}
    for record in records:
        key = stratum(record)
        totals.setdefault(key, Tally()).add(record)
        for term in record.terms:
            withs.setdefault(term, {}).setdefault(key, Tally()).add(record)
    result = {}
    for term, by_stratum in withs.items():
        if sum(t.n for t in by_stratum.values()) >= minimum:
            result[term] = {key: (t, totals[key]) for key, t in by_stratum.items()}
    return result


def _sorted_terms(rows: list[Comparison], view: View) -> list[Comparison]:
    def drop(row):
        values = [d for d in (row.delta("adherence"), row.delta("quality")) if d is not None]
        return sum(values) / len(values) if values else 0.0

    def order(row):
        if view.sort == "n":
            return (not row.comparable, -row.with_.n, row.key[1])
        sign = 1 if view.sort == "drop" else -1
        return (not row.comparable, sign * drop(row), -row.with_.n, row.key[1])

    return sorted(rows, key=order)


def terms(records: list[Record], view: View) -> TermResult:
    candidates = _term_strata(records, view.min_samples)
    rows = [_compare(strata, ("term", term), view.min_samples)[0] for term, strata in candidates.items()]
    rows = _sorted_terms(rows, view)[:MAX_TERM_ROWS]
    columns: tuple = ()
    matrix: dict = {}
    shown: tuple[str, ...] = ()
    if view.lora:
        shown = tuple(row.key[1] for row in rows[:MAX_TERM_WEIGHT_ROWS])
        edges = {}
        for record in records:
            for name, weight in record.loras:
                if name == view.lora:
                    edges.setdefault(_bin(weight, view.bin_width), len(edges))
        columns = tuple(sorted(edges))
        position = {edge: i for i, edge in enumerate(columns)}
        tallies: dict[tuple, Tally] = {}
        wanted = set(shown)
        for record in records:
            weight = next((w for n, w in record.loras if n == view.lora), None)
            if weight is None:
                continue
            column = position[_bin(weight, view.bin_width)]
            for term in record.terms & wanted:
                tallies.setdefault((term, column), Tally()).add(record)
        matrix = {key: _group(t) for key, t in tallies.items()}
    return TermResult(view.lora, tuple(rows), columns, matrix, shown)


def _trigger_strata(records: list[Record], lora: str, phrase: str):
    totals: dict[tuple, Tally] = {}
    withs: dict[tuple, Tally] = {}
    unknown = Tally()
    for record in records:
        state = next((t for t in record.triggers if t[0] == lora and t[1] in (phrase, "")), None)
        if state is None:
            continue
        if state[2] == "unknown":
            unknown.add(record)
            continue
        key = stratum(record)
        totals.setdefault(key, Tally()).add(record)
        if state[2] == "present":
            withs.setdefault(key, Tally()).add(record)
    return {key: (withs.get(key, Tally()), total) for key, total in totals.items()}, unknown


def triggers(records: list[Record], view: View) -> TriggerResult:
    wanted = (view.lora,) if view.lora else lora_names(records)
    pairs_seen: Counter = Counter()
    for record in records:
        for name, phrase, _state, _ in record.triggers:
            if phrase and (not view.lora or name == view.lora):
                pairs_seen[name, phrase] += 1
    rows, used_by = [], {}
    for (name, phrase), _count in sorted(pairs_seen.items(), key=lambda p: (-p[1], p[0])):
        if name not in wanted:
            continue
        strata, unknown = _trigger_strata(records, name, phrase)
        comparison, used = _compare(strata, ("trigger", name, phrase), view.min_samples)
        # Present/absent rows are pooled over the comparable strata only (same checkpoint and LoRA set).
        rows.append(TriggerRow(name, phrase, comparison, _group(unknown)))
        used_by[name, phrase] = used
    rows.sort(key=lambda r: (not r.comparison.comparable, -r.comparison.with_.n, r.lora, r.phrase))
    rows = rows[:MAX_TRIGGER_ROWS]
    phrase = (
        view.phrase
        if any(r.phrase == view.phrase and (not view.lora or r.lora == view.lora) for r in rows)
        else (rows[0].phrase if rows else "")
    )
    emphasis: dict[tuple, Tally] = {}
    for row in rows:
        used = used_by[row.lora, row.phrase]
        for record in records:
            if stratum(record) not in used:
                continue
            for name, p, state, weight in record.triggers:
                if name == row.lora and p == row.phrase and state == "present" and weight is not None:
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
        matrix_rows = ((None, "absent"), *((w, f"w = {w:.2f}") for w in weights))
        edges = sorted(
            {_bin(w, view.bin_width) for r in records for n, w in r.loras if n == view.lora and stratum(r) in used}
        )
        columns = tuple(edges)
        position = {edge: i for i, edge in enumerate(columns)}
        row_index = {w: i for i, (w, _) in enumerate(matrix_rows)}
        tallies: dict[tuple, Tally] = {}
        for record in records:
            if stratum(record) not in used:
                continue
            weight = next((w for n, w in record.loras if n == view.lora), None)
            state = next((t for t in record.triggers if t[0] == view.lora and t[1] == phrase), None)
            if weight is None or state is None or state[2] == "unknown":
                continue
            row = None if state[2] == "absent" else state[3]
            if row in row_index:
                tallies.setdefault((row_index[row], position[_bin(weight, view.bin_width)]), Tally()).add(record)
        matrix = {key: _group(t) for key, t in tallies.items()}
    return TriggerResult(view.lora, tuple(rows), entries, phrase, columns, matrix_rows, matrix)


def project(records: list[Record], view: View):
    """The single in-memory projection for the active tab over the LoRA-scoped records."""
    scoped = in_scope(records, view)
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


def _usable(records: list[Record], view: View, key: tuple) -> set:
    if key[0] == "term":
        strata = _term_strata(records, view.min_samples).get(key[1], {})
        return _compare(strata, key, view.min_samples)[1]
    strata, _ = _trigger_strata(records, key[1], key[2])
    return _compare(strata, key, view.min_samples)[1]


def select(records: list[Record], view: View, key: tuple) -> tuple[str, ...]:
    """Identities of the saved outputs behind one bar, point, cell or row (counts in the charts match this set)."""
    scoped = in_scope(records, view)
    kind = key[0]
    if kind == "lora":
        picked = [r for r in scoped if (key[1] in names(r) if key[1] else not r.loras)]
    elif kind == "weight":
        picked = [r for r in scoped if any(n == key[1] and key[2] <= w < key[3] for n, w in r.loras)]
    elif kind == "pair":
        picked = [r for r in scoped if key[1] in names(r) and key[2] in names(r)]
    elif kind == "single":
        picked = [r for r in scoped if names(r) == (key[1],)]
    elif kind == "combo":
        picked = [r for r in scoped if r.loras == key[1]]
    elif kind in ("term", "termweight"):
        term, side = key[1], key[2]
        used = _usable(scoped, view, ("term", term))
        picked = []
        for r in scoped:
            if used and stratum(r) not in used:
                continue
            if (term in r.terms) != (side == "with"):
                continue
            if kind == "termweight":
                picked.append(r) if any(n == view.lora and key[3] <= w < key[4] for n, w in r.loras) else None
            else:
                picked.append(r)
    elif kind in ("trigger", "emph", "emphweight"):
        name, phrase, state = key[1], key[2], key[3]
        used = _usable(scoped, view, ("trigger", name, phrase)) if state != "unknown" else set()
        picked = []
        for r in scoped:
            observed = next((t for t in r.triggers if t[0] == name and t[1] in (phrase, "")), None)
            if observed is None or (state == "unknown") != (observed[2] == "unknown"):
                continue
            if state != "unknown" and used and stratum(r) not in used:
                continue
            if kind == "trigger":
                ok = observed[2] == state
            elif kind == "emph":
                ok = observed[2] == "present" and observed[3] == state
            else:
                ok = (
                    observed[2] == "absent" if state is None else observed[2] == "present" and observed[3] == state
                ) and any(n == view.lora and key[4] <= w < key[5] for n, w in r.loras)
            if ok:
                picked.append(r)
    else:
        picked = []
    return tuple(r.identity for r in picked)
