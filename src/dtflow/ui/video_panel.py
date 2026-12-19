"""Video mode of the Generate page: duration and one start image.

Changing a video checkpoint or base model never resets duration, output size, start image or sampling values.
The panel owns the controls; request validation and video execution stay in the existing core, backend and services layers.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import math
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QEvent, QFile, QIODevice, QObject, QSignalBlocker, Signal
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import QDoubleSpinBox, QLabel, QPushButton, QToolButton

from dtflow.core import video as rules
from dtflow.core.advanced import VIDEO_SHIFT_MAX, VIDEO_SHIFT_MIN, AdvancedSettings
from dtflow.core.models import ResolvedGenerationRequest
from dtflow.services import video_encode
from dtflow.diagnostics import measurement
from dtflow.logging_setup import perf_enabled
from dtflow.ui.file_dialogs import QFileDialog

log = logging.getLogger(__name__)

IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.webp *.tif *.tiff *.bmp)"
IMAGE_ONLY_REASON = "Not available for video: a video is one clip from text or one start image."


def _unverified(model: str) -> str:
    return f"{model} is not supported for video generation."


MAX_START_IMAGE_BYTES = 32 * 1024 * 1024
FORM = Path(__file__).parent / "forms" / "video_panel.ui"


THUMB_BOX = (1600, 1600)  # Bound the full-source crop preview.


@dataclass(frozen=True, slots=True)
class StartImageInfo:
    """What the controller keeps of the start image: its digest, dimensions and worker-prepared preview images."""

    digest: str
    width: int
    height: int
    preview: QImage
    thumbnail: QImage


def _read_start_image(path: Path, icon_size: tuple[int, int]) -> StartImageInfo:
    """Read, hash and prepare bounded display images away from the GUI thread."""
    from PIL import Image, ImageOps

    if path.stat().st_size > MAX_START_IMAGE_BYTES:
        raise ValueError("The start image is larger than 32 MiB.")
    with path.open("rb") as source:
        data = source.read(MAX_START_IMAGE_BYTES + 1)
    if not data or len(data) > MAX_START_IMAGE_BYTES:
        raise ValueError("The start image is empty or larger than 32 MiB.")
    # The request path (``video_wire.start_image_tensor``) decodes the same bytes without an EXIF turn, so the size
    # and the preview shown here are the ones that will be submitted.
    with Image.open(io.BytesIO(data)) as image:
        width, height = image.size
        image.draft("RGB", THUMB_BOX)
        preview = image.convert("RGB")
        preview.thumbnail(THUMB_BOX, Image.Resampling.LANCZOS)
        thumbnail = ImageOps.fit(preview, icon_size, Image.Resampling.LANCZOS)

        def qt_image(picture):
            # Detach from Python-owned bytes before crossing the worker boundary.
            rgba = picture.convert("RGBA")
            pixels = rgba.tobytes()
            return QImage(pixels, rgba.width, rgba.height, rgba.width * 4, QImage.Format.Format_RGBA8888).copy()

        # QImage is safe to prepare in a worker. Only the small icon becomes a QPixmap on Qt.
        return StartImageInfo(hashlib.sha256(data).hexdigest(), width, height, qt_image(preview), qt_image(thumbnail))


def _short_name(name: str, limit: int = 48) -> str:
    """A long file name cut in the middle, preserving the extension and keeping the card readable."""
    if len(name) <= limit:
        return name
    keep = limit - 1
    return name[: keep // 2] + "…" + name[len(name) - (keep - keep // 2) :]


def crop_note(source: tuple[int, int], target: tuple[int, int]) -> str:
    """How the start image is cover-fitted to the clip size (``ImageOps.fit`` in ``video_wire``): the part that does
    not fit the clip's shape is trimmed, nothing is stretched."""
    (sw, sh), (tw, th) = source, target
    size = f"{tw} × {th}"
    if abs(sw * th - sh * tw) * 100 <= sh * tw:  # within 1 % of the same shape
        return f"Fits {size} without cropping."
    return f"Cover-fitted to {size}: the {'sides are' if sw * th > sh * tw else 'top and bottom are'} trimmed."


LOCKED = ("inpaintModeButton", "controlnetModeButton", "scriptsModeButton", "imagesSpinBox")


class VideoPanel(QObject):
    state_changed = Signal()

    def __init__(self, page, state_dir: Path, runner, backend_source):
        super().__init__(page)
        self.page, self._state = page, Path(state_dir)
        self._runner, self._backend_source = runner, backend_source
        self.model = ""
        self._start: Path | None = None
        self._sha = ""
        self._start_info: StartImageInfo | None = None
        self._start_source: tuple | None = None
        self._choice_revision = 0
        self._loading = False
        self._generate_visible = False
        self._restore_pending = False
        self._preview_hovered: set[QObject] = set()
        self._preview_focused: set[QObject] = set()
        self._choice_problem = ""
        self._locked_tips: dict[str, str] = {}
        self._seen_video = False
        self._shift: float | None = None
        self._auto_shift: bool | None = None
        self.shift = page.videoShiftSpinBox
        self.auto_shift = page.videoAutoShiftCheck
        self.shift.setRange(VIDEO_SHIFT_MIN, VIDEO_SHIFT_MAX)
        self._shift_controls = (page.videoShiftLabel, self.shift, self.auto_shift)
        for widget in self._shift_controls:
            widget.hide()
        self.shift.valueChanged.connect(self._shift_changed)
        self.auto_shift.toggled.connect(self._auto_shift_changed)
        file = QFile(str(FORM))
        if not file.open(QIODevice.OpenModeFlag.ReadOnly):
            raise OSError("Video controls form could not be opened.")
        try:
            self.frame = QUiLoader().load(file, page)
        finally:
            file.close()
        if self.frame is None:
            raise RuntimeError("Video controls form could not be loaded.")
        self.seconds = self.frame.findChild(QDoubleSpinBox, "videoDurationSpinBox")
        self.summary = self.frame.findChild(QLabel, "videoDurationLabel")
        self.clear = self.frame.findChild(QToolButton, "videoClearStartButton")
        self.thumb = self.frame.findChild(QPushButton, "videoChooseStartButton")
        self._preview_targets = (
            self.thumb,
            self.clear,
            page.widthSpinBox,
            page.widthSpinBox.lineEdit(),
            page.heightSpinBox,
            page.heightSpinBox.lineEdit(),
        )
        for widget in self._preview_targets:
            widget.installEventFilter(self)
        self.problem = self.frame.findChild(QLabel, "videoProblemLabel")
        self.seconds.valueChanged.connect(self._sync)
        page.widthSpinBox.valueChanged.connect(self._sync)
        page.heightSpinBox.valueChanged.connect(self._sync)
        self.clear.clicked.connect(self._clear)
        self.thumb.clicked.connect(self._choose)
        page.generationWorkspaceLayout.insertWidget(3, self.frame)
        self.frame.hide()
        self._sync()

    # -- mode ------------------------------------------------------------------------------------------------------
    @property
    def active(self) -> bool:
        return rules.is_video_model(self.model)

    @property
    def frame_count(self) -> int:
        """The frame count for the entered duration: the one value shown beside it and sent in the request."""
        return rules.frames_for_duration(self.model, self.seconds.value())

    def model_changed(self, text: str, *, catalogue_update: bool = False) -> None:
        """Change the video mode, never the user's draft, including during catalogue refreshes."""
        was = self.active
        self.model = text.strip()
        now = self.active
        if now and not self._seen_video:
            self._seen_video = True
            family = rules.family_of(self.model)
            self.seconds.setValue(round(family.default_frames / family.fps, 2))
        if not now:
            self._hide_hover()
        self.frame.setVisible(now)
        for widget in self._shift_controls:
            widget.setVisible(now)
        self._sync_shift_controls()
        if now != was:
            self._lock(now)
        self._activate_saved_source()
        self._sync()

    def shift_settings(self, model: str) -> dict:
        """Snapshot both video controls, including inherited defaults, for a named preset."""
        profile = rules.video_profile(model)
        extras = dict(profile.extras) if profile is not None else {}
        return {
            "shift": self._shift if self._shift is not None else float(extras.get("shift", 1.0)),
            "resolution_dependent_shift": (
                self._auto_shift
                if self._auto_shift is not None
                else bool(extras.get("resolution_dependent_shift", True))
            ),
        }

    def _sync_shift_controls(self) -> None:
        if not self.active:
            return
        settings = self.shift_settings(self.model)
        with QSignalBlocker(self.shift), QSignalBlocker(self.auto_shift):
            self.shift.setValue(settings["shift"])
            self.auto_shift.setChecked(settings["resolution_dependent_shift"])

    def _shift_changed(self, value: float) -> None:
        self._shift = value

    def _auto_shift_changed(self, value: bool) -> None:
        self._auto_shift = value

    def set_generate_visible(self, visible: bool) -> None:
        """Track the actual workspace, not the hidden legacy Generate container."""
        self._generate_visible = visible
        if not visible:
            self._hide_hover()
        self._activate_saved_source()
        self._sync()

    def session_document(self) -> dict:
        """Credential-free video draft values in the existing per-provider last-session document."""
        return {
            "duration_seconds": self.seconds.value(),
            "shift": self._shift,
            "resolution_dependent_shift": self._auto_shift,
            "start_image": str(self._start) if self._start is not None else None,
            "start_image_sha256": self._sha or None,
        }

    def restore_shift(self, document: object) -> None:
        """Restore only the video Shift controls; absent values inherit checkpoint defaults."""
        settings = document if isinstance(document, dict) else {}
        shift = settings.get("shift")
        self._shift = (
            float(shift) if type(shift) in (float, int) and VIDEO_SHIFT_MIN <= shift <= VIDEO_SHIFT_MAX else None
        )
        auto = settings.get("resolution_dependent_shift")
        self._auto_shift = auto if type(auto) is bool else None
        self._sync_shift_controls()

    def restore(self, document: object) -> None:
        """Restore a saved video draft without resetting it for the current checkpoint."""
        self.restore_shift(document)
        if not isinstance(document, dict):
            return
        self._clear()
        duration = document.get("duration_seconds")
        if (
            type(duration) in (int, float)
            and math.isfinite(duration)
            and self.seconds.minimum() <= duration <= self.seconds.maximum()
        ):
            self.seconds.setValue(float(duration))
            self._seen_video = True
        path, digest = document.get("start_image"), document.get("start_image_sha256")
        if not (
            isinstance(path, str)
            and path
            and isinstance(digest, str)
            and len(digest) == 64
            and all(char in "0123456789abcdef" for char in digest)
        ):
            return
        self._start, self._sha, self._start_source = Path(path), digest, self._backend_source()
        self._restore_pending = True
        self._show_start()
        self._activate_saved_source()
        self._sync()

    def verify_saved_source(self) -> None:
        """An explicit queue capture may need the saved source while Generate is hidden."""
        self._activate_saved_source(requested=True)

    def _activate_saved_source(self, *, requested: bool = False) -> None:
        """Read once on Video activation or an explicit request to capture its settings."""
        if not (self._restore_pending and self.active and (self._generate_visible or requested)) or self._runner.closed:
            return
        chosen, digest = self._start, self._sha
        self._restore_pending = False
        self._choice_revision += 1
        token = self._choice_revision
        self._loading = True
        self._show_start()
        self._sync()

        def done(info, failure) -> None:
            if token != self._choice_revision or self._runner.closed:
                return
            self._loading = False
            if failure is not None:
                self._choice_problem = "Saved start image is missing or unreadable; choose it again."
            elif info.digest != digest:
                self._choice_problem = "Saved start image has changed; choose it again."
            else:
                self._start_info = info
            self._show_start()
            self._sync()

        size = self.thumb.iconSize()
        self._runner.submit(asyncio.to_thread(_read_start_image, chosen, (size.width(), size.height())), done)

    def _lock(self, locked: bool) -> None:
        page = self.page
        for name in LOCKED:
            widget = getattr(page, name)
            if locked:
                self._locked_tips.setdefault(name, widget.toolTip())
                widget.setEnabled(False)
                widget.setToolTip(IMAGE_ONLY_REASON)
            else:
                widget.setEnabled(True)
                widget.setToolTip(self._locked_tips.pop(name, ""))
        if locked:
            page.textToImageModeButton.setChecked(True)
            page.generateButton.setText("Generate video")
        else:
            page.generateButton.setText("Generate image")

    # -- values ----------------------------------------------------------------------------------------------------
    def _sync(self, *_args) -> None:
        if not self.active:
            return
        audio = rules.audio_rate(self.model)
        self.summary.setText(
            rules.effective_text(self.model, self.seconds.value()) + (" · with sound" if audio else " · no sound")
        )
        accepts = rules.accepts_start_image(self.model)
        self.thumb.setEnabled(accepts)
        self.thumb.setToolTip(
            (
                f"{_short_name(self._start.name)} · {self._start_info.width}×{self._start_info.height}\n"
                + crop_note(
                    (self._start_info.width, self._start_info.height),
                    (self.page.widthSpinBox.value(), self.page.heightSpinBox.value()),
                )
                + "\nThumbnail is cropped to fill its tile. Hover or focus this image, Width or Height "
                "to inspect the full source and output crop. Click to replace."
            )
            if self._start is not None and self._start_info is not None
            else "Click to choose the required start image."
            if rules.requires_start_image(self.model)
            else "Click to choose a start image; leave empty for text to video."
            if accepts
            else "This checkpoint does not support a start image in DTFlow."
        )
        self._sync_crop_preview()
        self.clear.setVisible(self._start is not None or self._loading)
        self.clear.setEnabled(self._start is not None or self._loading)
        problem = (
            (_unverified(self.model) if not rules.supported_video_model(self.model) else "")
            or self._incompatible_settings()
            or self._choice_problem
            or (
                "Connection changed; choose the start image again."
                if self._start is not None and self._start_source != self._backend_source()
                else ""
            )
            or video_encode.tools_problem()
            or rules.frame_problem(self.model, self.frame_count)
            or ""
        )
        self.problem.setText(problem)
        self.problem.setVisible(bool(problem))
        self.state_changed.emit()

    def _incompatible_settings(self) -> str:
        """Explain incompatible values rather than silently resetting the video draft."""
        low, high = rules.duration_limits(self.model)
        duration = self.seconds.value()
        if duration < low - 0.005 or duration > high + 0.005:
            return (
                f"This checkpoint supports {low:.2f}–{high:.2f} s; the {duration:.2f} s draft is preserved. "
                "Choose a compatible checkpoint or edit Duration."
            )
        if (
            rules.requires_start_image(self.model)
            and self._start is None
            and not self._loading
            and not self._restore_pending
        ):
            return "Choose a start image for this checkpoint."
        if self._start is not None and not rules.accepts_start_image(self.model):
            return "This checkpoint cannot use a start image. Your image is preserved; choose a compatible checkpoint."
        return ""

    def blocker(self) -> str:
        """Why a video cannot start now (empty when it can); checked before submit so no paid run is wasted."""
        if not self.active:
            return ""
        if not rules.supported_video_model(self.model):
            return _unverified(self.model)
        incompatible = self._incompatible_settings()
        if incompatible:
            return incompatible
        if self._restore_pending:
            return "Open Generate to check the saved start image, then retry."
        if self._loading:
            return "Checking the selected start image; try again when the check finishes."
        if self._choice_problem:
            return self._choice_problem
        if self._start is not None and self._start_source != self._backend_source():
            return "Connection changed; choose the start image again."
        return video_encode.tools_problem() or rules.frame_problem(self.model, self.frame_count) or ""

    def _choose(self) -> None:
        if not rules.accepts_start_image(self.model):
            return
        path = QFileDialog.getOpenFileName(self.page, "Choose start image", "", IMAGE_FILTER)[0]
        if not path:
            return
        self._clear()
        self._choice_revision += 1
        token, source = self._choice_revision, self._backend_source()
        chosen = Path(path)
        self._loading = True
        self._show_start()
        self._sync()

        def done(info, failure) -> None:
            if token != self._choice_revision or self._runner.closed:
                return
            self._loading = False
            if failure is not None:
                self._choice_problem = (
                    str(failure) if isinstance(failure, ValueError) else "The start image could not be read."
                )
                self._show_start()
            else:
                self._start, self._sha, self._start_source = chosen, info.digest, source
                self._start_info = info
                self._show_start()
            self._sync()

        size = self.thumb.iconSize()
        self._runner.submit(asyncio.to_thread(_read_start_image, chosen, (size.width(), size.height())), done)

    def _clear(self) -> None:
        self.page.resultPreviewLabel.clear_temporary_crop()
        self._choice_revision += 1
        self._start, self._sha, self._start_source, self._start_info = None, "", None, None
        self._loading = False
        self._restore_pending = False
        self._choice_problem = ""
        self._show_start()
        self.clear.setEnabled(False)
        self._sync()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """Inspect the crop while the source or output-size controls are hovered, focused or edited."""
        kind = event.type()
        if watched in self._preview_targets:
            if kind == QEvent.Type.Enter:
                self._preview_hovered.add(watched)
            elif kind == QEvent.Type.Leave:
                self._preview_hovered.discard(watched)
            elif kind == QEvent.Type.FocusIn:
                self._preview_focused.add(watched)
            elif kind == QEvent.Type.FocusOut:
                self._preview_focused.discard(watched)
            elif kind == QEvent.Type.Hide:
                self._preview_hovered.discard(watched)
                self._preview_focused.discard(watched)
            else:
                return super().eventFilter(watched, event)
            self._sync_crop_preview()
        return super().eventFilter(watched, event)

    def _sync_crop_preview(self) -> None:
        if self._generate_visible and self.active and (self._preview_hovered or self._preview_focused):
            self._show_hover()
        else:
            self.page.resultPreviewLabel.clear_temporary_crop()

    def _show_hover(self) -> None:
        """Show the cached source in the canvas; preserve its current result underneath."""
        if not self.active or self._start_info is None or self._start is None:
            self.page.resultPreviewLabel.clear_temporary_crop()
            return
        self.page.resultPreviewLabel.show_temporary_crop(
            self._start_info.preview,
            (self.page.widthSpinBox.value(), self.page.heightSpinBox.value()),
        )

    def _hide_hover(self) -> None:
        """Restore whatever output the central viewer currently holds."""
        self._preview_hovered.clear()
        self._preview_focused.clear()
        self.page.resultPreviewLabel.clear_temporary_crop()

    def _render_thumbnail(self) -> None:
        """Cover the photo button without letterboxing; the central viewer retains the full source/crop inspection."""
        info = self._start_info
        if info is None:
            return
        started = monotonic()
        self.thumb.setIcon(QIcon(QPixmap.fromImage(info.thumbnail)))
        if perf_enabled():
            measurement(log, "video.thumbnail_presentation", elapsed_ms=(monotonic() - started) * 1000)

    def _show_start(self) -> None:
        """Keep the selected source inspectable in its own row, including after generating."""
        info = self._start_info
        if self._start is None or info is None:
            self.thumb.setIcon(QIcon())
            self.thumb.setText(
                "Checking…" if self._loading else "Saved\nimage" if self._restore_pending else "Choose\nimage"
            )
            self._sync_crop_preview()
            return
        self.thumb.setText("")
        self._render_thumbnail()
        self._sync_crop_preview()

    def apply(self, request: ResolvedGenerationRequest) -> ResolvedGenerationRequest:
        """The resolved image request plus the video fields; the request model checks the frame rule and the image."""
        from dtflow.core.models import ValidationError

        if not rules.supported_video_model(self.model):
            raise ValidationError(self.blocker())
        if request.loras:
            raise ValidationError("LoRAs are not supported for video yet.")
        if self._restore_pending or self._loading:
            raise ValidationError("The start image is still being checked.")
        if self._choice_problem:
            raise ValidationError(self._choice_problem)
        if self._start is not None and self._start_source != self._backend_source():
            raise ValidationError("Connection changed; choose the start image again.")
        advanced = request.advanced
        if self._shift is not None or self._auto_shift is not None:
            advanced = replace(
                advanced or AdvancedSettings(),
                shift=self._shift,
                resolution_dependent_shift=self._auto_shift,
            )
        return replace(
            request,
            advanced=advanced,
            num_frames=self.frame_count,
            start_image=str(self._start) if self._start else None,
            start_image_sha256=self._sha or None,
            resolution_evidence=(
                *request.resolution_evidence,
                ("video.playback_fps", str(rules.playback_fps(self.model))),
            ),
        )
