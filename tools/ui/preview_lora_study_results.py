"""Synthetic Results and LoRAs-to-test fixtures for the native design review."""

from PySide6.QtCore import QLineF, QRectF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter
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

from dtflow.ui.rating_charts import palette

# One fixture per distinct readiness outcome; buttons are projections, not dispatch controls.
GROUPS = (
    ("Ready to vote", (("demo-paper-grain", "Vote on saved images", (), "Sweet spot · 0.5"),)),
    ("Batch follow-up", (("demo-soft-light", "View batch progress", (), "2 of 4 images saved"),)),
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
    table.verticalHeader().hide()
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    column.addWidget(table)
    _fill_table(table, rows)
    return table


def _fill_table(table, rows):
    table.setRowCount(len(rows))
    table.setFixedHeight(45 + 32 * max(1, len(rows)))
    table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    for i, row in enumerate(rows):
        for j, value in enumerate(row):
            table.setItem(i, j, QTableWidgetItem(value))


class _WeightEvidence(QWidget):
    """Two lanes on the pilot's common weight axis, with synthetic evidence only."""

    def __init__(self, *, has_sweet_spot):
        super().__init__()
        self._sweet_spot = has_sweet_spot
        self.setFixedHeight(92)
        self.setAccessibleName("Controlled LoRA weight evidence")
        self.setAccessibleDescription(
            "Prompt match confirmed from 0 to 0.65. "
            + ("LoRA effect confirmed from 0.5 to 1." if has_sweet_spot else "LoRA effect confirmed at 1 only.")
            + " Faded regions are estimates, not confirmed evidence."
        )
        self.setToolTip(self.accessibleDescription())

    def paintEvent(self, _event):
        colors = palette()
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            start, end = 140.0, float(max(141, self.width() - 15))

            def x(weight):
                return start + (end - start) * weight / 1.5

            for title, y, color, first, last in (
                ("Prompt match", 8, colors["accent"], 0, 0.65),
                ("LoRA effect", 32, colors["runStart"], 0.5 if self._sweet_spot else 1, 1),
            ):
                painter.setPen(colors["text"])
                painter.drawText(QRectF(0, y, start - 8, 24), Qt.AlignmentFlag.AlignVCenter, title)
                painter.setPen(Qt.PenStyle.NoPen)
                faded = QColor(color)
                faded.setAlpha(100)
                clear = QColor(color)
                clear.setAlpha(0)
                estimate = QLinearGradient(x(0.65), 0, x(0.95), 0)
                estimate.setColorAt(0, clear)
                estimate.setColorAt(0.55, faded)
                estimate.setColorAt(1, clear)
                painter.fillRect(QRectF(x(0.65), y, x(0.95) - x(0.65), 22), estimate)
                painter.setBrush(color)
                painter.drawRoundedRect(QRectF(x(first), y, max(8, x(last) - x(first)), 22), 4, 4)
            painter.setPen(colors["secondary"])
            painter.drawLine(QLineF(start, 65, end, 65))
            right = -1.0
            for weight in (0, 0.2, 0.5, 0.65, 1):
                at = x(weight)
                painter.drawLine(QLineF(at, 62, at, 68))
                label = str(weight)
                width = painter.fontMetrics().horizontalAdvance(label) + 4
                left = at - width / 2
                if left >= right:
                    painter.drawText(QRectF(left, 69, width, 18), Qt.AlignmentFlag.AlignCenter, label)
                    right = left + width
        finally:
            painter.end()


def _target_card(parent, item, category, mount, activate, *, open_details=False, show_evidence=True):
    name, action, extras, verdict = item
    card = QGroupBox(name)
    card.setProperty("role", "sectionCard")
    column = QVBoxLayout(card)
    header = _row(column)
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
        column.addWidget(_label("Solid: confirmed · Faded: estimate · Ticks: directly judged weights", "caption"))
        column.addWidget(_label("Removed (not zero) · Prompt: pass · Effect: not judged", "caption"))
    details = _button("Details")
    details.setCheckable(True)
    detail = _label(f"LoRA identifier: {name} · Case ID: demo-07 · Companion stack: demo-ink-outline @ 0.7")
    detail.setVisible(open_details)
    details.setChecked(open_details)
    details.toggled.connect(detail.setVisible)
    column.addWidget(details, alignment=Qt.AlignmentFlag.AlignLeft)
    column.addWidget(detail)
    parent.insertWidget(mount, card)
    return card


def _refine_plan(stack, results, start_state):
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
            status.setText("Synthetic preview · no images submitted.")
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


def preview_results(page, state):
    stack = QStackedWidget(page)
    page.layout().addWidget(stack)
    results = QWidget()
    stack.addWidget(results)
    layout = QVBoxLayout(results)
    plan = _refine_plan(stack, results, state)
    header = _row(layout)
    header.addWidget(_label("LoRA weight evidence", "section"), 1)
    order = _adjacent_combo(header, "Order", ("Analysis priority", "Alphabetical (A–Z)"))
    history = _button("Batch history")
    refresh = _button("Refresh")
    header.addWidget(history)
    header.addWidget(refresh)
    note = _label("Synthetic preview · no saved sessions or provider activity", "caption")
    layout.addWidget(note)
    refresh.clicked.connect(lambda: note.setText("Synthetic preview · results refreshed"))
    scroll, body = _scroll(layout)
    history_panel = QGroupBox("Refinement batches")
    history_layout = QVBoxLayout(history_panel)
    history_row = _row(history_layout)
    history_row.addWidget(_label("Demo batch · 2 saved, 1 failed, 1 cancelled"), 1)
    for action in ("Vote on ready refinement", "Retry 1 failed image", "Remove from history"):
        button = _button(action)
        button.clicked.connect(lambda _checked=False, text=action: note.setText(f"Synthetic preview · {text}"))
        history_row.addWidget(button)
    running = _row(history_layout)
    running.addWidget(_label("Demo batch · running · 1 of 3 images saved"), 1)
    cancel = _button("Cancel batch")
    cancel.clicked.connect(lambda: note.setText("Synthetic preview · Cancel batch"))
    running.addWidget(cancel)
    history_panel.setVisible(state == "lora-study-results-actions")
    body.addWidget(history_panel)
    history.clicked.connect(lambda: history_panel.setVisible(not history_panel.isVisible()))

    cards = QWidget()
    card_layout = QVBoxLayout(cards)
    body.addWidget(cards)
    overview = state == "lora-study-results"
    action_review = state == "lora-study-results-actions"
    grouped = [(category, item) for category, items in GROUPS for item in items]

    def activate(action, target):
        if action in {"Find missing images", "Check for saved images"}:
            plan(target)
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
                open_details=overview and not i,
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

    details_button = _button("Details")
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
