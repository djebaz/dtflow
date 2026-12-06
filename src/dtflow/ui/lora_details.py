"""Read-only LoRA Details popup and the Downloads Gallery's local metadata adapter."""

from __future__ import annotations

import asyncio
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from dtflow.core.lora_metadata import civitai_model_page_url, identity, merge_provider_observations
from dtflow.persistence.assets import AssetRegistry
from dtflow.services.civitai_gallery import GalleryCard, VersionOption
from dtflow.services.lora_descriptions import OPTIONAL_FAILURES, descriptive_metadata
from dtflow.ui.lora_metadata_widgets import metadata_label, section_widget
from dtflow.ui.lora_presentation import details_sections
from dtflow.ui.runner import AsyncRunner


def _listing_observation(option: VersionOption) -> dict:
    version = option.version
    return {
        **version.descriptive,
        "provider": version.provider,
        "model_id": version.model_id,
        "version_id": version.version_id,
        "file_id": version.file.id,
        "model_name": version.model_name,
        "version_name": version.version_name,
        "creator": version.creator,
        "base_model_label": version.base_model,
        "original_filename": version.file.name,
        "trigger_words": version.trained_words,
        "tags": version.tags,
        "license": version.permissions,
        "availability": version.availability,
    }


async def _local_metadata(state: Path, option: VersionOption, listing: dict) -> dict:
    """Use only the exact provider file and a verified local content identity."""
    version = option.version
    if version.file.id is None:
        return {"providers": [listing]}
    registry = AssetRegistry(state)
    try:
        await registry.open()
        if version.file.sha256:
            source = await registry.source(version.file.sha256)
            candidates = (source,) if source else ()
        else:
            candidates = await registry.sources()
    finally:
        await registry.aclose()
    keys = ("provider", "model_id", "version_id", "file_id")
    exact = [row for row in candidates if all(row.get(key) == listing[key] for key in keys)]
    if len(exact) != 1:
        return {"providers": [listing]}
    source = exact[0]
    content = (source["sha256"], source["size"])
    output = (source.get("converted_sha256"), source.get("converted_size"))
    if not identity(*content):
        return {"providers": [listing]}
    retained = await descriptive_metadata(state, *(output if identity(*output) else content), include_examples=True)
    matching = [
        observation
        for observation in retained.get("providers", ())
        if all(observation.get(key) == listing[key] for key in keys)
        and (observation.get("source_sha256"), observation.get("source_size")) == content
    ]
    combined = listing
    for observation in matching:
        combined = merge_provider_observations(combined, observation, fill_only=True)
    return {
        "providers": [combined],
        "saved_trigger_words": retained.get("saved_trigger_words", ""),
        "embedded_sources": [
            item
            for item in retained.get("embedded_sources", ())
            if (item.get("source_sha256"), item.get("source_size")) == content
        ],
        "legacy_outputs": retained.get("legacy_outputs", ()),
    }


class LoraDetailsPopup(QFrame):
    """Reusable native light-dismiss inspector. Opening it does not select or download anything."""

    def __init__(self, host: QWidget, runner: AsyncRunner, state: Path | None):
        super().__init__(host, Qt.WindowType.Popup)
        self._host, self._runner, self._state = host, runner, state
        self.setObjectName("loraDetailsPopup")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAccessibleName("LoRA details")
        self._session = None
        self._pending: set[int] = set()
        self._choices: list[tuple[dict, VersionOption | None]] = []
        self._cache = {}
        self._source_url = None
        self._cover_url = None
        self._cover_pixmap: QPixmap | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(8)
        header = QHBoxLayout()
        header.addWidget(metadata_label("LoRA details", "metadataCardTitle", selectable=False), 1)
        close = QToolButton(self)
        close.setProperty("role", "metadataAction")
        close.setText("×")
        close.setFixedSize(26, 26)
        close.setToolTip("Close LoRA details")
        close.setAccessibleName("Close LoRA details")
        close.clicked.connect(self.close)
        header.addWidget(close)
        self._close_button = close
        layout.addLayout(header)

        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("loraDetailsContent")
        self._scroll.setProperty("role", "pageScroll")
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body.setProperty("role", "pageScrollContents")
        content = QVBoxLayout(body)
        content.setContentsMargins(0, 0, 4, 0)
        content.setSpacing(10)

        # The same expanded-card palette as prompt hints, but permanently open.
        hero = QFrame(body)
        hero.setProperty("role", "metadataAccordion")
        hero.setProperty("expanded", True)
        hero_layout = QVBoxLayout(hero)
        hero_layout.setContentsMargins(1, 1, 1, 1)
        hero_layout.setSpacing(0)
        title_band = QFrame(hero)
        title_band.setProperty("role", "metadataDetailsHeroHeader")
        title_layout = QVBoxLayout(title_band)
        title_layout.setContentsMargins(12, 9, 12, 9)
        title_layout.setSpacing(3)
        self._title = metadata_label("", "metadataDetailsTitle")
        title_layout.addWidget(self._title)
        self._creator = metadata_label("", "metadataHeaderCaption")
        title_layout.addWidget(self._creator)
        hero_layout.addWidget(title_band)

        summary = QWidget(hero)
        summary.setProperty("role", "metadataContents")
        summary_layout = QHBoxLayout(summary)
        summary_layout.setContentsMargins(10, 10, 10, 10)
        summary_layout.setSpacing(12)
        self._cover = QLabel(summary)
        self._cover.setProperty("role", "metadataDetailsCover")
        self._cover.setFixedSize(152, 152)
        self._cover.setWordWrap(True)
        self._cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._cover.setAccessibleName("Gallery cover image")
        summary_layout.addWidget(self._cover, 0, Qt.AlignmentFlag.AlignTop)

        identity_layout = QVBoxLayout()
        identity_layout.setSpacing(5)
        identity_layout.addWidget(metadata_label("Version", "metadataCaption", selectable=False))
        self._version = metadata_label("", "metadataCardTitle")
        identity_layout.addWidget(self._version)
        self._versions = QComboBox(summary)
        self._versions.setAccessibleName("Version or file to inspect")
        self._versions.setMinimumContentsLength(8)
        self._versions.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        identity_layout.addWidget(self._versions)
        self._family = metadata_label("", "metadataChip")
        self._family.setWordWrap(True)
        identity_layout.addWidget(self._family)
        self._support = metadata_label("", "metadataCaption")
        identity_layout.addWidget(self._support)
        self._link = QPushButton("Open on Civitai ↗", summary)
        self._link.clicked.connect(self._open_source)
        identity_layout.addWidget(self._link, 0, Qt.AlignmentFlag.AlignLeft)
        identity_layout.addStretch(1)
        summary_layout.addLayout(identity_layout, 1)
        hero_layout.addWidget(summary)
        content.addWidget(hero)

        sections_host = QWidget(body)
        sections_host.setProperty("role", "metadataContents")
        self._sections = QVBoxLayout(sections_host)
        self._sections.setContentsMargins(0, 0, 0, 0)
        self._sections.setSpacing(8)
        content.addWidget(sections_host)
        content.addStretch(1)
        self._scroll.setWidget(body)
        layout.addWidget(self._scroll, 1)
        self._versions.currentIndexChanged.connect(self._select)
        escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        escape.activated.connect(self.close)
        host.installEventFilter(self)

    def open_card(self, card: GalleryCard, cover: QPixmap | None = None) -> None:
        self.close()
        self._cover_url = card.cover_url
        self._cover_pixmap = cover
        self._title.setText(card.name)
        self._creator.setText(f"@{card.creator} · Civitai" if card.creator else "Civitai")
        self._choices = [(_listing_observation(option), option) for option in card.options]
        self._choices.extend((observation, None) for observation in card.inspection_only)
        if not self._choices:
            # Older/synthetic cards may have only the representative identity.
            self._choices.append(
                (
                    {
                        "provider": "civitai",
                        "model_id": card.model_id,
                        "version_id": card.version_id,
                        "model_name": card.name,
                        "version_name": card.version_name,
                        "base_model_label": card.base_model,
                        "trigger_words": card.trained_words,
                        "tags": card.tags,
                        "creator": card.creator,
                    },
                    None,
                )
            )
        self._versions.blockSignals(True)
        self._versions.clear()
        for observation, option in self._choices:
            parts = (observation.get("version_name") or "Version", observation.get("base_model_label"))
            label = " · ".join(part for part in parts if part)
            if option is not None:
                if sum(other.version.version_id == option.version.version_id for other in card.options) > 1:
                    label += f" · {option.version.file.name}"
            self._versions.addItem(label)
            if option is not None:
                self._versions.setItemData(
                    self._versions.count() - 1, option.version.file.name, Qt.ItemDataRole.ToolTipRole
                )
        index = next(
            (i for i, (observation, _) in enumerate(self._choices) if observation["version_id"] == card.version_id), 0
        )
        self._versions.setCurrentIndex(index)
        self._versions.blockSignals(False)
        self._versions.setVisible(len(self._choices) > 1)
        self._version.setVisible(len(self._choices) == 1)
        self._nsfw = bool(card.nsfw_label)
        self._session = object()
        self._position()
        self.show()
        self.raise_()
        self._close_button.setFocus()
        self._select(index)

    def _position(self) -> None:
        bounds = self._host.rect()
        origin = self._host.mapToGlobal(QPoint(0, 0))
        width = min(max(420, round(bounds.width() * 0.52)), max(1, bounds.width() - 16))
        self.setGeometry(origin.x() + bounds.width() - width - 8, origin.y() + 8, width, max(1, bounds.height() - 16))
        cover_side = min(192, max(112, round(width * 0.32)))
        self._cover.setFixedSize(cover_side, cover_side)
        self._update_cover()

    def set_cover(self, url: str, pixmap: QPixmap) -> None:
        """Accept only an already-running gallery thumbnail for the open card."""
        if self.isVisible() and url == self._cover_url:
            self._cover_pixmap = pixmap
            self._update_cover()

    def _update_cover(self) -> None:
        if self._cover_pixmap is not None and not self._cover_pixmap.isNull():
            self._cover.setPixmap(
                self._cover_pixmap.scaled(
                    self._cover.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                )
            )
        else:
            self._cover.clear()
            self._cover.setText("Cover not loaded" if self._cover_url else "No cover available")

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self._host and self.isVisible():
            if event.type() == QEvent.Type.Hide:
                self.close()
            elif event.type() in (QEvent.Type.Resize, QEvent.Type.Move):
                self._position()
        return False

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if not self.rect().contains(event.position().toPoint()):
            self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
            event.accept()
            self.close()
            return
        super().mousePressEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        # A dismissal click must not be replayed to a card, link or Download underneath.
        self.setAttribute(Qt.WidgetAttribute.WA_NoMouseReplay)
        self._session = None
        self._pending.clear()
        self._cache.clear()
        self._choices.clear()
        self._source_url = None
        self._cover_url = None
        self._cover_pixmap = None
        self._cover.clear()
        self._clear_sections()
        super().hideEvent(event)

    def _clear_sections(self) -> None:
        while self._sections.count():
            item = self._sections.takeAt(0)
            if widget := item.widget():
                widget.hide()
                widget.deleteLater()

    def _render(self, sections) -> None:
        self._clear_sections()
        for section in sections:
            self._sections.addWidget(section_widget(section, framed=True))
        if not sections:
            self._sections.addWidget(metadata_label("No additional metadata available.", "metadataCaption"))
        self._sections.addStretch(1)

    def _select(self, index: int) -> None:
        if not self.isVisible() or not 0 <= index < len(self._choices):
            return
        listing, option = self._choices[index]
        self._source_url = civitai_model_page_url(listing["model_id"], listing["version_id"], nsfw=self._nsfw)
        self._link.setVisible(bool(self._source_url))
        support = option.support_text if option else "No download option available"
        version = listing.get("version_name") or "Version"
        self._version.setText(version)
        family = listing.get("base_model_label")
        self._family.setText(family or "")
        self._family.setVisible(bool(family))
        self._support.setText(support)
        self._versions.setToolTip(option.version.file.name if option else "")
        self._scroll.verticalScrollBar().setValue(0)
        session = self._session
        if index in self._cache:
            self._render(self._cache[index])
            return
        self._clear_sections()
        self._sections.addWidget(metadata_label("Loading metadata…", "metadataCaption"))
        self._sections.addStretch(1)
        if index in self._pending:
            return

        async def work():
            metadata = {"providers": [listing]}
            if option is not None and self._state is not None:
                try:
                    metadata = await _local_metadata(self._state, option, listing)
                except OPTIONAL_FAILURES:
                    pass
            return await asyncio.to_thread(details_sections, metadata)

        def delivered(result, failure):
            if not self.isVisible() or self._session is not session:
                return
            self._pending.discard(index)
            sections = result if failure is None and result is not None else ()
            self._cache[index] = sections
            if self._versions.currentIndex() == index:
                self._render(sections)

        if not self._runner.closed:
            self._pending.add(index)
            self._runner.submit(work(), delivered)
        else:
            self._render(())

    def _open_source(self) -> None:
        if self._source_url:
            QDesktopServices.openUrl(QUrl(self._source_url))
