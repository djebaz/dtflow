"""Generate page controller: widgets in, shared services out. Owns no resolver, backend or persistence rules.

Every service call runs on the shared ``AsyncRunner``; backend events cross to the GUI thread through a coalescing
``EventRelay``. Result wording comes from the shared presentation mapping and from durable evidence, never from a button
press: a local stop is reported as a local stop, and a possibly submitted attempt stays "outcome unknown".
"""

import asyncio
import itertools
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QSize, Qt, QTimer, QUrl, QSignalBlocker
from PySide6.QtGui import QDesktopServices, QGuiApplication, QIcon, QImage, QPixmap, QStandardItemModel, QStandardItem
from PySide6.QtWidgets import (
    QHBoxLayout,
    QListWidgetItem,
    QPushButton,
    QWidget,
)

from dtflow.ui.file_dialogs import QFileDialog
from dtflow import startup
from dtflow.core.compute_units import ComputeUnitEstimate, estimate_compute_units
from dtflow.core.model_profiles import has_own_profile, profile_for
from dtflow.core.pose import DEFAULT_POSE_FAMILY, supports_pose
from dtflow.core.models import (
    BackendEvent,
    CredentialProvider,
    Designation,
    InventorySnapshot,
    SEED_LIMIT,
    TimeoutPolicy,
    ValidationError,
    eligible_model_ids,
    listed_loras,
)
from dtflow.diagnostics import event as diagnostic_event
from dtflow.logging_setup import dev_enabled
from dtflow.services.catalogue import Catalogue, FAMILY_LABELS
from dtflow.services.catalogue_setup import family_picker_versions, lora_candidates, read_choices
from dtflow.services.checkpoint_metadata import resolve_checkpoint_metadata
from dtflow.services.connection import (
    Presentation,
    present_generation_failure,
    present_interruption,
    present_outcome,
)
from dtflow.services.image_preparation import prepare_edit_inputs
from dtflow.services.image_quality import assess_file
from dtflow.services.lora_naming import relabel_text
from dtflow.services.preflight import checkpoint_exact_version, checkpoint_picker_versions
from dtflow.services import lora_relink
from dtflow.services.body_pose import fit_control_map
from dtflow.services.presets import apply_preset, builtin_presets, load_presets, save_preset, update_preset_lora_names
from dtflow.services.session import (
    InventoryDisplayMemory,
    generate_image_once,
    generate_once,
    generate_pose_once,
    owner_probe_permit,
    pose_request,
    read_attempt,
    selection_for,
)
from dtflow.ui.activity import Activity
from dtflow.ui.activity_strip import activity_strip
from dtflow.ui.brand import tinted_icon
from dtflow.ui.empty_hint import EmptyListHint
from dtflow.ui.generation_presenter import (
    FAKE_MODEL,
    SAMPLERS,
    FormError,
    FormValues,
    build_request,
    field_for,
    describe_failure,
    describe_request,
    form_from_document,
    form_to_document,
    read_configuration,
    save_configuration,
    snap_dimension,
    values_from_request,
)
from dtflow.ui.generation_grid import GenerationGrid
from dtflow.ui.inline_feedback import InlineNotice, confirm_action, edit_text, feedback
from dtflow.ui.progress_model import SOLO_QUEUE, ItemProgress, ProgressModel, ProgressSnapshot, QueueTotals
from dtflow.core.advanced import check_first_pass, first_pass_size, unsupported_fields
from dtflow.ui.advanced_panel import FIELD_WIDGETS as ADVANCED_FIELD_WIDGETS, AdvancedPanel
from dtflow.ui.video_panel import VideoPanel
from dtflow.core import video as rules
from dtflow.core.video import VIDEO_TOTAL_TIMEOUT
from dtflow.services.video_artifacts import video_path_for
from dtflow.ui.controlnet_editor import ControlnetEditor, PoseJob
from dtflow.ui.inpaint_editor import EditJob, InpaintEditor
from dtflow.ui.lora_panel import LoraAssetPanel
from dtflow.ui.prompt_tags import style_prompt_tags
from dtflow.ui.submit_shortcut import SubmitShortcut
from dtflow.ui.runner import AsyncRunner, EventRelay
from dtflow.ui.performance import profile_slow_gui_callback


log = logging.getLogger(__name__)


def failure_fields(failure: BaseException) -> dict:
    """Stable failure identity plus an allowlisted summary of backend-projected API evidence."""
    fields = {"reason": type(failure).__name__}
    detail = getattr(failure, "failure", None)
    code, category = getattr(detail, "code", None), getattr(detail, "category", None)
    if code:
        fields["code"] = str(code)
        fields["category"] = str(getattr(category, "value", category))
        details = dict(getattr(detail, "diagnostics", ()))
        for key in (
            "transport",
            "operation",
            "http_status",
            "status",
            "server_message",
            "cause_code",
            "cause_category",
            "validation_reason",
            "asset",
            "interpretation_message",
        ):
            if key in details:
                fields[key] = details[key]
    return fields


PREVIEW_MIN_HEIGHT = 180
COMPUTE_UNITS_LIMIT = 40_000  # meter full and red from here up
COMPUTE_UNITS_METER_STEPS = 1000  # meter resolution; the bar's maximum
# (units, fill fraction) anchors of the meter scale; see compute_units_fill().
COMPUTE_UNITS_SCALE = ((100, 0.15), (3_000, 0.5), (COMPUTE_UNITS_LIMIT, 1.0))
CHECKPOINT_STEP_SETTLE_MS = 600  # LoRA pruning waits until previous/next stepping pauses
RESULT_PATH_ROLE = Qt.ItemDataRole.UserRole
DISPATCH_REASON = (
    "A queue is running in this window: Generate adds this request behind it as a one-item queue, "
    "which starts by itself when the running queue ends."
)
NO_MODEL_REASON = "Choose a model first: Generate needs a checkpoint."
SNAPSHOT_NOTE = "Running snapshot: later edits to the form apply only to the next request.\n\n"
METADATA_LIMIT = 256_000
WIRED_CONTROLS = (
    "textToImageModeButton",
    "inpaintModeButton",
    "controlnetModeButton",
    "scriptsModeButton",
    "promptEdit",
    "promptHintsButton",
    "negativePromptEdit",
    "seedEdit",
    "imagesSpinBox",
    "stepsSpinBox",
    "widthSpinBox",
    "heightSpinBox",
    "guidanceSpinBox",
    "samplerCombo",
    "videoShiftSpinBox",
    "videoAutoShiftCheck",
    "suggestionLabel",
    "applySuggestionButton",
    "generationDomainCombo",
    "baseModelCombo",
    "modelCombo",
    "includeCloudCheck",
    "includeNicheCheck",
    "unclassifiedModelsButton",
    "checkpointDetailsButton",
    "refreshInventoryButton",
    "generateButton",
    "configurationCombo",
    "loadConfigurationButton",
    "saveConfigurationButton",
    "loraList",
    "triggerPrefixCheck",
    "assetList",
    "simulationScenarioCombo",
    "simulationDelaySpinBox",
    "simulationPreviewsCheck",
)
SIMULATED_OUTCOMES = (
    ("Succeeds", "success"),
    ("Rejected before submission", "reject"),
    ("Connection lost (outcome unknown)", "lost"),
    ("Terminal error", "terminal_error"),
    ("Finishes with no image", "empty"),
)
FIELD_WIDGETS = (
    "promptEdit",
    "modelCombo",
    "seedEdit",
    "widthSpinBox",
    "heightSpinBox",
    "stepsSpinBox",
    "guidanceSpinBox",
    "samplerCombo",
    "loraList",
)


def compute_units_fill(units: int) -> float:
    """Map an estimate to a 0–1 meter fill on a non-linear, monotonic scale.

    Typical estimates sit in the low thousands, so a linear 0–40 000 bar left them almost empty. The scale is linear from
    0 to 100 (15 %), then logarithmic between anchors: 100 → 15 %, 3 000 → 50 %, 40 000 → 100 %. Anything at or above
    COMPUTE_UNITS_LIMIT is clamped full.
    """
    if units <= 0:
        return 0.0
    first_units, first_fill = COMPUTE_UNITS_SCALE[0]
    if units <= first_units:
        return first_fill * units / first_units
    for (low, low_fill), (high, high_fill) in itertools.pairwise(COMPUTE_UNITS_SCALE):
        if units <= high:
            return low_fill + (high_fill - low_fill) * math.log(units / low) / math.log(high / low)
    return 1.0


def compute_units_meter_value(units: int) -> int:
    """Meter position for an estimate; only COMPUTE_UNITS_LIMIT and above fill the bar."""
    if units >= COMPUTE_UNITS_LIMIT:
        return COMPUTE_UNITS_METER_STEPS
    return min(round(compute_units_fill(units) * COMPUTE_UNITS_METER_STEPS), COMPUTE_UNITS_METER_STEPS - 1)


def _choose_save(parent: QWidget, directory: Path) -> str:
    return QFileDialog.getSaveFileName(
        parent,
        "Save generation configuration",
        str(directory / "generation.json"),
        "JSON (*.json)",
        remember_as="generation_config",
    )[0]


def _choose_open(parent: QWidget, directory: Path) -> str:
    return QFileDialog.getOpenFileName(
        parent, "Load generation configuration", str(directory), "JSON (*.json)", remember_as="generation_config"
    )[0]


RAIL_LABELS = (
    "backendSummaryLabel",
    "generationDomainLabel",
    "baseModelLabel",
    "seedLabel",
    "imagesLabel",
    "stepsLabel",
    "widthLabel",
    "heightLabel",
    "guidanceLabel",
    "samplerLabel",
    "simulationScenarioLabel",
    "simulationDelayLabel",
)


_SOLO = (SOLO_QUEUE, "run")  # the model key of a Generate run that is not a queue


@dataclass(frozen=True, slots=True)
class ModeSelection:
    """What one Generate mode remembers apart from the others (#630): its form values without the shared prompts,
    the LoRA receipts bound to them, the configuration name and the catalogue filters above the checkpoint."""

    values: FormValues
    receipts: dict
    config: str | None
    catalogue: dict


class GenerationPage:
    def __init__(
        self,
        page: QWidget,
        *,
        runner: AsyncRunner,
        backend_source: Callable[[], tuple[str, str | None]],
        saved_source: Callable[[], CredentialProvider | None],
        state_dir: Path,
        active_credential: Callable[[], Awaitable[tuple[str, str | None] | None]] | None = None,
        activity: Activity | None = None,
        no_cache: bool = False,
        cache_changed: Callable[[], None] | None = None,
        retire_dispatch_inventory: Callable[[], Awaitable[None]] | None = None,
        ratings=None,
        choose_save: Callable[[QWidget, Path], str] = _choose_save,
        choose_open: Callable[[QWidget, Path], str] = _choose_open,
    ):
        self.page = page
        self._runner = runner
        self._backend = backend_source
        self._saved = saved_source
        self._active_credential = active_credential
        self._state = Path(state_dir)
        self._ratings = ratings
        self._rating_preview_path = None
        self._rating_preview_requested = None
        self._result_is_video = False
        self._activity = activity or Activity()
        self._no_cache = no_cache
        self._cache_changed = cache_changed or (lambda: None)
        self._retire_dispatch_inventory = retire_dispatch_inventory
        self._inventory_memory = InventoryDisplayMemory()
        self._inventory_source: tuple[str, str | None] | None = None
        self._inventory_revision = 0
        self._refresh_after_key_switch = False
        self._key_refresh_timer = QTimer(page)
        self._key_refresh_timer.setSingleShot(True)
        self._key_refresh_timer.setInterval(300)
        self._key_refresh_timer.timeout.connect(self._refresh_switched_key)
        self._cache_request = None
        self._inventory_how = ""
        self._inventory_notice = ""
        self._inventory_error = ""
        self._pending_family: str | None = None
        self._key_switch_checkpoint: str | None = None
        self._catalogue = Catalogue(self._state, deferred=True)
        self._catalogue_loaded = False
        self._catalogue_request = None
        self._catalogue_options = None
        self._catalogue_error = ""
        self._catalogue_next = None
        self._catalogue_reading = False
        self._inventory_snapshot: InventorySnapshot | None = None
        self._relink_pending = False  # imported LoRA names are being matched; Generate waits for the result
        self._relink_request = None
        self._relink_swaps: dict[str, str] = {}  # imported name -> prepared name, recorded on the next request
        self._updating_catalogue = False
        self._step_settle = QTimer(page)
        self._step_settle.setSingleShot(True)
        self._step_settle.setInterval(CHECKPOINT_STEP_SETTLE_MS)
        self._step_settle.timeout.connect(self._checkpoint_steps_settled)
        self._step_sampler = ""
        self._forms: dict[str, dict] = {}  # provider -> its remembered form fields (prompts are shared, not stored)
        self.increment_seed_preference = False
        # Controlnet keeps its own checkpoint and LoRAs (#630): the pose selection while another mode is shown, the
        # other modes' selection while Controlnet is shown. Each is a ModeSelection or None.
        # (values, receipts, preset name): everything but the prompts, so a preset loaded in one mode stays there.
        self._pose_slot: ModeSelection | None = None
        self._text_slot: ModeSelection | None = None
        self._provider: str | None = None
        self._previewed_seed: int | None = None
        # Set by the window: queue_behind(request, backend, endpoint, receipts, edit) adds a one-item up-next queue.
        self.queue_behind: Callable | None = None
        self.queue_images: Callable[[int], None] | None = None  # (#279) Images above 1: one queue row per picture
        # Set by the window: the Queues page runs a single image as a one-item queue (#558): run_generate(...),
        # retry_generate(queue_id, sink), stop_generate(). Generate is that run's sink: created/event/finished/refused.
        self.queue_run = None
        self._queued_run = False  # the run in progress is a queue Generate handed to the Queues page
        self._last_manual = False  # the last submission was a queued run, so Retry reruns its item in place
        self._manual_queue: str | None = None
        self._activity.listen(self._sync_activity)
        page.destroyed.connect(self._unlisten_activity)
        self._choose_save, self._choose_open = choose_save, choose_open
        self._configs = self._state / "configs"
        self._relay = EventRelay(self._event, page)
        self._future = None
        self._generating = False
        self._request = None
        self._stage_started = 0.0
        self._stage_seen: dict[str, float] = {}
        self._busy = False
        self._sync_generate()  # no model yet: Generate starts disabled, with the reason as its tooltip
        self._config_name: str | None = None
        self._reuse_source_identity: str | None = None
        self._metadata_path: Path | None = None
        self._saved_output_identities: dict[str, str] = {}
        self._submitted_backend: str | None = None
        self._submitted_endpoint: str | None = None  # the running request's snapshot, not the form's current value
        self._run_edit = False
        self._run_pose = False
        self._run_video = False
        self._solo = ProgressModel()  # a run that is not a queue: one record under _SOLO
        self._run_started = 0.0  # submission time of the run, until its first event creates the record
        self._stage_tick = QTimer(page)  # a queued click's page text keeps counting while the provider is silent
        self._stage_tick.setInterval(1000)
        self._stage_tick.timeout.connect(self._tick_stage)
        self._queued_stage = ""  # the last observed stage and sampler step of the queued click shown here
        self._queued_steps: tuple[int, int] | None = None
        self._queued_stage_since = 0.0
        self._video_tick = QTimer(page)
        self._video_tick.setInterval(1000)
        self._video_tick.timeout.connect(self._tick_video)
        self._runner.shutdown_started.connect(self._video_tick.stop)
        # The last submission exactly as sent (request, backend, endpoint, receipts, prefix, simulation, edit), for
        # Retry: it resends the recorded request with the same seed, never the form's current values (#240).
        self._last_submission: tuple | None = None
        self._empty_hints = (
            EmptyListHint(page.loraList, "No LoRAs selected\nAdd an adapter to this request."),
            EmptyListHint(page.assetList, "No local receipts\nPrepare a cloud asset to begin."),
            EmptyListHint(page.resultList, "No saved outputs yet"),
        )
        startup.mark("generate: initial controller state and hints")
        self.lora = LoraAssetPanel(
            page,
            runner=runner,
            backend_source=backend_source,
            saved_source=saved_source,
            state_dir=self._state,
            catalogue=self._catalogue,
            build_request=self._request_for_check,
            is_busy=lambda: self._busy,
            set_busy=self._set_busy,
        )
        startup.mark("generate: LoRA asset panel")
        for name in WIRED_CONTROLS:
            getattr(page, name).setEnabled(True)
        self._align_rail_labels()
        page.samplerCombo.addItems(sorted(SAMPLERS))
        for label, value in (("All", "all"), ("Image", "image"), ("Video", "video")):
            page.generationDomainCombo.addItem(label, value)
        page.generationDomainCombo.currentIndexChanged.connect(self._catalogue_filter_changed)
        page.baseModelCombo.currentIndexChanged.connect(self._catalogue_family_changed)
        page.applySuggestionButton.clicked.connect(self._apply_suggestion)
        page.stepsSpinBox.valueChanged.connect(self._update_suggestion)
        page.guidanceSpinBox.valueChanged.connect(self._update_suggestion)
        page.samplerCombo.currentTextChanged.connect(self._update_suggestion)
        page.includeCloudCheck.toggled.connect(self._catalogue_filter_changed)
        page.includeNicheCheck.toggled.connect(self._catalogue_filter_changed)
        page.modelCombo.currentTextChanged.connect(self._catalogue_checkpoint_changed)
        page.modelCombo.currentTextChanged.connect(self._update_compute_units)
        page.modelCombo.currentTextChanged.connect(lambda _text: self._sync_generate())
        for control in (page.widthSpinBox, page.heightSpinBox, page.stepsSpinBox, page.guidanceSpinBox):
            control.valueChanged.connect(self._update_compute_units)
        for control in (page.textToImageModeButton, page.inpaintModeButton):
            control.toggled.connect(self._update_compute_units)
        page.generationBackendCombo.currentTextChanged.connect(self._update_compute_units)
        lora_model = page.loraList.model()
        for signal in (lora_model.rowsInserted, lora_model.rowsRemoved, lora_model.modelReset):
            signal.connect(self._update_compute_units)
        page.loraList.itemChanged.connect(self._update_compute_units)
        page.unclassifiedModelsButton.clicked.connect(self._show_unclassified_models)
        page.checkpointDetailsButton.clicked.connect(self.show_checkpoint_details)
        page.previousCheckpointButton.clicked.connect(lambda: self._step_checkpoint(-1))
        page.nextCheckpointButton.clicked.connect(lambda: self._step_checkpoint(1))
        page.modelCombo.currentIndexChanged.connect(self._sync_checkpoint_steppers)
        page.modelCombo.model().rowsInserted.connect(self._sync_checkpoint_steppers)
        page.modelCombo.model().rowsRemoved.connect(self._sync_checkpoint_steppers)
        page.checkpointDetailsButton.setEnabled(bool(page.modelCombo.currentText().strip()))
        for label, scenario in SIMULATED_OUTCOMES:
            page.simulationScenarioCombo.addItem(label, scenario)
        page.generationBackendCombo.addItems(("fake", "local", "cloud"))
        page.generationBackendCombo.view().setRowHidden(page.generationBackendCombo.findText("fake"), True)
        page.generationBackendCombo.setToolTip("Chosen on the Connection page.")
        page.generateButton.clicked.connect(lambda _=False: self.generate())
        self.retryButton = self._add_retry_button(page)
        page.refreshInventoryButton.clicked.connect(self.refresh)
        page.saveConfigurationButton.clicked.connect(self.save)
        page.savePresetButton.setEnabled(True)
        page.savePresetButton.clicked.connect(self.save_preset)
        page.loadConfigurationButton.clicked.connect(self.load)
        page.configurationCombo.activated.connect(self._config_chosen)
        page.openOutputFolderButton.clicked.connect(self.open_output_folder)
        page.copyOutputPathButton.clicked.connect(self.copy_output_path)
        self.openFileButton = QPushButton("Open file", page)
        self.metadataButton = QPushButton("Metadata", page)
        self.openFileButton.clicked.connect(self.open_output_file)
        self.metadataButton.clicked.connect(self.show_metadata)
        for button in (
            self.openFileButton,
            page.openOutputFolderButton,
            self.metadataButton,
            page.copyOutputPathButton,
        ):
            page.resultPreviewLabel.add_file_button(button)
        self._set_result_actions(False)
        startup.mark("generate: control and signal wiring")
        page.modelCombo.custom_prompt = "Exact checkpoint identifier"
        page.modelCombo.setToolTip("Select a checkpoint. Search matches any part of its name.")
        page.promptEdit.setTabChangesFocus(True)
        self._prompt_tags = style_prompt_tags(page.promptEdit)
        self._submit_shortcut = SubmitShortcut(page.promptEdit, lambda: page.generateButton)
        icons = Path(__file__).parents[1] / "resources" / "images" / "gallery"
        self._expand_icon = QIcon(str(icons / "fullscreen.svg"))
        self._collapse_icon = QIcon(str(icons / "minimize.svg"))
        page.generateButton.setIcon(QIcon(str(icons / "sparkles.svg")))
        page.generateButton.setIconSize(QSize(16, 16))
        # Use artwork rather than a font glyph: hidden-page size hints run during the first window show.
        page.queueGenerateButton.setIcon(
            tinted_icon(icons.parent / "controls" / "chevron-down.svg", "color.onAccent", 16)
        )
        page.queueGenerateButton.setIconSize(QSize(16, 16))
        page.checkpointDetailsButton.setIcon(QIcon(str(icons / "info.svg")))
        page.checkpointDetailsButton.setIconSize(QSize(16, 16))
        page.previousCheckpointButton.setIcon(QIcon(str(icons / "chevron-left.svg")))
        page.nextCheckpointButton.setIcon(QIcon(str(icons / "chevron-right.svg")))
        self._sync_checkpoint_steppers()
        page.expandPromptButton.setIconSize(QSize(16, 16))
        self._set_prompt_expanded(page.expandPromptButton.isChecked())
        page.seedEdit.setToolTip(
            "0 picks a random seed for each submission; the seed used is recorded with the output."
        )
        page.seedEdit.textChanged.connect(self._sync_increment_seed)
        page.incrementSeedCheck.clicked.connect(self._remember_increment_seed)
        self._sync_increment_seed()
        for control in (page.expandPromptButton, page.detailsToggle):
            control.setEnabled(True)
        page.attemptDetails.hide()
        page.detailsToggle.toggled.connect(page.attemptDetails.setVisible)
        page.expandPromptButton.toggled.connect(self._set_prompt_expanded)
        page.resultPreviewLabel.enable_inspection()
        # A Generate batch (Images above 1, #560) shows one tile per item here instead of the single-result viewer.
        self.grid = GenerationGrid(runner, self._state, page.previewHost)
        page.previewHostLayout.addWidget(self.grid, 1)
        self._grid_hid: list = []  # the single-result viewers the grid replaced, shown again when it goes
        for button in (page.textToImageModeButton, page.inpaintModeButton, page.controlnetModeButton):
            button.toggled.connect(lambda *_: self.dismiss_grid())
        startup.mark("generate: widgets and preview setup")
        self.sync_backend()
        startup.mark("generate: backend sync")
        self._scan_configs()
        startup.mark("generate: config scan")
        self.inpaint = InpaintEditor(page, runner)
        startup.mark("generate: inpaint editor")
        self.inpaint.attach(self)
        startup.mark("generate: inpaint attachment")
        self.controlnet = ControlnetEditor(page, runner)
        self.controlnet.attach(self)
        startup.mark("generate: controlnet editor")
        page.controlnetModeButton.toggled.connect(self._pose_mode_toggled)
        self.video = VideoPanel(page, self._state, runner, self._backend)
        if self._ratings is not None:
            self.grid.ratingSelectionChanged.connect(self._sync_result_rating)
            page.resultList.currentItemChanged.connect(self._sync_result_rating)
            self.inpaint.canvas.viewChanged.connect(self._sync_result_rating)
            self.controlnet.canvas.viewChanged.connect(self._sync_result_rating)
            for button in (page.textToImageModeButton, page.inpaintModeButton, page.controlnetModeButton):
                button.toggled.connect(self._sync_result_rating)
        self.advanced = AdvancedPanel(page)
        self.advanced.changed.connect(self._update_compute_units)
        self.video.state_changed.connect(self._sync_generate)
        page.modelCombo.currentTextChanged.connect(self._video_model_changed)
        self._video_model_changed(page.modelCombo.currentText())
        for button in (page.textToImageModeButton, page.inpaintModeButton, page.controlnetModeButton):
            button.toggled.connect(self._sync_advanced_scope)
        self.video.state_changed.connect(self._sync_advanced_scope)
        page.modelCombo.currentTextChanged.connect(self._sync_advanced_scope)
        self._sync_advanced_scope()
        startup.mark("generate: video panel")
        page.textToImageModeButton.toggled.connect(self._sync_activity)
        page.inpaintModeButton.toggled.connect(self._sync_activity)
        self._update_compute_units()
        startup.mark("generate: final compute estimate")

    def _add_retry_button(self, page: QWidget) -> QPushButton:
        """Retry sits beside the result line and shows only after a failed or uncertain generation."""
        button = QPushButton("Retry", page)
        button.setObjectName("generationRetryButton")
        button.setToolTip("Run the last request again with the same settings and seed. A cloud run may use credits.")
        button.setAccessibleName("Retry the last generation")
        button.clicked.connect(lambda _=False: self.retry())
        button.hide()
        label = page.generationStatusLabel
        layout = label.parentWidget().layout()
        index = layout.indexOf(label)
        if index >= 0:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            layout.takeAt(index)
            row.addWidget(label, 1)
            row.addWidget(button, 0, Qt.AlignmentFlag.AlignTop)
            layout.insertLayout(index, row)
        return button

    def _offer_retry(self, offered: bool) -> None:
        self.retryButton.setVisible(offered and self._last_submission is not None)
        self.retryButton.setEnabled(not (self._busy or self._generating))

    def _set_prompt_expanded(self, expanded: bool) -> None:
        """Match prompt height, icon and accessible label to the toggle state."""
        page = self.page
        page.promptEdit.setFixedHeight(180 if expanded else 52)
        button = page.expandPromptButton
        button.setIcon(self._collapse_icon if expanded else self._expand_icon)
        label = "Collapse prompt" if expanded else "Expand prompt"
        button.setAccessibleName(label)
        button.setToolTip(label)

    # -- context ---------------------------------------------------------------------------------------------------
    def sync_backend(self) -> None:
        """Mirror the Connection page's backend; it is read-only here so there is one selector."""
        name, _ = self._backend()
        if not name:
            self.page.generationBackendCombo.setCurrentIndex(-1)
            self.page.simulationBox.setVisible(False)
            self._sync_generate()
            return
        self.page.generationBackendCombo.setCurrentText(name)
        self._sync_generate()  # the fake backend needs no model, the others do
        source = self._current_inventory_source()
        changed = source != self._inventory_source
        if changed:
            # Capture the leaving form BEFORE clearing availability/filter choices.
            if self._provider:
                self._forms[self._provider] = self._provider_form()
            shown = self._selection() if self._text_slot is not None else None  # the Controlnet settings on screen
            self._inventory_source = source
            self._inventory_revision += 1
            self._key_switch_checkpoint = None  # A backend/endpoint change ends the pending cloud-key choice.
            self._cache_request = None
            self._inventory_notice = self._inventory_error = ""
            self._clear_inventory()
            self._updating_catalogue = True
            try:
                if self._provider == name:
                    self._apply_provider_form(self._forms.get(name, {}))
                else:
                    self._switch_provider(name, remember=False)
            finally:
                self._updating_catalogue = False
            if shown is not None:  # clearing the lists emptied the Controlnet controls: put them back
                self._apply_selection(shown)
                self._pending_family = shown.catalogue.get("base_model")
            else:
                catalogue = self._forms.get(name, {}).get("catalogue", {})
                self._pending_family = catalogue.get("base_model") if isinstance(catalogue, dict) else None
        self.page.simulationBox.setVisible(name == "fake")
        self.page.includeCloudCheck.setVisible(name == "local")
        if name != "local" and self.page.includeCloudCheck.isChecked():
            self.page.includeCloudCheck.setChecked(False)
        self.page.modelCombo.setToolTip(
            f"Select {FAKE_MODEL} or use a custom identifier."
            if name == "fake"
            else "Select a checkpoint. Search matches any part of its name; custom identifiers remain available."
        )
        self.lora.sync_backend()
        if hasattr(self, "inpaint"):
            self.inpaint.refresh_capability()
        if changed:
            self._rebuild_catalogue(
                preferred_family=self._pending_family,
                preferred_checkpoint=self.page.modelCombo.currentText(),
                preserve_selection=True,
            )
            self.request_cached()

    def _current_inventory_source(self):
        name, endpoint = self._backend()
        return name, (endpoint.strip() if endpoint else None) if name == "local" else None

    def _clear_inventory(self):
        self._inventory_snapshot = None
        self._inventory_how = ""
        self._catalogue_request = None
        self._catalogue_error = ""
        self._catalogue_next = None
        self._catalogue = Catalogue(self._state, deferred=True)
        self._catalogue_loaded = False
        self.lora._catalogue = self._catalogue
        self.lora.set_inventory(None)
        self._updating_catalogue = True
        try:
            self._fill_models(())
            self.page.baseModelCombo.clear()
        finally:
            self._updating_catalogue = False
        self._filter_loras()
        self._write_inventory_stats()

    def _example_value_targets(self, label: str, value: str) -> tuple:
        """Map one explicit example value to existing draft controls without guessing provider aliases."""
        page = self.page
        if label == "Positive prompt":
            return ((page.promptEdit, value),)
        if label == "Negative prompt":
            if "\n" not in value and "\r" not in value and len(value) <= page.negativePromptEdit.maxLength():
                return ((page.negativePromptEdit, value),)
            return ()
        if label == "Sampler":
            matches = [item for item in SAMPLERS if item.casefold() == value.strip().casefold()]
            return ((page.samplerCombo, matches[0]),) if len(matches) == 1 else ()
        if label == "Seed":
            if re.fullmatch(r"[0-9]{1,10}", value.strip()) and 0 < int(value) <= SEED_LIMIT:
                return ((page.seedEdit, str(int(value))),)
            return ()
        if label == "Size":
            match = re.fullmatch(r"\s*([0-9]{1,5})\s*[xX×]\s*([0-9]{1,5})\s*", value)
            if match:
                width, height = map(int, match.groups())
                if snap_dimension(width) == width and snap_dimension(height) == height:
                    return ((page.widthSpinBox, width), (page.heightSpinBox, height))
            return ()
        controls = {
            "Steps": page.stepsSpinBox,
            "Guidance / CFG": page.guidanceSpinBox,
            "Width": page.widthSpinBox,
            "Height": page.heightSpinBox,
        }
        control = controls.get(label)
        if control is None:
            return ()
        try:
            number = float(value)
        except (ValueError, OverflowError):
            return ()
        if not math.isfinite(number) or not control.minimum() <= number <= control.maximum():
            return ()
        if label == "Guidance / CFG":
            if round(number, control.decimals()) != number:
                return ()
        else:
            if not number.is_integer():
                return ()
            number = int(number)
            if label in ("Width", "Height") and snap_dimension(number) != number:
                return ()
        return ((control, number),)

    def example_value_action(self, label: str, value: str) -> Callable[[], None] | None:
        """Offer a local draft edit only for an exactly representable example value."""
        if not self._example_value_targets(label, value):
            return None

        def apply() -> None:
            targets = self._example_value_targets(label, value)
            if not targets or not all(control.isEnabled() for control, _ in targets):
                return
            for control, selected in targets:
                if label == "Positive prompt":
                    control.selectAll()
                    control.insertPlainText(selected)
                elif label == "Negative prompt":
                    control.selectAll()
                    control.insert(selected)
                elif label == "Seed":
                    control.setText(selected)
                elif label == "Sampler":
                    if control.findText(selected) >= 0:
                        control.setCurrentText(selected)
                    else:
                        return
                else:
                    control.setValue(selected)
            self._status(Presentation("ok", "Example value applied", f"{label} updated in the Generate draft."))

        return apply

    def _values(self) -> FormValues:
        page = self.page
        return FormValues(
            page.promptEdit.toPlainText(),
            page.negativePromptEdit.text(),
            page.modelCombo.currentText(),
            page.seedEdit.text(),
            page.widthSpinBox.value(),
            page.heightSpinBox.value(),
            page.stepsSpinBox.value(),
            page.guidanceSpinBox.value(),
            page.samplerCombo.currentText(),
            self.lora.loras,
            self._advanced_values(),
        )

    def _draft_values(self) -> FormValues:
        """The form as remembered or saved: advanced choices kept even in a mode that does not send them."""
        values = self._current_draft()
        if self._text_slot is not None:  # Controlnet is shown: the remembered form is the other modes' settings
            values = replace(self._text_slot.values, prompt=values.prompt, negative_prompt=values.negative_prompt)
        return values

    def _current_draft(self) -> FormValues:
        values = self._values()
        advanced = getattr(self, "advanced", None)
        return replace(values, advanced=self._advanced_draft(advanced)) if advanced is not None else values

    def _advanced_draft(self, panel):
        try:
            return panel.settings()
        except ValidationError as exc:
            raise FormError(str(exc), field_for(str(exc))) from exc

    def _advanced_values(self):
        """The panel's values; an unusable combination is a form error on its widget, like any other bad field."""
        panel = getattr(self, "advanced", None)
        if panel is None:
            return None
        try:
            return panel.values()
        except FormError:
            raise
        except ValidationError as exc:
            raise FormError(str(exc), field_for(str(exc))) from exc

    def _apply(self, values: FormValues) -> None:
        page = self.page
        page.promptEdit.setPlainText(values.prompt)
        page.negativePromptEdit.setText(values.negative_prompt)
        page.modelCombo.setCurrentText(values.model)
        page.seedEdit.setText(values.seed)
        page.widthSpinBox.setValue(values.width)
        page.heightSpinBox.setValue(values.height)
        page.stepsSpinBox.setValue(values.steps)
        page.guidanceSpinBox.setValue(values.guidance)
        self._filter_samplers(keep=values.sampler)
        if (advanced := getattr(self, "advanced", None)) is not None:
            advanced.restore(values.advanced)

    def _sync_advanced_scope(self, *_args) -> None:
        """Tell the Advanced section which request this form would send: only the values that kind carries are sent."""
        page = self.page
        if self.video.active:
            scope = "video"
        elif page.controlnetModeButton.isChecked():
            scope = "pose"
        elif page.textToImageModeButton.isChecked() or page.inpaintModeButton.isChecked():
            scope = "image"
        else:
            scope = None  # Scripts and Workflows build their own requests
        self.advanced.set_scope(scope)

    def _filter_samplers(self, keep: str | None = None) -> None:
        """Offer every sampler in every mode; the selected model's profile only steers the choice.

        Image checkpoints retain their existing profile recommendation when it differs from the current choice.
        Video checkpoint and family browsing never changes the sampler. ``keep`` is an explicit value restored
        from a loaded configuration and is never replaced.
        """
        page = self.page
        combo = page.samplerCombo
        model = page.modelCombo.currentText()
        entry = self._catalogue.checkpoint(model, include_unavailable=True) if model else None
        profile = profile_for(model, entry.base_model if entry else None) if model and self._catalogue_loaded else None
        allowed = sorted(SAMPLERS)
        wanted = keep or combo.currentText()
        if (
            not keep
            and profile
            and not rules.is_video_model(model)
            and wanted not in [item.value for item in profile.samplers]
        ):
            wanted = profile.sampler.value
        if [combo.itemText(i) for i in range(combo.count())] != allowed:
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(allowed)
            combo.blockSignals(False)
        combo.setCurrentText(wanted if wanted in allowed else allowed[0])
        self._update_suggestion()

    DISTILLED_NAME = re.compile(r"schnell|turbo|lightning|hyper|lcm|distill", re.IGNORECASE)

    def _suggestion(self):
        """The dataset profile for the selected checkpoint, or ``None`` when there is nothing honest to suggest."""
        model = self.page.modelCombo.currentText()
        if not model or not self._catalogue_loaded:
            return None
        entry = self._catalogue.checkpoint(model, include_unavailable=True)
        return profile_for(model, entry.base_model if entry else None)

    def _update_suggestion(self, *_args) -> None:
        """Hint the suggested steps/guidance/sampler; never change the user's values."""
        page = self.page
        model = page.modelCombo.currentText()
        profile = self._suggestion()
        visible = profile is not None
        page.suggestionLabel.setVisible(visible)
        page.applySuggestionButton.setVisible(visible)
        if profile is None:
            return
        distilled = not has_own_profile(model) and bool(self.DISTILLED_NAME.search(model))
        basis = profile.name if has_own_profile(model) else f"{profile.name} family default"
        text = f"Suggested ({basis}): {profile.steps} steps · guidance {profile.guidance:g} · {profile.sampler.value}."
        if distilled:
            text += " The name suggests a distilled model, which usually needs fewer steps and low guidance; verify."
        elif not has_own_profile(model):
            text += " Merged checkpoints may differ."
        page.suggestionLabel.setText(text)

    def _apply_suggestion(self) -> None:
        profile = self._suggestion()
        if profile is None:
            return
        page = self.page
        page.stepsSpinBox.setValue(profile.steps)
        page.guidanceSpinBox.setValue(float(profile.guidance))
        if page.samplerCombo.findText(profile.sampler.value) >= 0:
            page.samplerCombo.setCurrentText(profile.sampler.value)
        self._update_suggestion()

    PROVIDER_FIELDS = ("model", "seed", "width", "height", "steps", "guidance", "sampler", "loras", "advanced")

    def _provider_form(self) -> dict:
        """The fields that belong to the provider in use: everything but the prompts, plus bound receipts."""
        document = form_to_document(self._draft_values())
        form = {name: document[name] for name in self.PROVIDER_FIELDS}
        form["receipts"] = self._text_slot.receipts if self._text_slot is not None else self.lora.receipts()
        video = getattr(self, "video", None)
        if video is not None:
            # Keep the video draft even if the user temporarily browses image checkpoints.
            form["video"] = video.session_document()
        form["catalogue"] = self._text_slot.catalogue if self._text_slot is not None else self._catalogue_state()
        return form

    def _catalogue_state(self) -> dict:
        """The browsing filters above the checkpoint: kind, base model (family), cloud and niche."""
        return {
            "domain": self.page.generationDomainCombo.currentData() or "all",
            "base_model": self.page.baseModelCombo.currentData() or self._pending_family,
            "include_cloud": self.page.includeCloudCheck.isChecked() if self._provider == "local" else False,
            "include_niche": self.page.includeNicheCheck.isChecked(),
        }

    def _apply_catalogue(self, catalogue: object, model: str) -> None:
        if not isinstance(catalogue, dict):
            return
        domain = catalogue.get("domain")
        index = self.page.generationDomainCombo.findData(domain if domain in ("all", "image", "video") else "all")
        self.page.generationDomainCombo.setCurrentIndex(max(index, 0))
        self.page.includeCloudCheck.setChecked(self._backend()[0] == "local" and catalogue.get("include_cloud") is True)
        self.page.includeNicheCheck.setChecked(catalogue.get("include_niche") is True)
        family = catalogue.get("base_model")
        if isinstance(family, str):
            self._pending_family = family
            self._rebuild_catalogue(
                preferred_family=family,
                preferred_checkpoint=model,
                restore_niche=True,
                preserve_selection=True,
            )

    def _apply_provider_form(self, document: object, *, restoring_session: bool = False) -> None:
        """Restore a provider without overwriting an in-progress video draft."""
        current = self._values()
        values = replace(form_from_document(document), prompt=current.prompt, negative_prompt=current.negative_prompt)
        video = getattr(self, "video", None)
        if not restoring_session and video is not None and (video.active or rules.is_video_model(values.model)):
            values = replace(values, width=current.width, height=current.height)
        receipts = document.get("receipts") if isinstance(document, dict) else None
        valid = (
            {k: v for k, v in receipts.items() if type(k) is str and type(v) is str}
            if isinstance(receipts, dict)
            else {}
        )
        catalogue = document.get("catalogue") if isinstance(document, dict) else None
        if self._text_slot is not None:
            # Controlnet is shown: the provider's remembered form is the other modes' settings, which wait in their
            # slot; the visible Controlnet settings stay as they are.
            self._text_slot = ModeSelection(
                values, valid, None, catalogue if isinstance(catalogue, dict) else self._text_slot.catalogue
            )
            return
        self._apply(values)
        if restoring_session and video is not None:
            video.restore(document.get("video") if isinstance(document, dict) else None)
        self.lora.set_loras(values.loras, receipts=valid)
        self._apply_catalogue(catalogue, values.model)

    def _switch_provider(self, name: str, *, remember: bool = True) -> None:
        """Remember the leaving provider's fields and restore the arriving one's (not shared between providers)."""
        if not name:
            return
        if self._provider is None:
            self._provider = name
        elif name != self._provider:
            if remember:
                self._forms[self._provider] = self._provider_form()
            self._provider = name
            self._apply_provider_form(self._forms.get(name, {}))
            diagnostic_event(
                log,
                "generation.provider_switched",
                level=logging.INFO,
                data={
                    "provider": name,
                    "remembered": name in self._forms,
                },
            )

    def _selection(self) -> ModeSelection:
        return ModeSelection(self._current_draft(), self.lora.receipts(), self._config_name, self._catalogue_state())

    def _apply_selection(self, selection: ModeSelection) -> None:
        current = self._values()
        self._apply(replace(selection.values, prompt=current.prompt, negative_prompt=current.negative_prompt))
        self.lora.set_loras(selection.values.loras, receipts=selection.receipts)
        self._apply_catalogue(selection.catalogue, selection.values.model)  # the base model follows the mode too
        self._config_name = selection.config

    def _end_mode_operations(self) -> None:
        """What belongs to the settings on screen ends with them: a pending LoRA name match, its recorded swaps, the
        previewed random seed and the lineage of a reused image must not carry into the other mode."""
        self._relink_request = None
        self._relink_pending = False
        self._relink_swaps = {}
        self._previewed_seed = None
        self._reuse_source_identity = None

    def _pose_mode_toggled(self, checked: bool) -> None:
        """Controlnet has its own checkpoint, LoRAs and settings, apart from Text to image and Inpaint (#630), so a
        preset loaded in one never lands in the other. Entering stores the current settings and shows the pose ones
        (the first time the same settings without LoRAs); leaving stores the pose ones and brings the others back."""
        if checked and self._text_slot is None:
            self._end_mode_operations()
            self._text_slot = self._selection()
            values, catalogue = self._text_slot.values, self._text_slot.catalogue
            # Controlnet works for the pose families only: it starts on the first of them, keeping the checkpoint only
            # if it already belongs to one.
            entry = self._catalogue.checkpoint(values.model, include_unavailable=True) if values.model else None
            if not supports_pose(values.model, entry.base_model if entry else None):
                values = replace(values, model="")
            if not values.model:
                catalogue = {**catalogue, "base_model": DEFAULT_POSE_FAMILY}
            if catalogue.get("domain") == "video":
                catalogue = {**catalogue, "domain": "image"}
            self._apply_selection(self._pose_slot or ModeSelection(replace(values, loras=()), {}, None, catalogue))
        elif not checked and self._text_slot is not None:
            self._end_mode_operations()
            self._pose_slot = self._selection()
            stashed, self._text_slot = self._text_slot, None
            self._apply_selection(stashed)

    def pose_selection_document(self) -> dict | None:
        """The Controlnet settings the next launch restores, whichever mode is shown."""
        selection = self._selection() if self._text_slot is not None else self._pose_slot
        if selection is None:
            return None
        document = form_to_document(selection.values)
        return {
            **{name: document[name] for name in self.PROVIDER_FIELDS},
            "receipts": dict(selection.receipts),
            "catalogue": dict(selection.catalogue),
        }

    def restore_pose_selection(self, document: object) -> None:
        """Restore the remembered Controlnet settings; anything unusable leaves Controlnet without its own yet."""
        self._pose_slot = None
        if not isinstance(document, dict) or self._text_slot is not None or not isinstance(document.get("model"), str):
            return
        receipts = document.get("receipts")
        valid = (
            {k: v for k, v in receipts.items() if type(k) is str and type(v) is str}
            if isinstance(receipts, dict)
            else {}
        )
        catalogue = document.get("catalogue")
        self._pose_slot = ModeSelection(
            form_from_document(document), valid, None, catalogue if isinstance(catalogue, dict) else {}
        )

    def form_document(self) -> dict:
        """The remembered form values (credential-free, unvalidated)."""
        return form_to_document(self._draft_values())

    def _sync_increment_seed(self, *_args) -> None:
        try:
            fixed = 0 < int(self.page.seedEdit.text()) <= SEED_LIMIT
        except ValueError:
            fixed = False
        self.page.incrementSeedCheck.setEnabled(fixed)

    def _remember_increment_seed(self, checked: bool) -> None:
        self.increment_seed_preference = checked

    def restore_increment_seed(self, value: object) -> None:
        self.increment_seed_preference = value is True
        self.page.incrementSeedCheck.setChecked(self.increment_seed_preference)

    def increment_seed_for_repeat(self) -> bool:
        return self.page.incrementSeedCheck.isChecked()

    def forms_document(self) -> dict:
        """Every provider's remembered fields, the one in use included."""
        forms = dict(self._forms)
        if self._provider is not None:
            forms[self._provider] = self._provider_form()
        return forms

    def restore(self, document: object, forms: object = None) -> None:
        """Apply a remembered form document and per-provider fields; bad fields fall back to defaults."""
        values = form_from_document(document)
        self._apply(values)
        self.lora.set_loras(values.loras)
        self._forms = {k: v for k, v in forms.items() if isinstance(v, dict)} if isinstance(forms, dict) else {}
        self._provider = self._backend()[0] or None
        if self._provider in self._forms:
            self._apply_provider_form(self._forms[self._provider], restoring_session=True)
        elif forms is None and self._provider is not None:
            self._forms[self._provider] = self._provider_form()  # a pre-per-provider file belongs to its provider

    def _snap_size(self) -> str | None:
        """Show the nearest multiple of 64 in the size boxes; returns a note when a value was adjusted."""
        page = self.page
        old = (page.widthSpinBox.value(), page.heightSpinBox.value())
        new = tuple(snap_dimension(value) for value in old)
        if new == old:
            return None
        page.widthSpinBox.setValue(new[0])
        page.heightSpinBox.setValue(new[1])
        diagnostic_event(
            log,
            "generation.size_adjusted",
            level=logging.INFO,
            data={
                "old_width_px": old[0],
                "old_height_px": old[1],
                "width_px": new[0],
                "height_px": new[1],
            },
        )
        return f"Size adjusted from {old[0]}x{old[1]} to {new[0]}x{new[1]} (multiples of 64)."

    def _allow_local_bridge_model(self, request):
        """Mark an unlisted checkpoint as an explicit Local -> DT+ bridge choice."""
        enabled = self._backend()[0] == "local" and self.page.includeCloudCheck.isChecked()
        return replace(request, allow_unlisted_model=enabled)

    def _request_for_check(self):
        """A request for LoRA preflight only: a blank prompt gets a placeholder because nothing is dispatched."""
        self._mark(None)
        name, _ = self._backend()
        try:
            values = self._values()
            request = build_request(replace(values, prompt=values.prompt or "preflight check"), backend=name)
            return self._allow_local_bridge_model(request)
        except FormError as exc:
            self._mark(exc.widget)
            self.lora._show(self.page.compatibilityStatusLabel, Presentation("error", "Cannot check", str(exc)))
            return None

    def _with_reuse_lineage(self, request):
        if not self._reuse_source_identity:
            return request
        return replace(
            request,
            resolution_evidence=(*request.resolution_evidence, ("source.output", self._reuse_source_identity)),
        )

    @staticmethod
    def _saved_request_values(document: dict) -> FormValues:
        return form_from_document(
            {
                "prompt": document.get("prompt", ""),
                "negative_prompt": document.get("negative_prompt", ""),
                "model": document.get("model_id", ""),
                "seed": str(document.get("seed", 0)),
                "width": document.get("width_px", 512),
                "height": document.get("height_px", 512),
                "steps": document.get("steps", 20),
                "guidance": float(document.get("guidance", 7.0)),
                "sampler": document.get("sampler_id", "euler_a"),
                "loras": document.get("loras", []),
                "advanced": document.get("advanced"),
            }
        )

    def reuse_saved_request(self, document: dict, source_identity: str, *, origin: str = "the selected output") -> bool:
        """Populate Generate from one recorded request without dispatching."""
        if document.get("pose_control") is not None:
            if problem := self.controlnet.restore_problem(document):
                self._status(Presentation("warning", "Cannot load Controlnet settings", problem))
                return False
        video_request = None
        if document.get("num_frames") is not None:
            from dtflow.core.request_records import request_from_record

            try:
                video_request = request_from_record(document)
            except ValidationError:
                self._status(
                    Presentation(
                        "error",
                        "Cannot load video settings",
                        "The recorded video request is invalid. Generate is unchanged.",
                    )
                )
                return False
        values = self._saved_request_values(document)
        # The recorded settings belong to the mode that made them (#630), whichever mode is shown now.
        if document.get("pose_control") is not None:
            self.page.controlnetModeButton.setChecked(True)
        elif self.controlnet.active:
            self.page.textToImageModeButton.setChecked(True)
        self._apply(values)
        self.lora.set_loras(values.loras, loaded=True)
        if video_request is not None:
            from dtflow.core.video import duration_seconds

            self.video.restore(
                {
                    "duration_seconds": duration_seconds(video_request.model_id, video_request.num_frames),
                    "start_image": video_request.start_image,
                    "start_image_sha256": video_request.start_image_sha256,
                    "shift": video_request.advanced.shift if video_request.advanced else None,
                    "resolution_dependent_shift": (
                        video_request.advanced.resolution_dependent_shift if video_request.advanced else None
                    ),
                }
            )
        self._reuse_source_identity = source_identity
        self._config_name = None
        if document.get("pose_control") is not None:
            self.controlnet.restore_record(document)  # the pose goes back into Controlnet mode, never dropped
        note = ""
        if document.get("advanced") and values.advanced is None:
            note = " The recorded advanced settings could not be read by this version, so they were not restored."
        elif values.advanced is not None and (
            unsent := unsupported_fields(values.advanced, self.advanced.scope_name or "image")
        ):
            note = f" Advanced {', '.join(unsent)} is shown but not sent in the current mode."
        self._status(
            Presentation(
                "warning" if note else "ok",
                "Saved settings loaded",
                f"Generate was populated from {origin}. Nothing was submitted; availability is revalidated on use."
                + note,
            )
        )
        return True

    def regenerate_saved_request(self, document: dict, source_identity: str) -> bool:
        """Validate recorded settings before replacing the form, then submit them as a fresh request."""
        if self._busy or self._generating or self._activity.dispatching:
            return False
        if document.get("pose_control") is not None:
            self._status(
                Presentation(
                    "warning",
                    "Cannot regenerate a pose image",
                    "Use settings restores the pose into Controlnet mode; press Generate there.",
                )
            )
            return False
        if self.controlnet.active:
            self.page.textToImageModeButton.setChecked(True)  # a plain request never carries the Controlnet pose
        values = self._saved_request_values(document)
        name, _ = self._backend()
        try:
            build_request(values, backend=name, random_seed=True)
        except FormError as exc:
            self._mark(exc.widget)
            self._status(Presentation("error", "Cannot regenerate", str(exc)))
            return False
        if not self.reuse_saved_request(document, source_identity):
            return False
        self.generate()
        return True

    # -- presentation ----------------------------------------------------------------------------------------------
    def _align_rail_labels(self) -> None:
        """Give every rail group the same label column and gap, so inputs and selects share one left edge."""
        labels = [getattr(self.page, name) for name in RAIL_LABELS]
        width = max(label.sizeHint().width() for label in labels)
        for label in labels:
            label.setMinimumWidth(width)
        for name in ("backendSummaryForm", "simulationForm"):
            getattr(self.page, name).setHorizontalSpacing(self.page.parametersGrid.horizontalSpacing())

    def _status(self, presentation: Presentation) -> None:
        label = self.page.generationStatusLabel
        label.setProperty("state", presentation.level)
        label.style().unpolish(label)
        label.style().polish(label)
        label.setText(f"{presentation.headline}. {presentation.detail}".strip())
        label.setToolTip("")

    def _mark(self, widget_name: str | None) -> None:
        for name in (*FIELD_WIDGETS, *ADVANCED_FIELD_WIDGETS):
            widget = getattr(self.page, name, None)
            if widget is None:
                continue
            widget.setProperty("invalid", name == widget_name)
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    def _set_busy(self, busy: bool) -> None:
        """A page service call (inventory refresh, LoRA check or reconcile) is in flight; these share one slot.

        A running generation never locks the form: its request is an immutable snapshot taken at Generate, so edits only
        shape the next request (issue #133).
        """
        if busy != self._busy:
            diagnostic_event(
                log,
                "generation.page_state",
                level=logging.DEBUG,
                data={
                    "busy": busy,
                },
            )
        self._busy = busy
        self.page.refreshInventoryButton.setEnabled(not busy)
        self.lora.set_enabled(not busy)
        self._sync_generate()
        if not busy and self._refresh_after_key_switch and not self._key_refresh_timer.isActive():
            self._key_refresh_timer.start(0)

    def _model_missing(self) -> bool:
        """No checkpoint chosen on a backend that needs one (the offline fake supplies its own)."""
        return self._backend()[0] != "fake" and not self.page.modelCombo.currentText().strip()

    def _sync_generate(self) -> None:
        """Only starting another run waits, for this generation or a page service call. While this window dispatches a
        queue, Generate stays available and queues the request behind it (``queue_behind``)."""
        dispatching = self._activity.dispatching
        button = self.page.generateButton
        blocked = self._busy or (self._generating and not self._queued_run)
        no_model = self._model_missing() or not self._backend()[0]
        button.setEnabled(not blocked and not no_model)
        if hasattr(self, "retryButton"):
            self.retryButton.setEnabled(not blocked)
        # The Queue dropdown stays open during a generation: its Add to queue waits behind it (#135).
        self.page.queueGenerateButton.setEnabled(not self._busy and not no_model)
        self.page.queueGenerateButton.setToolTip(NO_MODEL_REASON if no_model else "")
        video = getattr(self, "video", None)
        if video is not None and video.active:
            reason = video.blocker()
            button.setEnabled(not blocked and not no_model and not reason)
            button.setToolTip(reason)
            probe = video.model in rules.START_IMAGE_PROBES
            self.page.queueGenerateButton.setEnabled(not self._busy and not no_model and not reason and not probe)
            self.page.queueGenerateButton.setToolTip(
                reason
                or (
                    "This video checkpoint requires individual confirmation in Generate."
                    if probe
                    else "Queue this video: Repeat uses these settings; Plan uses the independent Queue draft. Start may use credits."
                )
            )
            return
        if hasattr(self, "inpaint"):
            self.inpaint.set_busy(blocked)  # Inpaint keeps its editor open and only gates Edit image
        if hasattr(self, "controlnet"):
            self.controlnet.set_busy(blocked)  # Controlnet follows its own reason line for Generate and Queue
            if self.controlnet.active:
                return
        if no_model:
            button.setToolTip(NO_MODEL_REASON)
        elif dispatching:
            button.setToolTip(DISPATCH_REASON)
        elif button.toolTip() in (DISPATCH_REASON, NO_MODEL_REASON):
            button.setToolTip("")

    def _video_model_changed(self, text: str) -> None:
        # Inventory rebuilds briefly clear and reselect checkpoints; this is not an explicit model change.
        self.video.model_changed(text, catalogue_update=self._updating_catalogue)
        self._sync_generate()

    def _unlisten_activity(self) -> None:
        """Detach before Qt destroys the page and its generation controls."""
        self._activity.unlisten(self._sync_activity)

    def _sync_activity(self) -> None:
        """A queue dispatch holds the state lock, so Generate queues behind it; every input stays editable."""
        self._sync_generate()

    def queue_created(self) -> None:
        self._previewed_seed = None

    def plan_choices(self) -> dict:
        """What the Queues composer offers: the listed checkpoints, every sampler, the current size and the LoRAs."""
        page = self.page
        return {
            "models": [page.modelCombo.itemText(index) for index in range(page.modelCombo.count())],
            "samplers": list(SAMPLERS),  # every sampler: a plan may cross several models
            "size": f"{page.widthSpinBox.value()}x{page.heightSpinBox.value()}",
            "prompt": page.promptEdit.toPlainText(),  # the template of a prompt variation
            "loras": dict(self.lora.all_choices()),  # identifier -> catalogue weight; unfiltered, models may differ
            "lora_families": self.lora.family_labels(),  # display only; raw identifiers remain unchanged
            "lora_added_dates": self.lora.added_dates(),
            "receipts": self.lora.confirmed_receipts(),  # bound for LoRA sets that name a custom cloud LoRA
            "model": page.modelCombo.currentText().strip(),
            "family_versions": self._chosen_family_versions()
            if not page.modelCombo.currentText().strip()
            else frozenset(),
            # Exact families (None = unknown) so Queues and Workflows can filter their LoRA pickers like Generate.
            "model_versions": {
                page.modelCombo.itemText(index): checkpoint_picker_versions(
                    page.modelCombo.itemText(index), self._inventory_snapshot
                )
                for index in range(page.modelCombo.count())
            },
            "lora_versions": {name: self.lora._candidate_family(name) for name, _ in self.lora.all_choices()},
        }

    def plan_models(self) -> dict:
        """Every model the in-memory inventory knows, whatever family or filter Generate shows, with picker versions.

        Generate's drop-down holds one browsing family; a Queues plan may cross several. Without an inventory yet
        the drop-down's own entries are all there is. Never blocks or contacts a provider.
        """
        snapshot = self._inventory_snapshot
        combo = self.page.modelCombo
        listed = [combo.itemText(index) for index in range(combo.count())]
        known = list(eligible_model_ids(snapshot)) if snapshot is not None else []
        models = sorted(dict.fromkeys([*known, *listed]), key=str.casefold)
        return {
            "models": models,
            "model_versions": {model: checkpoint_picker_versions(model, snapshot) for model in models},
        }

    def queue_edit_job(self):
        """The independent queue draft's Inpaint or pose input, never a mutable Generate reference."""
        if self.inpaint.active:
            return self.inpaint.queue_job()
        return self.controlnet.job() if self.controlnet.active else None

    def request_for_queue(self, *, preview: bool = False):
        """The validated request, backend and bound receipts for a new queue; raises ``FormError`` after marking.

        A random seed (form seed 0) is drawn once and kept until a queue is created (``queue_created``) or a seed is
        chosen, so repeated previews and the creation use the seeds the dry-run table shows, even after a rejection.
        """
        if self._relink_pending:
            raise FormError("Imported LoRA names are still being matched. Try again.", None)
        if self.video.active:
            if reason := self.video.blocker():
                raise FormError(reason, None)
        if self.inpaint.active and self.inpaint.queue_job() is None:
            raise FormError("Choose a source image and paint or select the area to change first.", None)
        if self.controlnet.active and self.controlnet.job() is None:
            raise FormError(self.controlnet.blocker() or "Choose a valid pose map and control first.", None)
        self._mark(None)
        self._snap_size()
        name, endpoint = self._backend()
        try:
            request = build_request(self._values(), backend=name, config_name=self._config_name, random_seed=True)
            request = self._with_reuse_lineage(self._allow_local_bridge_model(request))
            request = self._with_relink_evidence(request)
            if self.video.active:
                request = self.video.apply(request)
        except FormError as exc:
            self._mark(exc.widget)
            raise
        resolved = any(key == "seed.resolved" for key, _ in request.resolution_evidence)
        if not resolved:
            self._previewed_seed = None  # a chosen seed ends the random one
        elif self._previewed_seed is None:
            self._previewed_seed = request.seed
        else:
            request = replace(request, seed=self._previewed_seed)
        if not preview:
            self._reuse_source_identity = None
        return request, name, endpoint, self.lora.receipt_ids()

    def _present_progress(self, stage: str, completed: int | None = None, total: int | None = None) -> None:
        """Present one observed stage of this click. A queued click is worded in this page's status line; a run that is
        not a queue feeds the shared progress model (see ``_observe``), which the Activity Bar reads."""
        if not self._generating:
            return
        reported = type(completed) is int and type(total) is int and total > 0 and 0 <= completed <= total
        if self._queued_run:
            if reported:
                self._queued_steps = (completed, total)
            self._queued_stage, self._queued_stage_since = stage, time.monotonic()  # every report restarts the count
            self._show_queued_stage()

    def _show_queued_stage(self) -> None:
        """The shown click's last observed stage and step, with how long that stage has been the latest news."""
        if self._run_video:
            self._show_video_stage()
            return
        detail = self._queued_stage
        if self._queued_steps is not None:
            detail += f" · step {self._queued_steps[0]}/{self._queued_steps[1]}"
        waited = int(time.monotonic() - self._queued_stage_since)
        if waited >= 3:
            detail += f" · {waited} s since the last update"
        self._status(Presentation("warning", "Generating", detail))

    def _tick_stage(self) -> None:
        if self._runner.closed or not (self._generating and self._queued_run):
            self._stage_tick.stop()
            return
        self._show_queued_stage()

    def _show_image(self, encoded: bytes, designation: str, backend_id: str | None = None) -> bool:
        pixmap = QPixmap()
        if not pixmap.loadFromData(encoded):
            return False
        label = self.page.resultPreviewLabel
        label.setPixmap(pixmap)
        label.set_designation(
            designation, fixture=(backend_id or self._submitted_backend or self._backend()[0]) == "fake"
        )
        return True

    # -- the multi-result grid (#560) ------------------------------------------------------------------------------
    def show_grid(self, queue_id: str, items: list) -> None:
        """A Generate batch started: its tiles replace the single-result viewer until another Generate run starts."""
        host = self.page.previewHostLayout
        if not self._grid_hid:
            self._grid_hid = [
                widget
                for index in range(host.count())
                if (widget := host.itemAt(index).widget()) is not None
                and widget is not self.grid
                and not widget.isHidden()
            ]
            for widget in self._grid_hid:
                widget.hide()
        self.grid.begin(queue_id, items)
        self.grid.show()
        self._sync_result_rating()

    def dismiss_grid(self) -> None:
        """Another Generate run, or another mode, takes the output panel back: the grid goes, the batch runs on."""
        self.grid_dismissed()  # also when no grid shows yet: a batch whose queue is still being created must not appear
        if self.grid.queue_id is None and not self._grid_hid:
            return
        self.grid.hide()
        self.grid.end()
        for widget in self._grid_hid:
            widget.show()
        self._grid_hid = []
        self._sync_result_rating()

    def grid_dismissed(self) -> None:
        """Replaced by the window to tell the Queues page to stop feeding the grid."""

    # -- generation ------------------------------------------------------------------------------------------------
    def edit_saved_image(self, path: str) -> bool:
        """Images handoff: open a saved output as the Inpaint source; nothing is submitted, so a running generation or
        queue keeps its own snapshot and is never affected."""
        self.inpaint.edit_saved_image(path)
        return True

    def generate(self, edit: EditJob | None = None) -> bool:
        """Start one single run; returns whether it started. Refused while another run or service call is active."""
        button = self.page.generateButton
        if edit is None and button.property("confirmationPending") and feedback(self.page).commit(button):
            return self._generating
        if self.inpaint.active and edit is None:
            self.inpaint.generate()
            return False
        if self._busy or (self._generating and not self._queued_run):
            return False  # an earlier queued click may still wait or run: each click is its own queue (#558)
        if self._relink_pending:
            self._status(
                Presentation(
                    "warning", "Checking LoRA names", "Imported LoRA names are still being matched. Try again."
                )
            )
            return False
        if edit is None and self.controlnet.active:
            edit = self.controlnet.job()
            if edit is None:
                self._status(
                    Presentation("warning", "Controlnet is not ready", self.controlnet.blocker() or "Nothing to send.")
                )
                return False
        if self.video.active and self.queue_run is None:
            if self._activity.dispatching:
                self._status(
                    Presentation(
                        "warning",
                        "A queue is running",
                        "Generate runs one video directly. Use Queue to add this video behind the running queue.",
                    )
                )
                return False
        images = 1 if self.video.active else self.page.imagesSpinBox.value()
        if (edit is None or isinstance(edit, PoseJob)) and images > 1 and self.queue_images is not None:
            # One total: every picture is its own single-image queue item (Repeat expansion), so it has a row,
            # thumbnail, seed, status and Retry in Queues. The queue's creation validates the form.
            self.queue_images(images)
            return False
        queued = self.queue_run is not None  # every mode: one manual-priority queue per click (#558, #559)
        if self._activity.dispatching and not queued:
            self._queue_behind(edit)
            return False
        self._mark(None)
        note = self._snap_size()
        name, endpoint = self._backend()
        try:
            request = build_request(self._values(), backend=name, config_name=self._config_name, random_seed=True)
            request = self._with_reuse_lineage(self._allow_local_bridge_model(request))
            request = self._with_relink_evidence(request)
            if self.video.active:
                request = self.video.apply(request)
        except (FormError, ValidationError) as exc:
            exc = exc if isinstance(exc, FormError) else FormError(str(exc), None)
            self._mark(exc.widget)
            diagnostic_event(
                log,
                "generation.rejected",
                level=logging.INFO,
                data={
                    "backend": name,
                    "field": exc.widget or "-",
                },
            )
            diagnostic_event(
                log,
                "generation.validation_failed",
                level=logging.DEBUG,
                data={
                    "reason": type(exc).__name__,
                },
            )
            self._status(Presentation("error", "Invalid request", str(exc)))
            return False
        if edit is not None and request.batch_size * request.batch_count != 1:
            self._status(Presentation("error", "Invalid request", "Edit image and Controlnet run one image at a time."))
            return False
        if request.model_id in rules.START_IMAGE_PROBES:
            return self._confirm_video_probe(request, name, endpoint, note)
        self._reuse_source_identity = None
        self._submit(
            request,
            name,
            endpoint,
            self.lora.receipt_ids(),
            self.page.triggerPrefixCheck.isChecked(),
            self.simulation(),
            edit,
            note,
            manual=queued,
        )
        return True

    def _confirm_video_probe(self, request, name, endpoint, note) -> bool:
        if name != "cloud" or self._activity.dispatching or self._generating:
            self._status(
                Presentation("warning", "Video probe not started", "Use DT+ Cloud when no generation is running.")
            )
            return False
        prefix, simulation = self.page.triggerPrefixCheck.isChecked(), self.simulation()

        def run():
            if self._busy or self._generating or self._activity.dispatching or self._backend() != (name, endpoint):
                self._status(
                    Presentation("warning", "Video probe not started", "Connection or activity changed. Try again.")
                )
                return
            self._reuse_source_identity = None
            self._submit(request, name, endpoint, (), prefix, simulation, None, note, video_probe=True)

        confirm_action(
            self.page,
            self.page.generateButton,
            "Try this video checkpoint on DT+?",
            f"Send one start image to DT+ with {request.model_id}. This unverified run may use credits.",
            run,
        )
        return False

    def _video_item(self) -> ItemProgress | None:
        """The running video's record: the queue's shared one for a queued click, else this page's own."""
        if self._queued_run:
            return self._activity.progress.for_request(self._request.request_id) if self._request else None
        return self._solo.get(*_SOLO)

    def _video_observe(self, event: BackendEvent) -> bool:
        """True when this event is one a video run presents. A queued click's record is fed by the Queues page."""
        if self._queued_run:
            item = self._video_item()
            return item is not None and item.last_sequence == event.sequence and item.presented
        item = self._solo.observe(*_SOLO, event, mode="video")
        return item is not None and item.presented

    def solo_progress(self) -> tuple[ProgressSnapshot, str, str] | None:
        """The Activity Bar's view of this click: (snapshot, ETA, Stop target), or None.

        A run that is not a queue is one item under its own pseudo-queue. A queued click has no record here yet (the
        Queues page owns it once it publishes), so only its preparing moment is shown from this page."""
        if not self._generating:
            return None
        totals = QueueTotals(SOLO_QUEUE, 0, 1, running=1)
        snapshot = self._solo.snapshot([totals]) if not self._queued_run else ProgressModel().snapshot([totals])
        return snapshot, "", ""

    def _tick_video(self) -> None:
        """Keep the elapsed time moving while DT+ is silent."""
        if not self._runner.closed and self._generating and self._run_video:
            if self._queued_run:
                self._show_video_stage()
            else:
                self._activity.refresh()
        else:
            self._video_tick.stop()

    def _show_video_stage(self) -> None:
        """A queued video's phase and elapsed time in this page's status line (the header bar shows the queue)."""
        progress = self._video_item()
        if progress is None:  # the queue has not reported yet: count from the click
            text, origin = "Preparing", self._run_started
        else:
            text, origin = progress.text, progress.sent_at if progress.sent_at is not None else progress.started
        detail = f"{text} · {int(max(0.0, time.monotonic() - origin))} s"
        self._status(Presentation("warning", "Generating", detail))

    def retry(self) -> bool:
        """Retry: resend the last request as recorded (same settings, same seed, same provider) under a new identity.

        The form is not read, so edits made since do not leak in. The earlier attempt stays recorded as it ended (an
        unknown outcome stays unknown); this is a new, possibly billable attempt and runs only on this click.
        """
        if self._last_submission is None or self._busy or self._generating:
            return False
        request, name, endpoint, asset_ids, prefix, simulation, edit = self._last_submission
        retried = replace(
            request,
            request_id=uuid4().hex,
            resolution_evidence=(
                *(pair for pair in request.resolution_evidence if pair[0] != "retry.of_request"),
                ("retry.of_request", request.request_id),
            ),
        )
        if retried.model_id in rules.START_IMAGE_PROBES:
            return self._confirm_video_probe(retried, name, endpoint, None)
        diagnostic_event(log, "generation.retry", level=logging.INFO, data={"backend": name})
        if self._last_manual and self.queue_run is not None:
            # A queued click reruns its own queue item in place: same settings, seed and staged inputs, a new attempt.
            self._submit(
                retried, name, endpoint, asset_ids, prefix, simulation, edit, None, manual=self._manual_queue or True
            )
            return True
        if self._activity.dispatching:
            if retried.num_frames is not None:
                self._status(
                    Presentation(
                        "warning",
                        "Retry not started",
                        "Generate's Retry waits until the queue stops. Use Queue for a separate queued video.",
                    )
                )
                return False
            if self.queue_behind is None:
                self._status(Presentation("error", "Retry not started", "Queue submission is unavailable."))
                return False
            self._status(Presentation("ok", "Retry queued behind the running queue", "The Queues page reports it."))
            self.queue_behind(retried, name, endpoint, asset_ids, edit)
            self._offer_retry(False)
            return False
        self._submit(retried, name, endpoint, asset_ids, prefix, simulation, edit, None)
        return True

    def _submit(
        self, request, name, endpoint, asset_ids, prefix, simulation, edit, note, manual=False, *, video_probe=False
    ) -> None:
        """Send one validated request snapshot; Generate and Retry both end here.

        ``manual`` hands a single image to the Queues page (#558): True creates its one-item queue, a queue id reruns
        that queue's item in place."""
        self.lora.dismiss_storage()
        self._submitted_backend, self._submitted_endpoint = name, endpoint
        self._request = request
        self._run_edit = isinstance(edit, EditJob)
        self._run_pose = isinstance(edit, PoseJob)
        self._run_video = request.num_frames is not None
        self._run_started = time.monotonic()
        if not manual:
            self._solo.begin(*_SOLO, request.request_id, "video" if self._run_video else "image")
        if self._run_video:
            self._video_tick.start()
        self._last_submission = (request, name, endpoint, tuple(asset_ids), prefix, simulation, edit)
        self._last_manual, self._queued_run = bool(manual), bool(manual)
        if not manual:
            self._manual_queue = None
        self._offer_retry(False)
        diagnostic_event(
            log,
            "generation.submitted",
            level=logging.INFO,
            data={
                "backend": name,
                "operation": "inpaint"
                if self._run_edit
                else "pose"
                if self._run_pose
                else "video"
                if self._run_video
                else "txt2img",
            },
        )
        diagnostic_event(
            log,
            "generation.request_validated",
            level=logging.DEBUG,
            data={
                "model_id": request.model_id,
                "width_px": request.width_px,
                "height_px": request.height_px,
                "steps": request.steps,
                "sampler_id": request.sampler_id.value,
                "seed": request.seed,
                "lora_count": len(request.loras),
            },
        )
        self.page.effectiveRequestBrowser.setPlainText(SNAPSHOT_NOTE + describe_request(request, name, endpoint))
        self.page.resultList.clear()
        self._set_result_actions(False)
        self.page.attemptIdentityLabel.setText("No durable attempt yet.")
        self.page.attemptIdentityLabel.setToolTip("")
        self.dismiss_grid()
        self.page.resultPreviewLabel.clear()
        self.page.resultPreviewLabel.setProperty("designation", "")
        self.page.previewHost.setMinimumHeight(PREVIEW_MIN_HEIGHT)
        self._status(Presentation("warning", "Generating", f"Waiting on the selected provider. {note or ''}".strip()))
        self._stage_started = time.monotonic()
        self._stage_seen = {}
        self._generating = True
        if manual:
            # In this page a queued click is presented by its status line; the global bar starts as "Generation" and
            # becomes the shared queue progress once the queue run publishes its state.
            self._queued_stage, self._queued_steps = "Preparing generation", None
            self._queued_stage_since = time.monotonic()
            self._stage_tick.start()
        self._activity.set(generating=True)
        self._sync_generate()
        if manual:
            if isinstance(manual, str):
                self.queue_run.retry_generate(manual, self)
            else:
                self._manual_queue = None
                self.queue_run.run_generate(request, name, endpoint, tuple(asset_ids), self, edit)
            return
        run = (
            self._generate_video
            if self._run_video
            else self._generate_pose
            if self._run_pose
            else self._generate_edit
            if edit is not None
            else self._generate
        )
        extra = (video_probe,) if self._run_video else (edit,) if edit is not None else ()
        self._future = self._runner.submit(
            run(name, endpoint, request, self._saved(), asset_ids, prefix, simulation, *extra),
            self._generated,
        )

    def _queue_behind(self, edit: EditJob | None) -> None:
        """The window's queue dispatch owns the state lock: hand the request to the Queues page as a one-item queue
        that waits up next and starts by itself after the running queue (issue #125). Nothing is dispatched here."""
        if self.queue_behind is None:
            return
        try:
            request, name, endpoint, asset_ids = self.request_for_queue()
        except FormError as exc:
            self._status(Presentation("error", "Invalid request", str(exc)))
            return
        self._status(Presentation("ok", "Queuing behind the running queue", "The Queues page reports the outcome."))
        self.queue_behind(request, name, endpoint, asset_ids, edit)
        self.queue_created()

    def simulation(self) -> dict:
        """The fake provider's simulation settings from the form; empty for every other provider."""
        page = self.page
        if self._backend()[0] != "fake":
            return {}
        return {
            "scenario": page.simulationScenarioCombo.currentData(),
            "delay": page.simulationDelaySpinBox.value(),
            "previews": page.simulationPreviewsCheck.isChecked(),
        }

    async def _generate(self, name, endpoint, request, saved, asset_ids, prefix, simulation):
        selection = await asyncio.to_thread(selection_for, name, endpoint, self._state, **simulation)
        return await generate_once(
            selection, self._state, request, prefix=prefix, saved=saved, on_event=self._relay, asset_ids=asset_ids
        )

    async def _generate_video(self, name, endpoint, request, saved, asset_ids, prefix, simulation, video_probe=False):
        """One video: the clip takes minutes, so the image deadline does not apply (it ran up to 243 s at small sizes)."""
        selection = await asyncio.to_thread(selection_for, name, endpoint, self._state, **simulation)
        return await generate_once(
            selection,
            self._state,
            request,
            prefix=prefix,
            saved=saved,
            on_event=self._relay,
            asset_ids=asset_ids,
            timeouts=TimeoutPolicy(total=VIDEO_TOTAL_TIMEOUT),
            allow_video_probe=video_probe,
        )

    async def _generate_pose(self, name, endpoint, request, saved, asset_ids, prefix, simulation, job):
        """One explicit DT+ pose submission: the map is fitted to this request's size just now, so the submitted map
        is the one the Pose view showed for it."""
        selection = await asyncio.to_thread(selection_for, name, endpoint, self._state, **simulation)
        prepared, evidence = await asyncio.to_thread(
            fit_control_map,
            job.content,
            dict(job.evidence),
            job.control.input_type,
            request.width_px,
            request.height_px,
        )
        request = pose_request(request, job.control, prepared, evidence)
        return await generate_pose_once(
            selection,
            self._state,
            request,
            prepared,
            prefix=prefix,
            saved=saved,
            on_event=self._relay,
            asset_ids=asset_ids,
        )

    async def _generate_edit(self, name, endpoint, request, saved, asset_ids, prefix, simulation, job):
        """One explicit owner-probe edit: the user confirmed this exact scope in the editor just now."""
        selection = await asyncio.to_thread(selection_for, name, endpoint, self._state, **simulation)
        permit = owner_probe_permit(selection, request.model_id, "inpaint", f"gui-{uuid4().hex[:12]}")
        prepared = await asyncio.to_thread(
            prepare_edit_inputs,
            job.source,
            job.mask,
            request.width_px,
            request.height_px,
            grow=job.grow,
            feather=job.feather,
        )
        return await generate_image_once(
            selection,
            self._state,
            request,
            prepared,
            permit=permit,
            strength=job.strength,
            preserve_outside=job.keep_outside,
            allow_image_probe=True,
            prefix=prefix,
            saved=saved,
            on_event=self._relay,
            asset_ids=asset_ids,
        )

    # -- a queued single image (#558): the Queues page reports back through these -----------------------------------
    @property
    def queued_run(self) -> bool:
        """A queue the Queues page runs for this Generate click is in progress."""
        return self._queued_run and self._generating

    def created(self, queue_id: str, request_id: str) -> None:
        """The click's queue exists; its item carries the identity every event and recorded attempt will use."""
        self._manual_queue = queue_id
        if self._request is not None:
            self._request = replace(self._request, request_id=request_id)

    def event(self, event: BackendEvent) -> None:
        self._event(event)

    def finished(self, outcome, failure) -> None:
        """The queue item's saved result or failure; neither means the run was stopped (or cancelled with the owner)."""
        self._generated(outcome, failure if (outcome is not None or failure is not None) else asyncio.CancelledError())

    def _end_run(self) -> None:
        """The click's run is over (a queued click's progress stays with the queue it shared)."""
        self._generating, self._queued_run = False, False
        self._stage_tick.stop()
        self._activity.set(generating=False)

    def refused(self, presentation: Presentation) -> None:
        """Another process owns dispatch: the request waits paused in Queues, nothing was sent."""
        self._end_run()
        self._sync_generate()
        self._status(presentation)
        activity_strip(self.page).complete("generation-result", presentation.headline, presentation.detail, "stopped")
        self._offer_retry(False)

    def _event(self, event: BackendEvent) -> None:
        if not self._generating:
            return  # a late event after completion never changes the settled view
        if event.kind in ("assets_restored", "assets_failed", "assets_inconclusive") and event.stage:
            titles = {
                "assets_restored": "LoRAs restored on DT+",
                "assets_failed": "LoRA preparation failed",
                "assets_inconclusive": "LoRA check inconclusive",
            }
            states = {
                "assets_restored": "success",
                "assets_failed": "error",
                "assets_inconclusive": "warning",
            }
            activity_strip(self.page).complete(
                event.kind, titles[event.kind], relabel_text(event.stage), states[event.kind]
            )
            return
        if event.kind == "preparing" and event.stage == "retrying" and self._request is not None:
            # The one automatic retry (#241) runs under a new request identity; Stop reads that attempt's evidence.
            self._request = replace(self._request, request_id=event.request_id)
        label = event.stage if event.kind == "progress" else {"preview": "first preview"}.get(event.kind, event.kind)
        if label:
            self._stage_seen.setdefault(label, time.monotonic() - self._stage_started)
        if self._run_video and self._video_observe(event):
            if self._queued_run:  # the queue run owns the bar; this page words the same observed phase
                self._show_video_stage()
            else:
                self._activity.refresh()
            return
        if not self._queued_run and not self._run_video:
            self._solo.observe(*_SOLO, event)
            self._activity.refresh()
        if event.kind == "progress":
            from dtflow.ui.progress_stages import event_stage

            self._present_progress(event_stage(event), event.completed, event.total)
        elif event.kind == "preview" and event.artifact and event.artifact.designation == Designation.PREVIEW:
            self._show_image(event.artifact.encoded, "preview")
            if self._run_pose:  # the live preview of a pose run goes to the Controlnet canvas's Result view
                self.controlnet.show_result(event.artifact.encoded)
            self._present_progress("Preview shown (not the final image)")
        elif event.kind in {"preparing", "submission_possible", "terminal"}:
            stage = {
                "preparing": "Preparing",
                "submission_possible": "Sending request",
                "terminal": "Finalizing",
            }[event.kind]
            from dtflow.ui.progress_stages import event_stage

            self._present_progress(event_stage(event) or stage)

    def _generated(self, outcome, failure) -> None:
        self._cache_changed()
        if isinstance(failure, asyncio.CancelledError):
            self._status(Presentation("warning", "Local stop requested", "Reading the recorded evidence."))
            request_id = self._request.request_id
            self._runner.submit(read_attempt(self._state, request_id), self._interrupted)
            return
        self._end_run()
        self._sync_generate()
        if self.lora.loras:
            self.lora.refresh_holdings()  # a restore or a refusal changed what the key holds
        if failure is not None:
            diagnostic_event(
                log,
                "generation.failed",
                level=logging.WARNING,
                data=failure_fields(failure),
            )
            presentation = present_generation_failure(failure)
            self._status(presentation)
            activity_strip(self.page).complete("generation-result", presentation.headline, presentation.detail, "error")
            self.lora.offer_storage(failure)
            self._offer_retry(True)
            if dev_enabled():
                self._show_failure_details(failure)
            return
        diagnostic_event(
            log,
            "generation.outputs_saved",
            level=logging.INFO,
            data={
                "backend": outcome.backend_id,
                "outputs": len(outcome.output_paths),
            },
        )
        presentation = present_outcome(outcome)
        if self._run_video:
            request = outcome.request
            length = ""
            if request is not None and request.num_frames is not None:
                seconds = rules.duration_seconds(request.model_id, request.num_frames)
                length = f" ({seconds:.2f} s · {request.num_frames} frames)"
            presentation = replace(
                presentation,
                detail=presentation.detail.replace("1 image", f"1 video clip{length} and its poster"),
            )
        self._status(presentation)
        activity_strip(self.page).complete(
            "generation-result",
            "Generation " + presentation.headline,
            presentation.detail,
            "partial" if outcome.warnings else "success",
        )
        self.lora.show_diagnostics(outcome.diagnostics)
        self.page.attemptIdentityLabel.setText(f"Attempt {outcome.attempt_id[:8]} on {outcome.backend_id}.")
        self.page.attemptIdentityLabel.setToolTip(f"Attempt {outcome.attempt_id}")
        self.page.effectiveRequestBrowser.setPlainText(
            describe_request(outcome.request, outcome.backend_id, self._submitted_endpoint)
            + self._timing_text()
            + self._quality_text(outcome)
        )
        videos = (
            (("Video", str(video_path_for(outcome.output_paths[0]))),)
            if outcome.request is not None and outcome.request.num_frames is not None and outcome.output_paths
            else ()
        )
        self._result_is_video = bool(videos)
        poster = "Poster" if videos else "Output"
        for label, path in (
            *videos,
            *((poster, p) for p in outcome.output_paths),
            ("Metadata", outcome.metadata_path),
        ):
            item = QListWidgetItem(f"{label}: {path}")
            item.setData(RESULT_PATH_ROLE, str(path))
            self.page.resultList.addItem(item)
        self._saved_output_identities = {
            str(path): f"{outcome.attempt_id}:{index}" for index, path in enumerate(outcome.output_paths)
        }
        self._set_result_actions(True)
        self._metadata_path = Path(outcome.metadata_path)
        if len(outcome.output_paths) > 1:
            self.page.detailsToggle.setChecked(True)  # the output chooser lives in the details
        if outcome.final_image:
            if self._show_image(outcome.final_image, "final", outcome.backend_id) and outcome.output_paths:
                self._rating_preview_path = str(outcome.output_paths[0])
            if self._run_edit:  # only an edit's result belongs on the Inpaint canvas, whatever the mode is now
                self.inpaint.show_result(outcome.final_image, outcome.output_paths[0] if outcome.output_paths else None)
            elif self._run_pose:  # and a pose run's result on the Controlnet canvas
                self.controlnet.show_result(outcome.final_image)
        self._sync_result_rating()

    def _quality_text(self, outcome) -> str:
        """Development mode: the export noise/blank detector's verdict on each saved output, also written to the log."""
        if not dev_enabled():
            return ""
        lines = []
        for index, path in enumerate(outcome.output_paths):
            result = assess_file(str(path))
            if result is None:
                continue
            reasons = ", ".join(result["reasons"]) or "none"
            diagnostic_event(
                log,
                "generation.image_quality",
                level=logging.DEBUG,
                data={
                    "output": index,
                    "label": result["label"],
                    "signals": reasons,
                },
            )
            lines.append(f"  output {index + 1}: {result['label']} (signals: {reasons})")
            lines.append("    " + ", ".join(f"{k}={v}" for k, v in result["metrics"].items()))
        return "\n\nimage quality (export detector, advisory):\n" + "\n".join(lines) if lines else ""

    def _timing_text(self) -> str:
        """Development mode: when each stage was first reported, in seconds since the request was submitted."""
        if not dev_enabled() or not self._stage_seen:
            return ""
        lines = [f"  {name}: {seconds:.1f} s" for name, seconds in self._stage_seen.items()]
        total = time.monotonic() - self._stage_started
        return "\n\nstage timings (first reported, since submit):\n" + "\n".join(lines) + f"\n  settled: {total:.1f} s"

    def _show_failure_details(self, failure: BaseException) -> None:
        """Development mode only: keep the request and the backend's failure evidence in the Attempt details box."""
        backend, endpoint = self._submitted_backend, self._submitted_endpoint
        self.page.attemptIdentityLabel.setText("Attempt failed (development mode details below).")
        self.page.effectiveRequestBrowser.setPlainText(
            describe_request(self._request, backend, endpoint)
            + "\n\nfailure:\n"
            + describe_failure(failure)
            + self._timing_text()
        )
        self.page.detailsToggle.setChecked(True)

    # -- saved results ---------------------------------------------------------------------------------------------
    def _set_result_actions(self, available: bool) -> None:
        self.page.openOutputFolderButton.setEnabled(available)
        self.page.copyOutputPathButton.setEnabled(available)
        self.page.resultList.setEnabled(available)
        self.openFileButton.setEnabled(available)
        self.metadataButton.setEnabled(available)
        if not available:
            self._metadata_path = None
            self._saved_output_identities.clear()
            self._rating_preview_path = None
            self._rating_preview_requested = None
            if self._ratings is not None:
                self._ratings.select(None)

    def _sync_result_rating(self, *_) -> None:
        if self._ratings is None:
            return
        if self.grid.queue_id is not None:
            self._ratings.select(self.grid.rating_identity, ready=self.grid.rating_ready())
            return
        path = self._result_path()
        if self._result_is_video:
            # The MP4 and the saved poster are two paths for the same Gallery output.
            poster = next(iter(self._saved_output_identities), None)
            identity = (
                self._saved_output_identities[poster]
                if poster is not None
                and not (self.inpaint.active or self.controlnet.active)
                and path in (poster, str(video_path_for(poster)))
                else None
            )
            self._ratings.select(identity)
            return
        identity = self._saved_output_identities.get(path)
        if identity is None:
            self._rating_preview_requested = None
            self._ratings.select(None)
            return
        first_output = path == next(iter(self._saved_output_identities))
        if self.inpaint.active:
            shown = first_output and self._run_edit and self.inpaint.canvas.showing_result()
        elif self.controlnet.active:
            shown = first_output and self._run_pose and self.controlnet.canvas.showing_result()
        else:
            shown = path == self._rating_preview_path
            if not shown:
                self._load_rating_preview(path, identity)
        self._ratings.select(identity if shown else None)

    def _load_rating_preview(self, path: str, identity: str) -> None:
        if identity == self._rating_preview_requested or self._runner.closed:
            return
        self._rating_preview_requested = identity

        async def read():
            return await asyncio.to_thread(QImage, path)

        def loaded(image, failure):
            if identity != self._rating_preview_requested:
                return
            self._rating_preview_requested = None
            if (
                self.export_identity() != identity
                or self.grid.queue_id is not None
                or self.inpaint.active
                or self.controlnet.active
            ):
                return
            if failure is None and not image.isNull():
                self.page.resultPreviewLabel.setPixmap(QPixmap.fromImage(image))
                self.page.resultPreviewLabel.set_designation("final", fixture=self._submitted_backend == "fake")
                self._rating_preview_path = path
                self._ratings.select(identity)
            else:
                self.page.resultPreviewLabel.clear()
                self._rating_preview_path = None

        self._runner.submit(read(), loaded)

    def export_identity(self) -> str | None:
        """Selected committed output only; metadata/preview selections are not images."""
        return self._saved_output_identities.get(self._result_path())

    def open_output_file(self) -> None:
        path = self._result_path()
        if path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def show_metadata(self) -> None:
        if self._metadata_path is None:
            return
        # Explicit inspection of a local artifact, not a provider call.
        try:
            with self._metadata_path.open(encoding="utf-8") as handle:
                content = handle.read(METADATA_LIMIT + 1)
        except (OSError, UnicodeError):
            InlineNotice.error(self.page, "Metadata unavailable", "The saved metadata file could not be read.")
            return
        if len(content) > METADATA_LIMIT:
            content = content[:METADATA_LIMIT] + "\n… (truncated: the saved file is longer)"
        InlineNotice.information(self.page, "Saved generation metadata", content)

    def _result_path(self) -> str | None:
        """The selected saved path, else the first one (the first output)."""
        results = self.page.resultList
        item = results.currentItem() or (results.item(0) if results.count() else None)
        return item.data(RESULT_PATH_ROLE) if item is not None else None

    def open_output_folder(self) -> None:
        path = self._result_path()
        if path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))

    def copy_output_path(self) -> None:
        path = self._result_path()
        if path:
            QGuiApplication.clipboard().setText(path)

    def cancel(self) -> None:
        """Stop waiting locally through the shared interruption path; the server is never claimed cancelled."""
        if self._queued_run and self._generating and self.queue_run is not None:
            self.queue_run.stop_generate()  # this click's queue only; the owner records what the stop meant
        elif self._future is not None and self._generating:
            self._future.cancel()

    def _interrupted(self, evidence, failure) -> None:
        self._end_run()
        self._sync_generate()
        presentation = present_generation_failure(failure) if failure else present_interruption(evidence)
        self._status(presentation)
        self._offer_retry(presentation.level != "ok")
        activity_strip(self.page).complete(
            "generation-result",
            presentation.headline,
            presentation.detail,
            "error" if presentation.level == "error" else "success" if presentation.level == "ok" else "stopped",
        )
        if failure is not None:
            return
        if evidence is not None:
            self.page.attemptIdentityLabel.setText(
                f"Attempt {evidence.attempt_id[:8]}: recorded state {evidence.state}."
            )
            self.page.attemptIdentityLabel.setToolTip(f"Attempt {evidence.attempt_id}")

    # -- inventory -------------------------------------------------------------------------------------------------
    def _refresh_switched_key(self) -> None:
        """Coalesce key switches and use the normal read-only model refresh once the page is free."""
        if not self._refresh_after_key_switch or self._runner.closed:
            return
        if self._backend()[0] != "cloud":
            self._refresh_after_key_switch = False
        elif not self._busy:
            self.refresh()

    def refresh(self) -> None:
        if self._busy or self._runner.closed:
            return
        self._refresh_after_key_switch = False
        self._key_refresh_timer.stop()
        name, endpoint = self._backend()
        self._set_busy(True)
        self._inventory_notice = "Refreshing models…"
        self._inventory_error = ""
        self._write_inventory_stats()
        diagnostic_event(
            log,
            "generation.inventory_refresh_requested",
            level=logging.INFO,
            data={
                "backend": name,
            },
        )
        source, revision = self._current_inventory_source(), self._inventory_revision
        self._runner.submit(
            self._refresh(name, endpoint, self._saved()),
            lambda snapshot, failure: self._refresh_completed(source, revision, snapshot, failure),
        )

    def _refresh_completed(self, source, revision, snapshot, failure):
        self._cache_changed()
        if source != self._current_inventory_source() or revision != self._inventory_revision:
            self._set_busy(False)
            if self._inventory_notice == "Refreshing models…":
                self._inventory_notice = ""
                self._write_inventory_stats()
            return
        self._refreshed(snapshot, failure)

    async def _refresh(self, name, endpoint, saved):
        selection = await asyncio.to_thread(selection_for, name, endpoint, self._state)
        if selection.name == "cloud" and self._retire_dispatch_inventory is not None:
            await self._retire_dispatch_inventory()  # queued dispatches then see models added since the last look
        return await self._inventory_memory.refresh(selection, self._state, saved=saved, no_cache=self._no_cache)

    def _fill_models(self, ids) -> None:
        """Replace the drop-down entries, keeping whatever is typed (the box stays editable for unlisted models)."""
        combo = self.page.modelCombo
        current = combo.currentText()
        combo.clear()
        combo.addItems(ids)
        # Re-select only a listed entry: setCurrentText() would append a carried-over identifier from another family
        # (for example the previous SDXL pick) to this family's list, where it then shows up in the search.
        combo.setCurrentIndex(combo.findText(current))

    def _step_checkpoint(self, offset: int) -> None:
        """Select the neighbouring entry of the current checkpoint list, which already reflects the active filters."""
        combo = self.page.modelCombo
        if combo.currentIndex() < 0:
            index = 0 if offset > 0 else combo.count() - 1  # nothing selected: Next takes the first, Previous the last
        else:
            index = combo.currentIndex() + offset
        if not 0 <= index < combo.count():
            return
        sampler = self.page.samplerCombo
        if not self._step_settle.isActive():
            self._step_sampler = sampler.currentText()
        # Browsing passes over models the user does not keep: LoRAs are pruned only for the model stepping stops on,
        # and the sampler chosen before browsing comes back on any model that allows it.
        self._step_settle.start()
        combo.setCurrentIndex(index)
        if self._step_sampler != sampler.currentText() and sampler.findText(self._step_sampler) >= 0:
            sampler.setCurrentText(self._step_sampler)

    def _checkpoint_steps_settled(self) -> None:
        if not self._updating_catalogue:
            self._filter_loras()

    def _sync_checkpoint_steppers(self, *_args) -> None:
        """Previous/next stop at the ends of the list rather than wrapping."""
        combo = self.page.modelCombo
        index, count = combo.currentIndex(), combo.count()
        # With nothing selected, both are enabled: Next takes the first entry and Previous the last.
        none = index < 0 and count > 0
        self.page.previousCheckpointButton.setEnabled(index > 0 or none)
        self.page.nextCheckpointButton.setEnabled(index + 1 < count)

    def _catalogue_domain(self) -> str:
        return self.page.generationDomainCombo.currentData() or "all"

    def _catalogue_filter_changed(self, *_args) -> None:
        if not self._updating_catalogue:
            self._rebuild_catalogue(preferred_checkpoint=self.page.modelCombo.currentText())

    def _catalogue_family_changed(self, *_args) -> None:
        if not self._updating_catalogue:
            self._rebuild_checkpoints(preferred_checkpoint=self.page.modelCombo.currentText())

    def _catalogue_checkpoint_changed(self, *_args) -> None:
        self.page.checkpointDetailsButton.setEnabled(
            self._catalogue_loaded and bool(self.page.modelCombo.currentText().strip())
        )
        if not self._updating_catalogue:
            if self._catalogue_request is not None:
                self._rebuild_catalogue(
                    preferred_checkpoint=self.page.modelCombo.currentText(), preserve_selection=True
                )
            if self._key_switch_checkpoint is not None:
                self._key_switch_checkpoint = self.page.modelCombo.currentText()
            # While previous/next stepping is in progress, keep selected LoRAs until it settles.
            self._filter_loras()
        self._filter_samplers()
        self._write_inventory_stats()

    def _rebuild_catalogue(
        self,
        *,
        preferred_family: str | None = None,
        preferred_checkpoint: str | None = None,
        restore_niche: bool = False,
        preserve_selection: bool = False,
    ) -> None:
        self._request_catalogue(
            preferred_family=preferred_family,
            preferred_checkpoint=preferred_checkpoint,
            restore_niche=restore_niche,
            preserve_selection=preserve_selection,
            follow_checkpoint=True,
        )

    def _request_catalogue(
        self,
        *,
        preferred_family=None,
        preferred_checkpoint=None,
        restore_niche=False,
        preserve_selection=False,
        follow_checkpoint=False,
    ) -> None:
        if self._runner.closed:
            return
        page = self.page
        options = dict(
            domain=self._catalogue_domain(),
            include_cloud=self._backend()[0] == "local" and page.includeCloudCheck.isChecked(),
            include_niche=page.includeNicheCheck.isChecked(),
            family=preferred_family or page.baseModelCombo.currentData(),
            checkpoint=preferred_checkpoint if preferred_checkpoint is not None else page.modelCombo.currentText(),
            restore_niche=restore_niche,
            preserve_selection=preserve_selection,
            follow_checkpoint=follow_checkpoint,
        )
        self._queue_catalogue(options)

    def _queue_catalogue(self, options) -> None:
        if self._runner.closed:
            return
        token = self._catalogue_request = object()
        self._catalogue_options = options
        self._catalogue_error = ""
        self._catalogue_next = (token, self._catalogue_context(), self._inventory_snapshot, options)
        self._update_compute_units()
        self._write_inventory_stats()
        self._start_catalogue_read()

    def _start_catalogue_read(self) -> None:
        if self._runner.closed or self._catalogue_reading or self._catalogue_next is None:
            return
        token, context, inventory, options = self._catalogue_next
        self._catalogue_next = None
        self._catalogue_reading = True
        self._runner.submit(
            asyncio.to_thread(read_choices, self._state, inventory, **options),
            lambda result, error: self._catalogue_ready(token, context, result, error),
        )

    def _catalogue_context(self):
        return (self._inventory_revision, self._current_inventory_source())

    @profile_slow_gui_callback("generate.catalogue_delivery")
    def _catalogue_ready(self, token, context, result, error) -> None:
        self._catalogue_reading = False
        if self._runner.closed or token is not self._catalogue_request or context != self._catalogue_context():
            self._start_catalogue_read()
            return
        if error is not None:
            self._catalogue_request = None
            self._catalogue_error = "Catalogue could not be loaded. Refresh models or change a filter to retry."
            self._update_compute_units()
            self._write_inventory_stats()
            return
        # Worker work is complete. Build detached models and publish once on Qt; no
        # event-loop turn separates the validated result from the final selector swap.
        families, models = QStandardItemModel(self.page), QStandardItemModel(self.page)
        for family, label in result.families:
            item = QStandardItem(label)
            item.setData(family, Qt.ItemDataRole.UserRole)
            families.appendRow(item)
        for checkpoint in result.checkpoints:
            models.appendRow(QStandardItem(checkpoint))
        self._catalogue_request = None
        self._catalogue = result.catalogue
        self._catalogue_loaded = True
        self.lora._catalogue = result.catalogue
        self._updating_catalogue = True
        try:
            page = self.page
            retired = [
                model for model in (page.baseModelCombo.model(), page.modelCombo.model()) if model.parent() is page
            ]
            with (
                QSignalBlocker(page.baseModelCombo),
                QSignalBlocker(page.modelCombo),
                QSignalBlocker(page.includeNicheCheck),
            ):
                page.includeNicheCheck.setChecked(result.include_niche)
                page.baseModelCombo.setModel(families)
                page.baseModelCombo.setCurrentIndex(page.baseModelCombo.findData(result.family))
                page.modelCombo.setModel(models)
                page.modelCombo.setCurrentText(result.checkpoint)
            for old in retired:
                old.deleteLater()
            models.rowsInserted.connect(self._sync_checkpoint_steppers)
            models.rowsRemoved.connect(self._sync_checkpoint_steppers)
            self._catalogue_checkpoint_changed()
            self._update_compute_units()
            self._video_model_changed(page.modelCombo.currentText())
        finally:
            self._updating_catalogue = False
        self.lora.set_candidates(result.loras, checkpoint_versions=result.versions, checkpoint=result.checkpoint)
        if result.checkpoint and not result.versions:
            self.lora.show_checkpoint_architecture_unknown()
        if self._inventory_snapshot is not None:
            self._pending_family = None
        self._sync_checkpoint_steppers()
        self._sync_generate()
        self._show_catalogue_counts()
        if hasattr(self, "controlnet"):
            self.controlnet.refresh_controls()  # families are known now; a no-op outside Controlnet

    def _show_catalogue_counts(self) -> None:
        page = self.page
        view = self._catalogue.view()
        unknown, other = view.unclassified_checkpoints, view.other_files
        page.unclassifiedModelsButton.setVisible(bool(unknown or other))
        if other:
            page.unclassifiedModelsButton.setText(
                f"{len(unknown) + len(other)} unclassified file"
                + ("" if len(unknown) + len(other) == 1 else "s")
                + " found"
            )
        else:
            page.unclassifiedModelsButton.setText(
                f"{len(unknown)} unclassified checkpoint" + ("" if len(unknown) == 1 else "s") + " found"
            )

    def _rebuild_checkpoints(
        self,
        *,
        preferred_checkpoint: str | None = None,
        preserve_selection: bool = False,
        follow_checkpoint: bool = False,
    ) -> None:
        self._request_catalogue(
            preferred_checkpoint=preferred_checkpoint,
            preserve_selection=preserve_selection,
            follow_checkpoint=follow_checkpoint,
        )

    def reload_custom_loras(self) -> None:
        """Re-resolve LoRA candidates after user-owned catalogue metadata changes."""
        self._rebuild_catalogue(preferred_checkpoint=self.page.modelCombo.currentText(), preserve_selection=True)

    def _chosen_family_versions(self) -> frozenset[str]:
        """Shared browsing-family rule, also used by the Queue composer's choice projection."""
        return family_picker_versions(self.page.baseModelCombo.currentData())

    def _filter_loras(self) -> None:
        if not self._catalogue_loaded:
            return  # Restoration must not read cold catalogue files or prune saved selections.
        checkpoint = self.page.modelCombo.currentText().strip()
        include_cloud = self._backend()[0] == "local" and self.page.includeCloudCheck.isChecked()
        entries, version = lora_candidates(
            self._catalogue,
            self._inventory_snapshot,
            checkpoint=checkpoint,
            family=self.page.baseModelCombo.currentData(),
            domain=self._catalogue_domain(),
            include_cloud=include_cloud,
        )
        # Filter new choices only. Saved selections remain visible, and shared
        # preflight will reject a confirmed mismatch even if the UI is bypassed.
        self.lora.set_candidates(entries, checkpoint_versions=version, checkpoint=checkpoint)
        if checkpoint and not version:
            self.lora.show_checkpoint_architecture_unknown()

    def _compute_units_estimate(self) -> ComputeUnitEstimate:
        """Read the same current form settings for the meter and explicit inspector."""
        page = self.page
        if not self._catalogue_loaded:
            return ComputeUnitEstimate(None, self._catalogue_error or "Catalogue is loading.")
        model_id = page.modelCombo.currentText().strip()
        entry = self._catalogue.checkpoint(model_id, include_unavailable=True) if model_id else None
        hires = self._hires_estimate_inputs()
        return estimate_compute_units(
            model_id=model_id,
            base_model=entry.base_model if entry else None,
            width_px=page.widthSpinBox.value(),
            height_px=page.heightSpinBox.value(),
            steps=page.stepsSpinBox.value(),
            guidance=page.guidanceSpinBox.value(),
            has_loras=bool(self.lora.loras),
            operation="inpaint" if page.inpaintModeButton.isChecked() else "txt2img",
            first_pass=hires[0] if hires else None,
            second_pass_strength=hires[1] if hires else None,
        )

    def _hires_estimate_inputs(self) -> tuple[tuple[int, int], float | None] | None:
        """The HiRes first-pass size and chosen strength when the form will send HiRes, else ``None``."""
        try:
            panel = getattr(self, "advanced", None)
            chosen = panel.values() if panel is not None else None
            width, height = self.page.widthSpinBox.value(), self.page.heightSpinBox.value()
            check_first_pass(width, height, chosen)
        except ValidationError:
            return None  # an unusable combination is shown by the panel; the estimate stays the single pass
        size = first_pass_size(width, height, chosen)
        return None if size is None else (size, chosen.hires_fix_strength)

    def _update_compute_units(self, *_args) -> None:
        """Show an offline, non-authoritative DT+ complexity estimate for one T2I image.

        Both Local Draw Things (which may bridge to DT+) and direct Cloud
        show the estimate. It is not evidence that a local execution uses DT+.
        The number never enters preflight, dispatch, saved jobs, quota or billing.
        Changes to cloud credentials and inventory do not trigger a provider call.
        """
        meter = self.page.computeUnitsMeter
        name, _ = self._backend()
        shown = name in ("local", "cloud")
        meter.setVisible(shown)
        if not shown:
            return
        estimate = self._compute_units_estimate()
        units = estimate.units
        if units is None:
            state, text, value = "unavailable", "unavailable", 0
        else:
            # Non-linear fill (compute_units_fill); at or above COMPUTE_UNITS_LIMIT the bar stays full and turns red.
            state = "over" if units >= COMPUTE_UNITS_LIMIT else "ok"
            text = f"{units:,}".replace(",", "\u202f")
            value = compute_units_meter_value(units)
        meter.setMaximum(COMPUTE_UNITS_METER_STEPS)
        meter.setValue(value)
        meter.setFormat("\u2002" + text)  # en space: the QSS cannot pad progress-bar text
        if meter.property("state") != state:
            meter.setProperty("state", state)
            meter.style().unpolish(meter)
            meter.style().polish(meter)
        # No hover overlay: the reason is exposed to assistive technology only.
        meter.setAccessibleDescription(
            f"{estimate.reason} Offline estimate; not a balance, entitlement check or billing quote."
        )

    def show_checkpoint_details(self) -> None:
        """Inspect local catalogue and last-observed provider evidence without dispatch."""
        model_id = self.page.modelCombo.currentText().strip()
        if not model_id:
            return
        details = resolve_checkpoint_metadata(
            model_id,
            catalogue=self._catalogue,
            inventory=self._inventory_snapshot,
        )
        text = details.as_text()
        if self._backend()[0] in ("local", "cloud"):
            estimate = self._compute_units_estimate()
            result = "unavailable" if estimate.units is None else f"{estimate.units:,}".replace(",", "\u202f") + " CU"
            if estimate.units is not None and self._hires_estimate_inputs():
                result += " (HiRes: first and second pass)"
            text += (
                f"\n\nCompute Units: {result}\n"
                "Supported models: SD 1.x/2.x, SDXL/SSD, SD3, FLUX.1/2/3, "
                "Qwen-Image/2.1, Z-Image, Cosmos 2.5, Krea 2, Ideogram 4, "
                "HiDream I1/O1, ERNIE, MOSS, PixArt, AuraFlow and Würstchen."
            )
        InlineNotice.information(self.page, "Checkpoint details", text)

    def _show_unclassified_models(self) -> None:
        view = self._catalogue.view()
        unknown, other = view.unclassified_checkpoints, view.other_files
        if not unknown and not other:
            return
        text = (
            "These checkpoints are available on the active provider but are not classified by the DTFlow catalogue. "
            "They remain usable through the Checkpoint selector's custom-identifier action. "
            "DTFlow will not guess their family, generation type, quantization or compatible LoRAs.\n\n"
            + "\n".join(unknown)
        )
        if other:
            text += (
                "\n\nOther files listed by the provider without metadata (LoRAs, controls, encoders, upscalers or "
                "checkpoints; DTFlow cannot tell them apart). They are not offered as checkpoints:\n\n"
                + "\n".join(other)
            )
        InlineNotice.information(self.page, "Unclassified files", text)

    def _show_inventory(self, snapshot: InventorySnapshot, how: str) -> None:
        self.lora.set_inventory(snapshot)
        self._inventory_snapshot = snapshot
        if hasattr(self, "controlnet"):
            self.controlnet.refresh_controls()
        self._inventory_how = how
        if self._inventory_error:
            self._inventory_notice = "Refresh failed · showing previous models"
        checkpoint = self.page.modelCombo.currentText()
        if self._key_switch_checkpoint is not None:
            # Restore the choice only if this key's inventory offers that model.
            candidate = self._key_switch_checkpoint
            checkpoint = candidate if candidate in eligible_model_ids(snapshot) else ""
        self._rebuild_catalogue(
            preferred_family=self._pending_family,
            preferred_checkpoint=checkpoint,
            restore_niche=True,
            preserve_selection=True,
        )
        self._write_inventory_stats()

    def _write_inventory_stats(self):
        label = self.page.inventoryEvidenceLabel
        snapshot = self._inventory_snapshot
        if snapshot is None:
            label.setText(
                self._catalogue_error
                or ("Loading catalogue…" if self._catalogue_request is not None and not self._catalogue_loaded else "")
                or self._inventory_notice
                or "No model list yet. Refresh to discover models."
            )
            label.setToolTip(self._inventory_error)
            return
        models = len(eligible_model_ids(snapshot))
        loras = len(listed_loras(snapshot))
        other = 0
        if dict(snapshot.diagnostics).get("model_metadata") != "present":
            # Metadata-less inventories (direct DT+ cloud) list every file as unknown: count what the catalogue
            # can prove instead of calling every file a model.
            view = self._catalogue.view()
            models = len({entry.identifier for entry in view.checkpoints} | set(view.unclassified_checkpoints))
            unconfirmed = self._catalogue.unconfirmed_cloud_lora_ids()
            loras = sum(entry.identifier not in unconfirmed for entry in view.loras)
            other = len(snapshot.entries) - models - loras
        try:
            observed = datetime.fromisoformat(snapshot.observed_at_utc).astimezone(UTC).strftime("%d %b %H:%M UTC")
        except ValueError:
            observed = snapshot.observed_at_utc
        counts = f"{models} model(s) · {loras} LoRA(s)" + (f" · {other} other file(s)" if other > 0 else "")
        lines = [counts, f"{self._inventory_how} · observed {observed}"]
        if self._inventory_notice:
            lines.append(self._inventory_notice)
        if self._catalogue_error:
            lines.append(self._catalogue_error)
        selected = self.page.modelCombo.currentText().strip()
        if selected:
            entry = self._catalogue.checkpoint(selected, include_unavailable=True)
            family = entry.base_model if entry else None
            label_name = FAMILY_LABELS.get(family, family) if family else "unknown"
            chosen_filter = self.page.baseModelCombo.currentData()
            if family and chosen_filter not in (family, None):
                displayed = FAMILY_LABELS.get(chosen_filter, chosen_filter)
                lines.append(
                    f"Checkpoint family: {label_name} (Base model filter: {displayed}; generation uses checkpoint)"
                )
            else:
                lines.append(f"Checkpoint family: {label_name}")
        label.setText("\n".join(lines))
        label.setToolTip(
            f"{snapshot.backend_id} inventory {self._inventory_how}; observed {snapshot.observed_at_utc}.\n"
            "Last successful observation only; generation still validates live.\n" + self._inventory_error
        )

    def _refreshed(self, snapshot, failure) -> None:
        self._set_busy(False)
        if failure is not None:
            self._key_switch_checkpoint = None
            shown = present_generation_failure(failure)
            diagnostic_event(
                log,
                "generation.inventory_refresh_failed",
                level=logging.WARNING,
                data=failure_fields(failure),
            )
            self._inventory_notice = (
                "Refresh failed · showing previous models" if self._inventory_snapshot else "Model refresh failed."
            )
            self._inventory_error = f"{shown.headline}: {shown.detail}"
            self._write_inventory_stats()
            return
        self._cache_request = None  # an older disk read must not replace this live observation
        self._inventory_notice = self._inventory_error = ""
        self._show_inventory(snapshot, "refreshed" if snapshot.refreshed else "as reported")
        self._key_switch_checkpoint = None

    def request_cached(self, *, revalidate: bool = False) -> None:
        """Restore only matching last-successful evidence, including on return to a provider."""
        name, endpoint = self._backend()
        if not name:
            return
        token = object()
        self._cache_request = token
        source, revision = self._current_inventory_source(), self._inventory_revision
        if self._inventory_snapshot is None and not self._inventory_notice:
            self._inventory_notice = "Loading saved models…"
            self._write_inventory_stats()
        self._runner.submit(
            self._cached(name, endpoint, self._saved()),
            lambda result, failure: self._inventory_restored(source, revision, token, result, revalidate),
        )

    async def _cached(self, name, endpoint, saved):
        selection = await asyncio.to_thread(selection_for, name, endpoint, self._state)
        return await self._inventory_memory.restore(selection, self._state, saved=saved, no_cache=self._no_cache)

    @profile_slow_gui_callback("generate.inventory_restored")
    def _inventory_restored(self, source, revision, token, result, revalidate):
        if (
            token is not self._cache_request
            or source != self._current_inventory_source()
            or revision != self._inventory_revision
        ):
            return
        self._cache_request = None
        if self._inventory_notice == "Loading saved models…":
            self._inventory_notice = ""
        if result is None:
            if revalidate:
                pending_options = self._catalogue_options if self._catalogue_request is not None else None
                checkpoint = self.page.modelCombo.currentText()
                self._inventory_notice = self._inventory_error = ""
                self._pending_family = self.page.baseModelCombo.currentData() or self._pending_family
                self._clear_inventory()
                if pending_options is not None:
                    self._queue_catalogue(pending_options)
                else:
                    self._rebuild_catalogue(
                        preferred_family=self._pending_family, preferred_checkpoint=checkpoint, preserve_selection=True
                    )
            self._write_inventory_stats()
            return
        snapshot, how = result
        if snapshot is self._inventory_snapshot:
            # Credential revalidation can return the very same observation. It still retires
            # the old revision: resume the latest filter/selection intent under the new one.
            if self._catalogue_request is not None and self._catalogue_options is not None:
                self._queue_catalogue(self._catalogue_options)
            self._write_inventory_stats()
        else:
            if revalidate:
                self._inventory_notice = self._inventory_error = ""
            self._show_inventory(snapshot, how)

    def credentials_changed(self, *, switched: bool = False) -> None:
        """Revalidate cloud evidence; only an explicit key switch schedules a live inventory refresh."""
        self.lora.invalidate_prepare_ownership()
        if self._backend()[0] == "cloud":
            self._inventory_revision += 1
            if switched:
                # Repeated switches retain the original choice while the dropdown is empty.
                checkpoint = self.page.modelCombo.currentText()
                if checkpoint or self._key_switch_checkpoint is None:
                    self._key_switch_checkpoint = checkpoint
                # Never show key A's models as key B's while a matching cached read is pending.
                self._cache_request = None
                self._inventory_notice = self._inventory_error = ""
                self._pending_family = self.page.baseModelCombo.currentData() or self._pending_family
                self._clear_inventory()
                self._rebuild_catalogue(
                    preferred_family=self._pending_family, preferred_checkpoint="", preserve_selection=True
                )
            self.request_cached(revalidate=not switched)
            if switched:
                self._refresh_after_key_switch = True
                self._key_refresh_timer.start()

    # -- configuration ---------------------------------------------------------------------------------------------
    def save(self) -> None:
        self._mark(None)
        self._snap_size()
        name, endpoint = self._backend()
        try:
            request = build_request(self._values(), backend=name, config_name=self._config_name)
        except FormError as exc:
            self._mark(exc.widget)
            self._status(Presentation("error", "Configuration not saved", str(exc)))
            return
        chosen = self._choose_save(self.page, self._configs)
        if not chosen:
            return
        self.page.effectiveRequestBrowser.setPlainText(describe_request(request, name, endpoint))
        self._runner.submit(
            save_configuration(Path(chosen), request), lambda _, failure: self._saved_config(chosen, failure)
        )

    def _saved_config(self, chosen: str, failure) -> None:
        if failure is not None:
            self._status(Presentation("error", "Configuration not saved", type(failure).__name__))
            return
        note = "Credential-free; prepared cloud references are never exported."
        self._status(Presentation("ok", "Configuration saved", f"{chosen}. {note}"))
        self._scan_configs()

    def load(self) -> None:
        chosen = self._choose_open(self.page, self._configs)
        if chosen:
            self._load(Path(chosen))

    def _config_chosen(self, index: int) -> None:
        data = self.page.configurationCombo.itemData(index)
        if not data:
            return
        if isinstance(data, tuple) and data[0] == "preset":
            self._load_preset(data[1], recorded=len(data) == 3 and data[2])
        else:
            self._load(Path(data))

    def _load_preset(self, preset: dict, *, recorded: bool = False) -> None:
        application = apply_preset(preset)
        try:
            current = form_to_document(self._draft_values())
        except ValidationError as exc:
            self._status(Presentation("error", "Preset not loaded", str(exc)))
            return
        current.update(application.values)
        values = form_from_document(current)
        self._apply(values)
        if rules.is_video_model(values.model):
            self.video.restore_shift(application.values)
        self.page.incrementSeedCheck.setChecked(
            application.values.get("increment_seed", self.increment_seed_preference)
        )
        if "loras" in application.values:
            self.lora.set_loras(application.values["loras"], loaded=True)
            self._relink_loaded(
                application.values["loras"], f"Preset {preset['name']}", preset=preset, recorded=recorded
            )
        else:
            self._relink_request = None
            self._relink_pending = False
        self._config_name = f"preset:{preset['name']}"
        self._reuse_source_identity = None
        # A native preset can carry dozens of unsupported fields; keep the status short and list them in the tooltip.
        count = len(application.preserved)
        kept = (
            f"{count} native field{'s' if count != 1 else ''} kept but not applied" if count else "no fields kept aside"
        )
        self._status(
            Presentation(
                "ok",
                "Preset loaded",
                f"{preset['name']} applied without dispatch; {kept}. Prompts were unchanged."
                + (" Advanced settings stay as chosen on this page." if values.advanced is not None else ""),
            )
        )
        if count:
            self.page.generationStatusLabel.setToolTip("Preserved-only fields: " + ", ".join(application.preserved))

    def _with_relink_evidence(self, request):
        """Record the imported-name swaps that this request still carries."""
        names = {item.identifier for item in request.loras}
        swaps = {old: new for old, new in self._relink_swaps.items() if new in names}
        if not swaps or any(key == lora_relink.RELINK_EVIDENCE for key, _ in request.resolution_evidence):
            return request
        return replace(request, resolution_evidence=(*request.resolution_evidence, lora_relink.evidence_pair(swaps)))

    def _relink_loaded(self, loras, source: str, *, preset: dict | None = None, recorded: bool = False) -> None:
        """Match the LoRA names a loaded preset or configuration carries to what was prepared here, and say what is left.

        Names DT+ lists itself are left alone; a candidate prepared for another architecture than the selected
        checkpoint is not offered. Generate waits for the result so a run never starts with the unmatched names."""
        self._relink_swaps = {}
        self._relink_request = request = object()
        self._relink_pending = False
        connection = self._backend()
        backend, _ = connection
        if not loras or backend != "cloud":
            return
        names = tuple(item.identifier for item in loras)
        snapshot = self._inventory_snapshot
        listed = self._catalogue.dt_plus_lora_names()
        checkpoint = self.page.modelCombo.currentText().strip()
        family = checkpoint_exact_version(checkpoint, snapshot)
        revision = self._inventory_revision
        self._relink_pending = True

        async def resolve():
            if preset is None:
                return await lora_relink.resolve_names(self._state, backend, names, listed=listed, family=family)
            identity = await self._active_credential() if self._active_credential is not None else None
            return await lora_relink.resolve_preset_names(
                self._state, names, credential_id=identity[0] if identity else None, listed=listed, family=family
            )

        def done(matches, failure) -> None:
            if self._relink_request is not request:
                return
            self._relink_pending = False
            if (
                failure is not None
                or revision != self._inventory_revision
                or connection != self._backend()
                or checkpoint != self.page.modelCombo.currentText().strip()
                or tuple(item.identifier for item in self.lora.loras) != names
            ):
                return
            relinked, swaps, dropped = lora_relink.relink_selection(self.lora.loras, matches)
            bindings = {
                match.identifier: match.receipt_id for match in matches.values() if match.receipt_id is not None
            }
            if relinked != self.lora.loras or bindings:
                self.lora.set_loras(relinked, loaded=True, receipts={**self.lora.receipts(), **bindings})
            self._relink_swaps = swaps
            text = lora_relink.summary(matches, dropped)
            level = "warning" if lora_relink.problems(matches) or dropped else "ok"
            if text:
                self._status(Presentation(level, "LoRA names checked", f"{source}: {text}."))
            if recorded and preset is not None and swaps and not dropped:
                notice = Presentation(level, "Preset LoRA names updated", f"{source}: {text}.")
                self._remember_preset_loras(preset, swaps, notice, request, revision)

        self._runner.submit(resolve(), done)

    def _remember_preset_loras(
        self, preset: dict, swaps: dict[str, str], notice: Presentation, request, revision: int
    ) -> None:
        async def update():
            return await asyncio.to_thread(update_preset_lora_names, self._state, preset, swaps)

        def updated(replacement, failure) -> None:
            if replacement is not None:
                combo = self.page.configurationCombo
                old = ("preset", preset, True)
                for index in range(combo.count()):
                    if combo.itemData(index) == old:
                        combo.setItemData(index, ("preset", replacement, True))
                        break
            if self._relink_request is request and revision == self._inventory_revision:
                if failure is not None or replacement is None:
                    self._status(replace(notice, level="warning", headline="Preset update unavailable"))
                else:
                    self._status(notice)

        self._runner.submit(update(), updated)

    def save_preset(self) -> None:
        def save(name):
            try:
                values = self._draft_values()
                save_preset(
                    self._state,
                    name,
                    form_to_document(values),
                    increment_seed=self.page.incrementSeedCheck.isChecked(),
                    video_shift=self.video.shift_settings(values.model) if rules.is_video_model(values.model) else None,
                )
            except (ValidationError, OSError, ValueError) as exc:
                self._status(Presentation("error", "Preset not saved", str(exc)))
                return
            detail = f"{name.strip()} is available in the Draw Things preset library."
            if values.advanced is not None:
                detail += " Other Advanced settings are not stored in presets and stay on this page."
            self._status(Presentation("ok", "Preset saved", detail))
            self._scan_configs()

        edit_text(self.page, "Save preset", "Preset name", save)

    def refresh_presets(self) -> None:
        self._scan_configs()

    def _load(self, path: Path) -> None:
        self._mark(None)
        name, _ = self._backend()
        pose = self.controlnet.active
        self._runner.submit(
            read_configuration(path, backend=name),
            lambda request, failure: self._loaded(path, request, failure, pose=pose),
        )

    def _loaded(self, path: Path, request, failure, *, pose: bool | None = None) -> None:
        if pose is not None and pose != self.controlnet.active:
            # The file was read for the other mode's settings; applying it now would overwrite these (#630).
            self._status(
                Presentation(
                    "warning", "Configuration not applied", f"The mode changed while {path.name} loaded. Load it again."
                )
            )
            return
        if failure is not None:
            if isinstance(failure, FormError):
                self._mark(failure.widget)
            shown = (
                Presentation("error", "Configuration not loaded", str(failure))
                if isinstance(failure, ValidationError)
                else Presentation("error", "Configuration not loaded", type(failure).__name__)
            )
            self._status(shown)
            return
        self._config_name = path.name
        self._reuse_source_identity = None
        self._apply(values_from_request(request))
        self.lora.set_loras(request.loras, loaded=True)
        self._relink_loaded(request.loras, path.name)
        name, endpoint = self._backend()
        self.page.effectiveRequestBrowser.setPlainText(describe_request(request, name, endpoint))
        detail = f"{path.name} applied; values come from the file, with defaults only where it is silent."
        if request.loras:
            detail += (
                " It names LoRA(s); local cloud receipts are bound."
                if self.lora.receipt_ids()
                else " It names LoRA(s); no cloud receipt is bound."
            )
        self._status(Presentation("ok", "Configuration loaded", detail))

    def _scan_configs(self) -> None:
        directory = self._configs

        def scan():
            paths = sorted(directory.glob("*.json")) if directory.is_dir() else []
            try:
                presets, preset_failure = load_presets(self._state), None
            except (ValidationError, OSError) as exc:
                presets, preset_failure = (), exc
            return paths, presets, preset_failure

        async def scan_async():
            return await asyncio.to_thread(scan)

        self._runner.submit(scan_async(), self._scanned)

    def _scanned(self, result, failure) -> None:
        combo = self.page.configurationCombo
        combo.clear()
        if failure is not None:
            diagnostic_event(
                log,
                "generation.configuration_scan_failed",
                level=logging.WARNING,
                data={
                    "reason": type(failure).__name__,
                },
            )
            combo.setCurrentIndex(-1)
            return
        paths, presets, preset_failure = result
        if preset_failure is not None:
            diagnostic_event(
                log,
                "generation.preset_scan_failed",
                level=logging.WARNING,
                data={
                    "reason": type(preset_failure).__name__,
                },
            )
        for preset in presets:
            combo.addItem(f"Preset · {preset['name']}", ("preset", preset, True))
        own = {preset["name"] for preset in presets}
        for preset in builtin_presets():
            if preset["name"] not in own:
                combo.addItem(f"DT · {preset['name']}", ("preset", preset))
        for path in paths:
            combo.addItem(f"Config · {path.name}", str(path))
        combo.setCurrentIndex(-1)
