"""Additive descriptive tables in assets.sqlite3. Caller owns the transaction and schema lifecycle."""

from __future__ import annotations

import hashlib
import json
import sqlite3

from dtflow.core.lora_metadata import (
    MAX_RECORD_BYTES,
    civitai_model_page_url,
    embedded,
    encode,
    identity,
    merge_provider_observations,
    provider,
    provider_examples,
    provider_statistics,
)

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS lora_descriptive_records ("
    "record_id TEXT PRIMARY KEY, kind TEXT NOT NULL, source_sha256 TEXT, source_size INTEGER, "
    "payload TEXT NOT NULL, statistics_json TEXT, examples_json TEXT, descriptions_json TEXT, tags_json TEXT)",
    "CREATE TABLE IF NOT EXISTS lora_descriptive_links ("
    "sha256 TEXT NOT NULL, size INTEGER NOT NULL, record_id TEXT NOT NULL "
    "REFERENCES lora_descriptive_records(record_id), PRIMARY KEY(sha256,size,record_id))",
    "CREATE INDEX IF NOT EXISTS lora_descriptive_sources ON lora_descriptive_records(source_sha256,source_size)",
)
MIGRATION_VERSION = 1
PROVIDER_ID = ("provider", "model_id", "version_id", "file_id")
SOURCE_FIELDS = (
    *PROVIDER_ID,
    "model_name",
    "version_name",
    "creator",
    "original_filename",
    "license",
    "tags",
    "trigger_words",
    "trigger_words_state",
    "base_model_label",
)
EMPTY = (None, "", [], {})


def migration_complete(db: sqlite3.Connection) -> bool:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='lora_metadata_migrations'").fetchone():
        return False
    return (
        db.execute("SELECT 1 FROM lora_metadata_migrations WHERE version=?", (MIGRATION_VERSION,)).fetchone()
        is not None
    )


def split_storage_ready(db: sqlite3.Connection) -> bool:
    """The columns and repartition commit together, so no additional migration marker is needed."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(lora_descriptive_records)")}
    return {"descriptions_json", "tags_json"} <= columns


def ensure_tables(db: sqlite3.Connection) -> int:
    if not available(db):
        for statement in SCHEMA:
            db.execute(statement)
        return 0
    # Upgrade intermediate draft databases at startup, or on an optional writer outside the desktop.
    columns = {row[1] for row in db.execute("PRAGMA table_info(lora_descriptive_records)")}
    for column in ("statistics_json", "examples_json", "descriptions_json", "tags_json"):
        if column not in columns:
            db.execute(f"ALTER TABLE lora_descriptive_records ADD COLUMN {column} TEXT")
    migrated = 0
    if not {"descriptions_json", "tags_json"} <= columns:
        # This is a one-time transactional repartition, not a re-import of legacy JSON.
        for row in db.execute("SELECT record_id,payload,descriptions_json,tags_json FROM lora_descriptive_records"):
            payload = read_payload(row)
            if not payload:
                continue
            db.execute(
                "UPDATE lora_descriptive_records SET payload=?,descriptions_json=?,tags_json=? WHERE record_id=?",
                (*encode_parts(payload), row["record_id"]),
            )
            migrated += 1
    return migrated


def available(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='lora_descriptive_records'").fetchone() is not None


def decode(value: str) -> dict:
    if not isinstance(value, str) or len(value) > MAX_RECORD_BYTES:
        return {}
    try:
        result = json.loads(value)
    except (ValueError, RecursionError):
        return {}
    return result if isinstance(result, dict) else {}


# These keys occur only in the bounded, normalized descriptive payload, not in arbitrary response objects.
_DESCRIPTION_KEYS = {"modelspec.description", "model_description", "version_description", "description"}
_TAG_KEYS = {"tags", "trigger_words", "trainedWords", "modelspec.trigger_phrase", "ss_class_tokens"}


def split_fields(value: dict, keys: set[str]) -> tuple[dict, dict]:
    """Partition selected fields without losing their original provenance or list position."""
    main, extra = {}, {}
    for key, item in value.items():
        if key in keys:
            extra[key] = item
        elif isinstance(item, dict):
            remainder, selected = split_fields(item, keys)
            main[key] = remainder
            if selected:
                extra[key] = selected
        elif key == "versions" and isinstance(item, list) and all(isinstance(v, dict) for v in item):
            parts = [split_fields(v, keys) for v in item]
            main[key] = [remainder for remainder, _ in parts]
            if any(selected for _, selected in parts):
                extra[key] = [selected for _, selected in parts]
        else:
            main[key] = item
    return main, extra


def join_fields(main: dict, extra: dict) -> dict:
    """Reassemble two partitions of the same atomically stored record, not independent observations."""
    result = dict(main)
    for key, item in extra.items():
        current = result.get(key)
        if isinstance(item, dict) and isinstance(current, dict):
            result[key] = join_fields(current, item)
        elif (
            key == "versions"
            and isinstance(item, list)
            and isinstance(current, list)
            and len(item) == len(current)
            and all(isinstance(v, dict) for v in (*item, *current))
        ):
            result[key] = [join_fields(left, right) for left, right in zip(current, item, strict=False)]
        else:
            result[key] = item
    return result


def encode_parts(payload: dict) -> tuple[str, str | None, str | None]:
    main, descriptions = split_fields(payload, _DESCRIPTION_KEYS)
    main, tags = split_fields(main, _TAG_KEYS)
    return encode(main), encode(descriptions) if descriptions else None, encode(tags) if tags else None


def read_payload(row, *, include_descriptions: bool = True, include_tags: bool = True) -> dict:
    """Read old combined records and new partitions through the same local projection."""
    payload = decode(row["payload"])
    if include_descriptions:
        if "descriptions_json" in row.keys():
            payload = join_fields(payload, decode(row["descriptions_json"]))
    else:
        payload, _ = split_fields(payload, _DESCRIPTION_KEYS)
    if include_tags:
        if "tags_json" in row.keys():
            payload = join_fields(payload, decode(row["tags_json"]))
    else:
        payload, _ = split_fields(payload, _TAG_KEYS)
    return payload


def link(db: sqlite3.Connection, sha256: str, size: int, record_id: str) -> None:
    if not identity(sha256, size):
        raise ValueError("Invalid descriptive output identity.")
    db.execute("INSERT OR IGNORE INTO lora_descriptive_links VALUES (?,?,?)", (sha256, size, record_id))


def retain_embedded(db, sha256, size, source_sha256, source_size, metadata) -> bool:
    if not identity(sha256, size) or not identity(source_sha256, source_size):
        raise ValueError("Invalid descriptive content identity.")
    payload = embedded(metadata)
    if payload is None:
        return False
    ensure_tables(db)
    key = f"embedded:{source_sha256}:{source_size}"
    row = db.execute(
        "SELECT payload,descriptions_json,tags_json FROM lora_descriptive_records WHERE record_id=?", (key,)
    ).fetchone()
    if row:
        old = embedded(read_payload(row)) or {"fields": {}, "tags": []}
        # Source bytes are immutable; a fuller extractor can enrich, never erase, their optional declarations.
        payload["fields"] = {**old.get("fields", {}), **payload["fields"]}
        previous = dict(old.get("tags", ()))
        previous.update(payload["tags"])
        payload["tags"] = list(previous.items())
        merged = embedded(payload) or old
        # The limit may exclude newer observations, but must never evict a previously retained tag.
        if set(dict(old.get("tags", ()))) <= set(dict(merged.get("tags", ()))):
            payload = merged
        else:
            payload = old
    db.execute(
        "INSERT INTO lora_descriptive_records "
        "(record_id,kind,source_sha256,source_size,payload,descriptions_json,tags_json) "
        "VALUES (?,?,?,?,?,?,?) ON CONFLICT(record_id) DO UPDATE SET "
        "payload=excluded.payload,descriptions_json=excluded.descriptions_json,tags_json=excluded.tags_json",
        (key, "embedded", source_sha256, source_size, *encode_parts(payload)),
    )
    link(db, sha256, size, key)
    link_source(db, source_sha256, source_size, sha256, size)
    return True


def migrate_legacy(db, entries: list[dict]) -> tuple[int, int, int]:
    """Import once per version, with the completion marker in the caller's data transaction."""
    upgraded = ensure_tables(db)
    if migration_complete(db):
        return 0, 0, upgraded
    migrated = skipped = 0
    for entry in entries:
        if entry.get("source_metadata") is None:
            continue
        sha, size = entry.get("sha256"), entry.get("size")
        payload = embedded(entry.get("source_metadata"))
        if not identity(sha, size) or payload is None:
            skipped += 1
            continue
        encoded = encode(payload)
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        key = f"legacy:{sha}:{size}:{digest}"
        inserted = db.execute(
            "INSERT OR IGNORE INTO lora_descriptive_records "
            "(record_id,kind,source_sha256,source_size,payload,descriptions_json,tags_json) "
            "VALUES (?, 'legacy', NULL, NULL, ?, ?, ?)",
            (key, *encode_parts(payload)),
        ).rowcount
        link(db, sha, size, key)
        migrated += inserted
    # Existing verified derivation identities retain metadata access without inventing a source-file identity.
    for entry in entries:
        sha, size = entry.get("sha256"), entry.get("size")
        parents = entry.get("quantized_from")
        if identity(sha, size) and isinstance(parents, list):
            for parent in parents:
                if isinstance(parent, dict) and identity(parent.get("sha256"), parent.get("size")):
                    inherit(db, sha, size, parent["sha256"], parent["size"])
    db.execute("CREATE TABLE IF NOT EXISTS lora_metadata_migrations (version INTEGER PRIMARY KEY)")
    db.execute("INSERT INTO lora_metadata_migrations VALUES (?)", (MIGRATION_VERSION,))
    return migrated, skipped, upgraded


def inherit(db, sha256, size, parent_sha256, parent_size) -> None:
    db.execute(
        "INSERT OR IGNORE INTO lora_descriptive_links SELECT ?,?,record_id FROM lora_descriptive_links "
        "WHERE sha256=? AND size=?",
        (sha256, size, parent_sha256, parent_size),
    )


def remove_output(db, sha256: str, size: int) -> int:
    """Existing explicit local-record removal drops only this output's links; shared observations survive."""
    if not available(db):
        return 0
    keys = [
        row["record_id"]
        for row in db.execute("SELECT record_id FROM lora_descriptive_links WHERE sha256=? AND size=?", (sha256, size))
    ]
    removed = db.execute("DELETE FROM lora_descriptive_links WHERE sha256=? AND size=?", (sha256, size)).rowcount
    for key in keys:
        db.execute(
            "DELETE FROM lora_descriptive_records WHERE record_id=? AND NOT EXISTS "
            "(SELECT 1 FROM lora_descriptive_links WHERE record_id=?)",
            (key, key),
        )
    return removed


def retain_provider(db, source_sha256: str, source_size: int, value: dict, *, fill_only: bool = False) -> None:
    if not identity(source_sha256, source_size):
        raise ValueError("Invalid descriptive source identity.")
    payload = provider(value)
    statistics = provider_statistics(value.get("statistics"))
    examples = provider_examples(value.get("examples"))
    ensure_tables(db)
    identity_fields = [payload.get(key) for key in PROVIDER_ID]
    key = (
        f"provider:{source_sha256}:{source_size}:"
        + hashlib.sha256(json.dumps(identity_fields, separators=(",", ":")).encode("utf-8")).hexdigest()
    )
    row = db.execute(
        "SELECT payload,descriptions_json,tags_json FROM lora_descriptive_records WHERE record_id=?", (key,)
    ).fetchone()
    if row:
        previous = provider(read_payload(row))
        if previous.get("trigger_words") and not payload.get("trigger_words"):
            payload.pop("trigger_words_state", None)
        # Missing/empty observations never erase useful retained values. IDs scope the provider observation.
        merged = merge_provider_observations(previous, payload, fill_only=fill_only)
        # A larger partial observation must not evict a previously retained record.
        if len(encode(merged).encode("utf-8")) <= MAX_RECORD_BYTES - 256:
            payload = merged
        else:
            payload = previous
    payload.update(source_sha256=source_sha256, source_size=source_size)
    db.execute(
        "INSERT INTO lora_descriptive_records "
        "(record_id,kind,source_sha256,source_size,payload,descriptions_json,tags_json) "
        "VALUES (?, 'provider', ?, ?, ?, ?, ?) ON CONFLICT(record_id) DO UPDATE SET "
        "payload=excluded.payload,descriptions_json=excluded.descriptions_json,tags_json=excluded.tags_json",
        (key, source_sha256, source_size, *encode_parts(payload)),
    )
    if statistics:
        row = db.execute("SELECT statistics_json FROM lora_descriptive_records WHERE record_id=?", (key,)).fetchone()
        previous = provider_statistics(decode(row["statistics_json"]))
        for scope, metrics in statistics.items():
            existing = previous.setdefault(scope, {})
            for metric, observation in metrics.items():
                if metric not in existing or (
                    not fill_only and observation["observed_at"] >= existing[metric]["observed_at"]
                ):
                    existing[metric] = observation
        db.execute("UPDATE lora_descriptive_records SET statistics_json=? WHERE record_id=?", (encode(previous), key))
    if examples:
        row = db.execute("SELECT examples_json FROM lora_descriptive_records WHERE record_id=?", (key,)).fetchone()
        previous = provider_examples(decode(row["examples_json"]))
        # Add or enrich complete examples within the existing budget; never evict older examples.
        for example_id, observation in examples.items():
            merged = merge_provider_observations(previous.get(example_id, {}), observation, fill_only=fill_only)
            candidate = {**previous, example_id: merged}
            if provider_examples(candidate) == candidate:
                previous = candidate
        db.execute("UPDATE lora_descriptive_records SET examples_json=? WHERE record_id=?", (encode(previous), key))
    # A provider record is also locally readable by the raw source's exact content identity.
    link(db, source_sha256, source_size, key)
    outputs = db.execute(
        "SELECT converted_sha256,converted_size FROM lora_sources WHERE sha256=? AND size=?",
        (source_sha256, source_size),
    ).fetchall()
    for output in outputs:
        if identity(output["converted_sha256"], output["converted_size"]):
            link(db, output["converted_sha256"], output["converted_size"], key)


def retain_provider_details(db, record) -> None:
    """Keep normal provenance in lora_sources; retain supplemental fields and displaced provenance only."""
    from dtflow.persistence.lora_sources import select_one

    current = select_one(db, record.sha256)
    incoming = {key: getattr(record, key) for key in SOURCE_FIELDS}
    details = {key: value for key, value in record.descriptive.items() if key not in SOURCE_FIELDS}
    identifier = {key: incoming[key] for key in PROVIDER_ID}
    if current and current["size"] == record.size:
        old = provider(current)
        if any(current[key] != identifier[key] for key in PROVIDER_ID):
            retain_provider(db, record.sha256, record.size, old, fill_only=True)
            # Keep the new provenance too if the operational row stays pinned to its established conversion.
            details.update(incoming)
        else:
            normal = provider(incoming)
            details.update({key: old[key] for key in SOURCE_FIELDS if key in old and normal.get(key) in EMPTY})
            if not normal.get("trigger_words") and old.get("trigger_words"):
                details["trigger_words_state"] = old["trigger_words_state"]
    retain_provider(db, record.sha256, record.size, details | identifier)


def link_source(db, source_sha256, source_size, output_sha256, output_size) -> None:
    if not available(db):
        return
    for row in db.execute(
        "SELECT record_id FROM lora_descriptive_records WHERE source_sha256=? AND source_size=?",
        (source_sha256, source_size),
    ).fetchall():
        link(db, output_sha256, output_size, row["record_id"])


def select_training(db, contents: tuple[tuple[str, int], ...]) -> dict:
    """Bounded batched desktop lookup; do not read provider payloads or canonical trigger words."""
    result = {}
    if not contents or not available(db):
        return result
    columns = {row[1] for row in db.execute("PRAGMA table_info(lora_descriptive_records)")}
    fields = "l.sha256,l.size,r.kind,r.payload"
    if "tags_json" in columns:
        fields += ",r.tags_json"
    for offset in range(0, len(contents), 128):
        batch = contents[offset : offset + 128]
        placeholders = ",".join("(?,?)" for _ in batch)
        rows = db.execute(
            f"SELECT {fields} FROM lora_descriptive_links l "
            "JOIN lora_descriptive_records r USING(record_id) "
            f"WHERE (l.sha256,l.size) IN (VALUES {placeholders}) AND r.kind IN ('embedded','legacy') "
            "ORDER BY l.sha256,l.size,r.record_id",
            tuple(value for pair in batch for value in pair),
        )
        for row in rows:
            if metadata := embedded(read_payload(row, include_descriptions=False)):
                entry = result.setdefault((row["sha256"], row["size"]), {"embedded_sources": [], "legacy_outputs": []})
                entry["embedded_sources" if row["kind"] == "embedded" else "legacy_outputs"].append(
                    {"metadata": metadata}
                )
    return result


def select(
    db,
    sha256: str,
    size: int,
    *,
    include_examples: bool = False,
    include_descriptions: bool = True,
    include_tags: bool = True,
) -> dict:
    result = {"embedded_sources": [], "legacy_outputs": [], "providers": [], "saved_trigger_words": ""}
    row = db.execute("SELECT trigger_words FROM lora_records WHERE sha256=? AND size=?", (sha256, size)).fetchone()
    if row:
        result["saved_trigger_words"] = row["trigger_words"]
    if available(db):
        columns = {row[1] for row in db.execute("PRAGMA table_info(lora_descriptive_records)")}
        fields = "r.record_id,r.kind,r.source_sha256,r.source_size,r.payload"
        if "statistics_json" in columns:
            fields += ",r.statistics_json"
        if include_descriptions and "descriptions_json" in columns:
            fields += ",r.descriptions_json"
        if include_tags and "tags_json" in columns:
            fields += ",r.tags_json"
        if include_examples and "examples_json" in columns:
            fields += ",r.examples_json"
        rows = db.execute(
            f"SELECT {fields} FROM lora_descriptive_links l JOIN lora_descriptive_records r USING(record_id) "
            "WHERE l.sha256=? AND l.size=? ORDER BY r.record_id",
            (sha256, size),
        ).fetchall()
        for row in rows:
            payload = read_payload(row, include_descriptions=include_descriptions, include_tags=include_tags)
            if row["kind"] == "provider":
                result["providers"].append(
                    provider(payload)
                    | {
                        "source_sha256": row["source_sha256"],
                        "source_size": row["source_size"],
                        "statistics": provider_statistics(decode(row["statistics_json"]))
                        if "statistics_json" in row.keys()
                        else {},
                    }
                )
                if include_examples:
                    result["providers"][-1]["examples"] = (
                        provider_examples(decode(row["examples_json"])) if "examples_json" in row.keys() else {}
                    )
            elif row["kind"] in ("embedded", "legacy") and (metadata := embedded(payload)):
                result["embedded_sources" if row["kind"] == "embedded" else "legacy_outputs"].append(
                    {
                        "record_id": row["record_id"],
                        "source_sha256": row["source_sha256"],
                        "source_size": row["source_size"],
                        "metadata": metadata,
                    }
                )
    from dtflow.persistence.lora_sources import select_for_output, select_one

    sources = list(select_for_output(db, sha256, size))
    raw = select_one(db, sha256)
    if raw is not None and raw["size"] == size:
        sources.append(raw)
    # Earlier outputs may still link this exact source even after a later conversion updated the source row.
    present = {source["sha256"] for source in sources}
    for observation in result["providers"][:]:
        source_hash = observation["source_sha256"]
        if source_hash not in present:
            source = select_one(db, source_hash)
            if source and source["size"] == observation["source_size"]:
                sources.append(source)
                present.add(source_hash)
    observations = {
        (p["source_sha256"], p["source_size"], *(p.get(k) for k in PROVIDER_ID)): p for p in result["providers"]
    }
    for source in sources:
        values = provider(source)
        if not include_tags:
            values, _ = split_fields(values, _TAG_KEYS)
        key = (source["sha256"], source["size"], *(values.get(k) for k in PROVIDER_ID))
        target = observations.setdefault(key, {"source_sha256": source["sha256"], "source_size": source["size"]})
        if target.get("trigger_words") and not values.get("trigger_words"):
            values.pop("trigger_words_state", None)
        target.update({k: v for k, v in values.items() if v not in EMPTY})
    # Derive a public link from the normalized IDs, never from a saved download URL or description.
    for observation in observations.values():
        if observation.get("provider") == "civitai":
            url = civitai_model_page_url(
                observation.get("model_id"), observation.get("version_id"), nsfw=observation.get("nsfw") is True
            )
            if url:
                observation["model_page_url"] = url
    result["providers"] = list(observations.values())
    return result
