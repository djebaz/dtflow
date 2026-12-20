"""Synthetic-only LoRA Study design captures for issue #718."""

from pathlib import Path

from PySide6.QtCore import QFile, QIODevice, QPointF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPixmap, QPolygonF
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import QApplication, QGroupBox, QLabel, QPushButton

FORM = Path(__file__).resolve().parents[2] / "src/dtflow/ui/forms/lora_study.ui"


def _art(variant):
    """Illustrative geometric art; no saved outputs or inference."""
    art = QPixmap(470, 340)
    sky = QLinearGradient(0, 0, 0, 340)
    sky.setColorAt(0, QColor("#24365a" if variant == "A" else "#40345e"))
    sky.setColorAt(1, QColor("#b78f9e" if variant == "A" else "#dfac83"))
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
            ("#31544f" if variant == "A" else "#4b5a40", [(0, 298), (166, 230), (312, 292), (470, 244)]),
        ):
            painter.setBrush(QColor(color))
            painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in (*ridge, (470, 340), (0, 340))]))
    finally:
        painter.end()
    return art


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
            explorer.pages.addWidget(root)
            explorer.pages.setCurrentWidget(root)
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
                widget(QLabel, f"variant{variant}").setAccessibleName(f"Synthetic image {variant}")
            widget(QPushButton, "previousCase").setEnabled(False)
            widget(QPushButton, "nextCase").setEnabled(False)
            if effect:
                widget(QGroupBox, "variantACard").setTitle("Image A · Zero control")
                widget(QPushButton, "answerA").setEnabled(False)
                widget(QPushButton, "revealSettings").hide()
            widget(QPushButton, "answerB").setFocus(Qt.FocusReason.TabFocusReason)
            QApplication.processEvents()
            for variant in "AB":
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
