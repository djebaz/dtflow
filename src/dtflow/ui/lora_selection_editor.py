"""Edit the whole Generate LoRA selection in one inline editor: check, uncheck and weigh each LoRA."""

import logging
from collections import Counter, deque
from collections.abc import Callable, Sequence
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic_ns, thread_time_ns

from PySide6.QtCore import QEvent, QFile, QIODevice, QObject, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import QLabel, QLayout, QPushButton, QSlider, QWidget
from shiboken6 import isValid

from dtflow.core.models import LoRASelection
from dtflow.diagnostics import measurement
from dtflow.logging_setup import perf_enabled
from dtflow.persistence.settings import SettingsError, load_lora_picker_sort, save_lora_picker_sort
from dtflow.services.lora_naming import display_label
from dtflow.ui._lora_selection_row_form import Ui_LoraSelectionRow
from dtflow.ui.gallery_loading import _SpinningRing
from dtflow.ui.inline_feedback import feedback
from dtflow.ui.lora_hints import LoRAHover

log = logging.getLogger(__name__)
SORT_CHOICES = (
    ("A → Z", "name_asc", "Name, ascending"),
    ("Z → A", "name_desc", "Name, descending"),
    ("Date ↓", "date_desc", "Last successful preparation/update, newest first"),
    ("Date ↑", "date_asc", "Last successful preparation/update, oldest first"),
)


def _date_value(value: str) -> float | None:
    """Parse an aware stored timestamp; malformed or undated entries remain unknown."""
    try:
        date = datetime.fromisoformat(value)
        return date.timestamp() if date.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


WEIGHT_STEPS = 20  # slider ticks per 1.0 of weight: 0.05 per tick, per arrow key and per mouse-wheel notch
DEFAULT_WEIGHT = 1.0
CHIP_HEIGHT = 24
MIN_LIST_HEIGHT = 220
ROW_BATCH_SIZE = 20
LIST_HEIGHT_SHARE = 0.55  # the list may take up to this share of the window height before it scrolls


class PickerOpenTiming:
    """One bounded breakdown per picker opening, only in performance mode."""

    def __init__(self) -> None:
        self.started_ns = self.previous_ns = monotonic_ns()
        self.cpu_started_ns = thread_time_ns()
        self.phases: dict[str, float] = {}
        self.row_form_ns = 0
        self.rows_built = 0
        self.cache_hit = False
        self.reused_rows = 0
        self.surface = "other"
        self.weight_mode = "single"

    def context(self) -> dict[str, str | int]:
        return {"surface": self.surface, "weight_mode": self.weight_mode, "reused_rows": self.reused_rows}

    def mark(self, phase: str) -> None:
        now = monotonic_ns()
        self.phases[phase] = (now - self.previous_ns) / 1_000_000
        self.previous_ns = now


class _PickerFirstPaint(QObject):
    def __init__(self, viewport: QWidget, timing: PickerOpenTiming, rows: int, cached_rows: int) -> None:
        super().__init__(viewport)
        self.timing = timing
        self.rows = rows
        self.cached_rows = cached_rows
        viewport.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.Paint:
            now = monotonic_ns()
            timing = self.timing
            watched.removeEventFilter(self)
            measurement(
                log,
                "ui.lora_picker_open",
                **timing.context(),
                rows=self.rows,
                cached_rows=self.cached_rows,
                cache_hit=timing.cache_hit,
                rows_built=timing.rows_built,
                elapsed_ms=(now - timing.started_ns) / 1_000_000,
                cpu_ms=(thread_time_ns() - timing.cpu_started_ns) / 1_000_000,
                phases_ms=timing.phases,
                row_form_ms=timing.row_form_ns / 1_000_000,
                to_viewport_paint_ms=(now - timing.previous_ns) / 1_000_000,
            )
            self.deleteLater()
        return False


def _load(name: str, parent: QWidget | None) -> QWidget:
    file = QFile(str(Path(__file__).with_name("forms") / name))
    if not file.open(QIODevice.OpenModeFlag.ReadOnly):
        raise OSError(f"{name} unavailable")
    try:
        form = QUiLoader().load(file, parent)
    finally:
        file.close()
    if form is None:
        raise OSError(f"{name} could not be loaded")
    return form


_display_label = display_label  # one shared format for every LoRA picker and summary


class _LoraSelectionRow(QWidget, Ui_LoraSelectionRow):
    """Instantiate the compiled Designer form without parsing XML per LoRA."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setupUi(self)


class _ToggleRow(QObject):
    """Make unused row space select a LoRA without stealing clicks from its controls."""

    def __init__(self, row: QWidget):
        super().__init__(row)
        self._row = row
        self._checkbox = row.loraSelectionCheck
        self._slider = row.loraSelectionSlider

    def _on_slider(self, event) -> bool:
        """A release that lands over the weight slider (groove or handle) belongs to the slider, never the row."""
        origin = self._slider.mapTo(self._row, self._slider.rect().topLeft())
        area = self._slider.rect().translated(origin).adjusted(-4, -4, 4, 4)
        return area.contains(event.position().toPoint())

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            if self._on_slider(event):
                return False
            self._checkbox.click()
            return True
        return False


class _WheelStep(QObject):
    """One mouse-wheel notch moves a weight slider by exactly one tick (0.05), not Qt's three-line scroll step."""

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Wheel and isinstance(watched, QSlider):
            delta = event.angleDelta().y()
            if delta:
                watched.setValue(watched.value() + (1 if delta > 0 else -1))
            event.accept()
            return True
        return False


class _ClickToAdd(QObject):
    """Weights editor: a click (or a drag that is released) anywhere on a slider sets that weight and adds it."""

    HANDLE_MARGIN = 8  # px each end of the groove that the handle never reaches

    def __init__(self, parent: QObject, add: Callable[[], None]):
        super().__init__(parent)
        self._add = add
        self._down = False

    @classmethod
    def _value_at(cls, slider: QSlider, x: float) -> int:
        span = max(1, slider.width() - 2 * cls.HANDLE_MARGIN)
        share = min(1.0, max(0.0, (x - cls.HANDLE_MARGIN) / span))
        return slider.minimum() + round(share * (slider.maximum() - slider.minimum()))

    def eventFilter(self, watched, event):
        if not isinstance(watched, QSlider):
            return False
        kind = event.type()
        if kind == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            self._down = True
            watched.setValue(self._value_at(watched, event.position().x()))
            return True
        if kind == QEvent.Type.MouseMove and self._down:
            watched.setValue(self._value_at(watched, event.position().x()))
            return True
        if kind == QEvent.Type.MouseButtonRelease and self._down:
            self._down = False
            watched.setValue(self._value_at(watched, event.position().x()))
            self._add()
            return True
        return False


#: The picker hint value for a LoRA the selected DT+ key is not known to hold (see ``LoraAssetPanel.storage_marks``).
NOT_ON_KEY = "needs re-attach"


#: Status pill per family evidence: (pill text, state, hover explanation). Keys match the "(...)" source suffix that
#: ``LoraAssetPanel.family_labels`` appends to the family, or the whole label for the unknown cases.
_STATUS = {
    "file": ("file", "ok", "Family detected from the LoRA file's tensors when it was prepared."),
    "user selected": ("user", "ok", "You chose this family when preparing the LoRA."),
    "user selected, conflicts with file": (
        "user ≠ file",
        "warning",
        "You chose this family, but the file's tensors point to another one.",
    ),
    "unverified": ("unverified", "", "A receipt names this family from the backend, not checked against the file."),
    "provider": ("provider", "ok", "The backend's inventory gives this LoRA this architecture."),
    "catalogue": ("catalogue", "info", "The bundled catalogue lists this LoRA with this base model."),
    "historical": ("historical", "warning", "Previously prepared LoRA; DT+ availability will be checked at dispatch."),
    "cloud unconfirmed": (
        "unconfirmed",
        "warning",
        "Bundled LoRA not listed by DT+ Echo; availability is unconfirmed.",
    ),
    "shortcode": ("shortcode", "", "The family tag in the managed filename (_F1_, _ZiT_, _Kr2_...)."),
}
_UNKNOWN_STATUS = {
    "Unknown": (
        "unknown",
        "warning",
        "No receipt on this key, no provider architecture, no catalogue entry and no shortcode.",
    ),
    "Unknown (file unclassified)": (
        "unclassified",
        "warning",
        "A receipt exists, but no family could be found in the file.",
    ),
    "Unknown (conflicting receipts)": (
        "conflicting",
        "warning",
        "Receipts for this name disagree on the family and none is bound to it.",
    ),
}


def family_status(label: str) -> tuple[str, tuple[str, str, str] | None]:
    """Split a family label ("Z-Image (file)", "Unknown (file unclassified)") into the family and its status pill."""
    if label in _UNKNOWN_STATUS:
        return "Unknown", _UNKNOWN_STATUS[label]
    family, separator, rest = label.rpartition(" (")
    status = _STATUS.get(rest.removesuffix(")")) if separator else None
    return (family, status) if status else (label, None)


#: Fixed pill widths (px), so the status and "not on key" pills line up down the list.
STATUS_PILL_WIDTH = 84
KEY_PILL_WIDTH = 76


def format_weight(weight: float) -> str:
    """Shortest exact digits, at least one decimal (``1.0``, ``0.65``)."""
    text = f"{weight:g}"
    return text if "." in text or "e" in text else text + ".0"


@dataclass
class LoraSelectionCache:
    """Retain picker widgets independently of the selection applied by the caller."""

    editor: QWidget | None = None
    reopen: Callable | None = None
    apply_marks: Callable[[dict[str, str]], None] | None = None
    marks_token: object | None = None
    catalogue: set[str] = field(default_factory=set)


def edit_lora_selection(
    parent: QWidget,
    *,
    candidates: Sequence[str],
    selected: Sequence[LoRASelection],
    callback: Callable[[list[tuple[str, float]]], None],
    suggestions: dict[str, float | None] | None = None,
    families: dict[str, str] | None = None,
    marks: dict[str, str] | None = None,
    added_dates: dict[str, str] | None = None,
    sort_state: Path | None = None,
    title: str = "Edit LoRAs",
    hint: str | None = None,
    notice: str | None = None,
    multi_weight: bool = False,
    timing: PickerOpenTiming | None = None,
    catalogue_names: set[str] | None = None,
    cache_scope: str | None = None,
) -> Callable[[dict[str, str]], None]:
    """Show every offered LoRA with a checkbox and a 0.0–3.0 weight slider; Apply replaces the selection once.

    Selected LoRAs come first, checked, at their weights. Unchecked LoRAs start at 1.0. A loaded weight outside the
    slider range is kept exactly until its slider is moved. ``callback`` receives the checked (identifier, weight)
    pairs in effective execution order.

    With ``multi_weight`` each row also has a **+** that collects the slider's weight as a chip (click a chip to drop
    it; clicking or releasing a drag anywhere on the slider does the same); a checked LoRA then yields one pair per collected weight, or one at the slider's weight when none were added.
    """
    if timing is None and perf_enabled():
        timing = PickerOpenTiming()
    if timing is not None:
        surface = cache_scope or "other"
        timing.surface = surface if surface in ("generate", "queues", "workflows") else "other"
        timing.weight_mode = "multi" if multi_weight else "single"

    suggestions = suggestions or {}
    families = families or {}
    marks = marks or {}  # DT+ storage hint per LoRA; display only, never filters or blocks
    added_dates = added_dates or {}
    candidate_order = tuple(dict.fromkeys(name for name in candidates if name))
    window = parent.window()
    cache = None
    marks_token = object()
    if cache_scope is not None:
        # Share widgets across callers, but keep the two incompatible row shapes separate.
        caches = getattr(window, "_lora_selection_caches", None)
        if caches is None:
            caches = window._lora_selection_caches = {}
        cache = caches.setdefault(multi_weight, LoraSelectionCache())
        if catalogue_names is not None:
            # Replace only from the full provider catalogue, never from a filtered offer.
            cache.catalogue = set(catalogue_names)
        else:
            cache.catalogue.update(candidate_order)
        cache.marks_token = marks_token

    def deliver_marks(new_marks: dict[str, str]) -> None:
        # A late Generate response must not change a Picker now used by another surface.
        if cache is not None and cache.marks_token is marks_token and cache.apply_marks is not None:
            cache.apply_marks(new_marks)

    if cache is not None and cache.editor is not None and isValid(cache.editor):
        cache.reopen(
            title,
            hint,
            selected,
            candidate_order,
            suggestions,
            families,
            marks,
            added_dates,
            notice,
            sort_state,
            cache.catalogue,
            callback,
            timing,
        )
        return deliver_marks

    if timing is not None:
        timing.mark("editor_inputs")
    editor = _load("lora_selection_editor.ui", None)
    if timing is not None:
        timing.mark("editor_form")
    wheel_step = _WheelStep(editor)
    default_hint = editor.loraSelectionHint.text()
    base_hint = hint or default_hint

    def update_hint(current_notice: str | None) -> None:
        text = f"{base_hint}\n{current_notice}" if current_notice else base_hint
        if editor.loraSelectionHint.text() != text:
            editor.loraSelectionHint.setText(text)

    update_hint(notice)
    rows_layout = editor.loraSelectionRowsLayout
    if cache is not None:
        # Expose the rows' minimum height to the scroll area as each block arrives.
        rows_layout.setVerticalSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        # Keep spare height below the rows and keep the viewport width stable
        # when the first batch that needs a scrollbar arrives.
        rows_layout.setStretch(rows_layout.count() - 1, 1)
        editor.loraSelectionScroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    empty = editor.loraSelectionEmpty
    active_names = set(candidate_order) | {item.identifier for item in selected}
    label_counts = Counter(_display_label(name) for name in active_names)

    def shown(name: str) -> str:
        """The row's name: ShortName[Tag], with the filename added where two files would read the same."""
        label = _display_label(name)
        return f"{label} ({name})" if label_counts[label] > 1 else label

    weights: dict[str, float] = {}
    extra: dict[str, list[float]] = {}  # multi_weight: the weights collected per LoRA
    refresh_chips: dict[str, Callable[[], None]] = {}
    rows: dict[str, QWidget] = {}
    row_families: dict[str, str] = {}
    single_row_height = None
    pending: deque[str] = deque()
    visible_pending: set[str] = set()
    dates = {name: _date_value(value) for name, value in added_dates.items()}
    sort = editor.loraSelectionSort
    for index, (label, mode, description) in enumerate(SORT_CHOICES):
        sort.addItem(label, mode)
        sort.setItemData(index, description, Qt.ItemDataRole.ToolTipRole)
        sort.setItemData(index, description, Qt.ItemDataRole.AccessibleTextRole)
    if sort_state is not None:
        try:
            sort.setCurrentIndex(max(0, sort.findData(load_lora_picker_sort(sort_state))))
        except SettingsError:
            log.warning("LoRA picker sort preference could not be read.")

    if timing is not None:
        timing.mark("setup_and_sort_preference")

    def sorted_names(names) -> list[str]:
        mode = sort.currentData()
        ordered = sorted(
            names,
            key=lambda name: (_display_label(name).casefold(), name.casefold(), name),
            reverse=mode == "name_desc",
        )
        if mode in ("date_desc", "date_asc"):

            def date_key(name):
                value = dates.get(name)
                if value is None:
                    return True, 0.0
                return False, -value if mode == "date_desc" else value

            ordered.sort(key=date_key)
        return ordered

    row_rank: dict[str, int] = {}

    def refresh_row_ranks() -> list[str]:
        ordered = sorted_names(active_names)
        row_rank.clear()
        row_rank.update((name, index) for index, name in enumerate(ordered))
        return ordered

    def insert_unchecked_row(name: str, row: QWidget) -> None:
        # The last two layout entries are the empty-state label and the trailing spacer.
        # All existing rows are already ordered: checked first, then by the current rank.
        left, right = 0, rows_layout.count() - 2
        rank = row_rank[name]
        while left < right:
            index = (left + right) // 2
            existing = rows_layout.itemAt(index).widget()
            if existing.property("checkedSelection") or row_rank[existing.property("identifier")] < rank:
                left = index + 1
            else:
                right = index
        rows_layout.insertWidget(left, row)

    def reorder_rows() -> None:
        """Reconcile mounted rows on sort, selection or offer changes."""
        ordered = sorted_names(active_names & rows.keys())
        ordered.sort(key=lambda name: not rows[name].loraSelectionCheck.isChecked())
        for index, name in enumerate(ordered):
            row = rows[name]
            item = rows_layout.itemAt(index)
            if item is None or item.widget() is not row:
                rows_layout.insertWidget(index, row)

    def sort_changed(index: int) -> None:
        if index < 0:
            return
        sort.setToolTip(SORT_CHOICES[index][2])
        sort.setAccessibleDescription(SORT_CHOICES[index][2])
        reorder_rows()
        if pending:
            later = {name for name in pending if name not in visible_pending}
            pending.clear()
            if visible_pending:
                pending.extend(name for name in refresh_row_ranks() if name in visible_pending)
            pending.extend(sorted_names(later))
        if sort_state is not None:
            try:
                save_lora_picker_sort(sort_state, sort.currentData())
            except (SettingsError, OSError):
                log.warning("LoRA picker sort preference could not be saved.")

    current_order = list(dict.fromkeys(item.identifier for item in selected))

    def effective_names() -> list[str]:
        """Existing request order first; new selections follow candidate order."""
        return [
            name
            for name in dict.fromkeys((*current_order, *candidate_order, *rows))
            if name in active_names and name in rows and rows[name].loraSelectionCheck.isChecked()
        ]

    def update_order_summary() -> None:
        """Show effective execution order without using visual picker positions."""
        lines = []
        for index, name in enumerate(effective_names(), 1):
            values = extra.get(name)
            weights_for_name = values if values else [weights[name]]
            values_text = ", ".join(format_weight(v) for v in weights_for_name)
            lines.append(f"{index}. {shown(name)} @ {values_text}")
        editor.loraSelectionOrderSummary.setText("\n".join(lines) if lines else "No LoRAs selected")

    def update_count() -> None:
        count = sum(rows[name].loraSelectionCheck.isChecked() for name in active_names & rows.keys())
        editor.loraSelectionCount.setText(f"{count} selected")
        update_order_summary()
        reorder_rows()

    current_marks = dict(marks)

    def sync_pill(name: str) -> None:
        """A small amber pill marks only what the key does not hold; held LoRAs carry no extra text."""
        row = rows.get(name)
        if row is None:
            return
        wanted = current_marks.get(name) == NOT_ON_KEY
        row.findChild(QLabel, "loraKeyPill").setVisible(wanted)  # the slot stays, so the pills line up
        check = row.loraSelectionCheck
        family = family_status(families.get(name, "Unknown"))[0]
        check.setAccessibleName(
            f"Use {_display_label(name)}, family {family}" + (", not on the DT+ key" if wanted else "")
        )

    def update_row_family(name: str) -> None:
        row = rows[name]
        family = families.get(name, "Unknown")
        family_name, status = family_status(family)
        check = row.loraSelectionCheck
        label = shown(name) if status is not None else f"{shown(name)} · {family_name}"
        if check.text() != label:
            check.setText(label)
        if row_families.get(name) == family:
            return

        initialized = name in row_families
        row_families[name] = family
        pill = row.findChild(QLabel, "loraStatusPill")
        text, state, explanation = status or ("", "", "")
        old_state = pill.property("state")
        pill.setText(text)
        pill.setProperty("state", state)
        pill.setVisible(status is not None)
        pill.setToolTip(explanation)
        if initialized and state != old_state:
            pill.style().unpolish(pill)
            pill.style().polish(pill)
        sync_pill(name)

    def apply_marks(new: dict[str, str]) -> None:
        """Late storage hints (the key's stored list arrived while this editor was open)."""
        current_marks.clear()
        current_marks.update(new)
        for name in active_names:
            sync_pill(name)

    def add_row(
        name: str,
        *,
        checked: bool,
        weight: float,
        chips_to_load: Sequence[float] = (),
        top: bool = False,
        mount: bool = True,
        opening_timing: PickerOpenTiming | None = None,
    ) -> QWidget:
        nonlocal single_row_height
        form_started = monotonic_ns() if opening_timing is not None else 0
        row = _LoraSelectionRow(editor.loraSelectionRows)
        if opening_timing is not None:
            opening_timing.row_form_ns += monotonic_ns() - form_started
            opening_timing.rows_built += 1
        row.setProperty("identifier", name)
        check, slider, label = row.loraSelectionCheck, row.loraSelectionSlider, row.loraSelectionWeight
        for slot, (pill_text, pill_state, width) in enumerate(
            (("", "", STATUS_PILL_WIDTH), ("not on key", "warning", KEY_PILL_WIDTH))
        ):
            pill = QLabel(pill_text, row)
            pill.setObjectName("loraStatusPill" if slot == 0 else "loraKeyPill")
            pill.setProperty("state", pill_state)
            pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pill.setFixedWidth(width)
            policy = pill.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            pill.setSizePolicy(policy)
            pill.hide()
            row.loraSelectionRowLayout.insertWidget(1 + slot, pill)
        check.setChecked(checked)
        rows[name] = row
        update_row_family(name)

        def lead() -> str:
            suggestion = suggestions.get(name)
            text = f"{name}\nFamily: {family_status(families.get(name, 'Unknown'))[0]}"
            if current_marks.get(name) == NOT_ON_KEY:
                text += (
                    "\nNot on the selected DT+ key. It is restored automatically at generation and may use key storage."
                )
            return text + (f"\nCatalogue suggests weight {suggestion:g}." if suggestion is not None else "")

        weights[name] = weight
        row.metadata_hint = LoRAHover(
            row,
            lambda: [("LoRA metadata", (LoRASelection(name, weights[name]),))],
            detailed=True,
            descendants=True,
            lead=lead,  # the checkbox carries no tooltip of its own, so the card shows over it too
        )
        slider.setValue(max(slider.minimum(), min(slider.maximum(), round(weight * WEIGHT_STEPS))))
        slider.setAccessibleName(f"{_display_label(name)} weight")
        label.setText(format_weight(weight))

        def moved(value: int) -> None:
            weights[name] = round(value / WEIGHT_STEPS, 2)
            label.setText(format_weight(weights[name]))
            check.setChecked(True)  # weighing a LoRA means using it
            update_order_summary()

        slider.valueChanged.connect(moved)
        slider.installEventFilter(wheel_step)
        row.installEventFilter(_ToggleRow(row))
        if multi_weight:
            extra[name] = list(chips_to_load) if len(chips_to_load) > 1 else []
            row.loraSelectionAddWeightButton.setVisible(True)
            row.loraSelectionAddWeightButton.setAccessibleName(f"Add weight for {_display_label(name)}")

            def render_chips() -> None:
                host = row.loraSelectionWeightChipsHost
                chips = row.loraSelectionWeightChips
                for index in reversed(range(chips.count() - 1)):  # keep the trailing spacer
                    stale = chips.takeAt(index).widget()
                    if stale is not None:
                        stale.setParent(None)  # leave the row now, so it is not counted before deletion
                        stale.deleteLater()
                for index, value in enumerate(extra[name]):
                    chip = QPushButton(f"{format_weight(value)}  ×", host)
                    chip.setProperty("role", "valueChip")
                    chip.setMinimumHeight(CHIP_HEIGHT)  # the row would otherwise squeeze it to an empty bar
                    chip.setToolTip(f"Remove weight {format_weight(value)}")
                    chip.setAccessibleName(f"Remove weight {format_weight(value)} for {_display_label(name)}")
                    chip.clicked.connect(lambda _=False, i=index: drop(i))
                    chips.insertWidget(index, chip)
                host.setMinimumHeight(CHIP_HEIGHT + 2 if extra[name] else 0)
                host.setVisible(bool(extra[name]))

            def drop(index: int) -> None:
                del extra[name][index]
                if not extra[name]:
                    check.setChecked(False)  # dropping the last collected weight drops the LoRA
                render_chips()
                update_order_summary()

            def add_weight() -> None:
                if weights[name] not in extra[name]:
                    extra[name].append(weights[name])
                check.setChecked(True)
                render_chips()
                update_order_summary()

            row.loraSelectionAddWeightButton.clicked.connect(add_weight)
            slider.installEventFilter(_ClickToAdd(row, add_weight))
            refresh_chips[name] = render_chips
            render_chips()  # several loaded weights start as chips

        def toggle_row(checked: bool) -> None:
            row.setProperty("checkedSelection", checked)
            row.style().unpolish(row)
            row.style().polish(row)
            update_count()

        row.setProperty("checkedSelection", checked)
        if cache is not None and not multi_weight:
            # Multi-weight rows must grow when chips are added.
            if single_row_height is None:
                row.ensurePolished()
                single_row_height = max(row.sizeHint().height(), row.minimumSizeHint().height())
            row.setFixedHeight(single_row_height)
        check.toggled.connect(toggle_row)
        if mount and name in active_names:
            # Rows sit before the "no matches" label and the trailing spacer.
            rows_layout.insertWidget(0 if top else rows_layout.indexOf(empty), row)
        else:
            row.hide()
        return row

    def group_weights(selection: Sequence[LoRASelection]) -> dict[str, list[float]]:
        collected: dict[str, list[float]] = {}
        for item in selection:
            collected.setdefault(item.identifier, []).append(item.weight)
        return collected

    # Keep repeated weights in request order; the slider starts on the last one.
    current = group_weights(selected)
    for name in sorted_names(current):
        add_row(name, checked=True, weight=current[name][-1], chips_to_load=current[name], opening_timing=timing)
    if cache is None:
        for name in candidate_order:
            if name not in current:
                add_row(name, checked=False, weight=DEFAULT_WEIGHT, opening_timing=timing)

    def matches(name: str, needle: str) -> bool:
        return not needle or needle in name.casefold() or needle in families.get(name, "Unknown").casefold()

    shown_rows = 0

    def filter_rows(query: str = "") -> None:
        nonlocal shown_rows
        needle = query.casefold().strip()
        shown_rows = 0
        for name in active_names & rows.keys():
            visible = matches(name, needle)
            rows[name].setVisible(visible)
            shown_rows += visible
        empty.setText("No LoRA matches this search." if active_names else "No LoRAs offered for this checkpoint.")
        empty.setVisible(not shown_rows and not visible_pending)

    def add_custom() -> None:
        field = editor.loraSelectionCustomIdentifier
        name = field.text().strip()
        if not name:
            field.setFocus()
            return
        if name not in active_names:
            active_names.add(name)
            if visible_pending:
                refresh_row_ranks()
            label_counts[_display_label(name)] += 1
            if name in rows:  # Manual re-adds must not inherit hidden draft weights.
                drop_row(name)
        row = rows.get(name) or add_row(name, checked=True, weight=DEFAULT_WEIGHT, top=True)
        visible_pending.discard(name)
        row.loraSelectionCheck.setChecked(True)
        field.clear()
        editor.loraSelectionSearch.clear()
        filter_rows()
        update_count()
        editor.loraSelectionScroll.ensureWidgetVisible(row)

    if timing is not None:
        timing.mark("build_rows")

    panel = feedback(parent)

    def accept() -> None:
        if editor.loraSelectionCustomIdentifier.text().strip():
            add_custom()  # an identifier typed but not yet added is part of the selection
        # Visual sorting must never reorder existing effective requests or weights.
        chosen = [(name, value) for name in effective_names() for value in (extra.get(name) or [weights[name]])]
        panel.dismiss()
        callback(chosen)

    def enter() -> None:
        if editor.loraSelectionCustomIdentifier.hasFocus() and editor.loraSelectionCustomIdentifier.text().strip():
            add_custom()
        else:
            accept()

    sort.setToolTip(SORT_CHOICES[sort.currentIndex()][2])
    sort.setAccessibleDescription(SORT_CHOICES[sort.currentIndex()][2])
    sort.currentIndexChanged.connect(sort_changed)
    editor.loraSelectionSearch.textChanged.connect(filter_rows)
    editor.loraSelectionCustomAddButton.clicked.connect(add_custom)
    for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
        shortcut = QShortcut(QKeySequence(key), editor)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(enter)
    spinner = _SpinningRing(editor.loraSelectionLoading) if cache is not None else None
    if spinner is not None:
        editor.loraSelectionLoadingLayout.insertWidget(0, spinner)
    builder = QTimer(editor)
    builder.setSingleShot(True)
    build_timing = None
    visible_logged = False

    def show_loading(loading: bool) -> None:
        editor.loraSelectionLoading.setVisible(loading)
        if spinner is not None:
            if loading:
                spinner.timer.start()
            else:
                spinner.timer.stop()

    def set_pending(known_names: set[str], opening_timing: PickerOpenTiming | None) -> None:
        nonlocal build_timing, visible_logged
        builder.stop()
        build_timing = opening_timing
        visible_pending.clear()
        visible_pending.update(active_names - rows.keys())
        pending.clear()
        if visible_pending:
            pending.extend(name for name in refresh_row_ranks() if name in visible_pending)
        pending.extend(sorted_names(known_names - active_names - rows.keys()))
        visible_logged = not visible_pending
        loading = editor.loraSelectionLoading
        policy = loading.sizePolicy()
        policy.setRetainSizeWhenHidden(bool(visible_pending))
        loading.setSizePolicy(policy)
        show_loading(bool(visible_pending))

    def log_visible_ready() -> None:
        if build_timing is not None:
            measurement(
                log,
                "ui.lora_picker_visible_ready",
                **build_timing.context(),
                elapsed_ms=(monotonic_ns() - build_timing.started_ns) / 1_000_000,
                rows=len(active_names),
                rows_built=build_timing.rows_built,
            )

    def log_pool_ready() -> None:
        nonlocal build_timing
        if build_timing is not None:
            measurement(
                log,
                "ui.lora_picker_pool_ready",
                **build_timing.context(),
                elapsed_ms=(monotonic_ns() - build_timing.started_ns) / 1_000_000,
                cached_rows=len(rows),
                rows_built=build_timing.rows_built,
            )
            build_timing = None

    def build_slice() -> None:
        nonlocal visible_logged, build_timing, shown_rows
        if not editor.isVisible():
            show_loading(False)
            build_timing = None
            return
        batch: list[tuple[str, QWidget]] = []
        visible_batch = bool(visible_pending)
        for _ in range(ROW_BATCH_SIZE):
            if not pending or (visible_batch and not visible_pending):
                break
            name = pending.popleft()
            if name not in rows:
                row = add_row(name, checked=False, weight=DEFAULT_WEIGHT, mount=False, opening_timing=build_timing)
                if name in active_names:
                    batch.append((name, row))
            visible_pending.discard(name)

        visible_ready = not visible_pending and not visible_logged
        if batch or visible_ready:
            host = editor.loraSelectionRows
            scroll_bar = editor.loraSelectionScroll.verticalScrollBar()
            position = scroll_bar.value()
            updates = host.updatesEnabled()
            host.setUpdatesEnabled(False)
            try:
                needle = editor.loraSelectionSearch.text().casefold().strip()
                for name, row in batch:
                    insert_unchecked_row(name, row)
                    visible = matches(name, needle)
                    row.setVisible(visible)
                    shown_rows += visible
                if visible_ready:
                    visible_logged = True
                    show_loading(False)
                    empty.setVisible(not shown_rows)
                rows_layout.activate()
                scroll_bar.setValue(position)
            finally:
                host.setUpdatesEnabled(updates)

        if visible_ready:
            log_visible_ready()
        if pending:
            builder.start(0)
        else:
            log_pool_ready()

    builder.timeout.connect(build_slice)
    if cache is not None:
        set_pending(cache.catalogue, timing)
    filter_rows()
    update_count()

    def show_picker(opening_timing: PickerOpenTiming | None) -> None:
        scroll = editor.loraSelectionScroll
        content = editor.loraSelectionRows.sizeHint().height() + 2 * scroll.frameWidth()
        limit = max(MIN_LIST_HEIGHT, int(window.height() * LIST_HEIGHT_SHARE))
        scroll.setMinimumHeight(limit if visible_pending else min(content, limit))
        if opening_timing is not None:
            opening_timing.mark("filter_sort_and_layout")
        if cache is None:
            panel.editor(title, editor, "Apply", accept, primary=True)
        else:
            panel.editor(title, editor, "Apply", accept, primary=True, retain=True)
            scroll.verticalScrollBar().setValue(0)
        editor.loraSelectionSearch.setFocus()
        if opening_timing is not None:
            opening_timing.mark("mount_and_focus")
            viewport = scroll.viewport()
            previous = getattr(editor, "_picker_first_paint", None)
            if previous is not None and isValid(previous):
                viewport.removeEventFilter(previous)
                previous.deleteLater()
            editor._picker_first_paint = _PickerFirstPaint(viewport, opening_timing, len(active_names), len(rows))
        if visible_logged:
            log_visible_ready()
        if pending:
            builder.start(0)
        else:
            log_pool_ready()

    def drop_row(name: str) -> None:
        stale = rows.pop(name)
        rows_layout.removeWidget(stale)
        stale.hide()
        stale.deleteLater()
        del weights[name]
        del row_families[name]
        if multi_weight:
            del extra[name]
            del refresh_chips[name]

    def reopen(
        new_title,
        new_hint,
        selection,
        new_candidates,
        new_suggestions,
        new_families,
        new_marks,
        new_dates,
        new_notice,
        new_sort_state,
        known_names,
        new_callback,
        opening_timing,
    ) -> None:
        nonlocal callback, candidate_order, suggestions, families, dates, label_counts, title, base_hint, sort_state
        callback = new_callback
        sort_state = new_sort_state
        title, base_hint = new_title, new_hint or default_hint
        candidate_order = new_candidates
        suggestions, families = new_suggestions, new_families
        if opening_timing is not None:
            opening_timing.cache_hit = True  # editor reused; rows_built reports partial misses
            opening_timing.mark("cache_lookup")
        requested = group_weights(selection)
        current_order[:] = requested
        ordered_names = tuple(dict.fromkeys((*requested, *candidate_order)))
        offered = set(ordered_names)
        if opening_timing is not None:
            opening_timing.reused_rows = len(offered & rows.keys())
        visibility_changed = active_names != offered
        for name in (active_names - offered) & rows.keys():
            row = rows[name]
            rows_layout.removeWidget(row)
            row.hide()
        active_names.clear()
        active_names.update(offered)
        label_counts = Counter(_display_label(name) for name in offered)
        allowed = offered | known_names
        for name in rows.keys() - allowed:
            drop_row(name)

        new_date_values = {name: _date_value(value) for name, value in new_dates.items()}
        reorder = visibility_changed or (
            sort.currentData() in ("date_desc", "date_asc")
            and any(dates.get(name) != new_date_values.get(name) for name in offered)
        )
        dates = new_date_values
        update_hint(new_notice)
        for name in sorted_names(requested):
            if name not in rows:
                add_row(
                    name,
                    checked=True,
                    weight=requested[name][-1],
                    chips_to_load=requested[name],
                    opening_timing=opening_timing,
                )
                reorder = True
        if opening_timing is not None:
            opening_timing.mark("reconcile_catalogue_rows")

        if sort_state is not None:
            try:
                index = max(0, sort.findData(load_lora_picker_sort(sort_state)))
                if index != sort.currentIndex():
                    with QSignalBlocker(sort):
                        sort.setCurrentIndex(index)
                    sort.setToolTip(SORT_CHOICES[index][2])
                    sort.setAccessibleDescription(SORT_CHOICES[index][2])
                    reorder = True
            except SettingsError:
                log.warning("LoRA picker sort preference could not be read.")
        set_pending(known_names, opening_timing)
        for name in ordered_names:
            row = rows.get(name)
            if row is None:
                continue
            check, slider = row.loraSelectionCheck, row.loraSelectionSlider
            update_row_family(name)
            checked = name in requested
            if check.isChecked() != checked:
                with QSignalBlocker(check):
                    check.setChecked(checked)
                row.setProperty("checkedSelection", checked)
                row.style().unpolish(row)
                row.style().polish(row)
                reorder = True
            applied = requested.get(name, [])
            if multi_weight:
                applied_chips = applied if len(applied) > 1 else []
                if extra[name] != applied_chips:
                    extra[name] = list(applied_chips)
                    refresh_chips[name]()
            weight = applied[-1] if applied else DEFAULT_WEIGHT
            if weights[name] != weight:
                weights[name] = weight
                with QSignalBlocker(slider):
                    slider.setValue(max(slider.minimum(), min(slider.maximum(), round(weight * WEIGHT_STEPS))))
                row.loraSelectionWeight.setText(format_weight(weight))

        if visibility_changed or current_marks != new_marks:
            apply_marks(new_marks)
        editor.loraSelectionCustomIdentifier.clear()
        if editor.loraSelectionSearch.text():
            editor.loraSelectionSearch.clear()  # existing signal clears the filter
        elif visibility_changed or visible_pending:
            filter_rows()
        editor.loraSelectionCount.setText(f"{len(requested)} selected")
        update_order_summary()
        if reorder:
            reorder_rows()
        if opening_timing is not None:
            opening_timing.mark("restore_cached_rows")
        show_picker(opening_timing)

    show_picker(timing)
    if cache is not None:
        cache.editor = editor
        cache.reopen = reopen
        cache.apply_marks = apply_marks
        return deliver_marks
    return apply_marks
