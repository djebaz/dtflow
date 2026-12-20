"""Shared controls for rating the saved image or clip currently being reviewed."""

import asyncio
import logging

from PySide6.QtCore import QEvent, QObject, Signal, Qt
from PySide6.QtWidgets import QApplication, QAbstractSpinBox, QComboBox, QLineEdit, QPlainTextEdit, QTextEdit, QWidget

from dtflow.services.gallery import rate_output, read_output_ratings
from dtflow.ui.app_filters import install_app_filter
from dtflow.ui.inline_feedback import InlineNotice

log = logging.getLogger(__name__)

_DIMENSIONS = ("fidelity", "quality")
_LABELS = ("Very poor", "Poor", "Acceptable", "Good", "Very good")
_NUMBER_ROW = (1, 2, 3, 4, 5, 6, 7, 8, 9, 0)
_RATING_KEYS = {
    **{key: ("fidelity", key) for key in range(1, 6)},
    7: ("quality", 1),
    8: ("quality", 3),
    9: ("quality", 5),
}
_COMBINED_KEYS = {0: 1, 6: 5}
# Cocoa uses the NSEvent virtual codes for the physical number row.
_MAC_NUMBER_ROW = dict(zip((0x12, 0x13, 0x14, 0x15, 0x17, 0x16, 0x1A, 0x1C, 0x19, 0x1D), _NUMBER_ROW, strict=True))
_MODIFIERS = Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.KeypadModifier
_STATUS = {
    "Saving…": ("…", "pending"),
    "Loading…": ("…", "pending"),
    "Saved": ("✓", "saved"),
    "Cleared": ("○", "empty"),
    "Unrated": ("○", "empty"),
    "Not saved": ("!", "error"),
    "Unavailable": ("!", "error"),
}


def _rating_key(event, platform: str) -> int | None:
    modifiers = event.modifiers()
    if modifiers & ~_MODIFIERS:
        return None
    key = event.key()
    if Qt.Key.Key_0 <= key <= Qt.Key.Key_9:
        return key - Qt.Key.Key_0  # also Qt's digit events from the numeric keypad
    if modifiers & Qt.KeyboardModifier.KeypadModifier:
        return None
    # Use physical positions when an AZERTY number-row key produces a symbol.
    # A literal minus from another key keeps its normal zoom behavior.
    scan = event.nativeScanCode()
    if platform == "windows":
        scan &= 0x1FF  # Win32 set-1 scan code, including the extended-key bit
        if 0x02 <= scan <= 0x0B:
            return _NUMBER_ROW[scan - 0x02]
        vk = event.nativeVirtualKey()
        if not scan and 0x30 <= vk <= 0x39:
            return vk - 0x30
    elif (platform == "xcb" or platform.startswith("wayland")) and 10 <= scan <= 19:
        return _NUMBER_ROW[scan - 10]
    elif platform == "cocoa":
        return _MAC_NUMBER_ROW.get(event.nativeVirtualKey())
    return None


def _editing_text(widget: QWidget | None) -> bool:
    while widget is not None:
        if isinstance(widget, (QComboBox, QAbstractSpinBox)):
            return True
        if isinstance(widget, (QLineEdit, QPlainTextEdit, QTextEdit)):
            return not widget.isReadOnly()
        widget = widget.parentWidget()
    return False


class ImageRatings(QObject):
    """Serialize this window's rating reads and writes across Generate and Images."""

    saved = Signal(str)  # every attached panel forwards its saved ratings here, whenever it was attached

    def __init__(self, window, runner, state):
        super().__init__(window)
        self.runner, self.state = runner, state
        self._platform = QApplication.platformName()
        self._lock = asyncio.Lock()
        self._panels = []
        install_app_filter(self)

    def attach(self, form):
        panel = RatingPanel(self, form)
        panel.saved.connect(self.saved)
        self._panels.append(panel)
        return panel

    async def read(self, identity):
        async with self._lock:
            return await read_output_ratings(self.state, identity)

    async def write(self, identity, dimension, value):
        async with self._lock:
            return await rate_output(self.state, identity, dimension, value)

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind not in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress) or not isinstance(watched, QWidget):
            return False
        window = self.parent()
        if watched.window() is not window or self.runner.closed:
            return False
        key = _rating_key(event, self._platform)
        if (
            (key not in _RATING_KEYS and key not in _COMBINED_KEYS)
            or QApplication.activePopupWidget()
            or QApplication.activeModalWidget()
        ):
            return False
        inline = getattr(window, "_inline_feedback", None)
        if (inline is not None and inline.owns_keyboard()) or _editing_text(QApplication.focusWidget() or watched):
            return False
        # The visible rating panel owns shortcuts throughout the active review workspace.
        # Focus can sit on remounted Gallery chrome, a scroll viewport, or the window.
        panel = next((panel for panel in self._panels if panel.accepts_shortcuts()), None)
        if panel is None or (panel.reserves_key is not None and panel.reserves_key(event)):
            return False
        if kind == QEvent.Type.KeyPress and not event.isAutoRepeat():
            panel.press_key(key)
        event.accept()
        return True


class RatingPanel(QObject):
    """Display pending edits immediately and settle them against the captured output."""

    saved = Signal(str)

    def complete(self) -> bool:
        return self._values is not None and all(value is not None for value in self._values) and not self._pending

    def __init__(self, owner, form):
        super().__init__(form)
        self.owner, self.form = owner, form
        self.reserves_key = None
        self._identity = None
        self._selection = 0
        self._values: tuple[int | None, int | None] | None = None
        self._pending: dict[str, tuple[object, int | None]] = {}
        self._feedback: dict[str, str] = {}
        self._load_failed = False
        self._ready = False
        self._rows = {}
        for dimension in _DIMENSIONS:
            buttons = tuple(getattr(form, f"{dimension}{level}Button") for level in range(1, 6))
            for level, button in enumerate(buttons, 1):
                button.clicked.connect(lambda _, d=dimension, v=level: self._segment_clicked(d, v))
            self._rows[dimension] = buttons, getattr(form, f"{dimension}Status")
        form.installEventFilter(self)
        form.hide()

    def accepts_shortcuts(self) -> bool:
        return self._ready and self.form.isVisible() and self.form.isEnabled()

    def press_key(self, key: int) -> None:
        if key in _COMBINED_KEYS:
            for dimension in _DIMENSIONS:
                self.save(dimension, _COMBINED_KEYS[key])
        elif key in _RATING_KEYS:
            self.save(*_RATING_KEYS[key])

    def _segment_clicked(self, dimension: str, level: int) -> None:
        self.save(dimension, None if level == self._score(dimension) else level)

    def select(self, identity, *, ready=True):
        self._ready = ready and identity is not None
        self.form.setEnabled(self._ready)
        if identity == self._identity:
            self.form.setVisible(identity is not None)
            return
        self._identity = identity
        self._selection += 1
        self._values = None
        self._pending.clear()
        self._feedback.clear()
        self._load_failed = False
        self._sync()
        if identity is None:
            self.form.hide()
        elif self.form.isHidden():
            self.form.show()  # the Show event requests the current values
        elif self.form.isVisible():
            self._read()

    def image_ready(self, identity):
        if identity == self._identity:
            self._ready = True
            self.form.setEnabled(True)

    def eventFilter(self, watched, event):
        if watched is self.form and event.type() == QEvent.Type.Show:
            self._read()
        return False

    def _read(self):
        if self._identity is None or self.owner.runner.closed:
            return
        selection = self._selection

        def done(values, error):
            if selection != self._selection:
                return
            self._load_failed = error is not None
            if error is None:
                self._values = values
            self._sync()
            self.saved.emit(self._identity)

        self.owner.runner.submit(self.owner.read(self._identity), done)

    def _score(self, dimension: str) -> int | None:
        if dimension in self._pending:
            return self._pending[dimension][1]
        return self._values[_DIMENSIONS.index(dimension)] if self._values is not None else None

    def _sync(self):
        for dimension, (buttons, status) in self._rows.items():
            score = self._score(dimension)
            for level, button in enumerate(buttons, 1):
                filled = score is not None and level <= score
                button.setChecked(filled)
            if dimension in self._pending:
                message = "Saving…"
            elif dimension in self._feedback:
                message = self._feedback[dimension]
            elif self._values is None:
                message = "Unavailable" if self._load_failed else "Loading…"
            else:
                message = "Saved" if score is not None else "Unrated"
            symbol, state = _STATUS[message]
            description = f"{_LABELS[score - 1]} · {score}/5 · {message}" if score is not None else message
            status.setText(symbol)
            status.setToolTip(description)
            status.setAccessibleName(f"{dimension.capitalize()}: {description}")
            if status.property("ratingState") != state:
                status.setProperty("ratingState", state)
                status.style().unpolish(status)
                status.style().polish(status)

    def save(self, dimension, value):
        if not self._ready or self.owner.runner.closed:
            return
        identity, selection = self._identity, self._selection
        edit = object()
        self._pending[dimension] = (edit, value)
        self._feedback.pop(dimension, None)
        self._sync()

        def done(values, error):
            if selection == self._selection:
                if error is None:
                    self._values = values
                    self._load_failed = False
                if self._pending.get(dimension) == (edit, value):
                    del self._pending[dimension]
                    if error is not None:
                        self._feedback[dimension] = "Not saved"
                    elif value is None:
                        self._feedback[dimension] = "Cleared"
                self._sync()
                if error is None:
                    self.saved.emit(identity)
            if error is not None:
                log.warning("Output rating save failed (%s).", type(error).__name__)
                InlineNotice.warning(
                    self.form, "Rating not saved", "The change could not be confirmed. Please try again."
                )

        self.owner.runner.submit(self.owner.write(identity, dimension, value), done)
