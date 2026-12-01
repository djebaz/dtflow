"""Shared controls for rating the saved image currently being reviewed."""

import asyncio

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QLineEdit,
    QPlainTextEdit,
    QTextEdit,
    QWidget,
)

from dtflow.services.gallery import rate_output, read_output_ratings
from dtflow.ui.app_filters import install_app_filter
from dtflow.ui.inline_feedback import InlineNotice

_DIMENSIONS = ("adherence", "quality")
_LEVELS = (None, 1, 2, 3)
# Qt supplies hardware scan codes on Windows, XKB keycodes on X11/Wayland, and
# NSEvent virtual keycodes on Cocoa. Physical positions keep ordinary punctuation
# (especially the zoom-out minus) distinct from unshifted AZERTY number-row keys.
_MAC_NUMBER_ROW = {code: number for number, code in enumerate((0x12, 0x13, 0x14, 0x15, 0x17, 0x16), 1)}
_MODIFIERS = Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.KeypadModifier


def _rating_key(event, platform: str) -> int | None:
    modifiers = event.modifiers()
    if modifiers & ~_MODIFIERS:
        return None
    key = event.key()
    if Qt.Key.Key_1 <= key <= Qt.Key.Key_6:
        return key - Qt.Key.Key_0  # also Qt's digit events from the numeric keypad
    if modifiers & Qt.KeyboardModifier.KeypadModifier:
        return None
    scan = event.nativeScanCode()
    if platform == "windows" and 2 <= scan <= 7:
        return scan - 1
    if (platform == "xcb" or platform.startswith("wayland")) and 10 <= scan <= 15:
        return scan - 9
    if platform == "cocoa":
        return _MAC_NUMBER_ROW.get(event.nativeVirtualKey())
    return None


class ImageRatings(QObject):
    """Serialize this window's rating reads and writes across Generate and Images."""

    def __init__(self, window, runner, state):
        super().__init__(window)
        self.runner, self.state = runner, state
        self._platform = QApplication.platformName()
        self._lock = asyncio.Lock()
        self._panels = []
        install_app_filter(self)

    def attach(self, form, *scopes):
        panel = RatingPanel(self, form, scopes)
        self._panels.append(panel)
        return panel

    async def read(self, identity):
        async with self._lock:
            return await read_output_ratings(self.state, identity)

    async def write(self, identity, dimension, value):
        async with self._lock:
            return await rate_output(self.state, identity, dimension, value)

    def eventFilter(self, watched, event):
        if event.type() != QEvent.Type.KeyPress or not isinstance(watched, QWidget):
            return False
        key = _rating_key(event, self._platform)
        if key is None or self.runner.closed or QApplication.activePopupWidget() or QApplication.activeModalWidget():
            return False
        inline = getattr(self.parent(), "_inline_feedback", None)
        if inline is not None and inline.owns_keyboard():
            return False
        focus = QApplication.focusWidget()
        if focus is None or watched is not focus:
            return False
        current = focus
        while current is not None:
            if isinstance(current, (QLineEdit, QComboBox, QAbstractSpinBox, QPlainTextEdit, QTextEdit)):
                return False
            if current.testAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled):
                return False
            current = current.parentWidget()
        for panel in self._panels:
            if panel.accepts(focus):
                if not event.isAutoRepeat():
                    panel.press_key(key)
                return True
        return False


class RatingPanel(QObject):
    """Keep control state tied to one selection and discard results from old selections."""

    def __init__(self, owner, form, scopes):
        super().__init__(form)
        self.owner, self.form, self.scopes = owner, form, scopes
        self._identity = None
        self._selection = 0
        self._values = (None, None)
        self._known = False
        self._ready = False
        self._buttons = {}
        for dimension in _DIMENSIONS:
            for level in _LEVELS:
                button = getattr(form, f"{dimension}{level or 0}Button")
                self._buttons[dimension, level] = button
                button.clicked.connect(lambda _, d=dimension, v=level: self.save(d, v))
        form.installEventFilter(self)
        form.hide()

    def accepts(self, widget):
        return (
            self._ready
            and self.form.isVisible()
            and self.form.isEnabled()
            and any(root is widget or root.isAncestorOf(widget) for root in self.scopes)
        )

    def press_key(self, key: int) -> None:
        index, level = divmod(key - 1, 3)
        self._buttons[_DIMENSIONS[index], level + 1].click()

    def select(self, identity, *, ready=True):
        self._ready = ready and identity is not None
        self.form.setEnabled(self._ready)
        if identity == self._identity:
            return
        self._identity = identity
        self._selection += 1
        self._known = False
        self.form.ratingStatus.clear()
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
        self.owner.runner.submit(
            self.owner.read(self._identity),
            lambda values, error: self._loaded(selection, values, error),
        )

    def _loaded(self, selection, values, error):
        if selection == self._selection:
            self._known = error is None
            if self._known:
                self._values = values
            self.form.ratingStatus.setText("" if self._known else "Ratings unavailable")
            self._sync()

    def _sync(self):
        for dimension, active in zip(_DIMENSIONS, self._values, strict=True):
            for level in _LEVELS:
                self._buttons[dimension, level].setChecked(self._known and level == active)
        if self._known or self._identity is None:
            self.form.ratingStatus.clear()
        self.form.ratingStatus.setVisible(bool(self.form.ratingStatus.text()))

    def save(self, dimension, value):
        self._sync()  # checked states describe confirmed values
        if not self._ready or self.owner.runner.closed:
            return
        identity = self._identity

        def done(values, error):
            if error is not None:
                InlineNotice.warning(
                    self.form, "Rating not saved", "The saved image or its ratings could not be updated. Try again."
                )
            elif identity == self._identity:
                self._loaded(self._selection, values, None)

        self.owner.runner.submit(self.owner.write(identity, dimension, value), done)
