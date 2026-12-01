"""Reusable painted chart elements for the design-first Insights dashboard.

The surrounding composition lives in insights_dashboard.ui. The widgets accept
detached presentation data only and use the existing rating palette.
"""

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QWidget

from dtflow.core.rating_analysis import mean, rated
from dtflow.ui.rating_charts import BarTable, Series, WeightPlot, _Hit, palette, shades
from dtflow.ui.theme import load_tokens


class RangeTrend(WeightPlot):
    """Existing rating trend with a supported observed-run highlight."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._band = None
        self.show_counts = False
        self.size_by_count = True
        tokens = load_tokens()
        self._gutter = int(tokens["size.workspaceGutter"].removesuffix("px"))
        self._radius = int(tokens["size.radiusSm"].removesuffix("px"))
        line = self.fontMetrics().height()
        self.TOP = 2 * line + self._gutter
        self.BOTTOM = 3 * line + self._gutter
        # Designer chart hosts own the dashboard height, not the original WeightPlot minimum.
        self.setMinimumHeight(0)

    def set_band(self, bounds):
        self._band = bounds
        self.update()

    def paintEvent(self, event):
        if self._band is not None and self.xs:
            low, high = self._band
            if min(self.xs) <= low < high <= max(self.xs):
                area = self._area()
                left, right = self._x(low), self._x(high)
                painter = QPainter(self)
                painter.setBrush(self.colors["selection"])
                painter.setPen(QPen(self.colors["selectionBorder"], 1))
                painter.drawRect(QRectF(left, area.top(), right - left, area.height()))
                painter.end()
        super().paintEvent(event)
        if self._band is None or not self.xs:
            return
        low, high = self._band
        if not min(self.xs) <= low < high <= max(self.xs):
            return
        painter = QPainter(self)
        area = self._area()
        text = f"Best range: {low:g}–{high:g}"
        metrics = painter.fontMetrics()
        width = metrics.horizontalAdvance(text) + 2 * self._gutter
        height = metrics.height() + self._gutter
        if width > area.width() or height + self._gutter > area.height():
            return
        center = (self._x(low) + self._x(high)) / 2
        left = max(area.left(), min(center - width / 2, area.right() - width))
        rect = QRectF(left, area.bottom() - height - self._gutter, width, height)
        # The persistent summary remains visible if the annotation would obscure data.
        if any(
            mean is not None and not gap and self._y(mean) >= rect.top() - self._gutter
            for series in self.series
            for _x, mean, _n, gap, _key, _tip in series.points
        ):
            return
        painter.setBrush(self.colors["selection"])
        painter.setPen(QPen(self.colors["selectionBorder"], 1))
        painter.drawRoundedRect(rect, self._radius, self._radius)
        painter.setPen(self.colors["text"])
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)


class RatingHistogram(QWidget):
    """Five rated proportions; shared percent scale allows F/Q comparison."""

    def __init__(self, dimension, parent=None):
        super().__init__(parent)
        self.dimension = dimension
        self.colors = palette()
        self._shades = shades(dimension)
        self._gutter = int(load_tokens()["size.workspaceGutter"].removesuffix("px"))
        self._counts = (0,) * 6
        self._minimum = 1
        self._maximum = 100
        self.setAccessibleName(f"{dimension} rating distribution")

    @staticmethod
    def common_maximum(*distributions):
        highest = max(
            (100 * count / sum(counts[1:]) for counts in distributions if sum(counts[1:]) for count in counts[1:]),
            default=0,
        )
        return max(10, min(100, 10 * math.ceil(highest / 10)))

    def set_distribution(self, counts, maximum, minimum=1):
        self._minimum = minimum
        self._counts = counts
        self._maximum = maximum
        total = sum(counts[1:])
        self.setToolTip(
            f"{self.dimension} · {total:,} rated · "
            + " · ".join(f"{i}★: {count:,}" for i, count in enumerate(counts[1:], 1))
        )
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        colors, g = self.colors, self._gutter
        line = self.fontMetrics().height()
        total = sum(self._counts[1:])
        painter.setPen(colors["text"])
        painter.drawText(
            QRectF(g, 0, self.width() - 2 * g, 2 * line),
            Qt.AlignmentFlag.AlignCenter,
            f"{self.dimension} · n={total:,}",
        )
        if total < self._minimum:
            painter.setPen(colors["secondary"])
            painter.drawText(QRectF(self.rect()), Qt.AlignmentFlag.AlignCenter, "Not enough ratings")
            return
        left = self.fontMetrics().horizontalAdvance("100%") + 2 * g
        top = 2 * line + g
        area = QRectF(left, top, max(1, self.width() - left - g), max(1, self.height() - top - 2 * line))
        maximum = self._maximum or 100
        for fraction in (0, 0.5, 1):
            y = area.bottom() - area.height() * fraction
            painter.setPen(QPen(colors["border"], 1))
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            painter.setPen(colors["secondary"])
            painter.drawText(
                QRectF(0, y - line / 2, left - g, line),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{maximum * fraction:g}%",
            )
        slot = area.width() / 5
        for i, (count, tone) in enumerate(zip(self._counts[1:], self._shades, strict=True)):
            x = area.left() + slot * (i + 0.5)
            percent = count * 100 / total
            height = area.height() * percent / maximum
            bar = QRectF(x - slot * 0.32, area.bottom() - height, slot * 0.64, height)
            painter.fillRect(bar, tone)
            painter.setPen(colors["text"])
            painter.drawText(
                QRectF(x - slot / 2, max(top - line, bar.top() - line), slot, line),
                Qt.AlignmentFlag.AlignCenter,
                f"{percent:.0f}%",
            )
            painter.drawText(
                QRectF(x - slot / 2, area.bottom(), slot, 2 * line),
                Qt.AlignmentFlag.AlignCenter,
                f"{i + 1}★",
            )


class WeightRangeComparison(_Hit):
    """Responsive recommendation cards; blue best, red poor, neutral observed weights."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = ()
        tokens = load_tokens()
        self._gutter = int(tokens["size.workspaceGutter"].removesuffix("px"))
        self._radius = int(tokens["size.panelRadius"].removesuffix("px"))
        self._heading = QFont(self.font())
        self._heading.setPointSizeF(float(tokens["type.analyticsHeading"].removesuffix("pt")))
        self._heading.setWeight(QFont.Weight(int(tokens["type.weightStrong"])))
        self._metric = QFont(self.font())
        self._metric.setPointSizeF(float(tokens["type.analyticsMetric"].removesuffix("pt")))
        self._metric.setWeight(QFont.Weight(int(tokens["type.weightEmphasis"])))
        self._small = QFont(self.font())
        self._small.setPointSizeF(float(tokens["type.small"].removesuffix("pt")))
        self._fidelity = QColor(tokens["color.ratingFidelitySplit"])
        self._quality = QColor(tokens["color.ratingQualitySplit"])
        self._poor = QColor(tokens["color.error"])
        self.setAccessibleName("Top performing LoRAs")

    def set_rows(self, rows):
        # key, name, context, best bounds, observed marks, poor runs,
        # supported count, F, Q, ranking evidence, tooltip
        self.rows = tuple(rows)
        self._fit()
        self.update()

    def _columns(self):
        return min(4, max(1, (self.width() + self._gutter) // (300 + self._gutter)))

    def _card_height(self):
        return (
            QFontMetrics(self._heading).height()
            + 2 * QFontMetrics(self._metric).height()
            + 7 * QFontMetrics(self._small).height()
            + 5 * self._gutter
        )

    def _fit(self):
        count = max(1, math.ceil(len(self.rows) / self._columns()))
        height = count * self._card_height() + (count + 1) * self._gutter
        if self.minimumHeight() != height:
            self.setMinimumHeight(height)
            self.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def keys(self):
        return [row[0] for row in self.rows]

    def _rects(self):
        g, columns = self._gutter, self._columns()
        width = max(1, (self.width() - (columns + 1) * g) / columns)
        height = self._card_height()
        for i, row in enumerate(self.rows):
            y, x = divmod(i, columns)
            yield QRectF(g + x * (width + g), g + y * (height + g), width, height), row

    def rect_of(self, key):
        return next((rect for rect, row in self._rects() if row[0] == key), None)

    def hit(self, point):
        return next(((row[0], row[-1]) for rect, row in self._rects() if rect.contains(point)), None)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors, g = self.colors, self._gutter
        if not self.rows:
            painter.setPen(colors["secondary"])
            painter.drawText(QRectF(self.rect()), Qt.AlignmentFlag.AlignCenter, "Not enough ratings")
            return
        small = QFontMetrics(self._small).height()
        heading = QFontMetrics(self._heading).height()
        metric = QFontMetrics(self._metric).height()

        def text(value, rect, font, color, align=Qt.AlignmentFlag.AlignLeft):
            painter.setFont(font)
            painter.setPen(color)
            label = QFontMetrics(font).elidedText(str(value), Qt.TextElideMode.ElideRight, max(0, int(rect.width())))
            painter.drawText(rect, align | Qt.AlignmentFlag.AlignVCenter, label)

        # All cards share a scale; extend it only to preserve actual out-of-range observations.
        low = min(0.0, math.floor(min(row[5][0][0] for row in self.rows) * 4) / 4)
        high = max(1.5, math.ceil(max(row[5][-1][0] for row in self.rows) * 4) / 4)
        tick_step = 0.25
        while (high - low) / tick_step > 12:
            tick_step *= 2
        ticks = [low]
        ticks.extend(
            k * tick_step for k in range(math.ceil(low / tick_step), math.floor(high / tick_step) + 1)
            if low < k * tick_step < high
        )
        ticks.append(high)

        for i, (rect, row) in enumerate(self._rects(), 1):
            key, name, context, lo, hi, marks, poor_runs, supported, f, q, evidence, _tip = row
            selected = key is not None and key == self.current
            painter.setBrush(colors["selection"] if selected else colors["surface"])
            painter.setPen(QPen(colors["focus"] if selected else colors["borderStrong"], 1))
            painter.drawRoundedRect(rect.adjusted(0, 0, -1, -1), self._radius, self._radius)
            left, right = rect.left() + g, rect.right() - g
            width = right - left
            top = rect.top() + g

            def line(value, height, font, color):
                nonlocal top
                text(value, QRectF(left, top, width, height), font, color)
                top += height

            line(f"{i}. {name}", heading, self._heading, colors["text"])
            line(context, small, self._small, colors["secondary"])
            top += g
            if len(marks) == 1:
                label = "Tested weight"
            elif supported == 1:
                label = "One rated weight"
            else:
                label = "Best weight" if lo == hi else "Best range"
            best_is_poor = any(first <= lo <= last for first, last in poor_runs)
            if best_is_poor:
                label = "Best result is poor"
            line(label, small, self._small, self._poor if best_is_poor else colors["secondary"])
            line(f"{lo:g}" if lo == hi else f"{lo:g}–{hi:g}", metric, self._metric,
                 self._poor if best_is_poor else colors["text"])
            observed_low, observed_high = marks[0][0], marks[-1][0]

            def x(value):
                return left + 4 + max(1, width - 8) * ((value - low) / (high - low) if high != low else 0.5)

            y = top + g
            painter.setPen(QPen(colors["borderStrong"], 1))
            painter.drawLine(QPointF(x(low), y), QPointF(x(high), y))

            def zone_rect(first, last):
                # Minimum visual width is in pixels, not an inferred weight interval.
                center = (x(first) + x(last)) / 2
                extent = min(width, max(2 * g, x(last) - x(first)))
                start = max(left, min(center - extent / 2, right - extent))
                return QRectF(start, y - 4, extent, 8)

            def zone(first, last, color):
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
                painter.drawRoundedRect(zone_rect(first, last), 4, 4)

            # Graduations are scale references, not additional observations.
            for value in ticks:
                painter.setPen(QPen(colors["borderStrong"], 1))
                painter.drawLine(QPointF(x(value), y + 5), QPointF(x(value), y + 9))

            for first, last in poor_runs:
                zone(first, last, self._poor)
            for value, state in marks:
                painter.setPen(QPen(colors["secondary"] if state == "unknown" else colors["text"], 1))
                painter.setBrush(Qt.BrushStyle.NoBrush if state == "unknown" else colors["secondary"])
                if state != "poor":
                    painter.drawEllipse(QPointF(x(value), y), 2, 2)
            if best_is_poor:
                # Preserve the poor zone; outline the selected best point or interval separately.
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(colors["focus"], 1))
                painter.drawRoundedRect(zone_rect(lo, hi).adjusted(-1, -1, 1, 1), 4, 4)
            else:
                zone(lo, hi, colors["accent"])
            top += 2 * g
            # Reserve both endpoint labels, then show as many interior labels as fit.
            metrics = QFontMetrics(self._small)

            def tick_label(value):
                label = f"{value:.6g}"
                extent = metrics.horizontalAdvance(label) + 2
                start = max(left, min(x(value) - extent / 2, right - extent))
                return label, QRectF(start, top, extent, small)

            endpoints = [tick_label(low)] if high == low else [tick_label(low), tick_label(high)]
            occupied = []
            for label, area in endpoints + [tick_label(value) for value in ticks[1:-1]]:
                if any(area.adjusted(-3, 0, 3, 0).intersects(other) for other in occupied):
                    continue
                text(label, area, self._small, colors["secondary"], Qt.AlignmentFlag.AlignHCenter)
                occupied.append(area)
            top += small
            observed = (
                f"{observed_low:g}–{observed_high:g}" if observed_low != observed_high else f"{observed_low:g}"
            )
            line(f"Tested: {observed}", small, self._small, colors["secondary"])
            text(f"F {f}", QRectF(left, top, width / 2, metric), self._metric, self._fidelity)
            text(f"Q {q}", QRectF(left + width / 2, top, width / 2, metric), self._metric, self._quality)
            top += metric
            line(evidence, small, self._small, colors["secondary"])
            line(f"{len(marks)} weights · {supported} rated enough", small, self._small, colors["secondary"])
            poor_text = ", ".join(f"{a:g}" if a == b else f"{a:g}–{b:g}" for a, b in poor_runs)
            line(f"Poor weights: {poor_text}" if poor_text else "No poor weights found",
                 small, self._small, self._poor if poor_text else colors["secondary"])


class CombinationWeights(QWidget):
    """Show every constituent of the same selected joint weight run."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = ()
        self._selected_is_poor = False
        self.colors = palette()
        tokens = load_tokens()
        self._gutter = int(tokens["size.workspaceGutter"].removesuffix("px"))
        self._radius = int(tokens["size.radiusSm"].removesuffix("px"))
        self._poor = QColor(tokens["color.error"])
        self._metric = QFont(self.font())
        self._metric.setPointSizeF(float(tokens["type.analyticsMetric"].removesuffix("pt")))
        self._metric.setWeight(QFont.Weight(int(tokens["type.weightEmphasis"])))
        self.setAccessibleName("Weights for selected LoRA combination")

    def set_rows(self, rows, selected_is_poor=False):
        self.rows = tuple(rows)
        self._selected_is_poor = selected_is_poor
        self.setMinimumHeight(
            self._gutter * 2 + self.fontMetrics().height() + len(self.rows) * self._row_height()
        )
        self.setVisible(bool(self.rows))
        details = []
        for name, lo, hi, poor in self.rows:
            best = f"{lo:g}" if lo == hi else f"{lo:g}–{hi:g}"
            bad = ", ".join(f"{value:g}" for value in poor) or "None found"
            details.append(f"{name}: {best}\nPoor alternatives: {bad}")
        self.setToolTip(
            "\n\n".join(details)
            + "\n\nRed: distinct alternatives rated ≤2 stars with other LoRA weights unchanged. "
            "Missing red markers do not mean every other weight is good."
        )
        self.updateGeometry()
        self.update()

    def _row_height(self):
        return max(self.fontMetrics().height(), QFontMetrics(self._metric).height()) + self._gutter

    def paintEvent(self, _event):
        if not self.rows:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors, g = self.colors, self._gutter
        values = [value for _, lo, hi, poor in self.rows for value in (lo, hi, *poor)]
        low = min(0.0, math.floor(min(values) * 4) / 4)
        high = max(1.5, math.ceil(max(values) * 4) / 4)
        metric_width = max(
            QFontMetrics(self._metric).horizontalAdvance(f"{lo:g}" if lo == hi else f"{lo:g}–{hi:g}")
            for _, lo, hi, _ in self.rows
        ) + 2 * g
        right = self.width() - g
        axis_width = max(0, min(self.width() * 0.32, self.width() - metric_width - 12 * g))
        axis_left = right - axis_width
        value_left = axis_left - metric_width - g
        row_height = self._row_height()

        def x(value):
            return axis_left + g + max(1, axis_width - 2 * g) * (value - low) / (high - low)

        painter.setPen(colors["secondary"])
        painter.drawText(QRectF(g, 0, max(0, value_left - g), self.fontMetrics().height()),
                         Qt.AlignmentFlag.AlignVCenter, "LoRA")
        painter.drawText(QRectF(value_left, 0, metric_width, self.fontMetrics().height()),
                         Qt.AlignmentFlag.AlignCenter, "Weight")
        if axis_width >= 6 * g:
            painter.drawText(QRectF(axis_left, 0, axis_width, self.fontMetrics().height()),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, f"{low:g}")
            painter.drawText(QRectF(axis_left, 0, axis_width, self.fontMetrics().height()),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"{high:g}")
        for i, (name, lo, hi, poor) in enumerate(self.rows):
            top = g + self.fontMetrics().height() + i * row_height
            y = top + row_height / 2
            painter.setFont(self.font())
            painter.setPen(colors["text"])
            name_rect = QRectF(g, top, max(0, value_left - 2 * g), row_height)
            label = painter.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, int(name_rect.width()))
            painter.drawText(name_rect, Qt.AlignmentFlag.AlignVCenter, label)
            painter.setFont(self._metric)
            painter.drawText(QRectF(value_left, top, metric_width, row_height),
                             Qt.AlignmentFlag.AlignCenter, f"{lo:g}" if lo == hi else f"{lo:g}–{hi:g}")
            if axis_width >= 6 * g:
                painter.setPen(QPen(colors["borderStrong"], 1))
                painter.drawLine(QPointF(x(low), y), QPointF(x(high), y))
                def zone(first, last):
                    extent = max(2 * g, x(last) - x(first))
                    start = max(axis_left, min((x(first) + x(last) - extent) / 2, right - extent))
                    return QRectF(start, y - 4, extent, 8)

                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(self._poor)
                for value in poor:
                    painter.drawRoundedRect(zone(value, value), self._radius, self._radius)
                painter.setBrush(Qt.BrushStyle.NoBrush if self._selected_is_poor else colors["accent"])
                painter.setPen(QPen(colors["secondary"], 2) if self._selected_is_poor else Qt.PenStyle.NoPen)
                painter.drawRoundedRect(zone(lo, hi), self._radius, self._radius)
            painter.setPen(QPen(colors["border"], 1))
            painter.drawLine(QPointF(g, top + row_height), QPointF(right, top + row_height))


class MeanRatingComparison(BarTable):
    """Paired mean-rating bars on a common zero-to-five scale."""

    def _bars(self, painter, area, cell):
        for i, (letter, counts, grey, dimension) in enumerate(
            (("F", cell.f, cell.grey, "Fidelity"), ("Q", cell.q, cell.grey_q, "Quality"))
        ):
            n = rated(counts) if counts is not None else 0
            value = mean(counts) if n and not grey else None
            line = self.fontMetrics().height()
            y = area.center().y() + (i - 1) * line
            label_width = self.fontMetrics().horizontalAdvance("F 5.00") + 6
            label = f"{letter} {value:.2f}" if value is not None else f"{letter} —"
            painter.setPen(self.colors["text"] if value is not None else self.colors["secondary"])
            painter.drawText(QRectF(area.left(), y, label_width, line), Qt.AlignmentFlag.AlignVCenter, label)
            bar = QRectF(area.left() + label_width, y + line * 0.2, max(1, area.width() - label_width), line * 0.6)
            painter.fillRect(bar, self.colors["border"])
            if value is not None:
                painter.fillRect(
                    QRectF(bar.left(), bar.top(), bar.width() * value / 5, bar.height()), shades(dimension)[4]
                )


class CallTimeTrend(RangeTrend):
    """Observed backend duration by steps, aligned with the rating chart's x-axis.

    The navy interval is selected by ratings, not by timing. Missing timings
    break the line; no estimate is drawn for an unobserved step.
    """

    def set_points(self, points, steps, band=None, step=0):
        by_step = {point.values[0]: point for point in points}
        self.axis_title = "Sampling steps"
        self.set_band(band)
        series = Series("Backend call time", self.colors["secondary"])
        for x in sorted(set(steps)):
            point = by_step.get(x)
            duration = point.evidence.duration if point is not None else None
            n = point.evidence.timed_attempts if point is not None and duration is not None else 0
            tip = f"{x:g} steps · {duration:.2f} s/call · {n:,} timed attempts" if duration is not None else ""
            series.points.append((x, duration, n, duration is None, point.key if n else None, tip))
        self.set_data([series], sorted(set(steps)), "No recorded call times", step=step)

    def _maximum(self):
        highest = max(
            (value for series in self.series for _, value, _, _, _, _ in series.points if value is not None),
            default=0,
        )
        if highest <= 0:
            return 1.0
        # Round upwards to a readable four-interval seconds axis with label headroom.
        magnitude = 10 ** math.floor(math.log10(highest / 4))
        interval = next(
            (multiple * magnitude for multiple in (1, 2, 2.5, 5, 10) if multiple * magnitude > highest / 4),
            10 * magnitude,
        )
        return interval * 4

    def _y(self, value):
        area = self._area()
        return area.bottom() - area.height() * value / self._maximum()

    def rect_of(self, key):
        for series in self.series:
            for x, value, _n, gap, point_key, _tip in series.points:
                if point_key == key and value is not None and not gap:
                    return QRectF(self._x(x) - 6, self._y(value) - 6, 12, 12)
        return None

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors, g = self.colors, self._gutter
        line = self.fontMetrics().height()
        area = self._area()
        painter.setPen(colors["text"])
        painter.drawText(
            QRectF(g, 0, self.width() - 2 * g, 2 * line),
            Qt.AlignmentFlag.AlignVCenter,
            "Average call time (s)",
        )
        if not self.xs or not any(
            value is not None for series in self.series for _, value, _, _, _, _ in series.points
        ):
            painter.setPen(colors["secondary"])
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter, "No recorded call times")
            return
        if self._band is not None:
            low, high = self._band
            if min(self.xs) <= low < high <= max(self.xs):
                painter.fillRect(
                    QRectF(self._x(low), area.top(), self._x(high) - self._x(low), area.height()),
                    colors["selection"],
                )
        maximum = self._maximum()
        for i in range(5):
            value = maximum * i / 4
            y = self._y(value)
            painter.setPen(QPen(colors["border"], 1))
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            painter.setPen(colors["secondary"])
            painter.drawText(
                QRectF(0, y - line / 2, area.left() - g, line),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{value:.3g}",
            )
        previous = None
        previous_x = None
        value_right = -1.0
        tick_right = -1.0
        for x, value, _n, gap, key, _tip in self.series[0].points:
            px = self._x(x)
            tick = f"{x:g}"
            tick_width = self.fontMetrics().horizontalAdvance(tick) + g
            tick_rect = QRectF(px - tick_width / 2, area.bottom() + g, tick_width, line)
            if tick_rect.left() > tick_right:
                painter.setPen(colors["secondary"])
                painter.drawText(tick_rect, Qt.AlignmentFlag.AlignCenter, tick)
                tick_right = tick_rect.right()
            if gap or value is None:
                previous = None
                continue
            point = QPointF(px, self._y(value))
            painter.setPen(QPen(colors["secondary"], 2))
            if previous is not None and not self._missing(previous_x, x):
                painter.drawLine(previous, point)
            previous, previous_x = point, x
            painter.setPen(QPen(colors["text"] if key == self.current else colors["secondary"], 2))
            painter.setBrush(colors["secondary"])
            painter.drawEllipse(point, 4, 4)
            label = f"{value:.1f}s"
            width = self.fontMetrics().horizontalAdvance(label) + g
            rect = QRectF(px - width / 2, point.y() - line - 5, width, line)
            if rect.left() > value_right and rect.right() <= self.width():
                painter.setPen(colors["text"])
                painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)
                value_right = rect.right()
        painter.setPen(colors["secondary"])
        painter.drawText(
            QRectF(area.left(), self.height() - 2 * line, area.width(), 2 * line),
            Qt.AlignmentFlag.AlignCenter,
            self.axis_title,
        )
