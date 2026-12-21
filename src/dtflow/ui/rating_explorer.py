"""Window-owned Analysis page in Images: one explicit scan, then in-memory projections on a worker."""

from datetime import datetime
from threading import Event

from PySide6.QtCore import QEvent, QObject, QSize, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from dtflow.core.date_filter import date_bounds
from dtflow.core.models import ValidationError
from dtflow.core.rating_analysis import (
    NO_LORA,
    View,
    lora_names,
    mean,
    poor_share,
    rated,
    summarize,
)
from dtflow.services.lora_naming import display_label
from dtflow.services.catalogue import FAMILY_LABELS, FAMILY_ORDER, checkpoint_family
from dtflow.services.rating_analysis import project_ratings, select_ratings, scan_ratings, scope_query
from dtflow.ui.gallery_detail_preview import ASSETS
from dtflow.ui.insights_overview import InsightsOverview
from dtflow.ui.rating_charts import BarTable, Cell, Heatmap, Legend, MeanScale, Row, Series, WeightPlot, palette

REFRESH_DELAY_MS = 400  # quiet time after the last scope or rating change before it is analyzed again

TABS = (
    ("overview", "Overview", "chart-column"),
    ("loras", "LoRAs", "layers"),
    ("weights", "Weights", "sliders-horizontal"),
    ("combinations", "Combinations", "waypoints"),
    ("terms", "Prompt Terms", "type"),
    ("triggers", "Triggers", "zap"),
    ("study", "LoRA Study", "flask-conical"),
)
UNCLASSIFIED = "__unclassified__"
ALL_CHECKPOINTS = "All checkpoints"
ALL_LORAS = "All LoRAs"
SORTS = {
    "loras": (
        ("Poor share (high → low)", "poor"),
        ("Mean fidelity (low → high)", "mean_f"),
        ("Mean quality (low → high)", "mean_q"),
        ("Rated outputs (high → low)", "n"),
    ),
    "terms": (("Biggest drop", "drop"), ("Biggest gain", "gain"), ("Most outputs", "n")),
}
BIN_WIDTHS = ("0.05", "0.10", "0.25", "0.50")
EMPTY = "Choose a scope and click Analyze. Nothing is read until you do."


def _mean(value) -> str:
    return "—" if value is None else f"{value:.2f}"


def _pct(value) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def _signed(value) -> str:
    return "—" if value is None else f"{value:+.2f}"


def _counts(label: str, counts) -> str:
    stars = " · ".join(f"{level}★ {counts[level]:,}" for level in range(5, 0, -1))
    return f"{label}: {stars} · unrated {counts[0]:,}"


def _tip(title: str, group) -> str:
    lines = [
        title,
        f"Matching outputs {group.n:,}" + (f" · distinct attempts {group.attempts:,}" if group.attempts else ""),
        f"Rated: fidelity {group.rated('fidelity'):,} · quality {group.rated('quality'):,}",
        _counts("Fidelity", group.f),
        _counts("Quality", group.q),
    ]
    return "\n".join(lines)


def _rated_text(group) -> str:
    return f"rated {group.rated('fidelity'):,} F / {group.rated('quality'):,} Q"


class _FitScroll(QScrollArea):
    """Horizontal scroll area that is always as tall as its chart plus the scroll bar, so the bar is never cut off."""

    def setWidget(self, widget) -> None:
        super().setWidget(widget)
        widget.installEventFilter(self)
        self._fit()

    def eventFilter(self, watched, event):
        if watched is self.widget() and event.type() in (QEvent.Type.LayoutRequest, QEvent.Type.Resize):
            self._fit()
        return super().eventFilter(watched, event)

    def _fit(self) -> None:
        widget = self.widget()
        if widget is not None:
            bar = self.horizontalScrollBar().sizeHint().height()
            self.setFixedHeight(max(widget.minimumSize().height(), widget.sizeHint().height(), 120) + bar + 2)


class _Overlay(QWidget):
    """Dimmed cover over the results with one centered button, shown until an analysis exists."""

    def __init__(self, host: QWidget, button: QPushButton) -> None:
        super().__init__(host)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)
        column = QVBoxLayout(self)
        column.addStretch(1)
        column.addWidget(button, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addStretch(1)
        host.installEventFilter(self)
        self.setGeometry(host.rect())
        self.raise_()

    def eventFilter(self, watched, event):
        if watched is self.parentWidget() and event.type() == QEvent.Type.Resize:
            self.setGeometry(self.parentWidget().rect())
        return super().eventFilter(watched, event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        color = QColor(self.palette().window().color())
        color.setAlpha(205)
        painter.fillRect(self.rect(), color)


class RatingExplorer(QObject):
    progress = Signal(int, int, int)  # scan revision, done, total

    def __init__(self, gallery):
        super().__init__(gallery.page)
        self.gallery = gallery
        self.colors = palette()
        self.scan = None
        self.scan_models = ()
        self.stale = ""
        self._last_reason = ""  # why the latest change made results stale
        self._changes = 0  # bumped by every scope or rating change; a scan started before one is stale when it ends
        self._auto_pending = False  # the user entered Analysis and no analysis has started for it yet
        self.as_of = ""
        self.selection = None
        self.result = None
        self._candidate = None  # a successful scan is not committed until its first projection succeeds
        self._projecting = False
        self._scan_revision = 0
        self._view_revision = 0
        self._scanning = False
        self._cancel = Event()
        self._setting = False
        self._family_models: dict = {}
        self._restoring = True
        self._pending: dict = {}  # saved selections not yet present in a combo (family, checkpoint, LoRA)
        self.scope_text = ""
        self.host = gallery._widget("galleryAnalysisContent")
        self.charts: list = []
        self._build()
        self.progress.connect(self._progress)
        gallery.runner.shutdown_started.connect(self.shutdown)
        # Ratings saved from the Gallery panel or from Generate both make an analysis stale.
        owner = getattr(gallery._ratings, "owner", None)
        saved = getattr(owner, "saved", None) or getattr(gallery._ratings, "saved", None)
        if saved is not None:
            saved.connect(self._ratings_saved)
        self._reselect = None

    # ----------------------------------------------------------------------------------------------- building

    def _build(self) -> None:
        layout = self.host.layout()
        scope = QHBoxLayout()
        scope.setSpacing(8)
        self.family = QComboBox()
        self.checkpoint = QComboBox()
        self.lora = QComboBox()
        self.date = QComboBox()
        self.date.setEditable(True)
        self.date.addItems(["All time", "Today", "Last 7 days", "Last 30 days"])
        self.date.setToolTip("Local calendar date or range. Examples: 2026-10-06 or 2026-10-01..2026-10-06.")
        self.minimum = QSpinBox()
        self.minimum.setRange(1, 1000)
        self.minimum.setValue(10)
        self.minimum.setToolTip("Groups with fewer rated outputs than this are shown grey and are not compared.")
        self.analyze = QPushButton("Analyze")
        self.analyze.setProperty("role", "primary")
        self.cancel = QPushButton("Cancel")
        self.cancel.setVisible(False)
        self.family.setAccessibleName("Model family")
        self.checkpoint.setAccessibleName("Checkpoint")
        self.lora.setAccessibleName("LoRA")
        self.date.setAccessibleName("Date range")
        self.minimum.setAccessibleName("Minimum rated samples")
        for text, widget in (
            ("Model family", self.family),
            ("Checkpoint", self.checkpoint),
            ("LoRA", self.lora),
            ("Date", self.date),
            ("Min. rated samples", self.minimum),
        ):
            label = QLabel(text)
            label.setProperty("textRole", "caption")
            scope.addWidget(label)
            scope.addWidget(widget)
        scope.addStretch(1)
        scope.addWidget(self.cancel)
        scope.addWidget(self.analyze)
        scope.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._row(scope))

        strip = QHBoxLayout()
        strip.setContentsMargins(0, 0, 0, 0)
        self.info = QLabel(EMPTY)
        self.info.setWordWrap(True)
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        self.info.setProperty("textRole", "supporting")
        self.bar = QProgressBar()
        self.bar.setVisible(False)
        self.bar.setMaximumWidth(220)
        strip.addWidget(self.info, 1)
        strip.addWidget(self.bar)
        layout.addWidget(self._row(strip))

        tabs = QHBoxLayout()
        tabs.setContentsMargins(0, 0, 0, 0)
        self.tab_group = QButtonGroup(self)
        self.tab_buttons = {}
        for key, text, icon in TABS:
            button = QPushButton(text)
            button.setIcon(QIcon(str(ASSETS / f"{icon}.svg")))
            button.setIconSize(QSize(18, 18))
            button.setCheckable(True)
            button.setProperty("role", "galleryMode")
            button.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)
            button.setMinimumWidth(112)
            self.tab_group.addButton(button)
            self.tab_buttons[key] = button
            tabs.addWidget(button)
            button.clicked.connect(lambda _=False, name=key: self._tab(name))
        tabs.addStretch(1)
        tab_row = self._row(tabs)
        tab_row.setFixedHeight(34)  # the stylesheet's min-height would override a fixed button height
        layout.addWidget(tab_row)
        self.tab_buttons["overview"].setChecked(True)
        self.tab = "overview"

        self.pages = QStackedWidget()
        layout.addWidget(self.pages, 1)
        self.first = QPushButton("Analyze first")
        self.first.setProperty("role", "primary")
        self.first.setMinimumWidth(160)
        self.first.clicked.connect(self.start)
        self.overlay = _Overlay(self.pages, self.first)
        self.page = {}
        self.study = None
        for key, _text, _icon in TABS:
            self.page[key] = getattr(self, f"_page_{key}")()

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        self.selected_label = QLabel("Click a bar, point, cell or row to select it.")
        self.selected_label.setProperty("textRole", "supporting")
        self.selected_label.setTextFormat(Qt.TextFormat.PlainText)
        self.inspect = QPushButton("Inspect in Gallery (selected)")
        self.inspect.setProperty("role", "primary")
        self.inspect.setEnabled(False)
        self.caps = QLabel("")
        self.caps.setProperty("textRole", "supporting")
        self.caps.setTextFormat(Qt.TextFormat.PlainText)
        self.caps.setWordWrap(True)
        layout.addWidget(self._row_of(self.caps))
        foot.addWidget(self.selected_label, 1)
        foot.addWidget(self.inspect)
        layout.addWidget(self._row(foot))

        for chart, name in (
            (self.rank, "LoRA ranking"),
            (self.models, "Checkpoint ranking"),
            (self.plot, "Rating by LoRA weight"),
            (self.pairs, "LoRA pair matrix"),
            (self.combos, "Exact combinations"),
            (self.term_table, "Prompt terms"),
            (self.term_matrix, "Term by weight matrix"),
            (self.trigger_table, "Triggers"),
            (self.emphasis_table, "Emphasis"),
            (self.emphasis_matrix, "Emphasis by weight matrix"),
        ):
            chart.setAccessibleName(name)
            chart.setAccessibleDescription("Arrow keys move the selection, Enter selects it for inspection.")
        self.analyze.clicked.connect(self.start)
        self.cancel.clicked.connect(self.cancel_scan)
        self.inspect.clicked.connect(self.inspect_selected)
        self.family.currentIndexChanged.connect(self._family_changed)
        self.checkpoint.currentIndexChanged.connect(self._scope_changed)
        self.date.currentTextChanged.connect(self._date_changed)
        self.lora.currentIndexChanged.connect(self._reproject)
        for signal in (
            self.family.currentIndexChanged,
            self.checkpoint.currentIndexChanged,
            self.lora.currentIndexChanged,
            self.date.currentTextChanged,
            self.minimum.valueChanged,
            self.tab_group.buttonClicked,
            self.rank_sort.currentIndexChanged,
            self.bin_width.currentIndexChanged,
            self.metric.currentIndexChanged,
            self.term_sort.currentIndexChanged,
            self.term_metric.currentIndexChanged,
            self.trigger_metric.currentIndexChanged,
        ):
            signal.connect(self._persist)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(250)
        self.timer.timeout.connect(self._reproject)
        self._refresh = QTimer(self)  # coalesces rapid scope and rating changes into one automatic scan
        self._refresh.setSingleShot(True)
        self._refresh.setInterval(REFRESH_DELAY_MS)
        self._refresh.timeout.connect(self._auto_start)
        self.minimum.valueChanged.connect(lambda _=0: self.timer.start())
        QTimer.singleShot(0, self._sync_overlay)  # after the pages exist, so the cover is above them

    def _page_study(self):
        host = QWidget()
        layout = QVBoxLayout(host)
        layout.setContentsMargins(0, 0, 0, 0)
        self.pages.addWidget(host)
        return host

    def _sync_study(self):
        selected = self.tab == "study"
        for widget in (self.analyze, self.info, self.selected_label, self.caps):
            widget.parentWidget().setVisible(not selected)
        if selected and self.gallery.mode == "Analysis" and self.gallery._active:
            if self.study is None:
                from dtflow.ui.lora_study import LoRAStudy

                self.study = LoRAStudy(self.page["study"], self.gallery)
            self.study.activate()
        elif self.study is not None:
            self.study.deactivate()
        self.gallery._sync_canvas_loading()
        self._sync_overlay()

    @staticmethod
    def _row_of(widget) -> QWidget:
        holder = QWidget()
        column = QVBoxLayout(holder)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(widget)
        return holder

    @staticmethod
    def _row(layout) -> QWidget:
        """A fixed-height row: extra page height goes to the chart area, never between the controls."""
        holder = QWidget()
        holder.setLayout(layout)
        holder.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        return holder

    def _card(self, title: str, *widgets, note: str = "") -> QGroupBox:
        box = QGroupBox()
        box.setProperty("role", "sectionCard")
        inner = QVBoxLayout(box)
        inner.setContentsMargins(12, 10, 12, 10)
        inner.setSpacing(8)
        heading = QLabel(title)
        heading.setProperty("textRole", "section")
        inner.addWidget(heading)
        for widget in widgets:
            inner.addWidget(widget)
        if note:
            label = QLabel(note)
            label.setWordWrap(True)
            label.setProperty("textRole", "supporting")
            inner.addWidget(label)
        if any(isinstance(w, _FitScroll) for w in widgets):
            inner.addStretch(1)
        return box

    def _page_overview(self):
        self.overview = InsightsOverview(self)
        return self.overview.widget

    def _scroll(self, *rows) -> QScrollArea:
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QScrollArea.Shape.NoFrame)
        content = QWidget()
        column = QVBoxLayout(content)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(8)
        for row in rows:
            if isinstance(row, QWidget):
                column.addWidget(row)
            else:
                holder = QWidget()
                holder.setLayout(row)
                row.setContentsMargins(0, 0, 0, 0)
                column.addWidget(holder)
        column.addStretch(1)
        area.setWidget(content)
        self.pages.addWidget(area)
        return area

    def _combo(self, items, handler) -> QComboBox:
        combo = QComboBox()
        for text, data in items:
            combo.addItem(text, data)
        combo.currentIndexChanged.connect(handler)
        return combo

    def _chart(self, widget):
        widget.selected.connect(self._chart_selected)
        self.charts.append(widget)
        return widget

    def _toolbar(self, *pairs) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(8)
        for text, widget in pairs:
            label = QLabel(text)
            label.setProperty("textRole", "caption")
            row.addWidget(label)
            row.addWidget(widget)
        row.addStretch(1)
        return row

    def _page_loras(self):
        self.rank_sort = self._combo(SORTS["loras"], self._reproject)
        self.rank = self._chart(BarTable())
        self.rank.configure(("LoRA (rated n)", "Fidelity (F) / Quality (Q)", "Poor 1–2★", "Mean"), (3, 6, 3, 3))
        side = self._card(
            "Rating distribution (per bar)",
            Legend(),
            note="F = Fidelity, Q = Quality. Bars show the share of rated outputs at each level. Poor = 1–2★ of "
            "rated outputs. Dark grey bars: fewer rated outputs than the minimum, so not comparable. "
            "LoRA groups overlap: an output using two LoRAs appears in both.",
        )
        side.setMaximumWidth(300)
        self.models = self._chart(BarTable())
        self.models.configure(("Checkpoint (rated n)", "Fidelity (F) / Quality (Q)", "Poor 1–2★", "Mean"), (3, 6, 3, 3))
        column = QVBoxLayout()
        column.addWidget(self._card("LoRA ranking", self.rank))
        column.addWidget(self._card("Checkpoint ranking", self.models))
        body = QHBoxLayout()
        body.addLayout(column, 1)
        body.addWidget(side, 0, Qt.AlignmentFlag.AlignTop)
        return self._scroll(self._toolbar(("Sort by", self.rank_sort)), body)

    def _page_weights(self):
        self.bin_width = self._combo([(text, float(text)) for text in BIN_WIDTHS], self._reproject)
        self.bin_width.setCurrentIndex(2)
        self.plot = self._chart(WeightPlot())
        self.weight_total = BarTable()
        self.weight_total.configure(("Rated outputs of this LoRA", "F / Q"), (2, 5))
        self.weight_legend = Legend()
        side = self._card(
            "Weight distribution (rated)",
            self.weight_total,
            self.weight_legend,
            note="Points are observed bins only. Lines join the points: solid between neighbouring bins, dashed across "
            "bins that are missing or have fewer rated outputs than the minimum (marked on the axis). Nothing is "
            "extrapolated. n = rated outputs.",
        )
        side.setMaximumWidth(320)
        self.weight_title = QLabel("")
        body = QHBoxLayout()
        body.addWidget(self._card("Rating by LoRA weight", self.weight_title, self.plot), 1)
        body.addWidget(side, 0, Qt.AlignmentFlag.AlignTop)
        return self._scroll(self._toolbar(("Bin width", self.bin_width)), body)

    def _page_combinations(self):
        self.metric = self._combo((("Fidelity (mean)", "fidelity"), ("Quality (mean)", "quality")), self._reproject)
        self.pairs = self._chart(Heatmap())
        self.combos = self._chart(BarTable())
        self.combos.configure(("Combination (weights)", "Fidelity (F) / Quality (Q)", "Mean F / Q"), (5, 5, 3))
        left = self._card(
            "LoRA pair matrix",
            self._h_scroll(self.pairs),
            MeanScale(),
            note="Pair cells count every saved output that contains both LoRAs, including larger combinations. The "
            "diagonal (Single) counts outputs with exactly that one LoRA. Dark cells: fewer rated outputs than the minimum.",
        )
        right = self._card("Exact combinations (with weights)", self.combos)
        body = QVBoxLayout()  # the matrix gets the full width; the list sits below it
        body.addWidget(left)
        body.addWidget(right)
        return self._scroll(self._toolbar(("Metric", self.metric)), body)

    def _page_terms(self):
        self.term_sort = self._combo(SORTS["terms"], self._reproject)
        self.term_metric = self._combo(
            (("Fidelity (mean)", "fidelity"), ("Quality (mean)", "quality")), self._reproject
        )
        self.term_table = self._chart(BarTable())
        self.term_table.configure(
            ("Term (type)", "Without term (F / Q)", "With term (F / Q)", "Δ mean (with − without)"), (3, 4, 4, 3)
        )
        self.term_matrix = self._chart(Heatmap())
        left = self._card(
            "Prompt terms",
            self.term_table,
            note="Each term is compared only inside the same checkpoint (and the selected LoRA), then pooled across the checkpoints "
            "where both sides have at least the minimum rated outputs. Dark rows: no comparison possible. "
            "Counts of the compared sets are added together unweighted, so a term concentrated in one set weighs more there. "
            "Terms appear with a rating pattern; they do not cause it. With All LoRAs the compared outputs can also differ in "
            "their other LoRAs, so read the difference as an association.",
        )
        right = self._card(
            "Term × weight",
            self._h_scroll(self.term_matrix),
            MeanScale(),
            note="Mean rating of outputs containing the term, by weight of the selected LoRA.",
        )
        body = QHBoxLayout()
        body.addWidget(left, 3)
        body.addWidget(right, 2)
        return self._scroll(self._toolbar(("Sort by", self.term_sort), ("Matrix metric", self.term_metric)), body)

    def _page_triggers(self):
        self.trigger_metric = self._combo(
            (("Fidelity (mean)", "fidelity"), ("Quality (mean)", "quality")), self._reproject
        )
        self.trigger_table = self._chart(BarTable())
        self.trigger_table.configure(("Trigger", "State", "Fidelity (F) / Quality (Q)", "Mean F / Q"), (3, 3, 6, 3))
        self.emphasis_table = self._chart(BarTable())
        self.emphasis_table.configure(
            ("Trigger", "Explicit weight", "Fidelity (F) / Quality (Q)", "Mean F / Q"), (3, 3, 6, 3)
        )
        self.emphasis_matrix = self._chart(Heatmap())
        left = self._card(
            "Triggers",
            self.trigger_table,
            QLabel("Emphasis (explicit weight)"),
            self.emphasis_table,
            note="Trigger words are the LoRA's current metadata. Present and absent are compared inside the same "
            "checkpoint (and the selected LoRA); unknown metadata is its own row and is never counted as absent. Only an "
            "explicit (phrase:number) weight is classified as emphasis; other syntax stays unclassified. With All LoRAs the "
            "compared outputs can also differ in their other LoRAs, so read the difference as an association.",
        )
        right = self._card("Emphasis × weight", self._h_scroll(self.emphasis_matrix), MeanScale())
        body = QHBoxLayout()
        body.addWidget(left, 3)
        body.addWidget(right, 2)
        return self._scroll(self._toolbar(("Matrix metric", self.trigger_metric)), body)

    def _h_scroll(self, widget) -> QScrollArea:
        area = _FitScroll()
        area.setWidgetResizable(False)
        area.setFrameShape(QScrollArea.Shape.NoFrame)
        area.setWidget(widget)
        area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        return area

    # ------------------------------------------------------------------------------------------ preferences

    def _persist(self, *_args) -> None:
        """Selections only, through the Gallery's existing viewer preferences; never computed results."""
        if not self._restoring and not self._setting:
            self.gallery._schedule_save()

    def preferences(self) -> dict:
        scanned = self.scan is not None
        return {
            "family": self.family.currentData() or self._pending.get("family", ""),
            "checkpoint": (self.checkpoint.currentData() or "")
            if self.family.currentData()
            else self._pending.get("checkpoint", ""),
            "lora": (self.lora.currentData() or "") if scanned else self._pending.get("lora", ""),
            "date": self.date.currentText(),
            "min_samples": self.minimum.value(),
            "bin_width": self.bin_width.currentData(),
            "tab": self.tab,
            "rank_sort": self.rank_sort.currentData(),
            "term_sort": self.term_sort.currentData(),
            "metric": self.metric.currentData(),
            "term_metric": self.term_metric.currentData(),
            "trigger_metric": self.trigger_metric.currentData(),
            "overview_metric": self.overview.criterion.currentData(),
        }

    def restore_preferences(self, document: dict) -> None:
        """Apply saved selections without scanning; Analyze stays an explicit action."""
        self._setting = True
        try:
            if isinstance(document.get("date"), str) and document["date"]:
                self.date.setCurrentText(document["date"])
            value = document.get("min_samples")
            if type(value) is int and 1 <= value <= 1000:
                self.minimum.setValue(value)
            for combo, key in (
                (self.bin_width, "bin_width"),
                (self.rank_sort, "rank_sort"),
                (self.term_sort, "term_sort"),
                (self.metric, "metric"),
                (self.term_metric, "term_metric"),
                (self.trigger_metric, "trigger_metric"),
                (self.overview.criterion, "overview_metric"),
            ):
                index = combo.findData(document.get(key))
                if index >= 0:
                    combo.setCurrentIndex(index)
            tab = document.get("tab")
            if tab in self.tab_buttons:
                self.tab = tab
                self.tab_buttons[tab].setChecked(True)
                self.pages.setCurrentIndex([k for k, _, _i in TABS].index(tab))
            self._pending = {
                key: document[key] for key in ("family", "checkpoint", "lora") if isinstance(document.get(key), str)
            }
        finally:
            self._setting = False
            self._restoring = False

    # ----------------------------------------------------------------------------------------------- scope

    def entered(self) -> None:
        """The user opened Analysis: analyze once the catalogue is known, unless a fresh result exists."""
        self._auto_pending = True
        self.page_shown()

    def page_shown(self) -> None:
        """Offer the recorded checkpoints, grouped by catalogue family, then run a pending automatic analysis."""
        before = self._scope_key()
        models = tuple(getattr(self.gallery, "_facet_models", ()))
        groups: dict[str, list[str]] = {}
        for model in models:
            groups.setdefault(checkpoint_family(model) or UNCLASSIFIED, []).append(model)
        order = [f for f in FAMILY_ORDER if f in groups]
        order += sorted(set(groups) - set(order) - {UNCLASSIFIED})
        order += [UNCLASSIFIED] if UNCLASSIFIED in groups else []
        current = self.family.currentData() or self._pending.get("family")
        self._setting = True
        self.family.clear()
        self._family_models = {key: tuple(sorted(value, key=str.casefold)) for key, value in groups.items()}
        for key in order:
            self.family.addItem(FAMILY_LABELS.get(key, "Other / unclassified" if key == UNCLASSIFIED else key), key)
        index = self.family.findData(current)
        if index >= 0:
            self._pending.pop("family", None)
        self.family.setCurrentIndex(index if index >= 0 else 0)
        self._widen(self.family)
        self._setting = False
        self._fill_checkpoints()
        if self._pending.get("checkpoint") and self.family.count():
            index = self.checkpoint.findData(self._pending.pop("checkpoint"))
            if index >= 0:
                self._setting = True
                self.checkpoint.setCurrentIndex(index)
                self._setting = False
        after = self._scope_key()
        if before[0] is not None and before != after:  # the catalogue changed what the selection means
            self.mark_stale("The scope changed after this analysis.")
            self._request_refresh()
        if not order:
            self.info.setText("No saved still images have been recorded yet.")
        elif self.scan is None and not self._scanning:
            self.info.setText(EMPTY)
        self._sync_study()
        self._auto_start()

    def _fill_checkpoints(self) -> None:
        keep = self.checkpoint.currentData()
        self._setting = True
        self.checkpoint.clear()
        self.checkpoint.addItem(ALL_CHECKPOINTS, "")
        for model in self._family_models.get(self.family.currentData(), ()):
            self.checkpoint.addItem(model, model)
        index = self.checkpoint.findData(keep)
        self.checkpoint.setCurrentIndex(index if index >= 0 else 0)
        self._widen(self.checkpoint)
        self._setting = False

    def _family_changed(self, *_args) -> None:
        if self._setting:
            return
        self._fill_checkpoints()
        self._scope_changed()

    def _shown(self) -> bool:
        gallery = self.gallery
        return gallery._active and gallery.mode == "Analysis" and gallery._inspect is None

    def _request_refresh(self) -> None:
        """A scope or rating change: analyze again once changes stop, if Analysis is on screen (else on next show)."""
        if self._shown():
            self._auto_pending = True
            self._refresh.start()

    def _auto_start(self) -> None:
        """Run the analysis the user asked for, or a refresh after a change, as soon as the checkpoint list is known.

        Never overlaps a running scan (``start`` is skipped; ``done`` schedules exactly one follow-up while the
        result is still stale) and never repeats a fresh result."""
        if self.tab == "study" or not self._auto_pending:
            return
        if not self._shown():  # left Analysis before it could run: the next entry decides again
            self._auto_pending = False
            return
        if self._scanning:
            return
        if self.scan is not None and not self.stale:
            self._auto_pending = False  # fresh: nothing to do
        elif self.family.count():  # otherwise stay pending until the catalogue arrives
            self._auto_pending = False
            self.start()

    def _date_changed(self, text: str) -> None:
        """A date typed in the editable combo counts only once it is a complete, valid date or range."""
        try:
            date_bounds(text)
        except ValidationError:
            return
        self._scope_changed()

    def _scope_changed(self, *_args) -> None:
        if not self._setting:
            self.mark_stale("The scope changed after this analysis.")
            self._request_refresh()

    def _sync_overlay(self) -> None:
        self.first.setText("Computing view…" if self._projecting else "Analyze first")
        self.first.setEnabled(not self._projecting)
        self.overlay.setVisible(
            self.tab != "study" and (self._projecting or (self.scan is None and not self._scanning))
        )
        self.overlay.raise_()

    def _scope_key(self) -> tuple:
        """The family and the checkpoints a scan would read: the one checkpoint, or the whole family."""
        family, checkpoint = self.family.currentData(), self.checkpoint.currentData()
        return family, (checkpoint,) if checkpoint else self._family_models.get(family, ())

    def mark_stale(self, reason: str) -> None:
        self._changes += 1
        self._last_reason = reason
        if self.scan is None and not self._scanning:
            return
        self.stale = reason
        if self.scan is not None:
            self._sync_info()

    def _ratings_saved(self, *_args) -> None:
        self.mark_stale("Ratings changed after this analysis.")
        self._request_refresh()

    def shutdown(self) -> None:
        if self.study is not None:
            self.study.deactivate()
        self.timer.stop()
        self._refresh.stop()
        self._cancel.set()
        self._scan_revision += 1
        self._view_revision += 1

    # ----------------------------------------------------------------------------------------------- scan

    def start(self) -> None:
        gallery = self.gallery
        if self._scanning or self._projecting or gallery.runner.closed or not gallery._active:
            return
        family = self.family.currentData()
        if family is None:
            self.info.setText("No saved still images have been recorded yet.")
            return
        checkpoint = self.checkpoint.currentData() or ""
        models = (checkpoint,) if checkpoint else self._family_models.get(family, ())
        try:
            since, until = date_bounds(self.date.currentText())
            query = scope_query(models, since, until)
        except ValidationError as exc:
            self.info.setText(str(exc))
            return
        self._scan_revision += 1
        revision = self._scan_revision
        changes = self._changes
        self._cancel = cancel = Event()
        self._scanning = True
        scope_text = " · ".join(
            part
            for part in (
                self.family.currentText(),
                checkpoint,
                self.date.currentText() if self.date.currentText().casefold() != "all time" else "",
            )
            if part
        )
        self.analyze.setEnabled(False)
        self._sync_overlay()
        self.cancel.setVisible(True)
        self.bar.setRange(0, 0)
        self.bar.setVisible(True)
        if self.scan is None:
            self.info.setText("Reading saved configurations and ratings…")
        else:
            self._sync_info("Refreshing; previous successful result: ")

        def done(scan, error):
            if revision != self._scan_revision:
                return
            if error is None:
                self._candidate = {
                    "scan": scan,
                    "models": models,
                    "scope": scope_text,
                    "changes": changes,
                    "as_of": datetime.now().astimezone().strftime("%H:%M"),
                }
                self._fill_loras(scan)
                self.bar.setRange(0, 0)
                self._reproject()
                return
            self._scanning = False
            self.analyze.setEnabled(True)
            self.cancel.setVisible(False)
            self.bar.setVisible(False)
            self._sync_overlay()
            if error is not None:  # the previous result, its scope and its stale mark stay; no automatic retry
                self._auto_pending = False
                if self.scan is None:
                    self.info.setText("Analysis unavailable. No complete result was produced; click Analyze to retry.")
                else:
                    self._sync_info("Refresh failed; showing the previous analysis. Click Analyze to retry. ")
                return

        gallery.runner.submit(
            scan_ratings(gallery.state_dir, query, self._cancel, self._emit_progress(revision, cancel)), done
        )

    def cancel_scan(self) -> None:
        self._cancel.set()
        self._auto_pending = False  # a cancelled scan is not retried by itself
        self._refresh.stop()
        self._scan_revision += 1
        self._view_revision += 1
        self._candidate = None
        self._projecting = False
        self.pages.setEnabled(True)
        self._scanning = False
        self.analyze.setEnabled(True)
        self.cancel.setVisible(False)
        self.bar.setVisible(False)
        if self.scan is not None:
            self._fill_loras()
        self._restore_committed_page()
        self._sync_overlay()
        self._sync_info("Cancelled. " if self.scan is not None else "")
        if self.scan is None:
            self.info.setText("Cancelled. Click Analyze to start again.")

    def _emit_progress(self, revision: int, cancel: Event):
        def emit(done: int, total: int) -> None:
            if not cancel.is_set():
                self.progress.emit(revision, done, total)

        return emit

    def _progress(self, revision: int, done: int, total: int) -> None:
        if not self._scanning or revision != self._scan_revision:
            return
        self.bar.setRange(0, max(total, 1))
        self.bar.setValue(min(done, total))
        self.bar.setFormat(f"{done:,} of {total:,}")
        if self.scan is None:
            self.info.setText(f"Reading saved configurations and ratings… {done:,} of {total:,} outputs")
        else:
            self._sync_info(f"Refreshing {done:,} of {total:,}; previous successful result: ")

    @staticmethod
    def _widen(combo: QComboBox) -> None:
        """The popup shows every item in full: wide enough for the longest one, never elided."""
        metrics = combo.fontMetrics()
        widest = max((metrics.horizontalAdvance(combo.itemText(i)) for i in range(combo.count())), default=0)
        view = combo.view()
        view.setTextElideMode(Qt.TextElideMode.ElideNone)
        view.setMinimumWidth(widest + 48)  # item padding and the scroll bar

    def _fill_loras(self, scan=None) -> None:
        keep = self.lora.currentData() or self._pending.pop("lora", "")
        self._setting = True
        self.lora.clear()
        self.lora.addItem(ALL_LORAS, NO_LORA)
        for name in lora_names(list((scan or self.scan).records)):
            self.lora.addItem(display_label(name), name)
        index = self.lora.findData(keep)
        self.lora.setCurrentIndex(index if index >= 0 else 0)
        self._widen(self.lora)
        self._setting = False

    def _sync_info(self, prefix: str = "") -> None:
        scan = self.scan
        if scan is None:
            return
        view = getattr(self, "result_view", None) or self._view()
        records = [r for r in scan.records if not view.lora or view.lora in {n for n, _ in r.loras}]
        summary = summarize(records, scan.unreadable)
        parts = [
            f"Scope: {self.scope_text}" + (f" · {display_label(view.lora)}" if view.lora else ""),
            f"Analyzed {summary.analyzed:,} rated outputs",
            f"Rated (F) {summary.rated_f:,}",
            f"Rated (Q) {summary.rated_q:,}",
        ]
        if not view.lora:  # counted in the database, never read; a LoRA filter has no such count
            parts.append(f"Not read (unrated): {scan.total - scan.rated_f:,} F / {scan.total - scan.rated_q:,} Q")
        parts += [
            f"{summary.attempts:,} attempts",
            f"As of {self.as_of}",
            "Gallery rating filters not applied",
            "Observational: associations, not controlled comparisons",
        ]
        if scan.unreadable:
            parts.append(f"{scan.unreadable:,} outputs lack readable generation metadata")
        if scan.trigger_metadata_unavailable:
            parts.append("trigger metadata could not be read; triggers are unknown")
        text = " · ".join(parts)
        if self.stale:
            text = self.stale + " " + text
        self.info.setText(prefix + text)

    # ----------------------------------------------------------------------------------------- projections

    def _tab(self, key: str) -> None:
        self.tab = key
        self._clear_caps()  # the previous tab's note must not outlive it
        self.pages.setCurrentIndex([k for k, _, _i in TABS].index(key))
        self._sync_study()
        if key != "study":
            self._auto_start()
            self._reproject()

    def _view(self) -> View:
        return View(
            tab=self.tab,
            lora=self.lora.currentData() or "",
            bin_width=self.bin_width.currentData(),
            min_samples=self.minimum.value(),
            sort=(self.term_sort if self.tab == "terms" else self.rank_sort).currentData(),
            metric={
                "overview": self.overview.criterion,
                "combinations": self.metric,
                "terms": self.term_metric,
                "triggers": self.trigger_metric,
            }.get(self.tab, self.metric).currentData(),
            phrase=self._phrase,
        )

    _phrase = ""

    def _reproject(self, *_args) -> None:
        if self.tab == "study" or self._setting or (self.scan is None and self._candidate is None):
            return
        view = self._view()
        self._view_revision += 1
        revision = self._view_revision
        candidate = self._candidate
        source_scan = candidate["scan"] if candidate is not None else self.scan
        self._projecting = True
        self.pages.setEnabled(False)
        self.analyze.setEnabled(False)
        self.cancel.setVisible(True)
        self._select(None)
        self.inspect.setEnabled(False)
        self._sync_overlay()
        self._sync_info()

        def done(result, error):
            if revision != self._view_revision:
                return
            if error is not None:
                self._reselect = None
                self._projection_failed()
                return
            try:
                getattr(self, f"_render_{view.tab}")(result, view)
            except Exception:
                if self.result is not None:
                    getattr(self, f"_render_{self.result_view.tab}")(self.result, self.result_view)
                self._projection_failed()
                return
            self.result, self.result_view, self.result_scan = result, view, source_scan
            if candidate is not None:
                self.scan, self.scan_models, self.scope_text = source_scan, candidate["models"], candidate["scope"]
                self.as_of = candidate["as_of"]
                self.stale = "" if candidate["changes"] == self._changes else self._last_reason
                self._candidate = None
                self._scanning = False
                self.analyze.setEnabled(True)
                self.cancel.setVisible(False)
                self.bar.setVisible(False)
            self._projecting = False
            self.pages.setEnabled(True)
            self.analyze.setEnabled(not self._scanning)
            self.cancel.setVisible(self._scanning)
            self._sync_overlay()
            self._sync_info()
            if self.stale and candidate is not None:
                self._request_refresh()
            wanted, self._reselect = self._reselect, None
            self._select(None)
            if wanted is not None:  # a trigger row of another phrase: keep it selected once its tables exist
                for chart in self.charts:
                    chart.select(wanted)
                self._select(wanted, keep_charts=True)

        if self.gallery.runner.closed:
            return
        self.gallery.runner.submit(project_ratings(source_scan.records, view), done)

    def _restore_committed_page(self):
        if self.result is None:
            return
        self._setting = True
        try:
            view = self.result_view
            if self.tab != "study":
                self.tab = view.tab
                self.tab_buttons[view.tab].setChecked(True)
                self.pages.setCurrentIndex([k for k, _, _i in TABS].index(view.tab))
            self.minimum.setValue(view.min_samples)
            for combo, value in (
                (self.lora, view.lora),
                (self.bin_width, view.bin_width),
                (self.rank_sort, view.sort),
                (self.term_sort, view.sort),
                (
                    {
                        "overview": self.overview.criterion,
                        "terms": self.term_metric,
                        "triggers": self.trigger_metric,
                    }.get(view.tab, self.metric),
                    view.metric,
                ),
            ):
                index = combo.findData(value)
                if index >= 0:
                    combo.setCurrentIndex(index)
            self._select(None)
        finally:
            self._setting = False

    def _projection_failed(self):
        self._cancel.set()
        self._scan_revision += 1
        self._view_revision += 1
        self._candidate = None
        self._projecting = self._scanning = False
        self.pages.setEnabled(True)
        self._auto_pending = False
        self._refresh.stop()
        self.analyze.setEnabled(True)
        self.cancel.setVisible(False)
        self.bar.setVisible(False)
        if self.scan is not None:
            self._fill_loras()
        self._restore_committed_page()
        self._sync_overlay()
        self._sync_info("Projection failed; showing the previous successful result and scope. ")
        self.selected_label.setText("View unavailable. The previous successful result was retained; retry Analyze.")
        if self.scan is None:
            self.info.setText("Analysis view unavailable. No result or scope was committed; retry Analyze.")

    # ----------------------------------------------------------------------------------------- rendering

    def _render_overview(self, result, view):
        self._clear_caps()
        self.overview.render(result)

    @staticmethod
    def _low(group, dimension: str, view) -> bool:
        """Insufficient rated outputs in this one dimension (each dimension is judged on its own count)."""
        return group.rated(dimension) < view.min_samples

    def _bar_cell(self, group, view, ok=(True, True)) -> Cell:
        return Cell(
            f=group.f,
            q=group.q,
            grey=self._low(group, "fidelity", view) or not ok[0],
            grey_q=self._low(group, "quality", view) or not ok[1],
        )

    def _means(self, group, view, ok=(True, True)) -> str:
        values = []
        for letter, dimension, allowed in (("F", "fidelity", ok[0]), ("Q", "quality", ok[1])):
            low = self._low(group, dimension, view) or not allowed
            values.append(f"{letter} {'—' if low else _mean(mean(group.counts(dimension)))}")
        return " · ".join(values)

    def _poor(self, group, view) -> str:
        values = []
        for letter, dimension in (("F", "fidelity"), ("Q", "quality")):
            low = self._low(group, dimension, view)
            values.append(f"{letter} {'—' if low else _pct(poor_share(group.counts(dimension)))}")
        return " · ".join(values)

    def _all_low(self, group, view) -> bool:
        return self._low(group, "fidelity", view) and self._low(group, "quality", view)

    def _render_loras(self, result, view) -> None:
        self.models.set_rows(
            tuple(self._rank_row(entry, entry.key[1], view, f"Checkpoint {entry.key[1]}") for entry in result.models),
            "No saved outputs in this scope.",
        )
        self._clear_caps()
        rows = []
        for entry in result.loras:
            group, name = entry.group, display_label(entry.key[1]) if entry.key[1] else "No LoRA"
            sparse = self._all_low(group, view)
            rows.append(
                Row(
                    entry.key,
                    (
                        Cell(f"{name} ({_rated_text(group)})", grey=sparse, strong=not sparse),
                        self._bar_cell(group, view),
                        Cell(self._poor(group, view), grey=sparse),
                        Cell(self._means(group, view), grey=sparse),
                    ),
                    _tip(
                        name
                        + f"\nA dimension with fewer than {view.min_samples} rated outputs is dark and has no mean.",
                        group,
                    ),
                )
            )
        self.rank.set_rows(tuple(rows), "No saved outputs in this scope.")

    def _rank_row(self, entry, name: str, view, title: str) -> Row:
        group = entry.group
        sparse = self._all_low(group, view)
        return Row(
            entry.key,
            (
                Cell(f"{name} ({_rated_text(group)})", grey=sparse, strong=not sparse),
                self._bar_cell(group, view),
                Cell(self._poor(group, view), grey=sparse),
                Cell(self._means(group, view), grey=sparse),
            ),
            _tip(
                title + f"\nA dimension with fewer than {view.min_samples} rated outputs is dark and has no mean.",
                group,
            ),
        )

    def _clear_caps(self) -> None:
        self.caps.setText("")

    def _cap_note(self, shown: int, total: int, what: str) -> None:
        self.caps.setText(f"Showing {shown} of {total:,} {what}; the rest are not listed." if total > shown else "")

    def _render_weights(self, result, view) -> None:
        if not view.lora:
            self._clear_caps()
            self.plot.set_data([], [], "Choose a LoRA in the scope bar to see its weight curve.")
            self.weight_title.setText("")
            self.weight_total.set_rows(())
            return
        series = [Series("Fidelity (F)", self.colors["accent"]), Series("Quality (Q)", self.colors["runStart"])]
        xs, labels = [], []
        for item in result.bins:
            x = (item.low + item.high) / 2
            xs.append(x)
            labels.append(f"{item.low:g}–{item.high:g}")  # the weight range of the bin, never its midpoint
            key = ("weight", view.lora, item.low, item.high)
            title = f"{display_label(view.lora)} weight [{item.low:g}, {item.high:g})"
            for entry, dimension in zip(series, ("fidelity", "quality"), strict=True):
                counts = item.group.counts(dimension)
                gap = rated(counts) < view.min_samples  # each series breaks on its own rated count
                note = f"\nFewer than {view.min_samples} rated {dimension} outputs: no point drawn." if gap else ""
                entry.points.append((x, mean(counts), rated(counts), gap, key, _tip(title + note, item.group)))
        self.weight_title.setText(f"{display_label(view.lora)} — bin width {result.width:g}; observed bins only")
        self.plot.set_data(series, xs, "No saved outputs use this LoRA in this scope.", labels, result.width)
        self._clear_caps()
        total = result.total
        self.weight_total.set_rows(
            (
                Row(
                    None,
                    (Cell(_rated_text(total)), self._bar_cell(total, view)),
                    _tip(f"{display_label(view.lora)}, all weights", total),
                ),
            )
        )

    def _render_combinations(self, result, view) -> None:
        dimension = view.metric
        cells = {}
        for (i, j), group in result.cells.items():
            diagonal = i == j
            key = ("single", result.names[i]) if diagonal else ("pair", result.names[i], result.names[j])
            count = group.rated(dimension)
            grey = count < view.min_samples
            cells[i, j] = (
                None if grey else mean(group.counts(dimension)),
                count,
                grey,
                key,
                _tip(
                    (
                        f"{display_label(result.names[i])} only"
                        if diagonal
                        else f"{display_label(result.names[i])} + {display_label(result.names[j])} (any other LoRAs too)"
                    )
                    + (f"\nFewer than {view.min_samples} rated {dimension} outputs." if grey else ""),
                    group,
                ),
                "Single" if diagonal else "",
            )
        short = [display_label(n) for n in result.names]
        short = tuple(  # two LoRAs with one short label stay distinguishable by their identifier
            label if short.count(label) == 1 else f"{label} ({name})"
            for label, name in zip(short, result.names, strict=True)
        )
        for i in range(len(short)):
            cells.setdefault(
                (i, i),
                (None, 0, True, ("single", result.names[i]), f"{short[i]} only: no rated outputs.", "Single"),
            )
        self.pairs.set_data(short, short, cells, "No LoRAs recorded in this scope.", 92)
        rows = []
        for entry in result.combinations:
            group = entry.group
            text = " + ".join(f"{display_label(name)} {weight:g}" for name, weight in entry.key[1]) or "No LoRA"
            sparse = self._all_low(group, view)
            rows.append(
                Row(
                    entry.key,
                    (
                        Cell(f"{text} ({_rated_text(group)})", grey=sparse),
                        self._bar_cell(group, view),
                        Cell(self._means(group, view), grey=sparse),
                    ),
                    _tip(text, group),
                )
            )
        self.combos.set_rows(tuple(rows), "No saved outputs in this scope.")
        notes = []
        if result.omitted:
            notes.append(
                f"The matrix shows the {len(result.names)} LoRAs with the most rated {dimension} outputs; "
                f"{result.omitted} more are not shown"
            )
        if result.combo_total > len(result.combinations):
            notes.append(f"the list shows {len(result.combinations)} of {result.combo_total:,} exact combinations")
        self.caps.setText("; ".join(notes) + "." if notes else "")

    def _comparison_row(self, comparison, title: str, view, label_cells) -> Row:
        ok = (comparison.ok_f, comparison.ok_q)
        delta = (
            "no comparison"
            if not comparison.comparable
            else f"F {_signed(comparison.delta('fidelity'))} · Q {_signed(comparison.delta('quality'))}"
        )
        cells = (
            *label_cells,
            self._bar_cell(comparison.without, view, ok),
            self._bar_cell(comparison.with_, view, ok),
            Cell(delta, grey=not comparison.comparable),
        )
        tip = (
            f"{title}\nSets compared (same checkpoint and selected LoRA, both sides at least {view.min_samples} rated): "
            f"{comparison.used} of {comparison.strata}.\n"
            f"With term: {_rated_text(comparison.with_)} · Without: {_rated_text(comparison.without)}"
            + ("\nFidelity has no set with enough rated outputs on both sides." if not comparison.ok_f else "")
            + ("\nQuality has no set with enough rated outputs on both sides." if not comparison.ok_q else "")
        )
        return Row(comparison.key + ("with",), cells, tip)

    def _render_terms(self, result, view) -> None:
        rows = []
        for comparison in result.rows:
            term = comparison.key[1]
            kind = "phrase" if " " in term else "word"
            rows.append(
                self._comparison_row(
                    comparison,
                    term,
                    view,
                    (Cell(f"{term} ({kind})", strong=True, grey=not comparison.comparable),),
                )
            )
        self.term_table.set_rows(tuple(rows), "No term reaches the minimum rated outputs in this scope.")
        self._cap_note(len(rows), result.total, "terms")
        if not view.lora:
            self.term_matrix.set_data((), (), {}, "Choose a LoRA in the scope bar to see term × weight.")
            return
        cells = {}
        dimension = view.metric
        for (term, column), group in result.matrix.items():
            low, high = result.columns[column]
            count = group.rated(dimension)
            grey = count < view.min_samples
            cells[result.matrix_terms.index(term), column] = (
                None if grey else mean(group.counts(dimension)),
                count,
                grey,
                ("termweight", term, "with", low, high),
                _tip(f"{term} · {display_label(view.lora)} weight [{low:g}, {high:g})", group),
                "",
            )
        labels = tuple(f"{low:g}–{high:g}" for low, high in result.columns)
        self.term_matrix.set_data(result.matrix_terms, labels, cells, "No terms to show.", 64)

    def _render_triggers(self, result, view) -> None:
        rows = []
        for item in result.rows:
            comparison = item.comparison
            name = item.phrase if view.lora else f"{item.phrase} ({display_label(item.lora)})"
            ok = (comparison.ok_f, comparison.ok_q)
            states = (
                ("present", "Present", comparison.with_, ok),
                ("absent", "Absent", comparison.without, ok),
                ("unknown", "Unknown metadata", item.unknown, (True, True)),
            )
            for index, (state, label, group, allowed) in enumerate(states):
                if state == "unknown" and group.n == 0:
                    continue
                dark = not comparison.comparable and state != "unknown"
                rows.append(
                    Row(
                        ("trigger", item.lora, item.phrase, state),
                        (
                            Cell(name if index == 0 else "", strong=True),
                            Cell(f"{label} ({_rated_text(group)})", grey=dark),
                            self._bar_cell(group, view, allowed),
                            Cell(self._means(group, view, allowed), grey=dark),
                        ),
                        _tip(
                            f"{name} · {label}"
                            + ("\nNo comparison: no set has enough rated outputs on both sides." if dark else ""),
                            group,
                        ),
                    )
                )
        self._cap_note(len(result.rows), result.total, "triggers")
        self.trigger_table.set_rows(
            tuple(rows),
            "No trigger metadata is recorded for the LoRAs in this scope."
            if self.scan is not None and not self.scan.trigger_metadata_unavailable
            else "Trigger metadata could not be read.",
        )
        emphasis = []
        for entry in result.emphasis:
            _kind, lora, phrase, weight = entry.key
            group = entry.group
            sparse = self._all_low(group, view)
            emphasis.append(
                Row(
                    entry.key,
                    (
                        Cell(phrase, strong=True),
                        Cell(f"w = {weight:.2f} ({_rated_text(group)})", grey=sparse),
                        self._bar_cell(group, view),
                        Cell(self._means(group, view), grey=sparse),
                    ),
                    _tip(f"{phrase} explicit weight {weight:.2f}", group),
                )
            )
        self.emphasis_table.set_rows(tuple(emphasis), "No explicit (phrase:number) emphasis is recorded.")
        if not view.lora or not result.matrix_rows:
            self.emphasis_matrix.set_data((), (), {}, "Choose a LoRA in the scope bar to see emphasis × weight.")
            return
        cells = {}
        for (row, column), group in result.matrix.items():
            low, high = result.columns[column]
            weight = result.matrix_rows[row][0]
            count = group.rated(view.metric)
            grey = count < view.min_samples
            cells[row, column] = (
                None if grey else mean(group.counts(view.metric)),
                count,
                grey,
                ("emphweight", view.lora, result.phrase, weight, low, high),  # weight: absent, plain or explicit
                _tip(
                    f"{result.phrase} {result.matrix_rows[row][1]} · {display_label(view.lora)} weight [{low:g}, {high:g})",
                    group,
                ),
                "",
            )
        self.emphasis_matrix.set_data(
            tuple(label for _w, label in result.matrix_rows),
            tuple(f"{low:g}–{high:g}" for low, high in result.columns),
            cells,
            "",
            64,
        )

    # ----------------------------------------------------------------------------------------- inspection

    def _chart_selected(self, key) -> None:
        if self._projecting:
            return
        sender = self.sender()
        for chart in self.charts:
            if chart is not sender:
                chart.select(None)
        self._select(key, keep_charts=True)
        if key is not None and key[0] in ("trigger", "emph", "emphweight") and key[2] != self._phrase:
            self._phrase = key[2]
            self._reselect = key
            self._reproject()

    def _select(self, key, keep_charts: bool = False) -> None:
        self.selection = key
        if not keep_charts:
            for chart in self.charts:
                chart.select(None)
            if key is None:
                self.overview._clear_table_selection()
        self.inspect.setEnabled(key is not None and self.scan is not None)
        self.selected_label.setText(
            "Click a bar, point, cell or row to select it." if key is None else self._describe(key)
        )

    @staticmethod
    def _describe(key) -> str:
        kind = key[0]
        if kind == "insight":
            exact = key[1] == "combination" and key[4][0] == key[4][1]
            return (
                f"Selected: observed {key[1]} · {key[2][0]}"
                + (f" · {display_label(key[3])}" if key[3] else "")
                + (f" · weights {' · '.join(f'{w:g}' for w in key[4][0])}" if exact else "")
            )
        if kind == "lora":
            return f"Selected: {display_label(key[1]) if key[1] else 'No LoRA'}"
        if kind == "model":
            return f"Selected: checkpoint {key[1]}"
        if kind == "weight":
            return f"Selected: {display_label(key[1])} weight [{key[2]:g}, {key[3]:g})"
        if kind == "pair":
            return f"Selected: outputs with both {display_label(key[1])} and {display_label(key[2])}"
        if kind == "single":
            return f"Selected: outputs with only {display_label(key[1])}"
        if kind == "combo":
            return "Selected: " + " + ".join(f"{display_label(n)} {w:g}" for n, w in key[1])
        if kind in ("term", "termweight"):
            return f"Selected: outputs with the term “{key[1]}”" + (
                f" at weight [{key[3]:g}, {key[4]:g})" if kind == "termweight" else ""
            )
        if kind == "trigger":
            return f"Selected: {key[2]} · {key[3]}"
        if kind == "emph":
            return f"Selected: {key[2]} at explicit weight {key[3]:.2f}"
        row = {"absent": "absent", "plain": "present, no explicit weight"}.get(key[3], f"explicit weight {key[3]:.2f}")
        return f"Selected: {key[2]} {row} · LoRA weight [{key[4]:g}, {key[5]:g})"

    def inspect_selected(self) -> None:
        if self._projecting or self.selection is None or self.result is None:
            return
        if self.gallery.runner.closed:
            return
        view, key, scan = self.result_view, self.selection, self.result_scan
        label = self._describe(key).removeprefix("Selected: ")
        self.inspect.setEnabled(False)  # the selection is resolved on a worker; no second click meanwhile
        self.selected_label.setText("Finding the outputs behind this selection…")

        def done(identities, error):
            if scan is not self.result_scan or key != self.selection or view != self.result_view:
                return
            self.inspect.setEnabled(self.selection is not None)
            self.selected_label.setText(self._describe(self.selection) if self.selection is not None else "")
            if error is not None:
                self.selected_label.setText("The outputs behind this selection could not be found.")
                return
            if not identities:
                self.selected_label.setText("No saved outputs are behind this selection.")
                return
            self.gallery.inspect_identities(identities, label)

        self.gallery.runner.submit(select_ratings(scan.records, view, key), done)
