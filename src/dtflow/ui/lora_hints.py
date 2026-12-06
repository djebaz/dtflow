"""Read-only LoRA hints from the window-owned local metadata projection.

Prompt panels and picker hover cards read only saved metadata. Generate can explicitly apply example values to its draft.
"""

import asyncio
import html
import re
from pathlib import Path
from collections.abc import Callable, Sequence

from PySide6.QtCore import QEvent, QObject, QSize, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QScrollArea, QToolButton, QToolTip, QVBoxLayout, QWidget
from shiboken6 import isValid

from dtflow.core.models import LoRASelection
from dtflow.core.lora_metadata import display_record, identity
from dtflow.services.lora_convert.source_metadata import detail_model
from dtflow.services.lora_naming import display_label
from dtflow.services.lora_descriptions import OPTIONAL_FAILURES, descriptive_metadata
from dtflow.ui.lora_metadata_widgets import MetadataAccordion
from dtflow.ui.lora_presentation import usage_sections
from dtflow.ui.theme import load_tokens

MAX_HINT_GROUPS = 8
MAX_HINT_LORAS = 16
PROMPT_TAGS = 8


def _phrase(value: str) -> str:
    return next((part.strip() for part in re.split(r"[,;\n]", value) if part.strip()), "")


class HintLibrary:
    """Window-owned presentation projection, not a receipt/availability or dispatch authority."""

    def __init__(self):
        self.entries: list[dict] = []
        self.records: dict[tuple[str, int], dict] = {}
        self.descriptions: dict[tuple[str, int], dict] = {}
        self._runner = None
        self._state_dir = None

    def configure_details(self, runner, state_dir: Path) -> None:
        """Use the window's existing async runner for explicit metadata inspections."""
        self._runner, self._state_dir = runner, state_dir

    def prompt_identities(self, identifiers) -> dict:
        """Resolve exact selected identifiers in one pass over the existing local library."""
        names = {identifier.casefold() for identifier in identifiers}
        matches = {name: set() for name in names}
        for entry in self.entries:
            name = str(entry.get("name", "")).casefold()
            if name in matches:
                matches[name].add((entry.get("sha256"), entry.get("size")))
        for content, record in self.records.items():
            name = str(record.get("managed_identifier", "")).casefold()
            if name in matches:
                matches[name].add(content)
        return {
            name: content
            for name, candidates in matches.items()
            if len(candidates) == 1 and identity(*(content := next(iter(candidates))))
        }

    def prompt_identity(self, identifier: str) -> tuple[str, int] | None:
        return self.prompt_identities((identifier,)).get(identifier.casefold())

    def read_details(self, content: tuple[str, int], callback) -> bool:
        if self._runner is None or self._state_dir is None or self._runner.closed:
            return False
        fallback = self.descriptions.get(content, {})

        async def read():
            try:
                metadata = await descriptive_metadata(self._state_dir, *content, include_examples=True)
            except OPTIONAL_FAILURES:
                metadata = fallback
            sections = await asyncio.to_thread(usage_sections, metadata)
            return sections, metadata.get("saved_trigger_words", "")

        self._runner.submit(read(), callback)
        return True

    def _find(self, identifier: str):
        matches = [
            entry
            for entry in self.entries
            if identifier.casefold()
            in {
                str(entry.get("name", "")).casefold(),
                str(
                    self.records.get((entry.get("sha256"), entry.get("size")), {}).get("managed_identifier", "")
                ).casefold(),
            }
        ]
        identities = {(e.get("sha256"), e.get("size")) for e in matches}
        if len(identities) != 1:
            return None, None  # never guess between content identities or imported names
        identity = next(iter(identities))
        return matches[-1], self.records.get(identity)

    def card(self, selection: LoRASelection, *, detailed: bool = False) -> str:
        tokens = load_tokens()
        escape = html.escape

        def text(value: str, *, strong=False) -> str:
            color = tokens["color.text" if strong else "color.secondary"]
            weight = tokens["type.weightEmphasis" if strong else "type.weightBody"]
            return f'<span style="color:{color};font-weight:{weight}">{escape(value)}</span>'

        entry, saved = self._find(selection.identifier)
        source = display_record(self.descriptions.get((entry.get("sha256"), entry.get("size"))) if entry else None)
        model = detail_model(source if isinstance(source, dict) else None)
        fields = source.get("fields", {}) if isinstance(source, dict) else {}
        trigger = _phrase(str(saved.get("trigger_words", ""))) if saved is not None else ""
        rows = []
        if trigger:
            rows.append(text("Saved trigger: ") + text(trigger, strong=True))
        elif saved is not None:
            rows.append(text("Saved trigger: none (cleared or not set)"))
        declared = _phrase(str(fields.get("modelspec.trigger_phrase", "")))
        if declared and declared != trigger:
            rows.append(text("File-declared trigger: ") + text(declared, strong=True))
        classes = fields.get("ss_class_tokens")
        if isinstance(classes, str) and classes:
            rows.append(text("Training/class phrase: ") + text(classes, strong=True))
        usage = fields.get("modelspec.usage_hint")
        if isinstance(usage, str) and usage:
            rows.append(text("Usage hint: ") + text(usage, strong=True))
        tags = model.tag_counts
        if tags:
            shown = tags if detailed else tags[:PROMPT_TAGS]
            rows.append(
                text("Training tags (not necessarily triggers): ")
                + text(" · ".join(f"{tag} ({count})" for tag, count in shown), strong=True)
                + (text(f" · showing {len(shown)} of {len(tags)} retained tags") if len(shown) < len(tags) else "")
            )
        if not rows:
            rows.append(text("No locally retained trigger/training metadata for this LoRA."))
        body = "<br>".join(rows)
        if detailed and model:
            secondary = [
                text(label + ": ") + text(value, strong=True)
                for label, value in model.facts
                if label not in {"Trigger phrase", "Class tokens", "Usage hint"}
            ]
            body += "<br><br>" + "<br>".join(secondary) if secondary else ""
        heading = text(display_label(selection.identifier), strong=True) + text(f"  ·  weight {selection.weight:g}")
        return (
            f'<table width="100%" cellspacing="0" cellpadding="6" style="border:1px solid {tokens["color.border"]}">'
            f'<tr><td bgcolor="{tokens["color.sectionHeader"]}">{heading}</td></tr>'
            f"<tr><td>{body}</td></tr></table>"
        )

    def tooltip(self, groups, *, detailed=False) -> str:
        tokens = load_tokens()
        sections = []
        for title, selected in groups[:MAX_HINT_GROUPS]:
            selected = tuple(selected)
            if not selected:
                continue
            cards = [self.card(item, detailed=detailed) for item in selected[:MAX_HINT_LORAS]]
            if len(selected) > MAX_HINT_LORAS:
                cards.append(html.escape(f"{len(selected) - MAX_HINT_LORAS} more LoRAs not shown."))
            sections.append(
                f'<p style="font-weight:{tokens["type.weightEmphasis"]};color:{tokens["color.text"]}">'
                + html.escape(title)
                + "</p>"
                + "<br>".join(cards)
            )
        if len(groups) > MAX_HINT_GROUPS:
            sections.append(html.escape(f"Showing the first {MAX_HINT_GROUPS} of {len(groups)} LoRA sets."))
        if not sections:
            return ""
        return f'<div style="font-size:{tokens["type.small"]};white-space:pre-wrap">' + "<br>".join(sections) + "</div>"


def library(widget: QWidget) -> HintLibrary | None:
    return getattr(widget.window(), "_lora_hint_library", None)


class PromptHintOverlay(QObject):
    """One icon-button-controlled, scrollable LoRA hint panel above an existing inspector or canvas.

    The host owns the geometry. On Generate/Queues it is the right inspector scroll viewport,
    which sits below the persistent Images navigation button; in Workflows it is the canvas host.
    """

    def __init__(self, host: QWidget, *, on_toggle: Callable[[], None] | None = None):
        super().__init__(host)
        self.host = host
        self._button: QToolButton | None = None
        self._selected: Callable[[], Sequence[LoRASelection]] | None = None
        self._title = ""
        self._action_for = None
        self._on_toggle = on_toggle
        self._active = None
        self._details = {}
        self._pending = {}
        self._cards = {}
        self._rows = []
        self.frame = QFrame(host)
        self.frame.setObjectName("promptHintsOverlay")
        self.frame.setProperty("role", "sectionCard")
        self.frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        column = QVBoxLayout(self.frame)
        column.setContentsMargins(8, 8, 8, 8)
        column.setSpacing(6)
        top = QHBoxLayout()
        heading = QLabel("LoRA prompt hints", self.frame)
        heading.setProperty("textRole", "section")
        top.addWidget(heading, 1)
        close = QToolButton(self.frame)
        close.setProperty("role", "metadataAction")
        close.setText("×")
        close.setToolTip("Close LoRA prompt hints")
        close.setAccessibleName("Close LoRA prompt hints")
        close.setFixedSize(26, 26)
        close.clicked.connect(self.close)
        top.addWidget(close)
        column.addLayout(top)
        self._context = QLabel(self.frame)
        self._context.setProperty("role", "secondary")
        self._context.setTextFormat(Qt.TextFormat.PlainText)
        self._context.setWordWrap(True)
        self._context.hide()
        column.addWidget(self._context)
        self.content = QScrollArea(self.frame)
        self.content.setObjectName("promptHintsContent")
        self.content.setProperty("role", "pageScroll")
        self.content.setWidgetResizable(True)
        self.content.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content.setFrameShape(QFrame.Shape.NoFrame)
        self._container = QWidget()
        self._container.setProperty("role", "pageScrollContents")
        self._layout = QVBoxLayout(self._container)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._empty = QLabel("No LoRAs selected for this prompt.", self._container)
        self._empty.setProperty("role", "secondary")
        self._empty.setWordWrap(True)
        self._layout.addWidget(self._empty)
        self._layout.addStretch(1)
        self.content.setWidget(self._container)
        column.addWidget(self.content, 1)
        self.frame.hide()
        host.installEventFilter(self)

    @property
    def open(self) -> bool:
        return self._button is not None

    def bind(
        self,
        button: QToolButton,
        selected: Callable[[], Sequence[LoRASelection]],
        *,
        title: str = "Applied LoRAs",
        action_for=None,
    ) -> None:
        """Attach a fresh or persistent icon control; switching controls closes the old one."""
        button.setText("")
        button.setCheckable(True)
        button.setAutoRaise(True)
        button.setFixedSize(30, 30)
        button.setIcon(QIcon(str(Path(__file__).parents[1] / "resources" / "images" / "gallery" / "info.svg")))
        button.setIconSize(QSize(16, 16))
        button.setToolTip("Show LoRA prompt hints")
        button.setAccessibleName("Show LoRA prompt hints")

        def toggled(checked: bool) -> None:
            if not checked:
                if self._button is button:
                    self.close()
                return
            self.close()
            self._button, self._selected, self._title = button, selected, title
            self._action_for = action_for
            self._context.setText(title)
            self._context.setVisible(title != "Applied LoRAs")
            button.setToolTip("Hide LoRA prompt hints")
            button.setAccessibleName("Hide LoRA prompt hints")
            self.refresh()
            self.frame.setGeometry(self.host.rect())
            self.frame.show()
            self.frame.raise_()
            if self._on_toggle:
                self._on_toggle()

        button.toggled.connect(toggled)
        # Workflows can rebuild the same node's editor without closing its pinned hints.
        if (
            self._button is not None
            and self._button is not button
            and isValid(self._button)
            and title == self._title
            and button.objectName()
            and self._button.objectName() == button.objectName()
        ):
            previous = button.blockSignals(True)
            button.setChecked(True)
            button.blockSignals(previous)
            button.setToolTip("Hide LoRA prompt hints")
            button.setAccessibleName("Hide LoRA prompt hints")
            self._button, self._selected = button, selected
            self.refresh()

    def _selected_rows(self, source):
        selected = tuple(self._selected()) if self._selected is not None else ()
        identities = source.prompt_identities(item.identifier for item in selected) if source else {}
        counts = {}
        rows = []
        for selection in selected:
            index = counts.get(selection.identifier, 0)
            counts[selection.identifier] = index + 1
            content = identities.get(selection.identifier.casefold())
            key = (selection.identifier, index, content)
            rows.append((key, selection, content))
        return rows

    def _toggle_card(self, key, checked: bool) -> None:
        if key not in self._cards or self._selected is None:
            return
        previous = self._active
        self._active = key if checked else None
        if previous is not None and previous != self._active:
            self._cards[previous].set_expanded(False)
        card = self._cards[key]
        card.set_expanded(checked)
        if checked:
            self._show_active(library(self.host))
            self._layout.activate()
            self.content.ensureWidgetVisible(card.header, 0, 8)

    def _load_details(self, source, content) -> None:
        if content is None or content in self._details or content in self._pending or source is None:
            return
        ticket = object()
        self._pending[content] = ticket

        def delivered(result, error):
            if not isValid(self.frame) or self._pending.get(content) is not ticket:
                return
            self._pending.pop(content, None)
            self._details[content] = result if error is None and result is not None else ((), "")
            self.refresh()

        if not source.read_details(content, delivered):
            self._pending.pop(content, None)
            self._details[content] = ((), "")

    def _show_active(self, source) -> None:
        if self._active is None:
            return
        content = self._active[2]
        self._load_details(source, content)
        card = self._cards[self._active]
        details = self._details.get(content)
        card.set_sections(details[0] if details is not None else (), loading=content in self._pending)

    def refresh(self) -> None:
        """Reconcile cards; unchanged headers and loaded bodies are never rebuilt."""
        if self._selected is None:
            return
        source = library(self.host)
        rows = self._selected_rows(source)
        keys = [key for key, _, _ in rows]
        old_keys = [key for key, _, _ in self._rows]
        if self._active not in keys:
            self._active = None
        contents = {content for _, _, content in rows if content is not None}
        self._details = {content: data for content, data in self._details.items() if content in contents}
        self._pending = {content: ticket for content, ticket in self._pending.items() if content in contents}
        for key in tuple(self._cards):
            if key not in keys:
                card = self._cards.pop(key)
                self._layout.removeWidget(card)
                card.hide()
                card.deleteLater()
        for index, (key, selection, content) in enumerate(rows):
            if key not in self._cards:
                card = MetadataAccordion(self._container, action_for=self._action_for)
                card.header.toggled.connect(lambda checked, row=key: self._toggle_card(row, checked))
                self._cards[key] = card
            card = self._cards[key]
            if keys != old_keys:
                self._layout.removeWidget(card)
                self._layout.insertWidget(index, card)
                card.show()
            saved = source.records.get(content) if source is not None else None
            details = self._details.get(content)
            trigger = (saved or {}).get("trigger_words", "") if saved is not None else (details or ((), ""))[1]
            card.set_header(display_label(selection.identifier), selection.weight, trigger)
        self._rows = rows
        self._empty.setVisible(not rows)
        self._show_active(source)

    def close(self) -> None:
        button = self._button
        self._button = None
        self._selected = None
        self._action_for = None
        self._active = None
        self._details.clear()
        self._pending.clear()
        self._rows.clear()
        for card in self._cards.values():
            self._layout.removeWidget(card)
            card.hide()
            card.deleteLater()
        self._cards.clear()
        self.content.verticalScrollBar().setValue(0)
        self.frame.hide()
        if button is not None and isValid(button):
            button.setChecked(False)
            button.setToolTip("Show LoRA prompt hints")
            button.setAccessibleName("Show LoRA prompt hints")
        if button is not None and self._on_toggle:
            self._on_toggle()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt override
        if watched is self.host and event.type() in {QEvent.Type.Resize, QEvent.Type.Show}:
            self.frame.setGeometry(self.host.rect())
        return False


class LoRAHover(QObject):
    """Fetch current selection at hover time; parent filters and viewport filters die with the input/row."""

    def __init__(
        self, widget: QWidget, groups: Callable, *, detailed=False, descendants=False, lead: Callable | None = None
    ):
        super().__init__(widget)
        self._widget, self._groups, self._detailed, self._lead = widget, groups, detailed, lead
        watched = [widget]
        if descendants:
            watched.extend(widget.findChildren(QWidget))
        elif hasattr(widget, "viewport"):
            watched.append(widget.viewport())
        for item in watched:
            item.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.ToolTip:
            # Keep any other per-control hint (e.g. weight) available in the LoRA selector.
            if watched is not self._widget and isinstance(watched, QWidget) and watched.toolTip():
                return False
            source = library(self._widget)
            if source is not None:
                tip = source.tooltip(self._groups(), detailed=self._detailed)
                lead = self._lead() if self._lead is not None else ""
                if lead:
                    tip = f"<p style='white-space:pre-wrap;margin:0 0 6px 0'>{html.escape(lead)}</p>" + tip
                if tip:
                    QToolTip.showText(event.globalPos(), tip, self._widget)
                    event.accept()
                    return True
        return False
