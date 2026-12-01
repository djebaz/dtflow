"""Designer-owned Overview panels over detached, scan-free insight projections."""

import math
from pathlib import Path

from PySide6.QtCore import QFile, QIODevice, QObject, Qt
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import QComboBox, QHeaderView, QLabel, QTableWidget, QTableWidgetItem, QWidget

from dtflow.core.rating_analysis import mean, poor_share, rated
from dtflow.services.lora_naming import display_label
from dtflow.ui.insights_dashboard_charts import (
    CallTimeTrend,
    CombinationWeights,
    MeanRatingComparison,
    RangeTrend,
    RatingHistogram,
    WeightRangeComparison,
)
from dtflow.ui.rating_charts import BarTable, Cell, OverviewLegend, Row, Series, palette
from dtflow.ui.theme import load_tokens


def _number(value):
    return "—" if value is None else f"{value:.2f}"


def _percent(value):
    return "—" if value is None else f"{100 * value:.1f}%"


def _range(values):
    return (
        "Unknown"
        if not values
        else f"{values[0]:g}"
        if len(values) == 1
        else f"{min(values):g}–{max(values):g}"
    )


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
            f"{name} {lo:g}" if lo == hi else f"{name} {lo:g}–{hi:g}"
            for name, lo, hi in combination_weights(setting)
        )
    elif feature == "resolution":
        width, height = values[0]
        divisor = math.gcd(width, height)
        value = f"{width}×{height} · {width // divisor}:{height // divisor} · {width * height / 1e6:.2f} MP"
    elif feature == "sampler":
        value = values[0]
    else:
        value = f"{feature.capitalize()} {_range(values)}"
    checkpoint = setting.context[0].removesuffix(".ckpt").replace("_", " ")
    if feature in ("weight", "combination"):
        return f"{value} · {checkpoint} · {setting.context[2]}"
    return f"{checkpoint} · {setting.context[2]} · {value}"


class InsightsOverview(QObject):
    """Render the committed worker projection in the Designer dashboard."""

    def __init__(self, owner):
        super().__init__(owner.host)
        self.owner = owner
        self.colors = palette()
        self.tokens = load_tokens()
        self.result = None
        self._setting = False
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
        self._mount("overviewLegendHost", OverviewLegend(), False)
        self.weights = self._mount("weightRangeComparisonHost", WeightRangeComparison())
        self.weight_plot = self._mount("weightTrendHost", RangeTrend())
        self.steps_plot = self._mount("stepTrendHost", RangeTrend())
        self.guidance_f = self._mount("guidanceFidelityHost", RangeTrend())
        self.guidance_q = self._mount("guidanceQualityHost", RangeTrend())
        self.timing = self._mount("stepTimeHost", CallTimeTrend())
        self.combination_weights = self._mount("combinationWeightsHost", CombinationWeights(), False)
        self.hist_f = self._mount("combinationFidelityHost", RatingHistogram("Fidelity"), False)
        self.hist_q = self._mount("combinationQualityHost", RatingHistogram("Quality"), False)
        self.res_means = self._mount("resolutionMeanHost", MeanRatingComparison())
        self.res_means.configure(("Resolution", "Mean rating · 0–5"), (2, 5))
        self.res_dist = self._mount("resolutionDistributionHost", BarTable())
        self.res_dist.configure(("Resolution", "F / Q distribution"), (2, 5))
        self.cfg_dist = self._mount("guidanceDistributionHost", BarTable())
        self.cfg_dist.configure(("CFG", "F / Q distribution"), (2, 5))
        self.cfg_range = self._mount("guidanceRangeDistributionHost", BarTable())
        self.cfg_range.configure(("CFG range", "F / Q ratings"), (3, 5))
        self.table_keys = {}
        self.tables = {}
        for name in (
            "weightEvidenceTable", "combinationRankingTable", "resolutionRankingTable",
            "samplerRankingTable", "guidanceEvidenceTable",
        ):
            table = self.widget.findChild(QTableWidget, name)
            self.tables[name] = table
            self.table_keys[name] = ()
            table.currentCellChanged.connect(
                lambda row, _col, _old_row, _old_col, name=name: self._table_selected(name, row)
            )
            table.cellClicked.connect(lambda row, _col, name=name: self._table_selected(name, row))
        self.lora.currentIndexChanged.connect(self._lora_detail)
        self.sampler.currentIndexChanged.connect(self._sampler_detail)
        self.weights.selected.connect(self._selected_weight)
        for chart in (self.weights, self.weight_plot, self.steps_plot, self.guidance_f, self.guidance_q,
                      self.timing, self.res_means, self.res_dist, self.cfg_dist, self.cfg_range):
            chart.selected.connect(self._clear_table_selection)
        for name in ("weightTrendHost", "stepTrendHost", "stepTimeHost", "guidanceFidelityHost",
                     "guidanceQualityHost", "guidanceRangeHeading", "guidanceRangeDistributionHost"):
            self.widget.findChild(QWidget, name).hide()
        self._label("overviewEvidence", "Analyze rated images to see observed settings.")

    def _mount(self, name, chart, selectable=True):
        self.widget.findChild(QWidget, name).layout().addWidget(chart)
        if selectable:
            self.owner._chart(chart)
        return chart

    def _label(self, name, text, tip=""):
        label = self.widget.findChild(QLabel, name)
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

    def _tip(self, setting):
        ev = setting.evidence
        return (
            f"{setting_label(setting)}\n{setting.note}\n{ev.context_note}\n"
            f"F {self._mean(ev.group.f)} · Q {self._mean(ev.group.q)} · rated F / Q {self._counts(ev)}\n"
            f"Balanced {_number(ev.balanced) if ev.paired >= self.result.minimum else '—'} "
            f"· paired n={ev.paired:,}\n"
            f"Mean call time {_number(ev.duration)} s · {ev.timed_attempts:,} timed attempts"
            + (f"\n{setting.joint_weight_set_count:,} distinct weight sets tested across rated images in this context."
               if setting.feature == "combination" else "")
        )

    def _table(self, name, rows):
        table = self.tables[name]
        blocked = table.blockSignals(True)
        try:
            self.table_keys[name] = tuple(setting.key for setting, _ in rows)
            table.clearContents()
            table.setRowCount(len(rows))
            for i, (setting, values) in enumerate(rows):
                for j, value in enumerate(values):
                    item = QTableWidgetItem(str(value))
                    item.setToolTip(self._tip(setting))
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
            header = table.horizontalHeader()
            header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
            if name in ("combinationRankingTable", "samplerRankingTable"):
                header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
                header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            table.resizeRowsToContents()
            gutter = int(self.tokens["size.workspaceGutter"].removesuffix("px"))
            height = header.sizeHint().height() + sum(table.rowHeight(i) for i in range(len(rows))) + 2 * gutter
            table.setFixedHeight(height)
            table.setVisible(bool(rows))
            table.clearSelection()
            table.setCurrentItem(None)
        finally:
            table.blockSignals(blocked)

    def _clear_table_selection(self, *_):
        for table in self.tables.values():
            table.clearSelection()

    def _table_selected(self, name, index):
        if self._setting or self.owner._projecting or not 0 <= index < len(self.table_keys[name]):
            return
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

    def _dist_row(self, setting, label, ev=None, key=None):
        ev = ev or setting.evidence
        f, q = ev.group.f, ev.group.q
        return Row(
            key if key is not None else setting.key,
            (Cell(label), Cell(f=f, q=q, grey=rated(f) < self.result.minimum, grey_q=rated(q) < self.result.minimum)),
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
                    setting.key, display_label(setting.name),
                    f"{setting.context[0]} · {setting.context[2]} · {setting.context[1]}",
                    setting.values[0], setting.values[-1],
                    setting.weight_marks, setting.poor_weight_runs, setting.supported_values,
                    self._mean(setting.evidence.group.f), self._mean(setting.evidence.group.q),
                    (
                        f"Balanced {_number(setting.evidence.balanced)} · {setting.evidence.paired:,} rated"
                        if result.metric == "balanced"
                        else f"Rated F / Q {self._counts(setting.evidence)}"
                    ),
                    self._tip(setting) + "\n"
                    + f"{len(setting.weight_marks)} observed weights; {setting.supported_values} sufficiently rated.\n"
                    + "Poor (mean ≤2★): "
                    + (", ".join(f"{a:g}" if a == b else f"{a:g}–{b:g}"
                                 for a, b in setting.poor_weight_runs) or "None supported"),
                )
                for setting in result.weights
            )
            self._table("combinationRankingTable", [
                (s, (f"{i}. {setting_label(s)}", self._mean(s.evidence.group.f),
                     self._mean(s.evidence.group.q), self._counts(s.evidence), s.joint_weight_set_count))
                for i, s in enumerate(result.combinations, 1)
            ])
            self._combination_detail(result.combinations[0] if result.combinations else None)
            if result.combinations:
                table = self.tables["combinationRankingTable"]
                blocked = table.blockSignals(True)
                table.setCurrentCell(0, 0)
                table.blockSignals(blocked)
            resolution_rows = []
            distributions = []
            for s in result.resolutions:
                w, h = s.values[0]
                divisor = math.gcd(w, h)
                label = f"{w}×{h} · {s.context[0]}"
                ev = s.evidence
                resolution_rows.append((s, (
                    label, f"{w // divisor}:{h // divisor}", f"{w * h / 1e6:.2f}",
                    self._mean(ev.group.f), self._mean(ev.group.q), self._counts(ev),
                )))
                distributions.append(self._dist_row(s, label))
            self._table("resolutionRankingTable", resolution_rows)
            self.res_means.set_rows(tuple(distributions), "No observed resolutions")
            self.res_dist.set_rows(tuple(distributions), "No observed resolutions")
            best = next((s for s in result.resolutions if s.evidence.score(result.metric, result.minimum) is not None), None)
            self._label("resolutionSummary", f"Best resolution: {setting_label(best)}" if best else "Not enough ratings")
            self._table("samplerRankingTable", [
                (s.setting, (
                    setting_label(s.setting), _range(s.observed_steps), _range(s.observed_guidance),
                    self._mean(s.setting.evidence.group.f), self._mean(s.setting.evidence.group.q),
                    f"{_number(s.setting.evidence.duration)} s" if s.setting.evidence.duration is not None else "Unknown",
                    self._counts(s.setting.evidence),
                ))
                for s in result.sampling
            ])
            omitted = ", ".join(
                f"{n} {name}" for name, n in zip(("weights", "combinations", "resolutions", "samplers"), result.omitted, strict=True) if n
            )
            self._label(
                "overviewEvidence",
                "Based on your rated images"
                + (f" · {result.unknown:,} images missing settings" if result.unknown else "")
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
        selected_score = setting.evidence.score(self.result.metric, self.result.minimum) if setting else None
        selected_is_poor = selected_score is not None and selected_score <= 2
        self.combination_weights.set_rows(
            (
                (*row, poor)
                for row, poor in zip(combination_weights(setting), setting.joint_poor_weights, strict=True)
            )
            if setting else (),
            selected_is_poor=selected_is_poor,
        )
        self.widget.findChild(QWidget, "combinationWeightsHost").setVisible(setting is not None)
        if setting is None:
            self._label("combinationWeightsTitle", "Not enough ratings")
            self._label("combinationDistributionCardSubtitle", "Weights and ratings")
            self._label("combinationEvidenceSummary", "")
            return
        index = next(i for i, row in enumerate(self.result.combinations, 1) if row.key == setting.key)
        ev = setting.evidence
        self._label(
            "combinationWeightsTitle",
            f"Combination #{index} · F {self._mean(f)} · Q {self._mean(q)}"
            + (" · Poor result" if selected_is_poor else ""),
            self._tip(setting),
        )
        self._label(
            "combinationDistributionCardSubtitle",
            ("Outline: selected poor result" if selected_is_poor else "Blue: selected weights")
            + (" · Red: poor alternatives" if any(setting.joint_poor_weights) else " · No poor alternatives found"),
            "Poor alternatives change one LoRA weight while the other weights stay fixed. "
            "No poor alternatives found does not establish that other weights are good.",
        )
        checkpoint = setting.context[0].removesuffix(".ckpt").replace("_", " ")
        self._label(
            "combinationEvidenceSummary",
            f"{checkpoint} · {setting.context[2]} · {setting.context[1]} · Ratings F / Q {self._counts(ev)}"
            f" · {setting.joint_weight_set_count:,} weight sets tested",
            self._tip(setting),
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
            if len(supported) < 3 or (setting.feature == "guidance" and span <= 0.10) or (setting.feature == "steps" and span < 4):
                continue
            entry = Series(dimension.capitalize(), self.colors["accent" if dimension == "fidelity" else "runStart"])
            for p in points:
                counts = p.evidence.group.counts(dimension)
                entry.points.append((p.values[0], mean(counts), rated(counts), rated(counts) < self.result.minimum, p.key, self._tip(p)))
            series.append(entry)
        plot.axis_title = title
        plot.set_band(setting.values if setting and len(setting.values) == 2 else None)
        plot.set_data(series, xs if series else [], step=setting.step if setting else 0)
        self.widget.findChild(QWidget, host).setVisible(bool(series))

    def _point_rows(self, setting, best=False):
        rows = []
        for p in setting.points if setting else ():
            ev = p.evidence
            f, q = ev.group.f, ev.group.q
            values = (
                _range(p.values), self._counts(ev), self._mean(f), self._mean(q),
                f"{self._share(f)} / {self._share(q)}",
                f"{self._share(f, True)} / {self._share(q, True)}" if best else
                (f"{ev.duration:.2f} s" if ev.duration is not None else "Unknown"),
            )
            rows.append((p, values))
        return rows

    def _summary(self, setting):
        if setting is None:
            return "Not enough ratings"
        ev = setting.evidence
        label = {"weight": "weight", "steps": "steps", "guidance": "CFG"}[setting.feature]
        prefix = "Best tested" if setting.point_total > 1 else "Tested"
        return (
            f"{prefix} {label}: {_range(setting.values)}"
            f" · F {self._mean(ev.group.f)} · Q {self._mean(ev.group.q)}"
        )

    def _lora_detail(self, *_):
        if self._setting or self.result is None:
            return
        s = self._choice(self.lora, self.result.weights)
        self._label("weightRangeSummary", self._summary(s), self._tip(s) if s else "")
        self._curve(self.weight_plot, "weightTrendHost", s, "LoRA weight")
        self._table("weightEvidenceTable", self._point_rows(s, best=True))

    def _sampler_detail(self, *_):
        if self._setting or self.result is None:
            return
        item = self._choice(self.sampler, self.result.sampling)
        steps, cfg = (item.steps, item.guidance) if item else (None, None)
        best = self.result.sampling[0].setting if self.result.sampling else None
        self._label("samplingBestSampler", setting_label(best) if best else "—")
        self._label(
            "samplingEvidenceSummary", "Average time per call",
            "Shading marks the rating-supported steps, not a timing optimum. "
            "Mean backend call time is counted once per attempt; missing timings are omitted.",
        )
        self._label("samplingSupportedSteps", _range(steps.values) if steps else "—")
        bounds = steps.duration_bounds if steps else ()
        self._label("samplingDurationRange", f"{_range(tuple(dict.fromkeys(bounds)))} s/call" if bounds else "Unknown")
        self._label("stepsSummary", self._summary(steps) + (f" · CFG {steps.context[-1]:g}" if steps else ""), self._tip(steps) if steps else "")
        self._curve(self.steps_plot, "stepTrendHost", steps, "Sampling steps")
        points = steps.points if steps else ()
        self.timing.set_points(
            points, [p.values[0] for p in points],
            steps.values if steps and len(steps.values) == 2 else None,
            step=steps.step if steps else 0,
        )
        self.widget.findChild(QWidget, "stepTimeHost").setVisible(sum(p.evidence.duration is not None for p in points) > 1)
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
        self.widget.findChild(QLabel, "samplingTradeoff").setVisible(bool(tradeoff))
        self._label("guidanceSupportedRange", _range(cfg.values) if cfg else "—")
        self._label("guidanceBestFidelity", _number(cfg.best_f) if cfg else "—")
        self._label("guidanceBestQuality", _number(cfg.best_q) if cfg else "—")
        self._label("guidanceSummary", self._summary(cfg) + (f" · steps {cfg.context[-1]:g}" if cfg else ""), self._tip(cfg) if cfg else "")
        self._curve(self.guidance_f, "guidanceFidelityHost", cfg, "Guidance (CFG)", ("fidelity",))
        self._curve(self.guidance_q, "guidanceQualityHost", cfg, "Guidance (CFG)", ("quality",))
        self._table("guidanceEvidenceTable", self._point_rows(cfg))
        self.cfg_dist.set_rows(tuple(self._dist_row(p, _range(p.values)) for p in cfg.points) if cfg else (), "No guidance observations")
        range_rows = []
        if cfg and cfg.outside is not None:
            ev = cfg.evidence
            range_rows.append(self._dist_row(cfg, f"Within · F {self._mean(ev.group.f)} · Q {self._mean(ev.group.q)} · n={self._counts(ev)}"))
            if cfg.outside.group.n:
                outside_key = (*cfg.key[:-1], "outside")
                ev = cfg.outside
                range_rows.append(self._dist_row(cfg, f"Outside · F {self._mean(ev.group.f)} · Q {self._mean(ev.group.q)} · n={self._counts(ev)}", ev, outside_key))
        self.cfg_range.set_rows(tuple(range_rows))
        for name in ("guidanceRangeHeading", "guidanceRangeDistributionHost"):
            self.widget.findChild(QWidget, name).setVisible(bool(range_rows))
