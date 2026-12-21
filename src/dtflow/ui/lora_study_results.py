"""Native LoRA Study result cards, filters and compact evidence drill-down."""

from functools import partial
from html import escape
import json
import re
import unicodedata

from PySide6.QtCore import QCollator, QLocale, QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QGroupBox,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from dtflow.ui.lora_study_evidence import WeightEvidence

GROUPS = {
    "vote": "Ready to vote",
    "batch": "Batch follow-up",
    "missing": "Images needed",
    "blocked": "Blocked",
    "complete": "No further comparison",
}
LABELS = {
    "highest": "Highest",
    "lighter": "Lighter",
    "zero": "Zero",
    "removed": "Removed",
    "tie": "Tie",
    "none_fit": "None fit",
    "none_visible": "None visible",
    "cannot_tell": "Cannot tell",
    "skip": "Skip",
    "prompt": "Prompt match",
    "plum": "Companions preserved",
    "lavender": "Visible companion effect",
    "companion_group": "Companion effects",
}
QUESTIONS = ("prompt_fidelity", "other_loras")


def display_result_name(identifier):
    """Match the standalone cards without altering stored scope identifiers."""
    basename = re.split(r"[/\\]", identifier)[-1]
    return re.sub(r"\.(ckpt|safetensors)$", "", basename, flags=re.IGNORECASE).replace("_", " ") or identifier


def ordered_cards(cards, *, locale=None):
    """Pilot order: localized visible name (base sensitivity), then full ID."""
    locale = QLocale.system() if locale is None else locale
    if locale.language() == QLocale.Language.C:
        locale = QLocale(QLocale.Language.English)
    visible = QCollator(locale)
    identifier = QCollator(locale)
    visible.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)

    def key(card):
        raw = card["target"]
        base = "".join(
            char for char in unicodedata.normalize("NFD", display_result_name(raw)) if not unicodedata.combining(char)
        )
        return visible.sortKey(base), identifier.sortKey(raw)

    return sorted(cards, key=key)


def label(text, role=None):
    item = QLabel(str(text))
    item.setTextFormat(Qt.TextFormat.PlainText)
    item.setWordWrap(True)
    if role:
        item.setProperty("textRole", role)
    return item


def button(text, *, primary=False):
    item = QPushButton(text)
    if primary:
        item.setProperty("role", "primary")
    else:
        item.setProperty("controlVariant", "studyAction")
    return item


def option(layout, title, values):
    text = label(title)
    combo = QComboBox()
    combo.setProperty("comboVariant", "toolbar")
    combo.setAccessibleName(title)
    text.setBuddy(combo)
    layout.addWidget(text)
    layout.addWidget(combo)
    for name, value in values:
        combo.addItem(name, value)
    return combo


def fill(table, rows):
    table.setUpdatesEnabled(False)
    try:
        table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for column, value in enumerate(row):
                cell = QTableWidgetItem(str(value))
                cell.setToolTip(f"<span>{escape(str(value))}</span>")
                table.setItem(index, column, cell)
        table.setFixedHeight(table.horizontalHeader().height() + min(8, max(1, len(rows))) * 22 + 4)
    finally:
        table.setUpdatesEnabled(True)


def table(layout, caption, names, rows=()):
    layout.addWidget(label(caption, "caption"))
    grid = QTableWidget(0, len(names))
    grid.setAccessibleName(caption)
    grid.setHorizontalHeaderLabels(names)
    grid.verticalHeader().hide()
    grid.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
    grid.verticalHeader().setDefaultSectionSize(22)
    grid.horizontalHeader().setFixedHeight(24)
    grid.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    grid.setWordWrap(False)
    grid.setAlternatingRowColors(True)
    grid.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    grid.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    grid.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    fill(grid, rows)
    layout.addWidget(grid)
    return grid


def wipe(layout):
    while layout.count():
        entry = layout.takeAt(0)
        if widget := entry.widget():
            widget.hide()
            widget.deleteLater()
        elif child := entry.layout():
            wipe(child)


def weight_text(value):
    return "Removed" if value is None else format(value, "g")


def toggle(layout, caption, create, *, opened=False):
    trigger = button("")
    trigger.setAccessibleName(caption)
    trigger.setCheckable(True)
    layout.addWidget(trigger, alignment=Qt.AlignmentFlag.AlignLeft)
    pane = QWidget()
    child = QVBoxLayout(pane)
    child.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(pane)

    def show(active):
        trigger.setText(f"{'▾' if active else '▸'}  {caption}")
        if active and not child.count():
            create(child)
        pane.setVisible(active)

    trigger.toggled.connect(show)
    trigger.setChecked(opened)
    show(opened)
    return trigger


class StudyResults:
    def __init__(self, page, refresh, set_order, open_action, inspect):
        self.refresh, self.set_order, self.open_action, self.inspect = refresh, set_order, open_action, inspect
        self.snapshot = None
        self._selected_case = None
        self._group_state = {}
        self._details_open = False
        self._opened_details = set()
        self._filters = (None, None)
        self._pending_cards = []
        self._case_limit = 20
        self._batch = QTimer(page)
        self._batch.setSingleShot(True)
        self._batch.timeout.connect(self._append_cards)
        main = page.layout()
        toolbar = QHBoxLayout()
        main.addLayout(toolbar)
        toolbar.addWidget(label("LoRA weight evidence", "section"), 1)
        self.order = option(
            toolbar, "Order", (("Analysis priority", "priority"), ("Alphabetical (A–Z)", "alphabetical"))
        )
        load = button("Refresh")
        load.clicked.connect(refresh)
        toolbar.addWidget(load)
        self.status = label("Reading saved votes…", "caption")
        main.addWidget(self.status)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        main.addWidget(self.scroll, 1)
        body = QWidget()
        self.scroll.setWidget(body)
        self.body = QVBoxLayout(body)
        cards = QWidget()
        self.cards = QVBoxLayout(cards)
        self.cards.setContentsMargins(0, 0, 0, 0)
        self.body.addWidget(cards)
        details = QWidget()
        self.details = QVBoxLayout(details)
        self.details.setContentsMargins(0, 0, 0, 0)
        self.body.addWidget(details)
        self.body.addStretch()
        self.order.currentIndexChanged.connect(self._order_changed)

    def present(self, snapshot):
        self.snapshot = snapshot
        self.status.setText("Current native review session · standalone pilot votes are not included.")
        with QSignalBlocker(self.order):
            self.order.setCurrentIndex(self.order.findData(snapshot["order"]))
        self._render_cards()
        wipe(self.details)
        control = toggle(self.details, "Session details", self._session_details, opened=self._details_open)
        control.toggled.connect(lambda opened: setattr(self, "_details_open", opened))

    def _order_changed(self, *_):
        if self.snapshot is not None:
            order = self.order.currentData()
            self.snapshot["order"] = order
            self._render_cards()
            self.set_order(order)

    def _render_cards(self):
        self._batch.stop()
        self._pending_cards.clear()
        wipe(self.cards)
        items = ordered_cards(self.snapshot["targets"])
        if not items:
            self.cards.addWidget(label("No comparable saved LoRA stacks in this gallery."))
            return
        if self.snapshot["order"] == "alphabetical":
            self._pending_cards.extend((self.cards, card, True) for card in items)
        else:
            for key, title in GROUPS.items():
                group = [card for card in items if card["analysis_group"] == key]
                if not group:
                    continue
                group.sort(key=lambda card: -card.get("analysis_priority", 0))
                host = QWidget()
                layout = QVBoxLayout(host)
                layout.setContentsMargins(0, 0, 0, 0)
                text = f"{title} ({len(group)})"
                trigger = button("")
                trigger.setAccessibleName(text)
                trigger.setCheckable(True)
                trigger.setChecked(self._group_state.get(key, True))
                host.setVisible(trigger.isChecked())
                trigger.setText(f"{'▾' if trigger.isChecked() else '▸'}  {text}")
                trigger.toggled.connect(host.setVisible)
                trigger.toggled.connect(
                    lambda visible, text=text, trigger=trigger: trigger.setText(f"{'▾' if visible else '▸'}  {text}")
                )
                trigger.toggled.connect(lambda visible, key=key: self._group_state.__setitem__(key, visible))
                self.cards.addWidget(trigger, alignment=Qt.AlignmentFlag.AlignLeft)
                self.cards.addWidget(host)
                self._pending_cards.extend((layout, card, False) for card in group)
        self._append_cards()

    def _append_cards(self):
        chunk, self._pending_cards = self._pending_cards[:10], self._pending_cards[10:]
        for layout, card, show_group in chunk:
            layout.addWidget(self._card(card, show_group))
        if self._pending_cards:
            self._batch.start(0)

    def _card(self, card, show_group):
        group = QGroupBox()
        group.setProperty("role", "sectionCard")
        group.setAccessibleName(card["target"])
        layout = QVBoxLayout(group)
        layout.setContentsMargins(16, 12, 16, 12)
        top = QHBoxLayout()
        layout.addLayout(top)
        target = label(display_result_name(card["target"]), "section")
        target.setToolTip(f"<span>{escape(card['target'])}</span>")
        top.addWidget(target, 1)
        if show_group:
            top.addWidget(label(GROUPS[card["analysis_group"]], "caption"))
        if action := card.get("action"):
            activate = button(action, primary=card["analysis_group"] == "vote")
            activate.clicked.connect(partial(self.open_action, card))
            top.addWidget(activate)
        for option_name, enabled in (
            ("Plan refinement grid", card.get("grid_available")),
            ("Explore a boundary", card.get("explore_boundary")),
            ("Check for saved images", card.get("action") in ("View commands", "View missing images")),
        ):
            if enabled:
                control = button(option_name)
                control.clicked.connect(partial(self.open_action, {**card, "action": option_name}))
                top.addWidget(control)
        companions = ", ".join(display_result_name(name) for name, weight in card["stack"] if weight)
        layout.addWidget(
            label(
                f"{display_result_name(card['model'])} · "
                + (f"With {companions}" if companions else "No active companions"),
                "caption",
            )
        )
        if notice := card.get("notice") or card.get("analysis_hint"):
            layout.addWidget(label(notice, "caption"))
        confirmed = [
            p["weight"]
            for p in card["points"]
            if p["weight"] is not None and p["weight"] > 0 and p["prompt"] == p["effect"] == "accepted"
        ]
        estimates = card["estimated_weights"]
        support_count = {entry["weight"]: len(entry["contexts"]) for entry in card["estimate_support"]}
        elsewhere = [
            entry["weight"]
            for entry in card["estimate_support"]
            if not entry["local"] and entry["weight"] not in confirmed
        ]

        def describe(values):
            return ", ".join(
                weight_text(value)
                + (f" (seen in {support_count[value]} contexts)" if support_count.get(value, 0) > 1 else "")
                for value in values
            )

        if confirmed:
            layout.addWidget(label("Sweet spot · " + ", ".join(map(weight_text, confirmed)), "section"))
        elif not estimates:
            layout.addWidget(
                label(
                    "No confirmed sweet spot in this context." if elsewhere else "Sweet spot not established yet.",
                    "section",
                )
            )
        if estimates:
            layout.addWidget(label("Estimated sweet spot · " + describe(estimates), "caption"))
        if elsewhere:
            layout.addWidget(label("Estimated in other contexts · " + describe(elsewhere), "caption"))
        layout.addWidget(WeightEvidence(card))
        layout.addWidget(
            label(
                "Solid: direct refinement · Shared band: confirmed for both · Halos: Discovery evidence · Ticks: judged weights",
                "caption",
            )
        )
        if removed := next((point for point in card["points"] if point["weight"] is None), None):
            layout.addWidget(
                label(f"Removed (not zero) · Prompt: {removed['prompt']} · Effect: {removed['effect']}", "caption")
            )
        details = toggle(
            layout, "LoRA details", partial(self._card_details, card), opened=card["context"] in self._opened_details
        )
        details.toggled.connect(
            lambda opened: (self._opened_details.add if opened else self._opened_details.discard)(card["context"])
        )
        return group

    @staticmethod
    def _card_details(card, layout):
        layout.setSpacing(3)
        companions = ", ".join(f"{name} @ {weight_text(weight)}" for name, weight in card["stack"])
        layout.addWidget(label(f"Context: {card['discovery_context']} · Companions: {companions or 'none'}", "caption"))
        table(
            layout,
            "Judged weights",
            ("Weight", "Prompt match", "LoRA effect"),
            [(weight_text(p["weight"]), p["prompt"], p["effect"]) for p in card["points"]],
        )
        support = [
            (
                weight_text(entry["weight"]),
                context[:12],
                lane,
                ", ".join(f"{case[:12]} / {out[:12]}" for case, out in sources),
            )
            for entry in card["estimate_support"]
            for context, marks in entry["contexts"].items()
            for lane, sources in marks.items()
            if sources
        ]
        if support:
            table(layout, "Discovery estimates", ("Weight", "Context", "Criterion", "Case / output"), support)
        all_offers = [
            (
                entry["case"][:12],
                entry["question"],
                weight_text(image["weight"]),
                "Pass" if image["passed"] else "Fail",
                image["output"][:12],
            )
            for entry in card["discovery_answered_sets"]
            for image in entry["outputs"]
        ]
        if all_offers:
            table(
                layout, "All answers in this context", ("Case", "Criterion", "Weight", "Result", "Output"), all_offers
            )
        marks = [
            (
                weight_text(mark["weight"]),
                LABELS.get(mark["lane"], mark["lane"]),
                "Pass" if mark["passed"] else "Fail",
                mark["case"][:12],
                mark["output"][:12],
            )
            for mark in card["discovery_set_details"]
        ]
        if marks:
            table(
                layout, "Evidence attributed to this LoRA", ("Weight", "Criterion", "Result", "Case", "Output"), marks
            )
        for weight, reason in card["discovery_estimate_blocks"]:
            layout.addWidget(label(f"Estimate at {weight_text(weight)}: {reason}", "caption"))
        toggle(
            layout,
            "Recorded settings and threshold judgments",
            lambda view: view.addWidget(
                label(
                    json.dumps(
                        {
                            "settings": card["settings"],
                            "judgments": card["judgments"],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            ),
        )

    def _session_details(self, layout):
        result = self.snapshot
        coverage, agreement = result["coverage"], result["agreement"]
        layout.addWidget(
            label(
                f"Completed before Reveal: {coverage['blind']} · Other completed: {coverage['other_completed']} · "
                f"Partial: {coverage['partial']} · Opened without an answer: {coverage['opened_only']}"
                + (f" · Inconsistent records excluded: {coverage['inconsistent']}" if coverage["inconsistent"] else "")
            )
        )
        layout.addWidget(
            label(
                "Blind comparisons · "
                + " · ".join(f"{kind}: {result['blind_kinds'].get(kind, 0)}" for kind in ("exact", "relaxed", "stack"))
            )
        )
        layout.addWidget(
            label(
                f"Legacy preference agreement · {agreement['same_image']} same image / "
                f"{agreement['different_image']} different · {agreement['without_two_images']} without two choices"
            )
        )
        layout.addWidget(
            label(
                "Preference counts use cases completed before Reveal. Skip is an explicit answer; ties are not assigned to images.",
                "caption",
            )
        )
        for group in result["option_groups"]:
            rows = []
            for outcome in (*group["options"], "tie", "none_fit", "none_visible", "cannot_tell", "skip"):
                denominators, answers = group["legacy_denominators"], group["answers"]
                prompt, effect = (denominators.get(key, 0) for key in QUESTIONS)
                q1, q2 = (answers[key].get(outcome, 0) for key in QUESTIONS)
                rows.append(
                    (
                        LABELS[outcome],
                        f"{q1} / {prompt}" if prompt and outcome != "none_visible" else "—",
                        str(q2)
                        if outcome == "none_visible"
                        else f"{q2} / {effect}"
                        if effect and outcome != "none_fit"
                        else "—",
                    )
                )
            title = {2: "Pair", 3: "Triplet"}.get(group["size"], "Four images")
            roles = " / ".join(LABELS[key] for key in group["options"])
            table(
                layout,
                f"{title} · {roles} ({group['cases']} cases)",
                ("Choice", "Prompt fidelity", "Companion effects"),
                rows,
            )
        if any(result["set_stats"][question].get("answers") for question in QUESTIONS):
            table(
                layout,
                "Discovery selections · cases completed before Reveal",
                ("Criterion", "Set answers", "Image judgments", "Pass", "Fail"),
                [
                    (
                        name,
                        *(result["set_stats"][key].get(mark, 0) for mark in ("answers", "offered", "passed", "failed")),
                    )
                    for key, name in zip(QUESTIONS, ("Prompt match", "Companion effects"), strict=True)
                ],
            )
        self._completed_cases(layout)

    def _completed_cases(self, layout):
        rows = self.snapshot["completed"]
        filters = QHBoxLayout()
        layout.addLayout(filters)
        names = sorted({row["target"] for row in rows})
        counts = sorted({row["companions"] for row in rows}, key=lambda value: (value is None, value))
        target = option(filters, "Target LoRA", [("All", ""), *((name, name) for name in names)])
        companions = option(
            filters,
            "Active companions",
            [("All", ""), *(("Unknown" if count is None else str(count), str(count)) for count in counts)],
        )
        for box, value in zip((target, companions), self._filters, strict=True):
            box.setCurrentIndex(max(0, box.findData(value)))
        filters.addStretch()
        shown = label("", "caption")
        layout.addWidget(shown)
        grid = table(
            layout,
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
        )
        actions = QHBoxLayout()
        layout.addLayout(actions)
        details, more = button("Inspect saved case"), button("Show more cases")
        actions.addWidget(details)
        actions.addWidget(more)
        actions.addStretch()
        visible = []

        def select(*_):
            index = grid.currentRow()
            details.setEnabled(0 <= index < len(visible))
            if details.isEnabled():
                self._selected_case = visible[index]["id"]

        def render(*_):
            self._filters = target.currentData(), companions.currentData()
            filtered = [
                row
                for row in rows
                if (not self._filters[0] or row["target"] == self._filters[0])
                and (not self._filters[1] or str(row["companions"]) == self._filters[1])
            ]
            visible[:] = filtered[: self._case_limit]
            selected = self._selected_case
            with QSignalBlocker(grid):
                fill(grid, [self._completed_row(row) for row in visible])
                if visible:
                    grid.selectRow(next((i for i, row in enumerate(visible) if row["id"] == selected), 0))
            shown.setText(f"Showing {len(visible)} of {len(filtered)} completed cases.")
            more.setVisible(len(visible) < len(filtered))
            select()

        def filtered(*_):
            self._case_limit = 20
            render()

        def load_more():
            self._case_limit += 20
            render()

        def inspect(*_):
            if 0 <= grid.currentRow() < len(visible):
                self.inspect(visible[grid.currentRow()]["id"])

        target.currentIndexChanged.connect(filtered)
        companions.currentIndexChanged.connect(filtered)
        grid.itemSelectionChanged.connect(select)
        grid.itemDoubleClicked.connect(inspect)
        details.clicked.connect(inspect)
        more.clicked.connect(load_more)
        render()

    @staticmethod
    def _completed_row(row):
        def answer(question):
            if selections := row["set_answers"].get(question):
                # Outcome weights, without a label-to-weight join for cases
                # that can still be reopened in blind edit.
                groups = [
                    ", ".join(
                        weight_text(image["weight"]) if not row["stack_comparison"] else image["label"]
                        for image in selections
                        if image["passed"] == value
                    )
                    or "none"
                    for value in (True, False)
                ]
                return f"Discovery set · Pass: {groups[0]} · Fail: {groups[1]}"
            choice = row["answers"][question]
            return LABELS.get(choice, choice)

        comparison = {
            "same_image": "Same image",
            "different_image": "Different images",
            "without_two_images": "Not two image choices",
            "set_answer": "Contains a Discovery set answer",
        }[row["comparison"]]
        return (
            row["id"],
            row["position"] if row["position"] is not None else "Unknown",
            row["target"],
            row["companions"] if row["companions"] is not None else "Unknown",
            "Stack comparison"
            if row["stack_comparison"]
            else " / ".join(
                weight_text(row["weights"][role])
                for role in ("highest", "lighter", "zero", "removed")
                if role in row["weights"]
            ),
            *(answer(question) for question in QUESTIONS),
            ("Before Reveal" if row["blind"] else "Other completed") + " · " + comparison,
        )
