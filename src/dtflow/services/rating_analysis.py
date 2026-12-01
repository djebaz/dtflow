"""Explicit, read-only scan of the rated saved still images into compact typed records, plus worker-side projections.

The scan reads only the execution database (request, ratings) and the exact-content LoRA trigger metadata. It never
reads sidecar files, decodes images or contacts a provider. Rating filters of the Gallery are not part of the query.
"""

import asyncio
import math
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from threading import Event

from dtflow.core.gallery import GalleryQuery
from dtflow.core.rating_analysis import Record, View, parse_record, project, select
from dtflow.persistence import gallery
from dtflow.persistence.assets import read_lora_trigger_metadata
from dtflow.persistence.store import PersistenceError

PROGRESS_STEP = 250
READ_BUDGET_SECONDS = 3600  # a liveness bound for a stuck read, not an analysis limit
CONTENT_BATCH = 1000


class AnalysisCancelled(Exception):
    """Cooperative worker cancellation, delivered through the ordinary runner callback."""


@dataclass(frozen=True, slots=True)
class Scan:
    records: tuple[Record, ...]  # rated outputs only
    unreadable: int  # rated outputs whose recorded request could not be read
    total: int  # every saved still image of the scope, counted without reading it
    trigger_metadata_unavailable: bool
    rated_f: int = 0  # COUNTs over the whole scope, for the unrated figures
    rated_q: int = 0


def scope_query(models: tuple[str, ...], since: str | None, until: str | None) -> GalleryQuery:
    """Generation scope only: checkpoints and dates. Rating filters are deliberately never applied."""
    return GalleryQuery(models=models, since=since, until=until)


async def scan_ratings(state, query: GalleryQuery, cancelled: Event, progress: Callable[[int, int], None]) -> Scan:
    return await asyncio.to_thread(_scan, state, query, cancelled, progress)


def _scan(state, query: GalleryQuery, cancelled: Event, progress: Callable[[int, int], None]) -> Scan:
    records, unreadable, triggers, unavailable = [], 0, {}, False
    with gallery.reader(state, read_budget_seconds=READ_BUDGET_SECONDS) as db:
        if db is None:
            return Scan((), 0, 0, False)
        every, rated_f, rated_q = gallery.rating_counts(db, query)
        total = gallery.rating_total(db, query)  # rated outputs: the only ones read
        progress(0, total)
        if cancelled.is_set():
            raise AnalysisCancelled
        durations = {}
        for attempt, seconds in gallery.rating_durations(db, query):
            if cancelled.is_set():
                raise AnalysisCancelled
            if type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 0:
                if attempt not in durations:
                    durations[attempt] = float(seconds)
                elif durations[attempt] != seconds:
                    durations[attempt] = None  # conflicting evidence is unknown, not an arbitrary winner
        contents = sorted(gallery.rating_contents(db, query))
        try:
            # Unknown or unbound names never borrow another file's trigger words.
            for start in range(0, len(contents), CONTENT_BATCH):
                if cancelled.is_set():
                    raise AnalysisCancelled
                triggers.update(read_lora_trigger_metadata(state, tuple(contents[start : start + CONTENT_BATCH])))
        except (PersistenceError, sqlite3.Error, OSError, ValueError):
            triggers, unavailable = {}, True
        for scanned, row in enumerate(gallery.rating_records(db, query), 1):
            if cancelled.is_set():
                raise AnalysisCancelled
            record = parse_record(
                row[0],
                row[1],
                row[2],
                row[3],
                row[4],
                triggers,
                backend=row[5],
                duration=durations.get(row[1]),
                output_size=(row[6], row[7]),
            )
            if record is None:
                unreadable += 1
            else:
                records.append(record)
            if scanned % PROGRESS_STEP == 0:
                progress(scanned, total)
        progress(total, total)
    return Scan(tuple(records), unreadable, every, unavailable, rated_f, rated_q)


async def project_ratings(records: tuple[Record, ...], view: View):
    """Projections of already scanned records run off the GUI thread; only the small result returns."""
    return await asyncio.to_thread(project, list(records), view)


async def select_ratings(records: tuple[Record, ...], view: View, key: tuple) -> tuple[str, ...]:
    """The identities behind one chart selection, resolved off the GUI thread."""
    return await asyncio.to_thread(select, list(records), view, key)
