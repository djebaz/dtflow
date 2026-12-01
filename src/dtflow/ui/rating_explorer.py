"""Window-owned, explicitly refreshed rating comparison projection inside Images."""

from datetime import datetime
from pathlib import Path
from threading import Event

from PySide6.QtCore import QAbstractTableModel, QEvent, QFile, QIODevice, QObject, Qt
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import QComboBox, QHeaderView, QLabel, QPushButton, QTableView

from dtflow.core.models import ValidationError
from dtflow.core.rating_analysis import GROUPS, group_path
from dtflow.services.rating_analysis import analyze_ratings


class ComparisonModel(QAbstractTableModel):
    HEADERS = (
        "Setting",
        "Outputs",
        "Attempts",
        "Adherence 1–5",
        "Quality 1–5",
        "Unrated A / Q",
        "Missing sidecar",
        "Evidence",
    )

    def __init__(self, parent):
        super().__init__(parent)
        self.rows = ()
        self.controlled = ""

    def replace(self, rows, controlled=""):
        self.beginResetModel()
        self.rows = rows
        self.controlled = controlled
        self.endResetModel()

    def rowCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else len(self.rows)

    def columnCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.HEADERS[section] if 0 <= section < len(self.HEADERS) else None
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.rows):
            return None
        row = self.rows[index.row()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole, Qt.ItemDataRole.AccessibleTextRole):
            sparse = min(sum(row.adherence[1:]), sum(row.quality[1:])) < 10
            values = (
                row.label,
                str(row.outputs),
                str(row.attempts),
                " · ".join(str(n) for n in row.adherence[1:]),
                " · ".join(str(n) for n in row.quality[1:]),
                f"{row.adherence[0]} / {row.quality[0]}",
                str(row.missing_metadata),
                "Sparse (<10 rated)"
                if sparse
                else (f"Controlled ({self.controlled})" if self.controlled else "Observational"),
            )
            if role == Qt.ItemDataRole.ToolTipRole and index.column() in (3, 4):
                counts = row.adherence if index.column() == 3 else row.quality
                return "\n".join(f"{level}/5: {counts[level]}" for level in range(1, 6)) + f"\nUnrated: {counts[0]}"
            return values[index.column()] if 0 <= index.column() < len(values) else None
        return None


class RatingExplorer(QObject):
    def __init__(self, gallery):
        super().__init__(gallery.page)
        self.gallery = gallery
        self._revision = 0
        self._running = False
        self._cancel = Event()
        self.host = gallery._widget("galleryAnalysisHost")
        self.toggle = gallery._widget("galleryAnalysisButton", QPushButton)
        source = QFile(str(Path(__file__).with_name("forms") / "rating_explorer.ui"))
        if not source.open(QIODevice.OpenModeFlag.ReadOnly):
            raise OSError("Cannot open rating comparison form")
        try:
            self.form = QUiLoader().load(source, self.host)
        finally:
            source.close()
        if self.form is None:
            raise OSError("Cannot load rating comparison form")
        self.host.layout().addWidget(self.form)
        self.grouping = self.form.findChild(QComboBox, "comparisonGrouping")
        self.refresh = self.form.findChild(QPushButton, "comparisonRefresh")
        self.cancel = self.form.findChild(QPushButton, "comparisonCancel")
        self.status = self.form.findChild(QLabel, "comparisonStatus")
        self.table = self.form.findChild(QTableView, "comparisonTable")
        self.grouping.addItems(tuple(GROUPS))
        self.model = ComparisonModel(self.table)
        self.table.setModel(self.model)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for column, width in ((0, 260), (3, 150), (4, 150), (7, 150)):
            self.table.setColumnWidth(column, width)
        self.table.verticalHeader().hide()
        self.refresh.clicked.connect(self.start)
        self.cancel.clicked.connect(lambda: self.invalidate("Cancelled. Refresh to start a new comparison."))
        self.grouping.currentTextChanged.connect(lambda: self.invalidate("Parameter changed. Refresh comparisons."))
        self.toggle.toggled.connect(self._toggle)
        self.form.installEventFilter(self)
        gallery.runner.shutdown_started.connect(self.shutdown)

    def eventFilter(self, watched, event):
        if watched is self.form and event.type() == QEvent.Type.Hide:
            self.invalidate("Comparison hidden. Refresh to read current data.")
        return False

    def _toggle(self, checked):
        self.host.setVisible(checked)
        if checked:
            self.start()
        else:
            self.invalidate("Refresh to compare the current filters.")

    def shutdown(self):
        self.invalidate("Closing.")

    def invalidate(self, message="Gallery filters changed. Refresh comparisons."):
        self._revision += 1
        self._cancel.set()
        self.model.replace(())
        self.status.setText(message)

    def start(self):
        gallery = self.gallery
        if self._running or gallery.runner.closed or not gallery._active or not self.form.isVisible():
            return
        if gallery._snapshot_at or gallery._refresh_failing:
            self.invalidate("Comparisons require live state, not the browsing snapshot. Retry Gallery refresh first.")
            return
        try:
            query, mode = gallery._query(offset=0), group_path(self.grouping.currentText())
        except ValidationError as exc:
            self.invalidate(str(exc))
            return
        self.invalidate("Reading saved configurations and ratings…")
        revision = self._revision
        self._cancel = Event()
        self._running = True
        self.refresh.setEnabled(False)
        self.cancel.setEnabled(True)

        def done(report, error):
            self._running = False
            self.refresh.setEnabled(True)
            self.cancel.setEnabled(False)
            if revision != self._revision or not gallery._active or not self.form.isVisible():
                return
            if error is not None:
                self.status.setText("Comparisons unavailable. No complete result was produced; refresh to retry.")
                return
            self.model.replace(report.rows, report.controlled_basis)
            timestamp = datetime.now().astimezone().strftime("%H:%M:%S")
            text = (
                f"As of {timestamp}: {report.scanned:,} saved still-image outputs analyzed across the current filters "
                f"(not just the loaded page); {report.missing_metadata:,} missing sidecars. "
                "LoRA groups can overlap; counts are not independent trials. Refresh after rating edits."
            )
            if report.partial:
                text = "PARTIAL — " + report.partial + " " + text
            if mode == "trigger":
                text += " Trigger words are current exact-content metadata, not historical declarations; unbound/empty metadata is unknown."
                if report.trigger_metadata_unavailable:
                    text += " Trigger metadata could not be read; trigger classifications are unknown."
            if mode in ("trigger", "prefix"):
                text += " Only explicit (phrase:number) weights are classified; other emphasis syntax is unclassified."
            self.status.setText(text)

        gallery.runner.submit(analyze_ratings(gallery.state_dir, query, mode, self._cancel), done)
