"""Analysis refreshes itself after scope and rating changes: coalesced, never overlapping, scan-free filters."""

import asyncio
import json
from pathlib import Path

import pytest

from dtflow.core.gallery import GalleryPage as GalleryResults
from dtflow.core.rating_analysis import parse_record
from dtflow.services.rating_analysis import Scan
from dtflow.ui import gallery_page as gallery_ui
from dtflow.ui import rating_explorer as explorer_ui
from dtflow.ui.gallery_page import GalleryPage
from dtflow.ui.main_window import FORMS_DIR, load_ui
from dtflow.ui.runner import AsyncRunner

MODELS = ("flux_1_dev_q8p.ckpt", "flux_1_schnell_q8p.ckpt")


class Scans:
    """A scan double: counts calls, can hold a scan open, and can fail it."""

    def __init__(self):
        self.started = 0
        self.running = 0
        self.max_running = 0
        self.hold = False
        self.fail = False

    async def __call__(self, _state, _query, cancelled, progress):
        self.started += 1
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        try:
            while self.hold and not cancelled.is_set():
                await asyncio.sleep(0.01)
            if self.fail:
                raise RuntimeError("scan failed")
            return Scan(RECORDS, 0, len(RECORDS), False)
        finally:
            self.running -= 1


def _records():
    request = {"model_id": MODELS[0], "loras": [], "prompt": "portrait, bokeh", "prepared_assets": []}
    return tuple(parse_record(f"a{i}:0", f"a{i}", json.dumps(request), 4, 5, {}) for i in range(12))


RECORDS = _records()


def _build(qtbot, tmp_path, monkeypatch, *, restored_analysis=False):
    async def read(_state, _query):
        return GalleryResults((), 0, 0, 100)

    async def choices(_state):
        return MODELS, ()

    scans = Scans()
    monkeypatch.setattr(gallery_ui, "query_outputs", read)
    monkeypatch.setattr(gallery_ui, "filter_choices", choices)
    monkeypatch.setattr(explorer_ui, "scan_ratings", scans)
    monkeypatch.setattr(explorer_ui, "REFRESH_DELAY_MS", 40)
    form = load_ui(FORMS_DIR / "gallery_detail_page.ui")
    runner = AsyncRunner(form)
    qtbot.addWidget(form, before_close_func=lambda _widget: runner.shutdown())
    gallery = GalleryPage(form, runner=runner, state_dir=Path(tmp_path))
    form.resize(1200, 800)
    form.show()
    if restored_analysis:
        gallery.show_view("Analysis", persist=False)  # the saved view: Analysis, before the page is on screen
        qtbot.wait(100)
        assert scans.started == 0
        gallery.set_active(True)  # the app opens straight on Images, never passing through Grid
        return gallery, gallery.explorer, scans
    gallery.set_active(True)
    qtbot.waitUntil(lambda: gallery.explorer is not None and bool(gallery._facet_models), timeout=10000)
    return gallery, gallery.explorer, scans


@pytest.fixture
def analysis(qtbot, tmp_path, monkeypatch):
    return _build(qtbot, tmp_path, monkeypatch)


@pytest.fixture
def restored(qtbot, tmp_path, monkeypatch):
    return _build(qtbot, tmp_path, monkeypatch, restored_analysis=True)


def _open(gallery, qtbot, explorer, scans, expected_scans):
    gallery.show_view("Analysis")
    qtbot.waitUntil(lambda: scans.started >= expected_scans and not explorer._scanning, timeout=10000)


def _settle(qtbot, explorer):
    """Wait past the quiet time so a scheduled refresh would have fired."""
    qtbot.wait(explorer._refresh.interval() * 4)
    qtbot.waitUntil(lambda: not explorer._scanning, timeout=10000)


def test_opening_analysis_scans_once_and_reuses_a_fresh_result(analysis, qtbot):
    gallery, explorer, scans = analysis
    _open(gallery, qtbot, explorer, scans, 1)
    assert scans.started == 1 and explorer.scan is not None and not explorer.stale
    gallery.show_view("Grid")
    gallery.show_view("Analysis")
    _settle(qtbot, explorer)
    assert scans.started == 1


def test_rapid_scope_changes_make_one_scan(analysis, qtbot):
    gallery, explorer, scans = analysis
    _open(gallery, qtbot, explorer, scans, 1)
    for text in ("Today", "Last 7 days", "All time", "Today"):
        explorer.date.setCurrentText(text)
    assert explorer.stale
    qtbot.waitUntil(lambda: scans.started == 2 and not explorer._scanning, timeout=10000)
    _settle(qtbot, explorer)
    assert scans.started == 2 and not explorer.stale and "Today" in explorer.scope_text


def test_change_during_a_scan_queues_one_follow_up_and_never_overlaps(analysis, qtbot):
    gallery, explorer, scans = analysis
    scans.hold = True
    gallery.show_view("Analysis")
    qtbot.waitUntil(lambda: scans.running == 1, timeout=10000)
    for text in ("Today", "Last 7 days", "Today"):
        explorer.date.setCurrentText(text)
    qtbot.wait(explorer._refresh.interval() * 3)
    assert scans.started == 1 and scans.max_running == 1  # no second scan while one runs
    scans.hold = False
    qtbot.waitUntil(lambda: scans.started == 2 and not explorer._scanning, timeout=10000)
    _settle(qtbot, explorer)
    assert scans.started == 2 and scans.max_running == 1 and not explorer.stale


def test_in_memory_controls_never_scan(analysis, qtbot):
    gallery, explorer, scans = analysis
    _open(gallery, qtbot, explorer, scans, 1)
    explorer.minimum.setValue(3)
    explorer.minimum.setValue(7)
    explorer.metric.setCurrentIndex(1)
    for key in ("weights", "combinations", "terms", "triggers", "loras"):
        explorer.tab_buttons[key].click()
    if explorer.lora.count() > 1:
        explorer.lora.setCurrentIndex(1)
    _settle(qtbot, explorer)
    assert scans.started == 1 and not explorer.stale


def test_cancelled_refresh_keeps_the_last_result_and_is_not_retried(analysis, qtbot):
    gallery, explorer, scans = analysis
    _open(gallery, qtbot, explorer, scans, 1)
    scope, result = explorer.scope_text, explorer.scan
    scans.hold = True
    explorer.date.setCurrentText("Today")
    qtbot.waitUntil(lambda: scans.running == 1, timeout=10000)
    explorer.cancel_scan()
    scans.hold = False
    _settle(qtbot, explorer)
    assert scans.started == 2  # the cancelled one only: no automatic retry
    assert explorer.scan is result and explorer.scope_text == scope and explorer.stale


def test_failed_refresh_keeps_the_last_result_and_is_not_retried(analysis, qtbot):
    gallery, explorer, scans = analysis
    _open(gallery, qtbot, explorer, scans, 1)
    scope, result = explorer.scope_text, explorer.scan
    scans.fail = True
    explorer.date.setCurrentText("Today")
    qtbot.waitUntil(lambda: scans.started == 2 and not explorer._scanning, timeout=10000)
    _settle(qtbot, explorer)
    assert scans.started == 2
    assert explorer.scan is result and explorer.scope_text == scope and explorer.stale
    assert "Click Analyze to retry" in explorer.info.text()


def test_rating_change_refreshes_when_shown_and_waits_when_hidden(analysis, qtbot):
    gallery, explorer, scans = analysis
    _open(gallery, qtbot, explorer, scans, 1)
    explorer._ratings_saved()
    qtbot.waitUntil(lambda: scans.started == 2 and not explorer._scanning, timeout=10000)
    assert not explorer.stale
    gallery.show_view("Grid")
    explorer._ratings_saved()
    _settle(qtbot, explorer)
    assert scans.started == 2 and explorer.stale  # hidden: only marked stale
    gallery.show_view("Analysis")
    qtbot.waitUntil(lambda: scans.started == 3 and not explorer._scanning, timeout=10000)
    assert not explorer.stale


def test_cold_start_waits_for_the_catalogue_then_scans(analysis, qtbot):
    gallery, explorer, scans = analysis
    saved = gallery._facet_models
    gallery._facet_models = ()  # opened before the checkpoint list has loaded
    explorer.family.clear()
    gallery.show_view("Analysis")
    qtbot.wait(100)
    assert scans.started == 0 and explorer._auto_pending
    gallery._facet_models = saved  # the catalogue arrives (Gallery refresh reports it to the page)
    explorer.page_shown()
    qtbot.waitUntil(lambda: scans.started == 1 and not explorer._scanning, timeout=10000)
    assert explorer.scan is not None and not explorer._auto_pending


def test_app_restored_on_analysis_scans_when_the_catalogue_loads(restored, qtbot):
    _gallery, explorer, scans = restored
    qtbot.waitUntil(lambda: scans.started == 1 and not explorer._scanning, timeout=10000)
    assert explorer.scan is not None and not explorer.stale


def test_typing_a_date_scans_only_for_a_complete_valid_date(analysis, qtbot):
    gallery, explorer, scans = analysis
    _open(gallery, qtbot, explorer, scans, 1)
    for partial in ("2", "2026", "2026-1", "2026-10-", "2026-10-0"):
        explorer.date.setCurrentText(partial)  # what typing does, one keystroke at a time
    _settle(qtbot, explorer)
    assert scans.started == 1 and not explorer.stale  # half-typed dates change nothing
    explorer.date.setCurrentText("2026-10-06")
    qtbot.waitUntil(lambda: scans.started == 2 and not explorer._scanning, timeout=10000)
    assert not explorer.stale and "2026-10-06" in explorer.scope_text
