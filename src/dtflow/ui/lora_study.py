"""Native LoRA Study voting page; image decoding and session I/O stay off Qt."""

import asyncio
from functools import partial
from html import escape
import json
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QSize, Qt, QTimer
from PySide6.QtGui import QGuiApplication, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from dtflow.services.lora_study.refinement_queues import RefinementError
from dtflow.services.lora_study.session import ReviewSession
from dtflow.ui.image_ratings import _editing_text, _rating_key
from dtflow.ui.lora_study_results import StudyResults, table as result_table, weight_text
from dtflow.ui.lora_study_targets import TargetScope

FORM = Path(__file__).with_name("forms") / "lora_study.ui"
LETTERS = "ABCDEFGHIJ"
DISCOVERY = ("prompt_fidelity", "other_loras")
PROMPT_QUESTION = "Which images follow the prompt well enough?"
QUESTIONS = {
    "prompt_fidelity": PROMPT_QUESTION,
    "other_loras": "Which images best preserve the effects of the companion LoRAs?",
    "prompt": PROMPT_QUESTION,
    "effect": "Which images add enough of the intended target LoRA effect compared with the zero control?",
}
CONTROLS = {
    "nonePass": ("N", "none_fit"),
    "tieAnswer": ("T", "tie"),
    "cannotTell": ("U", "cannot_tell"),
    "skipQuestion": ("S", "skip"),
}


def _label(text=""):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    return widget


def _restyle(widget, name, value):
    if widget.property(name) != value:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()


def _image(path, limit=None):
    if not path or path.resolve() != path or not path.is_file():
        return None
    reader = QImageReader(str(path), b"png")
    size = reader.size()
    if not size.isValid() or size.width() * size.height() > 64_000_000:
        return None
    if limit is not None and max(size.width(), size.height()) > limit:
        reader.setScaledSize(size.scaled(QSize(limit, limit), Qt.AspectRatioMode.KeepAspectRatio))
    return reader.read()


class LoRAStudy(QObject):
    def __init__(self, host, gallery):
        super().__init__(host)
        from dtflow.ui.main_window import load_ui

        self.gallery = gallery
        self.session = ReviewSession(gallery.state_dir)
        self.root = load_ui(FORM, host)
        host.layout().addWidget(self.root)
        self.tabs = self.root.findChild(QWidget, "studyTabs")
        self.vote = self.w("voteScreen")
        self.tab = self.w("studyVote")
        self.status = _label()
        self.status.setWordWrap(True)
        self.status.setProperty("textRole", "supporting")
        self.tab.layout().insertWidget(0, self.status)
        self.toolbar = QHBoxLayout()
        self.tab.layout().insertLayout(0, self.toolbar)
        self.discovery = self.button("Discovery", self.toolbar, self._open_discovery)
        self.refine = self.button("Refine saved images", self.toolbar, self._open_refine)
        self.refresh = self.button("Refresh saved images", self.toolbar, self._load)
        self.toolbar.addStretch(1)
        self.results_page = self.w("studyResults")
        self.targets_page = self.w("studyTargets")
        self.results = StudyResults(
            self.results_page,
            lambda: self._load_results(refresh=True),
            self._save_order,
            self._result_action,
            self._inspect_saved_case,
        )
        self.targets = TargetScope(self.targets_page, self._apply_scope)
        self._results_dirty = True
        self._targets_loaded = False
        self._return_to_results = False
        self._refinement_poll = QTimer(self)
        self._refinement_poll.setInterval(2500)
        self._refinement_poll.timeout.connect(self._poll_refinements)
        self.tabs.currentChanged.connect(self._tab_changed)
        self.view = None
        self.question = None
        self.selected = set()
        self.shortcuts = {}
        self.pixmaps = {}
        self.image_paths = {}
        self.loaded_case = None
        self.busy = False
        self.active = False
        self.editing = False
        self.missing = False
        self._cards = {}
        self._chips = []
        self.fit_timer = QTimer(self)
        self.fit_timer.setSingleShot(True)
        self.fit_timer.timeout.connect(self._fit_all)
        self.w("voteNote").setMaxLength(400)
        for obj in (
            "primaryContextValue",
            "secondaryContextValue",
            "revealWarning",
            "previousAnswerStatus",
            "selectionStatus",
            "caseStatus",
            "keyboardHint",
            "voteQuestion",
        ):
            self.w(obj).setTextFormat(Qt.TextFormat.PlainText)
        for obj, fn in (
            ("previousCase", lambda: self._navigate(-1)),
            ("nextCase", lambda: self._navigate(1)),
            ("backToResults", self._back_from_refinement),
            ("saveNote", lambda: self._save_discovery("note")),
            ("revealSettings", self._reveal),
            ("fullPrompt", lambda: self._show_text("Prompt", self.view["case"]["prompt"])),
            ("saveSelection", self._save_selection),
            ("editPreviousAnswer", self._edit_or_keep),
        ):
            self.w(obj).clicked.connect(fn)
        for obj in CONTROLS:
            _restyle(self.w(obj), "controlVariant", "studyAction")
            self.w(obj).clicked.connect(lambda _checked=False, name=obj: self._action_button(name))
        self.w("editPreviousAnswer").setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.edit_second = QPushButton("Edit answer 2")
        layout = self.root.findChild(QHBoxLayout, "selectionLayout")
        layout.insertWidget(layout.count() - 1, self.edit_second)
        self.edit_second.clicked.connect(lambda: self._edit(DISCOVERY[1]))
        for letter in LETTERS:
            self._add_variant(letter)
        self._scroll_wide_rows()
        self.vote.hide()
        QApplication.instance().installEventFilter(self)

    def w(self, name):
        return self.root.findChild(QWidget, name)

    @staticmethod
    def button(text, layout, action):
        button = QPushButton(text)
        button.clicked.connect(action)
        layout.addWidget(button)
        return button

    def _add_variant(self, letter):
        grid = self.root.findChild(QHBoxLayout, "variantLayout")
        row = self.root.findChild(QHBoxLayout, "answersLayout")
        if letter <= "E":
            card, label, inspect, answer, mark, control = (
                self.w(name)
                for name in (
                    f"variant{letter}Card",
                    f"variant{letter}",
                    f"inspect{letter}",
                    f"answer{letter}",
                    f"selected{letter}",
                    f"control{letter}",
                )
            )
        else:
            card = QGroupBox()
            card.setProperty("role", "sectionCard")
            column = QVBoxLayout(card)
            badge = QHBoxLayout()
            column.addLayout(badge)
            chip, mark, control = _label(letter), _label("✓ Selected"), _label("Zero control")
            chip.setProperty("role", "studyVariantBadge")
            mark.setProperty("role", "studySelectionMark")
            control.setProperty("textRole", "caption")
            badge.addWidget(chip)
            badge.addWidget(control)
            badge.addStretch(1)
            badge.addWidget(mark)
            label = _label()
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            column.addWidget(label, 1)
            inspect = QPushButton(f"Inspect {letter}")
            column.addWidget(inspect)
            answer = QPushButton()
            grid.addWidget(card, 1)
            row.insertWidget(row.count() - len(CONTROLS), answer)
        label.setAccessibleName(f"Image {letter}")
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        label.setMinimumSize(18, 18)
        policy = mark.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        mark.setSizePolicy(policy)
        _restyle(inspect, "controlVariant", "studyAction")
        _restyle(answer, "controlVariant", "studyAction")
        inspect.clicked.connect(lambda _checked=False, label=letter: self._inspect(label))
        answer.clicked.connect(lambda _checked=False, label=letter: self._answer_variant(label))
        self._cards[letter] = (card, label, inspect, answer, mark, control)
        card.hide()
        answer.hide()

    def _scroll_wide_rows(self):
        # The pilot can offer up to ten images. Leave both rows in the normal
        # layout for compact five-image cases and scroll only when needed.
        self._strips = []
        vote_layout = self.vote.layout()
        for name, stretch in (("variantLayout", 1), ("answersLayout", 0)):
            row = self.root.findChild(QHBoxLayout, name)
            index = next(i for i in range(vote_layout.count()) if vote_layout.itemAt(i).layout() is row)
            vote_layout.takeAt(index)
            row.setParent(None)
            body = QWidget()
            body.setLayout(row)
            area = QScrollArea()
            area.setFrameShape(QFrame.Shape.NoFrame)
            area.setWidgetResizable(True)
            area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            area.setWidget(body)
            area.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding if stretch else QSizePolicy.Policy.Fixed
            )
            row.setSizeConstraint(QHBoxLayout.SizeConstraint.SetNoConstraint)
            vote_layout.insertWidget(index, area, stretch)
            self._strips.append((area, body, row))

    def activate(self):
        self.active = True
        if not self.busy:
            if self.view is None:
                self._load()
            else:
                self._tab_changed()

    def deactivate(self):
        self.active = False
        self._refinement_poll.stop()

    def _in_vote(self):
        return self.active and self.vote.isVisible() and self.tabs.currentWidget() is self.tab

    def _submit(self, operation, done=None, *, decode=True, force_decode=False, asynchronous=False, label="Working…"):
        if self.busy or self.gallery.runner.closed:
            return
        self.busy = True
        self.vote.setEnabled(False)
        self.tabs.tabBar().setEnabled(False)
        self.results_page.setEnabled(False)
        self.targets_page.setEnabled(False)
        for button in (self.discovery, self.refine, self.refresh):
            button.setEnabled(False)
        self.status.setText(label)
        current_case = self.loaded_case

        def work():
            result = operation()
            identity = (result.get("case") or {}).get("id") if decode and result else None
            if identity is not None and (force_decode or identity != current_case):
                paths = {item["label"]: self.session.image_paths.get(item["url"]) for item in result["case"]["images"]}
                return result, paths, {letter: _image(path, 1200) for letter, path in paths.items()}
            return result, None, None

        def finished(payload, error):
            self.busy = False
            self.vote.setEnabled(True)
            self.tabs.tabBar().setEnabled(True)
            self.results_page.setEnabled(True)
            self.targets_page.setEnabled(True)
            for button in (self.discovery, self.refine, self.refresh):
                button.setEnabled(True)
            if error is not None:
                self.status.setText(
                    str(error)
                    if isinstance(error, RefinementError)
                    else "LoRA Study could not complete this action. Existing saved votes were kept."
                )
                if self.tabs.currentWidget() is self.results_page:
                    self.results.status.setText(self.status.text())
                elif self.tabs.currentWidget() is self.targets_page:
                    self.targets.status.setText(self.status.text())
                return
            result, paths, images = payload
            self.status.clear()
            if done is not None:
                done(result, paths, images)
            else:
                self._present(result, paths, images)

        async def run():
            if asynchronous:
                return await operation(), None, None
            return await asyncio.to_thread(work)

        self.gallery.runner.submit(run(), finished)

    def _load(self):
        self._save_note_then(self.session.load, force_decode=True, label="Finding saved LoRA comparisons…")

    def _open_discovery(self):
        if self.view is None:
            self._load()
        elif self.view["case"] is None and self.view["total"]:
            self._submit(lambda: self.session.open(self.view["total"] - 1))
        else:
            self._save_note_then(self.session.open)

    def _open_refine(self):
        def prepared(result, paths, images):
            if result is None:
                self.status.setText("Those saved refinement images are no longer available.")
            else:
                self._present(result, paths, images)

        def choose(targets, _paths, _images):
            if not self.root.isVisible():
                return
            if not targets:
                self.status.setText("No refinements have all required saved images. No generation was started.")
                return
            target = targets[0]
            if len(targets) > 1:
                selected, accepted = QInputDialog.getItem(
                    self.root, "Refine saved images", "Target LoRA:", targets, 0, False
                )
                if not accepted:
                    return
                target = selected
            self._save_note_then(
                lambda: self.session.start_refinement(target), done=prepared, label="Opening refinement…"
            )

        self._submit(self.session.refinement_targets, choose, decode=False, label="Checking saved refinement images…")

    def _tab_changed(self, *_):
        if self.busy or not self.active:
            return
        current = self.tabs.currentWidget()
        if current is not self.results_page:
            self._refinement_poll.stop()
        elif self.results.snapshot is not None:
            self._sync_refinement_poll(self.results.snapshot)
        if current is self.tab and self.view is None:
            self._load()
        elif current is self.results_page and self._results_dirty:
            self._load_results()
        elif current is self.targets_page and not self._targets_loaded:
            self._submit(
                self.session.available_targets,
                lambda result, *_: self._present_scope(result),
                decode=False,
                label="Reading available LoRAs…",
            )

    def _present_scope(self, baseline):
        self.targets.present(baseline)
        self._targets_loaded = True

    def _load_results(self, *, refresh=False):
        def loaded(result, *_):
            self._results_dirty = False
            if refresh:
                self._targets_loaded = False
                self.loaded_case = None
                self.view = None
                self.vote.hide()
            self.results.present(result)
            self._sync_refinement_poll(result)

        self.results.status.setText("Reading saved votes…")
        self._save_note_then(lambda: self.session.results(refresh=refresh), done=loaded, decode=False)

    def _save_order(self, order):
        self._submit(lambda: self.session.save_result_order(order), lambda *_: None, decode=False)

    def _apply_scope(self, choices):
        def applied(baseline, *_):
            self._present_scope(baseline)
            self._results_dirty = True
            self.view = None
            self.loaded_case = None
            self.vote.hide()

        self._save_note_then(
            lambda: self.session.apply_target_scope(choices),
            done=applied,
            decode=False,
            label="Applying the LoRA selection…",
        )

    def _sync_refinement_poll(self, snapshot):
        running = any(
            (card.get("handoff") or {}).get("status") in ("running", "queued", "paused") for card in snapshot["targets"]
        )
        if running and self.active and self.results_page.isVisible():
            if not self._refinement_poll.isActive():
                self._refinement_poll.start()
        else:
            self._refinement_poll.stop()

    def _poll_refinements(self):
        if self.tabs.currentWidget() is not self.results_page or not self.results_page.isVisible():
            self._refinement_poll.stop()
            return
        if self.busy:
            return

        def loaded(snapshot, *_):
            if snapshot != self.results.snapshot:
                previous = self.results.scroll.verticalScrollBar().value()
                self.results.present(snapshot)
                self.results.scroll.verticalScrollBar().setValue(previous)
            self._sync_refinement_poll(snapshot)

        self._submit(self.session.results, loaded, decode=False, label="Checking saved refinement variants…")

    def _open_handoff_queue(self, queue_id):
        callback = getattr(self.gallery, "open_refinement_queue", None)
        if callback is not None:
            callback(queue_id)
        else:
            self.results.status.setText(f"Paused queue {queue_id[:8]} is available in Queues.")

    def _result_action(self, card):
        queues = self.session.refinement_queues
        action = card["action"]
        handoff = card.get("handoff")
        if action == "View in Queues" and handoff:
            self._open_handoff_queue(handoff["queue"])
            return
        if action == "Resume queue setup" and handoff:
            self._show_refinement_proposal(handoff, queue_only=True)
            return
        if action == "Check for saved images":
            self._load_results(refresh=True)
            return
        if action == "View commands" and handoff:
            self._submit(
                lambda: queues.manual_commands(card["context"], handoff["pair"]),
                lambda commands, *_: self._show_text("Prepared PowerShell commands", "\n\n".join(commands)),
                decode=False,
            )
            return
        if action != "Vote on saved images":
            mode = {"Plan refinement grid": "grid", "Explore a boundary": "boundary"}.get(action, "refine")
            self._submit(
                lambda: queues.proposal(card["context"], mode),
                lambda proposal, *_: self._show_refinement_proposal(proposal),
                decode=False,
                label="Checking saved variants and recorded controls…",
            )
            return

        def opened(result, paths, images):
            if result is None:
                self.results.status.setText("That comparison is not ready. Refresh Results to check the saved images.")
                return
            self._return_to_results = True
            self._present(result, paths, images)
            self.tabs.setCurrentWidget(self.tab)
            self.w("voteQuestion").setFocus()

        def start():
            if handoff:
                return queues.open_ready(card["context"], handoff["pair"])
            return self.session.start_refinement(card["target"], card["context"])

        self._save_note_then(start, done=opened)

    def _show_refinement_proposal(self, proposal, *, queue_only=False):
        # Proposal refreshes the saved scope; never reuse an old Vote model afterward.
        self.view = None
        self.loaded_case = None
        self.vote.hide()
        if not self.results_page.isVisible():
            return
        if not proposal["missing"]:
            self._load_results()
            return
        dialog = QDialog(self.root)
        dialog.setWindowTitle("Refinement proposal")
        layout = QVBoxLayout(dialog)
        title = _label(proposal["target"])
        title.setProperty("textRole", "section")
        layout.addWidget(title)
        layout.addWidget(_label(proposal["reason"]))
        saved = dict(proposal["saved"])
        result_table(
            layout,
            "Variants",
            ("Weight", "Availability"),
            [
                (weight_text(weight), "Saved image reused" if weight in saved else "New image required")
                for weight in proposal["weights"]
            ],
        )
        notice = _label(
            f"{len(proposal['missing'])} new images · DT+ Cloud · up to {proposal['cap']} in parallel.\n"
            "Creating the paused queue costs nothing. Starting it in Queues can consume DT+ credits "
            "and may prepare the exact recorded LoRA assets."
        )
        notice.setWordWrap(True)
        layout.addWidget(notice)
        row = QHBoxLayout()
        layout.addLayout(row)
        row.addStretch()
        self.button("Cancel", row, dialog.reject)
        manual = self.button("Prepare PowerShell commands", row, lambda: dialog.done(2))
        create = self.button("Create paused queue", row, dialog.accept)
        create.setProperty("role", "primary")
        create.setEnabled(bool(proposal["missing"]))
        manual.setVisible(not queue_only and proposal.get("manual_eligible", False))
        manual.setEnabled(bool(proposal["missing"]))
        dialog.resize(640, 320)
        outcome = dialog.exec()
        queues = self.session.refinement_queues

        def created(queue_id, *_):
            self._results_dirty = True
            self._open_handoff_queue(queue_id)

        def commands_ready(commands, *_):
            self._results_dirty = True
            self._show_text(
                "Prepared PowerShell commands",
                "These commands have not been run. Running them may consume DT+ credits.\n\n" + "\n\n".join(commands),
            )
            if self.results_page.isVisible():
                self._load_results()

        if outcome == QDialog.DialogCode.Accepted:
            self._submit(
                lambda: queues.create_paused(proposal),
                created,
                decode=False,
                asynchronous=True,
                label="Saving the paused refinement queue…",
            )
        elif outcome == 2:
            self._submit(
                lambda: queues.prepare_manual(proposal),
                commands_ready,
                decode=False,
                label="Preparing recorded configuration files…",
            )

    def _back_from_refinement(self):
        if not self._return_to_results:
            self._open_discovery()
            return
        self._return_to_results = False
        self._results_dirty = True
        self.tabs.setCurrentWidget(self.results_page)

    def _inspect_saved_case(self, identity):
        def loaded(result, *_):
            if not self.results_page.isVisible():
                return
            dialog = QDialog(self.root)
            dialog.setWindowTitle("Saved comparison")
            layout = QVBoxLayout(dialog)
            title = _label(f"Saved case · {identity}")
            title.setProperty("textRole", "section")
            layout.addWidget(title)
            if not result["available"]:
                detail = _label(f"{result['target']} · Original saved images are no longer available.")
                detail.setWordWrap(True)
                layout.addWidget(detail)
            else:
                case, view = result["case"], result["state"]
                detail = _label(f"Target LoRA: {case['target']}\nPrompt: {case['prompt']}")
                detail.setWordWrap(True)
                layout.addWidget(detail)
                details = result["details"] or {}
                weights = {item["label"]: item["target_weight"] for item in details.get("images", [])}
                answers = view["answers"]

                def cell(letter, answer):
                    if answer["choice"] == "set":
                        status = "Pass" if letter in answer["selected"] else "Fail"
                    elif answer["choice"] and answer["choice"] in LETTERS:
                        status = "Preferred" if answer["choice"] == letter else "—"
                    else:
                        status = self._caption(answer)
                    return status

                result_table(
                    layout,
                    "Recorded settings and answers",
                    ("Variant", "Target weight", "Prompt fidelity", "Companion effects"),
                    [
                        (
                            letter,
                            weight if (weight := weights.get(letter)) is not None else "Hidden",
                            *(cell(letter, answers[key]) for key in DISCOVERY),
                        )
                        for letter in (image["label"] for image in case["images"])
                    ],
                )
                note = _label(view["note"])
                note.setWordWrap(True)
                note.setVisible(bool(view["note"]))
                layout.addWidget(note)
                if weights:
                    self.button(
                        "Recorded settings…",
                        layout,
                        lambda: self._show_text(
                            "Recorded settings", json.dumps(details.get("settings", {}), indent=2, ensure_ascii=False)
                        ),
                    )
                else:
                    layout.addWidget(_label("Variant weights remain hidden. Use Reveal in Vote to disclose them."))
            layout.addStretch()
            self.button("Close", layout, dialog.accept)
            dialog.resize(720, 390)
            dialog.exec()

        self._submit(lambda: self.session.completed_case(identity), loaded, decode=False)

    def _note_action(self, kind, **fields):
        return {
            "kind": kind,
            "case_id": self.view["case"]["id"],
            "revision": self.view["state"]["revision"],
            "note": self.w("voteNote").text(),
            **fields,
        }

    def _save_note_then(self, operation, *, done=None, force_decode=False, decode=True, label="Opening comparison…"):
        note = None
        if self.view and self.view["case"] and not self.view.get("refine"):
            if self.w("voteNote").text() != self.view["state"]["note"]:
                note = self._note_action("note")

        synced = None

        def work():
            nonlocal synced
            if note:
                synced = self.session.save(note)
            return operation()

        def completed(result, paths, images):
            if synced is not None and self.view is not None:
                self.view["state"] = synced["state"]
            if done is not None:
                done(result, paths, images)
            else:
                self._present(result, paths, images)

        self._submit(work, completed, force_decode=force_decode, decode=decode, label=label)

    def _navigate(self, offset):
        index = self.view["index"] + offset
        self._save_note_then(lambda: self.session.open(index))

    def _remaining(self):
        answers = self.view["state"]["answers"]
        if self.view.get("refine"):
            return next((question for question in self.view["questions"] if question not in answers), None)
        return next((question for question in DISCOVERY if answers[question]["choice"] is None), None)

    def _present(self, result, paths=None, images=None, *, keep_question=False, keep_selection=False):
        if result is None:
            return
        previous = (self.view.get("case") or {}).get("id") if self.view else None
        self.view = result
        case = result["case"]
        if case is None:
            self.loaded_case = None
            self.pixmaps.clear()
            self.image_paths.clear()
            self.vote.hide()
            text = "No eligible saved comparisons are available."
            if result["total"]:
                text = "All Discovery comparisons are reviewed."
            self.status.setText(text)
            self.discovery.setText("Review previous cases" if result["total"] else "Discovery")
            return
        self.discovery.setText("Discovery")
        if paths is not None:
            self.loaded_case = case["id"]
            self.image_paths = paths
            self.pixmaps = {
                letter: QPixmap.fromImage(image)
                for letter, image in images.items()
                if image is not None and not image.isNull()
            }
        self.missing = len(self.pixmaps) != len(case["images"])
        if self.missing:
            self.status.setText("One or more original images could not be opened. Refresh before voting.")
        refining = result.get("refine", False)
        self.w("voteNote").setText(result["state"]["note"])
        self.w("previousCase").setVisible(not refining)
        self.w("previousCase").setEnabled(result["index"] > 0)
        self.w("nextCase").setVisible(not refining)
        self.w("nextCase").setEnabled(self._remaining() is None)
        self.w("backToResults").setVisible(refining)
        self.w("backToResults").setText("Back to Results" if self._return_to_results else "Back to Discovery")
        for name in ("voteNote", "saveNote", "revealWarning", "revealSettings"):
            self.w(name).setVisible(not refining)
        self.w("revealWarning").setText(
            "Answers entered after Reveal are not blind."
            if result["state"]["revealed"]
            else "Revealing ends blind voting for this case."
        )
        self.w("revealSettings").setText(
            "View revealed settings" if result["state"]["revealed"] else "Reveal weights and settings"
        )
        kind = case.get("discovery_kind")
        label = "Refine weight" if refining else f"Discovery · Case {result['index'] + 1} of {result['total']}"
        if result.get("exploratory") or kind in ("relaxed", "stack"):
            label += " · Exploratory"
        self.w("caseStatus").setText(label)
        self.vote.show()
        if not keep_question or previous != case["id"]:
            self.question = self._remaining()
            self.editing = False
        if not keep_selection:
            self.selected.clear()
        self._paint_question()

    def _paint_question(self):
        case, result = self.view["case"], self.view
        refining = result.get("refine", False)
        multi = result.get("multi", False)
        images = [image["label"] for image in case["images"]]
        question = self.question
        active = question is not None
        self.shortcuts = {}
        if result.get("complete"):
            text = "Refinement judgments saved."
        elif question == "other_loras" and case.get("discovery_kind") == "stack":
            text = "Which images best preserve the effects of the shared LoRAs?"
        elif not active:
            text = "Case reviewed"
        else:
            text = QUESTIONS[question]
        self.w("voteQuestion").setText(text)
        self.w("questionNumber").setText(
            "Question 1 of 2" if question in ("prompt", "prompt_fidelity") else "Question 2 of 2" if active else ""
        )
        self._paint_context()
        control_label = result.get("control") if question == "effect" and not self.editing else None
        grid = self._strips[0][2]
        for i, (letter, parts) in enumerate(self._cards.items()):
            card, label, inspect, answer, mark, control = parts
            offered = letter in images
            card.setVisible(offered)
            card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
            grid.setStretch(i, int(offered))
            control.setVisible(offered and letter == control_label)
            policy = mark.sizePolicy()
            policy.setRetainSizeWhenHidden(letter != control_label)
            mark.setSizePolicy(policy)
            inspect.setEnabled(letter in self.pixmaps)
            answer.setVisible(offered and active and (not refining or multi or i < 2))
            answer.setEnabled(not self.missing and letter != control_label)
            answer.setText(
                f"{(i + 1) % 10} · {letter}"
                if refining and multi
                else f"{letter} · Image {letter}"
                if not refining
                else f"{letter} only"
            )
            if offered and active and not multi:
                self.shortcuts[letter] = lambda v=letter: self._answer_variant(v)
        self.fit_timer.start(0)
        options = dict(CONTROLS)
        if refining:
            options.update(
                {
                    "nonePass": ("N", "set" if multi else "neither"),
                    "tieAnswer": ("T", None if multi else "both"),
                    "cannotTell": ("U", "uncertain"),
                    "skipQuestion": ("S", None),
                }
            )
        elif question == "other_loras":
            options["nonePass"] = (
                "N",
                "none_visible" if any(not inactive for _, inactive in case["companions"]) else None,
            )
        for name, (key, choice) in options.items():
            button = self.w(name)
            button.setVisible(active and choice is not None)
            button.setEnabled(not self.missing)
            if name == "nonePass":
                button.setText(
                    {
                        "none_visible": "None visible · N",
                        "none_fit": "None fit · N",
                        "neither": "Neither · N",
                        "set": "None pass · N",
                    }.get(choice, "")
                )
            if name == "tieAnswer":
                button.setText("Both · T" if refining else "Tie · T")
            if choice is not None and active:
                self.shortcuts[key] = lambda value=choice: self._answer(value)
        self.w("keyboardHint").setText(
            "Number row or numpad / Ctrl+click to select · Enter to save"
            if active and (multi or not refining)
            else "A or B to answer · Click an image to inspect"
            if active
            else ""
        )
        answers = result["state"]["answers"]
        labels = {
            "prompt": "Prompt fidelity",
            "prompt_fidelity": "Prompt fidelity",
            "effect": "Target effect",
            "other_loras": "Companion effects",
        }
        self.w("previousAnswerStatus").setText(
            " · ".join(
                f"{labels[key]}: {self._caption(value)}"
                for key, value in answers.items()
                if value.get("choice") is not None
            )
        )
        first = self.w("editPreviousAnswer")
        first.setText("Keep current answer" if self.editing else "Edit answer 1")
        key = "prompt" if refining else DISCOVERY[0]
        first.setVisible(
            self.editing
            or (
                answers.get(key, {}).get("choice") is not None
                and (question == "effect" if refining else question != key)
            )
        )
        self.edit_second.setVisible(not refining and not self.editing and answers[DISCOVERY[1]]["choice"] is not None)
        self.w("saveSelection").setVisible(active and (multi or not refining))
        self.w("saveSelection").setText("Update answer · Enter" if self.editing else "Save selection · Enter")
        self._paint_selection()
        _area, artwork, _row = self._strips[0]
        artwork.setMinimumWidth(len(images) * 145 if len(images) > 5 else 0)
        area, answers, row = self._strips[1]
        answers.setMinimumWidth(row.minimumSize().width() if len(images) > 5 else 0)
        area.setFixedHeight(
            row.sizeHint().height() + (area.horizontalScrollBar().sizeHint().height() if len(images) > 5 else 0)
        )
        if self._in_vote():
            self.w("voteQuestion").setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.w("voteQuestion").setFocus()

    def _paint_context(self):
        case, question = self.view["case"], self.question
        viewing_prompt = question in ("prompt", "prompt_fidelity")
        stack = case.get("discovery_kind") == "stack"
        for chip in self._chips:
            chip.hide()
            chip.deleteLater()
        self._chips = []
        names = [name for name, inactive in case["companions"] if not inactive]
        primary, value, secondary, other = ("", "", "", "")
        chips = []
        if viewing_prompt:
            primary, value = "Prompt:", case["prompt"]
            value = " ".join(value.split())
            if len(value) > 90:
                value = value[:87] + "…"
        elif question == "other_loras":
            primary = "Shared LoRAs:" if stack else "Other LoRAs:"
            chips = names
            value = "" if names else "No active companions"
            if not stack:
                secondary, other = "Target LoRA:", case["target"]
        elif question == "effect":
            chips = [f"Target LoRA: {case['target']}"]
            secondary, other = "Fixed companions:", ", ".join(names)
        for widget, text in zip(
            ("primaryContextLabel", "primaryContextValue", "secondaryContextLabel", "secondaryContextValue"),
            (primary, value, secondary, other),
            strict=True,
        ):
            self.w(widget).setText(text[:110])
            self.w(widget).setVisible(bool(text))
        self.w("fullPrompt").setVisible(viewing_prompt)
        self.w("secondaryContext").setVisible(bool(secondary))
        layout = self.root.findChild(QHBoxLayout, "primaryContextLayout")
        for name in chips:
            chip = _label(name[:45])
            chip.setToolTip(f"<span>{escape(name)}</span>")
            chip.setProperty("role", "studyContextChip")
            self._chips.append(chip)
            layout.addWidget(chip)

    @staticmethod
    def _caption(answer):
        if answer["choice"] == "set":
            return ", ".join(answer["selected"]) or "None pass"
        return answer["choice"].replace("_", " ")

    def _fit_all(self):
        canvases = [(letter, parts[1]) for letter, parts in self._cards.items() if not parts[0].isHidden()]
        if not canvases:
            return
        size = QSize(min(label.width() for _, label in canvases), min(label.height() for _, label in canvases))
        for letter, label in canvases:
            pixmap = self.pixmaps.get(letter)
            if pixmap is not None:
                dpr = label.devicePixelRatioF()
                scaled = pixmap.scaled(
                    size * dpr, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                )
                scaled.setDevicePixelRatio(dpr)
                label.setPixmap(scaled)
            else:
                label.clear()
                label.setText("Image unavailable")

    def _paint_selection(self):
        for letter, (card, _, _, _, mark, _) in self._cards.items():
            on = letter in self.selected
            _restyle(card, "selected", on)
            mark.setVisible(on)
        counter = self.w("selectionStatus")
        counter.setText(
            f"{len(self.selected)} selected · {', '.join(sorted(self.selected))}"
            if self.selected
            else "No images selected"
        )
        _restyle(counter, "nonzero", bool(self.selected))
        self.w("saveSelection").setEnabled(bool(self.selected) and not self.missing)

    def _toggle(self, letter):
        if self.busy or not self.question or self.missing or letter not in self.pixmaps:
            return
        if self.question == "effect" and letter == self.view.get("control"):
            return
        if letter in self.selected:
            self.selected.remove(letter)
        else:
            self.selected.add(letter)
        self._paint_selection()

    def _answer_variant(self, letter):
        if self.view.get("refine"):
            if self.view["multi"]:
                self._toggle(letter)
            else:
                self._answer(letter.lower())
        else:
            self._answer(letter)

    def _action_button(self, name):
        callback = self.shortcuts.get(CONTROLS[name][0])
        if callback:
            callback()

    def _save_selection(self):
        if self.selected:
            self._answer("set", sorted(self.selected))

    def _answer(self, choice, selected=None):
        if self.busy or self.question is None or self.missing:
            return
        if self.view.get("refine"):
            question, revision, editing = self.question, self.view["state"]["revision"], self.editing
            self._results_dirty = True
            self._submit(lambda: self.session.save_refinement(question, choice, selected or [], revision, edit=editing))
        else:
            fields = {"question": self.question, "choice": choice}
            if choice == "set":
                fields["selected"] = selected
            self._save_discovery("answer", **fields)

    def _save_discovery(self, kind, **fields):
        if kind in ("answer", "reveal"):
            self._results_dirty = True
        action = self._note_action(kind, **fields)
        index = self.view["index"]

        def work():
            saved = self.session.save(action)
            if kind == "answer" and all(item["choice"] is not None for item in saved["state"]["answers"].values()):
                return self.session.open(index + 1)
            return saved

        def done(result, paths, images):
            self._present(result, paths, images, keep_question=kind != "answer", keep_selection=kind != "answer")
            if kind == "reveal" and self._in_vote():
                self._show_text(
                    "Revealed weights and settings", json.dumps(result["details"], indent=2, ensure_ascii=False)
                )

        self._submit(work, done, label="Saving review…")

    def _reveal(self):
        if self.view["state"]["revealed"]:
            self._show_text(
                "Revealed weights and settings", json.dumps(self.view["details"], indent=2, ensure_ascii=False)
            )
        else:
            self._save_discovery("reveal")

    def _edit(self, question):
        answer = self.view["state"]["answers"].get(question)
        if not answer or self.busy:
            return
        self.question, self.editing = question, True
        self.selected = set(answer.get("selected", []))
        self._paint_question()

    def _edit_or_keep(self):
        if self.editing:
            self.editing = False
            self.question = self._remaining()
            self.selected.clear()
            self._paint_question()
        else:
            self._edit("prompt" if self.view.get("refine") else DISCOVERY[0])

    def _show_text(self, title, content):
        from PySide6.QtWidgets import QPlainTextEdit

        dialog = QDialog(self.root)
        dialog.setWindowTitle(title)
        layout = QVBoxLayout(dialog)
        display = QPlainTextEdit(content)
        display.setReadOnly(True)
        layout.addWidget(display)
        self.button("Close", layout, dialog.accept)
        dialog.resize(640, 450)
        dialog.exec()

    def _inspect(self, letter):
        path = self.image_paths.get(letter)
        if path is None:
            return

        def show(image, _paths, _images):
            if not self._in_vote() or image is None or image.isNull():
                return
            dialog = QDialog(self.root)
            dialog.setWindowTitle(f"Inspect image {letter}")
            layout = QVBoxLayout(dialog)
            toolbar = QHBoxLayout()
            layout.addLayout(toolbar)
            display = _label()
            display.setAlignment(Qt.AlignmentFlag.AlignCenter)
            scroll = QScrollArea()
            scroll.setWidget(display)
            layout.addWidget(scroll, 1)
            pixmap = QPixmap.fromImage(image)

            def zoom(actual=False):
                shown = (
                    pixmap
                    if actual
                    else pixmap.scaled(
                        scroll.viewport().size(),
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
                display.setPixmap(shown)
                display.resize(shown.size())

            self.button("Fit", toolbar, lambda: zoom())
            self.button("100%", toolbar, lambda: zoom(True))
            toolbar.addStretch(1)
            self.button("Close", toolbar, dialog.accept)
            dialog.resize(820, 640)
            QTimer.singleShot(0, dialog, zoom)
            dialog.exec()

        self._submit(lambda: _image(path), show, decode=False, label="Opening image…")

    def eventFilter(self, watched, event):
        kind = event.type()
        for letter, (_, label, *_rest) in self._cards.items():
            if watched is label:
                if kind == QEvent.Type.Resize:
                    self.fit_timer.start(0)
                elif kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                    if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                        if not self.view.get("refine") or self.view["multi"]:
                            self._toggle(letter)
                    else:
                        self._inspect(letter)
                    return True
                break
        if kind not in (QEvent.Type.KeyPress, QEvent.Type.ShortcutOverride) or not self._in_vote():
            return False
        focus = QApplication.focusWidget()
        if (
            focus is None
            or not self.vote.isAncestorOf(focus)
            or _editing_text(focus)
            or QApplication.activeModalWidget() is not None
            or self.busy
            or self.question is None
        ):
            return False
        flags = event.modifiers()
        if flags & (
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier
        ):
            return False
        key = event.key()
        action = self.shortcuts.get(event.text().upper()) if not flags & Qt.KeyboardModifier.ShiftModifier else None
        multi = not self.view.get("refine") or self.view["multi"]
        digit = _rating_key(event, QGuiApplication.platformName()) if multi else None
        if digit is not None:
            letter = LETTERS[(digit - 1) % 10]
            if letter in self.pixmaps:
                action = partial(self._toggle, letter)
        elif multi and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.selected:
            action = self._save_selection
        if action is None:
            return False
        event.accept()
        if kind == QEvent.Type.KeyPress and not event.isAutoRepeat():
            action()
        return True
