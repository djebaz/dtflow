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
    InsightComparison,
    ObservedRange,
    OverviewLegend,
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
    checkpoint = setting.context[0].removesuffix(".ckpt").replace("_", " ")
    return f"{checkpoint} · {setting.context[2]} · {value}"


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
        self._mount_legend()
        self.tables = {}
        for name in ("weights", "combinations", "resolution", "sampling"):
            chart = self._mount(name + "TableHost", InsightComparison(name))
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

    def _mount_legend(self):
        host = self.widget.findChild(QWidget, "overviewLegendHost")
        host.layout().addWidget(OverviewLegend())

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
            "Distribution order: 1★ → 5★; unrated excluded. Observational; no causal optimum."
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
        empty = "Not enough rated images for this criterion. Try a lower minimum or another ranking."
        for name, rows in (
            ("weights", result.weights),
            ("combinations", result.combinations),
            ("resolution", result.resolutions),
        ):
            items = tuple(
                (row, self._summary_title(row, i + 1), self._row(row).tooltip, "")
                for i, row in enumerate(rows)
            )
            self.tables[name].set_items(items, result.minimum, empty)
            self._panel_context(name, rows)
        sampler_rows = []
        for i, item in enumerate(result.sampling, 1):
            row = self._row(item.setting)
            extra = f"Steps {_range(item.observed_steps)} · CFG {_range(item.observed_guidance)}"
            detail = row.tooltip
            for label, curve in (("Steps", item.steps), ("Guidance", item.guidance)):
                detail += f"\n{label}: " + (
                    _range(curve.values) + "; " + curve.note if curve else "Unknown or unsupported"
                )
            sampler_rows.append((item.setting, self._summary_title(item.setting, i), detail, extra))
        self.tables["sampling"].set_items(tuple(sampler_rows), result.minimum, empty)
        self._panel_context("sampling", tuple(item.setting for item in result.sampling))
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
        status = self.widget.findChild(QLabel, "overviewStatus")
        counts = " · ".join(
            f"{count} more {name}"
            for name, count in zip(("weights", "combinations", "resolutions", "samplers"), result.omitted, strict=True)
            if count
        )
        parts = [f"{result.unknown:,} unknown contexts" if result.unknown else "", counts]
        status.setText(" · ".join(part for part in parts if part))
        status.setVisible(any(parts))
        details = (
            f"{result.unknown:,} rated outputs have unknown comparison context. "
            "At most 12 ranked rows per panel. Score ranks first; sample size breaks ties. "
            "Supported ranges stay within 0.10 stars of the best observed value. "
            "Samplers share one editing context per checkpoint, chosen by supported sampler count and rated support. "
            "Call times count distinct attempts; missing times are unknown. Resolved request settings are used."
        )
        status.setToolTip(details)
        self.criterion.setToolTip(details)

    @staticmethod
    def _summary_title(setting, rank):
        if setting.feature == "weight":
            label = f"{display_label(setting.name)} · {_range(setting.values)}"
        elif setting.feature == "combination":
            label = " + ".join(display_label(name) for name in setting.context[-1])
        elif setting.feature == "resolution":
            w, h = setting.values[0]
            divisor = math.gcd(w, h)
            label = f"{w}×{h} · {w // divisor}:{h // divisor}"
        else:
            label = str(setting.values[0]).replace("_", " ")
        return f"{rank}. {label}" + (" · tied values" if setting.tied else "")

    def _panel_context(self, name, rows):
        label = self.widget.findChild(QLabel, name + "Context")
        contexts = tuple(dict.fromkeys(row.evidence.context_note for row in rows))
        common = contexts[0] if len(contexts) == 1 else ""
        scope = self.tables[name].common_scope
        scope_text = f"{scope[0].removesuffix('.ckpt').replace('_', ' ')} · {scope[2]}" if scope else ""
        summary = common or ("Settings vary by row · hover for exact context" if contexts else "")
        label.setText(" · ".join(part for part in (scope_text, summary) if part))
        label.setToolTip("\n".join(contexts))
        label.setVisible(bool(contexts))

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
        self.widget.findChild(QWidget, "stepsTimingHost").setVisible(len(self.timing.points) > 1)

    @staticmethod
    def _choice(combo, rows):
        index = combo.currentIndex()
        return rows[index] if 0 <= index < len(rows) else None

    def _curve(self, name, setting):
        axis, plot, table, note = self.curves[name]
        axis.set_setting(setting, self.result.metric, self.result.minimum)
        axis_visible = setting is not None and (name != "weights" or setting.point_total > 1)
        self.widget.findChild(QWidget, name + "RangeHost").setVisible(axis_visible)
        if setting is None:
            self.widget.findChild(QWidget, name + "PlotHost").hide()
            table.set_rows((), "No supported observations in the selected context.")
            note.setToolTip("")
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
        self.widget.findChild(QWidget, name + "PlotHost").setVisible(bool(series))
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
        note.setToolTip(text)
        summary = f"Observed {_range(setting.values)} · {setting.observed_values} supported value(s)"
        if name != "weights":
            group = setting.evidence.group
            for dimension, letter in (("fidelity", "F"), ("quality", "Q")):
                counts = group.counts(dimension)
                n = rated(counts)
                value = _number(mean(counts)) if n >= self.result.minimum else "—"
                summary += f" · {letter} {value} (n={n})"
            if setting.evidence.duration is not None and name == "steps":
                summary += f" · {setting.evidence.duration:.2f} s/call"
        if not series:
            summary += " · not enough variation for a curve"
        if name == "steps":
            summary += f" · CFG {setting.context[-1]:g}"
        elif name == "guidance":
            summary += f" · steps {setting.context[-1]:g}"
        if setting.tied:
            summary += " · tied best"
        if setting.point_total > len(points):
            summary += f" · {len(points)}/{setting.point_total} points shown"
        note.setText(summary)
