"""Native LoRAs to test: edit a draft without disturbing saved vote history."""

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea, QVBoxLayout, QWidget


class TargetScope:
    def __init__(self, page, apply):
        layout = page.layout()
        title = QLabel("LoRAs to test")
        title.setProperty("textRole", "section")
        layout.addWidget(title)
        tooltip = QLabel("Unchecked LoRAs are excluded as targets and companions. Their votes are kept.")
        tooltip.setWordWrap(True)
        layout.addWidget(tooltip)
        row = QHBoxLayout()
        layout.addLayout(row)
        label = QLabel("Filter LoRA names")
        self.search = QLineEdit()
        label.setBuddy(self.search)
        row.addWidget(label)
        row.addWidget(self.search, 1)
        for text, value in (("Check all", True), ("Uncheck all", False)):
            button = QPushButton(text)
            button.clicked.connect(lambda _checked=False, item=value: self._set(item))
            row.addWidget(button)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setAccessibleName("Available LoRAs")
        self.body = QWidget()
        self.rows = QVBoxLayout(self.body)
        self.rows.setSpacing(6)
        self.rows.addStretch()
        scroll.setWidget(self.body)
        layout.addWidget(scroll, 1)
        self.status = QLabel()
        self.status.setProperty("textRole", "caption")
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        self.apply = QPushButton("Apply selection")
        self.apply.setProperty("role", "primary")
        self.reset = QPushButton("Reset changes")
        actions.addWidget(self.apply)
        actions.addWidget(self.reset)
        actions.addStretch()
        self.search.textChanged.connect(self._sync)
        self.apply.clicked.connect(lambda: apply(self._values()))
        self.reset.clicked.connect(lambda: self._set(None))
        self.choices = {}
        self.baseline = {}
        self._sync()

    def present(self, baseline):
        self.body.setUpdatesEnabled(False)
        try:
            if self.choices.keys() != baseline.keys():
                for checkbox in self.choices.values():
                    self.rows.removeWidget(checkbox)
                    checkbox.hide()
                    checkbox.deleteLater()
                self.choices = {}
                for name in baseline:
                    checkbox = QCheckBox(name.replace("&", "&&"))
                    checkbox.setAccessibleName(name)
                    checkbox.toggled.connect(self._sync)
                    self.choices[name] = checkbox
                    self.rows.insertWidget(self.rows.count() - 1, checkbox)
            self.baseline = baseline
            self._set(None)
        finally:
            self.body.setUpdatesEnabled(True)

    def _values(self):
        return {key: widget.isChecked() for key, widget in self.choices.items()}

    def _set(self, value):
        for key, checkbox in self.choices.items():
            with QSignalBlocker(checkbox):
                checkbox.setChecked(self.baseline[key] if value is None else value)
        self._sync()

    def _sync(self, *_):
        text = self.search.text().casefold()
        shown = 0
        for key, checkbox in self.choices.items():
            visible = text in key.casefold()
            checkbox.setVisible(visible)
            shown += visible
        draft = self._values()
        self.status.setText(f"{sum(draft.values())} of {len(draft)} selected · {shown} shown")
        self.apply.setEnabled(draft != self.baseline)
        self.reset.setEnabled(draft != self.baseline)
