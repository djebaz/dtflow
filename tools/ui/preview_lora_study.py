"""Synthetic-only LoRA Study design captures for issue #718."""

from pathlib import Path

from PySide6.QtCore import QFile, QIODevice, Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import QApplication, QGroupBox, QLabel, QPushButton

FORM = Path(__file__).resolve().parents[2] / "src/dtflow/ui/forms/lora_study.ui"


def _art(variant):
    """Illustrative geometric art; no saved outputs or inference."""
    art = QPixmap(350, 260)
    art.fill(QColor("#3b5483" if variant == "A" else "#605582"))
    painter = QPainter(art)
    try:
        painter.setBrush(QColor("#f3d9a1"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(238, 36, 54, 54)
        painter.fillRect(0, 170 if variant == "A" else 156, 350, 104, QColor("#345e56"))
    finally:
        painter.end()
    return art


def preview_lora_study(out, state_names, capture):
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
            root.resize(1200, 760)
            widget(QLabel, "caseStatus").setText(
                "Refine weight · Question 2 of 2" if effect else "Discovery · Case 1 of 4 · Question 1 of 2"
            )
            widget(QLabel, "caseContext").setText(
                "Target: demo-paper-grain · A is the zero control · Positive weights hidden"
                if effect
                else "Effective prompt: Illustrated hills under a paper moon. · Weights hidden"
            )
            widget(QLabel, "voteQuestion").setText(
                "Which images add enough of the intended target LoRA effect compared with the zero control?"
                if effect
                else "Which images follow the prompt well enough?"
            )
            for variant in "AB":
                widget(QLabel, f"variant{variant}").setPixmap(_art(variant))
                widget(QLabel, f"variant{variant}").setAccessibleName(f"Synthetic image {variant}")
            widget(QPushButton, "previousCase").setEnabled(False)
            widget(QPushButton, "nextCase").setEnabled(False)
            if effect:
                widget(QGroupBox, "variantACard").setTitle("Image A · Zero control")
                widget(QPushButton, "answerA").setEnabled(False)
                widget(QPushButton, "revealSettings").hide()
            root.show()
            widget(QPushButton, "answerB").setFocus(Qt.FocusReason.TabFocusReason)
            QApplication.processEvents()
            capture(root, out, name)
        finally:
            root.close()
            root.deleteLater()
