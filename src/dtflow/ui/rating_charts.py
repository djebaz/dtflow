"""Small custom-painted charts for Analysis. Colours come only from the shared theme tokens."""

from dataclasses import dataclass, field

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QToolTip, QWidget

from dtflow.ui.theme import load_tokens

LEVELS = ("ratingLowMid", "ratingMid", "ratingHighMid", "runStart")  # between accent (5★) and runStart (1★)


def palette() -> dict[str, QColor]:
    tokens = load_tokens()
    names = (
        "accent",
        *LEVELS,
        "text",
        "secondary",
        "border",
        "borderStrong",
        "canvas",
        "disabled",
        "selection",
        "selectionBorder",
    )
    return {name: QColor(tokens[f"color.{name}"]) for name in names}


def level_colors(colors: dict[str, QColor]) -> list[QColor]:
    """Index 0 = 1★ (runStart) … 4 = 5★ (accent): the existing blue-to-purple rating sequence."""
    return [colors["runStart"], colors["ratingHighMid"], colors["ratingMid"], colors["ratingLowMid"], colors["accent"]]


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
    return QColor("#ffffff") if color.lightness() < 170 else QColor("#1f1f1f")


def paint_distribution(painter: QPainter, rect: QRectF, counts, colors, *, grey: bool) -> None:
    """Normalized five-level stacked bar of rated outputs; neutral grey when the sample is insufficient."""
    total = sum(counts[1:])
    painter.setPen(Qt.PenStyle.NoPen)
    if total == 0:
        painter.setBrush(colors["border"])
        painter.drawRoundedRect(rect, 2, 2)
        return
    stops = level_colors(colors)
    x = rect.left()
    for level in (5, 4, 3, 2, 1):
        width = rect.width() * counts[level] / total
        if width <= 0:
            continue
        shade = QColor(colors["borderStrong"]).lighter(100 + (5 - level) * 8) if grey else stops[level - 1]
        painter.setBrush(shade)
        painter.drawRect(QRectF(x, rect.top(), width, rect.height()))
        x += width


@dataclass(frozen=True, slots=True)
class Cell:
    """One table cell: text, or a pair of adherence/quality distribution bars."""

    text: str = ""
    a: tuple | None = None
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
                if cell.a is not None or cell.q is not None:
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
        for offset, letter, counts, grey in ((9, "A", cell.a, cell.grey), (25, "Q", cell.q, cell.grey_q)):
            painter.setPen(self.colors["secondary"])
            painter.drawText(
                QRectF(area.left(), area.top() + offset - 3, 12, 14), Qt.AlignmentFlag.AlignVCenter, letter
            )
            bar = QRectF(area.left() + 14, area.top() + offset, max(10.0, area.width() - 14), 10)
            paint_distribution(painter, bar, counts or (0,) * 6, self.colors, grey=grey)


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
    """Straight lines between observed bins only; the line breaks at bins below the minimum sample."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.series: list[Series] = []
        self.xs: list[float] = []
        self.empty = ""
        self.setMinimumHeight(300)

    def set_data(self, series, xs, empty: str = "") -> None:
        self.series, self.xs, self.empty = series, xs, empty
        self.update()

    def _area(self) -> QRectF:
        return QRectF(48, 14, max(10, self.width() - 66), max(10, self.height() - 64))

    def _x(self, value: float) -> float:
        area = self._area()
        low, high = min(self.xs), max(self.xs)
        span = (high - low) or 1.0
        return area.left() + 18 + (area.width() - 36) * (value - low) / span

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

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors = self.colors
        if not self.xs:
            painter.setPen(colors["secondary"])
            painter.drawText(QRectF(6, 0, self.width() - 12, 40), Qt.AlignmentFlag.AlignVCenter, self.empty)
            return
        area = self._area()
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
        for x in self.xs:
            painter.drawText(
                QRectF(self._x(x) - 30, area.bottom() + 6, 60, 16), Qt.AlignmentFlag.AlignCenter, f"{x:.2f}"
            )
        for series in self.series:
            line = QPen(series.color, 2)
            previous = None
            for x, mean, _n, gap, _key, _tip in series.points:
                px = self._x(x)
                if gap or mean is None:
                    previous = None
                    painter.setPen(QPen(colors["borderStrong"], 2))
                    painter.drawLine(QPointF(px, area.bottom() - 6), QPointF(px, area.bottom()))
                    continue
                point = QPointF(px, self._y(mean))
                if previous is not None:
                    painter.setPen(line)
                    painter.drawLine(previous, point)
                previous = point
            for x, mean, _n, gap, key, _tip in series.points:
                if gap or mean is None:
                    continue
                point = QPointF(self._x(x), self._y(mean))
                painter.setPen(QPen(colors["text"] if key is not None and key == self.current else series.color, 2))
                painter.setBrush(series.color)
                painter.drawEllipse(point, 4, 4)
        # Rated counts per series: adherence above its points, quality below.
        painter.setPen(colors["secondary"])
        for index, series in enumerate(self.series):
            for x, mean, n, gap, _key, _tip in series.points:
                if not gap and mean is not None:
                    top = self._y(mean) - 24 if index == 0 else self._y(mean) + 10
                    painter.setPen(series.color.lighter(150))
                    painter.drawText(QRectF(self._x(x) - 30, top, 60, 14), Qt.AlignmentFlag.AlignCenter, f"n={n:,}")
        painter.setPen(colors["secondary"])
        painter.drawText(
            QRectF(area.left(), self.height() - 20, area.width(), 16), Qt.AlignmentFlag.AlignCenter, "LoRA weight"
        )
        legend_x = area.right() - 150
        for index, series in enumerate(self.series):
            y = area.top() + 8 + index * 18
            painter.setPen(QPen(series.color, 2))
            painter.drawLine(QPointF(legend_x, y + 6), QPointF(legend_x + 18, y + 6))
            painter.setPen(colors["text"])
            painter.drawText(QRectF(legend_x + 24, y, 130, 14), Qt.AlignmentFlag.AlignVCenter, series.name)


class Legend(QWidget):
    """The rating sequence key: 5★ (highest) to 1★ (lowest) beside the five bar colours."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.colors = palette()
        self.setMinimumSize(150, 96)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setPen(Qt.PenStyle.NoPen)
        stops = level_colors(self.colors)
        labels = {5: "5★ (highest)", 4: "4★", 3: "3★", 2: "2★", 1: "1★ (lowest)"}
        for index, level in enumerate((5, 4, 3, 2, 1)):
            y = 2 + index * 18
            painter.setBrush(stops[level - 1])
            painter.drawRoundedRect(QRectF(2, y + 2, 14, 10), 2, 2)
            painter.setPen(self.colors["text"])
            painter.drawText(QRectF(24, y, 130, 14), Qt.AlignmentFlag.AlignVCenter, labels[level])
            painter.setPen(Qt.PenStyle.NoPen)
