"""Synthetic Results and LoRAs-to-test fixtures for the native design review."""

from PySide6.QtCore import QLineF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter
from PySide6.QtWidgets import (
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from dtflow.ui.theme import load_tokens

FOLLOWUP_STATES = {
    "lora-study-refine-running": "running",
    "lora-study-refine-failed": "failed",
    "lora-study-refine-ready": "ready",
}

# One fixture per distinct readiness outcome; buttons are projections, not dispatch controls.
GROUPS = (
    ("Ready to vote", (("demo-paper-grain", "Vote on saved images", (), "Sweet spot · 0.5"),)),
    ("Batch follow-up", (("demo-soft-light", "View in Queues", (), "2 of 3 variants ready"),)),
    (
        "Images needed",
        (
            ("demo-film-grain", "View commands", (), "Estimated Sweet Spot · 0.2"),
            ("demo-ink-outline", "Find missing images", ("Plan refinement grid",), "Sweet spot not established yet."),
            ("demo-edge-contrast", "Check for saved images", (), "The proposed interval is already narrow."),
        ),
    ),
    ("Blocked", (("demo-color-wash", "", (), "Generation unavailable for this recorded engine."),)),
    (
        "No further comparison",
        (("demo-soft-glow", "", ("Explore a boundary", "Plan refinement grid"), "Sweet spot · 0.8"),),
    ),
)
CASES = (
    ("demo-07", "7", "demo-paper-grain", "2", "1 / 0.5 / 0", "0.5", "1", "Before reveal · Different images"),
    ("demo-03", "3", "demo-paper-grain", "1", "0.8 / 0.5 / Removed", "0.5", "0.5", "Before reveal · Same image"),
    ("demo-02", "2", "demo-soft-glow", "0", "0.8 / 0", "0.8", "None visible", "Before reveal · Not two image choices"),
)


def _label(text, role=None):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    if role:
        label.setProperty("textRole", role)
    return label


def _button(text, *, primary=False):
    button = QPushButton(text)
    if primary:
        button.setProperty("role", "primary")
    return button


def _row(layout):
    row = QHBoxLayout()
    layout.addLayout(row)
    return row


def _adjacent_combo(row, title, values):
    label = _label(title)
    combo = QComboBox()
    combo.addItems(values)
    label.setBuddy(combo)
    row.addWidget(label)
    row.addWidget(combo)
    return combo


def _scroll(layout):
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    content = QWidget()
    column = QVBoxLayout(content)
    scroll.setWidget(content)
    layout.addWidget(scroll, 1)
    return scroll, column


def _table(column, title, headers, rows):
    column.addWidget(_label(title, "section"))
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
    table.verticalHeader().setDefaultSectionSize(22)
    table.verticalHeader().hide()
    table.horizontalHeader().setFixedHeight(24)
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    column.addWidget(table)
    _fill_table(table, rows)
    return table


def _fill_table(table, rows):
    table.setRowCount(len(rows))
    table.setFixedHeight(32 + 22 * max(1, len(rows)))
    table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            table.setItem(i, j, QTableWidgetItem(value))


def _accepted_bands(points, lane):
    bands = []
    current = None
    for point in points:
        weight, grade = point[0], point[lane]
        if grade == "pass":
            if current is None:
                current = [weight, weight]
                bands.append(current)
            else:
                current[1] = weight
        elif grade in {"fail", "uncertain"}:
            current = None
    return bands


def _mix(first, second, share):
    return QColor.fromRgbF(
        *(a * share + b * (1 - share) for a, b in zip(first.getRgbF()[:3], second.getRgbF()[:3], strict=True))
    )


class _WeightEvidence(QWidget):
    """The pilot's two lanes, with explicit synthetic direct and Discovery signals."""

    def __init__(self, *, has_sweet_spot):
        super().__init__()
        self.setFixedHeight(100)
        tokens = load_tokens()
        self._colors = {
            key: QColor(tokens[f"color.{key}"])
            for key in (
                "ratingFidelity5",
                "ratingFidelitySplit",
                "ratingQuality2",
                "ratingQuality4",
                "ratingQuality5",
                "ratingQualitySplit",
                "error",
                "secondary",
            )
        }
        points = (
            (0, "pass", None),
            (0.2, "pass", None),
            (0.5, "pass", "pass" if has_sweet_spot else None),
            (0.65, "pass", "pass" if has_sweet_spot else None),
            (0.75, None, None),
            (0.8, None, None),
            (0.95, "fail", None),
            (1, "fail", "pass"),
        )
        self._prompt = _accepted_bands(points, 1)
        self._effect = _accepted_bands(points, 2)
        self._overlap = [
            (max(a, c), min(b, d)) for a, b in self._prompt for c, d in self._effect if max(a, c) <= min(b, d)
        ]
        self._ticks = [weight for weight, prompt, effect in points if prompt is not None or effect is not None]
        self.setAccessibleName("Controlled LoRA weight evidence")
        direct_effect = "0.5 to 1" if has_sweet_spot else "1 only"
        overlap = "0.5 to 0.65" if has_sweet_spot else "none"
        self.setAccessibleDescription(
            f"Prompt match confirmed from 0 to 0.65. LoRA effect confirmed at {direct_effect}. "
            f"Direct overlap: {overlap}. Estimated sweet spot: 0.8."
        )
        self.setToolTip(
            "Blue halo: prompt preference. Lavender: visible companion effect. "
            "Plum: companions preserved. Narrow halo: estimated sweet spot. Solid bands: direct refinement."
        )

    def paintEvent(self, _event):
        c = self._colors
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            start, end = 140.0, float(max(141, self.width() - 15))

            def x(weight):
                return start + (end - start) * weight / 1.5

            def halos(y, height, opacity, signals):
                # Compose within each lane before dimming it as a group, as in the pilot.
                layer = QImage(self.width(), height, QImage.Format.Format_ARGB32_Premultiplied)
                layer.fill(Qt.GlobalColor.transparent)
                overlay = QPainter(layer)
                try:
                    for weight, count, color, stops, falloff in signals:
                        if weight in stops:
                            continue
                        low = max(0, weight - 0.15, *(stop for stop in stops if stop < weight))
                        high = min(1.5, weight + 0.15, *(stop for stop in stops if stop > weight))
                        center = QColor(color)
                        center.setAlphaF(1 - falloff**count)
                        clear = QColor(color)
                        clear.setAlpha(0)
                        gradient = QLinearGradient(x(low), 0, x(high), 0)
                        gradient.setColorAt(0, clear)
                        gradient.setColorAt((weight - low) / (high - low), center)
                        gradient.setColorAt(1, clear)
                        overlay.fillRect(QRectF(x(low), 0, x(high) - x(low), height), gradient)
                finally:
                    overlay.end()
                painter.save()
                painter.setOpacity(opacity)
                painter.drawImage(0, y, layer)
                painter.restore()

            band_height, overlap_height = 34, 10
            prompt_y, effect_y = 0, band_height - overlap_height
            for title, y, color in (
                ("Prompt match", prompt_y, c["ratingFidelitySplit"]),
                ("LoRA effect", effect_y, c["ratingQualitySplit"]),
            ):
                painter.setPen(color)
                painter.drawText(QRectF(0, y, start - 8, band_height), Qt.AlignmentFlag.AlignVCenter, title)

            blue = c["ratingFidelity5"]
            lavender = _mix(c["ratingQuality5"], c["ratingFidelitySplit"], 0.7)
            plum = _mix(c["ratingQuality2"], c["error"], 0.6)
            estimated = _mix(blue, c["ratingQualitySplit"], 0.4)
            halos(prompt_y, band_height, 0.55, ((0.8, 3, blue, (0.95,), 0.5),))
            halos(
                effect_y,
                band_height,
                0.55,
                (
                    (0.8, 2, lavender, (0.95,), 0.35),
                    (0.5, 2, plum, (0.65,), 0.35),
                ),
            )
            halos(effect_y, overlap_height, 0.35, ((0.8, 3, estimated, (0.95,), 0.5),))

            painter.setPen(Qt.PenStyle.NoPen)
            for bands, y, height, color, radius in (
                (self._prompt, prompt_y, band_height, blue, 6),
                (self._effect, effect_y, band_height, c["ratingQuality4"], 6),
                (self._overlap, effect_y, overlap_height, _mix(c["ratingFidelitySplit"], c["ratingQuality5"], 0.35), 0),
            ):
                painter.setBrush(color)
                for low, high in bands:
                    left = x(low) - 5 if low == high else x(low)
                    width = 10 if low == high else x(high) - left
                    painter.drawRoundedRect(QRectF(left, y, width, height), radius, radius)

            axis = effect_y + band_height + 10
            painter.setPen(c["secondary"])
            painter.drawLine(QLineF(start, axis, end, axis))
            right = -1.0
            for weight in self._ticks:
                at = x(weight)
                painter.drawLine(QLineF(at, axis - 3, at, axis + 4))
                label = str(weight)
                width = painter.fontMetrics().horizontalAdvance(label) + 4
                left = at - width / 2
                if left >= right:
                    painter.drawText(QRectF(left, axis + 5, width, 18), Qt.AlignmentFlag.AlignCenter, label)
                    right = left + width
        finally:
            painter.end()


def _target_card(parent, item, category, mount, activate, *, open_details=False, show_evidence=True):
    name, action, extras, verdict = item
    card = QGroupBox()
    card.setProperty("role", "sectionCard")
    card.setAccessibleName(name)
    column = QVBoxLayout(card)
    column.setContentsMargins(16, 12, 16, 12)
    header = _row(column)
    header.addWidget(_label(name, "section"))
    header.addWidget(_label(category, "caption"))
    header.addStretch()

    def add_action(text):
        button = _button(text, primary=text == "Vote on saved images")
        button.setAccessibleName(f"{text}: {name}")
        button.clicked.connect(lambda: activate(text, name))
        header.addWidget(button)

    if action:
        add_action(action)
    for extra in extras:
        add_action(extra)
    column.addWidget(_label("Demo checkpoint · With demo-ink-outline", "caption"))
    column.addWidget(_label(verdict, "section"))
    if show_evidence:
        column.addWidget(_WeightEvidence(has_sweet_spot=verdict.startswith("Sweet spot ·")))
        column.addWidget(
            _label(
                "Solid: confirmed · Shared band: directly confirmed for both · Halos: Discovery evidence · Ticks: judged weights",
                "caption",
            )
        )
        column.addWidget(_label("Removed (not zero) · Prompt: pass · Effect: not judged", "caption"))
    details = _button("LoRA details")
    details.setCheckable(True)
    detail = QWidget()
    evidence = QVBoxLayout(detail)
    evidence.setContentsMargins(0, 0, 0, 0)
    evidence.setSpacing(3)
    evidence.addWidget(_label(f"LoRA identifier: {name} · Case ID: demo-07 · Companion stack: demo-ink-outline @ 0.7"))
    if show_evidence:
        evidence.addWidget(_label("Discovery estimates and vote provenance", "section"))
        evidence.addWidget(_label("Weight 0.8 · demo context · Prompt: vote 12 / B · Visible companion: vote 13 / B"))
        _table(
            evidence,
            "Vote evidence",
            ("Scope", "Criterion", "Weight", "Result", "Case", "Output"),
            (
                ("All offered images", "Prompt match", "0.5", "Pass", "demo-07", "B"),
                ("All offered images", "Companion effects", "0.5", "Pass", "demo-07", "B"),
                ("Attributed to this LoRA", "Companions preserved", "0.5", "Pass", "demo-07", "B"),
            ),
        )
        evidence.addWidget(_label("Recorded settings · demo checkpoint · seed 42 · companion fixed", "caption"))
    detail.setVisible(open_details)
    details.setChecked(open_details)
    details.toggled.connect(detail.setVisible)
    column.addWidget(details, alignment=Qt.AlignmentFlag.AlignLeft)
    column.addWidget(detail)
    parent.insertWidget(mount, card)
    return card


def _refine_plan(stack, results, start_state, submit_preview):
    plan = QWidget()
    stack.addWidget(plan)
    column = QVBoxLayout(plan)
    header = _row(column)
    title = _label("", "section")
    header.addWidget(title, 1)
    back = _button("Back to Results")
    header.addWidget(back)
    back.clicked.connect(lambda: stack.setCurrentWidget(results))
    column.addWidget(_label("Synthetic preview · no images will be submitted", "caption"))
    column.addWidget(_label("Saved images", "section"))
    column.addWidget(_label("One saved image found; another weight is needed."))
    for name, message in (
        ("Weight 0.5 · Image ready", "Verified synthetic saved image linked."),
        ("Weight 0.8 · Not linked", "No matching saved image. Generate the missing variant or check again."),
    ):
        card = QGroupBox()
        card.setProperty("role", "sectionCard")
        card_column = QVBoxLayout(card)
        card_column.setContentsMargins(16, 12, 16, 12)
        card_column.addWidget(_label(name, "section"))
        card_column.addWidget(_label(message))
        column.addWidget(card)
    actions = _row(column)
    generate = _button("Generate 1 missing image", primary=True)
    in_batch = _button("Add comparison to batch")
    check = _button("Check for saved images")
    for button in (generate, in_batch, check):
        actions.addWidget(button)
    actions.addStretch()

    confirmation = QWidget()
    confirms = QVBoxLayout(confirmation)
    confirms.setContentsMargins(0, 0, 0, 0)
    confirms.addWidget(_label("DT+ Cloud · 1 image · parallelism up to 2. Uses DT+ credits."))
    confirms.addWidget(
        _label(
            "If DT+ confirms a required LoRA is missing, DTFlow can upload its verified exact local copy. "
            "Only an image proven not to have started can resume once after restoration.",
            "caption",
        )
    )
    weight = _label("")
    confirms.addWidget(weight)
    cancel = _button("Cancel confirmation")
    confirms.addWidget(cancel, alignment=Qt.AlignmentFlag.AlignLeft)
    column.addWidget(confirmation)
    status = _label("", "caption")
    column.addWidget(status)
    column.addStretch()
    confirming = False

    def set_confirmation(active):
        nonlocal confirming
        confirming = active
        generate.setText("Confirm generation · 1 image" if active else "Generate 1 missing image")
        confirmation.setVisible(active)

    def toggle():
        if confirming:
            set_confirmation(False)
            submit_preview()
        else:
            set_confirmation(True)

    def show(target, confirm=False):
        title.setText(f"Refine weight · {target}")
        weight.setText(f"{target} · weight 0.8")
        status.clear()
        set_confirmation(confirm)
        stack.setCurrentWidget(plan)

    generate.clicked.connect(toggle)
    cancel.clicked.connect(lambda: set_confirmation(False))
    in_batch.clicked.connect(lambda: status.setText("Synthetic preview · comparison added to the draft batch."))
    check.clicked.connect(lambda: status.setText("Synthetic preview · the 0.8 variant is still missing."))
    set_confirmation(False)
    if start_state in {"lora-study-refine-missing", "lora-study-generation-confirmation"}:
        show("demo-ink-outline", start_state == "lora-study-generation-confirmation")
    return show


def _follow_up(stack, results, open_queues):
    page = QWidget()
    stack.addWidget(page)
    column = QVBoxLayout(page)
    header = _row(column)
    header.addWidget(_label("Refine weight · demo-soft-light", "section"), 1)
    back = _button("Back to Results")
    header.addWidget(back)
    back.clicked.connect(lambda: stack.setCurrentWidget(results))
    column.addWidget(_label("Synthetic preview · no images will be submitted", "caption"))
    card = QGroupBox()
    card.setProperty("role", "sectionCard")
    details = QVBoxLayout(card)
    details.setContentsMargins(16, 12, 16, 12)
    status = _label("", "section")
    explanation = _label("")
    details.addWidget(status)
    details.addWidget(explanation)
    actions = _row(details)
    view = _button("View in Queues")
    vote = _button("Vote on ready refinement", primary=True)
    view.clicked.connect(open_queues)
    vote.clicked.connect(lambda: explanation.setText("Synthetic preview · ready for blind voting."))
    actions.addWidget(view)
    actions.addWidget(vote)
    actions.addStretch()
    column.addWidget(card)
    column.addStretch()

    def show(state):
        title, detail = {
            "running": ("2 of 3 variants ready", "1 image is running. Follow generation in the activity bar below."),
            "failed": ("2 of 3 variants ready · 1 failed", "Review the failure or retry the image in Queues."),
            "ready": ("3 of 3 variants ready", "All variants are saved. The comparison is ready for blind voting."),
        }[state]
        status.setText(title)
        explanation.setText(detail)
        vote.setVisible(state == "ready")
        stack.setCurrentWidget(page)

    return show


def preview_results(page, state, *, open_queues, show_progress):
    stack = QStackedWidget(page)
    page.layout().addWidget(stack)
    results = QWidget()
    stack.addWidget(results)
    layout = QVBoxLayout(results)
    follow_up = _follow_up(stack, results, open_queues)

    def simulate_submission():
        follow_up("running")
        show_progress()

    plan = _refine_plan(stack, results, state, simulate_submission)
    if state in FOLLOWUP_STATES:
        follow_up(FOLLOWUP_STATES[state])
    header = _row(layout)
    header.addWidget(_label("LoRA weight evidence", "section"), 1)
    order = _adjacent_combo(header, "Order", ("Analysis priority", "Alphabetical (A–Z)"))
    queues = _button("View Queues")
    queues.clicked.connect(open_queues)
    refresh = _button("Refresh")
    header.addWidget(queues)
    header.addWidget(refresh)
    note = _label("Synthetic preview · no saved sessions or provider activity", "caption")
    layout.addWidget(note)
    refresh.clicked.connect(lambda: note.setText("Synthetic preview · results refreshed"))
    scroll, body = _scroll(layout)
    cards = QWidget()
    card_layout = QVBoxLayout(cards)
    body.addWidget(cards)
    expand_card = state == "lora-study-results-card-detail"
    compact = state == "lora-study-results-compact"
    action_review = state == "lora-study-results-actions" or compact
    grouped = [(category, item) for category, items in GROUPS for item in items]
    if compact:
        # Keep the two multi-action cards and the no-action blocked case in-frame.
        grouped.sort(key=lambda pair: (not pair[1][2], pair[0] != "Blocked"))

    def activate(action, target):
        if action in {"Find missing images", "Check for saved images"}:
            plan(target)
        elif action == "View in Queues":
            open_queues()
        else:
            note.setText(f"Synthetic preview · {action}: {target}")

    rendered = [
        (
            category,
            item[0],
            _target_card(
                card_layout,
                item,
                category,
                i,
                activate,
                open_details=expand_card and not i,
                show_evidence=not action_review,
            ),
        )
        for i, (category, item) in enumerate(grouped)
    ]

    def reorder(index):
        items = sorted(rendered, key=lambda item: item[1]) if index else rendered
        for position, (_, _, card) in enumerate(items):
            card_layout.removeWidget(card)
            card_layout.insertWidget(position, card)

    order.currentIndexChanged.connect(reorder)

    details_button = _button("Session details")
    details_button.setCheckable(True)
    body.addWidget(details_button, alignment=Qt.AlignmentFlag.AlignLeft)
    details = QWidget()
    detail_column = QVBoxLayout(details)
    body.addWidget(details)
    details_button.toggled.connect(details.setVisible)
    detail_column.addWidget(
        _label("Completed before reveal: 12 · Other completed: 2 · Partial: 1 · Opened without an answer: 3")
    )
    detail_column.addWidget(_label("Blind comparisons · exact weight: 9 · relaxed weight: 2 · stack: 1"))
    detail_column.addWidget(_label("Legacy preference agreement · 4 same image / 3 different · 5 without two choices"))
    _table(
        detail_column,
        "Triplet · Highest / Lighter / Zero",
        ("Choice", "Prompt fidelity", "Companion effects"),
        (("Highest", "3 / 7", "2 / 7"), ("Lighter", "3 / 7", "4 / 7"), ("Zero", "1 / 7", "1 / 7")),
    )
    _table(
        detail_column,
        "Discovery selections · cases completed before reveal",
        ("Criterion", "Set answers", "Image judgments", "Pass", "Fail"),
        (("Prompt match", "4", "16", "10", "6"), ("Companion effects", "4", "16", "9", "7")),
    )
    detail_column.addWidget(_label("Completed cases · disagreements first", "section"))
    filters = _row(detail_column)
    target = _adjacent_combo(filters, "Target LoRA", ("All targets", "demo-paper-grain", "demo-soft-glow"))
    companions = _adjacent_combo(filters, "Active companions", ("Any count", "0", "1", "2"))
    filters.addStretch()
    counts = _label("", "caption")
    detail_column.addWidget(counts)
    completed = _table(
        detail_column,
        "Saved answers",
        (
            "Case ID",
            "Queue position",
            "Target LoRA",
            "Active companions",
            "Tested weights",
            "Prompt fidelity",
            "Companion effects",
            "Sample / comparison",
        ),
        CASES,
    )

    def filter_cases():
        rows = [
            row
            for row in CASES
            if (not target.currentIndex() or row[2] == target.currentText())
            and (not companions.currentIndex() or row[3] == companions.currentText())
        ]
        _fill_table(completed, rows)
        counts.setText(f"Showing {len(rows)} of {len(rows)} completed cases.")

    target.currentIndexChanged.connect(filter_cases)
    companions.currentIndexChanged.connect(filter_cases)
    filter_cases()
    filtered = state == "lora-study-results-filtered"
    details.setVisible(filtered)
    details_button.setChecked(filtered)
    if filtered:
        target.setCurrentIndex(1)
        companions.setCurrentIndex(3)
    body.addStretch()
    return scroll, filtered


def preview_targets(page):
    layout = page.layout()
    layout.addWidget(_label("LoRAs to test", "section"))
    layout.addWidget(
        _label("Unchecked LoRAs are excluded as targets and companions. Their votes are kept, but do not count.")
    )
    filter_row = _row(layout)
    label = _label("Filter LoRA names")
    search = QLineEdit("demo-")
    label.setBuddy(search)
    filter_row.addWidget(label)
    filter_row.addWidget(search, 1)
    check_all, uncheck_all = _button("Check all"), _button("Uncheck all")
    filter_row.addWidget(check_all)
    filter_row.addWidget(uncheck_all)
    choices = QListWidget()
    choices.setAccessibleName("Available LoRAs")
    layout.addWidget(choices, 1)
    names = sorted(item[0] for _, items in GROUPS for item in items)
    baseline = {name: not name.endswith("wash") for name in names}
    for name in names:
        item = QListWidgetItem(name, choices)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Checked if baseline[name] else Qt.CheckState.Unchecked)
    status = _label("", "caption")
    layout.addWidget(status)
    actions = _row(layout)
    apply, reset = _button("Apply selection", primary=True), _button("Reset changes")
    actions.addWidget(apply)
    actions.addWidget(reset)
    actions.addStretch()

    def current():
        return {name: choices.item(i).checkState() == Qt.CheckState.Checked for i, name in enumerate(names)}

    def sync():
        shown = 0
        for i, name in enumerate(names):
            visible = search.text().casefold() in name.casefold()
            choices.item(i).setHidden(not visible)
            shown += visible
        checked = current()
        status.setText(f"{sum(checked.values())} of {len(names)} selected · {shown} shown")
        apply.setEnabled(checked != baseline)
        reset.setEnabled(checked != baseline)

    def set_checked(value):
        choices.blockSignals(True)
        try:
            for i, name in enumerate(names):
                checked = value if value is not None else baseline[name]
                choices.item(i).setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        finally:
            choices.blockSignals(False)
        sync()

    def apply_preview():
        baseline.update(current())
        sync()

    choices.itemChanged.connect(sync)
    search.textChanged.connect(sync)
    check_all.clicked.connect(lambda: set_checked(True))
    uncheck_all.clicked.connect(lambda: set_checked(False))
    reset.clicked.connect(lambda: set_checked(None))
    apply.clicked.connect(apply_preview)
    choices.item(1).setCheckState(Qt.CheckState.Unchecked)
    sync()
