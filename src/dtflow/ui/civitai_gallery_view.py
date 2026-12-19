"""The Browse Civitai tab of the Downloads view (#466, epic #327).

Presentation and wiring only. Listing and thumbnails live in ``dtflow.services.civitai_gallery`` and run off the GUI
thread; Download hands cards to the Downloads page, which uses the same download-and-convert path as Links / IDs.
Covers and listing metadata stay in memory while the gallery is open; decoded pixmaps use a bounded LRU.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QEvent, QFile, QIODevice, QObject, QPoint, QRect, QSize, Qt, Signal, QTimer, QUrl
from PySide6.QtUiTools import QUiLoader
from PySide6.QtGui import (
    QColor,
    QCursor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QImage,
    QIcon,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPen,
    QPixmap,
    QPolygon,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QLineEdit,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QToolTip,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from dtflow.diagnostics import event as diagnostic_event
from dtflow.persistence.settings import SettingsError, load_civitai_browse_preferences, save_civitai_browse_preferences
from dtflow.services import civitai
from dtflow.services import civitai_catalogue
from dtflow.services import civitai_gallery as gallery
from dtflow.services.downloads import DOWNLOAD_ONLY_TEXT
from dtflow.ui.combo_sizing import styled_combo_width
from dtflow.ui.gallery_loading import _SpinningRing
from dtflow.ui.lora_details import LoraDetailsPopup
from dtflow.ui.queue_composer import ValueChips
from dtflow.ui.runner import AsyncRunner
from dtflow.ui.scroll_step import WHEEL_STEP_PX

log = logging.getLogger(__name__)

CARD = 260  # nominal card side; the grid fits whole columns to the width (four across at the design's width)
MIN_COLUMNS = 2
GAP = 10
SOURCE = 360  # side of the decoded square cover; painted scaled to the card
CARD_ROLE = Qt.ItemDataRole.UserRole
MAX_PIXMAPS = 180  # decoded square covers (encoded thumbnails have their own bounded LRU)
UNAVAILABLE_DOWNLOAD_STATES = ("Queued", "Downloading", "Converting", "In your LoRAs", DOWNLOAD_ONLY_TEXT)

# The design's colours (devdocs/mockups/civitai_downloads_view.html, values of the design tokens).
TEXT, SECONDARY = QColor("#e6e6e6"), QColor("#b2b2b2")
SELECTION, SELECTION_BORDER, SELECTION_TEXT = QColor("#173852"), QColor("#285d84"), QColor("#d5ecff")
SELECTION_HOVER, FOCUS_BORDER = QColor("#204c6e"), QColor("#60b6f6")
WARNING, WARNING_BORDER = QColor("#ffbf59"), QColor("#9a6700")
ITEM_SURFACE, SECTION_BORDER = QColor("#222222"), QColor("#343434")
ACCENT, ACCENT_HOVER = QColor("#0068b8"), QColor("#0078d4")


def compact(value: int | None) -> str:
    if value is None:
        return "–"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1000:
        return f"{value / 1000:.1f}k" if value < 100_000 else f"{value // 1000}k"
    return str(value)


def size_text(size: int | None) -> str:
    if not size:
        return ""
    return f"{size / 1024**3:.1f} GB" if size >= 1024**3 else f"{max(1, round(size / 1024**2))} MB"


class CardDelegate(QStyledItemDelegate):
    """Paint one model card, its supported-family chips and a separate per-card Download action."""

    download_requested = Signal(object)
    tag_requested = Signal(str)

    def __init__(self, parent: QObject, pixmaps: dict[str, QPixmap], state_of: Callable[[gallery.GalleryCard], str]):
        super().__init__(parent)
        self._pixmaps, self._state_of = pixmaps, state_of
        self.hovered_tag: tuple[int, str] | None = None
        self.side = CARD
        self._details_icon = QIcon(str(Path(__file__).parents[1] / "resources/images/gallery/info.svg"))

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        return QSize(self.side, self.side)

    @staticmethod
    def check_rect(rect: QRect) -> QRect:
        return QRect(rect.left() + 6, rect.top() + 6, 16, 16)

    @staticmethod
    def details_rect(rect: QRect) -> QRect:
        return QRect(rect.right() - 28, rect.top() + 5, 23, 22)

    @staticmethod
    def button_rect(rect: QRect) -> QRect:
        """Square lower-right download button, separated from the tag pills and text."""
        return QRect(rect.right() - 38, rect.bottom() - 38, 31, 31)

    @staticmethod
    def tag_rects(card: gallery.GalleryCard, rect: QRect, font: QFont) -> list[tuple[QRect, str]]:
        """Compute the same hit targets for painted tags and pointer events."""
        tag_font = QFont(font)
        tag_font.setPointSizeF(max(7.0, font.pointSizeF() - 1))
        tag_font.setBold(True)
        metrics = QFontMetrics(tag_font)
        x, limit = rect.left() + 8, rect.right() - 8
        pills: list[tuple[QRect, str]] = []
        for tag in card.tags:
            if not tag:
                continue
            if len(pills) == 3:
                break
            width = min(90, metrics.horizontalAdvance(tag) + 14)
            if x + width > limit:
                break
            pills.append((QRect(x, rect.bottom() - 73, width, 19), tag))
            x += width + 4
        return pills

    @classmethod
    def tag_at(cls, card: gallery.GalleryCard, rect: QRect, font: QFont, pos: QPoint) -> str | None:
        return next((tag for bounds, tag in cls.tag_rects(card, rect, font) if bounds.contains(pos)), None)

    @staticmethod
    def family_rects(card: gallery.GalleryCard, rect: QRect, font: QFont):
        metrics = QFontMetrics(font)
        badges = card.family_badges or tuple((label, True) for label in card.families)
        for index, (family, supported) in enumerate(badges):
            y = rect.top() + 6 + 21 * index
            if y + 18 > rect.bottom() - 98:  # Keep links clear of the card's lower controls.
                break
            reserve = 26 if index == 0 else 0
            width = max(1, min(metrics.horizontalAdvance(family) + 28, rect.width() - 40 - reserve))
            yield QRect(rect.right() - 6 - reserve - width, y, width, 18), family, supported

    @classmethod
    def family_at(cls, card: gallery.GalleryCard, rect: QRect, font: QFont, pos: QPoint) -> str | None:
        tiny = QFont(font)
        tiny.setPointSizeF(max(7.0, font.pointSizeF() - 1))
        tiny.setBold(True)
        return next((label for bounds, label, _ in cls.family_rects(card, rect, tiny) if bounds.contains(pos)), None)

    def editorEvent(self, event, model, option, index) -> bool:  # noqa: N802
        card = index.data(CARD_ROLE)
        if (
            event.type() != QEvent.Type.MouseButtonPress
            or event.button() != Qt.MouseButton.LeftButton
            or not isinstance(card, gallery.GalleryCard)
        ):
            return False
        rect = option.rect.adjusted(1, 1, -1, -1)
        point = event.position().toPoint()
        tag = self.tag_at(card, rect, option.font, point)
        if tag is not None:
            self.tag_requested.emit(tag)
            return True
        if (
            card.downloadable
            and bool(option.state & QStyle.StateFlag.State_MouseOver)
            and self.button_rect(rect).contains(point)
        ):
            self.download_requested.emit(card)
            return True
        return False

    def paint(self, painter: QPainter, option, index) -> None:
        card = index.data(CARD_ROLE)
        if not isinstance(card, gallery.GalleryCard):
            return
        rect = option.rect.adjusted(1, 1, -1, -1)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setClipRect(rect)
        pixmap = self._pixmaps.get(card.cover_url or "")
        if pixmap is not None and not pixmap.isNull():
            painter.drawPixmap(rect, pixmap)
        else:
            painter.fillRect(rect, ITEM_SURFACE)
            painter.setPen(SECONDARY)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "No cover" if not card.cover_url else "Loading…")
        small = QFont(option.font)
        small.setPointSizeF(max(7.0, option.font.pointSizeF() - 1))
        tiny = QFont(small)
        tiny.setBold(True)
        bold = QFont(option.font)
        bold.setBold(True)
        if hovered:
            self._hover_panel(painter, rect, card, small)
        # Bottom: name and numbers on a gradient, as in the design.
        fade = QLinearGradient(0, rect.bottom() - 89, 0, rect.bottom())
        fade.setColorAt(0, QColor(0, 0, 0, 0))
        fade.setColorAt(1, QColor(0, 0, 0, 225))
        painter.fillRect(QRect(rect.left(), rect.bottom() - 89, rect.width(), 90), fade)
        inner = QRect(rect.left() + 8, rect.bottom() - 40, rect.width() - 52, 36)
        painter.setPen(TEXT)
        painter.setFont(bold)
        painter.drawText(
            QRect(inner.left(), inner.top(), inner.width(), 18),
            Qt.AlignmentFlag.AlignVCenter,
            QFontMetrics(bold).elidedText(card.name, Qt.TextElideMode.ElideRight, inner.width()),
        )
        painter.setFont(small)
        painter.setPen(SECONDARY)
        parts = [
            f"@{card.creator}" if card.creator else "",
            f"↓ {compact(card.downloads)}",
            f"👍 {compact(card.thumbs_up)}",
            f"{len({option.version.version_id for option in card.options})} versions" if card.options else "",
        ]
        painter.drawText(
            QRect(inner.left(), inner.top() + 18, inner.width(), 16),
            Qt.AlignmentFlag.AlignVCenter,
            QFontMetrics(small).elidedText(
                "   ".join(part for part in parts if part), Qt.TextElideMode.ElideRight, inner.width()
            ),
        )
        # A model can have versions for different Civitai base models and converter families.
        painter.setFont(tiny)
        for pill, family, supported in self.family_rects(card, rect, tiny):
            fill, border, text = (
                (SELECTION, SELECTION_BORDER, SELECTION_TEXT) if supported else (ITEM_SURFACE, SECTION_BORDER, TEXT)
            )
            painter.setBrush(fill)
            painter.setPen(QPen(border, 1))
            painter.drawRoundedRect(pill, 3, 3)
            painter.setPen(text)
            label = pill.adjusted(6, 0, -18, 0)
            painter.drawText(
                label,
                Qt.AlignmentFlag.AlignVCenter,
                QFontMetrics(tiny).elidedText(family, Qt.TextElideMode.ElideRight, max(0, label.width())),
            )
            painter.drawText(pill.adjusted(pill.width() - 16, 0, -3, 0), Qt.AlignmentFlag.AlignCenter, "↗")
        # Details is available even when a file cannot be downloaded.
        info = self.details_rect(rect)
        painter.setBrush(QColor(21, 21, 21, 217))
        painter.setPen(QPen(SECTION_BORDER, 1))
        painter.drawRoundedRect(info, 4, 4)
        self._details_icon.paint(painter, info.adjusted(3, 3, -3, -3))
        # Top left: the checkbox, then the badges.
        box = self.check_rect(rect)
        painter.setPen(QPen(QColor("#909090"), 1))
        painter.setBrush(ACCENT if selected else QColor(30, 30, 30, 217))
        painter.drawRoundedRect(box, 2, 2)
        if selected:
            painter.setPen(QColor("#ffffff"))
            painter.drawText(box, Qt.AlignmentFlag.AlignCenter, "✓")
        y = rect.top() + 28
        dark = QColor(21, 21, 21, 199)
        if card.nsfw_label:
            y = self._chip(painter, "NSFW", rect, y, dark, WARNING_BORDER, WARNING, right=False)
        if card.availability and card.availability.casefold() != "public":
            label = "Early access" if "early" in card.availability.casefold() else card.availability
            self._chip(painter, label, rect, y, dark, WARNING_BORDER, WARNING, right=False)
        # Download remains available for other versions even if one version is already in the LoRA store.
        state = self._state_of(card)
        painter.setFont(small)
        if state or (hovered and card.problem and not card.downloadable):
            label = state or "Unavailable"
            width = min(QFontMetrics(small).horizontalAdvance(label) + 14, rect.width() - 16)
            pill = QRect(rect.right() - width - 8, rect.bottom() - 98, width, 22)
            painter.setPen(QPen(QColor(255, 255, 255, 46), 1))
            painter.setBrush(QColor(21, 21, 21, 199))
            painter.drawRoundedRect(pill, 3, 3)
            painter.setPen(TEXT)
            painter.drawText(
                pill,
                Qt.AlignmentFlag.AlignCenter,
                QFontMetrics(small).elidedText(label, Qt.TextElideMode.ElideRight, width - 8),
            )
        # Tag pills stay visible even while the hover detail overlay is painted.
        tag_font = QFont(small)
        tag_font.setBold(True)
        painter.setFont(tag_font)
        visible_tags = self.tag_rects(card, rect, option.font)
        for bounds, tag in visible_tags:
            active = self.hovered_tag == (card.model_id, tag)
            painter.setPen(QPen(FOCUS_BORDER if active else SELECTION_BORDER, 1))
            painter.setBrush(SELECTION_HOVER if active else SELECTION)
            painter.drawRoundedRect(bounds, 4, 4)
            painter.setPen(SELECTION_TEXT)
            painter.drawText(
                bounds,
                Qt.AlignmentFlag.AlignCenter,
                QFontMetrics(tag_font).elidedText(tag, Qt.TextElideMode.ElideRight, bounds.width() - 8),
            )
        hidden_tags = len(card.tags) - len(visible_tags)
        if hidden_tags and visible_tags:
            right = visible_tags[-1][0].right() + 5
            remaining = QRect(right, rect.bottom() - 73, rect.right() - right - 8, 19)
            if remaining.width() >= 23:
                painter.setPen(SECONDARY)
                painter.drawText(remaining, Qt.AlignmentFlag.AlignVCenter, f"+{hidden_tags}")
        if hovered and card.downloadable:
            action = self.button_rect(rect)
            painter.setPen(QPen(ACCENT_HOVER, 1))
            painter.setBrush(ACCENT)
            painter.drawRoundedRect(action, 4, 4)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#ffffff"))
            cx, cy = action.center().x(), action.center().y()
            multiple = len(card.options) > 1
            # Smaller filled arrow (~11px); a short baseline distinguishes multi-version choices.
            tip = cy + (2 if multiple else 5)
            wing = cy - (2 if multiple else 1)
            painter.drawPolygon(
                QPolygon(
                    [
                        QPoint(cx - 2, cy - 5),
                        QPoint(cx + 2, cy - 5),
                        QPoint(cx + 2, wing),
                        QPoint(cx + 5, wing),
                        QPoint(cx, tip),
                        QPoint(cx - 5, wing),
                        QPoint(cx - 2, wing),
                    ]
                )
            )
            if multiple:
                painter.drawRect(QRect(cx - 5, cy + 5, 10, 2))
        painter.setClipping(False)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if selected:
            painter.setPen(QPen(SELECTION, 3))
            painter.drawRect(rect.adjusted(-1, -1, 0, 0))
            painter.setPen(QPen(SELECTION_BORDER, 1))
            painter.drawRect(rect)
        else:
            painter.setPen(QPen(SECTION_BORDER, 1))
            painter.drawRect(rect)
        painter.restore()

    @staticmethod
    def _hover_panel(painter: QPainter, rect: QRect, card: gallery.GalleryCard, font: QFont) -> None:
        """The design's hover overlay: base model, version, trigger words, tags, rating, published."""
        painter.fillRect(rect, QColor(15, 15, 15, 209))
        rows = [
            ("Base model", card.base_model or "–"),
            ("Version", card.version_name or "–"),
        ]
        if card.trained_words:
            rows.append(("Trigger words", ", ".join(card.trained_words[:6])))
        if card.tags:
            rows.append(("Tags", ", ".join(card.tags[:6])))
        if card.thumbs_up is not None or card.thumbs_down is not None:
            rows.append(("Rating", f"thumbs up {compact(card.thumbs_up or 0)} / down {compact(card.thumbs_down or 0)}"))
        if card.published:
            rows.append(("Published", card.published))
        if len(card.options) > 1:
            rows.append(("Versions", f"{len(card.options)} downloadable"))
        if card.problem:
            rows.append(("Note", card.problem))
        painter.setFont(font)
        metrics = QFontMetrics(font)
        y = rect.top() + 34
        width = rect.width() - 16
        for label, value in rows:
            if y + 16 > rect.bottom() - 76:
                break
            painter.setPen(SECONDARY)
            painter.drawText(QRect(rect.left() + 8, y, width, 16), Qt.AlignmentFlag.AlignVCenter, label)
            offset = metrics.horizontalAdvance(label) + 6
            painter.setPen(TEXT)
            painter.drawText(
                QRect(rect.left() + 8 + offset, y, width - offset, 16),
                Qt.AlignmentFlag.AlignVCenter,
                metrics.elidedText(value, Qt.TextElideMode.ElideRight, width - offset),
            )
            y += 17

    @staticmethod
    def _chip(
        painter: QPainter, text: str, rect: QRect, y: int, fill: QColor, border: QColor, colour: QColor, *, right: bool
    ) -> int:
        metrics = painter.fontMetrics()
        width = min(metrics.horizontalAdvance(text) + 14, rect.width() - 40)
        box = QRect(rect.right() - 6 - width if right else rect.left() + 6, y, width, 18)
        painter.setPen(QPen(border, 1))
        painter.setBrush(fill)
        painter.drawRoundedRect(box, 3, 3)
        painter.setPen(colour)
        painter.drawText(
            box, Qt.AlignmentFlag.AlignCenter, metrics.elidedText(text, Qt.TextElideMode.ElideRight, width - 8)
        )
        return y + 21


class _Resized(QObject):
    """Invoke a layout callback when its watched widget is resized."""

    def __init__(self, callback, parent: QObject):
        super().__init__(parent)
        self._callback = callback

    def eventFilter(self, _watched, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Resize:
            self._callback()
        return False


class _CardActionFilter(QObject):
    """Keep Details, tag, link and Download actions separate from card selection."""

    def __init__(
        self,
        view: QListWidget,
        delegate: CardDelegate,
        on_download: Callable[[gallery.GalleryCard], None],
        on_tag: Callable[[str], None],
        on_details: Callable[[gallery.GalleryCard], None] | None = None,
    ):
        super().__init__(view.viewport())
        self._view, self._delegate = view, delegate
        self._on_download, self._on_tag, self._on_details = on_download, on_tag, on_details
        self._pressed_details: int | None = None
        self._pointing = False
        self._pressed_link: str | None = None

    def _set_hover(self, target: tuple[int, str] | None, pointing: bool) -> None:
        """Repaint only when the hovered tag changes; keep the normal card cursor elsewhere."""
        if self._delegate.hovered_tag != target:
            self._delegate.hovered_tag = target
            self._view.viewport().update()
        if self._pointing != pointing:
            self._pointing = pointing
            if pointing:
                self._view.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
            else:
                self._view.viewport().unsetCursor()

    def eventFilter(self, _watched, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Leave:
            self._set_hover(None, False)
            return False
        moving = event.type() == QEvent.Type.MouseMove
        tooltip = event.type() == QEvent.Type.ToolTip
        button_event = (
            event.type()
            in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick)
            and event.button() == Qt.MouseButton.LeftButton
        )
        if not (moving or tooltip or button_event):
            return False
        position = event.pos() if tooltip else event.position().toPoint()
        item = self._view.itemAt(position)
        card = item.data(CARD_ROLE) if item is not None else None
        url, exact = None, False
        details = False
        if isinstance(card, gallery.GalleryCard):
            rect = self._view.visualItemRect(item).adjusted(1, 1, -1, -1)
            details = self._on_details is not None and CardDelegate.details_rect(rect).contains(position)
            family = CardDelegate.family_at(card, rect, self._view.font(), position)
            if family is not None:
                url, exact = card.family_page(family)
        if event.type() == QEvent.Type.MouseButtonRelease:
            pressed_details, self._pressed_details = self._pressed_details, None
            if pressed_details is not None:
                if details and card.model_id == pressed_details and self._on_details is not None:
                    self._on_details(card)
                return True
            pressed, self._pressed_link = self._pressed_link, None
            if pressed and url == pressed:
                QDesktopServices.openUrl(QUrl(url))
            return pressed is not None
        if button_event:
            self._pressed_link = None
            self._pressed_details = None
            if details:
                self._pressed_details = card.model_id
                return True
            if url:
                self._pressed_link = url if event.type() == QEvent.Type.MouseButtonPress else ""
                return True
            if event.type() != QEvent.Type.MouseButtonPress:
                return False
        if not isinstance(card, gallery.GalleryCard):
            if moving:
                self._set_hover(None, False)
            return False
        tag = CardDelegate.tag_at(card, rect, self._view.font(), position)
        download = card.downloadable and CardDelegate.button_rect(rect).contains(position)
        if moving:
            self._set_hover(
                (card.model_id, tag) if tag is not None else None, bool(url) or tag is not None or download or details
            )
            return False
        if tooltip and details:
            QToolTip.showText(event.globalPos(), "LoRA details", self._view.viewport())
            return True
        if tooltip and url:
            action = "Open this version on Civitai" if exact else "Open the model page on Civitai"
            QToolTip.showText(event.globalPos(), action, self._view.viewport())
            return True
        if tag is not None:
            if tooltip:
                QToolTip.showText(event.globalPos(), f"Add tag: {tag}", self._view.viewport())
            else:
                self._on_tag(tag)
            return True
        if download:
            if tooltip:
                action = "Download this version" if len(card.options) == 1 else "Choose versions to download"
                QToolTip.showText(event.globalPos(), action, self._view.viewport())
            else:
                self._on_download(card)
            return True
        return False


class _BulkCheckboxCell(QWidget):
    """Center DTFlow's standard QCheckBox and include the entire cell in its click target."""

    def __init__(self, checkbox: QCheckBox, parent: QWidget | None = None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(checkbox)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        checkbox = self.findChild(QCheckBox)
        if event.button() == Qt.MouseButton.LeftButton and checkbox is not None and checkbox.isEnabled():
            checkbox.toggle()
            event.accept()
            return
        super().mousePressEvent(event)


class FamilyRowCheckBox(QCheckBox):
    """Keep the native checkbox behavior but make its whole row clickable."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def hitButton(self, pos: QPoint) -> bool:
        return self.rect().contains(pos)


class _FamilyComboFilter(QObject):
    """Open a multi-checkbox menu from the existing theme-styled QComboBox."""

    def __init__(self, combo: QWidget, show: Callable[[], None]):
        super().__init__(combo)
        self._combo, self._show = combo, show

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is not self._combo:
            return False
        if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            self._show()
            return True
        if event.type() == QEvent.Type.KeyPress and event.key() in (
            Qt.Key.Key_Space,
            Qt.Key.Key_Return,
            Qt.Key.Key_Enter,
            Qt.Key.Key_Down,
        ):
            self._show()
            return True
        return False


class GalleryTab(QObject):
    """Continuous-scroll Civitai model gallery and explicit version/file selection."""

    eligibility_changed = Signal(int, int)

    def __init__(
        self,
        form: QWidget,
        *,
        runner: AsyncRunner,
        download: Callable[[list[civitai.CivitaiVersion]], int],
        state_of: Callable[[gallery.GalleryCard], str],
        version_state: Callable[[civitai.CivitaiVersion], str],
        state_dir: Path | None = None,
        no_cache: bool = False,
    ):
        super().__init__(form)
        self.form, self._runner, self._download = form, runner, download
        self._state_of, self._version_state = state_of, version_state
        self._preferences_state = Path(state_dir) if state_dir is not None else None
        self._no_cache = no_cache
        self._catalogue_loaded = False
        self._catalogue_labels: tuple[str, ...] = ()
        self._observed_family_labels: tuple[str, ...] = ()
        try:
            preferences = (
                load_civitai_browse_preferences(self._preferences_state) if self._preferences_state is not None else {}
            )
        except SettingsError:
            log.warning("Browse Civitai preferences unavailable; existing settings were not changed")
            preferences = {}
        self._preferences_timer = QTimer(self)
        self._preferences_timer.setSingleShot(True)
        self._preferences_timer.setInterval(450)
        self._preferences_timer.timeout.connect(self._save_preferences)
        self._family_choices = gallery.family_choices()
        self._family_mode = preferences.get("family_mode", "supported")
        supported_keys = {key for key, _ in self._family_choices}
        # A previously exact label may now belong to a converter or browse-only group.
        self._selected_families = tuple(
            dict.fromkeys(
                gallery.provider_family_key("civitai", key.removeprefix("civitai:"))
                if key.startswith("civitai:")
                else key
                for key in preferences.get("families", ())
                if key in supported_keys
                or (key.startswith("civitai:") and len(key) > len("civitai:"))
                or ((group := gallery.provider_browse_group("civitai", key)) is not None and key == group.key)
            )
        )
        if self._family_mode == "selected" and not self._selected_families:
            self._family_mode = "supported"
        self._catalogue_labels = gallery.filter_labels(self._selected_families) if self._selected_families else ()
        self._family_choices = gallery.family_choices(self._catalogue_labels)
        self._family_popup: QMenu | None = None
        self._selected_tags: tuple[str, ...] = tuple(preferences.get("tags", ()))
        self._keyword_tag_mode = preferences.get("keyword_tag_mode", "and")
        self._tag_match_mode = preferences.get("tag_match_mode", "or")
        self._search_session: gallery.GallerySearch | None = None
        self.cards: list[gallery.GalleryCard] = []
        self._cursor: str | None = None
        self._seen_cursors: set[str] = set()
        self._has_more = False  # no listing until keywords or tags are explicitly submitted
        self._initial_pages_done = False
        self._paused_empty = False
        self._generation = 0
        self._loading = False
        self._loaded = False
        self._pending: set[str] = set()
        self._pixmaps: OrderedDict[str, QPixmap] = OrderedDict()
        self._cache = gallery.ThumbnailCache()
        self._thumb_client = None
        self._bulk_rows: list[tuple[gallery.GalleryCard, gallery.VersionOption]] = []
        self._bulk_selected: set[tuple[int, int | None]] = set()
        self._previous_selected_models: set[int] = set()
        self._building_table = False

        view: QListWidget = form.galleryList
        self._view = view
        view.setViewMode(QListView.ViewMode.IconMode)
        view.setResizeMode(QListView.ResizeMode.Adjust)
        view.setMovement(QListView.Movement.Static)
        view.setUniformItemSizes(True)
        view.setWrapping(True)
        view.setSpacing(0)
        view.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)
        view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        view.verticalScrollBar().setSingleStep(
            WHEEL_STEP_PX
        )  # smaller wheel increments than Qt's card-sized automatic step
        view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        view.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        view.setMouseTracking(True)
        view.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._delegate = CardDelegate(view, self._pixmaps, state_of)
        self._delegate.download_requested.connect(self._download_card)
        self._delegate.tag_requested.connect(self._add_tag)
        view.setItemDelegate(self._delegate)
        self._details = LoraDetailsPopup(
            form, runner, self._preferences_state, load_thumbnail=self._read_example_thumbnail
        )
        self._card_action_filter = _CardActionFilter(
            view, self._delegate, self._download_card, self._add_tag, self._open_details
        )
        view.viewport().installEventFilter(self._card_action_filter)
        self._family_page_shortcut = QShortcut(QKeySequence("Shift+F10"), view)
        self._family_page_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._family_page_shortcut.activated.connect(self._show_family_pages)
        form.downloadsTabs.currentChanged.connect(self._details.close)
        self._spinner = _SpinningRing(view.viewport())
        self._spinner.hide()
        self._resized = _Resized(self._fit, view)
        view.viewport().installEventFilter(self._resized)
        view.verticalScrollBar().valueChanged.connect(self._on_scroll)

        for sort in gallery.SORTS:
            form.gallerySortCombo.addItem(sort)
        form.galleryFamilyCombo.addItem("Supported only")
        self._family_filter = _FamilyComboFilter(form.galleryFamilyCombo, self._show_family_menu)
        form.galleryFamilyCombo.installEventFilter(self._family_filter)
        self._update_family_summary()
        for period, label in zip(
            gallery.PERIODS, ("All time", "This year", "This month", "This week", "Today"), strict=True
        ):
            form.galleryPeriodCombo.addItem(label, period)
        sort_index = form.gallerySortCombo.findText(preferences.get("sort", gallery.SORTS[0]))
        form.gallerySortCombo.setCurrentIndex(max(0, sort_index))
        period_index = form.galleryPeriodCombo.findData(preferences.get("period", gallery.PERIODS[0]))
        form.galleryPeriodCombo.setCurrentIndex(max(0, period_index))
        form.gallerySearchEdit.setMaxLength(gallery.MAX_QUERY)
        form.gallerySearchEdit.setText(preferences.get("query", ""))
        self._filter_row_mode: str | None = None
        self._filter_row_resized = _Resized(self._layout_filter_row, form.browseTab)
        form.browseTab.installEventFilter(self._filter_row_resized)
        self._layout_filter_row()
        host = form.galleryTagChipsSlot
        tag_layout = QHBoxLayout(host)
        tag_layout.setContentsMargins(0, 0, 0, 0)
        self._tags = ValueChips(host)
        self._tags.setObjectName("galleryTagValueChips")
        self._tags.configure(
            "text",
            "Tags",
            add_first=True,
            control_height=23,
            label=lambda value: value if len(value) <= 24 else value[:23] + "…",
        )
        tag_editor = self._tags.findChild(QLineEdit)
        if tag_editor is not None:
            tag_editor.setPlaceholderText("Add tag…")
            tag_editor.setMaxLength(gallery.MAX_TAG_LENGTH)
            tag_editor.setFixedWidth(140)
        self._tags.setText("; ".join(self._selected_tags))
        tag_layout.addWidget(self._tags)
        self._tags.textChanged.connect(self._tags_changed)

        # Designer owns the fixed controls; this controller owns only their behavior and persistence.
        self._modes_host = form.galleryModesHost
        self._mode_groups = {
            "keyword_tag_mode": form.galleryKeywordTagModeGroup,
            "tag_match_mode": form.galleryTagMatchModeGroup,
        }
        self._mode_buttons = {
            "keyword_tag_mode": form.galleryKeywordTagModeButton,
            "tag_match_mode": form.galleryTagMatchModeButton,
        }
        for key, button in self._mode_buttons.items():
            button.clicked.connect(lambda _checked=False, setting=key: self._toggle_filter_mode(setting))
        self._update_mode_controls()
        form.gallerySearchButton.clicked.connect(self.search)
        form.galleryPeriodCombo.currentIndexChanged.connect(self._filters_changed)
        form.gallerySearchEdit.returnPressed.connect(self.search)
        form.gallerySearchEdit.textChanged.connect(self._keyword_changed)
        form.gallerySortCombo.currentIndexChanged.connect(self._filters_changed)
        form.galleryDownloadButton.clicked.connect(self.download_selected)
        form.galleryContinueButton.clicked.connect(self._continue_after_empty)
        form.galleryContinueButton.hide()
        view.itemSelectionChanged.connect(self._selection_changed)

        table = form.galleryVersionsTable
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(28)
        table.setColumnWidth(0, 32)
        table.setColumnWidth(2, 135)
        table.setColumnWidth(3, 115)
        table.setColumnWidth(4, 82)
        table.setColumnWidth(5, 175)
        table.horizontalHeader().setStretchLastSection(False)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.cellClicked.connect(self._bulk_row_clicked)
        form.gallerySelectAllVersions.clicked.connect(self._select_all_versions)
        form.galleryClearVersions.clicked.connect(self._clear_versions)
        form.galleryVersionsBox.hide()
        form.galleryNote.hide()
        self._selection_changed()
        runner.shutdown_started.connect(self.shutdown)

    def _mark_preferences_changed(self) -> None:
        if self._preferences_state is not None:
            self._preferences_timer.start()

    def _save_preferences(self) -> None:
        """Persist inputs without persisting cards, cursors, thumbnails or network credentials."""
        if self._preferences_state is None:
            return
        try:
            save_civitai_browse_preferences(
                self._preferences_state,
                {
                    "query": self.form.gallerySearchEdit.text(),
                    "sort": self.form.gallerySortCombo.currentText(),
                    "period": self.form.galleryPeriodCombo.currentData(),
                    "families": list(self._selected_families),
                    "family_mode": self._family_mode,
                    "tags": list(self._selected_tags),
                    "keyword_tag_mode": self._keyword_tag_mode,
                    "tag_match_mode": self._tag_match_mode,
                },
            )
        except (SettingsError, OSError):
            log.warning("Browse Civitai inputs could not be saved; settings file left unchanged")
            self.form.gallerySearchEdit.setToolTip("Search settings could not be saved; see Logs.")
        else:
            self.form.gallerySearchEdit.setToolTip("Type keywords and press Enter, or filter by tags.")

    def _update_mode_controls(self) -> None:
        """Keep saved choices while hiding operators that cannot affect this search."""
        keyword = bool(self.form.gallerySearchEdit.text().strip())
        visible = {
            "keyword_tag_mode": keyword and bool(self._selected_tags),
            "tag_match_mode": len(self._selected_tags) > 1,
        }
        for key, group in self._mode_groups.items():
            mode = self._keyword_tag_mode if key == "keyword_tag_mode" else self._tag_match_mode
            button = self._mode_buttons[key]
            button.setText(mode.upper())
            subject = "Search keywords and selected tags" if key == "keyword_tag_mode" else "Selected tags"
            button.setAccessibleName(f"{subject}: {mode.upper()}")
            button.setToolTip(f"{subject} use {mode.upper()}. Click to switch to {'OR' if mode == 'and' else 'AND'}.")
            group.setVisible(visible[key])
        self._modes_host.setVisible(any(visible.values()))
        self.form.galleryTagsLabel.setToolTip(
            f"Selected tags match {self._tag_match_mode.upper()}; keywords and tags use "
            f"{self._keyword_tag_mode.upper()} when both are present."
        )

    def _toggle_filter_mode(self, key: str) -> None:
        """Switch an operator, save it, and refresh only an already active Browse tab."""
        if key == "keyword_tag_mode":
            self._keyword_tag_mode = "or" if self._keyword_tag_mode == "and" else "and"
        else:
            self._tag_match_mode = "and" if self._tag_match_mode == "or" else "or"
        self._update_mode_controls()
        self._mark_preferences_changed()
        if self._loaded and (self.form.gallerySearchEdit.text().strip() or self._selected_tags):
            self.search()

    def _filters_changed(self, *_args) -> None:
        self._mark_preferences_changed()
        if self._loaded and (self.form.gallerySearchEdit.text().strip() or self._selected_tags):
            self.search()

    def _add_tag(self, value: str) -> None:
        """Add a card's exact tag to the filter without selecting or downloading its model."""
        tag = value.strip()
        if not tag:
            return
        if any(existing.casefold() == tag.casefold() for existing in self._selected_tags):
            self.form.galleryStatus.setText("That tag is already selected.")
            return
        if len(self._selected_tags) >= gallery.MAX_TAGS:
            self.form.galleryStatus.setText(f"Select up to {gallery.MAX_TAGS} tags.")
            return
        self._tags.add_values(tag)

    def _tags_changed(self) -> None:
        """Normalize typed chips and refresh a running search only after a tag is applied."""
        unique: dict[str, str] = {}
        for value in self._tags.values():
            tag = value.strip()[: gallery.MAX_TAG_LENGTH]
            if tag:
                unique.setdefault(tag.casefold(), tag)
        values = tuple(unique.values())
        if len(values) > gallery.MAX_TAGS:
            self._tags.setText("; ".join(self._selected_tags))
            self.form.galleryStatus.setText(f"Select up to {gallery.MAX_TAGS} tags.")
            return
        if values != self._tags.values():
            self._tags.setText("; ".join(values))
            return
        if values == self._selected_tags:
            return
        adding = len(values) > len(self._selected_tags)
        self._selected_tags = values
        self._update_mode_controls()
        if adding:
            editor = self._tags.findChild(QLineEdit)
            if editor is not None:
                editor.clear()
        self._mark_preferences_changed()
        if self._loaded:
            self.search()

    def _layout_filter_row(self) -> None:
        """Keep filter labels readable and wrap controls when the Browse pane narrows."""
        form = self.form
        sort, families, period = form.gallerySortCombo, form.galleryFamilyCombo, form.galleryPeriodCombo
        labels = (
            gallery.SORTS,
            (
                "Supported only",
                "All",
                *(name for _, name in self._family_choices),
                *(f"{count} families" for count in range(2, len(self._family_choices) + 1)),
            ),
            ("All time", "This year", "This month", "This week", "Today"),
        )
        for combo, options in zip((sort, families, period), labels, strict=True):
            combo.setFixedWidth(styled_combo_width(combo, options))

        row = form.gallerySearchRow
        spacing = row.horizontalSpacing()
        fixed = (sort, families, period)
        fixed_widths = [widget.width() for widget in fixed]
        search_width = form.gallerySearchButton.sizeHint().width()
        outer = form.browseTab.layout().contentsMargins()
        inner = row.contentsMargins()
        horizontal_inset = outer.left() + outer.right() + inner.left() + inner.right()
        available = max(0, form.browseTab.contentsRect().width() - horizontal_inset)
        wide_width = form.gallerySearchEdit.minimumWidth() + sum(fixed_widths) + search_width + 4 * spacing
        if available >= wide_width:
            mode = "wide"
            per_line = 3
        else:
            # Qt grid columns are shared across rows, including the Search button's column.
            # Pack only as many fixed-width dropdowns as can fit beside that reserved column.
            usable = max(0, available - search_width - spacing)
            per_line = 1
            for number in (3, 2):
                if sum(fixed_widths[:number]) + number * spacing <= usable:
                    per_line = number
                    break
            mode = f"wrapped-{per_line}"
        if mode == self._filter_row_mode:
            return
        for widget in (form.gallerySearchEdit, *fixed, form.gallerySearchButton):
            row.removeWidget(widget)
        for column in range(5):
            row.setColumnStretch(column, 0)
        if mode == "wide":
            row.addWidget(form.gallerySearchEdit, 0, 0)
            for column, widget in enumerate(fixed, start=1):
                row.addWidget(widget, 0, column)
            row.addWidget(form.gallerySearchButton, 0, 4)
            row.setColumnStretch(0, 1)
        else:
            row.addWidget(form.gallerySearchEdit, 0, 0, 1, 4)
            row.addWidget(form.gallerySearchButton, 0, 4)
            for index, widget in enumerate(fixed):
                row.addWidget(widget, 1 + index // per_line, index % per_line)
            row.setColumnStretch(3, 1)
        self._filter_row_mode = mode

    def _update_family_summary(self) -> None:
        combo = self.form.galleryFamilyCombo
        labels = [label for key, label in self._family_choices if key in self._selected_families]
        title = (
            "All"
            if self._family_mode == "all"
            else "Supported only"
            if self._family_mode == "supported"
            else labels[0]
            if len(labels) == 1
            else f"{len(labels)} families"
        )
        combo.setItemText(0, title)
        combo.setAccessibleName("Filter Civitai LoRAs by families")
        combo.setToolTip(
            "Show only families supported by DTFlow’s converter."
            if self._family_mode == "supported"
            else "Show all Civitai families, including those not supported by DTFlow’s converter."
            if self._family_mode == "all"
            else "Match any selected family: " + ", ".join(labels)
        )

    def _set_families(self, selected: tuple[str, ...], mode: str = "selected") -> None:
        available = {key for key, _label in self._family_choices}
        choices = set(selected) & available
        if len(choices) > 512:
            self.form.galleryStatus.setText("Select at most 512 families; use All for unrestricted browsing.")
            return
        updated = tuple(key for key, _label in self._family_choices if key in choices)
        if mode == "selected" and not updated:
            mode = "supported"
        if mode != "selected":
            updated = ()
        if updated == self._selected_families and mode == self._family_mode:
            return
        self._selected_families = updated
        self._family_mode = mode
        self._update_family_summary()
        self._mark_preferences_changed()
        if self._family_popup is None:
            self._filters_changed()

    def _set_family_menu_focus(self, opened: bool) -> None:
        """Match the combo's focus border to its separate checkbox menu."""
        combo = self.form.galleryFamilyCombo
        combo.setProperty("menuOpen", opened)
        combo.style().unpolish(combo)
        combo.style().polish(combo)
        combo.update()

    def _show_family_menu(self) -> None:
        """Keep a multi-checkbox popover open while users select several families."""
        combo = self.form.galleryFamilyCombo
        if self._family_popup is not None:
            return
        menu = QMenu(combo)
        menu.setObjectName("civitaiFamilyMenu")
        self._family_popup = menu
        # The checkbox menu is a separate QMenu, so QComboBox:on never activates.
        # Preserve the full focus border while that menu owns keyboard focus.
        self._set_family_menu_focus(True)
        initial_families = (self._family_mode, self._selected_families)
        file = QFile(str(Path(__file__).with_name("forms") / "civitai_families.ui"))
        if not file.open(QIODevice.OpenModeFlag.ReadOnly):
            self._family_popup = None
            self._set_family_menu_focus(False)
            menu.deleteLater()
            self.form.galleryStatus.setText("The family filter form could not be opened.")
            return
        try:
            loader = QUiLoader()
            loader.registerCustomWidget(FamilyRowCheckBox)
            panel = loader.load(file, menu)
        finally:
            file.close()
        if panel is None:
            self._family_popup = None
            self._set_family_menu_focus(False)
            menu.deleteLater()
            self.form.galleryStatus.setText("The family filter form could not be loaded.")
            return
        panel.setMinimumWidth(max(160, combo.width()))
        aggregates = {
            "supported": panel.findChild(QCheckBox, "supportedOnlyCheck"),
            "all": panel.findChild(QCheckBox, "allFamiliesCheck"),
        }
        boxes: dict[str, QCheckBox] = {}

        def synchronise() -> None:
            for mode, box in aggregates.items():
                box.blockSignals(True)
                box.setChecked(self._family_mode == mode)
                box.blockSignals(False)
            for key, box in boxes.items():
                box.blockSignals(True)
                box.setChecked(self._family_mode == "selected" and key in self._selected_families)
                box.blockSignals(False)

        def aggregate(mode: str) -> None:
            self._set_families((), mode)
            synchronise()

        for mode, box in aggregates.items():
            box.toggled.connect(lambda _checked, value=mode: aggregate(value))
        supported_keys = {key for key, _label in gallery.family_choices()}

        def individual(key: str, checked: bool) -> None:
            chosen = set(self._selected_families) if self._family_mode == "selected" else set()
            chosen.add(key) if checked else chosen.discard(key)
            self._set_families(tuple(chosen))
            synchronise()

        for key, label in self._family_choices:
            supported = key in supported_keys
            host = panel.findChild(QWidget, "supportedFamilyHost" if supported else "unsupportedFamilyHost")
            checkbox = FamilyRowCheckBox(host)
            checkbox.setText(label)
            checkbox.setProperty("conversionUnsupported", not supported)
            status = "DTFlow conversion supported" if supported else gallery.UNSUPPORTED_CONVERSION_TEXT
            checkbox.setAccessibleName(f"Include {label} models. {status}")
            members = gallery.filter_labels((key,))
            detail = f"{label}: {status}"
            if len(members) > 1:
                detail += "\nCivitai: " + ", ".join(members)
            checkbox.setToolTip(detail)
            checkbox.toggled.connect(lambda checked, family_key=key: individual(family_key, checked))
            boxes[key] = checkbox
            host.layout().addWidget(checkbox)
        synchronise()
        action = QWidgetAction(menu)
        action.setDefaultWidget(panel)
        menu.addAction(action)

        def closed() -> None:
            self._family_popup = None
            self._set_family_menu_focus(False)
            if (self._family_mode, self._selected_families) != initial_families:
                # One Civitai request after the user finishes multiple checkbox changes.
                self._filters_changed()
            menu.deleteLater()

        menu.aboutToHide.connect(closed)
        menu.popup(combo.mapToGlobal(QPoint(0, combo.height())))
        QTimer.singleShot(0, lambda: panel.findChild(QCheckBox).setFocus() if self._family_popup is menu else None)

    def focus_search(self) -> None:
        """Place typing focus on the keyword field whenever Downloads opens on Browse."""
        self.form.gallerySearchEdit.setFocus(Qt.FocusReason.OtherFocusReason)
        self.form.gallerySearchEdit.selectAll()

    def _fit(self) -> None:
        """Fit square cells across the viewport, retaining the original compact gallery density."""
        viewport = self._view.viewport()
        self._spinner.move(
            (viewport.width() - self._spinner.width()) // 2, (viewport.height() - self._spinner.height()) // 2
        )
        width = viewport.width()
        columns = max(MIN_COLUMNS, round(width / (CARD + GAP)))
        cell = max(120, width // columns)
        if cell == self._delegate.side + GAP:
            return
        self._delegate.side = cell - GAP
        self._view.setGridSize(QSize(cell, cell))
        for row in range(self._view.count()):
            self._view.item(row).setSizeHint(QSize(cell - GAP, cell - GAP))
        self._view.doItemsLayout()
        self._load_visible_covers()

    def _show_empty_state(self, message: str) -> None:
        """Display a clear message in the gallery area when there are no cards to show."""
        self.form.galleryEmptyState.setText(message)
        self.form.galleryResultsStack.setCurrentWidget(self.form.galleryEmptyPage)

    def ensure_loaded(self) -> None:
        """Restore input state without implicitly replaying a network search on startup."""
        if not self._loaded:
            self._loaded = True
            prompt = (
                "Press Enter or Search to browse Civitai."
                if self.form.gallerySearchEdit.text().strip() or self._selected_tags
                else "Enter keywords or add a tag to search Civitai."
            )
            self.form.galleryStatus.setText(prompt)
            self._show_empty_state(prompt)
        if not self._catalogue_loaded and not self._runner.closed:
            self._catalogue_loaded = True

            async def cached():
                return await asyncio.to_thread(
                    civitai_catalogue.load_catalogue, self._preferences_state, no_cache=self._no_cache
                )

            def loaded(labels, failure):
                if labels is not None and failure is None:
                    self._add_catalogue_labels(labels, replace=True)

                async def refresh():
                    return await asyncio.to_thread(
                        civitai_catalogue.refresh_catalogue, self._preferences_state, no_cache=self._no_cache
                    )

                def refreshed(values, error):
                    if error is None and values is not None:
                        self._add_catalogue_labels(values, replace=True)
                    else:
                        self.form.galleryFamilyCombo.setToolTip(
                            self.form.galleryFamilyCombo.toolTip()
                            + " Catalogue refresh unavailable; cached choices remain usable. All still works."
                        )

                if not self._runner.closed:
                    self._runner.submit(refresh(), refreshed)

            self._runner.submit(cached(), loaded)

    def _add_catalogue_labels(self, labels: tuple[str, ...], *, replace: bool = False) -> None:
        if replace:
            self._catalogue_labels = labels
        else:
            self._observed_family_labels = tuple(dict.fromkeys((*self._observed_family_labels, *labels)))
        selected = gallery.filter_labels(self._selected_families) if self._selected_families else ()
        choices = gallery.family_choices((*self._catalogue_labels, *self._observed_family_labels, *selected))
        if choices == self._family_choices:
            return
        self._family_choices = choices
        self._update_family_summary()
        self._layout_filter_row()

    def shutdown(self) -> None:
        self._details.close()
        if self._preferences_timer.isActive():
            self._preferences_timer.stop()
            self._save_preferences()
        self._generation += 1
        self._spinner.timer.stop()
        if self._thumb_client is not None:
            try:
                self._thumb_client.close()
            except Exception:
                log.debug("thumbnail client close failed", exc_info=True)
            self._thumb_client = None

    def refresh_states(self) -> None:
        """Repaint exact version states after any download state change."""
        self._view.viewport().update()
        self._selection_changed()

    # ---------------------------------------------------------------------------------------- continuous listing
    def search(self) -> None:
        """Start an explicit keyword and/or tag search; preserve existing downloads."""
        self._details.close()
        if self._runner.closed:
            return
        if self._preferences_timer.isActive():
            self._preferences_timer.stop()
        self._save_preferences()
        self._generation += 1
        self._cursor = None
        self._seen_cursors.clear()
        self._search_session = gallery.GallerySearch(
            self.form.gallerySearchEdit.text(),
            self._selected_tags,
            self.form.gallerySortCombo.currentText(),
            gallery.ALL_FAMILIES
            if self._family_mode == "all"
            else self._selected_families
            if self._family_mode == "selected"
            else (),
            self.form.galleryPeriodCombo.currentData(),
            keyword_tag_mode=self._keyword_tag_mode,
            tag_match_mode=self._tag_match_mode,
        )
        self._has_more = self._search_session.active
        self._initial_pages_done = False
        self._paused_empty = False
        self.form.galleryContinueButton.setText("Search further")
        self.form.galleryContinueButton.hide()
        self._loaded = True
        self.cards.clear()
        self._pending.clear()
        self._view.clear()
        self._bulk_selected.clear()
        self._previous_selected_models.clear()
        self._selection_changed()
        self.form.galleryNote.hide()
        # Keep bounded cover caches across searches; no Civitai image is written to disk.
        self._busy(False)
        if not self._has_more:
            prompt = "Enter keywords or add a tag to search Civitai."
            self.form.galleryStatus.setText(prompt)
            self._show_empty_state(prompt)
            return
        self._fetch()

    def _keyword_changed(self, value: str) -> None:
        """Do not continue a previous query while the user is editing different keywords."""
        self._update_mode_controls()
        self._mark_preferences_changed()
        if not self._loaded:
            return
        if not value.strip():
            self.search()
        else:
            self._has_more = False
            self.form.galleryStatus.setText("Press Enter or Search to browse Civitai.")
            if not self.cards:
                self._show_empty_state("Press Enter or Search to browse Civitai.")
            # A running request cannot be cancelled, but its result must not replace new-query results.
            self._generation += 1
            self._busy(False)

    def _busy(self, busy: bool) -> None:
        self._loading = busy
        if busy and not self.cards:
            self._fit()
            self._spinner.show()
            self._spinner.raise_()
            self._spinner.timer.start()
        else:
            self._spinner.timer.stop()
            self._spinner.hide()

    def _fetch(self) -> None:
        """Fetch one listing page when searching, scrolling or explicitly continuing."""
        if self._runner.closed or self._loading or not self._has_more:
            return
        session = self._search_session
        if session is None or not session.active:
            return
        if not self.cards:
            self.form.galleryResultsStack.setCurrentWidget(self._view)
        self._busy(True)
        generation = self._generation
        cursor = self._cursor
        self.form.galleryStatus.setText(
            f"{len(self.cards)} LoRAs loaded · Loading more…" if self.cards else "Loading Civitai LoRAs…"
        )

        async def work():
            def blocking():
                client = civitai.new_client()
                try:
                    return session.next_page(client)
                finally:
                    client.close()

            return await asyncio.to_thread(blocking)

        self._runner.submit(work(), lambda result, failure: self._listed(generation, cursor, result, failure))

    def _listed(self, generation: int, cursor: str | None, result, failure) -> None:
        if generation != self._generation:
            return
        self._busy(False)
        if failure is not None or result is None:
            message = str(failure) if isinstance(failure, civitai.CivitaiError) else "Civitai could not be reached."
            self.form.galleryStatus.setText(f"Could not load more LoRAs. {message}")
            if not self.cards:
                self._show_empty_state("Could not load Civitai results. Select Retry to try again.")
            self._paused_empty = True
            self.form.galleryContinueButton.setText("Retry")
            self.form.galleryContinueButton.show()
            # Only code-defined categories and numeric evidence enter logs: never provider text,
            # search terms, LoRA names, filenames, URLs or raw API responses.
            details = {"error_type": type(failure).__name__ if failure is not None else "NoResult"}
            if isinstance(failure, civitai.CivitaiError):
                details["reason"] = failure.reason or "civitai_failure"
                if failure.http_status is not None:
                    details["http_status"] = failure.http_status
                if failure.bytes_read is not None:
                    details["bytes_read"] = failure.bytes_read
                    details["response_limit_bytes"] = civitai.MAX_METADATA_BYTES
            else:
                details["reason"] = "unexpected_exception" if failure is not None else "empty_result"
            diagnostic_event(log, "gallery.list_failed", level=logging.WARNING, data=details)
            return
        if cursor is not None:
            self._seen_cursors.add(cursor)
        new_cursor = result.next_cursor
        self._has_more = bool(new_cursor and new_cursor not in self._seen_cursors and new_cursor != cursor)
        self._cursor = new_cursor if self._has_more else None
        positions = {card.model_id: index for index, card in enumerate(self.cards)}
        self._add_catalogue_labels(
            tuple(
                option.version.base_model
                for card in result.cards
                for option in card.options
                if option.version.base_model
            )
            + tuple(label for card in result.cards for label in card.base_model_labels)
        )
        added = 0
        for card in result.cards:
            position = positions.get(card.model_id)
            if position is None:
                positions[card.model_id] = len(self.cards)
                self.cards.append(card)
                item = QListWidgetItem()
                item.setSizeHint(QSize(self._delegate.side, self._delegate.side))
                self._view.addItem(item)
                added += 1
            else:
                previous = self.cards[position]
                card = gallery.merge_cards(previous, card)
                if card == previous:
                    continue
                added += len(card.options) - len(previous.options)
                self.cards[position] = card
                item = self._view.item(position)
            item.setData(CARD_ROLE, card)
            choice = "Download directly" if len(card.options) == 1 else "Choose download versions"
            item.setData(
                Qt.ItemDataRole.AccessibleTextRole,
                f"{card.tooltip()}. {choice}. Shift+F10 for Details and Civitai links.",
            )
            item.setToolTip(card.tooltip())
        self._fit()
        self._load_visible_covers()
        if result.withheld_note:
            self.form.galleryNote.setText(
                "Civitai may withhold mature content in your region; results can be incomplete."
            )
            self.form.galleryNote.show()
        count = len(self.cards)
        diagnostic_event(log, "gallery.listed", data={"count": len(result.cards), "total": count})
        self.form.galleryContinueButton.hide()
        no_progress = added == 0
        self._selection_changed()
        session = self._search_session
        if session is not None and session.initial_pending and self._has_more:
            # Complete one initial page from each source before reporting a final empty search.
            self.form.galleryStatus.setText(
                f"{count} LoRAs loaded · Searching remaining sources…" if count else "Searching Civitai…"
            )
            QTimer.singleShot(0, self._fetch)
            return
        self._initial_pages_done = True
        if not self._has_more:
            self.form.galleryStatus.setText(f"{count} LoRAs loaded · End of results" if count else "No results.")
            if not count:
                self._show_empty_state("No results.")
        elif no_progress:
            # A filtered or duplicate-only batch need not move the scrollbar.
            # Keep continuation available, but require an explicit request.
            self._paused_empty = True
            self.form.galleryContinueButton.setText("Search further")
            self.form.galleryContinueButton.show()
            self.form.galleryStatus.setText(
                f"{count} LoRAs loaded · No new models or versions in this batch."
                if count
                else "No matching results yet. Search further to continue."
            )
            if not count:
                self._show_empty_state("No matches yet. Select Search further to continue.")
        elif self._view.verticalScrollBar().maximum() <= 0:
            self.form.galleryContinueButton.setText("Search further")
            self.form.galleryContinueButton.show()
            self.form.galleryStatus.setText(f"{count} LoRAs loaded · More pages available")
        else:
            self.form.galleryStatus.setText(f"{count} LoRAs loaded · Scroll for more")

    def _continue_after_empty(self) -> None:
        """Continue an empty/sparse listing only when the user explicitly requests more."""
        self._paused_empty = False
        self.form.galleryContinueButton.hide()
        self._fetch()

    def _on_scroll(self, *_args) -> None:
        self._load_visible_covers()
        if self._initial_pages_done:
            self._maybe_more()

    def _maybe_more(self) -> None:
        if (
            not self._initial_pages_done
            or self._loading
            or self._paused_empty
            or not self._has_more
            or self._runner.closed
        ):
            return
        bar = self._view.verticalScrollBar()
        # An unscrollable viewport never triggers another page automatically.
        # The explicit Search further action handles sparse or empty results.
        if bar.maximum() > 0 and bar.value() > 0 and bar.value() >= bar.maximum() - max(bar.pageStep() * 2, 600):
            self._fetch()

    # ------------------------------------------------------------------------------------- lazy bounded covers
    def _load_visible_covers(self) -> None:
        """Fetch covers near the viewport, rather than scheduling hundreds at once."""
        count = self._view.count()
        if not count or self._runner.closed:
            return
        view = self._view
        cell = max(1, self._delegate.side + GAP)
        columns = max(1, view.viewport().width() // cell)
        start = min(count - 1, max(0, (view.verticalScrollBar().value() // cell) * columns))
        first = max(0, start - columns)
        rows_visible = max(1, view.viewport().height() // cell + 3)
        last = min(count, start + rows_visible * columns)
        for row in range(first, last):
            card = view.item(row).data(CARD_ROLE)
            if isinstance(card, gallery.GalleryCard):
                self._load_cover(card)

    def _read_example_thumbnail(self, url: str, callback: Callable[[QPixmap | None], None]) -> None:
        """Use the gallery's bounded credential-free thumbnail client and cache, without cropping."""
        if self._runner.closed:
            callback(None)
            return
        if self._thumb_client is None:
            self._thumb_client = civitai.new_client()
        client, cache = self._thumb_client, self._cache

        async def work():
            return await asyncio.to_thread(gallery.fetch_thumbnail, client, url, cache)

        def done(data, failure) -> None:
            image = QImage.fromData(data) if failure is None and data else QImage()
            callback(
                None
                if image.isNull()
                else QPixmap.fromImage(
                    image.scaled(
                        SOURCE, SOURCE, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                    )
                )
            )

        self._runner.submit(work(), done)

    def _load_cover(self, card: gallery.GalleryCard) -> None:
        url = card.cover_url
        if not url or url in self._pending or self._runner.closed:
            return
        if url in self._pixmaps:
            self._pixmaps.move_to_end(url)
            return
        self._pending.add(url)
        generation = self._generation
        if self._thumb_client is None:
            self._thumb_client = civitai.new_client()
        client, cache = self._thumb_client, self._cache

        async def work():
            return await asyncio.to_thread(gallery.fetch_thumbnail, client, url, cache)

        def done(data, failure) -> None:
            self._pending.discard(url)
            if generation != self._generation or failure is not None or not data:
                return
            image = QImage.fromData(data)
            if image.isNull():
                return
            scaled = image.scaled(
                SOURCE,
                SOURCE,
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            crop = scaled.copy((scaled.width() - SOURCE) // 2, (scaled.height() - SOURCE) // 2, SOURCE, SOURCE)
            self._pixmaps[url] = QPixmap.fromImage(crop)
            self._details.set_cover(url, self._pixmaps[url])
            self._pixmaps.move_to_end(url)
            while len(self._pixmaps) > MAX_PIXMAPS:
                self._pixmaps.popitem(last=False)
            self._view.viewport().update()

        self._runner.submit(work(), done)

    # ------------------------------------------------------------------------------------------- bulk selection
    def _selected_cards(self) -> list[gallery.GalleryCard]:
        return [
            card
            for item in self._view.selectedItems()
            if isinstance((card := item.data(CARD_ROLE)), gallery.GalleryCard)
        ]

    def _selection_changed(self) -> None:
        """Present explicit version choices, auto-checking a newly selected card's sole file only."""
        cards = self._selected_cards()
        selected_models = {card.model_id for card in cards}
        chosen: list[tuple[gallery.GalleryCard, gallery.VersionOption]] = []
        seen: set[tuple[int, int | None]] = set()
        for card in cards:
            if len(card.options) == 1 and card.model_id not in self._previous_selected_models:
                option = card.options[0]
                if self._version_state(option.version) not in UNAVAILABLE_DOWNLOAD_STATES:
                    self._bulk_selected.add(option.key)
            for option in card.options:
                if option.key not in seen:
                    chosen.append((card, option))
                    seen.add(option.key)
        self._previous_selected_models = selected_models
        self._bulk_rows = chosen
        self._bulk_selected.intersection_update(seen)
        table = self.form.galleryVersionsTable
        self._building_table = True
        table.blockSignals(True)
        try:
            table.setRowCount(len(chosen))
            for row, (card, option) in enumerate(chosen):
                version = option.version
                state = self._version_state(version)
                available = state not in UNAVAILABLE_DOWNLOAD_STATES
                checkbox = QCheckBox(table)
                checkbox.setAccessibleName(f"Select {card.name}, {version.version_name}, {version.file.name}")
                checkbox.setToolTip(
                    f"Civitai version {version.version_id} · {option.family} · {option.support_text} · file {version.file.id}"
                )
                checkbox.setAccessibleDescription(option.support_text)
                checkbox.setEnabled(available)
                checkbox.setChecked(available and option.key in self._bulk_selected)
                checkbox.toggled.connect(lambda checked, key=option.key: self._set_bulk_checked(key, checked))
                table.setCellWidget(row, 0, _BulkCheckboxCell(checkbox, table))
                cells = (
                    f"{card.name} · {version.version_name or 'Version'}",
                    version.base_model or "Unknown",
                    option.family,
                    str(version.version_id),
                    version.file.name,
                )
                for col, content in enumerate(cells, 1):
                    cell = QTableWidgetItem(content)
                    cell.setToolTip(
                        f"Civitai version {version.version_id} · file {version.file.id} · {state or 'Ready'} · {option.support_text}"
                    )
                    table.setItem(row, col, cell)
            self.form.galleryVersionsHeading.setText(f"Versions from selected models ({len(chosen)})")
        finally:
            table.blockSignals(False)
            self._building_table = False
        self.form.galleryVersionsBox.setVisible(bool(chosen))
        self._bulk_buttons()

    def _set_bulk_checked(self, key: tuple[int, int | None], checked: bool) -> None:
        if checked:
            self._bulk_selected.add(key)
        else:
            self._bulk_selected.discard(key)
        self._bulk_buttons()

    def _bulk_row_clicked(self, row: int, _column: int) -> None:
        if 0 <= row < len(self._bulk_rows):
            cell = self.form.galleryVersionsTable.cellWidget(row, 0)
            checkbox = cell.findChild(QCheckBox) if cell is not None else None
            if checkbox is not None and checkbox.isEnabled():
                checkbox.toggle()

    def _select_all_versions(self) -> None:
        self._bulk_selected = {
            option.key
            for _card, option in self._bulk_rows
            if self._version_state(option.version) not in UNAVAILABLE_DOWNLOAD_STATES
        }
        self._selection_changed()

    def _clear_versions(self) -> None:
        self._bulk_selected.clear()
        self._selection_changed()

    def _bulk_buttons(self) -> None:
        ready = [
            option
            for _card, option in self._bulk_rows
            if option.key in self._bulk_selected
            and self._version_state(option.version) not in UNAVAILABLE_DOWNLOAD_STATES
        ]
        button = self.form.galleryDownloadButton
        button.setText(f"Download selected ({len(ready)})" if ready else "Download selected")
        button.setEnabled(bool(ready) and not self._runner.closed)
        self.eligibility_changed.emit(sum(option.converter_supported for option in ready), len(ready))
        self.form.galleryStatus.setToolTip(
            "Choose exact Civitai versions in the table, then Download selected starts immediately."
        )

    def download_selected(self) -> None:
        """Immediately download all explicitly checked concrete version/file choices."""
        ready = [
            option.version
            for _card, option in self._bulk_rows
            if option.key in self._bulk_selected
            and self._version_state(option.version) not in UNAVAILABLE_DOWNLOAD_STATES
        ]
        if ready:
            self._start(ready)
            self._bulk_selected.clear()
            self._view.clearSelection()

    # ------------------------------------------------------------------------------------------ per-card dropdown
    def _open_details(self, card: gallery.GalleryCard) -> None:
        """Reuse the painted gallery cover without starting a thumbnail request."""
        self._details.open_card(card, self._pixmaps.get(card.cover_url or ""))

    def _show_family_pages(self) -> None:
        item = self._view.currentItem()
        card = item.data(CARD_ROLE) if item is not None else None
        if not isinstance(card, gallery.GalleryCard):
            return
        menu = QMenu(self._view)
        menu.addAction("Details", lambda: self._open_details(card))
        menu.addSeparator()
        for family in card.families:
            url, exact = card.family_page(family)
            if url:
                label = "version" if exact else "model page"
                menu.addAction(
                    f"{family.replace('&', '&&')} — Open {label} on Civitai",
                    lambda _checked=False, address=url: QDesktopServices.openUrl(QUrl(address)),
                )
        if not menu.isEmpty():
            rect = self._view.visualItemRect(item)
            menu.exec(self._view.viewport().mapToGlobal(rect.center()))
        menu.deleteLater()

    def _download_card(self, card: gallery.GalleryCard) -> None:
        """Download a sole file directly; show a checkbox dropdown only when choices exist."""
        if len(card.options) == 1:
            version = card.options[0].version
            if self._version_state(version) not in UNAVAILABLE_DOWNLOAD_STATES:
                self._start([version])
            return
        if not card.options:
            return
        menu = QMenu(self._view)
        panel = QWidget(menu)
        panel.setMinimumWidth(400)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)
        title = QLabel(f"Choose versions · {card.name}", panel)
        title.setWordWrap(True)
        layout.addWidget(title)
        scroll = QScrollArea(panel)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setMaximumHeight(300)
        scroll.setMinimumHeight(min(280, max(70, len(card.options) * 55)))
        rows_panel = QWidget(scroll)
        rows = QVBoxLayout(rows_panel)
        rows.setContentsMargins(2, 2, 2, 2)
        rows.setSpacing(8)
        boxes: list[tuple[QCheckBox, gallery.VersionOption]] = []
        for option in card.options:
            v = option.version
            state = self._version_state(v)
            box = QCheckBox(f"{v.version_name or 'Version'} · {v.base_model or 'Unknown base'}", rows_panel)
            box.setToolTip(
                f"Family: {option.family}\n{option.support_text}\nCivitai version ID: {v.version_id}\nFile: {v.file.name} (ID {v.file.id})"
            )
            box.setAccessibleDescription(option.support_text)
            box.setEnabled(state not in UNAVAILABLE_DOWNLOAD_STATES)
            rows.addWidget(box)
            detail = QLabel(
                f"{option.family} · {option.support_text} · ID {v.version_id} · {v.file.name}"
                + (f" · {state}" if state else ""),
                rows_panel,
            )
            detail.setWordWrap(True)
            detail.setProperty("role", "secondary")
            rows.addWidget(detail)
            boxes.append((box, option))
        rows.addStretch()
        scroll.setWidget(rows_panel)
        layout.addWidget(scroll)
        submit = QPushButton("Download selected", panel)
        submit.setEnabled(False)
        layout.addWidget(submit)

        def update_button() -> None:
            selected = [option for box, option in boxes if box.isChecked() and box.isEnabled()]
            number = len(selected)
            self.eligibility_changed.emit(sum(option.converter_supported for option in selected), number)
            submit.setText(f"Download selected ({number})" if number else "Download selected")
            submit.setEnabled(bool(number))

        for box, _option in boxes:
            box.toggled.connect(update_button)
        chosen: list[civitai.CivitaiVersion] = []

        def accept() -> None:
            chosen.extend(option.version for box, option in boxes if box.isChecked() and box.isEnabled())
            menu.close()

        submit.clicked.connect(accept)
        action = QWidgetAction(menu)
        action.setDefaultWidget(panel)
        menu.addAction(action)
        menu.exec(QCursor.pos())
        if chosen:
            self._start(chosen)
        self._bulk_buttons()

    def _start(self, versions: list[civitai.CivitaiVersion]) -> None:
        """Both download entry points share DownloadsPage's existing queue and converter."""
        started = self._download(versions)
        diagnostic_event(log, "gallery.download", data={"count": started})
        self.refresh_states()
