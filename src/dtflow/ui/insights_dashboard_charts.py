"""Reusable painted chart elements for the design-first Insights dashboard.

The surrounding composition lives in insights_dashboard.ui. The widgets accept
detached presentation data only and use the existing rating palette.
"""

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import QWidget

from dtflow.ui.rating_charts import WeightPlot, palette, shades
from dtflow.ui.theme import load_tokens


class RangeTrend(WeightPlot):
    """Existing rating trend with a supported observed-run highlight."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._band = None
        self.show_counts = False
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
        text = f"Supported range: {low:g}–{high:g}"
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
        self._maximum = 100
        self.setAccessibleName(f"{dimension} rating distribution")

    @staticmethod
    def common_maximum(*distributions):
        highest = max(
            (100 * count / sum(counts[1:]) for counts in distributions if sum(counts[1:]) for count in counts[1:]),
            default=0,
        )
        return max(10, min(100, 10 * math.ceil(highest / 10)))

    def set_distribution(self, counts, maximum):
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
        if not total:
            painter.setPen(colors["secondary"])
            painter.drawText(QRectF(self.rect()), Qt.AlignmentFlag.AlignCenter, "No ratings")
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
