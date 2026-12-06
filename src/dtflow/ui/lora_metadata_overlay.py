"""In-window, single-record LoRA metadata editor over Connections (#373).

Cancel or Escape closes it back to the expanded library with the same row selected. Save writes only the canonical local
metadata row; nothing is uploaded or renamed and no identifier or receipt changes."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QEvent, QFile, QIODevice, QObject, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import QFrame, QMenu, QVBoxLayout, QWidget

from dtflow.core.lora_metadata import display_record
from dtflow.core.models import ValidationError
from dtflow.services.catalogue import FAMILY_LABELS
from dtflow.services.lora_convert.source_metadata import DetailModel, detail_model
from dtflow.services.lora_descriptions import descriptive_metadata
from dtflow.services.lora_metadata_edit import save_lora_metadata
from dtflow.services.lora_naming import architecture_shortcode
from dtflow.ui.runner import AsyncRunner
from dtflow.ui.source_details_view import RegionTooltip, metadata_tooltip, replace_with_runs

_SHORT_NAME = re.compile(r"^[A-Za-z0-9_]{1,20}$")


def _load_form() -> QWidget:
    file = QFile(str(Path(__file__).with_name("forms") / "lora_metadata_editor.ui"))
    if not file.open(QIODevice.OpenModeFlag.ReadOnly):
        raise OSError("LoRA metadata form unavailable.")
    try:
        form = QUiLoader().load(file)
    finally:
        file.close()
    if form is None:
        raise OSError("LoRA metadata form could not be loaded.")
    return form


class _Resize(QObject):
    def __init__(self, host: QWidget, overlay: QWidget):
        super().__init__(overlay)
        self.host, self.overlay = host, overlay
        host.installEventFilter(self)

    def eventFilter(self, watched, event):
        if watched is self.host and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self.overlay.setGeometry(self.host.rect())
        return False


class LoraMetadataOverlay(QObject):
    """Opens over ``host`` (the Connections center workspace); ``on_saved`` runs after a successful save."""

    def __init__(
        self,
        host: QWidget,
        runner: AsyncRunner,
        state_dir: Path,
        *,
        on_saved: Callable[[], None],
        on_closed: Callable[[], None],
    ):
        super().__init__(host)
        self.runner, self.state_dir, self._on_saved, self._on_closed = runner, Path(state_dir), on_saved, on_closed
        self.overlay = QFrame(host)
        self.overlay.setObjectName("loraMetadataOverlay")
        self.overlay.setStyleSheet("#loraMetadataOverlay { background-color: rgba(0, 0, 0, 150); }")
        self.overlay.setVisible(False)
        layout = QVBoxLayout(self.overlay)
        self.form = _load_form()
        layout.addStretch(1)
        layout.addWidget(self.form, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addStretch(1)
        _Resize(host, self.overlay)
        self._details_model = DetailModel()
        self._summary = replace_with_runs(self.form.loraMetadataSourceSummary)
        self._tags_line = replace_with_runs(self.form.loraMetadataSourceTags)
        self._region_tip = RegionTooltip(self.form, [self._summary, self._tags_line], margin=6)
        self.form.loraMetadataCancel.clicked.connect(self.close)
        self.form.loraMetadataSave.clicked.connect(self.save)
        self.form.loraMetadataCivitai.clicked.connect(self._open_civitai)
        escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.overlay)
        escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        escape.activated.connect(self.close)
        self._identity: tuple[str, int] | None = None
        self._source_read = None
        self._civitai_url: str | None = None
        self._saving = False

    def is_open(self) -> bool:
        return self.overlay.isVisible()

    def open(
        self, record: dict, name: str, architectures: tuple[str, ...], source_details: DetailModel | None = None
    ) -> None:
        """Show one record. ``architectures`` are the backend-verified LoRA choices; the saved declaration stays listed.

        ``source_details`` is read-only content from the retained source metadata (#414); they are never editable.
        """
        form = self.form
        self._set_source_details(source_details or DetailModel())
        self._identity = (record["sha256"], record["size"])
        self._clear_civitai_links()
        form.loraMetadataFile.setText(name)
        combo = form.loraMetadataArchitecture
        combo.clear()
        combo.addItem("Not declared (use file detection)", None)
        declared = record.get("declared_version")
        offered = tuple(
            dict.fromkeys(
                v for v in (*architectures, record.get("detected_version"), declared) if v and architecture_shortcode(v)
            )
        )
        for version in offered:
            combo.addItem(FAMILY_LABELS.get(version, version), version)
        combo.setCurrentIndex(max(0, combo.findData(declared)))
        detected = record.get("detected_version")
        evidence = (
            f"Detected from file: {FAMILY_LABELS.get(detected, detected)}."
            if detected
            else "No architecture could be detected from the file."
        )
        if declared and detected and declared != detected:
            evidence += " Your declaration wins for dispatch and the conflict stays recorded."
        form.loraMetadataArchitectureEvidence.setText(evidence)
        form.loraMetadataShortName.setText(record.get("short_name") or "")
        form.loraMetadataFormat.setCurrentIndex(
            max(0, form.loraMetadataFormat.findText(record.get("format_code") or ""))
        )
        form.loraMetadataTriggers.setText(record.get("trigger_words") or "")
        self._error("")
        form.loraMetadataSave.setEnabled(True)
        self.overlay.setGeometry(self.overlay.parentWidget().rect())
        self.overlay.raise_()
        self.overlay.setVisible(True)
        form.loraMetadataShortName.setFocus()
        if not self.runner.closed:
            ticket = self._source_read = object()
            self.runner.submit(
                descriptive_metadata(self.state_dir, *self._identity),
                lambda result, failure: self._show_civitai_links(ticket, result, failure),
            )

    def _set_source_details(self, model: DetailModel) -> None:
        self._details_model = model
        tip = metadata_tooltip(model)
        self._region_tip.set_text(tip)
        self._summary.set_runs(model.runs)
        self._summary.setVisible(bool(model))
        self._tags_line.set_runs(model.tag_runs)
        self._tags_line.setVisible(bool(model.tags))
        self._summary.setToolTip(tip)
        self._tags_line.setToolTip(tip)

    def _clear_civitai_links(self) -> None:
        self._source_read = self._civitai_url = None
        button = self.form.loraMetadataCivitai
        if (menu := button.menu()) is not None:
            button.setMenu(None)
            menu.deleteLater()
        button.hide()

    def _show_civitai_links(self, ticket, result, failure) -> None:
        if ticket is not self._source_read or not self.is_open() or failure is not None or not result:
            return
        if metadata := display_record(result):
            self._set_source_details(detail_model(metadata))
        links = {}
        for source in result["providers"]:
            if not (url := source.get("model_page_url")):
                continue
            parts = (source.get("model_name"), source.get("version_name"))
            name = " · ".join(part for part in dict.fromkeys(parts) if part) or "Civitai page"
            ident = source.get("version_id") or source["model_id"]
            links.setdefault(url, f"{name[:120]} ({ident})".replace("&", "&&"))
        if not links:
            return
        button = self.form.loraMetadataCivitai
        if len(links) == 1:
            self._civitai_url = next(iter(links))
            button.setText("Open on Civitai ↗")
        else:
            menu = QMenu(button)
            for url, label in links.items():
                menu.addAction(label, lambda _checked=False, address=url: QDesktopServices.openUrl(QUrl(address)))
            button.setText("Civitai source pages ↗")
            button.setMenu(menu)
        button.show()

    def _open_civitai(self) -> None:
        if self.is_open() and self._civitai_url:
            QDesktopServices.openUrl(QUrl(self._civitai_url))

    def close(self) -> None:
        if self._saving:
            return
        self._clear_civitai_links()
        self.overlay.setVisible(False)
        self._on_closed()

    def _error(self, text: str) -> None:
        self.form.loraMetadataError.setText(text)
        self.form.loraMetadataError.setVisible(bool(text))

    def save(self) -> None:
        if self._saving or self._identity is None or self.runner.closed:
            return
        form = self.form
        name = form.loraMetadataShortName.text().strip()
        if name and not _SHORT_NAME.fullmatch(name):
            self._error("Short name must be 1-20 ASCII letters, digits, or underscores.")
            return
        sha256, size = self._identity
        version = form.loraMetadataArchitecture.currentData()
        quantization = form.loraMetadataFormat.currentText()
        fields = {
            "declared_version": version,
            "short_name": name or None,
            "format_code": quantization if quantization in ("F16", "Q8P") else None,
            "trigger_words": form.loraMetadataTriggers.text(),
        }
        self._saving = True
        form.loraMetadataSave.setEnabled(False)

        def saved(_record, failure) -> None:
            self._saving = False
            if failure is not None:
                form.loraMetadataSave.setEnabled(True)
                self._error(str(failure) if isinstance(failure, ValidationError) else "The metadata was not saved.")
                return
            self._clear_civitai_links()
            self.overlay.setVisible(False)
            self._on_saved()

        self.runner.submit(save_lora_metadata(self.state_dir, sha256, size, **fields), saved)
