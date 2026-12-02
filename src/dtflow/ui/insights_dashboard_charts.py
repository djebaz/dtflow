"""Reusable painted chart elements for the design-first Insights dashboard.

The surrounding composition lives in insights_dashboard.ui. The widgets accept
detached presentation data only and use the existing rating palette.
"""

import math
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QLinearGradient, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

from dtflow.core.rating_analysis import mean, rated
from dtflow.core.rating_insights import TOLERANCE
from dtflow.ui.rating_charts import (
    BarTable,
    Series,
    WeightPlot,
    _Hit,
    _text_on,
    mean_color,
    paint_rating_key,
    palette,
    shades,
)
from dtflow.ui.theme import load_tokens


def _pixels(tokens, name):
    return int(tokens[name].removesuffix("px"))


def _marker(painter, shape, center, radius, color, *, hollow=False, outline=None, width=2):
    """Circle (Fidelity) or diamond (Quality): the shape tells the series apart without colour."""
    painter.setPen(QPen(outline or color, width))
    painter.setBrush(Qt.BrushStyle.NoBrush if hollow else color)
    if shape == "diamond":
        r = radius * 1.3
        x, y = center.x(), center.y()
        painter.drawPolygon(QPolygonF([QPointF(x, y - r), QPointF(x + r, y), QPointF(x, y + r), QPointF(x - r, y)]))
    else:
        painter.drawEllipse(center, radius, radius)


def _line_swatch(shape, color):
    def draw(painter, center):
        painter.setPen(QPen(color, 2))
        painter.drawLine(QPointF(center.x() - 9, center.y()), QPointF(center.x() + 9, center.y()))
        _marker(painter, shape, center, 3.0, color)

    return draw


def _dot_swatch(color, *, hollow=False):
    return lambda painter, center: _marker(painter, "circle", center, 3.0, color, hollow=hollow, width=1)


def _zone_swatch(color, *, hollow=False):
    def draw(painter, center):
        painter.setPen(QPen(color, 2) if hollow else Qt.PenStyle.NoPen)
        painter.setBrush(Qt.BrushStyle.NoBrush if hollow else color)
        painter.drawRoundedRect(QRectF(center.x() - 7, center.y() - 4, 14, 8), 4, 4)

    return draw


def _legend(painter, color, rect, items):
    """One row of (swatch | None, text) items; items that do not fit are dropped, never wrapped."""
    metrics = painter.fontMetrics()
    x = rect.left()
    for swatch, text in items:
        indent = 22 if swatch else 0
        width = indent + metrics.horizontalAdvance(text)
        if x + width > rect.right():
            break
        if swatch:
            swatch(painter, QPointF(x + 9, rect.center().y()))
        painter.setPen(color)
        painter.drawText(QRectF(x + indent, rect.top(), width, rect.height()), Qt.AlignmentFlag.AlignVCenter, text)
        x += width + 14


class RangeTrend(WeightPlot):
    """Rating trend over observed values only.

    Points below the minimum rated sample are hollow and joined dashed, the supported best range is a neutral
    band (not a rating colour), and every x value carries its rated counts."""

    def __init__(self, parent=None):
        super().__init__(parent)
        tokens = load_tokens()
        self._gutter = _pixels(tokens, "size.workspaceGutter")
        self._radius = _pixels(tokens, "size.radiusSm")
        line = self.fontMetrics().height()
        self.TOP = 2 * line + self._gutter
        self.BOTTOM = 4 * line + self._gutter  # tick labels, counts and the axis title
        self.band = None
        self.minimum = 1
        self.size_by_count = True
        self._band_fill = QColor(self.colors["secondary"])
        self._band_fill.setAlpha(48)
        # Designer chart hosts own the dashboard height, not the original WeightPlot minimum.
        self.setMinimumHeight(0)

    def configure(self, axis_title, band, minimum):
        """Set the axis title, best-range bounds and minimum sample; the next set_data repaints."""
        self.axis_title, self.band, self.minimum = axis_title, band, minimum

    def _marker_radius(self, count):
        return min(7.0, 2.5 + 0.35 * count**0.5)

    def _notes(self):
        """Counts shown under each x tick, aligned with ``self.xs``."""
        return [
            "n=" + "/".join(f"{point[2]:,}" for point in column)
            for column in zip(*(s.points for s in self.series), strict=True)
        ]

    def _band_rect(self, area):
        if self.band is None or not self.xs:
            return None
        low, high = self.band
        if not min(self.xs) <= low < high <= max(self.xs):
            return None
        return QRectF(self._x(low), area.top(), self._x(high) - self._x(low), area.height())

    def _legend_items(self):
        items = [(_line_swatch(s.marker, s.color), s.name) for s in self.series]
        # The band note comes first: it is dropped last when the row is narrow, and the band is unexplained without it.
        if self._band_rect(self._area()) is not None:
            items.append((_zone_swatch(self._band_fill), f"Within {TOLERANCE:.2f}★ of best"))
        if any(point[2] < self.minimum for s in self.series for point in s.points if point[1] is not None):
            items.append((_dot_swatch(self.colors["secondary"], hollow=True), f"Under {self.minimum} ratings"))
        items.append((None, "Larger = more ratings"))
        return items

    def _paint_frame(self, painter, area, rows):
        """Legend row, best-range band, horizontal grid with labels; ``rows`` = (y, label)."""
        colors, g = self.colors, self._gutter
        _legend(painter, colors["text"], QRectF(area.left(), 0, area.width(), self.TOP - g), self._legend_items())
        band = self._band_rect(area)
        if band is not None:
            painter.fillRect(band, self._band_fill)
        line = painter.fontMetrics().height()
        for y, label in rows:
            painter.setPen(QPen(colors["border"], 1))
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            painter.setPen(colors["secondary"])
            painter.drawText(
                QRectF(0, y - line / 2, area.left() - g, line),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                label,
            )
        return band

    def _paint_axis(self, painter, area):
        """X tick labels with their counts (skipped when they would overlap) and the axis title."""
        colors, g = self.colors, self._gutter
        metrics = painter.fontMetrics()
        line = metrics.height()
        painter.setPen(colors["secondary"])
        right = -1.0
        slot = metrics.horizontalAdvance("n=0000/0000")  # one thinning rule, so paired plots show the same ticks
        for x, label, note in zip(self.xs, self.labels, self._notes(), strict=True):
            width = max(metrics.horizontalAdvance(label), metrics.horizontalAdvance(note), slot) + g
            left = self._x(x) - width / 2
            if left <= right:
                continue
            top = area.bottom() + g / 2
            painter.drawText(QRectF(left, top, width, line), Qt.AlignmentFlag.AlignCenter, label)
            painter.drawText(QRectF(left, top + line, width, line), Qt.AlignmentFlag.AlignCenter, note)
            right = left + width
        painter.drawText(
            QRectF(area.left(), self.height() - 2 * line, area.width(), line),
            Qt.AlignmentFlag.AlignCenter,
            self.axis_title,
        )

    def _paint_band_label(self, painter, area, band):
        """The band's bounds, only when the chip fits without covering data."""
        if band is None:
            return
        text = f"Best range: {self.band[0]:g}–{self.band[1]:g}"
        metrics, g = painter.fontMetrics(), self._gutter
        width, height = metrics.horizontalAdvance(text) + 2 * g, metrics.height() + g
        if width > area.width() or height + g > area.height():
            return
        left = max(area.left(), min(band.center().x() - width / 2, area.right() - width))
        rect = QRectF(left, area.bottom() - height - g, width, height)
        if any(
            value is not None and not gap and self._y(value) >= rect.top() - g
            for series in self.series
            for _x, value, _n, gap, _key, _tip in series.points
        ):
            return  # the headline above the chart keeps the range visible
        painter.setBrush(self.colors["surface"])
        painter.setPen(QPen(self.colors["borderStrong"], 1))
        painter.drawRoundedRect(rect, self._radius, self._radius)
        painter.setPen(self.colors["text"])
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors = self.colors
        if not self.xs:
            painter.setPen(colors["secondary"])
            painter.drawText(QRectF(6, 0, self.width() - 12, 40), Qt.AlignmentFlag.AlignVCenter, self.empty)
            return
        area = self._area()
        band = self._paint_frame(painter, area, [(self._y(level), str(level)) for level in range(1, 6)])
        self._paint_axis(painter, area)
        for series in self.series:
            previous = None
            bridged = False
            for x, value, n, gap, _key, _tip in series.points:
                if gap or value is None:
                    # Nothing rated here: a tick on the axis, and the line continues dashed across it.
                    bridged = previous is not None
                    painter.setPen(QPen(colors["borderStrong"], 2))
                    painter.drawLine(QPointF(self._x(x), area.bottom() - 6), QPointF(self._x(x), area.bottom()))
                    continue
                point, weak = QPointF(self._x(x), self._y(value)), n < self.minimum
                if previous is not None:
                    dashed = bridged or weak or previous[1] or self._missing(previous[2], x)
                    painter.setPen(QPen(series.color, 2, Qt.PenStyle.DashLine if dashed else Qt.PenStyle.SolidLine))
                    painter.drawLine(previous[0], point)
                previous, bridged = (point, weak, x), False
        for series in reversed(self.series):  # Fidelity last: its circles stay visible over Quality's diamonds
            for x, value, n, gap, key, _tip in series.points:
                if not gap and value is not None:
                    _marker(
                        painter,
                        series.marker,
                        QPointF(self._x(x), self._y(value)),
                        self._marker_radius(n),
                        series.color,
                        hollow=n < self.minimum,
                        outline=colors["text"] if key is not None and key == self.current else None,
                    )
        self._paint_band_label(painter, area, band)


class RatingHistogram(QWidget):
    """Five rated proportions; shared percent scale allows F/Q comparison."""

    def __init__(self, dimension, parent=None):
        super().__init__(parent)
        self.dimension = dimension
        self.colors = palette()
        self._shades = shades(dimension)
        self._gutter = _pixels(load_tokens(), "size.workspaceGutter")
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
        title = f"{self.dimension} · n={total:,}"
        if total >= self._minimum:
            title = f"{self.dimension} · mean {mean(self._counts):.2f} · n={total:,}"
        painter.setPen(colors["text"])
        painter.drawText(QRectF(g, 0, self.width() - 2 * g, 2 * line), Qt.AlignmentFlag.AlignCenter, title)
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
            painter.setPen(QPen(colors["borderStrong"], 1))  # keeps the dark low-star bars visible
            painter.drawRect(bar.adjusted(0.5, 0.5, -0.5, -0.5))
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
    """Responsive recommendation cards on one shared weight scale, with a one-line key underneath."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = ()
        tokens = load_tokens()
        self._gutter = _pixels(tokens, "size.workspaceGutter")
        self._radius = _pixels(tokens, "size.panelRadius")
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
        # Fonts are fixed for the widget's life: measure once, not on every hit test and paint.
        self._line_heights = tuple(QFontMetrics(font).height() for font in (self._heading, self._metric, self._small))
        heading, metric, small = self._line_heights
        self._card_height = heading + 2 * metric + 7 * small + 5 * self._gutter
        self.setAccessibleName("Top performing LoRAs")

    def set_rows(self, rows):
        # key, name, context, best bounds, observed marks, poor runs,
        # supported count, F, Q, ranking evidence, tooltip
        self.rows = tuple(rows)
        self._fit()
        self.update()

    def _columns(self):
        return min(4, max(1, (self.width() + self._gutter) // (300 + self._gutter)))

    def _grid_rows(self):
        return max(1, math.ceil(len(self.rows) / self._columns()))

    def _fit(self):
        g = self._gutter
        count = self._grid_rows()
        height = count * (self._card_height + g) + g + self._line_heights[2] + g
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
        height = self._card_height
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
        heading, metric, small = self._line_heights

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
            k * tick_step
            for k in range(math.ceil(low / tick_step), math.floor(high / tick_step) + 1)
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

            def line(value, height, font, color, left=left, width=width):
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
            line(
                f"{lo:g}" if lo == hi else f"{lo:g}–{hi:g}",
                metric,
                self._metric,
                self._poor if best_is_poor else colors["text"],
            )
            observed_low, observed_high = marks[0][0], marks[-1][0]

            def x(value, left=left, width=width):
                return left + 4 + max(1, width - 8) * ((value - low) / (high - low) if high != low else 0.5)

            y = top + g
            painter.setPen(QPen(colors["borderStrong"], 1))
            painter.drawLine(QPointF(x(low), y), QPointF(x(high), y))

            def zone_rect(first, last, left=left, right=right, width=width, y=y):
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
                if state != "poor":
                    _marker(
                        painter,
                        "circle",
                        QPointF(x(value), y),
                        2,
                        colors["secondary"],
                        hollow=state == "unknown",
                        outline=colors["secondary"] if state == "unknown" else colors["text"],
                        width=1,
                    )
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

            def tick_label(value, metrics=metrics, left=left, right=right, top=top):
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
            observed = f"{observed_low:g}–{observed_high:g}" if observed_low != observed_high else f"{observed_low:g}"
            line(f"Tested: {observed}", small, self._small, colors["secondary"])
            text(f"F {f}", QRectF(left, top, width / 2, metric), self._metric, self._fidelity)
            text(f"Q {q}", QRectF(left + width / 2, top, width / 2, metric), self._metric, self._quality)
            top += metric
            line(evidence, small, self._small, colors["secondary"])
            line(f"{len(marks)} weights · {supported} rated enough", small, self._small, colors["secondary"])
            poor_text = ", ".join(f"{a:g}" if a == b else f"{a:g}–{b:g}" for a, b in poor_runs)
            line(
                f"Poor weights: {poor_text}" if poor_text else "No poor weights found",
                small,
                self._small,
                self._poor if poor_text else colors["secondary"],
            )

        painter.setFont(self._small)
        _legend(
            painter,
            colors["secondary"],
            QRectF(g, g + self._grid_rows() * (self._card_height + g), self.width() - 2 * g, small),
            (
                (_zone_swatch(colors["accent"]), "Best weight or range"),
                (_zone_swatch(self._poor), "Poor: mean ≤2★"),
                (_dot_swatch(colors["secondary"], hollow=True), "Too few ratings"),
                (_dot_swatch(colors["secondary"]), "Other tested weight"),
            ),
        )


@dataclass(frozen=True, slots=True)
class WeightSetMark:
    """One tested weight vector: its score under the ranking metric (None below the minimum), size and text."""

    key: tuple
    vector: tuple
    score: float | None
    count: int
    tip: str


class WeightSetMap(_Hit):
    """Every tested weight set drawn on one weight axis per LoRA.

    A mark is coloured by the set's score on the shared rating ramp (scaled to the scores shown), sized by its
    rated count and hollow below the minimum. Hovering a mark emphasises that set on every axis; hovering an axis
    snaps to the nearest tested weight and emphasises the best set that uses it, the other sets with that weight
    staying visible and the rest dimmed."""

    emphasized = Signal(object, object)  # (primary key, secondary keys), for the linked list
    LANE = 8
    MAX_LANES = 4

    def __init__(self, parent=None):
        super().__init__(parent)
        tokens = load_tokens()
        self._gutter = _pixels(tokens, "size.workspaceGutter")
        self._head = self.fontMetrics().height()
        self.names: tuple = ()
        self.marks: tuple[WeightSetMark, ...] = ()
        self.metric_name = ""
        self._hover = None
        self._low, self._high = 0.0, 1.5
        self._score_range = (1.0, 5.0)
        self._max_count = 1
        self._min_count = 1
        self._lane: dict = {}
        self._rows: list[float] = []
        self.minimum = 1
        self._best_at: list[dict] = []  # per LoRA row: weight -> (best score or None, number of sets)
        self.setAccessibleName("Tested weight sets on each LoRA's weight axis")

    def set_data(self, names, marks, metric: str, minimum: int = 1) -> None:
        self.minimum = minimum
        self.names, self.marks, self.metric_name = tuple(names), tuple(marks), metric
        self._hover = None
        keys = {m.key for m in self.marks}
        if self.current not in keys:
            self.current = None
        values = [v for m in self.marks for v in m.vector]
        self._low = min(0.0, math.floor(min(values) * 4) / 4) if values else 0.0
        self._high = max(1.5, math.ceil(max(values) * 4) / 4) if values else 1.5
        scores = [m.score for m in self.marks if m.score is not None]
        self._score_range = (min(scores), max(scores)) if scores else (1.0, 5.0)
        self._max_count = max((m.count for m in self.marks), default=1) or 1
        self._min_count = min((m.count for m in self.marks), default=1)
        self._lane, self._rows, self._best_at = {}, [], []
        for i in range(len(self.names)):
            groups: dict = {}
            for m in self.marks:
                groups.setdefault(m.vector[i], []).append(m.key)
            lanes = 1
            for same in groups.values():
                used = min(len(same), self.MAX_LANES)
                lanes = max(lanes, used)
                for index, key in enumerate(same):
                    self._lane[(i, key)] = (index % self.MAX_LANES, used)
            self._rows.append(max(2 * self._head, (lanes - 1) * self.LANE + 2 * 7 + self._gutter) + self._head)
            self._best_at.append({})
            for value, same in groups.items():
                scored = [m.score for m in self.marks if m.vector[i] == value and m.score is not None]
                self._best_at[i][value] = (max(scored, default=None), len(same))
        self.setMinimumHeight(int(3 * self._gutter + 2 * self._head + sum(self._rows)) if self.marks else 0)
        self.setVisible(bool(self.marks))
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        return self.minimumSize()

    # geometry -------------------------------------------------------------------------------------------------
    def _frame(self):
        g, metrics = self._gutter, self.fontMetrics()
        label = min(max((metrics.horizontalAdvance(n) for n in self.names), default=0) + g, self.width() * 0.3)
        left, right = g + label + g, self.width() - 2 * g
        tops, y = [], g + self._head
        for height in self._rows:
            tops.append((y, y + height))
            y += height
        return left, max(left + 1, right), tops, y

    def _x(self, value, left, right):
        return left + (right - left) * (value - self._low) / (self._high - self._low)

    def _center(self, row, mark, left, right, tops):
        lane, used = self._lane[(row, mark.key)]
        top, bottom = tops[row]
        return QPointF(
            self._x(mark.vector[row], left, right),
            (top + bottom - self._head) / 2 + (lane - (used - 1) / 2) * self.LANE,
        )

    def _level(self, mark):
        """0 (worst shown) to 1 (best shown): the set's place in the scores on the map."""
        low, high = self._score_range
        return 1.0 if high <= low else (mark.score - low) / (high - low)

    def _radius(self, mark):
        if self._min_count == self._max_count:  # size only says something where the counts really differ
            return 5.0
        return 3.0 + 3.0 * (mark.count / self._max_count) ** 0.5

    def _ramp(self, t):
        """The rating ramp, darker towards the poor end and lighter towards the best, so lightness also ranks."""
        return mean_color(self.colors, 1 + 4 * t).lighter(int(55 + 120 * t))

    def _color(self, mark):
        if mark.score is None:
            return self.colors["secondary"]
        return self._ramp(self._level(mark))

    # interaction ----------------------------------------------------------------------------------------------
    def keys(self):
        return [m.key for m in self.marks]

    def select(self, key) -> None:
        self.setAccessibleDescription(next((m.tip for m in self.marks if m.key == key), ""))
        super().select(key)

    def emphasize(self, primary, secondary=()) -> None:
        """Emphasise sets from outside (the linked list); does not emit ``emphasized``."""
        self._hover = (primary, frozenset(secondary)) if primary is not None else None
        self.update()

    def _probe(self, point):
        if not self.marks:
            return None
        left, right, tops, _ = self._frame()
        for i, (top, bottom) in enumerate(tops):
            if not top <= point.y() < bottom:
                continue
            near = []
            for m in self.marks:
                c = self._center(i, m, left, right, tops)
                distance = math.hypot(c.x() - point.x(), c.y() - point.y())
                if distance <= self._radius(m) + 3:
                    near.append((distance, -(m.score if m.score is not None else 0), m))
            if near:
                mark = min(near, key=lambda item: item[:2])[2]
                return mark.key, frozenset(), mark.tip
            if not left - self._gutter <= point.x() <= right + self._gutter:
                return None
            nearest = min({m.vector[i] for m in self.marks}, key=lambda v: abs(self._x(v, left, right) - point.x()))
            same = [m for m in self.marks if m.vector[i] == nearest]
            best = next((m for m in same if m.score is not None), same[0])  # marks are best first
            tip = (
                f"Best set with {self.names[i]} at {nearest:g} ({len(same)} "
                f"{'set shares' if len(same) == 1 else 'sets share'} this weight)\n{best.tip}"
            )
            return best.key, frozenset(m.key for m in same) - {best.key}, tip
        return None

    def hit(self, point):
        found = self._probe(point)
        return None if found is None else (found[0], found[2])

    def mouseMoveEvent(self, event):
        found = self._probe(event.position())
        state = (found[0], found[1]) if found else None
        if state != self._hover:
            self._hover = state
            self.update()
            self.emphasized.emit(*(state or (None, frozenset())))

    def leaveEvent(self, event):
        if self._hover is not None:
            self._hover = None
            self.update()
            self.emphasized.emit(None, frozenset())
        super().leaveEvent(event)

    # painting -------------------------------------------------------------------------------------------------
    def paintEvent(self, _event):
        if not self.marks:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors, g, head = self.colors, self._gutter, self._head
        left, right, tops, bottom = self._frame()
        state = self._hover if self._hover is not None else ((self.current, frozenset()) if self.current else None)
        primary, secondary = state if state else (None, frozenset())
        step = 0.5
        painter.setPen(colors["secondary"])
        for tick in range(math.ceil(self._low / step), math.floor(self._high / step) + 1):
            value = tick * step
            x = self._x(value, left, right)
            painter.drawText(
                QRectF(x - 20, g, 40, head), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine, f"{value:g}"
            )
            painter.setPen(QPen(colors["border"], 1))
            painter.drawLine(QPointF(x, g + head), QPointF(x, bottom))
            painter.setPen(colors["secondary"])
        for i, (top, low_edge) in enumerate(tops):
            middle = (top + low_edge) / 2
            painter.setPen(colors["text"])
            name = painter.fontMetrics().elidedText(self.names[i], Qt.TextElideMode.ElideRight, int(left - 2 * g))
            painter.drawText(QRectF(g, top, left - 2 * g, low_edge - top), Qt.AlignmentFlag.AlignVCenter, name)
            painter.setPen(QPen(colors["borderStrong"], 1))
            painter.drawLine(QPointF(self._x(self._low, left, right), middle), QPointF(right, middle))
        # best last, so the strongest sets stay on top of the weaker ones
        order = sorted(self.marks, key=lambda m: (m.score is not None, m.score or 0.0, m.count))
        order.sort(key=lambda m: m.key == primary or m.key in secondary)
        for mark in order:
            if mark.key == primary:
                continue
            dim = state is not None and mark.key not in secondary
            self._mark(painter, mark, left, right, tops, dim=dim)
        chosen = next((m for m in self.marks if m.key == primary), None)
        if chosen is None and state is None:  # by default only the best set's line, dimmed
            chosen = next((m for m in self.marks if m.score is not None), None)
            faint = True
        else:
            faint = False
        if chosen is not None:
            points = [self._center(i, chosen, left, right, tops) for i in range(len(self.names))]
            line = QColor(colors["text"])
            line.setAlpha(90 if faint else 255)
            painter.setPen(QPen(line, 1 if faint else 1.5))
            for a, b in zip(points, points[1:], strict=False):
                painter.drawLine(a, b)
            if not faint:
                self._mark(painter, chosen, left, right, tops, ring=True)
        self._value_labels(painter, left, right, tops)
        painter.setFont(self.font())
        self._legend(painter, QRectF(g, bottom + g, self.width() - 2 * g, head))

    def _value_labels(self, painter, left, right, tops):
        """Under each tested weight: its best score and number of sets, where they fit without touching."""
        small = QFont(self.font())
        small.setPointSizeF(small.pointSizeF() * 0.85)
        painter.setFont(small)
        painter.setPen(self.colors["secondary"])
        metrics = painter.fontMetrics()
        for i, (_top, bottom) in enumerate(tops):
            edge = -1e9
            for value in sorted(self._best_at[i]):
                best, count = self._best_at[i][value]
                text = (
                    f"best {best:.1f} · {count} {'set' if count == 1 else 'sets'}"
                    if best is not None
                    else (f"{count} {'set' if count == 1 else 'sets'}")
                )
                width = metrics.horizontalAdvance(text)
                x = self._x(value, left, right)
                if x - width / 2 > edge + 6 and x - width / 2 >= 0 and x + width / 2 <= self.width():
                    backing = QRectF(x - width / 2 - 2, bottom - self._head, width + 4, self._head)
                    painter.fillRect(backing, self.colors["canvas"])  # the best-set line never runs through the text
                    painter.drawText(
                        QRectF(x - width / 2, bottom - self._head, width, self._head),
                        Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine,
                        text,
                    )
                    edge = x + width / 2
        painter.setFont(self.font())

    def _mark(self, painter, mark, left, right, tops, *, dim=False, ring=False):
        color = QColor(self._color(mark))
        if dim:
            color.setAlpha(70)
        radius = self._radius(mark)
        hollow = mark.score is None
        for i in range(len(self.names)):
            center = self._center(i, mark, left, right, tops)
            if ring:
                painter.setPen(QPen(self.colors["text"], 2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawEllipse(center, radius + 3, radius + 3)
            halo = None
            if not hollow:  # a thin light outline keeps neighbouring and overlapping dots apart
                halo = QColor(self.colors["text"])
                halo.setAlpha(40 if dim else 150)
            _marker(painter, "circle", center, radius, color, hollow=hollow, outline=halo, width=2 if hollow else 1)

    def _legend(self, painter, rect):
        low, high = self._score_range
        metrics = painter.fontMetrics()
        painter.setPen(self.colors["secondary"])
        x = rect.left()
        title = f"{self.metric_name}:"
        painter.drawText(QRectF(x, rect.top(), 400, rect.height()), Qt.AlignmentFlag.AlignVCenter, title)
        x += metrics.horizontalAdvance(title) + 6
        low_text, high_text = f"{low:.2f}★", f"{high:.2f}★"
        painter.drawText(QRectF(x, rect.top(), 400, rect.height()), Qt.AlignmentFlag.AlignVCenter, low_text)
        x += metrics.horizontalAdvance(low_text) + 6
        ramp = QLinearGradient(x, 0, x + 72, 0)
        for stop in range(5):
            ramp.setColorAt(stop / 4, self._ramp(stop / 4))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(ramp)
        painter.drawRoundedRect(QRectF(x, rect.center().y() - 4, 72, 8), 4, 4)
        x += 72 + 6
        painter.setPen(self.colors["secondary"])
        painter.drawText(QRectF(x, rect.top(), 400, rect.height()), Qt.AlignmentFlag.AlignVCenter, high_text)
        x += metrics.horizontalAdvance(high_text) + 14
        _legend(
            painter,
            self.colors["secondary"],
            QRectF(x, rect.top(), max(0.0, rect.right() - x), rect.height()),
            (
                (
                    _dot_swatch(self.colors["secondary"], hollow=True),
                    f"Below the minimum of {self.minimum}: not ranked",
                ),
                (_dot_swatch(self.colors["secondary"]), "Larger = more ratings"),
            ),
        )


class WeightSetGrid(WeightSetMap):
    """Alternative to the dot map: one row per LoRA, one column per observed weight.

    A cell is coloured by the best score among the sets using that LoRA at that weight and says how many sets
    share it; an untested weight is empty. The emphasised set is a ring in one cell per row."""

    def set_data(self, names, marks, metric: str, minimum: int = 1) -> None:
        super().set_data(names, marks, metric, minimum)
        self._values = sorted({v for m in self.marks for v in m.vector})
        self._rows = [2 * self._head + 2 * self._gutter] * len(self.names)
        self.setMinimumHeight(int(3 * self._gutter + 2 * self._head + sum(self._rows)) if self.marks else 0)

    def _cell(self, row, value, left, right, tops):
        width = (right - left) / max(1, len(self._values))
        column = self._values.index(value)
        top, bottom = tops[row]
        return QRectF(left + column * width + 3, top + 3, width - 6, bottom - top - 6)

    def _center(self, row, mark, left, right, tops):
        return self._cell(row, mark.vector[row], left, right, tops).center()

    def _probe(self, point):
        if not self.marks or not self._values:
            return None
        left, right, tops, _ = self._frame()
        for i, (top, bottom) in enumerate(tops):
            if not (top <= point.y() < bottom and left <= point.x() < right):
                continue
            value = self._values[
                min(int((point.x() - left) / ((right - left) / len(self._values))), len(self._values) - 1)
            ]
            same = [m for m in self.marks if m.vector[i] == value]
            if not same:
                return None
            best = next((m for m in same if m.score is not None), same[0])  # marks are best first
            tip = (
                f"Best set with {self.names[i]} at {value:g} ({len(same)} "
                f"{'set shares' if len(same) == 1 else 'sets share'} this weight)\n{best.tip}"
            )
            return best.key, frozenset(m.key for m in same) - {best.key}, tip
        return None

    def paintEvent(self, _event):
        if not self.marks:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors, g, head = self.colors, self._gutter, self._head
        left, right, tops, bottom = self._frame()
        state = self._hover if self._hover is not None else ((self.current, frozenset()) if self.current else None)
        primary, secondary = state if state else (None, frozenset())
        chosen = next((m for m in self.marks if m.key == primary), None)
        faint = chosen is None and state is None
        if faint:  # by default only the best set, dimmed
            chosen = next((m for m in self.marks if m.score is not None), None)
        width = (right - left) / max(1, len(self._values))
        painter.setPen(colors["secondary"])
        for column, value in enumerate(self._values):
            painter.drawText(
                QRectF(left + column * width, g, width, head),
                Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine,
                f"{value:g}",
            )
        for i, (top, low_edge) in enumerate(tops):
            painter.setPen(colors["text"])
            name = painter.fontMetrics().elidedText(self.names[i], Qt.TextElideMode.ElideRight, int(left - 2 * g))
            painter.drawText(QRectF(g, top, left - 2 * g, low_edge - top), Qt.AlignmentFlag.AlignVCenter, name)
            for value in self._values:
                best, count = self._best_at[i].get(value, (None, 0))
                if not count:
                    continue
                cell = self._cell(i, value, left, right, tops)
                lit = state is None or any(
                    m.vector[i] == value and (m.key == primary or m.key in secondary) for m in self.marks
                )
                if best is None:
                    painter.setPen(QPen(colors["secondary"], 1))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    text_color = colors["secondary"]
                else:
                    fill = self._ramp(self._level_of(best))
                    if not lit:
                        fill.setAlpha(70)
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(fill)
                    text_color = _text_on(fill) if lit else colors["secondary"]
                painter.drawRoundedRect(cell, 4, 4)
                painter.setPen(text_color)
                sets = f"{count} {'set' if count == 1 else 'sets'}"
                painter.drawText(
                    cell,
                    Qt.AlignmentFlag.AlignCenter,
                    f"best {best:.1f}\n{sets}" if best is not None else f"not ranked\n{sets}",
                )
        if chosen is not None:
            points = [self._cell(i, chosen.vector[i], left, right, tops) for i in range(len(self.names))]
            line = QColor(colors["text"])
            line.setAlpha(110 if faint else 255)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            for cell in points:
                painter.setPen(QPen(line, 2))
                painter.drawRoundedRect(cell.adjusted(-1, -1, 1, 1), 4, 4)
            painter.setPen(QPen(line, 1.5))
            for a, b in zip(points, points[1:], strict=False):
                painter.drawLine(QPointF(a.center().x(), a.bottom() + 1), QPointF(b.center().x(), b.top() - 1))
        painter.setFont(self.font())
        self._legend(painter, QRectF(g, bottom + g, self.width() - 2 * g, head))

    def _level_of(self, score):
        low, high = self._score_range
        return 1.0 if high <= low else (score - low) / (high - low)


class DistributionTable(BarTable):
    """Rows of text and framed F/Q rating bars; the bar column's header is the rating key."""

    OUTLINE = True

    def _paint_headers(self, painter, columns):
        super()._paint_headers(painter, columns[:-1])
        x, width = columns[-1]
        paint_rating_key(painter, QRectF(x, 0, width - 8, self.HEAD), self.colors)


class MeanRatingComparison(BarTable):
    """Paired mean-rating bars on the one-to-five scale every other rating chart uses."""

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
                    QRectF(bar.left(), bar.top(), bar.width() * (value - 1) / 4, bar.height()), shades(dimension)[4]
                )


class CallTimeTrend(RangeTrend):
    """Observed backend duration by steps, aligned with the rating chart's x-axis.

    The shaded interval is selected by ratings, not by timing. Missing timings
    break the line; no estimate is drawn for an unobserved step.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._ceiling = 1.0

    def set_points(self, points, steps, band=None, step=0):
        by_step = {point.values[0]: point for point in points}
        xs = sorted(set(steps))
        series = Series("Backend call time", self.colors["secondary"])
        for x in xs:
            point = by_step.get(x)
            duration = point.evidence.duration if point is not None else None
            n = point.evidence.timed_attempts if point is not None and duration is not None else 0
            tip = f"{x:g} steps · {duration:.2f} s/call · {n:,} timed attempts" if duration is not None else ""
            series.points.append((x, duration, n, duration is None, point.key if n else None, tip))
        self._ceiling = self._nice_ceiling(max((p[1] for p in series.points if p[1] is not None), default=0))
        self.configure("Sampling steps", band, 1)
        self.set_data([series], xs, "No recorded call times", step=step)

    @staticmethod
    def _nice_ceiling(highest):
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
        return area.bottom() - area.height() * value / self._ceiling

    def _notes(self):
        return [f"n={point[2]:,}" if point[2] else "" for point in self.series[0].points]

    def _legend_items(self):
        items = [(None, "Average call time (s)")]
        if self._band_rect(self._area()) is not None:
            items.append((_zone_swatch(self._band_fill), "Best-rated range"))
        return items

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
        if not self.xs or not any(point[1] is not None for point in self.series[0].points):
            painter.setPen(colors["secondary"])
            painter.drawText(area, Qt.AlignmentFlag.AlignCenter, "No recorded call times")
            return
        self._paint_frame(
            painter, area, [(self._y(self._ceiling * i / 4), f"{self._ceiling * i / 4:.3g}") for i in range(5)]
        )
        self._paint_axis(painter, area)
        previous = None
        value_right = -1.0
        for x, value, _n, gap, key, _tip in self.series[0].points:
            if gap or value is None:
                previous = None
                continue
            point = QPointF(self._x(x), self._y(value))
            if previous is not None and not self._missing(previous[1], x):
                painter.setPen(QPen(colors["secondary"], 2))
                painter.drawLine(previous[0], point)
            previous = (point, x)
            _marker(
                painter,
                "circle",
                point,
                4,
                colors["secondary"],
                outline=colors["text"] if key == self.current else None,
            )
            label = f"{value:.1f}s"
            width = self.fontMetrics().horizontalAdvance(label) + g
            rect = QRectF(point.x() - width / 2, point.y() - line - 5, width, line)
            if rect.left() > value_right and rect.right() <= self.width():
                painter.setPen(colors["text"])
                painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)
                value_right = rect.right()


class _SizeGlyphs:
    """Mixin: a neutral rectangle per row (width, height, too_few_ratings) in the exact aspect ratio.

    Area follows the pixel count on one scale across rows; hollow = fewer ratings than the minimum."""

    LEADING = 44
    sizes = ()

    def set_sizes(self, sizes):
        self.sizes = tuple(sizes)

    def _glyph(self, painter, index, rect):
        if index >= len(self.sizes):
            return
        w, h, weak = self.sizes[index]
        side = self.ROW - 12
        scale = side * math.sqrt(w * h / max(a * b for a, b, _ in self.sizes)) / max(w, h)
        rw, rh = max(4.0, w * scale), max(4.0, h * scale)
        painter.setPen(QPen(self.colors["secondary"], 1))
        painter.setBrush(Qt.BrushStyle.NoBrush if weak else self.colors["border"])
        painter.drawRect(QRectF(rect.center().x() - rw / 2, rect.center().y() - rh / 2, rw, rh))


class ResolutionMeans(_SizeGlyphs, MeanRatingComparison):
    """Mean-rating bars per resolution."""


class ResolutionDistribution(_SizeGlyphs, DistributionTable):
    """Rating distribution per resolution."""
