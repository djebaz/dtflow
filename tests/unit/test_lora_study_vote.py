"""Offline vote and session continuity through the native saved-image entry point."""

from contextlib import closing
import json
import sqlite3

import pytest
from PIL import Image

from dtflow.services.lora_study import matching
from dtflow.services.lora_study.session import NATIVE_DB, ReviewSession


def _write_saved_output(db, state, identity, weight, *, seed=42, prompt="An ink drawing of a mountain"):
    state.mkdir(exist_ok=True, parents=True)
    outputs = state / "outputs"
    outputs.mkdir(exist_ok=True)
    image = outputs / f"{identity}.png"
    sidecar = outputs / f"{identity}.json"
    Image.new("RGB", (192, 128), (90, 50, 180)).save(image)
    loras = [{"identifier": "companion.safetensors", "weight": 1.0}]
    if weight is not None:
        loras.append({"identifier": "target.safetensors", "weight": weight})
    request = {
        "seed": seed,
        "width_px": 192,
        "height_px": 128,
        "steps": 10,
        "model_id": "test-model",
        "guidance": 2.5,
        "strength": 1.0,
        "batch_size": 1,
        "batch_count": 1,
        "prompt": prompt,
        "negative_prompt": "",
        "sampler_id": "euler",
        "operation": "txt2img",
        "image_inputs": None,
        "loras": loras,
        "prepared_assets": [
            {"identifier": item["identifier"], "sha256": str(i + 1) * 64} for i, item in enumerate(loras)
        ],
    }
    wire = {key: "enabled" for key in matching.WIRE_REQUIRED}
    wire.update({name: str(request[key]) for key, name in matching.FIELD_MAP.items()})
    wire["controls"] = "[]"
    wire["loras"] = ",".join(f"{item['identifier']}@{item['weight']}" for item in loras)
    metadata = {
        "attempt_id": identity,
        "backend_id": "test",
        "completion": {"required_outputs_valid": True},
        "request": request,
        "effective_configuration": wire,
        "server_identity": "test",
        "schema_version": 1,
        "build": "test",
        "artifacts": [
            {"designation": "final", "path": str(image), "width_px": 192, "height_px": 128},
        ],
    }
    sidecar.write_text(json.dumps(metadata), encoding="utf-8")
    db.execute(
        "INSERT INTO attempts VALUES (?, ?, ?, ?, 'succeeded')",
        (identity, "test", json.dumps(request), json.dumps([str(image), str(sidecar)])),
    )


def _populate(state, *sets):
    state.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(state / "attempts.sqlite3")) as db, db:
        db.execute(
            "CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, backend_id TEXT, request_json TEXT, "
            "artifacts_json TEXT, state TEXT)"
        )
        for i, (prompt, weights) in enumerate(sets):
            for j, weight in enumerate(weights):
                _write_saved_output(db, state, f"out-{i}-{j}", weight, prompt=prompt)


def _act(session, view, kind, **kwargs):
    return session.save(
        {
            "kind": kind,
            "case_id": view["case"]["id"],
            "revision": view["state"]["revision"],
            "note": "native note",
            **kwargs,
        }
    )


def test_native_discovery_persists_order_reveal_notes_and_edits(tmp_path):
    _populate(tmp_path, ("A close-up", (1.0, 0.5, 0.0)))
    pilot = tmp_path / matching.REVIEW_DB_NAME
    pilot.write_bytes(b"untouched standalone sentinel")
    review = ReviewSession(tmp_path)
    view = review.load()
    assert view["details"] is None
    assert "target_weight" not in repr(view)
    images = view["case"]["images"]
    first = images[0]["label"]
    partial = _act(review, view, "answer", question="prompt_fidelity", choice="set", selected=[first])
    assert partial["state"]["answers"]["prompt_fidelity"]["revealed_before_vote"] is False
    reopened = ReviewSession(tmp_path)
    assert reopened.load() == partial
    shown = _act(reopened, partial, "reveal")
    assert set(item["target_weight"] for item in shown["details"]["images"]) == {0.0, 0.5, 1.0}
    assert shown["state"]["answers"]["prompt_fidelity"]["revealed_before_vote"] is False
    with pytest.raises(ValueError, match="changed"):
        _act(reopened, partial, "answer", question="prompt_fidelity", choice="skip")
    complete = _act(reopened, shown, "answer", question="other_loras", choice="none_visible")
    assert complete["state"]["answers"]["other_loras"]["revealed_before_vote"] is True
    restarted = ReviewSession(tmp_path)
    assert restarted.load()["case"] is None
    reopened_complete = restarted.open(0)
    assert reopened_complete["case"]["images"] == images
    edited = _act(restarted, reopened_complete, "answer", question="prompt_fidelity", choice="tie")
    assert edited["state"]["answers"]["prompt_fidelity"]["revealed_before_vote"] is True
    assert pilot.read_bytes() == b"untouched standalone sentinel"
    assert (tmp_path / NATIVE_DB).is_file()


def test_explicit_zero_and_removal_stay_distinct(tmp_path):
    _populate(tmp_path, ("Zero comparison", (1.0, 0.5, 0.0)), ("Removal comparison", (1.0, 0.5, None)))
    review = ReviewSession(tmp_path)
    review.load()
    by_prompt = {
        variants[0][1].settings["request"]["prompt"]: {weight for weight, _ in variants}
        for identity, (target, variants) in review.cases.items()
        if target == "target.safetensors" and review.metadata[identity]["kind"] == "exact"
    }
    assert by_prompt["Zero comparison"] == {0.0, 0.5, 1.0}
    assert by_prompt["Removal comparison"] == {None, 0.5, 1.0}


def test_saved_refine_keeps_one_context_and_persists_pending_question(tmp_path):
    _populate(tmp_path, ("Refine this", (1.0, 0.8, 0.5, 0.2, 0.0)))
    review = ReviewSession(tmp_path)
    review.load()
    assert review.refinement_targets() == ["target.safetensors"]
    assert review.resume_refinement() is None
    assert review.start_refinement("not eligible.safetensors") is None
    view = review.start_refinement("target.safetensors")
    assert view["refine"] and len(view["case"]["images"]) == 5
    assert len({row.key for row in review.refine_plan[2]}) == 1
    control = view["control"]
    first = next(letter for letter in "ABCDE" if letter != control)
    with pytest.raises(ValueError, match="active refinement question"):
        review.save_refinement("effect", "set", [first], 0)
    review.save_refinement("prompt", "set", [control, first], 0)
    restarted = ReviewSession(tmp_path)
    resumed = restarted.load()
    assert resumed["case"]["images"] == view["case"]["images"]
    assert resumed["state"]["answers"]["prompt"]["selected"] == sorted([control, first])
    with pytest.raises(ValueError, match="Invalid refinement selection"):
        restarted.save_refinement("effect", "set", [control], 0)
    changed = restarted.save_refinement("prompt", "set", [first], 0, edit=True)
    assert changed["state"]["revision"] == 1
    complete = restarted.save_refinement("effect", "set", [first], 1)
    assert complete["complete"]
    assert restarted.resume_refinement() is None


def test_native_qt_vote_shortcuts_focus_and_reopen(qtbot, tmp_path, monkeypatch):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QGuiApplication, QKeyEvent
    from PySide6.QtWidgets import QVBoxLayout, QWidget
    from types import SimpleNamespace

    from dtflow.ui.lora_study import LoRAStudy
    from dtflow.ui.runner import AsyncRunner

    _populate(tmp_path, ("Vote here", (1.0, 0.5, 0.0)))
    host = QWidget()
    QVBoxLayout(host)
    qtbot.addWidget(host)
    runner = AsyncRunner(host)
    try:
        study = LoRAStudy(host, SimpleNamespace(state_dir=tmp_path, runner=runner))
        host.resize(1200, 760)
        host.show()
        study.activate()
        qtbot.waitUntil(lambda: study.question == "prompt_fidelity", timeout=10000)
        assert not study.view["state"]["revealed"]
        question = study.w("voteQuestion")
        question.setFocus()
        # A Windows AZERTY symbol is still the physical Digit1 key. The Qt
        # keypad event must remain distinct and select the second image.
        modifiers = Qt.KeyboardModifier.NoModifier
        monkeypatch.setattr(QGuiApplication, "platformName", lambda: "windows")
        azerty = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Ampersand, modifiers, 0x02, 0x31, 0, "&")
        assert study.eventFilter(question, azerty)
        qtbot.keyClick(question, Qt.Key.Key_2, Qt.KeyboardModifier.KeypadModifier)
        assert study.selected == {"A", "B"}
        note = study.w("voteNote")
        note.setFocus()
        qtbot.keyClick(note, Qt.Key.Key_3)
        assert note.text() == "3" and study.selected == {"A", "B"}
        question.setFocus()
        qtbot.keyClick(question, Qt.Key.Key_Return)
        qtbot.waitUntil(lambda: study.question == "other_loras", timeout=10000)
        assert study.view["state"]["answers"]["prompt_fidelity"]["selected"] == ["A", "B"]
        # Keep the direct action and saved state in sync after a fresh load.
        study._load()
        qtbot.waitUntil(lambda: not study.busy, timeout=10000)
        assert study.question == "other_loras"
        assert study.w("voteNote").text() == "3"
        dialogs = []
        monkeypatch.setattr(study, "_show_text", lambda *args: dialogs.append(args))
        study.w("revealSettings").click()
        qtbot.waitUntil(lambda: len(dialogs) == 1, timeout=10000)
        assert study.question == "other_loras" and study.view["state"]["revealed"]
        assert study.view["state"]["answers"]["prompt_fidelity"]["revealed_before_vote"] is False
        question.setFocus()
        qtbot.keyClick(question, Qt.Key.Key_N)
        qtbot.waitUntil(lambda: study.view["case"] is None, timeout=10000)
        study.discovery.click()
        qtbot.waitUntil(lambda: study.view["case"] is not None and not study.busy)
        assert study.view["state"]["answers"]["other_loras"]["choice"] == "none_visible"
        assert study.view["state"]["answers"]["other_loras"]["revealed_before_vote"] is True
    finally:
        runner.shutdown()


def test_study_is_lazy_in_the_real_analysis_shell(qtbot, tmp_path):
    from support.fake_vault import Vault

    from dtflow.services.credentials import SavedCredentials
    from dtflow.ui.main_window import MainWindow

    shell = MainWindow(saved=SavedCredentials(Vault()), environ={}, state_dir=tmp_path)
    qtbot.addWidget(shell.form)
    try:
        shell.show()
        shell.form.imagesNavigationButton.click()
        shell.gallery.show_view("Analysis")
        explorer = shell.gallery.explorer
        assert explorer.study is None
        assert not (tmp_path / NATIVE_DB).exists()
        explorer.tab_buttons["study"].click()
        qtbot.waitUntil(lambda: explorer.study is not None and not explorer.study.busy, timeout=10000)
        assert explorer.pages.currentWidget() is explorer.page["study"]
        assert explorer.study.view["case"] is None
        assert "No eligible saved comparisons" in explorer.study.status.text()
        explorer.tab_buttons["overview"].click()
        assert explorer.pages.currentWidget() is explorer.page["overview"]
        assert not explorer.study.active
    finally:
        shell.runner.shutdown()


def test_native_results_scope_filters_completed_votes_without_deleting_them(tmp_path):
    _populate(tmp_path, ("Vote here", (1.0, 0.5, 0.0)))
    review = ReviewSession(tmp_path)
    view = review.load()
    identity = view["case"]["id"]
    assert review.results()["coverage"]["opened_only"] == 1
    partial = _act(review, view, "answer", question="prompt_fidelity", choice="A")
    _act(review, partial, "answer", question="other_loras", choice="B")
    snapshot = review.results()
    assert snapshot["coverage"]["blind"] == 1
    assert snapshot["agreement"]["different_image"] == 1
    assert snapshot["completed"][0]["id"] == identity
    assert review.completed_case(identity)["details"] is None
    review.save_result_order("alphabetical")
    choices = review.available_targets()
    assert choices == {"companion.safetensors": True, "target.safetensors": True}
    choices["companion.safetensors"] = False
    review.apply_target_scope(choices)
    assert review.results()["completed"] == []
    restored = ReviewSession(tmp_path)
    restored.load()
    assert restored.available_targets() == choices
    choices["companion.safetensors"] = True
    restored.apply_target_scope(choices)
    after = restored.results()
    assert after["order"] == "alphabetical"
    assert after["coverage"]["blind"] == 1
    assert [row["id"] for row in after["completed"]] == [identity]


def test_results_and_target_tabs_drive_the_native_store(qtbot, tmp_path):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QVBoxLayout, QWidget
    from dtflow.ui.lora_study import LoRAStudy
    from dtflow.ui.runner import AsyncRunner

    _populate(tmp_path, ("Vote here", (1.0, 0.5, 0.0)))
    host = QWidget()
    QVBoxLayout(host)
    qtbot.addWidget(host)
    runner = AsyncRunner(host)
    try:
        study = LoRAStudy(host, SimpleNamespace(state_dir=tmp_path, runner=runner))
        host.resize(1200, 760)
        host.show()
        study.activate()
        qtbot.waitUntil(lambda: study.question == "prompt_fidelity", timeout=10000)
        study.tabs.setCurrentWidget(study.results_page)
        qtbot.waitUntil(lambda: study.results.snapshot is not None, timeout=10000)
        assert study.results.snapshot["coverage"]["opened_only"] == 1
        study.tabs.setCurrentWidget(study.targets_page)
        qtbot.waitUntil(lambda: bool(study.targets.baseline), timeout=10000)
        study.targets.choices["target.safetensors"].setChecked(False)
        assert study.targets.apply.isEnabled()
        study.targets.reset.click()
        assert study.targets.choices["target.safetensors"].isChecked()
        study.targets.choices["target.safetensors"].setChecked(False)
        study.targets.apply.click()
        qtbot.waitUntil(lambda: not study.busy and not study.targets.baseline["target.safetensors"], timeout=10000)
        study.tabs.setCurrentWidget(study.tab)
        qtbot.waitUntil(lambda: not study.busy and study.view is not None, timeout=10000)
        assert study.view["case"] is None
        study.tabs.setCurrentWidget(study.results_page)
        qtbot.waitUntil(lambda: not study.busy, timeout=10000)
        assert study.results.snapshot["targets"] == []
    finally:
        runner.shutdown()


def test_results_refresh_can_open_the_exact_saved_refinement(qtbot, tmp_path):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget
    from dtflow.ui.lora_study import LoRAStudy
    from dtflow.ui.runner import AsyncRunner

    _populate(tmp_path, ("Refine this", (1.0, 0.8, 0.5, 0.2, 0.0)))
    host = QWidget()
    QVBoxLayout(host)
    qtbot.addWidget(host)
    runner = AsyncRunner(host)
    try:
        study = LoRAStudy(host, SimpleNamespace(state_dir=tmp_path, runner=runner))
        host.resize(1200, 760)
        host.show()
        study.activate()
        qtbot.waitUntil(lambda: not study.busy and study.view is not None, timeout=10000)
        study.tabs.setCurrentWidget(study.results_page)
        qtbot.waitUntil(lambda: not study.busy and study.results.snapshot is not None, timeout=10000)
        study._load_results(refresh=True)
        qtbot.waitUntil(lambda: not study.busy and study.view is None, timeout=10000)
        action = next(
            control
            for control in study.results_page.findChildren(QPushButton)
            if control.text() == "Vote on saved images" and control.isVisible()
        )
        action.click()
        qtbot.waitUntil(lambda: not study.busy and study.view is not None, timeout=10000)
        assert study.tabs.currentWidget() is study.tab
        assert study.view["case"]["target"] == "target.safetensors"
        assert study.view["refine"] and len(study.view["case"]["images"]) == 5
        study.w("backToResults").click()
        qtbot.waitUntil(lambda: not study.busy, timeout=10000)
        assert study.tabs.currentWidget() is study.results_page
    finally:
        runner.shutdown()


def test_results_cards_display_and_order_pilot_names_without_merging_identifiers(qtbot):
    from PySide6.QtCore import QLocale
    from PySide6.QtWidgets import QVBoxLayout, QWidget
    from dtflow.ui.lora_study_results import StudyResults, display_result_name, ordered_cards

    assert display_result_name(r"Z:\models\Éclat_bleu.SAFETENSORS") == "Éclat bleu"
    assert display_result_name("/saved/Alpha_ink.ckpt") == "Alpha ink"
    assert display_result_name("/saved/no_extension") == "no extension"
    assert display_result_name("root/") == "root/"

    def card(identifier, priority):
        return {
            "target": identifier,
            "model": "/checkpoints/Base_model.ckpt",
            "stack": [],
            "points": [],
            "discovery_signals": {},
            "discovery_stops": {},
            "estimated_weights": [],
            "estimate_support": [],
            "context": identifier,
            "analysis_group": "vote",
            "analysis_priority": priority,
            "action": "Vote on saved images",
        }

    alpha = card("/z/Alpha_ink.ckpt", 1)
    duplicate = card("/a/Alpha_ink.safetensors", 1)
    accent = card(r"A:\Éclat_bleu.safetensors", 1)
    zed = card("/a/Zulu.safetensors", 3)
    cards = [zed, alpha, accent, duplicate]
    expected = [duplicate["target"], alpha["target"], accent["target"], zed["target"]]
    assert [item["target"] for item in ordered_cards(cards, locale=QLocale("fr_FR"))] == expected

    host = QWidget()
    QVBoxLayout(host)
    qtbot.addWidget(host)
    actions, saved = [], []
    results = StudyResults(host, lambda: None, saved.append, actions.append, lambda _: None)
    results.present({"targets": cards, "order": "alphabetical"})
    assert [results.cards.itemAt(i).widget().accessibleName() for i in range(4)] == expected
    from PySide6.QtWidgets import QLabel, QPushButton

    first = results.cards.itemAt(0).widget()
    assert first.findChildren(QLabel)[0].text() == "Alpha ink"
    first.findChildren(QPushButton)[0].click()
    assert actions == [duplicate]

    results.order.setCurrentIndex(results.order.findData("priority"))
    group = results.cards.itemAt(1).widget().layout()
    assert [group.itemAt(i).widget().accessibleName() for i in range(4)] == [zed["target"], *expected[:-1]]
    assert saved == ["priority"]
