"""Additive descriptive tables in assets.sqlite3. Caller owns the transaction and schema lifecycle."""

from __future__ import annotations

import hashlib
import json
import sqlite3

from dtflow.core.lora_metadata import embedded, encode, identity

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
        old = json.loads(row["payload"])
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
    return True


def migrate_legacy(db, entries: list[dict]) -> tuple[int, int]:
    """One caller-owned transaction. Immutable legacy rows double as idempotent committed migration receipts."""
    migrated = skipped = 0
    for entry in entries:
        if "source_metadata" not in entry:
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
            payload = json.loads(row["payload"])
            if row["kind"] == "provider":
                result["providers"].append(payload)
            else:
                result["embedded_sources" if row["kind"] == "embedded" else "legacy_outputs"].append(
                    {
                        "source_sha256": row["source_sha256"],
                        "source_size": row["source_size"],
                        "metadata": payload,
                    }
                )
    # Existing provider provenance remains available before any new download. Never join by a display name.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='lora_sources'").fetchone():
        from dtflow.persistence.lora_sources import select_all

        for source in select_all(db):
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
