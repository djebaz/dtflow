"""Window-owned slideshow presentation over the existing bounded Detail viewer."""

import math
import logging
from dataclasses import replace
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QEvent, QFile, QIODevice, QObject, QSignalBlocker, Qt, QTimer, Slot
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import (
    QApplication,
    QDoubleSpinBox,
    QGraphicsOpacityEffect,
    QLabel,
    QPushButton,
    QScrollArea,
    QSlider,
    QWidget,
)

from dtflow import gallery_limits
from dtflow.core.video import clip_summary
from dtflow.diagnostics import measurement
from dtflow.logging_setup import perf_enabled
from dtflow.services.gallery import locate_output, next_unrated_position, query_outputs
from dtflow.ui.gallery_detail_preview import toggle_image_focus

DIRECTIONS = ("forward", "backward", "new", "rate")
DIRECTION_TEXT = {"forward": "Forward →", "backward": "Backward ←", "new": "New ✦", "rate": "Rate ★"}
DIRECTION_NAMES = {"forward": "Forward", "backward": "Backward", "new": "New", "rate": "Rate"}
SUCCESSOR_COUNT = 8  # following identities kept with the resume anchor in case the anchor itself disappears

VIDEO_MIN_DWELL_MS = 2000  # a clip stays at least this long in F6, whatever shorter interval photos use
log = logging.getLogger(__name__)


class GallerySlideshow(QObject):
    """No image inventory or decoder of its own: advance through ordinary gallery paging."""

    def __init__(self, gallery):
        super().__init__(gallery.page)
        self.gallery = gallery
        self.active = False
        self.scrubbing = False
        self._dragging = False
        self._held_keys = set()
        self._preview_number = 1
        self._seek_target = None
        self.mode = "forward"
        self._known_head: list[str] | None = None  # newest identities seen so far (bounded to one batch)
        self._queue: list[str] = []  # new identities not shown yet, oldest arrival first
        self._anchor: str | None = None  # picture on screen when the current run of new images began
        self._anchor_following: list[str] = []
        self._anchor_ordinal = 0
        self._anchor_shift = 0
        self._busy = False  # an identity lookup is in flight
        self._epoch = 0  # bumped when a lookup or head read becomes obsolete
        self._head_read = False
        self._head_again = False
        self._head_page = None  # one bounded, live head read; no decoded images
        self._head_query = None
        self.navigation_revision = 0
        self._navigation_started = None
        self._ready_at = None
        self._advance_at = None
        self._deferrals = 0
        self._defer_reason = ""
        self._defer_at = 0.0
        self.deferred_query = None
        self.deferred_image = None
        self.deferred_retry = None
        self.button = gallery._widget("gallerySlideshowButton", QPushButton)
        self.interval = gallery._widget("gallerySlideshowInterval", QDoubleSpinBox)
        self.info_scroll = gallery._widget("gallerySlideshowInfoScroll", QScrollArea)
        self.info_scroll.hide()
        source = QFile(str(Path(__file__).with_name("forms") / "gallery_slideshow.ui"))
        if not source.open(QIODevice.OpenModeFlag.ReadOnly):
            raise RuntimeError("Cannot open slideshow controls form")
        try:
            self.controls = QUiLoader().load(source, gallery.surface)
        finally:
            source.close()
        if self.controls is None:
            raise RuntimeError("Cannot load slideshow controls form")
        self.controls.hide()
        self.seconds = self.controls.findChild(QDoubleSpinBox, "slideshowSeconds")
        self.direction = self.controls.findChild(QPushButton, "slideshowDirection")
        self.position = self.controls.findChild(QSlider, "slideshowPosition")
        self.position_label = self.controls.findChild(QLabel, "slideshowPositionLabel")
        if self.seconds is None or self.direction is None or self.position is None or self.position_label is None:
            raise ValueError("Missing slideshow rate/direction control")
        self.pager = gallery._widget("galleryPagerBar")
        self.header = gallery._widget("galleryBrandRow")
        self._pager_opacity = None
        self.opacity = QGraphicsOpacityEffect(self.controls)
        self.controls.setGraphicsEffect(self.opacity)
        self.opacity.setOpacity(0.35)
        self.controls.installEventFilter(self)
        for widget in self.controls.findChildren(QWidget):
            widget.installEventFilter(self)
        gallery.surface.installEventFilter(self)
        self.controls.findChild(QPushButton, "slideshowPrevious").clicked.connect(lambda: self.navigate(-1))
        self.controls.findChild(QPushButton, "slideshowNext").clicked.connect(lambda: self.navigate(1))
        self.controls.findChild(QPushButton, "slideshowLeave").clicked.connect(self.stop)
        self.seconds.valueChanged.connect(self.interval.setValue)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._advance)
        self.idle_timer = QTimer(self)
        self.idle_timer.setSingleShot(True)
        self.idle_timer.setInterval(2500)
        self.idle_timer.timeout.connect(self._hide_controls)
        self.flash_timer = QTimer(self)  # a shortcut lights its overlay like a hover, then lets it fade again
        self.flash_timer.setSingleShot(True)
        self.flash_timer.setInterval(700)
        self.flash_timer.timeout.connect(self._sync_opacity)
        self.wheel_timer = QTimer(self)
        self.wheel_timer.setSingleShot(True)
        self.wheel_timer.setInterval(180)
        self.wheel_timer.timeout.connect(self._finish_interaction)
        self.direction.clicked.connect(self._cycle_direction)
        self._update_direction()
        self.position.valueChanged.connect(self._seek)
        self.position.sliderPressed.connect(self._begin_drag)
        self.position.sliderReleased.connect(self._end_drag)
        self.position.sliderMoved.connect(self._preview_position)
        self.button.clicked.connect(self.toggle)
        self.interval.valueChanged.connect(self._interval_changed)
        # Images' header/brand and other shell controls are siblings of the gallery page.
        # Keep slideshow available when focus stays in a sibling shell control.
        self.shortcut = QShortcut(QKeySequence("F6"), gallery.page.window())
        self.shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self.shortcut.setAutoRepeat(False)
        self.shortcut.activated.connect(self.toggle)
        gallery.runner.shutdown_started.connect(self.stop)
        gallery.page._slideshow = self
        if gallery._ratings is not None:
            gallery._ratings.saved.connect(self._rating_saved)

    def toggle(self) -> None:
        if self.active:
            self.stop()
        elif self.gallery._active and not self.gallery.runner.closed and self.gallery.items:
            self.start()
        else:
            with QSignalBlocker(self.button):
                self.button.setChecked(False)

    def start(self) -> None:
        gallery = self.gallery
        gallery.video_player.release(show_play=True)  # a clip started outside F6 is laid out for Detail
        self._previous_view = gallery.mode
        self._previous_live = gallery._live_mode
        self._previous_focus = bool(gallery.page.property("imageFocus"))
        self._window = gallery.page.window()
        self._window_state = self._window.windowState()
        self._mouse_tracking = [
            (widget, widget.hasMouseTracking())
            for widget in (
                gallery.surface,
                self.info_scroll.viewport(),
                gallery.hover_card,
                gallery.hover_card.prompt.viewport(),
            )
        ]
        for widget, _previous in self._mouse_tracking:
            widget.setMouseTracking(True)
        self._filmstrip_visible = gallery.film_scroll.isVisibleTo(gallery.page)
        self._header_visible = self.header.isVisibleTo(gallery.page)
        self._pager_index = gallery.page.layout().indexOf(self.pager)
        self.active = True
        self._ready_at = self._advance_at = None
        with QSignalBlocker(self.button):
            self.button.setChecked(True)
        self._reset_run()
        self._known_head = None
        # Polling/Follow must not pull an automatically advanced selection away; New keeps Live (no Follow)
        # so arriving images are detected while the view never moves by itself.
        gallery._apply_live(1 if self.new_available() else 0)
        self._update_direction()
        self._read_head()
        gallery.show_view("Detail")
        toggle_image_focus(gallery.page, True)
        self.header.hide()
        gallery.page.layout().removeWidget(self.pager)
        self.pager.setParent(gallery.surface)
        self.pager.setProperty("slideshow", True)
        self.pager.style().unpolish(self.pager)
        self.pager.style().polish(self.pager)
        self._pager_opacity = QGraphicsOpacityEffect(self.pager)
        self._pager_opacity.setOpacity(0.35)
        self.pager.setGraphicsEffect(self._pager_opacity)
        for widget in [self.pager, *self.pager.findChildren(QWidget)]:
            widget.installEventFilter(self)
        self.pager.show()
        gallery.film_scroll.hide()
        self.info_scroll.show()
        gallery.hover_card.set_dock(self.info_scroll)
        if gallery._ratings is not None:
            rating_form = gallery._ratings.form
            self._rating_home = rating_form.parentWidget()
            gallery.page.galleryRatingsHost.removeWidget(rating_form)
            rating_form.setParent(gallery.hover_card)
            gallery.hover_card.layout().insertWidget(0, rating_form)
            item = gallery._selected()
            if item is not None:
                gallery._sync_ratings(item, clip_summary(gallery._request(item)))
            gallery.hover_card.reposition()
        if self.mode == "rate":
            self._find_unrated(include_current=True)
        self._window.showFullScreen()
        QApplication.instance().installEventFilter(self)
        self._reveal_controls()
        self._position_controls()
        self.sync_position()
        self.timer.start(self.dwell_ms())

    @Slot()
    def stop(self) -> None:
        self.timer.stop()
        self.idle_timer.stop()
        self.flash_timer.stop()
        if not self.active:
            return
        used_head = self._head_page is not None
        self.active = False
        self._flush_deferrals()
        self._reset_run()
        self._known_head = None
        self._head_page = self._head_query = None
        self.wheel_timer.stop()
        self.scrubbing = self._dragging = False
        self._held_keys.clear()
        self._seek_target = None
        self._flush_deferred()
        QApplication.instance().removeEventFilter(self)
        self.controls.hide()
        gallery = self.gallery
        gallery.video_player.release(show_play=True)  # the F6 strips around a clip end with the slideshow
        gallery.surface_painter.hide_image = False
        for widget, previous in self._mouse_tracking:
            widget.setMouseTracking(previous)
        gallery.surface_painter.finish_transition()
        with QSignalBlocker(self.button):
            self.button.setChecked(False)
        if gallery._ratings is not None:
            rating_form = gallery._ratings.form
            gallery.hover_card.layout().removeWidget(rating_form)
            rating_form.setParent(self._rating_home)
            gallery.page.galleryRatingsHost.addWidget(rating_form)
            item = gallery._selected()
            if item is not None:
                gallery._sync_ratings(item, clip_summary(gallery._request(item)))
        gallery.hover_card.set_dock(None)
        self.info_scroll.hide()
        gallery.film_scroll.setVisible(self._filmstrip_visible)
        self.pager.setGraphicsEffect(None)
        self._pager_opacity = None
        self.pager.setParent(gallery.page)
        gallery.page.layout().insertWidget(self._pager_index, self.pager)
        self.pager.setProperty("slideshow", False)
        self.pager.style().unpolish(self.pager)
        self.pager.style().polish(self.pager)
        self.pager.show()
        self.header.setVisible(self._header_visible)
        gallery._slideshow_position = None
        if gallery._slideshow_page_dirty and not gallery.runner.closed:
            gallery._render_page()
            gallery._rendered_page = (gallery.offset, tuple(gallery.items))
            gallery._slideshow_page_dirty = False
        toggle_image_focus(gallery.page, self._previous_focus)
        if not gallery.runner.closed:
            self._window.setWindowState(self._window_state)
            gallery.show_view(self._previous_view, persist=False)
            restoring = gallery._restoring
            gallery._restoring = True
            try:
                gallery._apply_live(self._previous_live)
            finally:
                gallery._restoring = restoring
            gallery._schedule_save()
            if used_head and gallery._active:
                gallery.refresh(preserve=True, trigger="slideshow-stop")

    def _milliseconds(self) -> int:
        return round(self.interval.value() * 1000)

    def dwell_ms(self) -> int:
        """The interval for photos; clips are never advanced sooner than ``VIDEO_MIN_DWELL_MS``."""
        interval = self._milliseconds()
        item = self.gallery._presented_item
        if item is not None and clip_summary(self.gallery._request(item)) is not None:
            return max(interval, VIDEO_MIN_DWELL_MS)
        return interval

    def transition_timing(self) -> tuple[int, int]:
        """Spend one third of the configured interval fading at a fixed 60 Hz target."""
        duration = max(1, round(self._milliseconds() / 3))
        return duration, 60

    def _interval_changed(self, _value: float) -> None:
        with QSignalBlocker(self.seconds):
            self.seconds.setValue(self.interval.value())
        self.gallery._schedule_save()
        if self.active:
            self._reveal_controls()
            self.timer.start(self.dwell_ms())

    def _position_controls(self) -> None:
        self.pager.setGeometry(0, 0, self.gallery.surface.width(), self.pager.height())
        self.pager.raise_()
        self.controls.adjustSize()
        self.controls.move(
            max(0, self.gallery.surface.width() - self.controls.width() - 16),
            self.pager.height() + 12,
        )
        self.controls.raise_()

    def new_available(self) -> bool:
        """New relies on Newest first, where arrivals land at offset 0."""
        sort = getattr(self.gallery, "sort", None)  # built after this object while the page initializes
        return self.mode == "new" and (sort is None or sort.currentText() in ("Newest first", ""))

    def _update_direction(self) -> None:
        unavailable = self.mode == "new" and not self.new_available()
        text = DIRECTION_TEXT[self.mode]
        name = f"Slideshow direction: {DIRECTION_NAMES[self.mode]}"
        if unavailable:
            text += " (needs Newest first)"
            name += " (unavailable, plays as Forward: needs Newest first sort)"
        self.direction.setText(text)
        self.direction.setAccessibleName(name)
        self.seconds.setEnabled(self.mode != "rate")

    def _set_mode(self, mode: str) -> None:
        self.mode = mode
        self._update_direction()
        self.gallery._schedule_save()
        if self.active:
            self._reset_run()
            self._known_head = None
            self.gallery._apply_live(1 if self.new_available() else 0)
            self._read_head()
            self._reveal_controls()
            self.timer.start(self.dwell_ms())
            if self.mode == "rate":
                self._find_unrated(include_current=True)

    def _cycle_direction(self) -> None:
        self._set_mode(DIRECTIONS[(DIRECTIONS.index(self.mode) + 1) % len(DIRECTIONS)])

    def preferences(self) -> dict:
        """Convenience settings only; playback/fullscreen state is never resume authority."""
        return {"seconds": self.interval.value(), "direction": self.mode}

    def restore_preferences(self, document: dict) -> None:
        stored = document.get("slideshow")
        if not isinstance(stored, dict):
            return
        seconds = stored.get("seconds")
        direction = stored.get("direction")
        if direction not in DIRECTIONS:
            # Missing or invalid: the legacy boolean may still apply; otherwise Forward.
            direction = "backward" if stored.get("backward") is True and "direction" not in stored else "forward"
        if type(seconds) in (int, float) and 0.5 <= seconds <= 8 and math.isfinite(seconds):
            with QSignalBlocker(self.interval), QSignalBlocker(self.seconds):
                self.interval.setValue(seconds)
                self.seconds.setValue(seconds)
        self.mode = direction
        self._update_direction()

    # --- New direction: detection, queue and resume -------------------------------------------------

    def _reset_run(self) -> None:
        self._epoch += 1
        self._busy = False
        self._queue.clear()
        self._anchor = None
        self._anchor_following = []
        self._anchor_shift = 0
        self._navigation_started = None

    def _read_head(self) -> None:
        """Read the newest batch (current filters, offset 0); the bounded unit for spotting arrivals."""
        gallery = self.gallery
        if (
            not self.active
            or not self.new_available()
            or gallery.runner.closed
            or self.scrubbing
            or gallery._snapshot_at
        ):
            return
        if self._head_read:
            self._head_again = True
            return
        try:
            query = replace(gallery._query(offset=0), limit=gallery_limits.DEFAULT_BATCH)
        except Exception:  # an invalid filter text simply means no detection this round
            return
        if query != self._head_query:
            self._reset_run()
            self._known_head = None
            self._head_page = None
            self._head_query = query
        epoch = self._epoch
        self._head_read = True
        self._head_again = False
        started = monotonic()

        async def read():
            page = await query_outputs(gallery.state_dir, query)
            return None if page.snapshot_at else page

        def done(result, error):
            self._head_read = False
            if not self.active or gallery.runner.closed or self.scrubbing:
                return
            if epoch != self._epoch:
                self._read_head()
                return
            try:
                current = replace(gallery._query(offset=0), limit=gallery_limits.DEFAULT_BATCH)
            except Exception:
                return
            if query != current or not self.new_available():
                return
            if error is not None or result is None:
                # Keep the ordinary snapshot/failure/recovery owner; a head read
                # is never a separate browsing authority or a recovery success.
                gallery.refresh(preserve=True, trigger="live_recovery")
                return
            self._head_page = result
            self._head_seen([item.identity for item in result.items])
            if perf_enabled():
                measurement(
                    log,
                    "slideshow.arrivals",
                    new_count=self._last_arrivals,
                    pending_count=len(self._queue),
                    detection_ms=(monotonic() - started) * 1000,
                )
            if self._head_again:
                self._read_head()

        gallery.runner.submit(read(), done)

    def _head_seen(self, head: list[str]) -> None:
        self._last_arrivals = 0
        known = self._known_head
        self._known_head = head
        if known is None or not self.new_available():
            return
        seen = set(known)
        arrived = []
        for identity in head:  # only the leading run counts: a deletion pulling an old image in at the end is not new
            if identity in seen:
                break
            arrived.append(identity)
        if arrived:
            self._last_arrivals = len(arrived)
            if self._anchor is not None:
                self._anchor_shift += len(arrived)
            self._queue.extend(reversed(arrived))  # oldest arrival first
            # Speed wins over exhaustive delivery: retain at most one head's
            # pending identities, in their existing arrival order.
            self._queue = list(dict.fromkeys(self._queue))[-gallery_limits.DEFAULT_BATCH :]

    def refreshed(self) -> None:
        """Called after each completed gallery read."""
        if self.active and self.new_available() and not self.scrubbing:
            self._read_head()

    def drop_run(self) -> None:
        """Manual navigation takes control: queue and anchor go, New continues from the chosen picture."""
        if self._queue or self._anchor is not None or self._busy:
            self._reset_run()

    def _begin_run(self) -> None:
        gallery = self.gallery
        if self._anchor is not None:
            return
        self._anchor = gallery.selected_id
        index = next((i for i, item in enumerate(gallery.items) if item.identity == self._anchor), -1)
        self._anchor_ordinal = gallery.offset + index if index >= 0 else 0
        self._anchor_following = [item.identity for item in gallery.items[index + 1 : index + 1 + SUCCESSOR_COUNT]]
        self._anchor_shift = 0

    def _lookup(self, identities: list[str], done) -> None:
        """Resolve a resume anchor and verify its identity in one bounded live page."""
        gallery = self.gallery
        self._busy = True
        epoch = self._epoch
        try:
            query = replace(gallery._query(offset=0), limit=gallery_limits.DEFAULT_BATCH)
        except Exception:
            self._busy = False
            return

        async def work():
            for rank, identity in enumerate(identities):
                position = await locate_output(gallery.state_dir, query, identity)
                if position is not None:
                    offset = (position // gallery_limits.DEFAULT_BATCH) * gallery_limits.DEFAULT_BATCH
                    # Include the following batch so an anchor at its boundary
                    # still has an identity-verified successor in this read.
                    page = await query_outputs(
                        gallery.state_dir, replace(query, offset=offset, limit=2 * gallery_limits.DEFAULT_BATCH)
                    )
                    index = next((i for i, item in enumerate(page.items) if item.identity == identity), None)
                    if index is not None:
                        return rank, page, index
            return None

        def finished(result, error):
            if epoch != self._epoch or not self.active:
                return
            self._busy = False
            try:
                current = replace(gallery._query(offset=0), limit=gallery_limits.DEFAULT_BATCH)
            except Exception:
                current = None
            if query != current:
                self._reset_run()
                self.timer.start(100)
                return
            done(None if error is not None else result)

        gallery.runner.submit(work(), finished)

    def _show_number(self, number: int) -> None:
        self.navigation_revision += 1
        self._seek_target = number
        self.gallery.slideshow_seek(number)
        self.sync_position()
        self.timer.start(100 if self._seek_target is not None or self.gallery._image_pending else self.dwell_ms())

    def _take_new(self) -> bool:
        """At an advance: show the next pending new image, or resume after the anchor. True when handled here."""
        if not self.new_available():
            return False
        try:
            query = replace(self.gallery._query(offset=0), limit=gallery_limits.DEFAULT_BATCH)
        except Exception:
            return False
        if query != self._head_query:
            self._read_head()
            return False
        while self._queue:
            self._begin_run()
            identity = self._queue.pop(0)
            self._seek_target = None
            if self.gallery.slideshow_select(identity, self._head_page):
                self.navigation_revision += 1
                self.timer.start(100 if self.gallery._image_pending else self.dwell_ms())
                return True
        if self._anchor is not None:
            self._resume()
            return True
        return False

    def _resume(self) -> None:
        gallery = self.gallery
        candidates = [self._anchor, *self._anchor_following]
        ordinal = self._anchor_ordinal + self._anchor_shift

        def resumed(result):
            if self._queue:  # another new image arrived while resolving: keep the run going
                self.timer.start(0)
                return
            if result is None:  # nothing of the old neighbourhood is left: use the shifted ordinal
                target = ordinal
            else:
                rank, page, index = result
                target = index + 1 if rank == 0 else index
                if target < len(page.items):
                    identity = page.items[target].identity
                    start = (target // gallery_limits.DEFAULT_BATCH) * gallery_limits.DEFAULT_BATCH
                    page = replace(
                        page,
                        offset=page.offset + start,
                        items=page.items[start : start + gallery_limits.DEFAULT_BATCH],
                        limit=gallery_limits.DEFAULT_BATCH,
                    )
                    self._anchor = None
                    self._anchor_following = []
                    self._anchor_shift = 0
                    self._seek_target = None
                    self.navigation_revision += 1
                    gallery.slideshow_select(identity, page)
                    self.timer.start(100 if gallery._image_pending else self.dwell_ms())
                    return
                target = page.offset + target
                if target < page.total:
                    # A burst shifted the anchor past the bounded successor
                    # window. Retry the anchor, never substitute an ordinal.
                    self.timer.start(250)
                    return
            self._anchor = None
            self._anchor_following = []
            self._anchor_shift = 0
            if target >= gallery.total:
                target = 0
            self._show_number(target + 1)

        self._lookup(candidates, resumed)

    def sync_position(self) -> None:
        if not self.active or self.scrubbing or self.position.isSliderDown():
            return
        gallery = self.gallery
        index = next((i for i, item in enumerate(gallery.items) if item.identity == gallery.selected_id), -1)
        number = gallery.offset + index + 1 if index >= 0 else 0
        if self._seek_target is not None:
            target = min(self._seek_target, gallery.total)
            if number != target or (gallery._loading and not gallery._query_passive) or gallery._image_pending:
                return  # an older read must not drag the scrubber back before the requested image is ready
            self._seek_target = None
        with QSignalBlocker(self.position):
            self.position.setRange(1, max(1, gallery.total))
            self.position.setValue(max(1, number))
        self.position.setEnabled(gallery.total > 0)
        self.position_label.setText(f"{number:,} / {gallery.total:,}")

    def _preview_position(self, number: int) -> None:
        self._preview_number = number
        self.position_label.setText(f"{number:,} / {self.gallery.total:,}")

    def _seek(self, number: int) -> None:
        if self.active and not self.gallery.runner.closed:
            if self.scrubbing:
                self._preview_position(number)
                return
            self._reveal_controls()
            self.drop_run()
            self.navigation_revision += 1
            self._seek_target = number
            self.gallery.slideshow_seek(number)
            self.sync_position()
            self.timer.start(self.dwell_ms())

    def wants_position(self, number: int) -> bool:
        return self._seek_target is None or number == min(self._seek_target, self.gallery.total)

    def _begin_interaction(self) -> None:
        if not self.scrubbing:
            self._preview_number = self.position.value()
            self.scrubbing = True
        self.timer.stop()
        self.gallery._pending_jump_timer.stop()

    def _begin_drag(self) -> None:
        self._dragging = True
        self._begin_interaction()

    def _end_drag(self) -> None:
        self._preview_number = self.position.sliderPosition()
        self._dragging = False
        self._finish_interaction()

    def _preview_step(self, delta: int, *, wrap: bool = False) -> None:
        self._begin_interaction()
        total = max(1, self.gallery.total)
        wanted = self._preview_number + delta
        number = (wanted - 1) % total + 1 if wrap else min(max(1, wanted), total)
        with QSignalBlocker(self.position):
            self.position.setValue(number)
        self._preview_position(number)

    def _flush_deferred(self) -> None:
        query, self.deferred_query = self.deferred_query, None
        image, self.deferred_image = self.deferred_image, None
        retry, self.deferred_retry = self.deferred_retry, None
        if self.gallery.runner.closed:
            return
        if query is not None:
            prepared, args = query
            (self.gallery._apply_query_done if prepared else self.gallery._query_done)(*args)
        if image is not None:
            self.gallery._image_done(*image)
        if retry is not None:
            self.gallery._retry_detail_image(*retry)

    def _finish_interaction(self) -> None:
        if not self.scrubbing or self._dragging or self._held_keys or self.wheel_timer.isActive():
            return
        self.scrubbing = False
        number = self._preview_number
        self._seek_target = number
        self._flush_deferred()
        self._seek(number)
        if self.gallery._pending_page_jump is not None:
            self.gallery._pending_jump_timer.start()
        self.gallery._pump_thumbnails()
        self._read_head()

    def _reveal_controls(self) -> None:
        if self.active:
            self.pager.show()
            self.controls.show()
            self._position_controls()
            self.idle_timer.start()

    def _hide_controls(self) -> None:
        if QApplication.activePopupWidget() is not None or self.scrubbing:
            self.idle_timer.start()
            return
        if self.gallery.video_player.panel_shown:
            return  # a clip keeps its top strip for the pager and controls, so they stay visible over it
        self.pager.hide()
        self.controls.hide()

    def eventFilter(self, watched, event):
        if not self.active:
            return False
        if not isinstance(watched, QWidget) or watched.window() is not self._window:
            return False
        if event.type() in (
            QEvent.Type.MouseMove,
            QEvent.Type.MouseButtonPress,
            QEvent.Type.KeyPress,
            QEvent.Type.Wheel,
        ):
            self._reveal_controls()
        if (
            event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress, QEvent.Type.KeyRelease)
            and event.key() in (Qt.Key.Key_Plus, Qt.Key.Key_Minus)
            and event.modifiers() == Qt.KeyboardModifier.KeypadModifier
        ):
            if event.type() == QEvent.Type.KeyPress:
                self.interval.stepBy(-1 if event.key() == Qt.Key.Key_Plus else 1)
                self._flash_controls()
            event.accept()
            return True
        if (
            event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress, QEvent.Type.KeyRelease)
            and event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right)
            and (
                event.modifiers() == Qt.KeyboardModifier.NoModifier
                or (event.type() == QEvent.Type.KeyRelease and event.key() in self._held_keys)
            )
        ):
            if event.type() == QEvent.Type.KeyPress:
                self._held_keys.add(event.key())
                self._flash_controls()
                self._preview_step(-1 if event.key() == Qt.Key.Key_Left else 1, wrap=True)
            elif event.type() == QEvent.Type.KeyRelease and not event.isAutoRepeat():
                self._held_keys.discard(event.key())
                self._finish_interaction()
            event.accept()
            return True
        if event.type() == QEvent.Type.WindowDeactivate:
            self._held_keys.clear()
            self._dragging = False
            self._finish_interaction()
        if watched is self.gallery.surface:
            if event.type() == QEvent.Type.Resize:
                self._position_controls()
            return False  # image wheel keeps its existing zoom behavior
        if not (
            watched is self.controls
            or self.controls.isAncestorOf(watched)
            or watched is self.pager
            or self.pager.isAncestorOf(watched)
        ):
            return False
        if event.type() == QEvent.Type.Wheel:
            delta = event.angleDelta().y() or event.pixelDelta().y()
            if delta:
                step = 1 if delta > 0 else -1
                if watched is self.position or watched is self.position_label:
                    self._preview_step(step * 10)
                    self.wheel_timer.start()
                else:
                    self.interval.stepBy(step)
            event.accept()
            return True
        if event.type() in (QEvent.Type.Enter, QEvent.Type.FocusIn):
            effect = self._pager_opacity if watched is self.pager or self.pager.isAncestorOf(watched) else self.opacity
            if effect is not None:
                effect.setOpacity(1.0)
        elif event.type() in (QEvent.Type.Leave, QEvent.Type.FocusOut):
            QTimer.singleShot(0, self, self._sync_opacity)
        return False

    def _flash_controls(self) -> None:
        """Brighten the controls as if hovered when a shortcut acts on them; they dim again shortly after."""
        self.opacity.setOpacity(1.0)
        self.flash_timer.start()

    def _sync_opacity(self) -> None:
        focus = QApplication.focusWidget()
        engaged = (
            self.controls.underMouse()
            or focus is self.controls
            or (focus is not None and self.controls.isAncestorOf(focus))
        )
        self.opacity.setOpacity(1.0 if engaged else 0.35)
        if self._pager_opacity is not None:
            engaged = (
                self.pager.underMouse() or focus is self.pager or (focus is not None and self.pager.isAncestorOf(focus))
            )
            self._pager_opacity.setOpacity(1.0 if engaged else 0.35)

    def image_requested(self) -> None:
        if self.active and perf_enabled():
            self._navigation_started = monotonic()

    def image_ready(self) -> None:
        if self.active and not self.scrubbing:
            if perf_enabled():
                now = monotonic()
                measurement(
                    log,
                    "slideshow.image_ready",
                    identity=self.gallery.selected_id,
                    navigation_ms=(now - self._navigation_started) * 1000
                    if self._navigation_started is not None
                    else None,
                    display_interval_ms=(now - self._ready_at) * 1000 if self._ready_at is not None else None,
                )
                self._ready_at = now
                self._navigation_started = None
            self.sync_position()
            self.timer.start(self.dwell_ms())

    def _flush_deferrals(self) -> None:
        if self._deferrals and perf_enabled():
            measurement(
                log,
                "slideshow.advance",
                action="deferred",
                reason=self._defer_reason,
                count=self._deferrals,
                elapsed_ms=(monotonic() - self._defer_at) * 1000,
            )
        self._deferrals = 0

    def _defer(self, reason: str) -> None:
        if perf_enabled():
            now = monotonic()
            if self._deferrals and (reason != self._defer_reason or now - self._defer_at >= 5):
                self._flush_deferrals()
            if not self._deferrals:
                self._defer_at = now
                self._defer_reason = reason
            self._deferrals += 1
        self.timer.start(100)

    def _rating_saved(self, identity: str) -> None:
        if self.active and self.mode == "rate" and identity == self.gallery.selected_id:
            if self.gallery._ratings.complete():
                self._find_unrated()

    def _find_unrated(self, *, include_current: bool = False) -> None:
        gallery = self.gallery
        if self._busy or gallery.runner.closed:
            return
        identity, epoch = gallery.selected_id, self._epoch
        if identity is None:
            return
        self._busy = True

        def done(position, error):
            if epoch != self._epoch or not self.active or self.mode != "rate":
                return
            self._busy = False
            if identity != gallery.selected_id:
                return
            if error is not None or position is None:
                self.stop()
                return
            current = next((i for i, item in enumerate(gallery.items) if item.identity == identity), -1)
            if position == gallery.offset + current:
                # The initial read can predate writes whose saved signals were
                # ignored while this lookup was busy. Recheck after it settles.
                if include_current and gallery._ratings.complete():
                    self._find_unrated()
                return
            self._show_number(position + 1)

        gallery.runner.submit(
            next_unrated_position(gallery.state_dir, gallery._query(), identity, include_current=include_current), done
        )

    def _advance(self) -> None:
        gallery = self.gallery
        if not self.active:
            return
        if gallery.runner.closed or not gallery._active or gallery.mode != "Detail" or gallery._refresh_failing:
            self.stop()
            return
        if self.mode == "rate":
            return
        if self.scrubbing or self.position.isSliderDown():
            self._defer("scrubbing")
            return
        reason = next(
            (
                name
                for name, busy in (
                    ("navigation_query", gallery._loading and not gallery._query_passive),
                    ("image", gallery._image_pending),
                    ("page_jump", gallery._pending_page_jump is not None),
                    ("seek", gallery._slideshow_position is not None),
                    ("lookup", self._busy),
                )
                if busy
            ),
            None,
        )
        if reason:
            self._defer(reason)
            return
        if not gallery.items:
            self.stop()
            return
        self._flush_deferrals()
        if perf_enabled():
            now = monotonic()
            measurement(
                log,
                "slideshow.advance",
                action="advance",
                reason="arrivals" if self._queue else self.mode,
                interval_ms=(now - self._advance_at) * 1000 if self._advance_at is not None else None,
                since_ready_ms=(now - self._ready_at) * 1000 if self._ready_at is not None else None,
                dwell_ms=self.dwell_ms(),
            )
            self._advance_at = now
        if self._take_new():
            return
        self.navigate(-1 if self.mode == "backward" else 1, reveal=False)

    def navigate(self, delta: int, *, reveal: bool = True) -> None:
        gallery = self.gallery
        if (
            not self.active
            or gallery.runner.closed
            or (gallery._loading and not gallery._query_passive)
            or gallery._image_pending
            or gallery._pending_page_jump
        ):
            return
        if reveal:
            self._reveal_controls()
            self.drop_run()
        self.navigation_revision += 1
        gallery.slideshow_step(delta)
        # image_ready restarts the full dwell after decoding; a slow read/paging is only polled.
        self.timer.start(
            100 if (gallery._loading and not gallery._query_passive) or gallery._image_pending else self.dwell_ms()
        )
