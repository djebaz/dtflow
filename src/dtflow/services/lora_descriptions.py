"""Local descriptive metadata migration and retention. Never contacts a provider or changes LoRA bytes."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from dtflow.core.lora_metadata import identity
from dtflow.core.models import ValidationError
from dtflow.diagnostics import event as diagnostic_event
from dtflow.persistence.assets import AssetRegistry
from dtflow.persistence.store import PersistenceError
from dtflow.services.lora_store import LoraStore

log = logging.getLogger(__name__)
RETENTION_WARNING = "LoRA descriptive metadata could not be saved. Preparation can continue; keep the original source."
MIGRATION_WARNING = "Some legacy LoRA metadata could not be migrated. The original index was preserved."


async def migrate_descriptions(state: Path) -> str | None:
    """Copy a locked legacy snapshot, then commit SQLite separately; no index/SQLite lock inversion."""
    started = time.monotonic()
    registry = AssetRegistry(state, writer=True, recover=False)
    try:
        entries = await asyncio.to_thread(LoraStore(state).descriptive_snapshot)
        # No legacy data and no derivation associations: do not create an empty database during browsing.
        if not any("source_metadata" in e or e.get("quantized_from") for e in entries):
            return None
        await registry.open()
        migrated, skipped = await registry.migrate_lora_descriptions(entries)
        if migrated or skipped:
            diagnostic_event(
                log,
                "lora_metadata.migration_partial" if skipped else "lora_metadata.migration_committed",
                level=logging.WARNING if skipped else logging.INFO,
                data={
                    "migrated": migrated,
                    "skipped": skipped,
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                },
            )
        return MIGRATION_WARNING if skipped else None
    except (OSError, ValueError, TypeError, RecursionError, ValidationError, PersistenceError):
        diagnostic_event(
            log,
            "lora_metadata.migration_failed",
            level=logging.WARNING,
            data={"reason": "persistence_unavailable", "elapsed_ms": round((time.monotonic() - started) * 1000)},
        )
        return MIGRATION_WARNING
    finally:
        await registry.aclose()


async def retain_description(
    state: Path, sha256: str, size: int, source_sha256: str, source_size: int, metadata: dict | None
) -> str | None:
    warning = await migrate_descriptions(state)
    if metadata is None:
        return warning
    registry = AssetRegistry(state, writer=True, recover=False)
    try:
        await registry.open()
        await registry.retain_lora_description(sha256, size, source_sha256, source_size, metadata)
        return warning
    except (OSError, ValueError, TypeError, RecursionError, ValidationError, PersistenceError):
        diagnostic_event(
            log, "lora_metadata.retention_failed", level=logging.WARNING, data={"reason": "persistence_unavailable"}
        )
        return RETENTION_WARNING
    finally:
        await registry.aclose()


async def descriptive_metadata(state: Path, sha256: str, size: int) -> dict:
    """One backend-neutral lookup. Optional migration warning accompanies SQLite-only descriptive values."""
    warning = await migrate_descriptions(state)
    registry = AssetRegistry(state)
    try:
        await registry.open()
        result = await registry.descriptive_lora_metadata(sha256, size)
        result["warning"] = warning
        return result
    finally:
        await registry.aclose()


async def descriptive_entries(state: Path, entries: list[dict]) -> list[dict]:
    """Existing desktop projection, sourced only from SQLite after optional migration, never the JSON values."""
    warning = await migrate_descriptions(state)
    registry = AssetRegistry(state)
    try:
        await registry.open()
        contents = tuple((e["sha256"], e["size"]) for e in entries if identity(e.get("sha256"), e.get("size")))
        descriptions = await registry.descriptive_lora_metadata_many(contents)
    except (OSError, ValueError, TypeError, RecursionError, ValidationError, PersistenceError):
        diagnostic_event(
            log, "lora_metadata.read_failed", level=logging.WARNING, data={"reason": "persistence_unavailable"}
        )
        descriptions, warning = {}, MIGRATION_WARNING
    finally:
        await registry.aclose()
    return [
        dict(e, descriptive_metadata=descriptions.get((e.get("sha256"), e.get("size"))), metadata_warning=warning)
        for e in entries
    ]
