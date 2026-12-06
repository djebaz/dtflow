"""Local descriptive metadata migration and retention. Never contacts a provider or changes LoRA bytes."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from dtflow.core.models import ValidationError
from dtflow.diagnostics import event as diagnostic_event
from dtflow.persistence.assets import AssetRegistry
from dtflow.persistence.store import PersistenceError
from dtflow.services.lora_store import LoraStore

log = logging.getLogger(__name__)
OPTIONAL_FAILURES = (OSError, ValueError, TypeError, RecursionError, ValidationError, PersistenceError)


async def migrate_descriptions_at_startup(state: Path) -> bool:
    """One startup attempt. Completed imports and storage upgrades bypass the migration writer."""
    started = time.monotonic()
    reader = AssetRegistry(state)
    registry = AssetRegistry(state, writer=True, recover=False)
    try:
        await reader.open()
        legacy_complete = await reader.lora_description_migration_complete()
        if legacy_complete and await reader.lora_description_storage_ready():
            return False
        entries = [] if legacy_complete else await asyncio.to_thread(LoraStore(state).descriptive_snapshot)
        await registry.open()
        migrated, skipped, repartitioned = await registry.migrate_lora_descriptions(entries)
        if migrated or skipped or repartitioned:
            diagnostic_event(
                log,
                "lora_metadata.migration_partial" if skipped else "lora_metadata.migration_committed",
                level=logging.WARNING if skipped else logging.INFO,
                data={
                    "migrated": migrated,
                    "skipped": skipped,
                    "repartitioned": repartitioned,
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                },
            )
        return bool(migrated or repartitioned)
    except OPTIONAL_FAILURES:
        diagnostic_event(
            log,
            "lora_metadata.migration_failed",
            level=logging.WARNING,
            data={"reason": "persistence_unavailable", "elapsed_ms": round((time.monotonic() - started) * 1000)},
        )
        return False
    finally:
        await reader.aclose()
        await registry.aclose()


async def retain_description(
    state: Path, sha256: str, size: int, source_sha256: str, source_size: int, metadata: dict | None
) -> bool:
    """Return whether source cleanup is safe; no user-facing result and no migration."""
    if metadata is None:
        return True
    registry = AssetRegistry(state, writer=True, recover=False)
    try:
        await registry.open()
        await registry.retain_lora_description(sha256, size, source_sha256, source_size, metadata)
        return True
    except OPTIONAL_FAILURES:
        diagnostic_event(
            log, "lora_metadata.retention_failed", level=logging.WARNING, data={"reason": "persistence_unavailable"}
        )
        return False
    finally:
        await registry.aclose()


async def descriptive_metadata(
    state: Path,
    sha256: str,
    size: int,
    *,
    include_examples: bool = False,
    include_descriptions: bool = True,
    include_tags: bool = True,
) -> dict:
    """One backend-neutral, read-only local lookup."""
    registry = AssetRegistry(state)
    try:
        await registry.open()
        return await registry.descriptive_lora_metadata(
            sha256,
            size,
            include_examples=include_examples,
            include_descriptions=include_descriptions,
            include_tags=include_tags,
        )
    finally:
        await registry.aclose()


async def inherit_descriptions(state: Path, output: tuple[str, int], parent: tuple[str, int]) -> None:
    """Keep the existing verified quantization's descriptive inheritance outside its operational result."""
    registry = AssetRegistry(state, writer=True, recover=False)
    try:
        await registry.open()
        await registry.inherit_lora_descriptions(output, parent)
    except OPTIONAL_FAILURES:
        diagnostic_event(
            log, "lora_metadata.link_failed", level=logging.WARNING, data={"reason": "persistence_unavailable"}
        )
    finally:
        await registry.aclose()
