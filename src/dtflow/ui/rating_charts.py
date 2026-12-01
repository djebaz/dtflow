"""Small custom-painted charts for Analysis. Colours come only from the shared theme tokens."""

from dataclasses import dataclass, field
from functools import cache

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QScrollArea, QToolTip, QWidget

from dtflow.ui.theme import load_tokens

_tokens = cache(load_tokens)  # the palette is read once; painting must not read the file

LEVELS = ("ratingLowMid", "ratingMid", "ratingHighMid", "runStart")  # between accent (1★) and runStart (5★)


def palette() -> dict[str, QColor]:
    tokens = _tokens()
    names = (
        "accent",
        *LEVELS,
        "text",
        "secondary",
        "border",
        "borderStrong",
        "focus",
        "surface",
        "canvas",
        "disabled",
        "selection",
        "selectionBorder",
    )
    return {name: QColor(tokens[f"color.{name}"]) for name in names}


def level_colors(colors: dict[str, QColor]) -> list[QColor]:
    """Index 0 = 1★ (accent blue) … 4 = 5★ (runStart purple): the existing blue-to-purple rating sequence."""
    return [colors["accent"], colors["ratingLowMid"], colors["ratingMid"], colors["ratingHighMid"], colors["runStart"]]


SPLIT_WIDTH = 2.0  # px of the line between poor (1-2★) and the other ratings


def shades(kind: str) -> tuple[QColor, ...]:
    """1★ … 5★ shades of a rating dimension from the theme tokens: ``Fidelity`` (blue) or ``Quality`` (purple)."""
    tokens = _tokens()
    return tuple(QColor(tokens[f"color.rating{kind}{level}"]) for level in range(1, 6))


def mean_color(colors: dict[str, QColor], value: float) -> QColor:
    stops = level_colors(colors)
    position = min(max(value, 1.0), 5.0) - 1.0
    low = min(int(position), 3)
    fraction = position - low
    first, second = stops[low], stops[low + 1]
    return QColor(
        round(first.red() + (second.red() - first.red()) * fraction),
        round(first.green() + (second.green() - first.green()) * fraction),
        round(first.blue() + (second.blue() - first.blue()) * fraction),
    )


def _text_on(color: QColor) -> QColor:
    tokens = _tokens()
    return QColor(tokens["color.onAccent"]) if color.lightness() < 170 else QColor(tokens["color.background"])


def paint_distribution(painter: QPainter, rect: QRectF, counts, colors, *, grey: bool, kind: str = "Fidelity") -> None:
    """Normalized five-level stacked bar of rated outputs; neutral grey when the sample is insufficient."""
    total = sum(counts[1:])
    painter.setPen(Qt.PenStyle.NoPen)
    if total == 0:
        painter.setBrush(colors["border"])
        painter.drawRoundedRect(rect, 2, 2)
        return
    stops = shades(kind)
    x = rect.left()
    last_poor = 2 if counts[2] else 1  # the segment before the poor/other boundary
    separators = []
    for level in (1, 2, 3, 4, 5):
        width = rect.width() * counts[level] / total
        if width <= 0:
            continue
        shade = QColor(colors["borderStrong"]).lighter(100 + (level - 1) * 8) if grey else stops[level - 1]
        painter.setBrush(shade)
        painter.drawRect(QRectF(x, rect.top(), width, rect.height()))
        x += width
        if level == last_poor and x < rect.right() - 1:  # the only separator: bright, in the dimension colour
            separators.append((x, QColor(colors["text"]) if grey else QColor(_tokens()[f"color.rating{kind}Split"])))
    for edge, tone in separators:  # drawn last so the next segment never covers them
        painter.setBrush(tone)
        painter.drawRect(QRectF(round(edge) - SPLIT_WIDTH / 2, rect.top(), SPLIT_WIDTH, rect.height()))


@dataclass(frozen=True, slots=True)
class Cell:
    """One table cell: text, or a pair of fidelity/quality distribution bars."""

    text: str = ""
    f: tuple | None = None
    q: tuple | None = None
    grey: bool = False
    grey_q: bool = False  # the quality bar is judged on its own rated count
    align: str = "left"
    strong: bool = False


@dataclass(frozen=True, slots=True)
class Row:
    key: tuple | None
    cells: tuple[Cell, ...]
    tooltip: str = ""


class _Hit(QWidget):
    """Shared selection and tooltip plumbing: subclasses implement ``hit(point) -> (key, tooltip) | None``."""

    selected = Signal(object)
    activated = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.colors = palette()
        self.current = None
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def hit(self, point: QPointF):
        return None

    def select(self, key) -> None:
        self.current = key
        self.update()

    def keys(self) -> list:
        """Selectable keys in reading order, for keyboard navigation."""
        return []

    def rect_of(self, key) -> QRectF | None:
        """Where ``key`` is drawn, so keyboard selection can scroll it into view."""
        return None

    def _reveal(self) -> None:
        rect = self.rect_of(self.current)
        if rect is None:
            return
        parent = self.parentWidget()
        while parent is not None:
            if isinstance(parent, QScrollArea) and parent.widget() is not None:
                corner = self.mapTo(parent.widget(), rect.topLeft().toPoint())
                parent.ensureVisible(corner.x() + int(rect.width() / 2), corner.y() + int(rect.height() / 2), 40, 40)
            parent = parent.parentWidget()

    def keyPressEvent(self, event):
        keys = [key for key in self.keys() if key is not None]
        step = {Qt.Key.Key_Down: 1, Qt.Key.Key_Right: 1, Qt.Key.Key_Up: -1, Qt.Key.Key_Left: -1}.get(event.key())
        if keys and (step is not None or event.key() in (Qt.Key.Key_Home, Qt.Key.Key_End)):
            index = keys.index(self.current) if self.current in keys else None
            if event.key() == Qt.Key.Key_Home:
                index = 0
            elif event.key() == Qt.Key.Key_End:
                index = len(keys) - 1
            elif index is None:
                index = 0 if step > 0 else len(keys) - 1
            else:
                index = min(max(index + step, 0), len(keys) - 1)
            if keys[index] == self.current:  # at an end: leave the key to the page, which scrolls
                event.ignore()
                return
            self.current = keys[index]
            self.update()
            self._reveal()
            self.selected.emit(self.current)
        elif keys and self.current is not None and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.activated.emit(self.current)
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event):
        found = self.hit(event.position())
        if found is not None and found[0] is not None:
            self.current = found[0]
            self.update()
            self.selected.emit(found[0])

    def mouseDoubleClickEvent(self, event):
        found = self.hit(event.position())
        if found is not None and found[0] is not None:
            self.activated.emit(found[0])

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            found = self.hit(QPointF(event.pos()))  # QHelpEvent has pos(), not position()
            if found is not None and found[1]:
                QToolTip.showText(event.globalPos(), found[1], self)
            else:
                QToolTip.hideText()
                event.ignore()
            return True
        return super().event(event)


class BarTable(_Hit):
    """Rows of text and stacked rating bars (LoRA ranking, term and trigger comparisons)."""

    ROW = 46
    HEAD = 26

    def __init__(self, parent=None):
        super().__init__(parent)
        self.headers: tuple[str, ...] = ()
        self.stretch: tuple[int, ...] = ()
        self.rows: tuple[Row, ...] = ()
        self.empty = ""

    def configure(self, headers: tuple[str, ...], stretch: tuple[int, ...]) -> None:
        self.headers, self.stretch = headers, stretch

    def set_rows(self, rows: tuple[Row, ...], empty: str = "") -> None:
        self.rows, self.empty = rows, empty
        self.setMinimumHeight(self.HEAD + max(1, len(rows)) * self.ROW + 4)
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        return self.minimumSize()

    def _columns(self) -> list[tuple[float, float]]:
        total = sum(self.stretch) or 1
        width = max(1, self.width() - 12)
        x, result = 6.0, []
        for part in self.stretch:
            result.append((x, width * part / total))
            x += width * part / total
        return result

    def keys(self):
        return [row.key for row in self.rows]

    def rect_of(self, key):
        for index, row in enumerate(self.rows):
            if row.key is not None and row.key == key:
                return QRectF(0, self.HEAD + index * self.ROW, self.width(), self.ROW)
        return None

    def hit(self, point):
        index = int((point.y() - self.HEAD) // self.ROW)
        if point.y() < self.HEAD or not 0 <= index < len(self.rows):
            return None
        row = self.rows[index]
        return row.key, row.tooltip

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors, columns = self.colors, self._columns()
        painter.setPen(colors["secondary"])
        for (x, width), text in zip(columns, self.headers, strict=False):
            painter.drawText(QRectF(x, 0, width - 6, self.HEAD), Qt.AlignmentFlag.AlignVCenter, text)
        painter.setPen(QPen(colors["border"], 1))
        painter.drawLine(6, self.HEAD - 1, self.width() - 6, self.HEAD - 1)
        if not self.rows:
            painter.setPen(colors["secondary"])
            painter.drawText(
                QRectF(6, self.HEAD, self.width() - 12, self.ROW), Qt.AlignmentFlag.AlignVCenter, self.empty
            )
            return
        for index, row in enumerate(self.rows):
            top = self.HEAD + index * self.ROW
            if row.key is not None and row.key == self.current:
                painter.setPen(QPen(colors["selectionBorder"], 1))
                painter.setBrush(colors["selection"])
                painter.drawRoundedRect(QRectF(2, top + 1, self.width() - 4, self.ROW - 2), 4, 4)
            for (x, width), cell in zip(columns, row.cells, strict=False):
                area = QRectF(x, top, width - 8, self.ROW)
                if cell.f is not None or cell.q is not None:
                    self._bars(painter, area, cell)
                    continue
                flags = Qt.AlignmentFlag.AlignVCenter | (
                    Qt.AlignmentFlag.AlignRight if cell.align == "right" else Qt.AlignmentFlag.AlignLeft
                )
                font = QFont(painter.font())
                font.setBold(cell.strong)
                painter.setFont(font)
                painter.setPen(colors["disabled"] if cell.grey else colors["text"])
                text = QFontMetrics(font).elidedText(cell.text, Qt.TextElideMode.ElideRight, int(area.width()))
                painter.drawText(area, flags | Qt.TextFlag.TextSingleLine, text)
                font.setBold(False)
                painter.setFont(font)

    def _bars(self, painter, area, cell) -> None:
        painter.setPen(self.colors["secondary"])
        for offset, letter, counts, grey, kind in (
            (9, "F", cell.f, cell.grey, "Fidelity"),
            (25, "Q", cell.q, cell.grey_q, "Quality"),
        ):
            painter.setPen(shades(kind)[4].lighter(150))  # the dimension's own colour, lightened to read on dark
            painter.drawText(
                QRectF(area.left(), area.top() + offset - 3, 12, 14), Qt.AlignmentFlag.AlignVCenter, letter
            )
            bar = QRectF(area.left() + 14, area.top() + offset, max(10.0, area.width() - 14), 10)
            paint_distribution(painter, bar, counts or (0,) * 6, self.colors, grey=grey, kind=kind)


class Heatmap(_Hit):
    """Mean rating per cell on the blue-to-purple sequence; grey when below the minimum sample."""

    CELL_H = 44
    LABEL_W = 150
    HEAD = 30

    def __init__(self, parent=None):
        super().__init__(parent)
        self.row_labels: tuple[str, ...] = ()
        self.col_labels: tuple[str, ...] = ()
        self.cells: dict = {}  # (row, col) -> (mean | None, n, grey, key, tooltip, caption)
        self.cell_w = 72
        self.empty = ""

    def set_data(self, rows, cols, cells, empty: str = "", cell_w: int = 72) -> None:
        self.row_labels, self.col_labels, self.cells, self.empty, self.cell_w = rows, cols, cells, empty, cell_w
        self.setMinimumSize(
            self.LABEL_W + max(1, len(cols)) * cell_w + 8, self.HEAD + max(1, len(rows)) * self.CELL_H + 6
        )
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        return self.minimumSize()

    def rect_of(self, key):
        for (row, col), value in self.cells.items():
            if value[3] == key:
                return QRectF(self.LABEL_W + col * self.cell_w, self.HEAD + row * self.CELL_H, self.cell_w, self.CELL_H)
        return None

    def keys(self):
        return [
            self.cells[row, col][3]
            for row in range(len(self.row_labels))
            for col in range(len(self.col_labels))
            if (row, col) in self.cells
        ]

    def hit(self, point):
        col = int((point.x() - self.LABEL_W) // self.cell_w)
        row = int((point.y() - self.HEAD) // self.CELL_H)
        if point.x() < self.LABEL_W or point.y() < self.HEAD:
            return None
        found = self.cells.get((row, col))
        return (found[3], found[4]) if found else None

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors = self.colors
        if not self.row_labels or not self.col_labels:
            painter.setPen(colors["secondary"])
            painter.drawText(QRectF(6, 0, self.width() - 12, 40), Qt.AlignmentFlag.AlignVCenter, self.empty)
            return
        metrics = painter.fontMetrics()
        painter.setPen(colors["secondary"])
        for col, label in enumerate(self.col_labels):
            painter.drawText(
                QRectF(self.LABEL_W + col * self.cell_w, 0, self.cell_w, self.HEAD),
                Qt.AlignmentFlag.AlignCenter,
                metrics.elidedText(label, Qt.TextElideMode.ElideRight, self.cell_w - 4),
            )
        for row, label in enumerate(self.row_labels):
            top = self.HEAD + row * self.CELL_H
            painter.setPen(colors["text"])
            painter.drawText(
                QRectF(0, top, self.LABEL_W - 8, self.CELL_H),
                Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
                metrics.elidedText(label, Qt.TextElideMode.ElideRight, self.LABEL_W - 10),
            )
            for col in range(len(self.col_labels)):
                value = self.cells.get((row, col))
                rect = QRectF(self.LABEL_W + col * self.cell_w + 1, top + 1, self.cell_w - 2, self.CELL_H - 2)
                if value is None:
                    painter.setPen(QPen(colors["border"], 1))
                    painter.setBrush(colors["canvas"])
                    painter.drawRoundedRect(rect, 3, 3)
                    painter.setPen(colors["secondary"])
                    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "—")
                    continue
                mean, n, grey, key, _tip, caption = value
                dark = grey or mean is None  # insufficient data or no comparison: dark neutral, muted text
                fill = colors["canvas"] if dark else mean_color(colors, mean)
                painter.setPen(QPen(colors["border"], 1) if dark else Qt.PenStyle.NoPen)
                painter.setBrush(fill)
                painter.drawRoundedRect(rect, 3, 3)
                painter.setPen(colors["secondary"] if dark else _text_on(fill))
                label_text = caption or ("—" if dark else f"{mean:.2f}")
                painter.drawText(
                    rect.adjusted(0, 4, 0, -rect.height() / 2 + 4), Qt.AlignmentFlag.AlignCenter, label_text
                )
                painter.drawText(
                    rect.adjusted(0, rect.height() / 2 - 4, 0, -2), Qt.AlignmentFlag.AlignCenter, f"n={n:,}"
                )
                if key is not None and key == self.current:
                    painter.setPen(QPen(colors["text"], 2))
                    painter.setBrush(Qt.BrushStyle.NoBrush)
                    painter.drawRoundedRect(rect, 3, 3)


@dataclass(slots=True)
class Series:
    name: str
    color: QColor
    points: list = field(default_factory=list)  # (x, mean | None, n, gap, key, tooltip)


class WeightPlot(_Hit):
    """Straight lines join the observed points: solid between neighbouring bins, dashed across bins that are missing
    or below the minimum sample (ticks on the axis mark them). Nothing is extrapolated beyond the observed bins."""

    TOP = 48  # legend row and the fidelity count labels above the highest point
    BOTTOM = 76  # quality count labels, axis labels and the axis title below the lowest point
    SIDE = 40

    def __init__(self, parent=None):
        super().__init__(parent)
        self.series: list[Series] = []
        self.xs: list[float] = []
        self.labels: list[str] = []
        self.width_step = 0.0
        self.axis_title = "LoRA weight"
        self.empty = ""
        self.setMinimumHeight(320)

    def set_data(self, series, xs, empty: str = "", labels=None, step: float = 0.0) -> None:
        self.series, self.xs, self.empty = series, xs, empty
        self.labels = list(labels) if labels else [f"{x:g}" for x in xs]
        self.width_step = step
        self.update()

    def keys(self):
        return [point[4] for point in (self.series[0].points if self.series else [])]

    def _area(self) -> QRectF:
        return QRectF(48, self.TOP, max(10, self.width() - 66), max(10, self.height() - self.TOP - self.BOTTOM))

    def _x(self, value: float) -> float:
        area = self._area()
        low, high = min(self.xs), max(self.xs)
        span = (high - low) or 1.0
        inner = area.width() - 2 * self.SIDE
        return area.left() + self.SIDE + (inner * (value - low) / span if high != low else inner / 2)

    def _y(self, value: float) -> float:
        area = self._area()
        return area.bottom() - area.height() * (value - 1.0) / 4.0

    def hit(self, point):
        best, distance = None, 24.0
        for series in self.series:
            for x, mean, _n, gap, key, tip in series.points:
                y = self._y(mean) if mean is not None else self._area().bottom()
                d = abs(point.x() - self._x(x)) + (abs(point.y() - y) if not gap else 0) * 0.5
                if d < distance and key is not None:
                    best, distance = (key, tip), d
        return best

    def _missing(self, left: float, right: float) -> bool:
        return self.width_step > 0 and right - left > self.width_step * 1.5

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors = self.colors
        if not self.xs:
            painter.setPen(colors["secondary"])
            painter.drawText(QRectF(6, 0, self.width() - 12, 40), Qt.AlignmentFlag.AlignVCenter, self.empty)
            return
        area = self._area()
        # Legend row above the plot, never over the data.
        legend_x = area.left()
        for series in self.series:
            painter.setPen(QPen(series.color, 2))
            painter.drawLine(QPointF(legend_x, 12), QPointF(legend_x + 18, 12))
            painter.setPen(colors["text"])
            width = painter.fontMetrics().horizontalAdvance(series.name)
            painter.drawText(QRectF(legend_x + 24, 4, width + 4, 16), Qt.AlignmentFlag.AlignVCenter, series.name)
            legend_x += 24 + width + 24
        painter.setPen(QPen(colors["border"], 1))
        for level in range(1, 6):
            y = self._y(level)
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            painter.setPen(colors["secondary"])
            painter.drawText(
                QRectF(0, y - 8, 40, 16), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(level)
            )
            painter.setPen(QPen(colors["border"], 1))
        painter.setPen(colors["secondary"])
        label_top = area.bottom() + 30  # below the quality count labels
        for x, text in zip(self.xs, self.labels, strict=False):
            painter.drawText(QRectF(self._x(x) - 40, label_top, 80, 16), Qt.AlignmentFlag.AlignCenter, text)
        for left, right in zip(self.xs, self.xs[1:], strict=False):
            if self._missing(left, right):
                mid = self._x((left + right) / 2)
                painter.setPen(QPen(colors["borderStrong"], 1, Qt.PenStyle.DashLine))
                painter.drawLine(QPointF(mid, area.bottom() - 8), QPointF(mid, area.bottom()))
        for series in self.series:
            line = QPen(series.color, 2)
            dashed = QPen(series.color, 2, Qt.PenStyle.DashLine)
            previous, previous_x, bridged = None, None, False
            for x, mean, _n, gap, _key, _tip in series.points:
                px = self._x(x)
                if gap or mean is None:
                    # Below the minimum: no point, a tick on the axis; the line passes over it dashed.
                    bridged = previous is not None
                    painter.setPen(QPen(colors["borderStrong"], 2))
                    painter.drawLine(QPointF(px, area.bottom() - 6), QPointF(px, area.bottom()))
                    continue
                point = QPointF(px, self._y(mean))
                if previous is not None:
                    # Solid between neighbouring observed bins; dashed across unobserved or insufficient bins.
                    painter.setPen(dashed if bridged or self._missing(previous_x, x) else line)
                    painter.drawLine(previous, point)
                previous, previous_x, bridged = point, x, False
            for x, mean, _n, gap, key, _tip in series.points:
                if gap or mean is None:
                    continue
                point = QPointF(self._x(x), self._y(mean))
                painter.setPen(QPen(colors["text"] if key is not None and key == self.current else series.color, 2))
                painter.setBrush(series.color)
                painter.drawEllipse(point, 4, 4)
        # Rated counts per series: fidelity above its points, quality below, kept inside the widget.
        for index, series in enumerate(self.series):
            for x, mean, n, gap, _key, _tip in series.points:
                if not gap and mean is not None:
                    top = max(self._y(mean) - 24, 20.0) if index == 0 else min(self._y(mean) + 10, label_top - 16)
                    painter.setPen(series.color.lighter(150))
                    painter.drawText(QRectF(self._x(x) - 30, top, 60, 14), Qt.AlignmentFlag.AlignCenter, f"n={n:,}")
        painter.setPen(colors["secondary"])
        painter.drawText(
            QRectF(area.left(), self.height() - 20, area.width(), 16), Qt.AlignmentFlag.AlignCenter, self.axis_title
        )


class ObservedRange(_Hit):
    """An actual observed axis; highlights only member ticks, never invented intermediate observations."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setting = None
        self._rating_metric = "balanced"
        self.setMinimumHeight(72)

    def set_setting(self, setting, metric):
        self.setting, self._rating_metric = setting, metric
        self.setAccessibleName("Observed supported range; each marker is a recorded value")
        self.update()

    def keys(self):
        return [self.setting.key] if self.setting is not None else []

    def rect_of(self, key):
        return QRectF(self.rect()) if self.setting is not None and key == self.setting.key else None

    def hit(self, point):
        if self.setting is not None and self.rect().contains(point.toPoint()):
            return self.setting.key, self.setting.note + " Click to select exactly the highlighted observed settings."
        return None

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors, setting = self.colors, self.setting
        if setting is None:
            painter.setPen(colors["secondary"])
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No supported observed range in this scope.")
            return
        values = [point.values[0] for point in setting.points]
        if not values:
            values = list(setting.values)
        low, high = min(values), max(values)
        left, right, y = 28.0, max(28.0, self.width() - 28.0), 30.0
        painter.setPen(QPen(colors["borderStrong"], 2))
        painter.drawLine(QPointF(left, y), QPointF(right, y))
        color = colors[{"fidelity": "accent", "quality": "runStart"}.get(self._rating_metric, "focus")]
        for value in values:
            x = left + (right - left) * ((value - low) / (high - low) if high > low else 0.5)
            painter.setPen(QPen(color if value in setting.values else colors["secondary"], 2))
            painter.setBrush(color if value in setting.values else colors["surface"])
            painter.drawEllipse(QPointF(x, y), 5 if value in setting.values else 3, 5 if value in setting.values else 3)
        painter.setPen(colors["secondary"])
        painter.drawText(
            QRectF(8, 48, self.width() - 16, 20),
            Qt.AlignmentFlag.AlignCenter,
            f"{low:g} … {high:g} · markers are observed settings; highlighted = selected range",
        )


class Legend(QWidget):
    """The rating key: F (blue) and Q (purple) swatches for 5★ (highest) down to 1★ (lowest)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.colors = palette()
        self.setMinimumSize(150, 116)

    def paintEvent(self, _event):
        painter = QPainter(self)
        fidelity, quality = shades("Fidelity"), shades("Quality")
        for x, letter, tint in ((2, "F", fidelity[4]), (20, "Q", quality[4])):
            painter.setPen(tint.lighter(150))
            painter.drawText(QRectF(x, 0, 16, 14), Qt.AlignmentFlag.AlignCenter, letter)
        labels = {5: "5★ (highest)", 4: "4★", 3: "3★", 2: "2★", 1: "1★ (lowest)"}
        for index, level in enumerate((5, 4, 3, 2, 1)):
            y = 20 + index * 18
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fidelity[level - 1])
            painter.drawRoundedRect(QRectF(2, y + 2, 14, 10), 2, 2)
            painter.setBrush(quality[level - 1])
            painter.drawRoundedRect(QRectF(20, y + 2, 14, 10), 2, 2)
            painter.setPen(self.colors["text"])
            painter.drawText(QRectF(42, y, 112, 14), Qt.AlignmentFlag.AlignVCenter, labels[level])


class MeanScale(QWidget):
    """The heatmap key: the mean-rating gradient from 1★ to 5★ (heatmaps do not use the bar palettes)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.colors = palette()
        self.setFixedHeight(34)
        self.setMinimumWidth(180)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setPen(Qt.PenStyle.NoPen)
        left, width = 2.0, max(10.0, min(self.width() - 4.0, 240.0))
        steps = 40
        for step in range(steps):
            painter.setBrush(mean_color(self.colors, 1.0 + 4.0 * step / (steps - 1)))
            painter.drawRect(QRectF(left + width * step / steps, 2, width / steps + 1, 10))
        painter.setPen(self.colors["secondary"])
        painter.drawText(QRectF(left, 14, 120, 16), Qt.AlignmentFlag.AlignLeft, "1★ mean")
        painter.drawText(QRectF(left + width - 120, 14, 120, 16), Qt.AlignmentFlag.AlignRight, "5★ mean")
