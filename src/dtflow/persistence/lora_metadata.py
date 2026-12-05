"""Additive descriptive tables in assets.sqlite3. Caller owns the transaction and schema lifecycle."""

from __future__ import annotations

import hashlib
import json
import sqlite3

from dtflow.core.lora_metadata import MAX_RECORD_BYTES, embedded, encode, identity, provider

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS lora_descriptive_records ("
    "record_id TEXT PRIMARY KEY, kind TEXT NOT NULL, source_sha256 TEXT, source_size INTEGER, "
    "payload TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS lora_descriptive_links ("
    "sha256 TEXT NOT NULL, size INTEGER NOT NULL, record_id TEXT NOT NULL "
    "REFERENCES lora_descriptive_records(record_id), PRIMARY KEY(sha256,size,record_id))",
    "CREATE INDEX IF NOT EXISTS lora_descriptive_sources ON lora_descriptive_records(source_sha256,source_size)",
)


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
    key = f"embedded:{source_sha256}:{source_size}"
    row = db.execute("SELECT payload FROM lora_descriptive_records WHERE record_id=?", (key,)).fetchone()
    if row:
        old = embedded(decode(row["payload"])) or {"fields": {}, "tags": []}
        # Source bytes are immutable; a fuller extractor can enrich, never erase, their optional declarations.
        payload["fields"] = {**old.get("fields", {}), **payload["fields"]}
        previous = dict(old.get("tags", ()))
        previous.update(payload["tags"])
        payload["tags"] = list(previous.items())
        payload = embedded(payload) or old
    db.execute(
        "INSERT INTO lora_descriptive_records VALUES (?,?,?,?,?) ON CONFLICT(record_id) "
        "DO UPDATE SET payload=excluded.payload",
        (key, "embedded", source_sha256, source_size, encode(payload)),
    )
    link(db, sha256, size, key)
    link_source(db, source_sha256, source_size, sha256, size)
    return True


def migrate_legacy(db, entries: list[dict]) -> tuple[int, int]:
    """One caller-owned transaction. Immutable legacy rows double as idempotent committed migration receipts."""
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
            "INSERT OR IGNORE INTO lora_descriptive_records VALUES (?, 'legacy', NULL, NULL, ?)", (key, encoded)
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
    return migrated, skipped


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
    identity_fields = [payload.get(key) for key in ("provider", "model_id", "version_id", "file_id")]
    key = (
        f"provider:{source_sha256}:{source_size}:"
        + hashlib.sha256(json.dumps(identity_fields, separators=(",", ":")).encode("utf-8")).hexdigest()
    )
    row = db.execute("SELECT payload FROM lora_descriptive_records WHERE record_id=?", (key,)).fetchone()
    if row:
        previous = provider(decode(row["payload"]))
        if previous.get("trigger_words") and not payload.get("trigger_words"):
            payload.pop("trigger_words_state", None)
        # Missing/empty observations never erase useful retained values. IDs scope the provider observation.
        previous.update(
            {
                k: v
                for k, v in payload.items()
                if v not in (None, "", [], {}) and (not fill_only or previous.get(k) in (None, "", [], {}))
            }
        )
        payload = previous
    payload.update(source_sha256=source_sha256, source_size=source_size)
    db.execute(
        "INSERT INTO lora_descriptive_records VALUES (?, 'provider', ?, ?, ?) "
        "ON CONFLICT(record_id) DO UPDATE SET payload=excluded.payload",
        (key, source_sha256, source_size, encode(payload)),
    )
    # A provider record is also locally readable by the raw source's exact content identity.
    link(db, source_sha256, source_size, key)
    outputs = db.execute(
        "SELECT converted_sha256,converted_size FROM lora_sources WHERE sha256=? AND size=?",
        (source_sha256, source_size),
    ).fetchall()
    for output in outputs:
        if identity(output["converted_sha256"], output["converted_size"]):
            link(db, output["converted_sha256"], output["converted_size"], key)


def link_source(db, source_sha256, source_size, output_sha256, output_size) -> None:
    for row in db.execute(
        "SELECT record_id FROM lora_descriptive_records WHERE source_sha256=? AND source_size=?",
        (source_sha256, source_size),
    ).fetchall():
        link(db, output_sha256, output_size, row["record_id"])


def select(db, sha256: str, size: int) -> dict:
    result = {"embedded_sources": [], "legacy_outputs": [], "providers": [], "saved_trigger_words": ""}
    row = db.execute("SELECT trigger_words FROM lora_records WHERE sha256=? AND size=?", (sha256, size)).fetchone()
    if row:
        result["saved_trigger_words"] = row["trigger_words"]
    if available(db):
        rows = db.execute(
            "SELECT r.* FROM lora_descriptive_links l JOIN lora_descriptive_records r USING(record_id) "
            "WHERE l.sha256=? AND l.size=? ORDER BY r.record_id",
            (sha256, size),
        ).fetchall()
        for row in rows:
            payload = decode(row["payload"])
            if row["kind"] == "provider":
                result["providers"].append(
                    provider(payload)
                    | {
                        "source_sha256": row["source_sha256"],
                        "source_size": row["source_size"],
                    }
                )
            elif row["kind"] in ("embedded", "legacy") and embedded(payload):
                result["embedded_sources" if row["kind"] == "embedded" else "legacy_outputs"].append(
                    {
                        "record_id": row["record_id"],
                        "source_sha256": row["source_sha256"],
                        "source_size": row["source_size"],
                        "metadata": embedded(payload),
                    }
                )
    # Existing provider provenance remains available before any new download. Never join by a display name.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='lora_sources'").fetchone():
        from dtflow.persistence.lora_sources import select_for_output

        for source in select_for_output(db, sha256, size):
            if (source.get("converted_sha256"), source.get("converted_size")) == (sha256, size):
                key = (source["sha256"], source.get("model_id"), source.get("version_id"), source.get("file_id"))
                if not any(
                    (p.get("source_sha256"), p.get("model_id"), p.get("version_id"), p.get("file_id")) == key
                    for p in result["providers"]
                ):
                    result["providers"].append(
                        {
                            k: source[k]
                            for k in (
                                "provider",
                                "model_id",
                                "version_id",
                                "file_id",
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
                        }
                        | {"source_sha256": source["sha256"], "source_size": source["size"]}
                    )
    return result
