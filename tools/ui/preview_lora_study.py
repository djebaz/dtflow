"""Synthetic-only LoRA Study design captures for issue #718."""

from pathlib import Path

from PySide6.QtCore import QFile, QIODevice, QPointF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPixmap, QPolygonF
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import QApplication, QGroupBox, QLabel, QLineEdit, QPushButton, QTabWidget, QWidget

FORM = Path(__file__).resolve().parents[2] / "src/dtflow/ui/forms/lora_study.ui"


def _art(variant):
    """Illustrative geometric art; no saved outputs or inference."""
    art = QPixmap(470, 340)
    colors = {
        "A": ("#24365a", "#b78f9e", "#31544f"),
        "B": ("#40345e", "#dfac83", "#4b5a40"),
        "C": ("#273d58", "#90a8a9", "#325751"),
        "D": ("#51405f", "#be8b79", "#4f5144"),
        "E": ("#2b4662", "#a9b69e", "#315e4b"),
    }
    top, bottom, landscape = colors[variant]
    sky = QLinearGradient(0, 0, 0, 340)
    sky.setColorAt(0, QColor(top))
    sky.setColorAt(1, QColor(bottom))
    painter = QPainter(art)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(art.rect(), sky)
        painter.setBrush(QColor("#f3d9a1"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(302, 42, 68, 68)
        for color, ridge in (
            ("#79738d", [(0, 212), (104, 119), (173, 174), (229, 131), (350, 217), (470, 164)]),
            ("#49667a", [(0, 251), (113, 188), (198, 227), (289, 178), (470, 247)]),
            (landscape, [(0, 298), (166, 230), (312, 292), (470, 244)]),
        ):
            painter.setBrush(QColor(color))
            painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in (*ridge, (470, 340), (0, 340))]))
    finally:
        painter.end()
    return art.copy(65, 0, 340, 340)


def preview_lora_study(shell, out, state_names, capture):
    explorer = shell.gallery.explorer
    tabs = explorer.tab_buttons["triggers"].parentWidget().layout()
    study = QPushButton("LoRA Study")
    study.setProperty("role", "galleryMode")
    study.setCheckable(True)
    study.setSizePolicy(explorer.tab_buttons["triggers"].sizePolicy())
    study.setMinimumWidth(explorer.tab_buttons["triggers"].minimumWidth())
    explorer.tab_group.addButton(study)
    tabs.insertWidget(tabs.count() - 1, study)
    # The star-rating scope and drill-down controls do not apply to a controlled study.
    explorer.analyze.parentWidget().hide()
    explorer.info.parentWidget().hide()
    explorer.selected_label.parentWidget().hide()
    explorer.overlay.hide()
    study.setChecked(True)
    for name in state_names:
        form = QFile(str(FORM))
        if not form.open(QIODevice.OpenModeFlag.ReadOnly):
            raise RuntimeError("Could not open LoRA Study design form.")
        try:
            root = QUiLoader().load(form)
        finally:
            form.close()
        if root is None:
            raise RuntimeError("Could not load LoRA Study design form.")
        try:

            def widget(cls, object_name, view=root):
                child = view.findChild(cls, object_name)
                if child is None:
                    raise RuntimeError(f"Missing LoRA Study object: {object_name}")
                return child

            effect = name == "lora-study-refine-effect"
            refining = effect or name == "lora-study-refine-prompt"
            companions = name == "lora-study-discovery-companions"
            variants = "ABCDE" if refining else "ABCD"
            selected = "BD" if effect or companions else ""
            widget(QLabel, "caseStatus").setText(
                f"Refine weight · demo-paper-grain · Question {2 if effect else 1} of 2"
                if refining
                else f"Discovery · Case 1 of 4 · Question {2 if companions else 1} of 2"
            )
            widget(QLabel, "caseContext").setText(
                "Target: demo-paper-grain · A is the zero control · Positive weights hidden"
                if effect
                else "Target LoRA: demo-paper-grain"
                if companions
                else "Effective prompt: Illustrated hills under a paper moon."
            )
            widget(QLabel, "companionContext").setVisible(effect or companions)
            widget(QLabel, "companionContext").setText(
                "Fixed companions (not rated): demo-ink-outline"
                if effect
                else "Other LoRAs: demo-ink-outline · demo-soft-glow"
            )
            widget(QPushButton, "fullPrompt").setVisible(not effect and not companions)
            widget(QLabel, "voteQuestion").setText(
                "Which images add enough of the intended target LoRA effect compared with the zero control?"
                if effect
                else "Which images preserve the companion LoRA effects?"
                if companions
                else "Which images follow the prompt well enough?"
            )
            widget(QLabel, "keyboardHint").setText(
                "1–5 or Ctrl+click to select · Enter saves the selection · Only missing grades are recorded"
                if refining
                else "A–D answer directly · 1–4 or Ctrl+click select multiple · Enter saves the selection · Click to inspect"
            )
            widget(QLabel, "selectionStatus").setText(
                "Prompt fidelity: Image B · Selected: B, D"
                if companions
                else "Selected: B, D"
                if effect
                else "No images selected"
            )
            widget(QPushButton, "editPreviousAnswer").setVisible(companions or effect)
            widget(QPushButton, "saveSelection").setEnabled(bool(selected))
            widget(QPushButton, "nonePass").setText(
                "None pass · N" if refining else "None visible · N" if companions else "None fit · N"
            )
            for position, variant in enumerate("ABCDE", start=1):
                card = widget(QGroupBox, f"variant{variant}Card")
                card.setVisible(variant in variants)
                card.setProperty("selected", variant in selected)
                answer = widget(QPushButton, f"answer{variant}")
                answer.setVisible(variant in variants)
                if refining:
                    answer.setText(f"{position} · {variant}")
                widget(QLabel, f"variant{variant}").setAccessibleName(f"Synthetic image {variant}")
            widget(QPushButton, "backToResults").setVisible(refining)
            for object_name in ("previousCase", "nextCase", "saveNote", "revealSettings"):
                widget(QPushButton, object_name).setVisible(not refining)
            widget(QLineEdit, "voteNote").setVisible(not refining)
            widget(QPushButton, "previousCase").setEnabled(False)
            widget(QPushButton, "nextCase").setEnabled(False)
            if refining:
                results = widget(QWidget, "studyResults")
                results.layout().addWidget(widget(QWidget, "voteScreen"))
                widget(QTabWidget, "studyTabs").setCurrentWidget(results)
            if effect:
                widget(QGroupBox, "variantACard").setTitle("Image A · Zero control")
                widget(QPushButton, "answerA").setEnabled(False)
                widget(QPushButton, "answerA").setText("A · Zero control")
            explorer.pages.addWidget(root)
            explorer.pages.setCurrentWidget(root)
            widget(QPushButton, "answerB").setFocus(Qt.FocusReason.TabFocusReason)
            QApplication.processEvents()
            for variant in variants:
                canvas = widget(QLabel, f"variant{variant}")
                canvas.setPixmap(
                    _art(variant).scaled(
                        canvas.width() - 24,
                        canvas.height() - 24,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
            explorer.overlay.hide()  # the rating explorer queues its own first-show overlay
            capture(shell.form, out, name)
        finally:
            explorer.pages.removeWidget(root)
            root.deleteLater()
