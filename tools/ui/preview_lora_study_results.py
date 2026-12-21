"""Synthetic Results and LoRAs-to-test fixtures for the native design review."""

from PySide6.QtCore import Qt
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
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

# One fixture per distinct readiness outcome; buttons are projections, not dispatch controls.
GROUPS = (
    ("Ready to vote", (("demo-paper-grain", "Vote on saved images", (), "Sweet spot · 0.5"),)),
    ("Batch follow-up", (("demo-soft-light", "View batch progress", (), "2 of 4 images saved"),)),
    (
        "Images needed",
        (
            ("demo-film-grain", "View commands", (), "Estimated Sweet Spot · 0.2"),
            ("demo-ink-outline", "View missing images", ("Plan refinement grid",), "Sweet spot not established yet."),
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


def _target_card(parent, item, category, mount, note, *, open_details=False):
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
        button.clicked.connect(lambda: note.setText(f"Synthetic preview · {text}: {name}"))
        header.addWidget(button)

    if action:
        add_action(action)
    for extra in extras:
        add_action(extra)
    column.addWidget(_label("Demo checkpoint · With demo-ink-outline", "caption"))
    column.addWidget(_label(verdict, "section"))
    _table(
        column,
        "Controlled evidence · target weight",
        ("Criterion", "0 (control)", "0.2", "0.5", "0.8", "1"),
        (
            ("Prompt match", "Pass", "Not judged", "Pass", "Pass", "Fail"),
            ("LoRA effect", "Control", "Not judged", "Pass", "Fail", "Fail"),
        ),
    )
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


def preview_results(page, state):
    layout = page.layout()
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
    rendered = [
        (category, item[0], _target_card(card_layout, item, category, i, note, open_details=overview and not i))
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
    if action_review:
        # Keep every readiness action visible in one synthetic review state.
        for _, _, card in rendered:
            for child in card.findChildren(QTableWidget):
                child.hide()
            for child in card.findChildren(QLabel):
                if child.text().startswith(("Controlled evidence", "Removed (")):
                    child.hide()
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
