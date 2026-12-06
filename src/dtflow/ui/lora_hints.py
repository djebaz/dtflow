"""Read-only LoRA hints from the window-owned local metadata projection.

Prompt panels and picker hover cards only display saved data; neither reads providers nor changes prompts.
"""

import html
import re
from pathlib import Path
from collections.abc import Callable, Sequence

from PySide6.QtCore import QEvent, QObject, QSize, Qt
from PySide6.QtGui import QIcon, QTextOption
from PySide6.QtWidgets import QFrame, QLabel, QTextBrowser, QToolButton, QToolTip, QVBoxLayout, QWidget
from shiboken6 import isValid

from dtflow.core.models import LoRASelection
from dtflow.core.lora_metadata import display_record, identity
from dtflow.services.lora_convert.source_metadata import detail_model
from dtflow.services.lora_naming import display_label
from dtflow.services.lora_descriptions import descriptive_metadata
from dtflow.ui.lora_presentation import escaped_text, usage_sections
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

    def prompt_identity(self, identifier: str) -> tuple[str, int] | None:
        """Resolve exact known identifiers to one content identity, never a similar display name."""
        name = identifier.casefold()
        matches = {
            (entry.get("sha256"), entry.get("size"))
            for entry in self.entries
            if str(entry.get("name", "")).casefold() == name
        }
        matches.update(
            content for content, record in self.records.items()
            if str(record.get("managed_identifier", "")).casefold() == name
        )
        if len(matches) != 1:
            return None
        content = next(iter(matches))
        return content if identity(*content) else None

    def read_details(self, content: tuple[str, int], callback) -> bool:
        if self._runner is None or self._state_dir is None or self._runner.closed:
            return False
        self._runner.submit(descriptive_metadata(self._state_dir, *content, include_examples=True), callback)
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
        self._on_toggle = on_toggle
        # All rich observations live only for this open panel and exact selected content.
        self._expanded = set()
        self._details = {}
        self._pending = {}
        self._rows = []
        self._html = ""
        self.frame = QFrame(host)
        self.frame.setObjectName("promptHintsOverlay")
        self.frame.setProperty("role", "sectionCard")
        self.frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        column = QVBoxLayout(self.frame)
        column.setContentsMargins(12, 12, 12, 12)
        column.setSpacing(8)
        heading = QLabel("LoRA prompt hints", self.frame)
        heading.setProperty("textRole", "section")
        column.addWidget(heading)
        self.content = QTextBrowser(self.frame)
        self.content.setObjectName("promptHintsContent")
        self.content.setOpenExternalLinks(False)
        self.content.setOpenLinks(False)
        self.content.setFrameShape(QFrame.Shape.NoFrame)
        self.content.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.content.anchorClicked.connect(self._toggle_card)
        column.addWidget(self.content, 1)
        self.frame.hide()
        host.installEventFilter(self)

    @property
    def open(self) -> bool:
        return self._button is not None

    def bind(
        self, button: QToolButton, selected: Callable[[], Sequence[LoRASelection]], *, title: str = "Applied LoRAs"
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
            button.setToolTip("Hide LoRA prompt hints")
            button.setAccessibleName("Hide LoRA prompt hints")
            self.refresh()
            self.frame.setGeometry(self.host.rect())
            self.frame.show()
            self.frame.raise_()
            if self._on_toggle:
                self._on_toggle()

        button.toggled.connect(toggled)

    def _selected_rows(self, source):
        counts = {}
        rows = []
        for selection in self._selected() if self._selected is not None else ():
            index = counts.get(selection.identifier, 0)
            counts[selection.identifier] = index + 1
            content = source.prompt_identity(selection.identifier) if source is not None else None
            key = (selection.identifier, index, content)
            rows.append((key, selection, content))
        return rows

    def _toggle_card(self, url) -> None:
        if url.scheme() != "dtflow-hint" or self._selected is None:
            return
        try:
            index = int(url.path())
        except ValueError:
            return
        if not 0 <= index < len(self._rows):
            return
        key = self._rows[index][0]
        if key in self._expanded:
            self._expanded.remove(key)
        else:
            self._expanded.add(key)
        self.refresh()

    def _load_details(self, source, content) -> None:
        if content is None or content in self._details or content in self._pending or source is None:
            return
        ticket = object()
        self._pending[content] = ticket

        def delivered(result, error):
            # A closed/replaced panel or a removed content identity cannot receive this response.
            if not isValid(self.frame) or self._pending.get(content) is not ticket:
                return
            self._pending.pop(content, None)
            self._details[content] = result if error is None and isinstance(result, dict) else None
            self.refresh()

        if not source.read_details(content, delivered):
            self._pending.pop(content, None)
            self._details[content] = None

    def _card_html(self, index, key, selection, content, source, tokens) -> str:
        expanded = key in self._expanded
        rich = self._details.get(content)
        saved = source.records.get(content) if source is not None else None
        trigger = (saved or {}).get("trigger_words", "") if saved is not None else (rich or {}).get(
            "saved_trigger_words", ""
        )
        arrow = "▾" if expanded else "▸"
        title = escaped_text(display_label(selection.identifier))
        heading = f"{arrow} {title} · {selection.weight:g}"
        color = tokens["color.selectionText"] if expanded else tokens["color.text"]
        background = tokens["color.selection"] if expanded else tokens["color.sectionHeader"]
        header = (
            f'<a href="dtflow-hint:{index}" style="color:{color};font-weight:600;'
            f'text-decoration:none">{heading}</a>'
        )
        if trigger:
            header += f'<br><span style="color:{tokens["color.secondary"]}">Saved triggers: </span>'
            header += escaped_text(trigger)
        rows = [f'<tr><td bgcolor="{background}">{header}</td></tr>']
        if expanded:
            fallback = source.descriptions.get(content, {}) if source is not None else {}
            metadata = rich if rich is not None else fallback
            sections = usage_sections(metadata)
            body = []
            for section in sections:
                body.append(
                    f'<p style="font-weight:600;color:{tokens["color.text"]};margin-top:8px;'
                    f'margin-bottom:3px">{escaped_text(section.title)}</p>'
                )
                for label, value in section.rows:
                    body.append(
                        f'<p style="margin-top:3px;margin-bottom:6px">'
                        f'<span style="font-weight:600;color:{tokens["color.secondary"]}">'
                        f'{escaped_text(label)}</span><br>{escaped_text(value)}</p>'
                    )
            if content in self._pending:
                body.append(f'<p style="color:{tokens["color.secondary"]}">Loading local metadata…</p>')
            elif not body:
                body.append(f'<p style="color:{tokens["color.secondary"]}">No additional local usage metadata.</p>')
            rows.append(f'<tr><td bgcolor="{tokens["color.surface"]}">{"".join(body)}</td></tr>')
        return (
            f'<table width="100%" cellspacing="0" cellpadding="6" '
            f'style="border:1px solid {tokens["color.border"]}">{"".join(rows)}</table>'
        )

    def refresh(self) -> None:
        """Reconcile the current selection; rich reads occur only for explicitly expanded LoRAs."""
        if self._selected is None:
            return
        source = library(self.host)
        self._rows = self._selected_rows(source)
        keys = {key for key, _, _ in self._rows}
        self._expanded.intersection_update(keys)
        contents = {content for _, _, content in self._rows if content is not None}
        self._details = {content: data for content, data in self._details.items() if content in contents}
        self._pending = {content: ticket for content, ticket in self._pending.items() if content in contents}
        for key, _, content in self._rows:
            if key in self._expanded:
                self._load_details(source, content)
        tokens = load_tokens()
        if not self._rows:
            body = "<p>No LoRAs selected for this prompt.</p>"
        else:
            title = escaped_text(self._title)
            cards = [
                self._card_html(index, key, selection, content, source, tokens)
                for index, (key, selection, content) in enumerate(self._rows)
            ]
            body = f'<p style="font-weight:600">{title}</p>' + "<br>".join(cards)
        rendered = (
            f'<div style="font-size:{tokens["type.small"]};color:{tokens["color.text"]}">{body}</div>'
        )
        if rendered != self._html:
            bar = self.content.verticalScrollBar()
            scroll = bar.value()
            self.content.setHtml(rendered)
            self._html = rendered
            bar.setValue(min(scroll, bar.maximum()))

    def close(self) -> None:
        button = self._button
        self._button = None
        self._selected = None
        self._expanded.clear()
        self._details.clear()
        self._pending.clear()
        self._rows.clear()
        self._html = ""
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
