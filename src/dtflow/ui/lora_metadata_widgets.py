"""Native LoRA metadata cards with optional explicit draft actions."""

from html import escape
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QIcon, QTextLayout, QTextOption
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from dtflow.ui.flow_layout import FlowLayout
from dtflow.ui.lora_presentation import MetadataSection

_ICONS = Path(__file__).parents[1] / "resources" / "images" / "gallery"


def metadata_label(text: str, role: str = "metadataValue", *, selectable: bool = True) -> QLabel:
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    label.setProperty("role", role)
    label.setWordWrap(True)
    policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    policy.setHeightForWidth(True)
    label.setSizePolicy(policy)
    if selectable:
        label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
    return label


def _column(parent, margins=(0, 0, 0, 0), spacing=4):
    layout = QVBoxLayout(parent)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return layout


def _repolish(widget):
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    widget.update()


def _heading(text: str, icon: str) -> QWidget:
    widget = QWidget()
    widget.setProperty("role", "metadataContents")
    row = QHBoxLayout(widget)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(6)
    glyph = QLabel()
    glyph.setProperty("role", "sectionIcon")
    glyph.setProperty("iconKey", icon)
    glyph.setFixedSize(16, 16)
    row.addWidget(glyph, 0, Qt.AlignmentFlag.AlignTop)
    row.addWidget(metadata_label(text, "metadataHeading"), 1)
    return widget


def metadata_separator() -> QFrame:
    line = QFrame()
    line.setProperty("role", "metadataSeparator")
    line.setFixedHeight(1)
    return line


def _chips(values: tuple[str, ...]) -> QWidget:
    host = QWidget()
    host.setProperty("role", "metadataContents")
    flow = FlowLayout(host, spacing=4)
    for value in values:
        chip = metadata_label(value, "metadataChip")
        chip.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        chip.setMaximumWidth(144)
        flow.addWidget(chip)
    return host


def _apply_button(label: str, value: str, action_for) -> QToolButton | None:
    if action_for is None or (action := action_for(label, value)) is None:
        return None
    button = QToolButton()
    button.setProperty("role", "metadataAction")
    button.setIcon(QIcon(str(_ICONS / "arrow-left.svg")))
    button.setIconSize(QSize(16, 16))
    button.setFixedSize(24, 24)
    wording = f"Replace Generate {label.lower()}" if label.endswith("prompt") else f"Use {label.lower()} in Generate"
    button.setToolTip(wording)
    button.setAccessibleName(wording)
    button.clicked.connect(action)
    return button


def _prompt_lines(text: str, label: QLabel, width: int, limit: int | None = None) -> list[str]:
    """Wrap plain text at the actual width, including long unbroken tokens."""
    lines: list[str] = []
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
    for paragraph in text.split("\n"):
        if not paragraph:
            lines.append("")
        else:
            layout = QTextLayout(paragraph, label.font())
            layout.setTextOption(option)
            # QTextLine's offsets index UTF-16 code units, not Python code points.
            encoded = paragraph.encode("utf-16-le")
            layout.beginLayout()
            while (limit is None or len(lines) < limit) and (line := layout.createLine()).isValid():
                line.setLineWidth(width)
                start = 2 * line.textStart()
                lines.append(encoded[start : start + 2 * line.textLength()].decode("utf-16-le").rstrip())
            layout.endLayout()
        if limit is not None and len(lines) >= limit:
            break
    return lines


class _ExamplePrompt(QLabel):
    def __init__(self, text: str, toggle: QPushButton):
        super().__init__()
        self._full = text
        self._toggle = toggle
        self.setProperty("role", "metadataValue")
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        toggle.setCheckable(True)
        toggle.toggled.connect(self._refresh)
        toggle.hide()
        self._refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self._refresh()

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh()

    def _refresh(self):
        width = max(1, self.contentsRect().width())
        lines = _prompt_lines(self._full, self, width, limit=4)
        overflow = len(lines) > 3
        expanded = overflow and self._toggle.isChecked()
        self._toggle.setText("Show less" if expanded else "Read more")
        self._toggle.setVisible(overflow)
        if expanded:
            lines = _prompt_lines(self._full, self, width)
        elif overflow:
            lines = lines[:3]
            lines[-1] = self.fontMetrics().elidedText(lines[-1] + "…", Qt.TextElideMode.ElideRight, width)
        self.setText("\n".join(lines))


def _prompt_card(label: str, text: str, action_for, *, compact: bool = False) -> QFrame:
    card = QFrame()
    card.setProperty("role", "metadataPrompt")
    column = _column(card, (7, 5, 7, 6), 3)
    header = QHBoxLayout()
    header.setContentsMargins(0, 0, 0, 0)
    header.setSpacing(4)
    header.addWidget(_heading(label, "document"), 1)
    copy = QToolButton(card)
    copy.setProperty("role", "metadataAction")
    copy_icon = QIcon(str(_ICONS / "copy.svg"))
    copy.setIcon(copy_icon)
    copy.setIconSize(QSize(16, 16))
    copy.setFixedSize(24, 24)
    copy_label = f"Copy {label.lower()}"
    copy.setToolTip(copy_label)
    copy.setAccessibleName(copy_label)
    if compact:
        copied_icon = QIcon(str(_ICONS.parent / "controls" / "check.svg"))
        restore = QTimer(copy)
        restore.setSingleShot(True)

        def reset_copy() -> None:
            copy.setIcon(copy_icon)
            copy.setToolTip(copy_label)
            copy.setAccessibleName(copy_label)

        def copy_with_feedback() -> None:
            clipboard = QApplication.clipboard()
            clipboard.setText(text)
            if clipboard.text() != text:
                restore.stop()
                reset_copy()
                return
            copy.setIcon(copied_icon)
            copied_label = f"Copied {label.lower()}"
            copy.setToolTip(copied_label)
            copy.setAccessibleName(copied_label)
            restore.start(1200)

        restore.timeout.connect(reset_copy)
        copy.clicked.connect(copy_with_feedback)
    else:
        copy.clicked.connect(lambda: QApplication.clipboard().setText(text))
    header.addWidget(copy, 0, Qt.AlignmentFlag.AlignTop)
    if apply := _apply_button(label, text, action_for):
        header.addWidget(apply, 0, Qt.AlignmentFlag.AlignTop)
    column.addLayout(header)
    if compact:
        toggle = QPushButton("Read more", card)
        toggle.setProperty("role", "metadataPromptDisclosure")
        toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        toggle.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        column.addWidget(_ExamplePrompt(text, toggle))
        column.addWidget(toggle, 0, Qt.AlignmentFlag.AlignLeft)
    else:
        column.addWidget(metadata_label(text))
    return card


class _ExampleSettingLabel(QLabel):
    """Keep a whole label–value pair in one grid cell so the texts cannot overlap."""

    def __init__(self, label: str, value: str):
        super().__init__()
        text = f"{label}: {value}"
        self._full = f"{label}: {' '.join(value.split())}"
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setProperty("role", "metadataValue")
        self.setAccessibleName(text)
        self.setToolTip("<qt>" + escape(text).replace("\n", "<br>") + "</qt>")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(self._full)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = self.contentsRect().width()
        self.setText(self.fontMetrics().elidedText(self._full, Qt.TextElideMode.ElideRight, width))


def _example_settings(rows: list[tuple[str, str]]) -> QWidget:
    host = QWidget()
    host.setProperty("role", "metadataContents")
    column = _column(host)
    column.addWidget(_heading("Example settings", "settings"))
    grid = QGridLayout()
    grid.setHorizontalSpacing(12)
    grid.setVerticalSpacing(4)
    grid.setColumnStretch(0, 1)
    grid.setColumnStretch(1, 1)
    order = {
        label: index
        for index, label in enumerate(
            (
                "Sampler",
                "Steps",
                "Guidance / CFG",
                "Seed",
                "Checkpoint",
                "Checkpoint resource",
                "LoRAs in prompt",
                "LoRA/resource models",
                "Width",
                "Height",
                "Size",
                "Image dimensions",
            )
        )
    }
    for index, (label, value) in enumerate(sorted(rows, key=lambda row: order.get(row[0], len(order)))):
        grid.addWidget(_ExampleSettingLabel(label, value), index // 2, index % 2)
    column.addLayout(grid)
    return host


def _settings(
    rows: tuple[tuple[str, str], ...], action_for, *, title: str | None = "Example settings", spacious: bool = False
) -> QWidget:
    host = QWidget()
    host.setProperty("role", "metadataContents")
    column = _column(host)
    if title:
        column.addWidget(_heading(title, "settings"))
    grid = QGridLayout()
    grid.setContentsMargins(0, 0, 0, 0)
    grid.setHorizontalSpacing(8)
    grid.setVerticalSpacing(6 if spacious else 3)
    grid.setColumnStretch(0, 1 if spacious else 2)
    grid.setColumnStretch(1, 2 if spacious else 3)
    for index, (label, value) in enumerate(rows):
        grid.addWidget(metadata_label(label, "metadataCaption"), index, 0, Qt.AlignmentFlag.AlignTop)
        grid.addWidget(metadata_label(value), index, 1)
        if apply := _apply_button(label, value, action_for):
            grid.addWidget(apply, index, 2, Qt.AlignmentFlag.AlignTop)
    column.addLayout(grid)
    return host


def section_widget(
    section: MetadataSection, action_for=None, *, framed: bool = False, photo: QWidget | None = None
) -> QWidget:
    """The same section contents in hints or a permanently open Details card."""
    icon = "document" if section.kind == "example" else "info"
    if framed:
        host = QFrame()
        host.setProperty("role", "metadataDetailsSection")
        shell = _column(host, (1, 1, 1, 1), 0)
        heading = QFrame(host)
        heading.setProperty("role", "metadataDetailsSectionHeader")
        header_layout = _column(heading, (10, 7, 10, 7))
        header_layout.addWidget(_heading(section.title, section.icon or icon))
        shell.addWidget(heading)
        body = QWidget(host)
        body.setProperty("role", "metadataContents")
        column = _column(body, (11, 9, 11, 11), 7)
        shell.addWidget(body)
    else:
        host = QWidget()
        host.setProperty("role", "metadataContents")
        column = _column(host, spacing=5)
        column.addWidget(_heading(section.title, icon))
    if section.kind == "note":
        for _, value in section.rows:
            column.addWidget(metadata_label(value, "metadataCaption"))
        return host
    if section.kind == "facts":
        column.addWidget(_settings(section.rows, None, title=None, spacious=framed))
        return host
    if section.kind == "inventory":
        for index, (name, value) in enumerate(section.rows):
            if index:
                column.addWidget(metadata_separator())
            column.addWidget(metadata_label(name, "metadataHeading"))
            column.addWidget(metadata_label(value))
        return host
    if section.kind == "example":
        if photo is not None:
            row = QHBoxLayout()
            row.setSpacing(10)
            row.addWidget(photo, 0, Qt.AlignmentFlag.AlignTop)
            settings_host = QWidget()
            settings_host.setProperty("role", "metadataContents")
            row.addWidget(settings_host, 1)
            column.addLayout(row)
            column = _column(settings_host, spacing=7)
        elif framed:
            column.addWidget(metadata_label("Example photo not available in this listing.", "metadataCaption"))
        if framed and not section.rows:
            column.addWidget(metadata_label("No creation settings supplied for this image.", "metadataCaption"))
        settings = []
        for label, value in section.rows:
            if label in ("Positive prompt", "Negative prompt"):
                column.addWidget(_prompt_card(label, value, action_for, compact=framed))
            elif label.startswith("Negative prompt ("):
                column.addWidget(_prompt_card(label, value, None, compact=framed))
            else:
                settings.append((label, value))
        if settings:
            column.addWidget(_example_settings(settings) if framed else _settings(tuple(settings), action_for))
        return host
    chips = dict(section.chips)
    for index, (label, value) in enumerate(section.rows):
        if index:
            column.addWidget(metadata_separator())
        icon = (
            "weight"
            if "weight" in label.lower()
            else "list-checks"
            if "tag" in label.lower() or "trigger" in label.lower()
            else "document"
        )
        column.addWidget(_heading(label, icon))
        if chips.get(label):
            column.addWidget(_chips(chips[label]))
        else:
            column.addWidget(metadata_label(value))
    return host


class _AccordionHeader(QPushButton):
    """The entire two-line native button is one keyboard and mouse target."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setProperty("role", "metadataAccordionHeader")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 6, 8, 6)
        row.setSpacing(8)
        self.arrow = QLabel(self)
        self.arrow.setProperty("role", "metadataChevron")
        self.arrow.setProperty("direction", "right")
        self.arrow.setFixedSize(16, 16)
        self.arrow.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(self.arrow)
        labels = QVBoxLayout()
        labels.setContentsMargins(0, 0, 0, 0)
        labels.setSpacing(2)
        self.title = metadata_label("", "metadataCardTitle", selectable=False)
        self.trigger = metadata_label("", "metadataHeaderCaption", selectable=False)
        for label in (self.arrow, self.title, self.trigger):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        labels.addWidget(self.title)
        labels.addWidget(self.trigger)
        row.addLayout(labels, 1)

    def sizeHint(self):
        layout = self.layout()
        return layout.sizeHint() if layout is not None else super().sizeHint()

    def minimumSizeHint(self):
        layout = self.layout()
        return QSize(0, layout.minimumSize().height()) if layout is not None else super().minimumSizeHint()

    def heightForWidth(self, width):
        layout = self.layout()
        return layout.heightForWidth(width) if layout is not None else super().heightForWidth(width)


class MetadataAccordion(QFrame):
    """One native disclosure. The overlay decides which card may be open."""

    def __init__(self, parent=None, *, action_for=None):
        super().__init__(parent)
        self._action_for = action_for
        self.setProperty("role", "metadataAccordion")
        self.setProperty("expanded", False)
        self._column = _column(self, (1, 1, 1, 1), 0)
        self.header = _AccordionHeader(self)
        self._column.addWidget(self.header)
        self.body = QWidget(self)
        self.body.setProperty("role", "metadataContents")
        body_layout = _column(self.body, (9, 8, 9, 9), 8)
        self._saved = QWidget(self.body)
        self._saved.setProperty("role", "metadataContents")
        saved_layout = _column(self._saved)
        saved_layout.addWidget(_heading("Saved trigger words", "list-checks"))
        self._saved_value = metadata_label("")
        saved_layout.addWidget(self._saved_value)
        saved_layout.addWidget(metadata_separator())
        self._saved.hide()
        body_layout.addWidget(self._saved)
        details = QWidget(self.body)
        details.setProperty("role", "metadataContents")
        self._body = _column(details, spacing=8)
        body_layout.addWidget(details)
        self._column.addWidget(self.body)
        self.body.hide()
        self._rendered = None
        self._header_value = None

    def set_header(self, name: str, weight: float, triggers: str) -> None:
        value = (name, weight, triggers)
        if value == self._header_value:
            return
        self._header_value = value
        title = f"{name} · {weight:g}"
        caption = f"Saved triggers: {triggers}" if triggers else ""
        self.header.title.setText(title)
        self.header.trigger.setText(caption)
        self.header.trigger.setVisible(bool(caption))
        self._saved_value.setText(triggers or "")
        self._saved.setVisible(bool(triggers))
        self.header.setAccessibleName(f"{title}. {caption}" if caption else title)
        self.header.updateGeometry()

    def set_expanded(self, expanded: bool) -> None:
        blocked = self.header.blockSignals(True)
        self.header.setChecked(expanded)
        self.header.blockSignals(blocked)
        self.setProperty("expanded", expanded)
        self.header.arrow.setProperty("direction", "down" if expanded else "right")
        _repolish(self.header.arrow)
        _repolish(self)
        self.body.setVisible(expanded)

    def set_sections(self, sections: tuple[MetadataSection, ...], *, loading: bool) -> None:
        state = (sections, loading)
        if self._rendered == state:
            return
        self._rendered = state
        while self._body.count():
            item = self._body.takeAt(0)
            if widget := item.widget():
                widget.hide()
                widget.deleteLater()
        if loading:
            self._body.addWidget(metadata_label("Loading local metadata…", "metadataCaption"))
        elif not sections:
            self._body.addWidget(metadata_label("No additional local usage metadata.", "metadataCaption"))
        else:
            examples = False
            for index, section in enumerate(sections):
                if index:
                    self._body.addWidget(metadata_separator())
                if section.kind == "example" and not examples:
                    self._body.addWidget(_heading("Examples (text only)", "layers"))
                    examples = True
                self._body.addWidget(section_widget(section, self._action_for))
