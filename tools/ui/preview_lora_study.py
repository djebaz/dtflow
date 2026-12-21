"""Synthetic-only LoRA Study design captures for issue #718."""

from pathlib import Path

from PySide6.QtCore import QFile, QIODevice, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPixmap, QPolygonF
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import (
    QApplication,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from dtflow.ui.activity_strip import Aggregate
from dtflow.ui.gallery_detail_preview import ASSETS
from dtflow.ui.progress_model import ProgressSnapshot, QueueSnapshot, QueueTotals

from preview_lora_study_results import FOLLOWUP_STATES, preview_results, preview_targets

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


def _show_refinement_progress(shell):
    """Populate the shared queue bar without creating a queue or starting a job."""
    totals = QueueTotals("preview-lora-refinement", settled=2, total=3, succeeded=2, running=1)
    stages = (("Sampling", 1),)
    steps, frames = (12, 24, 1), (0, 0, 0)
    queue = QueueSnapshot(totals, (), stages, steps, frames, 0.5)
    snapshot = ProgressSnapshot((queue,), 2, 3, (), stages, steps, frames)
    strip = shell.progress_strip
    strip.start("run", "Queue progress", total=3)
    strip.update("run", 2, 3, detail="Synthetic LoRA refinement")
    strip.set_aggregate(Aggregate(snapshot, elapsed="0:24", eta="~0:10 left"))


def preview_lora_study(shell, out, state_names, capture):
    explorer = shell.gallery.explorer
    tabs = explorer.tab_buttons["triggers"].parentWidget().layout()
    study = QPushButton("LoRA Study")
    study.setProperty("role", "galleryMode")
    study.setCheckable(True)
    study.setIcon(QIcon(str(ASSETS / "flask-conical.svg")))
    study.setIconSize(explorer.tab_buttons["triggers"].iconSize())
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
        size = shell.form.size()
        compact = name.endswith("-compact")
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

            if name == "lora-study-vote-empty":
                widget(QWidget, "voteScreen").hide()
                empty = QWidget()
                layout = QVBoxLayout(empty)
                layout.setContentsMargins(16, 16, 16, 16)
                title = QLabel("No cases available")
                title.setProperty("textRole", "section")
                layout.addWidget(title)
                label = QLabel("No eligible saved comparisons match the current LoRA selection.")
                label.setWordWrap(True)
                layout.addWidget(label)
                button = QPushButton("LoRAs to test")
                tabs = widget(QTabWidget, "studyTabs")
                target_page = widget(QWidget, "studyTargets")
                preview_targets(target_page)
                button.clicked.connect(
                    lambda _checked=False, tabs=tabs, target_page=target_page: tabs.setCurrentWidget(target_page)
                )
                layout.addWidget(button, alignment=Qt.AlignmentFlag.AlignLeft)
                layout.addStretch()
                widget(QWidget, "studyVote").layout().addWidget(empty)
                explorer.pages.addWidget(root)
                explorer.pages.setCurrentWidget(root)
                QApplication.processEvents()
                explorer.overlay.hide()
                capture(shell.form, out, name)
                continue

            if (
                name.startswith("lora-study-results")
                or name in FOLLOWUP_STATES
                or name
                in {
                    "lora-study-targets",
                    "lora-study-refine-missing",
                    "lora-study-generation-confirmation",
                }
            ):
                targets = name == "lora-study-targets"
                page = widget(QWidget, "studyTargets" if targets else "studyResults")
                scroll_to_details = False
                if targets:
                    preview_targets(page)
                else:
                    scroll, scroll_to_details = preview_results(
                        page,
                        name,
                        open_queues=shell._show_queue,
                        show_progress=lambda: _show_refinement_progress(shell),
                        artwork=_art,
                    )
                widget(QTabWidget, "studyTabs").setCurrentWidget(page)
                explorer.pages.addWidget(root)
                explorer.pages.setCurrentWidget(root)
                if compact:
                    shell.form.resize(1050, 720)
                QApplication.processEvents()
                explorer.overlay.hide()
                if scroll_to_details:
                    scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
                    QApplication.processEvents()
                if name == "lora-study-refine-running":
                    _show_refinement_progress(shell)
                capture(shell.form, out, name)
                continue

            revealed = name == "lora-study-vote-revealed"
            editing = name == "lora-study-vote-edit"
            effect = name in {"lora-study-refine-effect", "lora-study-refine-compact"}
            refining = effect or name == "lora-study-refine-prompt"
            stack_case = name == "lora-study-vote-stack"
            pair_case = name == "lora-study-vote-pair"
            companions = name == "lora-study-discovery-companions" or revealed or stack_case
            variants = "ABCDE" if refining else "ABC" if stack_case else "AB" if pair_case else "ABCD"
            selected = "BC" if stack_case else "BD" if effect or companions else "B" if editing else ""
            widget(QLabel, "caseStatus").setText("Refine weight" if refining else "Discovery · Case 1 of 4")
            widget(QLabel, "questionNumber").setText(f"Question {2 if effect or companions else 1} of 2")
            if stack_case:
                widget(QLabel, "caseStatus").setText("Discovery · LoRA stack comparison")
            if effect:
                context = ("", "", "Fixed companions (not rated):", "demo-ink-outline")
                chips = ("Target LoRA: demo-paper-grain",)
            elif stack_case:
                context = ("Shared LoRAs:", "", "", "")
                chips = ("demo-ink-outline", "demo-soft-glow")
            elif companions:
                context = ("Other LoRAs:", "", "Target LoRA:", "demo-paper-grain")
                chips = ("demo-ink-outline", "demo-soft-glow")
            else:
                context = ("Prompt:", "Illustrated hills under a paper moon.", "", "")
                chips = ()
            for object_name, value in zip(
                ("primaryContextLabel", "primaryContextValue", "secondaryContextLabel", "secondaryContextValue"),
                context,
                strict=True,
            ):
                field = widget(QLabel, object_name)
                field.setTextFormat(Qt.TextFormat.PlainText)
                field.setText(value)
                field.setVisible(bool(value))
            primary = widget(QWidget, "primaryContext")
            chip_row = widget(QHBoxLayout, "primaryContextLayout")
            for name_text in chips:
                chip = QLabel(name_text, primary)
                chip.setTextFormat(Qt.TextFormat.PlainText)
                chip.setProperty("role", "studyContextChip")
                chip_row.addWidget(chip)
            widget(QWidget, "secondaryContext").setVisible((effect or companions) and not stack_case)
            widget(QPushButton, "fullPrompt").setVisible(not effect and not companions)
            widget(QLabel, "voteQuestion").setText(
                "Which images add enough of the intended target LoRA effect compared with the zero control?"
                if effect
                else "Which images best preserve the effects of the shared LoRAs?"
                if stack_case
                else "Which images preserve the companion LoRA effects?"
                if companions
                else "Which images follow the prompt well enough?"
            )
            widget(QLabel, "keyboardHint").setText(
                "1–5 (number row or numpad) or Ctrl+click to select · Enter saves · Only missing grades are recorded"
                if refining
                else f"A–{variants[-1]} answer directly · 1–{len(variants)} (number row or numpad) or Ctrl+click select multiple · Enter saves"
            )
            previous = widget(QLabel, "previousAnswerStatus")
            previous.setText("Prompt fidelity: Image B")
            previous.setVisible(companions or editing)
            if editing:
                widget(QLabel, "caseStatus").setText("Discovery · Case 1 of 4 · Editing saved vote")
                previous.setText("Current answer: B · Companion effects: B, D")
            selection = widget(QLabel, "selectionStatus")
            selection.setText(f"{len(selected)} selected · {', '.join(selected)}" if selected else "No images selected")
            selection.setProperty("nonzero", bool(selected))
            selection.style().unpolish(selection)
            selection.style().polish(selection)
            edit_button = widget(QPushButton, "editPreviousAnswer")
            edit_button.setVisible(companions or effect or editing)
            if editing:
                edit_button.setText("Keep current answer")
                widget(QPushButton, "saveSelection").setText("Update answer · Enter")
                widget(QPushButton, "revealSettings").setText("Reveal weights and settings")
            widget(QPushButton, "saveSelection").setEnabled(bool(selected))
            widget(QPushButton, "nonePass").setText(
                "None pass · N" if refining else "None visible · N" if companions else "None fit · N"
            )
            variant_layout = widget(QHBoxLayout, "variantLayout")
            for position, variant in enumerate("ABCDE", start=1):
                variant_layout.setStretch(position - 1, int(variant in variants))
                card = widget(QGroupBox, f"variant{variant}Card")
                card.setVisible(variant in variants)
                card.setProperty("selected", variant in selected)
                mark = widget(QLabel, f"selected{variant}")
                policy = mark.sizePolicy()
                policy.setRetainSizeWhenHidden(not (compact and effect and variant == "A"))
                mark.setSizePolicy(policy)
                mark.setVisible(variant in selected)
                widget(QLabel, f"control{variant}").setVisible(effect and variant == "A")
                answer = widget(QPushButton, f"answer{variant}")
                answer.setProperty("controlVariant", "studyAction")
                widget(QPushButton, f"inspect{variant}").setProperty("controlVariant", "studyAction")
                answer.setVisible(variant in variants)
                if refining:
                    answer.setText(f"{position} · {variant}")
                widget(QLabel, f"variant{variant}").setAccessibleName(f"Synthetic image {variant}")
            widget(QPushButton, "backToResults").setVisible(refining)
            for object_name in ("previousCase", "nextCase", "saveNote", "revealSettings"):
                widget(QPushButton, object_name).setVisible(not refining)
            widget(QLineEdit, "voteNote").setVisible(not refining)
            widget(QLabel, "revealWarning").setVisible(not refining)
            widget(QPushButton, "previousCase").setEnabled(False)
            widget(QPushButton, "nextCase").setEnabled(False)
            if refining:
                results = widget(QWidget, "studyResults")
                results.layout().addWidget(widget(QWidget, "voteScreen"))
                widget(QTabWidget, "studyTabs").setCurrentWidget(results)
            if effect:
                widget(QGroupBox, "variantACard").setAccessibleName("Image A, zero control")
                widget(QPushButton, "answerA").setEnabled(False)
                widget(QPushButton, "answerA").setText("A · Zero control")
            for object_name in ("nonePass", "tieAnswer", "cannotTell", "skipQuestion"):
                widget(QPushButton, object_name).setProperty("controlVariant", "studyAction")
            if revealed:
                vote = widget(QWidget, "voteScreen")
                widget(QLabel, "caseStatus").setText("Discovery · Case 1 of 4 · Revealed")
                widget(QLabel, "revealWarning").setText("Answers entered after Reveal are not blind.")
                reveal_settings = widget(QPushButton, "revealSettings")
                reveal_settings.setText("Hide revealed settings")
                panel = QGroupBox()
                panel.setProperty("role", "sectionCard")
                panel_layout = QVBoxLayout(panel)
                panel_layout.setContentsMargins(12, 8, 12, 8)
                panel_layout.addWidget(QLabel("Target LoRA: demo-paper-grain · Checkpoint: demo-checkpoint"))
                panel_layout.addWidget(QLabel("A: 1.0    B: 0.5    C: 0    D: Removed"))
                vote.layout().insertWidget(vote.layout().count() - 1, panel)

                def toggle_settings(_checked=False, panel=panel, button=reveal_settings):
                    opening = panel.isHidden()
                    panel.setVisible(opening)
                    button.setText("Hide revealed settings" if opening else "View revealed settings")

                reveal_settings.clicked.connect(toggle_settings)
            inspection = QGroupBox()
            inspection.setProperty("role", "sectionCard")
            inspection_layout = QVBoxLayout(inspection)
            inspection_layout.setContentsMargins(12, 8, 12, 8)
            inspection_header = QHBoxLayout()
            inspection_layout.addLayout(inspection_header)
            inspection_title = QLabel()
            inspection_title.setProperty("textRole", "section")
            inspection_header.addWidget(inspection_title, 1)
            close_inspection = QPushButton("Close")
            inspection_header.addWidget(close_inspection)
            inspection_content = QLabel()
            inspection_content.setAlignment(Qt.AlignmentFlag.AlignCenter)
            inspection_content.setWordWrap(True)
            inspection_layout.addWidget(inspection_content)
            inspection.hide()
            vote_screen = widget(QWidget, "voteScreen")
            vote_screen.layout().insertWidget(2, inspection)
            cards_layout = widget(QHBoxLayout, "variantLayout")
            cards = [cards_layout.itemAt(i).widget() for i in range(len(variants))]

            def open_inspection(
                letter, panel=inspection, title=inspection_title, content=inspection_content, cards=cards
            ):
                title.setText(f"Inspect {letter}" if letter else "Full prompt")
                if letter:
                    content.setPixmap(_art(letter).scaled(230, 230, Qt.AspectRatioMode.KeepAspectRatio))
                    content.setAccessibleName(f"Synthetic variant {letter}")
                else:
                    content.setText("Illustrated hills under a paper moon.")
                    content.setAccessibleName("")
                for card in cards:
                    card.hide()
                panel.show()

            def close_preview_inspection(_checked=False, panel=inspection, cards=cards):
                panel.hide()
                for card in cards:
                    card.show()

            for letter in variants:
                widget(QPushButton, f"inspect{letter}").clicked.connect(
                    lambda _checked=False, letter=letter, show=open_inspection: show(letter)
                )
            widget(QPushButton, "fullPrompt").clicked.connect(lambda _checked=False, show=open_inspection: show(None))
            close_inspection.clicked.connect(close_preview_inspection)
            explorer.pages.addWidget(root)
            explorer.pages.setCurrentWidget(root)
            if name in {"lora-study-vote-inspect", "lora-study-vote-full-prompt"}:
                open_inspection("B" if name.endswith("inspect") else None)
                QApplication.processEvents()
                explorer.overlay.hide()
                capture(shell.form, out, name)
                continue
            if compact:
                shell.form.resize(1050, 720)
            widget(QPushButton, "inspectB" if effect else "inspectC").setFocus(Qt.FocusReason.TabFocusReason)
            QApplication.processEvents()
            canvases = [widget(QLabel, f"variant{variant}") for variant in variants]
            artwork_width = min(canvas.width() for canvas in canvases) - 24
            artwork_height = min(canvas.height() for canvas in canvases) - 24
            for variant, canvas in zip(variants, canvases, strict=True):
                canvas.setPixmap(
                    _art(variant).scaled(
                        artwork_width,
                        artwork_height,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
            explorer.overlay.hide()  # the rating explorer queues its own first-show overlay
            QApplication.processEvents()
            bounds = []
            artwork = []
            for variant in variants:
                card = widget(QGroupBox, f"variant{variant}Card")
                at = card.mapTo(shell.form, QPoint())
                bounds.append(f"{variant}=({at.x()},{at.y()},{card.width()},{card.height()})")
                canvas = widget(QLabel, f"variant{variant}")
                pixmap = canvas.pixmap()
                inset = QPoint((canvas.width() - pixmap.width()) // 2, (canvas.height() - pixmap.height()) // 2)
                at = canvas.mapTo(shell.form, inset)
                artwork.append(f"{variant}=({at.x()},{at.y()},{pixmap.width()},{pixmap.height()})")
            print(f"{name} window: {shell.form.width()}×{shell.form.height()}", flush=True)
            print(f"{name} card bounds: {' '.join(bounds)}", flush=True)
            print(f"{name} artwork bounds: {' '.join(artwork)}", flush=True)
            capture(shell.form, out, name)
        finally:
            shell.progress_strip.finish("run")
            shell.progress_strip.set_aggregate(None)
            explorer.pages.removeWidget(root)
            root.deleteLater()
            if compact:
                shell.form.resize(size)
