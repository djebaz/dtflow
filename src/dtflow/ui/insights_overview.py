"""Designer-owned Overview panels over detached, scan-free insight projections."""

import math
from pathlib import Path

from PySide6.QtCore import QFile, QIODevice, QObject, Qt
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHeaderView,
    QLabel,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from dtflow.core.rating_analysis import mean, poor_share, rated
from dtflow.core.rating_insights import SIZE_BANDS, TOLERANCE, ratio_value, size_band_label, weight_set_key
from dtflow.services.lora_naming import display_label
from dtflow.ui.insights_dashboard_charts import (
    CallTimeTrend,
    DistributionTable,
    RangeTrend,
    RatingHistogram,
    ResolutionDistribution,
    ResolutionMeans,
    WeightRangeComparison,
    WeightSetMap,
    WeightSetMark,
)
from dtflow.ui.rating_charts import Cell, Row, Series, palette
from dtflow.ui.theme import load_tokens


def _number(value):
    return "—" if value is None else f"{value:.2f}"


def _percent(value):
    return "—" if value is None else f"{100 * value:.1f}%"


def _range(values):
    return "Unknown" if not values else f"{values[0]:g}" if len(values) == 1 else f"{min(values):g}–{max(values):g}"


def combination_weights(setting):
    """Use only the endpoints of the jointly observed run, never individual LoRA optima."""
    return tuple(
        (display_label(name), min(vector[i] for vector in setting.values), max(vector[i] for vector in setting.values))
        for i, name in enumerate(setting.context[-1])
    )


def setting_label(setting):
    feature, values = setting.feature, setting.values
    if feature == "weight":
        value = f"{display_label(setting.name)} · {_range(values)}"
    elif feature == "combination":
        value = " + ".join(
            f"{name} {lo:g}" if lo == hi else f"{name} {lo:g}–{hi:g}" for name, lo, hi in combination_weights(setting)
        )
    elif feature == "resolution":
        value = f"{values[0][0]} · {size_band_label(values[0][1])}"
    elif feature == "sampler":
        value = values[0]
    else:
        value = f"{feature.capitalize()} {_range(values)}"
    checkpoint = _checkpoint(setting)
    if feature in ("weight", "combination"):
        return f"{value} · {checkpoint} · {setting.context[2]}"
    return f"{checkpoint} · {setting.context[2]} · {value}"


def _checkpoint(setting):
    return setting.context[0].removesuffix(".ckpt").replace("_", " ")


class InsightsOverview(QObject):
    """Render the committed worker projection in the Designer dashboard."""

    def __init__(self, owner):
        super().__init__(owner.host)
        self.owner = owner
        self.colors = palette()
        self.tokens = load_tokens()
        self.result = None
        self._setting = False
        self._objects = {}
        self._resolution_text = {}
        source = QFile(str(Path(__file__).with_name("forms") / "insights_dashboard.ui"))
        if not source.open(QIODevice.OpenModeFlag.ReadOnly):
            raise OSError("Cannot open Insights dashboard")
        try:
            self.widget = QUiLoader().load(source, owner.pages)
        finally:
            source.close()
        if self.widget is None:
            raise OSError("Cannot load Insights dashboard")
        owner.pages.addWidget(self.widget)
        self.criterion = self.widget.findChild(QComboBox, "overviewCriterion")
        for label, key in (("Balanced", "balanced"), ("Fidelity", "fidelity"), ("Quality", "quality")):
            self.criterion.addItem(label, key)
        self.criterion.currentIndexChanged.connect(owner._reproject)
        self.criterion.currentIndexChanged.connect(owner._persist)
        self.lora = self.widget.findChild(QComboBox, "loraSelect")
        self.sampler = self.widget.findChild(QComboBox, "samplerSelect")
        self.weights = self._mount("weightRangeComparisonHost", WeightRangeComparison())
        self.weight_plot = self._mount("weightTrendHost", RangeTrend())
        self.steps_plot = self._mount("stepTrendHost", RangeTrend())
        self.guidance_f = self._mount("guidanceFidelityHost", RangeTrend())
        self.guidance_q = self._mount("guidanceQualityHost", RangeTrend())
        self.timing = self._mount("stepTimeHost", CallTimeTrend())
        self.weight_map = self._mount("combinationWeightsHost", WeightSetMap())
        self.weight_sets = DistributionTable()
        self.weight_sets.STICKY_HEADER = True
        self.owner._chart(self.weight_sets)
        # The list can hold up to 40 sets: it scrolls inside a capped height instead of stretching the page.
        self.weight_scroll = QScrollArea()
        self.weight_scroll.setWidgetResizable(True)
        self.weight_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.weight_scroll.setWidget(self.weight_sets)
        self.weight_scroll.verticalScrollBar().valueChanged.connect(lambda _: self.weight_sets.update())
        self.widget.findChild(QWidget, "combinationWeightsHost").layout().addWidget(self.weight_scroll)
        self.weight_sets.configure(("Weights", "Ratings F / Q", "Avg. F", "Avg. Q", ""), (4, 3, 2, 2, 7))
        # The map and the list show the same sets: hover and selection follow in both.
        self.weight_map.emphasized.connect(self.weight_sets.emphasize)
        self.weight_sets.hovered.connect(lambda key: self.weight_map.emphasize(key))
        self.weight_map.selected.connect(self._weight_selected)
        self.weight_sets.selected.connect(self.weight_map.select)
        self.hist_f = self._mount("combinationFidelityHost", RatingHistogram("Fidelity"), False)
        self.hist_q = self._mount("combinationQualityHost", RatingHistogram("Quality"), False)
        self.res_means = self._mount("resolutionMeanHost", ResolutionMeans())
        self.res_means.configure(("Image size group", "Mean rating · 1–5"), (4, 5))
        self.res_dist = self._mount("resolutionDistributionHost", ResolutionDistribution())
        self.res_dist.configure(("Image size group", ""), (4, 5))
        self.cfg_table = self._mount("guidanceDistributionHost", DistributionTable())
        self.cfg_table.configure(("CFG", "Ratings F / Q", "Avg. F", "Avg. Q", ""), (2, 3, 2, 2, 7))
        self.cfg_range = self._mount("guidanceRangeDistributionHost", DistributionTable())
        self.cfg_range.configure(("CFG range", ""), (3, 5))
        self._fresh = False  # a row selection just happened; its click must not toggle it off again
        self.table_keys = {}
        self.tables = {}
        for name in ("weightEvidenceTable", "combinationRankingTable", "samplerRankingTable"):
            table = self.widget.findChild(QTableWidget, name)
            self.tables[name] = table
            self.table_keys[name] = ()
            if table.wordWrap():  # names wrap, so a window resize changes the row heights
                table.horizontalHeader().sectionResized.connect(lambda *_, name=name: self._fit_table(name))
            table.currentCellChanged.connect(
                lambda row, _col, _old_row, _old_col, name=name: self._table_selected(name, row)
            )
            table.cellClicked.connect(lambda row, _col, name=name: self._table_clicked(name, row))
        self.lora.currentIndexChanged.connect(self._lora_detail)
        self.sampler.currentIndexChanged.connect(self._sampler_detail)
        self.weights.selected.connect(self._selected_weight)
        for chart in (
            self.weights,
            self.weight_plot,
            self.steps_plot,
            self.guidance_f,
            self.guidance_q,
            self.timing,
            self.res_means,
            self.res_dist,
            self.cfg_table,
            self.cfg_range,
            self.weight_map,
            self.weight_sets,
        ):
            chart.selected.connect(self._clear_table_selection)
            chart.selected.connect(self._resolution_selected)
        for name in (
            "weightTrendHost",
            "stepTrendHost",
            "stepTimeHost",
            "guidanceFidelityHost",
            "guidanceQualityHost",
            "guidanceRangeHeading",
            "guidanceRangeDistributionHost",
        ):
            self._find(QWidget, name).hide()
        self._label("overviewEvidence", "Analyze rated images to see observed settings.")

    def _mount(self, name, chart, selectable=True):
        self.widget.findChild(QWidget, name).layout().addWidget(chart)
        if selectable:
            self.owner._chart(chart)
        return chart

    def _find(self, cls, name):
        """Designer objects never change after load: look each up once."""
        key = (cls, name)
        if key not in self._objects:
            self._objects[key] = self.widget.findChild(cls, name)
        return self._objects[key]

    def _label(self, name, text, tip=""):
        label = self._find(QLabel, name)
        label.setText(text)
        label.setToolTip(tip or text)

    def _mean(self, counts):
        return _number(mean(counts)) if rated(counts) >= self.result.minimum else "—"

    def _share(self, counts, best=False):
        if rated(counts) < self.result.minimum:
            return "—"
        return _percent(counts[5] / rated(counts) if best else poor_share(counts))

    @staticmethod
    def _counts(ev):
        return f"{rated(ev.group.f):,} / {rated(ev.group.q):,}"

    @staticmethod
    def _sizes_text(setting):
        text = ", ".join(f"{w}×{h} ×{n:,}" for w, h, n in setting.sizes)
        more = setting.size_count - len(setting.sizes)
        return text + (f" +{more} more sizes" if more > 0 else "")

    def _tip(self, setting):
        ev = setting.evidence
        return (
            f"{setting_label(setting)}\n{setting.note}\n{ev.context_note}\n"
            f"F {self._mean(ev.group.f)} · Q {self._mean(ev.group.q)} · rated F / Q {self._counts(ev)}\n"
            f"Balanced {_number(ev.balanced) if ev.paired >= self.result.minimum else '—'} "
            f"· paired n={ev.paired:,}\n"
            f"Mean call time {_number(ev.duration)} s · {ev.timed_attempts:,} timed attempts"
            + (
                f"\n{setting.joint_weight_set_count:,} distinct weight sets tested across rated images in this context."
                if setting.feature == "combination"
                else ""
            )
            + ("\nGrouped sizes: " + self._sizes_text(setting) if setting.feature == "resolution" else "")
        )

    def _table(self, name, rows):
        table = self.tables[name]
        blocked = table.blockSignals(True)
        try:
            self.table_keys[name] = tuple(setting.key for setting, _ in rows)
            table.clearContents()
            table.setRowCount(len(rows))
            for i, (setting, values) in enumerate(rows):
                tip = self._tip(setting)
                for j, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    item.setToolTip(tip)
                    if j:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    header = table.horizontalHeaderItem(j).text()
                    tone = {"Avg. F": "ratingFidelitySplit", "Avg. Q": "ratingQualitySplit"}.get(header)
                    if tone:
                        item.setForeground(QBrush(QColor(self.tokens[f"color.{tone}"])))
                        font = item.font()
                        font.setWeight(QFont.Weight(int(self.tokens["type.weightEmphasis"])))
                        item.setFont(font)
                    table.setItem(i, j, item)
            # The first column (names) takes the slack; count and mean columns never clip their headers.
            header = table.horizontalHeader()
            header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            self._fit_table(name)
            table.setVisible(bool(rows))
            table.clearSelection()
            table.setCurrentItem(None)
        finally:
            table.blockSignals(blocked)

    def _fit_table(self, name):
        """Row heights follow the (wrapping) cell text at the current width; the table shows all its rows."""
        table = self.tables[name]
        table.resizeRowsToContents()
        gutter = int(self.tokens["size.workspaceGutter"].removesuffix("px"))
        rows = len(self.table_keys[name])
        table.setFixedHeight(
            table.horizontalHeader().sizeHint().height() + sum(table.rowHeight(i) for i in range(rows)) + 2 * gutter
        )

    def _resolution_selected(self, key):
        """Visible path to the exact sizes of the selected resolution group (no hover needed)."""
        text = self._resolution_text.get(key, "")
        label = self._find(QLabel, "resolutionSelected")
        label.setText(text)
        label.setVisible(bool(text))

    def _clear_table_selection(self, *_):
        for table in self.tables.values():
            table.clearSelection()

    def _table_clicked(self, name, index):
        """A click on the already selected row unselects it; the click that just selected it does not."""
        if self._fresh:
            self._fresh = False
        elif 0 <= index < len(self.table_keys[name]) and self.table_keys[name][index] == self.owner.selection:
            self.owner._select(None)
        else:
            self._table_selected(name, index)

    def _table_selected(self, name, index):
        if self._setting or self.owner._projecting or not 0 <= index < len(self.table_keys[name]):
            return
        self._fresh = True
        key = self.table_keys[name][index]
        for other, table in self.tables.items():
            if other != name:
                table.clearSelection()
        self.owner._select(key)
        if name == "combinationRankingTable":
            self._combination_detail(self.result.combinations[index])
        elif name == "samplerRankingTable":
            self.sampler.setCurrentIndex(index)

    def _combo(self, combo, settings, keep):
        combo.clear()
        for setting in settings:
            combo.addItem(setting_label(setting), setting.key)
        index = combo.findData(keep)
        combo.setCurrentIndex(max(0, index))
        self.owner._widen(combo)

    def _bars(self, ev):
        f, q = ev.group.f, ev.group.q
        return Cell(f=f, q=q, grey=rated(f) < self.result.minimum, grey_q=rated(q) < self.result.minimum)

    @staticmethod
    def _combination_cell(index, setting):
        """LoRAs and weights first, the checkpoint context on a second line, so a narrow column keeps the names."""
        loras = " + ".join(
            f"{name} {lo:g}" if lo == hi else f"{name} {lo:g}–{hi:g}" for name, lo, hi in combination_weights(setting)
        )
        checkpoint = _checkpoint(setting)
        sets = setting.joint_weight_set_count
        return f"{index}. {loras}\n{checkpoint} · {setting.context[2]} · pooled over {sets:,} weight {'set' if sets == 1 else 'sets'}"

    def _dist_row(self, setting, label, ev=None, key=None):
        ev = ev or setting.evidence
        return Row(
            key if key is not None else setting.key,
            (Cell(label), self._bars(ev)),
            self._tip(setting) if ev is setting.evidence else f"{label} · rated F / Q {self._counts(ev)}",
        )

    def render(self, result):
        keep_lora, keep_sampler = self.lora.currentData(), self.sampler.currentData()
        self.result = result
        self._setting = True
        try:
            self._combo(self.lora, result.weights, keep_lora)
            self._combo(self.sampler, tuple(item.setting for item in result.sampling), keep_sampler)
            self.weights.set_rows(
                (
                    setting.key,
                    display_label(setting.name),
                    f"{setting.context[0]} · {setting.context[2]} · {setting.context[1]}",
                    setting.values[0],
                    setting.values[-1],
                    setting.weight_marks,
                    setting.poor_weight_runs,
                    setting.supported_values,
                    self._mean(setting.evidence.group.f),
                    self._mean(setting.evidence.group.q),
                    (
                        f"Balanced {_number(setting.evidence.balanced)} · {setting.evidence.paired:,} rated"
                        if result.metric == "balanced"
                        else f"Rated F / Q {self._counts(setting.evidence)}"
                    ),
                    self._tip(setting)
                    + "\n"
                    + f"{len(setting.weight_marks)} observed weights; {setting.supported_values} sufficiently rated.\n"
                    + "Poor (mean ≤2★): "
                    + (
                        ", ".join(f"{a:g}" if a == b else f"{a:g}–{b:g}" for a, b in setting.poor_weight_runs)
                        or "None supported"
                    ),
                )
                for setting in result.weights
            )
            self._table(
                "combinationRankingTable",
                [
                    (
                        s,
                        (
                            self._combination_cell(i, s),
                            self._mean(s.evidence.group.f),
                            self._mean(s.evidence.group.q),
                            self._counts(s.evidence),
                            s.joint_weight_set_count,
                        ),
                    )
                    for i, s in enumerate(result.combinations, 1)
                ],
            )
            self._combination_detail(result.combinations[0] if result.combinations else None)
            if result.combinations:
                table = self.tables["combinationRankingTable"]
                blocked = table.blockSignals(True)
                table.setCurrentCell(0, 0)
                table.blockSignals(blocked)
            distributions = []
            sizes = []
            self._resolution_text = {}
            multiple = len({s.context[0] for s in result.resolutions}) > 1
            for s in result.resolutions:
                ratio, band = s.values[0]
                label = f"{ratio} · {size_band_label(band)}" + (f" · {_checkpoint(s)}" if multiple else "")
                distributions.append(self._dist_row(s, label))
                self._resolution_text[s.key] = f"Selected: {label} (grouped) · exact sizes: {self._sizes_text(s)}"
                aspect = ratio_value(ratio)
                # Glyph: the group's ratio at its mean pixel count; hollow when the ranking dimension is too thin.
                sizes.append(
                    (
                        math.sqrt(s.mean_pixels * aspect),
                        math.sqrt(s.mean_pixels / aspect),
                        s.evidence.support(result.metric) < result.minimum,
                    )
                )
            for chart in (self.res_means, self.res_dist):
                chart.set_sizes(sizes)
                chart.set_rows(tuple(distributions), "No observed resolutions")
            self._resolution_selected(None)
            best = next(
                (s for s in result.resolutions if s.evidence.score(result.metric, result.minimum) is not None), None
            )
            self._label(
                "resolutionSummary",
                f"Best group: {best.values[0][0]} · {SIZE_BANDS[best.values[0][1]].lower()}"
                + (f" · {_checkpoint(best)}" if multiple else "")
                if best
                else "Not enough ratings",
            )
            self._table(
                "samplerRankingTable",
                [
                    (
                        s.setting,
                        (
                            setting_label(s.setting),
                            _range(s.observed_steps),
                            _range(s.observed_guidance),
                            self._mean(s.setting.evidence.group.f),
                            self._mean(s.setting.evidence.group.q),
                            f"{_number(s.setting.evidence.duration)} s"
                            if s.setting.evidence.duration is not None
                            else "Unknown",
                            self._counts(s.setting.evidence),
                        ),
                    )
                    for s in result.sampling
                ],
            )
            omitted = ", ".join(
                f"{n} {name}"
                for name, n in zip(("weights", "combinations", "resolutions", "samplers"), result.omitted, strict=True)
                if n
            )
            self._label(
                "overviewEvidence",
                f"{result.images:,} images · {result.rated_f:,} rated Fidelity · {result.rated_q:,} rated Quality"
                + (f" · {result.unknown:,} missing settings" if result.unknown else "")
                + (" · More results available in Analysis" if omitted else ""),
                "Observed ratings, not predictions. Balanced uses images rated in both dimensions. "
                "Checkpoint, backend and editing semantics stay separate; other settings may vary. "
                "Ranked by selected criterion; independent F/Q counts. "
                + (f"Additional ranked results: {omitted}. " if omitted else "")
                + "Select a row or point to inspect.",
            )
        finally:
            self._setting = False
        self._lora_detail()
        self._sampler_detail()

    def _combination_detail(self, setting):
        f = setting.evidence.group.f if setting else (0,) * 6
        q = setting.evidence.group.q if setting else (0,) * 6
        maximum = RatingHistogram.common_maximum(f, q)
        self.hist_f.set_distribution(f, maximum, self.result.minimum)
        self.hist_q.set_distribution(q, maximum, self.result.minimum)
        self._weight_sets(setting)
        self._find(QWidget, "combinationWeightsHost").setVisible(setting is not None)
        if setting is None:
            self._label("combinationWeightsTitle", "Not enough ratings")
            self._label("combinationEvidenceSummary", "")
            return
        index = next(i for i, row in enumerate(self.result.combinations, 1) if row.key == setting.key)
        ev = setting.evidence
        checkpoint = _checkpoint(setting)
        self._label(
            "combinationWeightsTitle",
            f"Combination #{index} · {checkpoint} · {setting.context[2]}",
            self._tip(setting),
        )
        self._label(
            "combinationEvidenceSummary",
            f"{setting.context[1]} · Pooled ratings F / Q {self._counts(ev)}"
            f" · {setting.joint_weight_set_count:,} tested weight sets"
            + (
                f", best {len(setting.weight_sets)} shown"
                if setting.joint_weight_set_count > len(setting.weight_sets)
                else ""
            )
            + f" · LoRAs: {', '.join(display_label(n) for n in setting.context[-1])}",
            self._tip(setting),
        )

    WEIGHT_SET_ROWS = 8  # rows visible before the list scrolls
    SMALL_N = 5  # up to this many ratings per dimension, a distribution bar says nothing: list the ratings

    def _weight_selected(self, key):
        """A click on a dot selects its row and scrolls only the list (not the page) to it; hover never scrolls."""
        self.weight_sets.select(key)
        rect = self.weight_sets.rect_of(key) if key is not None else None
        if rect is not None:
            self.weight_scroll.ensureVisible(0, int(rect.center().y()), 0, int(rect.height() / 2))

    def _set_ratings(self, ev):
        f, q = ev.group.f, ev.group.q
        if rated(f) > self.SMALL_N or rated(q) > self.SMALL_N:
            return self._bars(ev)

        def stars(counts):
            return " ".join(f"★{r}" for r in range(5, 0, -1) for _ in range(counts[r])) or "—"

        thin = rated(f) < self.result.minimum or rated(q) < self.result.minimum
        return Cell(f"F {stars(f)}  ·  Q {stars(q)}", grey=thin)

    def _set_tip(self, setting, vector, ev, score):
        names = setting.context[-1]
        weights = " + ".join(f"{display_label(n)} {w:g}" for n, w in zip(names, vector, strict=True))
        note = "Too few ratings to score" if score is None else "Poor result (mean ≤2★)" if score <= 2 else ""
        return (
            f"{weights}\nF {self._mean(ev.group.f)} · Q {self._mean(ev.group.q)} · rated F / Q {self._counts(ev)}"
            + (f"\n{note}" if note else "")
        )

    def _weight_sets(self, setting):
        """All tested weight sets of the selected combination, best first, in the list and on the weight axes."""
        metric, minimum = self.result.metric, self.result.minimum
        rows, marks = [], []
        for vector, ev in setting.weight_sets if setting else ():
            score = ev.score(metric, minimum)
            tip = self._set_tip(setting, vector, ev, score)
            key = weight_set_key(setting, vector)
            rows.append(
                Row(
                    key,
                    (
                        Cell(
                            " · ".join(f"{w:g}" for w in vector),
                            grey=score is None,
                            alert=score is not None and score <= 2,
                        ),
                        Cell(self._counts(ev)),
                        Cell(self._mean(ev.group.f)),
                        Cell(self._mean(ev.group.q)),
                        self._set_ratings(ev),
                    ),
                    tip,
                )
            )
            marks.append(WeightSetMark(key, vector, score, ev.support(metric), tip))
        self.weight_sets.select(None)
        names = " · ".join(display_label(n) for n in setting.context[-1]) if setting else ""
        self.weight_sets.configure(
            (f"Weights: {names}" if names else "Weights", "Ratings F / Q", "Avg. F", "Avg. Q", ""), (5, 3, 2, 2, 7)
        )
        self.weight_sets.set_rows(tuple(rows))
        visible = self.weight_sets.HEAD + self.WEIGHT_SET_ROWS * self.weight_sets.ROW + 4
        self.weight_scroll.setFixedHeight(min(self.weight_sets.minimumHeight(), visible))
        self.weight_scroll.setVisible(bool(rows))
        self.weight_map.set_data(
            [display_label(n) for n in setting.context[-1]] if setting else (),
            marks,
            {"balanced": "Balanced", "fidelity": "Fidelity", "quality": "Quality"}[metric],
            minimum,
        )

    def _selected_weight(self, key):
        index = self.lora.findData(key)
        if index >= 0:
            self.lora.setCurrentIndex(index)

    def _choice(self, combo, rows):
        index = combo.currentIndex()
        return rows[index] if 0 <= index < len(rows) else None

    def _curve(self, plot, host, setting, title, dimensions=("fidelity", "quality")):
        points = setting.points if setting else ()
        xs = [p.values[0] for p in points]
        series = []
        for dimension in dimensions:
            supported = [p for p in points if p.evidence.group.rated(dimension) >= self.result.minimum]
            span = supported[-1].values[0] - supported[0].values[0] if supported else 0
            if (
                len(supported) < 3
                or (setting.feature == "guidance" and span <= 0.10)
                or (setting.feature == "steps" and span < 4)
            ):
                continue
            fidelity = dimension == "fidelity"
            entry = Series(
                dimension.capitalize(),
                self.colors["accent" if fidelity else "runStart"],
                marker="circle" if fidelity else "diamond",
            )
            for p in points:
                counts = p.evidence.group.counts(dimension)
                n = rated(counts)
                entry.points.append((p.values[0], mean(counts) if n else None, n, n == 0, p.key, self._tip(p)))
            series.append(entry)
        plot.configure(title, setting.values if setting and len(setting.values) == 2 else None, self.result.minimum)
        plot.set_data(series, xs if series else [], step=setting.step if setting else 0)
        self._find(QWidget, host).setVisible(bool(series))

    def _point_rows(self, setting):
        rows = []
        for p in setting.points if setting else ():
            f, q = p.evidence.group.f, p.evidence.group.q
            rows.append(
                (
                    p,
                    (
                        _range(p.values),
                        self._counts(p.evidence),
                        self._mean(f),
                        self._mean(q),
                        f"{self._share(f)} / {self._share(q)}",
                        f"{self._share(f, True)} / {self._share(q, True)}",
                    ),
                )
            )
        return rows

    def _summary(self, setting):
        if setting is None:
            return "Not enough ratings"
        ev = setting.evidence
        label = {"weight": "weight", "steps": "steps", "guidance": "CFG"}[setting.feature]
        prefix = "Best observed" if setting.point_total > 1 else "Observed"
        span = f" (within {TOLERANCE:.2f}★ of the best)" if setting.values[0] != setting.values[-1] else ""
        return (
            f"{prefix} {label}: {_range(setting.values)}{span}"
            f" · F {self._mean(ev.group.f)} · Q {self._mean(ev.group.q)}"
        )

    def _lora_detail(self, *_):
        if self._setting or self.result is None:
            return
        s = self._choice(self.lora, self.result.weights)
        self._label("weightRangeSummary", self._summary(s), self._tip(s) if s else "")
        self._curve(self.weight_plot, "weightTrendHost", s, "LoRA weight")
        self._table("weightEvidenceTable", self._point_rows(s))

    def _sampler_detail(self, *_):
        if self._setting or self.result is None:
            return
        item = self._choice(self.sampler, self.result.sampling)
        steps, cfg = (item.steps, item.guidance) if item else (None, None)
        self._label(
            "samplingEvidenceSummary",
            "Average time per call",
            "Shading marks the rating-supported steps, not a timing optimum. "
            "Mean backend call time is counted once per attempt; missing timings are omitted.",
        )
        self._label(
            "stepsSummary",
            self._summary(steps) + (f" · CFG {steps.context[-1]:g}" if steps else ""),
            self._tip(steps) if steps else "",
        )
        self._curve(self.steps_plot, "stepTrendHost", steps, "Sampling steps")
        points = steps.points if steps else ()
        self.timing.set_points(
            points,
            [p.values[0] for p in points],
            steps.values if steps and len(steps.values) == 2 else None,
            step=steps.step if steps else 0,
        )
        self._find(QWidget, "stepTimeHost").setVisible(sum(p.evidence.duration is not None for p in points) > 1)
        endpoints = [p for p in points if p.values[0] in steps.values] if steps else []
        tradeoff = ""
        if len(endpoints) == 2 and all(p.evidence.duration is not None for p in endpoints):
            first, last = endpoints
            tradeoff = (
                f"{first.values[0]:g} vs {last.values[0]:g} steps · "
                f"{last.evidence.duration - first.evidence.duration:+.2f} s/call · "
                f"F {self._mean(first.evidence.group.f)} → {self._mean(last.evidence.group.f)} · "
                f"Q {self._mean(first.evidence.group.q)} → {self._mean(last.evidence.group.q)}"
            )
        self._label("samplingTradeoff", tradeoff)
        self._find(QLabel, "samplingTradeoff").setVisible(bool(tradeoff))
        self._label(
            "guidanceSummary",
            self._summary(cfg) + (f" · steps {cfg.context[-1]:g}" if cfg else ""),
            self._tip(cfg) if cfg else "",
        )
        self._curve(self.guidance_f, "guidanceFidelityHost", cfg, "Guidance (CFG)", ("fidelity",))
        self._curve(self.guidance_q, "guidanceQualityHost", cfg, "Guidance (CFG)", ("quality",))
        self.cfg_table.set_rows(
            tuple(
                Row(
                    p.key,
                    (
                        Cell(_range(p.values)),
                        Cell(self._counts(p.evidence)),
                        Cell(self._mean(p.evidence.group.f)),
                        Cell(self._mean(p.evidence.group.q)),
                        self._bars(p.evidence),
                    ),
                    self._tip(p),
                )
                for p in cfg.points
            )
            if cfg
            else (),
            "No guidance observations",
        )
        range_rows = []
        if cfg and cfg.outside is not None:
            ev = cfg.evidence
            range_rows.append(
                self._dist_row(
                    cfg, f"Within · F {self._mean(ev.group.f)} · Q {self._mean(ev.group.q)} · n={self._counts(ev)}"
                )
            )
            if cfg.outside.group.n:
                outside_key = (*cfg.key[:-1], "outside")
                ev = cfg.outside
                range_rows.append(
                    self._dist_row(
                        cfg,
                        f"Outside · F {self._mean(ev.group.f)} · Q {self._mean(ev.group.q)} · n={self._counts(ev)}",
                        ev,
                        outside_key,
                    )
                )
        self.cfg_range.set_rows(tuple(range_rows))
        for name in ("guidanceRangeHeading", "guidanceRangeDistributionHost"):
            self._find(QWidget, name).setVisible(bool(range_rows))
