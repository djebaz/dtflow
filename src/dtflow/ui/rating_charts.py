"""Small custom-painted charts for Analysis. Colours come only from the shared theme tokens."""

from dataclasses import dataclass, field
from functools import cache

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, Signal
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
        "error",
        "warning",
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


def paint_distribution(
    painter: QPainter, rect: QRectF, counts, colors, *, grey: bool, kind: str = "Fidelity", outline: bool = False
) -> None:
    """Normalized five-level stacked bar of rated outputs; neutral grey when the sample is insufficient.

    ``outline`` frames the whole bar so its extent stays visible when the low-star tones are dark."""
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
    if outline:
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(colors["borderStrong"], 1))
        painter.drawRect(rect.adjusted(0.5, 0.5, -0.5, -0.5))


def paint_rating_key(painter: QPainter, rect: QRectF, colors) -> None:
    """The distribution-bar key: F and Q 1★–5★ swatches, then the meaning of the bright tick.

    Painted left to right in the current font; the tick note is dropped when it does not fit."""
    line = painter.fontMetrics().height()
    top = rect.top() + (rect.height() - line) / 2
    x = rect.left()
    for letter, kind in (("F", "Fidelity"), ("Q", "Quality")):
        painter.setPen(colors["text"])
        painter.drawText(QRectF(x, top, line, line), Qt.AlignmentFlag.AlignCenter, letter)
        x += line
        for level, tone in enumerate(shades(kind), 1):
            painter.fillRect(QRectF(x, top, line, line), tone)
            painter.setPen(_text_on(tone))
            painter.drawText(QRectF(x, top, line, line), Qt.AlignmentFlag.AlignCenter, str(level))
            x += line + 2
        x += line
    note = "Tick: end of 1–2★ (poor)"
    width = painter.fontMetrics().horizontalAdvance(note) + SPLIT_WIDTH + 6
    if x + width <= rect.right():
        painter.fillRect(QRectF(x, top, SPLIT_WIDTH, line), QColor(_tokens()["color.ratingFidelitySplit"]))
        painter.setPen(colors["secondary"])
        painter.drawText(QRectF(x + SPLIT_WIDTH + 6, top, width, line), Qt.AlignmentFlag.AlignVCenter, note)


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
    alert: bool = False  # drawn in the error colour (a poor result)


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

    def _reveal(self, key=None) -> None:
        rect = self.rect_of(self.current if key is None else key)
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
            self.select(keys[index])
            self._reveal()
            self.selected.emit(self.current)
        elif keys and self.current is not None and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.activated.emit(self.current)
        elif self.current is not None and event.key() == Qt.Key.Key_Escape:
            self._unselect()
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event):
        found = self.hit(event.position())
        if found is not None and found[0] is not None:
            if found[0] == self.current:  # a second click on the selected item unselects it
                self._unselect()
                return
            self.select(found[0])
            self.selected.emit(found[0])

    def _unselect(self) -> None:
        self.select(None)
        self.selected.emit(None)

    def mouseDoubleClickEvent(self, event):
        found = self.hit(event.position())
        if found is not None and found[0] is not None:
            self.activated.emit(found[0])

    def _tooltip_position(self, point, text):
        """Keep the tooltip inside the screen: Qt can place a wide one so its left edge is cut off."""
        screen = self.screen()
        if screen is None:
            return point
        area = screen.availableGeometry()
        size = QFontMetrics(QToolTip.font()).boundingRect(0, 0, area.width() // 2, 0, Qt.TextFlag.TextWordWrap, text)
        width = size.width() + 24  # tooltip frame and margins
        return QPoint(max(area.left() + 4, min(point.x(), area.right() - width - 4)), point.y())

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip:
            found = self.hit(QPointF(event.pos()))  # QHelpEvent has pos(), not position()
            if found is not None and found[1]:
                QToolTip.showText(self._tooltip_position(event.globalPos(), found[1]), found[1], self)
            else:
                QToolTip.hideText()
                event.ignore()
            return True
        return super().event(event)


class BarTable(_Hit):
    """Rows of text and stacked rating bars (LoRA ranking, term and trigger comparisons)."""

    ROW = 46
    HEAD = 26
    OUTLINE = False  # frame every distribution bar
    LEADING = 0  # width reserved left of the first column for a glyph
    STICKY_HEADER = False  # inside a scroll area, keep the header row in view

    hovered = Signal(object)  # key of the row under the mouse (None when it leaves)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.primary = None  # row emphasised by hover, here or in a linked chart
        self.secondary: frozenset = frozenset()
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

    def emphasize(self, primary, secondary=()) -> None:
        """Highlight rows from outside (a linked chart); does not emit ``hovered``."""
        self.primary, self.secondary = primary, frozenset(secondary)
        self.update()

    def mouseMoveEvent(self, event):
        found = self.hit(event.position())
        key = found[0] if found else None
        if key != self.primary:
            self.emphasize(key)
            self.hovered.emit(key)

    def leaveEvent(self, event):
        if self.primary is not None:
            self.emphasize(None)
            self.hovered.emit(None)
        super().leaveEvent(event)

    def rect_of(self, key):
        for index, row in enumerate(self.rows):
            if row.key is not None and row.key == key:
                return QRectF(0, self.HEAD + index * self.ROW, self.width(), self.ROW)
        return None

    def hit(self, point):
        index = int((point.y() - self.HEAD) // self.ROW)
        shift = self._scrolled() if self.STICKY_HEADER else 0
        under_header = shift <= point.y() < shift + self.HEAD  # the header row, wherever it is drawn
        if point.y() < self.HEAD or under_header or not 0 <= index < len(self.rows):
            return None
        row = self.rows[index]
        return row.key, row.tooltip

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors, columns = self.colors, self._columns()
        if not self.rows:
            self._header(painter, columns)
            painter.setPen(colors["secondary"])
            painter.drawText(
                QRectF(6, self.HEAD, self.width() - 12, self.ROW), Qt.AlignmentFlag.AlignVCenter, self.empty
            )
            return
        for index, row in enumerate(self.rows):
            top = self.HEAD + index * self.ROW
            if row.key is not None and (row.key == self.current or row.key == self.primary):
                painter.setPen(QPen(colors["selectionBorder"], 1))
                painter.setBrush(colors["selection"])
                painter.drawRoundedRect(QRectF(2, top + 1, self.width() - 4, self.ROW - 2), 4, 4)
            elif row.key is not None and row.key in self.secondary:
                light = QColor(colors["selection"])
                light.setAlpha(80)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(light)
                painter.drawRoundedRect(QRectF(2, top + 1, self.width() - 4, self.ROW - 2), 4, 4)
            for (x, width), cell in zip(columns, row.cells, strict=False):
                area = QRectF(x, top, width - 8, self.ROW)
                if self.LEADING and x == columns[0][0]:
                    self._glyph(painter, index, QRectF(x, top, self.LEADING, self.ROW))
                    area.adjust(self.LEADING, 0, 0, 0)
                if cell.f is not None or cell.q is not None:
                    self._bars(painter, area, cell)
                    continue
                flags = Qt.AlignmentFlag.AlignVCenter | (
                    Qt.AlignmentFlag.AlignRight if cell.align == "right" else Qt.AlignmentFlag.AlignLeft
                )
                font = QFont(painter.font())
                font.setBold(cell.strong)
                painter.setFont(font)
                painter.setPen(colors["error"] if cell.alert else colors["disabled"] if cell.grey else colors["text"])
                text = QFontMetrics(font).elidedText(cell.text, Qt.TextElideMode.ElideRight, int(area.width()))
                painter.drawText(area, flags | Qt.TextFlag.TextSingleLine, text)
                font.setBold(False)
                painter.setFont(font)
        self._header(painter, columns)

    def _scrolled(self) -> int:
        """Pixels the enclosing scroll area has moved this table up, so the header can stay in view."""
        parent = self.parentWidget()
        while parent is not None:
            if isinstance(parent, QScrollArea) and parent.widget() is not None:
                return parent.verticalScrollBar().value()
            parent = parent.parentWidget()
        return 0

    def _header(self, painter, columns) -> None:
        shift = self._scrolled() if self.STICKY_HEADER else 0
        painter.save()
        painter.translate(0, shift)
        if shift:  # rows scroll underneath: cover them
            painter.fillRect(QRectF(0, 0, self.width(), self.HEAD), self.colors["canvas"])
        self._paint_headers(painter, columns)
        painter.setPen(QPen(self.colors["border"], 1))
        painter.drawLine(6, self.HEAD - 1, self.width() - 6, self.HEAD - 1)
        painter.restore()

    def select(self, key) -> None:
        # Keyboard and screen-reader path to the hover detail (e.g. exact sizes of a group).
        self.setAccessibleDescription(next((r.tooltip for r in self.rows if r.key is not None and r.key == key), ""))
        super().select(key)

    def _glyph(self, painter, index, rect) -> None:
        """Hook: draw a row glyph in the reserved leading space."""

    def _paint_headers(self, painter, columns) -> None:
        painter.setPen(self.colors["secondary"])
        for (x, width), text in zip(columns, self.headers, strict=False):
            shown = painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, int(width - 6))
            painter.drawText(QRectF(x, 0, width - 6, self.HEAD), Qt.AlignmentFlag.AlignVCenter, shown)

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
            paint_distribution(
                painter, bar, counts or (0,) * 6, self.colors, grey=grey, kind=kind, outline=self.OUTLINE
            )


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
    marker: str = "circle"  # "diamond" tells a second series apart without relying on colour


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
        self.show_counts = True
        self.size_by_count = False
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

    def _marker_radius(self, count):
        if not self.size_by_count:
            return 4.0
        # Area grows with count, with a readable minimum and bounded maximum.
        return min(13.0, max(3.0, 3.0 * count**0.5))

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
        if self.size_by_count:
            painter.setPen(colors["secondary"])
            painter.drawText(
                QRectF(legend_x, 4, max(0, area.right() - legend_x), 16),
                Qt.AlignmentFlag.AlignVCenter,
                "Larger dots = more ratings",
            )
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
        label_top = area.bottom() + (30 if self.show_counts else 8)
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
            for x, mean, n, gap, key, _tip in series.points:
                if gap or mean is None:
                    continue
                point = QPointF(self._x(x), self._y(mean))
                painter.setPen(QPen(colors["text"] if key is not None and key == self.current else series.color, 2))
                painter.setBrush(series.color)
                radius = self._marker_radius(n)
                painter.drawEllipse(point, radius, radius)
        # Rated counts per series: fidelity above its points, quality below, kept inside the widget.
        for index, series in enumerate(self.series):
            for x, mean, n, gap, _key, _tip in series.points:
                if self.show_counts and not gap and mean is not None:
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
        self._minimum_samples = 1
        self.setMinimumHeight(72)

    def set_setting(self, setting, metric, minimum=1):
        self.setting, self._rating_metric = setting, metric
        self._minimum_samples = minimum
        self.setMinimumHeight(self.fontMetrics().height() * 2 if setting and len(setting.values) == 1 else 72)
        self.setAccessibleName("Observed supported setting or range")
        self.updateGeometry()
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
        if self.current == setting.key:
            painter.setBrush(colors["selection"])
            painter.setPen(QPen(colors["focus"], 2))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(2, 2, -2, -2), 4, 4)
        if len(setting.values) == 1 and setting.point_total <= 1:
            from dtflow.core.rating_analysis import mean, poor_share

            parts = [f"Observed {setting.feature}: {setting.values[0]:g}"]
            for label, counts in (("F", setting.evidence.group.f), ("Q", setting.evidence.group.q)):
                n = sum(counts[1:])
                parts.append(
                    f"{label} {mean(counts):.2f} · n={n} · {100 * poor_share(counts):.0f}% poor"
                    if n >= self._minimum_samples and n > 0
                    else f"{label} — · n={n}"
                )
            painter.setPen(colors["text"])
            painter.drawText(
                QRectF(self.rect()).adjusted(8, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter, "   |   ".join(parts)
            )
            return
        values = [point.values[0] for point in setting.points]
        if not values:
            values = list(setting.values)
        low, high = setting.domain or (min(values), max(values))
        left, right, y = 28.0, max(28.0, self.width() - 28.0), 30.0
        painter.setPen(QPen(colors["borderStrong"], 2))
        painter.drawLine(QPointF(left, y), QPointF(right, y))
        color = colors[{"fidelity": "accent", "quality": "runStart"}.get(self._rating_metric, "focus")]
        for value in values:
            member = min(setting.values) <= value <= max(setting.values)
            x = left + (right - left) * ((value - low) / (high - low) if high > low else 0.5)
            painter.setPen(QPen(color if member else colors["secondary"], 2))
            painter.setBrush(color if member else colors["surface"])
            painter.drawEllipse(QPointF(x, y), 5 if member else 3, 5 if member else 3)
        painter.setPen(colors["secondary"])
        painter.drawText(
            QRectF(8, 48, self.width() - 16, 20),
            Qt.AlignmentFlag.AlignCenter,
            f"{low:g} … {high:g} · markers are observed settings; highlighted = selected range",
        )


def _axis_position(value, left, right, low, high):
    return left + (right - left) * ((value - low) / (high - low) if high > low else 0.5)


class InsightComparison(_Hit):
    """Compact comparative chart rows; the Designer owns the surrounding panel layout.

    All weight marks share the same observed domain. Resolution and time glyphs use
    their respective panel-wide scales. Selection remains the original setting key.
    """

    def __init__(self, kind, parent=None):
        super().__init__(parent)
        self.kind, self.items, self.empty = kind, (), ""
        self.minimum = 10
        self.common_scope = ()
        self.common_context = ""
        self._gutter = int(_tokens()["size.workspaceGutter"].removesuffix("px"))
        self._radius = int(_tokens()["size.radiusSm"].removesuffix("px"))

    @property
    def _line(self):
        return self.fontMetrics().height() + 2

    @property
    def _header(self):
        return self._line * (2 if self.kind in ("weights", "combinations") else 1) + self._gutter

    def _height(self, setting):
        members = len(setting.context[-1]) if self.kind == "combinations" else 2
        return max(2, members) * self._line + self._gutter

    def set_items(self, items, minimum, empty=""):
        self.items, self.minimum, self.empty = tuple(items), minimum, empty
        scopes = {item[0].context[:3] for item in self.items}
        contexts = {item[0].evidence.context_note for item in self.items}
        self.common_scope = next(iter(scopes)) if len(scopes) == 1 else ()
        self.common_context = next(iter(contexts)) if len(contexts) == 1 else ""
        # A readable minimum based on the actual font; the enclosing Designer scroll area
        # can scroll horizontally on narrow windows rather than overlapping text.
        metrics = self.fontMetrics()
        self.setMinimumWidth(metrics.horizontalAdvance("F 5.00 · n=999 · 100.0% poor") * 4)
        self.setMinimumHeight(self._header + (sum(self._height(row[0]) for row in self.items) or self._line * 2))
        self.updateGeometry()
        self.update()

    def sizeHint(self):
        return self.minimumSize()

    def _rects(self):
        y = self._header
        for item in self.items:
            height = self._height(item[0])
            yield QRectF(0, y, self.width(), height), item
            y += height

    def keys(self):
        return [item[0].key for item in self.items]

    def rect_of(self, key):
        return next((rect for rect, item in self._rects() if item[0].key == key), None)

    def hit(self, point):
        return next(((item[0].key, item[2]) for rect, item in self._rects() if rect.contains(point)), None)

    def _columns(self, rect):
        # Relative data columns, not widget styling: names, feature visualization,
        # independent rating bars/readouts, paired score.
        fractions = (0.25, 0.30, 0.34, 0.11)
        x = rect.left()
        for fraction in fractions:
            width = rect.width() * fraction
            yield QRectF(x + self._gutter / 2, rect.top(), width - self._gutter, rect.height())
            x += width

    def _text(self, painter, rect, text, *, secondary=False, bold=False):
        font = QFont(self.font())
        font.setBold(bold)
        painter.setFont(font)
        painter.setPen(self.colors["secondary" if secondary else "text"])
        text = QFontMetrics(font).elidedText(str(text), Qt.TextElideMode.ElideRight, max(0, int(rect.width())))
        painter.drawText(rect, Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine, text)

    def _weight_domain(self):
        values = []
        for setting, *_ in self.items:
            if self.kind == "weights":
                values.extend(setting.domain or setting.values)
            elif self.kind == "combinations":
                values.extend(weight for vector in setting.values for weight in vector)
        return (min(values), max(values)) if values else (0.0, 0.0)

    def _axis(self, painter, area, low, high, domain):
        # A dot is a fixed observation, a segment denotes observed range endpoints.
        left, right, y = area.left() + self._gutter, area.right() - self._gutter, area.center().y()
        dlow, dhigh = domain
        a = _axis_position(low, left, right, dlow, dhigh)
        b = _axis_position(high, left, right, dlow, dhigh)
        painter.setPen(QPen(self.colors["borderStrong"], 1))
        painter.drawLine(QPointF(left, y), QPointF(right, y))
        tint = self.colors["accent"]
        painter.setPen(QPen(tint, 3))
        painter.drawLine(QPointF(a, y), QPointF(b, y))
        painter.setBrush(tint)
        painter.drawEllipse(QPointF(a, y), 3, 3)
        if a != b:
            painter.drawEllipse(QPointF(b, y), 3, 3)

    def _ratings(self, painter, area, setting):
        from dtflow.core.rating_analysis import mean, poor_share

        group = setting.evidence.group
        readout_width = min(
            area.width() * 0.64,
            self.fontMetrics().horizontalAdvance("F 5.00 · n=999 · 100.0% poor") + self._gutter,
        )
        for i, (letter, counts, kind) in enumerate((("F", group.f, "Fidelity"), ("Q", group.q, "Quality"))):
            n = sum(counts[1:])
            y = area.center().y() + (i - 1) * self._line
            sufficient = n >= self.minimum and n > 0
            text = (
                f"{letter} {mean(counts):.2f} · n={n} · {100 * poor_share(counts):.1f}% poor"
                if sufficient
                else f"{letter} — · n={n} (sparse)"
            )
            self._text(painter, QRectF(area.left(), y, readout_width, self._line), text, secondary=not sufficient)
            bar = QRectF(
                area.left() + readout_width,
                y + self._line * 0.22,
                max(1, area.width() - readout_width),
                self._line * 0.56,
            )
            paint_distribution(painter, bar, counts, self.colors, grey=not sufficient, kind=kind)

    def _feature(self, painter, area, setting, domain, maximum, extra):
        from dtflow.services.lora_naming import display_label

        if self.kind == "weights":
            self._axis(painter, area, setting.values[0], setting.values[-1], domain)
        elif self.kind == "combinations":
            for i, name in enumerate(setting.context[-1]):
                low, high = min(v[i] for v in setting.values), max(v[i] for v in setting.values)
                value = f"{low:g}" if low == high else f"{low:g}–{high:g}"
                y = area.top() + self._gutter / 2 + i * self._line
                label_width = area.width() * 0.57
                self._text(painter, QRectF(area.left(), y, label_width, self._line), f"{display_label(name)}  {value}")
                self._axis(
                    painter,
                    QRectF(area.left() + label_width, y, area.width() - label_width, self._line),
                    low,
                    high,
                    domain,
                )
        elif self.kind == "resolution":
            w, h = setting.values[0]
            box = self._line * 1.65
            scale = min(box / w, box / h)
            painter.setBrush(self.colors["selection"])
            painter.setPen(QPen(self.colors["borderStrong"], 1))
            painter.drawRect(
                QRectF(area.left() + (box - w * scale) / 2, area.center().y() - h * scale / 2, w * scale, h * scale)
            )
            left = area.left() + box + self._gutter
            self._text(
                painter, QRectF(left, area.top(), area.right() - left, area.height() / 2), f"{w * h / 1e6:.2f} MP"
            )
            self._magnitude(painter, QRectF(left, area.center().y(), area.right() - left, self._line), w * h, maximum)
        else:
            self._text(painter, QRectF(area.left(), area.top(), area.width(), area.height() / 2), extra)
            seconds = setting.evidence.duration
            label_width = area.width() * 0.48
            self._text(
                painter,
                QRectF(area.left(), area.center().y(), label_width, self._line),
                "Time unknown" if seconds is None else f"{seconds:.2f} s · {setting.evidence.timed_attempts} calls",
                secondary=seconds is None,
            )
            self._magnitude(
                painter,
                QRectF(area.left() + label_width, area.center().y(), area.width() - label_width, self._line),
                seconds,
                maximum,
            )

    def _magnitude(self, painter, area, value, maximum):
        bar = QRectF(area.left(), area.top() + area.height() * 0.22, area.width(), area.height() * 0.56)
        painter.fillRect(bar, self.colors["canvas"])
        if value is not None and maximum:
            painter.fillRect(
                QRectF(bar.left(), bar.top(), bar.width() * value / maximum, bar.height()),
                self.colors["secondary"],
            )

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors = self.colors
        if not self.items:
            self._text(
                painter, QRectF(self.rect()).adjusted(self._gutter, 0, -self._gutter, 0), self.empty, secondary=True
            )
            return
        domain = self._weight_domain()
        maximum = (
            max(
                (item[0].values[0][0] * item[0].values[0][1] for item in self.items),
                default=1,
            )
            if self.kind == "resolution"
            else max((item[0].evidence.duration or 0 for item in self.items), default=0)
        )
        heads = {
            "weights": ("LoRA / observed weight", "Shared weight scale"),
            "combinations": ("Combination", "Joint weights / shared scale"),
            "resolution": ("Resolution / aspect", "Aspect & pixel area"),
            "sampling": ("Sampler", "Steps · CFG · call time"),
        }[self.kind]
        columns = tuple(self._columns(QRectF(0, 0, self.width(), self._header)))
        for area, heading in zip(
            columns, (*heads, "Fidelity / Quality · rating distribution", "Balanced"), strict=True
        ):
            self._text(painter, QRectF(area.left(), area.top(), area.width(), self._line), heading, secondary=True)
        if self.kind in ("weights", "combinations"):
            area = columns[1]
            if self.kind == "combinations":
                area = QRectF(area.left() + area.width() * 0.57, area.top(), area.width() * 0.43, area.height())
            painter.setPen(colors["secondary"])
            low, high = domain
            for value, align in (
                (
                    (low, Qt.AlignmentFlag.AlignLeft),
                    (high, Qt.AlignmentFlag.AlignRight),
                )
                if low != high
                else ((low, Qt.AlignmentFlag.AlignHCenter),)
            ):
                painter.drawText(
                    QRectF(area.left() + self._gutter, self._line, area.width() - 2 * self._gutter, self._line),
                    align | Qt.AlignmentFlag.AlignVCenter,
                    f"{value:g}",
                )
        painter.setPen(QPen(colors["border"], 1))
        painter.drawLine(QPointF(0, self._header - 1), QPointF(self.width(), self._header - 1))
        for rect, (setting, title, _tip, extra) in self._rects():
            if self.current == setting.key:
                painter.setBrush(colors["selection"])
                painter.setPen(QPen(colors["selectionBorder"], 1))
                painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), self._radius, self._radius)
            name, feature, ratings, score = self._columns(rect)
            if not self.common_scope:
                model = setting.context[0].removesuffix(".ckpt").replace("_", " ")
                context = f"{model} · {setting.context[2]} · {setting.context[1]}"
            elif not self.common_context:
                parts = setting.evidence.context_note.split(" · ")
                context = " · ".join(
                    part for part in parts if part.startswith(("Sampler ", "steps ", "CFG ", "resolution "))
                )
            else:
                context = ""
            if context:
                self._text(
                    painter,
                    QRectF(name.left(), rect.center().y() - self._line, name.width(), self._line),
                    title,
                    bold=True,
                )
                self._text(
                    painter, QRectF(name.left(), rect.center().y(), name.width(), self._line), context, secondary=True
                )
            else:
                self._text(painter, name, title, bold=True)
            self._feature(painter, feature, setting, domain, maximum, extra)
            self._ratings(painter, ratings, setting)
            ev = setting.evidence
            text = f"{ev.balanced:.2f}" if ev.balanced is not None and ev.paired >= self.minimum else "—"
            self._text(
                painter,
                QRectF(score.left(), rect.center().y() - self._line, score.width(), self._line),
                text,
                bold=True,
            )
            self._text(
                painter,
                QRectF(score.left(), rect.center().y(), score.width(), self._line),
                f"paired n={ev.paired}",
                secondary=True,
            )
            painter.setPen(QPen(colors["border"], 1))
            painter.drawLine(QPointF(rect.left(), rect.bottom()), QPointF(rect.right(), rect.bottom()))


class CallTimePlot(_Hit):
    """Provider-call time at observed step values, on its own seconds axis."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.points = ()
        self.show_values = False
        self._gutter = int(_tokens()["size.workspaceGutter"].removesuffix("px"))
        self.setMinimumHeight(190)

    def set_points(self, points):
        self.points = tuple(p for p in points if p.evidence.duration is not None)
        self.setVisible(bool(self.points))
        self.update()

    def _area(self):
        line = self.fontMetrics().height()
        label = f"{self._maximum():.1f}"
        left = self.fontMetrics().horizontalAdvance(label) + 2 * self._gutter
        top = (3 if self.show_values else 2) * line + self._gutter
        bottom = 3 * line + self._gutter
        return QRectF(left, top, max(1, self.width() - left - 2 * self._gutter), max(1, self.height() - top - bottom))

    def _maximum(self):
        return max((p.evidence.duration for p in self.points), default=0)

    def _bars(self):
        if not self.points:
            return
        area = self._area()
        high = self._maximum() or 1
        xs = [p.values[0] for p in self.points]
        low, last = min(xs), max(xs)
        line = self.fontMetrics().height()
        margin = min(line, area.width() / 4)
        left, right = area.left() + margin, area.right() - margin
        positions = [_axis_position(x, left, right, low, last) for x in xs]
        gaps = [b - a for a, b in zip(positions, positions[1:], strict=False) if b > a]
        width = max(1, min(2 * margin, min(gaps, default=2 * margin) * 0.65))
        for x, point in zip(positions, self.points, strict=True):
            height = area.height() * point.evidence.duration / high
            yield QRectF(x - width / 2, area.bottom() - height, width, max(1, height)), point

    def keys(self):
        return [point.key for point in self.points]

    def rect_of(self, key):
        return next((rect for rect, point in self._bars() if point.key == key), None)

    def hit(self, position):
        return next(
            (
                (
                    point.key,
                    f"Steps {point.values[0]:g}: {point.evidence.duration:.2f} seconds; {point.evidence.timed_attempts} distinct attempts",
                )
                for rect, point in self._bars()
                if rect.adjusted(0, -self._gutter, 0, self.fontMetrics().height()).contains(position)
            ),
            None,
        )

    def paintEvent(self, _event):
        painter = QPainter(self)
        colors, area = self.colors, self._area()
        line = self.fontMetrics().height()
        painter.setPen(colors["text"])
        painter.drawText(
            QRectF(self._gutter, 0, self.width() - 2 * self._gutter, line * 2),
            Qt.AlignmentFlag.AlignVCenter,
            "Backend call time (seconds)",
        )
        maximum = self._maximum()
        for fraction in (0, 0.5, 1):
            y = area.bottom() - area.height() * fraction
            painter.setPen(QPen(colors["border"], 1))
            painter.drawLine(QPointF(area.left(), y), QPointF(area.right(), y))
            painter.setPen(colors["secondary"])
            painter.drawText(
                QRectF(0, y - line / 2, area.left() - self._gutter, line),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{maximum * fraction:.1f}".removesuffix(".0"),
            )
        previous_right = -1.0
        value_right = -1.0
        for rect, point in self._bars():
            painter.fillRect(rect, colors["focus"] if self.current == point.key else colors["secondary"])
            if self.show_values:
                value = f"{point.evidence.duration:.1f}s"
                value_width = painter.fontMetrics().horizontalAdvance(value) + self._gutter
                value_rect = QRectF(rect.center().x() - value_width / 2, rect.top() - line, value_width, line)
                if value_rect.left() > value_right and value_rect.right() <= self.width():
                    painter.setPen(colors["text"])
                    painter.drawText(value_rect, Qt.AlignmentFlag.AlignCenter, value)
                    value_right = value_rect.right()
            label = f"{point.values[0]:g}"
            width = painter.fontMetrics().horizontalAdvance(label) + self._gutter
            label_rect = QRectF(rect.center().x() - width / 2, area.bottom() + 2, width, line)
            if label_rect.left() > previous_right:
                painter.setPen(colors["text"])
                painter.drawText(label_rect, Qt.AlignmentFlag.AlignCenter, label)
                previous_right = label_rect.right()
        painter.setPen(colors["secondary"])
        painter.drawText(
            QRectF(area.left(), area.bottom() + line, area.width(), line),
            Qt.AlignmentFlag.AlignCenter,
            "Observed steps",
        )
        painter.drawText(
            QRectF(self._gutter, self.height() - line, self.width() - 2 * self._gutter, line),
            Qt.AlignmentFlag.AlignCenter,
            "Once per attempt · missing timings omitted",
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
