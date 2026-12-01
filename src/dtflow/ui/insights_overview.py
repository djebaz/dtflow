"""Designer-owned Overview panels over detached, scan-free insight projections."""

import math
from pathlib import Path

from PySide6.QtCore import QFile, QIODevice, QObject
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import QComboBox, QLabel, QPushButton, QWidget

from dtflow.core.rating_analysis import mean, poor_share, rated
from dtflow.services.lora_naming import display_label
from dtflow.ui.rating_charts import (
    BarTable,
    CallTimePlot,
    Cell,
    InsightCards,
    ObservedRange,
    Row,
    Series,
    WeightPlot,
    palette,
)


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
        else f"{min(values):g}–{max(values):g} (observed)"
    )


def setting_label(setting):
    feature, values = setting.feature, setting.values
    if feature == "weight":
        value = f"{display_label(setting.name)} · {_range(values)}"
    elif feature == "combination":
        value = " + ".join(
            f"{display_label(name)} {_range(tuple(vector[i] for vector in values))}"
            for i, name in enumerate(setting.context[-1])
        )
    elif feature == "resolution":
        width, height = values[0]
        divisor = math.gcd(width, height)
        value = f"{width}×{height} · {width // divisor}:{height // divisor} · {width * height / 1e6:.2f} MP"
    elif feature == "sampler":
        value = values[0]
    else:
        value = f"{feature.capitalize()} {_range(values)}"
    return f"{setting.context[0]} · {setting.context[2]} · {value}"


class InsightsOverview(QObject):
    HEADERS = (
        "Observed setting / matched context",
        "Mean F / Q",
        "Rated F / Q",
        "Poor F / Q",
        "Fidelity / Quality",
        "Balanced (paired n)",
        "Call s (attempts)",
    )

    def __init__(self, owner):
        super().__init__(owner.host)
        self.owner = owner
        self.colors = palette()
        self.result = None
        self._setting = False
        source = QFile(str(Path(__file__).with_name("forms") / "insights_overview.ui"))
        if not source.open(QIODevice.OpenModeFlag.ReadOnly):
            raise OSError("Cannot open Insights Overview form")
        try:
            self.widget = QUiLoader().load(source, owner.pages)
        finally:
            source.close()
        if self.widget is None:
            raise OSError("Cannot load Insights Overview form")
        owner.pages.addWidget(self.widget)
        self.criterion = self.widget.findChild(QComboBox, "overviewCriterion")
        for label, key in (("Balanced — paired F/Q", "balanced"), ("Fidelity", "fidelity"), ("Quality", "quality")):
            self.criterion.addItem(label, key)
        self.criterion.currentIndexChanged.connect(owner._reproject)
        self.criterion.currentIndexChanged.connect(owner._persist)
        self.lora = self.widget.findChild(QComboBox, "overviewLora")
        self.sampler = self.widget.findChild(QComboBox, "overviewSampler")
        self.tables = {}
        for name in ("weights", "combinations", "resolution", "sampling"):
            chart = self._mount(name + "TableHost", InsightCards(name))
            self.tables[name] = chart
        self.curves = {}
        for name, title in (
            ("weights", "LoRA weight"),
            ("steps", "Sampling steps (observed)"),
            ("guidance", "Guidance / CFG (observed)"),
        ):
            axis = self._mount(name + "RangeHost", ObservedRange())
            plot = self._mount(name + "PlotHost", WeightPlot())
            plot.axis_title = title
            table = self._mount(name + "PointsHost", BarTable())
            table.configure(self.HEADERS, (7, 2, 2, 2, 4, 3, 2))
            note = self.widget.findChild(QLabel, name + "Note")
            self.curves[name] = axis, plot, table, note
            data_host = self.widget.findChild(QWidget, name + "PointsHost")
            self.widget.findChild(QPushButton, name + "ShowData").toggled.connect(data_host.setVisible)
        self.timing = self._mount("stepsTimingHost", CallTimePlot())
        self.lora.currentIndexChanged.connect(self._lora_detail)
        self.sampler.currentIndexChanged.connect(self._sampler_detail)
        self.tables["weights"].selected.connect(self._selected_weight)
        self.tables["sampling"].selected.connect(self._selected_sampler)

    def _mount(self, name, chart):
        host = self.widget.findChild(QWidget, name)
        host.layout().addWidget(chart)
        chart.setAccessibleName(name.removesuffix("Host"))
        chart.setAccessibleDescription("Select a row, point or range, then use Inspect in Gallery.")
        self.owner._chart(chart)
        return chart

    def _row(self, setting, prefix=""):
        ev, minimum = setting.evidence, self.result.minimum
        group = ev.group
        f_ok, q_ok = group.rated("fidelity") >= minimum, group.rated("quality") >= minimum
        timing = f"{ev.duration:.2f} ({ev.timed_attempts})" if ev.duration is not None else "Unknown"
        score = _number(ev.balanced) if ev.paired >= minimum else "—"
        title = prefix + setting_label(setting) + (" · tied best" if setting.tied else "")
        details = (
            f"{title}\n{setting.note}\n"
            f"{group.n:,} outputs · {group.attempts:,} distinct attempts\n"
            f"Fidelity: mean {_number(mean(group.f))}; rated {rated(group.f)}; poor {_percent(poor_share(group.f))}; unrated {group.f[0]}\n"
            f"Quality: mean {_number(mean(group.q))}; rated {rated(group.q)}; poor {_percent(poor_share(group.q))}; unrated {group.q[0]}\n"
            f"Balanced: paired mean {_number(ev.balanced)}; {ev.paired} images rated on both.\n"
            f"Recorded backend-call elapsed: {timing}; once per attempt, not per output.\n"
            f"Context: checkpoint {setting.context[0]}, backend {setting.context[1]}, mode {setting.context[2]}; "
            f"editing/conditioning settings matched. Other settings are aggregated, not controlled: {ev.context_note}\n"
            "Distribution order: 5★ → 1★; unrated excluded. Observational; no causal optimum."
        )
        if setting.feature == "combination":
            details += "\nJoint observed-run endpoints (one-coordinate variation only): " + repr(setting.values)
        return Row(
            setting.key,
            (
                Cell(title),
                Cell(f"{_number(mean(group.f)) if f_ok else '—'} / {_number(mean(group.q)) if q_ok else '—'}"),
                Cell(f"{rated(group.f)} / {rated(group.q)}"),
                Cell(
                    f"{_percent(poor_share(group.f)) if f_ok else '—'} / {_percent(poor_share(group.q)) if q_ok else '—'}"
                ),
                Cell(f=group.f, q=group.q, grey=not f_ok, grey_q=not q_ok),
                Cell(f"{score} ({ev.paired})"),
                Cell(timing),
            ),
            details,
        )

    def render(self, result):
        old_lora = self._choice(self.lora, self.result.weights) if self.result else None
        old_sampler = self._choice(self.sampler, self.result.sampling) if self.result else None
        keep_lora = old_lora.key if old_lora else None
        keep_sampler = old_sampler.setting.key if old_sampler else None
        self.result = result
        self._setting = True
        empty = "Insufficient supported evidence for this criterion. Lower the minimum or choose an independent F/Q criterion."
        for name, rows in (
            ("weights", result.weights),
            ("combinations", result.combinations),
            ("resolution", result.resolutions),
        ):
            self.tables[name].set_items(
                tuple(
                    (row, self._row(row, f"{i + 1}. ").cells[0].text, self._row(row).tooltip)
                    for i, row in enumerate(rows)
                ),
                result.minimum,
                empty,
            )
        sampler_rows = []
        for item in result.sampling:
            row = self._row(item.setting)
            label = row.cells[0].text + f" · steps {_range(item.observed_steps)} · CFG {_range(item.observed_guidance)}"
            cells = (Cell(label), *row.cells[1:])
            detail = row.tooltip
            for label, curve in (("Steps", item.steps), ("Guidance", item.guidance)):
                detail += f"\n{label}: " + (
                    _range(curve.values) + "; " + curve.note if curve else "Unknown or unsupported"
                )
            sampler_rows.append((item.setting, cells[0].text, detail))
        self.tables["sampling"].set_items(tuple(sampler_rows), result.minimum, empty)
        for combo, rows, keep in (
            (self.lora, result.weights, keep_lora),
            (self.sampler, tuple(x.setting for x in result.sampling), keep_sampler),
        ):
            combo.clear()
            for row in rows:
                combo.addItem(setting_label(row))
            index = next((i for i, row in enumerate(rows) if row.key == keep), -1)
            combo.setCurrentIndex(max(0, index))
            self.owner._widen(combo)
        self._setting = False
        self._lora_detail()
        self._sampler_detail()
        omitted = " / ".join(str(n) for n in result.omitted)
        self.widget.findChild(QLabel, "overviewStatus").setText(
            f"{result.unknown:,} rated outputs have unknown comparison context and are not ranked. "
            f"Omitted rows beyond the top 12 (checkpoint/LoRA weights / combinations / resolutions / sampler configurations): {omitted}. "
            "Score ranks first; sample size breaks ties. Supported ranges stay within 0.10 stars of the best observed value. "
            "Samplers share one editing context per checkpoint, chosen by number of supported samplers then rated support, not each sampler's best context. "
            "Call times, when recorded, count distinct attempts; missing times are unknown. Resolved request settings are used; unrecorded provider overrides are unknown."
        )

    def _selected_weight(self, key):
        if key is not None:
            index = next((i for i, row in enumerate(self.result.weights) if row.key == key), -1)
            if index >= 0:
                self.lora.setCurrentIndex(index)

    def _selected_sampler(self, key):
        if key is not None:
            index = next((i for i, row in enumerate(self.result.sampling) if row.setting.key == key), -1)
            if index >= 0:
                self.sampler.setCurrentIndex(index)

    def _lora_detail(self, *_):
        if self._setting or self.result is None:
            return
        setting = self._choice(self.lora, self.result.weights)
        self._curve("weights", setting)

    def _sampler_detail(self, *_):
        if self._setting or self.result is None:
            return
        sampler = self._choice(self.sampler, self.result.sampling)
        self._curve("steps", sampler.steps if sampler else None)
        self._curve("guidance", sampler.guidance if sampler else None)
        timing_points = sampler.steps.points if sampler is not None and sampler.steps is not None else ()
        self.timing.set_points(timing_points)
        self.widget.findChild(QWidget, "stepsTimingHost").setVisible(bool(self.timing.points))

    @staticmethod
    def _choice(combo, rows):
        index = combo.currentIndex()
        return rows[index] if 0 <= index < len(rows) else None

    def _curve(self, name, setting):
        axis, plot, table, note = self.curves[name]
        axis.set_setting(setting, self.result.metric)
        if setting is None:
            plot.hide()
            table.set_rows((), "No supported observations in the selected context.")
            note.setText("No optimum is inferred from missing or sparse data.")
            return
        points = setting.points
        table.set_rows(tuple(self._row(point) for point in points[:80]))
        series, xs = [], [point.values[0] for point in points]
        for dimension, title, color in (("fidelity", "Fidelity (F)", "accent"), ("quality", "Quality (Q)", "runStart")):
            supported = [point for point in points if point.evidence.group.rated(dimension) >= self.result.minimum]
            span = supported[-1].values[0] - supported[0].values[0] if supported else 0
            if len(supported) < 3 or (name == "guidance" and span <= 0.10) or (name == "steps" and span < 4):
                continue
            entry = Series(title, self.colors[color])
            for point in points[:80]:
                group = point.evidence.group
                counts = group.counts(dimension)
                tip = self._row(point).tooltip
                entry.points.append(
                    (point.values[0], mean(counts), rated(counts), rated(counts) < self.result.minimum, point.key, tip)
                )
            series.append(entry)
        plot.setVisible(bool(series))
        plot.set_data(series, xs[:80], step=setting.step)
        text = setting_label(setting) + ". " + setting.note + " " + setting.evidence.context_note + "."
        if name == "steps":
            text += f" This step curve holds CFG at {setting.context[-1]:g}; other settings may vary."
        if name == "guidance":
            text += f" This CFG curve holds steps at {setting.context[-1]:g}; other settings may vary."
        if setting.tied:
            text += " Several settings tie for the best observed score."
        if name == "steps" and len(points) > 1:
            first, last = points[0].evidence, points[-1].evidence
            deltas = []
            for dimension in ("fidelity", "quality"):
                if (
                    first.group.rated(dimension) >= self.result.minimum
                    and last.group.rated(dimension) >= self.result.minimum
                ):
                    delta = mean(last.group.counts(dimension)) - mean(first.group.counts(dimension))
                    deltas.append(f"{dimension} {delta:+.2f}")
            text += (
                " Observed endpoint rating differences: "
                + (", ".join(deltas) or "insufficient independent ratings")
                + ". Compare with call time in the table; differences are not causal returns."
            )
        if setting.point_total > len(points):
            text += f" Showing {len(points)} representative exact points of {setting.point_total:,}, including the range endpoints; the range row still inspects every contributing observation. Dashed spans can include omitted points."
        if not series:
            text += " Fixed/near-fixed or fewer than three supported values: no curve drawn."
        note.setText(text)
