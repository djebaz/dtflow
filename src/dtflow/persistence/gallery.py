"""Bounded read-only artifact discovery; never own, migrate or reconcile execution state."""

import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

from dtflow.core.output_layout import output_key, parse_final
from dtflow.core.gallery import SIZE_CLASSES, GalleryQuery
from dtflow.core.models import ValidationError
from dtflow.persistence.image_recycle import attach_read_only
from dtflow.persistence.store import SCHEMA_VERSION, PersistenceError, patched_sqlite

# The saver commits image paths followed by metadata.json only after every durable write succeeds.
# These references include non-default --out locations. Failed/orphaned files are not discovery sources.
MAX_EXPORT_AVAILABILITY_BATCH = 128
MAX_RECYCLE_PREFLIGHT_BATCH = 128


def _candidate_attempts(keys: tuple[str, ...]) -> tuple[str, ...] | None:
    """Give SQLite a necessary attempt substring filter, not ownership authority."""
    attempts = []
    for key in keys:
        match = output_key(key)
        parsed = parse_final(match[2]) if match else None
        if parsed is None:
            return None
        # Legacy names the attempt by folder, current names carry it in the file name.
        attempts.append(parsed[0] or match[1])
    return tuple(dict.fromkeys(attempts)) if attempts else None


BASE = """
WITH outputs AS (
 SELECT a.attempt_id, a.request_id, a.backend_id, a.updated_at_utc AS saved_at_utc,
        CASE WHEN json_valid(a.request_json) THEN a.request_json ELSE '{}' END AS request_json,
        p.value AS path, CAST(p.key AS INTEGER) AS ordinal,
        json_extract(a.artifacts_json, '$[' || (json_array_length(a.artifacts_json)-1) || ']') AS metadata_path
 FROM attempts a, json_each(CASE WHEN json_valid(a.artifacts_json) THEN a.artifacts_json ELSE '[]' END) p
 WHERE a.state='succeeded' AND a.remote_outcome='succeeded' AND p.type='text'
   AND CAST(p.key AS INTEGER) < json_array_length(a.artifacts_json)-1
   AND NOT EXISTS (SELECT 1 FROM image_recycle.records r
                   WHERE r.identity = a.attempt_id || ':' || CAST(p.key AS INTEGER)
                     AND r.outcome IN ('recycled', 'restored', 'deleted', 'absent'))
), records AS (
 SELECT *, attempt_id || ':' || ordinal AS identity,
   json_extract(request_json, '$.model_id') AS model,
   json_extract(request_json, '$.prompt') AS prompt,
   json_extract(request_json, '$.negative_prompt') AS negative,
   CASE WHEN json_extract(request_json, '$.operation')='inpaint'
          AND json_extract(request_json, '$.image_inputs.preserve_outside')=1
        THEN json_extract(request_json, '$.image_inputs.fit.source_width')
        ELSE json_extract(request_json, '$.width_px') END AS width,
   CASE WHEN json_extract(request_json, '$.operation')='inpaint'
          AND json_extract(request_json, '$.image_inputs.preserve_outside')=1
        THEN json_extract(request_json, '$.image_inputs.fit.source_height')
        ELSE json_extract(request_json, '$.height_px') END AS height
 FROM outputs
)
"""

# One canonical query, including identical availability rules. A borrowed
# snapshot connection reads its own indexed table, never a live attachment.
SNAPSHOT_BASE = BASE.replace("image_recycle.records", "main.records")


def lora_order(value: str) -> str:
    """Canonical sorted identifier/weight sequence; no LoRAs sort first, then casefolded identifiers."""
    try:
        loras = json.loads(value).get("loras", [])
        return json.dumps(sorted((x["identifier"].casefold(), float(x["weight"])) for x in loras))
    except (ValueError, TypeError, KeyError, AttributeError):
        return "[]"


@contextmanager
def reader(state: Path, *, include_recycle: bool = True, read_budget_seconds: float = 5):
    """Read existing execution state without initialization or the dispatch ownership lock.

    Only gallery availability queries need the separate image-recycling ledger.
    Callers doing a background usage recount can allow a longer bounded read; gallery
    navigation retains the short default budget.
    """
    path = Path(state).resolve() / "attempts.sqlite3"
    if not path.is_file():
        yield None
        return
    if not patched_sqlite(sqlite3.sqlite_version):
        raise PersistenceError("SQLite needs an official WAL-reset fix (3.51.3+ or a supported backport).")
    connection = None
    try:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
        connection.row_factory = sqlite3.Row
        if include_recycle:
            attach_read_only(connection, state)
        connection.execute("PRAGMA query_only=ON")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (1, 2, 3, 4, 5, 6, 7, 8, SCHEMA_VERSION):
            raise PersistenceError("Unsupported execution-state schema; browsing made no migration or reset.")
        connection.create_function("fold", 1, lambda text: str(text or "").casefold(), deterministic=True)
        connection.create_function("lora_order", 1, lora_order, deterministic=True)
        deadline = time.monotonic() + read_budget_seconds
        connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        connection.execute("BEGIN")
        yield connection
    except sqlite3.Error as exc:
        code = getattr(exc, "sqlite_errorname", "") or type(exc).__name__
        if code == "SQLITE_INTERRUPT":
            raise PersistenceError("Saved outputs could not be queried within the read budget.") from exc
        if code.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")):
            # WAL locking is per operating system: a Windows reader cannot share
            # a store that a WSL1 process has open (or the reverse).
            raise PersistenceError(
                f"Saved outputs are busy, possibly in use by DTFlow on another system ({code})."
            ) from exc
        if code.startswith(("SQLITE_IOERR_SHM", "SQLITE_IOERR_TRUNCATE")):
            # The same cross-OS conflict shows up as shared-memory I/O errors, but
            # so can a real disk problem; name both rather than guess.
            raise PersistenceError(
                f"Saved outputs could not be read; DTFlow may be open on another system, or the disk failed ({code})."
            ) from exc
        raise PersistenceError(f"Saved outputs could not be read ({code}).") from exc
    finally:
        if connection is not None:
            connection.close()


def clauses(query: GalleryQuery, db=None, *, snapshot: bool = False) -> tuple[str, list, str]:
    terms, values = [], []
    if query.fidelity or query.quality:
        if snapshot:
            raise PersistenceError("Rating filters require live state. Clear them to browse the snapshot.")
        has_ratings = db is not None and _has_ratings(db)
        for dimension in ("fidelity", "quality"):
            choice = getattr(query, dimension)
            if not choice:
                continue
            if not has_ratings:
                if choice != "unrated":
                    terms.append("0")
                continue
            score = f"(SELECT {dimension} FROM output_ratings WHERE identity=records.identity)"
            if choice in ("rated", "unrated"):
                terms.append(f"{score} IS {'NOT ' if choice == 'rated' else ''}NULL")
            else:
                terms.append(f"{score}=?")
                values.append(int(choice))
    for field, text in (("prompt", query.prompt), ("negative", query.negative)):
        if text:
            terms.append(f"instr(fold({field}), ?) > 0")
            values.append(text.casefold())
    if query.model:
        terms.append("model=?")
        values.append(query.model)
    if query.models:
        terms.append("model IN (SELECT value FROM json_each(?))")
        values.append(json.dumps(query.models))
    if query.identities:
        terms.append("identity IN (SELECT value FROM json_each(?))")
        values.append(json.dumps(query.identities))
    if query.lora:
        terms.append(
            "EXISTS (SELECT 1 FROM json_each(request_json, '$.loras') l WHERE json_extract(l.value, '$.identifier')=?)"
        )
        values.append(query.lora)
    for boundary, comparison in ((query.since, ">="), (query.until, "<")):
        if boundary:
            terms.append(f"julianday(saved_at_utc) {comparison} julianday(?)")
            values.append(boundary)
    for field, value in (("width", query.width), ("height", query.height)):
        if value is not None:
            terms.append(f"{field}=?")
            values.append(value)
    bounds = SIZE_CLASSES[query.size_class]
    if bounds:
        longer = "max(width, height)"
        terms.append(f"{longer} >= ?")
        values.append(bounds[0])
        if bounds[1] is not None:
            terms.append(f"{longer} < ?")
            values.append(bounds[1])
    if query.ratio in ("square", "portrait", "landscape"):
        comparison = {"square": "=", "portrait": "<", "landscape": ">"}[query.ratio]
        terms.append(f"width {comparison} height")
    elif query.ratio:
        a, b = map(int, query.ratio.split(":"))
        terms.append("width * ? = height * ?")
        values.extend((b, a))
    where = " AND ".join(terms) or "1"
    order = {
        "newest": "julianday(saved_at_utc) DESC",
        "oldest": "julianday(saved_at_utc) ASC",
        "model": "fold(model) ASC",
        "size": "width * height ASC, width ASC, height ASC",
        "loras": "lora_order(request_json) ASC",
    }[query.sort] + ", attempt_id ASC, ordinal ASC"
    return where, values, order


def query_records(state: Path, query: GalleryQuery, *, database=None) -> tuple[tuple[dict, ...], int]:
    """Count and return one bounded page from the same read snapshot."""
    base = SNAPSHOT_BASE if database is not None else BASE
    with nullcontext(database) if database is not None else reader(state) as db:
        if db is None:
            return (), 0
        where, values, order = clauses(query, db, snapshot=database is not None)
        total = db.execute(base + "SELECT count(*) FROM records WHERE " + where, values).fetchone()[0]
        rows = db.execute(
            base + f"SELECT * FROM records WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
            [*values, query.limit, query.offset],
        )
        return tuple(dict(row) for row in rows), total


def locate_record(state: Path, query: GalleryQuery, identity: str, *, database=None) -> int | None:
    """Find an anchor's position in filtered results without materializing those results."""
    base = SNAPSHOT_BASE if database is not None else BASE
    with nullcontext(database) if database is not None else reader(state) as db:
        if db is None:
            return None
        where, values, order = clauses(query, db, snapshot=database is not None)
        row = db.execute(
            base
            + f", ranked AS (SELECT identity, row_number() OVER (ORDER BY {order})-1 AS position FROM records WHERE {where}) SELECT position FROM ranked WHERE identity=?",
            [*values, identity],
        ).fetchone()
        return row[0] if row else None


def get_record(state: Path, identity: str) -> dict | None:
    with reader(state) as db:
        if db is None:
            return None
        row = db.execute(BASE + "SELECT * FROM records WHERE identity=?", (identity,)).fetchone()
        return dict(row) if row else None


_STAR_RATINGS = """CREATE TABLE output_ratings (
    identity TEXT PRIMARY KEY NOT NULL,
    fidelity INTEGER CHECK (fidelity IN (1, 2, 3, 4, 5)),
    quality INTEGER CHECK (quality IN (1, 2, 3, 4, 5))
)"""
# Pre-release tables named the first dimension ``adherence``; their test ratings are dropped, not converted.
_LEGACY_RATINGS = (
    _STAR_RATINGS.replace("fidelity", "adherence"),
    _STAR_RATINGS.replace("fidelity", "adherence").replace("IN (1, 2, 3, 4, 5)", "BETWEEN 1 AND 3"),
)


def _rating_schema(db: sqlite3.Connection) -> str | None:
    row = db.execute("SELECT sql FROM main.sqlite_schema WHERE type='table' AND name='output_ratings'").fetchone()
    return None if row is None else row[0].replace(" IF NOT EXISTS ", " ")


def _has_ratings(db: sqlite3.Connection) -> bool:
    """Whether the current rating table exists; a legacy table reads as no ratings until the next rating write."""
    schema = _rating_schema(db)
    if schema is None or schema in _LEGACY_RATINGS:
        return False
    if schema == _STAR_RATINGS:
        return True
    raise PersistenceError("Unsupported image-rating table; ratings were not changed.")


def _prepare_star_ratings(db: sqlite3.Connection) -> None:
    """Create the rating table inside the rating transaction, replacing a legacy ``adherence`` table."""
    if _has_ratings(db):
        return
    if _rating_schema(db) is not None:
        db.execute("DROP TABLE output_ratings")
    db.execute(_STAR_RATINGS)


def _require_rating_output(db: sqlite3.Connection, identity: str) -> None:
    attempt, _, ordinal = identity.partition(":")
    if len(ordinal) > 10 or not ordinal.isascii() or not ordinal.isdecimal() or str(int(ordinal)) != ordinal:
        raise ValidationError("This saved image is unavailable for rating.")
    row = db.execute(
        BASE
        + """SELECT 1 FROM records WHERE attempt_id=? AND ordinal=?
                  AND NOT (json_type(request_json, '$.num_frames') IS 'integer'
                       AND json_type(request_json, '$.model_id') IS 'text')""",
        (attempt, int(ordinal)),
    ).fetchone()
    if row is None:
        raise ValidationError("This saved image is unavailable for rating.")


def _read_ratings(db: sqlite3.Connection, identity: str) -> tuple[int | None, int | None]:
    row = db.execute("SELECT fidelity, quality FROM output_ratings WHERE identity=?", (identity,)).fetchone()
    return (row[0], row[1]) if row else (None, None)


def read_output_ratings(state: Path, identity: str) -> tuple[int | None, int | None]:
    """Read the selected output from live state, including pre-rating databases."""
    with reader(state) as db:
        if db is None:
            raise ValidationError("This saved image is unavailable for rating.")
        _require_rating_output(db, identity)
        if not _has_ratings(db):
            return None, None
        return _read_ratings(db, identity)


def write_output_rating(state: Path, identity: str, dimension: str, value: int | None) -> tuple[int | None, int | None]:
    """Commit one field over a short shared connection without taking dispatch ownership."""
    if dimension not in ("fidelity", "quality") or (
        value is not None and (type(value) is not int or not 1 <= value <= 5)
    ):
        raise ValidationError("Invalid image rating.")
    if not patched_sqlite(sqlite3.sqlite_version):
        raise PersistenceError("SQLite needs an official WAL-reset fix (3.51.3+ or a supported backport).")
    path = Path(state).resolve() / "attempts.sqlite3"
    try:
        # Open an existing database only. Do not initialize, migrate or recover execution state.
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
            db.execute("PRAGMA synchronous=FULL")
            attach_read_only(db, state)
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA user_version").fetchone()[0] not in range(1, SCHEMA_VERSION + 1):
                    raise PersistenceError("Unsupported execution-state schema; ratings were not changed.")
                _require_rating_output(db, identity)
                _prepare_star_ratings(db)
                if value is None:
                    db.execute(f"UPDATE output_ratings SET {dimension}=NULL WHERE identity=?", (identity,))
                    db.execute(
                        "DELETE FROM output_ratings WHERE identity=? AND fidelity IS NULL AND quality IS NULL",
                        (identity,),
                    )
                else:
                    db.execute(
                        f"""INSERT INTO output_ratings (identity, {dimension}) VALUES (?, ?)
                            ON CONFLICT(identity) DO UPDATE SET {dimension}=excluded.{dimension}""",
                        (identity, value),
                    )
                return _read_ratings(db, identity)
    except ValidationError:
        raise
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise PersistenceError("Image rating could not be saved.") from exc


def clear_output_ratings(state: Path) -> int:
    """Delete current or legacy rating records, without initializing or migrating execution state."""
    path = Path(state).resolve() / "attempts.sqlite3"
    if not patched_sqlite(sqlite3.sqlite_version):
        raise PersistenceError("SQLite needs an official WAL-reset fix (3.51.3+ or a supported backport).")
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA user_version").fetchone()[0] not in range(1, SCHEMA_VERSION + 1):
                    raise PersistenceError("Unsupported execution-state schema; ratings were not changed.")
                schema = _rating_schema(db)
                if schema is None:
                    return 0
                if schema != _STAR_RATINGS and schema not in _LEGACY_RATINGS:
                    raise PersistenceError("Unsupported image-rating table; ratings were not changed.")
                return db.execute("DELETE FROM output_ratings").rowcount
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise PersistenceError("Image ratings could not be cleared.") from exc


def recorded_video_identities(state: Path, identities: tuple[str, ...]) -> frozenset[str]:
    """Find selected video requests in bounded SQLite batches, without loading image pixels."""
    result = set()
    if not identities:
        return frozenset()
    for offset in range(0, len(identities), MAX_EXPORT_AVAILABILITY_BATCH):
        batch = identities[offset : offset + MAX_EXPORT_AVAILABILITY_BATCH]
        with reader(state) as db:
            if db is None:
                return frozenset(result)
            rows = db.execute(
                """SELECT a.attempt_id FROM attempts a
                   WHERE a.attempt_id IN (SELECT substr(value, 1, 32) FROM json_each(?))
                     AND json_type(CASE WHEN json_valid(a.request_json) THEN a.request_json ELSE '{}' END,
                                   '$.num_frames') = 'integer'
                     AND json_type(CASE WHEN json_valid(a.request_json) THEN a.request_json ELSE '{}' END,
                                   '$.model_id') = 'text'""",
                (json.dumps(batch),),
            )
            matches = {row[0] for row in rows}
        result.update(identity for identity in batch if identity.partition(":")[0] in matches)
    return frozenset(result)


def available_export_identities(state: Path, identities: tuple[str, ...]) -> frozenset[str]:
    """Read only committed, non-recycled identities using selected attempt primary keys.

    The exporter holds the original-file lease until these bounded skip outcomes
    are counted. No original files, requests or metadata payloads are loaded.
    """
    if len(identities) > MAX_EXPORT_AVAILABILITY_BATCH:
        raise ValueError("Export availability batch exceeds its bounded limit.")
    selected = []
    for identity in identities:
        if not isinstance(identity, str):
            continue
        attempt, separator, output = identity.partition(":")
        if not separator or not output.isascii() or not output.isdecimal():
            continue
        ordinal = int(output)
        if output != str(ordinal):
            continue
        selected.append((attempt, ordinal, identity))
    if not selected:
        return frozenset()
    with reader(state) as db:
        if db is None:
            return frozenset()
        rows = db.execute(
            """WITH selected AS (
                 SELECT json_extract(value, '$[0]') AS attempt_id,
                        json_extract(value, '$[1]') AS ordinal,
                        json_extract(value, '$[2]') AS identity
                 FROM json_each(?)
               )
               SELECT s.identity FROM selected s JOIN attempts a ON a.attempt_id=s.attempt_id
               WHERE a.state='succeeded' AND a.remote_outcome='succeeded'
                 AND s.ordinal < json_array_length(CASE WHEN json_valid(a.artifacts_json)
                                                       THEN a.artifacts_json ELSE '[]' END)-1
                 AND json_type(CASE WHEN json_valid(a.artifacts_json) THEN a.artifacts_json ELSE '[]' END,
                               '$[' || s.ordinal || ']')='text'
                 AND NOT EXISTS (SELECT 1 FROM image_recycle.records r
                                 WHERE r.identity=s.identity AND r.outcome IN ('recycled', 'restored', 'deleted', 'absent'))""",
            (json.dumps(selected),),
        )
        return frozenset(row[0] for row in rows)


def facets(state: Path, *, database=None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """At most 1000 exact model/LoRA choices; editable controls support identifiers beyond this list."""
    base = SNAPSHOT_BASE if database is not None else BASE
    with nullcontext(database) if database is not None else reader(state) as db:
        if db is None:
            return (), ()
        models = tuple(
            row[0]
            for row in db.execute(
                base
                + "SELECT DISTINCT model FROM records WHERE model IS NOT NULL ORDER BY fold(model), model LIMIT 1000"
            )
        )
        loras = tuple(
            row[0]
            for row in db.execute(
                base
                + "SELECT DISTINCT json_extract(l.value, '$.identifier') AS id FROM records, json_each(request_json, '$.loras') l WHERE id IS NOT NULL ORDER BY fold(id), id LIMIT 1000"
            )
        )
        return models, loras


def export_identities(state: Path, query: GalleryQuery, maximum: int) -> tuple[str, ...]:
    """Snapshot filtered identities only; close the read transaction before image conversion.

    A maximum+1 sentinel lets the export service reject over-budget selections without
    silently exporting a partial page. Query offset/limit do not restrict bulk export.
    """
    with reader(state) as db:
        if db is None:
            return ()
        where, values, order = clauses(query, db)
        rows = db.execute(
            BASE + f"SELECT identity FROM records WHERE {where} ORDER BY {order} LIMIT ?",
            [*values, maximum + 1],
        )
        return tuple(row[0] for row in rows)


def selection_candidates(
    state: Path,
    query: GalleryQuery,
    checked: tuple[str, ...],
    *,
    add: bool = False,
    maximum: int = 10_000,
) -> tuple[tuple[str, ...], int, int, tuple[str, ...]]:
    """Return new matching identities, hidden checked count and omitted matches.

    Read only stable IDs in a single bounded SQLite snapshot. Existing checked
    IDs keep their place; additions follow the current deterministic query sort.
    This does not silently limit or replace existing selections.
    """
    existing = set(checked)
    capacity = max(0, maximum - len(existing)) if add else 0
    additions: list[str] = []
    matched_checked: list[str] = []
    omitted = 0
    with reader(state) as db:
        if db is None:
            return (), len(existing), 0, ()
        where, values, order = clauses(query, db)
        rows = db.execute(BASE + f"SELECT identity FROM records WHERE {where} ORDER BY {order}", values)
        for row in rows:
            identity = row[0]
            if identity in existing:
                matched_checked.append(identity)
            elif add:
                if len(additions) < capacity:
                    additions.append(identity)
                else:
                    omitted += 1
    return tuple(additions), len(existing) - len(matched_checked), omitted, tuple(matched_checked)


def selection_paths(
    state: Path,
    identities: tuple[str, ...],
    *,
    read_path: Callable[[str], str] | None = None,
    read_record: Callable[[dict], str] | None = None,
) -> tuple[tuple[str, ...], int]:
    """Read source paths for checked recorded originals without Qt or image decodes."""
    targets = set(identities)
    if not targets:
        return (), 0
    found = {}
    with reader(state) as db:
        if db is None:
            return (), len(targets)
        for row in db.execute(BASE + "SELECT identity, attempt_id, ordinal, path, metadata_path FROM records"):
            if row["identity"] in targets:
                try:
                    source = Path(
                        read_record(dict(row))
                        if read_record is not None
                        else read_path(row["path"])
                        if read_path is not None
                        else row["path"]
                    )
                    if source.is_file() and not source.is_symlink():
                        found[row["identity"]] = str(source)
                except OSError:
                    continue
    return tuple(found[identity] for identity in identities if identity in found), len(targets) - len(found)


def recycle_preflight_batch(
    state: Path, identities: tuple[str, ...], *, path_key: Callable[[str], str] | None = None
) -> tuple[dict[str, dict], dict[str, int]]:
    """Read selected records and committed path ownership in one bounded snapshot.

    Path counts include recycled references, just like execution revalidation.
    Do not load request/metadata payloads or inspect original files here.
    """
    if len(identities) > MAX_RECYCLE_PREFLIGHT_BATCH:
        raise ValueError("Recycle preflight batch exceeds its bounded limit.")
    if not identities:
        return {}, {}
    attempts = tuple(dict.fromkeys(identity.partition(":")[0] for identity in identities))
    attempt_slots = ",".join("?" for _ in attempts)
    identity_slots = ",".join("?" for _ in identities)
    with reader(state) as db:
        if db is None:
            return {}, {}
        records = {
            row["identity"]: dict(row)
            for row in db.execute(
                BASE
                + "SELECT identity,attempt_id,ordinal,path,metadata_path FROM records "
                + f"WHERE attempt_id IN ({attempt_slots}) AND identity IN ({identity_slots})",
                (*attempts, *identities),
            )
        }
        paths = tuple(dict.fromkeys(record["path"] for record in records.values()))
        if not paths:
            return records, {}
        if path_key is not None:
            # Normalize only for reference counting, never persist access aliases.
            db.create_function("original_key", 1, path_key)
            keys = tuple(dict.fromkeys(path_key(path) for path in paths))
            attempts = _candidate_attempts(keys)
            # SQLite moves correlated EXISTS terms after plain ones, so the cheap
            # attempt filter gates the Python original_key callback through CASE.
            match = "original_key(p.value) IN (SELECT value FROM json_each(?))"
            condition = (
                " AND CASE WHEN EXISTS (SELECT 1 FROM json_each(?) allowed"
                f" WHERE instr(lower(p.value), allowed.value) > 0) THEN {match} ELSE 0 END"
                if attempts is not None
                else f" AND {match}"
            )
            parameters = (json.dumps(attempts), json.dumps(keys)) if attempts is not None else (json.dumps(keys),)
            counts = dict(
                db.execute(
                    """SELECT original_key(p.value),count(*) FROM attempts a,
                         json_each(CASE WHEN json_valid(a.artifacts_json)
                           THEN a.artifacts_json ELSE '[]' END) p
                   WHERE a.state='succeeded' AND a.remote_outcome='succeeded'
                     AND p.type='text' AND CAST(p.key AS INTEGER) < json_array_length(a.artifacts_json)-1"""
                    + condition
                    + " GROUP BY original_key(p.value)",
                    parameters,
                )
            )
            return records, counts
        counts = {
            row[0]: int(row[1])
            for row in db.execute(
                """SELECT p.value,count(*) FROM attempts a,
                         json_each(CASE WHEN json_valid(a.artifacts_json)
                           THEN a.artifacts_json ELSE '[]' END) p
                   WHERE a.state='succeeded' AND a.remote_outcome='succeeded'
                     AND p.type='text' AND p.value IN (SELECT value FROM json_each(?))
                     AND CAST(p.key AS INTEGER) < json_array_length(a.artifacts_json)-1
                   GROUP BY p.value""",
                (json.dumps(paths),),
            )
        }
        return records, counts


def path_reference_count(state: Path, path: str, *, path_key: Callable[[str], str] | None = None) -> int:
    """Count committed final-output references regardless of recycle state."""
    with reader(state) as db:
        if db is None:
            return 0
        if path_key is not None:
            db.create_function("original_key", 1, path_key)
            key = path_key(path)
            attempts = _candidate_attempts((key,))
            # The plain instr term precedes the callback, so SQLite checks it first.
            prefilter = " AND instr(lower(p.value), ?) > 0" if attempts is not None else ""
            parameters = (attempts[0], key) if attempts is not None else (key,)
            return int(
                db.execute(
                    """SELECT count(*) FROM attempts a,
                         json_each(CASE WHEN json_valid(a.artifacts_json)
                           THEN a.artifacts_json ELSE '[]' END) p
                   WHERE a.state='succeeded' AND a.remote_outcome='succeeded'
                     AND p.type='text' AND CAST(p.key AS INTEGER) < json_array_length(a.artifacts_json)-1"""
                    + prefilter
                    + " AND original_key(p.value)=?",
                    parameters,
                ).fetchone()[0]
            )
        row = db.execute(
            """SELECT count(*) FROM attempts a,
                     json_each(CASE WHEN json_valid(a.artifacts_json)
                       THEN a.artifacts_json ELSE '[]' END) p
               WHERE a.state='succeeded' AND a.remote_outcome='succeeded'
                 AND p.type='text' AND p.value=?
                 AND CAST(p.key AS INTEGER) < json_array_length(a.artifacts_json)-1""",
            (path,),
        ).fetchone()
        return int(row[0])


def next_unrated_position(
    state: Path, query: GalleryQuery, identity: str, *, include_current: bool = False
) -> int | None:
    """Find the next incomplete still image in the current sort, wrapping once."""
    with reader(state) as db:
        if db is None:
            return None
        where, values, order = clauses(query, db)
        has_ratings = _has_ratings(db)
        join = "LEFT JOIN output_ratings rating ON rating.identity=ranked.identity" if has_ratings else ""
        incomplete = "(rating.fidelity IS NULL OR rating.quality IS NULL)" if has_ratings else "1"
        row = db.execute(
            BASE
            + f""", ranked AS (
                SELECT identity, request_json, row_number() OVER (ORDER BY {order})-1 AS position
                FROM records WHERE {where}
            ), anchor AS (SELECT position AS current FROM ranked WHERE identity=?)
            SELECT position FROM ranked {join}
            WHERE {incomplete}
              AND json_type(request_json, '$.num_frames') IS NOT 'integer'
              AND (? OR ranked.identity != ?)
            ORDER BY CASE WHEN position >= COALESCE((SELECT current FROM anchor), 0) + ?
                          THEN 0 ELSE 1 END, position LIMIT 1""",
            [*values, identity, include_current, identity, 0 if include_current else 1],
        ).fetchone()
        return row[0] if row else None


def _rating_select(db: sqlite3.Connection, query: GalleryQuery, rated_only: bool = False):
    where, values, order = clauses(query, db)
    has_ratings = _has_ratings(db)
    scores = ", ".join(
        f"rating.{name} AS {name}" if has_ratings else f"NULL AS {name}" for name in ("fidelity", "quality")
    )
    join = "LEFT JOIN output_ratings rating ON rating.identity=records.identity" if has_ratings else ""
    # Saved still images only; video clips are not rated as images.
    still = "json_type(request_json, '$.num_frames') IS NOT 'integer'"
    where = f"{where} AND {still}"
    if rated_only:
        # Unrated outputs carry no rating evidence: they are never streamed, parsed or analyzed.
        where += " AND (rating.fidelity IS NOT NULL OR rating.quality IS NOT NULL)" if has_ratings else " AND 0"
    return scores, join, where, values, order


def rating_counts(db: sqlite3.Connection, query: GalleryQuery) -> tuple[int, int, int]:
    """Cheap COUNTs for the scope: all saved still images, and those with a fidelity or a quality rating."""
    _, join, where, values, _ = _rating_select(db, query)
    rated = "count(rating.fidelity), count(rating.quality)" if join else "0, 0"
    row = db.execute(BASE + f"SELECT count(*), {rated} FROM records {join} WHERE {where}", values).fetchone()
    return int(row[0]), int(row[1]), int(row[2])


def rating_total(db: sqlite3.Connection, query: GalleryQuery) -> int:
    """Rated outputs the scan will stream, from the same filters (for progress)."""
    _, join, where, values, _ = _rating_select(db, query, True)
    return db.execute(BASE + f"SELECT count(*) FROM records {join} WHERE {where}", values).fetchone()[0]


def rating_contents(db: sqlite3.Connection, query: GalleryQuery):
    """Distinct (sha256, size) of every prepared LoRA content of the rated outputs, so trigger metadata is read once."""
    _, join, where, values, _ = _rating_select(db, query, True)
    rows = db.execute(
        BASE + "SELECT DISTINCT json_extract(a.value, '$.sha256') AS sha256, json_extract(a.value, '$.size') AS size "
        f"FROM records {join}, json_each(records.request_json, '$.prepared_assets') a WHERE {where} "
        "AND json_type(a.value, '$.sha256')='text' AND json_type(a.value, '$.size')='integer'",
        values,
    )
    return [(row[0], row[1]) for row in rows]


def rating_records(db: sqlite3.Connection, query: GalleryQuery):
    """Stream every matching rated saved image with its ratings and original request evidence, no row limit."""
    scores, join, where, values, order = _rating_select(db, query, True)
    return db.execute(
        BASE
        + f"SELECT records.identity, records.attempt_id, records.request_json, {scores}, records.backend_id, records.width, records.height "
        f"FROM records {join} WHERE {where}",
        values,
    )


def rating_durations(db: sqlite3.Connection, query: GalleryQuery):
    """Existing successful settlement timings bound to exact attempts; never estimate from timestamps."""
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='queue_events' AND type='table'").fetchone():
        return ()
    _, join, where, values, _ = _rating_select(db, query, True)
    return db.execute(
        BASE + "SELECT json_extract(e.detail_json, '$.attempt_id'), "
        "json_extract(e.detail_json, '$.backend_elapsed_seconds') FROM queue_events e "
        "WHERE e.kind='item_settled' AND json_valid(e.detail_json) "
        "AND json_extract(e.detail_json, '$.state')='succeeded' "
        "AND json_type(e.detail_json, '$.backend_elapsed_seconds') IN ('real','integer') "
        f"AND json_extract(e.detail_json, '$.attempt_id') IN (SELECT records.attempt_id FROM records {join} WHERE {where})",
        values,
    )
