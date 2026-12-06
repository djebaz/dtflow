"""Download a LoRA from a provider, convert it for Draw Things, and retain the result (#463, epic #327).

Qt-free. Desktop acquisition registers every verified download, retaining unsupported families without conversion.
The conversion-oriented CLI helper still refuses unsupported families before fetching bytes. Supported sources use
the existing Prepare converter path, keep provenance, and permanently delete the downloaded ``.safetensors`` only
after the converted ``.ckpt`` is retained and verified. It never uploads to DT+ and never starts generation; Prepare
stays an explicit user action on the converted file.

A file the converter refuses (LoKr, LoHa, a mislabeled upload and the like) is kept as "downloaded, not convertible"
with the reason, so it can be inspected, retried or removed.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from dtflow.core.models import ValidationError
from dtflow.core.tasks import settle
from dtflow.diagnostics import event as diagnostic_event
from dtflow.persistence.asset_leases import AssetsBusyError, resource_lease
from dtflow.persistence.assets import AssetRegistry
from dtflow.persistence.store import PersistenceError
from dtflow.services import civitai
from dtflow.services.lora_convert import ConversionProgress
from dtflow.services.lora_convert.detect import inspect_source
from dtflow.services.lora_convert.errors import ConversionCancelled, ConversionError
from dtflow.services.lora_convert.registry import FamilySpec, family_for_label
from dtflow.services.lora_convert_prepare import PreparedConversion, convert_for_prepare
from dtflow.services.lora_naming import (
    LoraPrepareMetadata,
    NamingRequest,
    allocate_batch_names,
    occupied_from_snapshot,
    suggest_short_name,
)
from dtflow.services.lora_sources import (
    civitai_record,
    finish_conversion,
    mark_downloaded,
    mark_not_convertible,
    register_source,
)
from dtflow.services.lora_store import LoraStore

log = logging.getLogger(__name__)

State = Literal["converted", "not_convertible", "downloaded"]
FORMAT = "F16"  # the converter's only output for a .safetensors source; the user can change the name in Prepare


@dataclass(frozen=True, slots=True)
class AcquiredLora:
    """Acquisition outcome: converted checkpoint, refused conversion, or successful raw download only."""

    state: State
    version: civitai.CivitaiVersion
    family: FamilySpec | None
    downloaded: civitai.DownloadedFile
    reason: str | None = None  # why the converter refused, for "downloaded, not convertible"
    prepared: PreparedConversion | None = None
    source_deleted: bool = False
    detector_note: str | None = None  # set when the header detector disagrees with the Civitai label
    trigger_words: str = ""
    warnings: tuple[str, ...] = ()  # non-fatal follow-ups, such as trigger words that could not be saved


def default_trigger_words(version: civitai.CivitaiVersion) -> str:
    return ", ".join(version.trained_words)


def _detector_note(path: Path, family: FamilySpec) -> str | None:
    """A cross-check only; the converter's own tensor matching stays the safety net."""
    try:
        detection = inspect_source(path).detection
    except (ConversionError, OSError, ValueError):
        return None
    if detection.outcome == "detected" and detection.family != family.key:
        from dtflow.services.lora_convert.registry import lookup

        return (
            f"The file's structure looks like {lookup(detection.family).label}, but Civitai lists "
            f"{family.label}. {detection.reason}".strip()
        )
    if detection.outcome == "ambiguous":
        return f"The file's structure does not settle the family ({detection.reason})".strip()
    return None


async def _metadata(state: Path, version: civitai.CivitaiVersion, family: FamilySpec, display_name: str):
    """Default managed name from the existing filename helper and batch naming, F16."""
    filename = civitai.meaningful_display_filename(display_name)
    suggestion = suggest_short_name(filename or "")
    variant = None
    if not suggestion.name:
        suggestion = suggest_short_name(f"{version.model_name}.safetensors")
        variant = suggest_short_name(f"{version.model_name} {version.version_name}.safetensors")
        if not suggestion.name:
            suggestion = variant
    short = suggestion.name or f"Civitai{version.version_id}"
    registry = AssetRegistry(state)
    await registry.open()
    try:
        occupied = occupied_from_snapshot(await registry.lora_name_snapshot())
    finally:
        await registry.aclose()
    # A model-name fallback can use the provider version to distinguish variants before adding a numeric suffix.
    if (
        variant is not None
        and variant.name
        and any(
            name.short_name.casefold() == short.casefold()
            and name.exact_architecture == family.exact_architecture
            and name.format_code == FORMAT
            for name in occupied
        )
    ):
        suggestion = variant
        short = variant.name
    allocation = allocate_batch_names(
        (NamingRequest(short, family.exact_architecture, FORMAT, alternatives=suggestion.alternatives),), occupied
    )[0]
    if not allocation.ready or not allocation.short_name:
        raise ConversionError("No safe managed name is available for this LoRA; nothing was converted.")
    return LoraPrepareMetadata(
        short_name=allocation.short_name,
        exact_architecture=family.exact_architecture,
        format_code=FORMAT,
        format_source="converter_default",
        trigger_words=default_trigger_words(version),
        declared_version=family.exact_architecture,
    )


async def _seed_triggers(state: Path, prepared: PreparedConversion, family: FamilySpec, words: str) -> bool:
    registry = AssetRegistry(state, writer=True, recover=False)
    await registry.open()
    try:
        retained = prepared.retained
        return await registry.seed_lora_triggers(retained.sha256, retained.size, family.exact_architecture, words)
    finally:
        await registry.aclose()


async def convert_downloaded(
    state: Path,
    version: civitai.CivitaiVersion,
    downloaded: civitai.DownloadedFile,
    *,
    progress: Callable[[ConversionProgress], None] | None = None,
    cancel: threading.Event | None = None,
) -> AcquiredLora:
    """Register verified source bytes, then convert only when the exact provider label has a converter binding."""
    civitai.validate_download(version)
    family = family_for_label(version.provider, version.base_model)
    words = default_trigger_words(version)
    # The row exists before conversion, so a kept source always has a durable record.
    provider_metadata_retained = await register_source(
        state,
        civitai_record(
            version,
            downloaded,
            datetime.now(UTC).isoformat(),
            family=family.key if family else None,
            family_evidence=(
                f"{version.provider} base model label {version.base_model!r} in families.json" if family else ""
            ),
        ),
        download_only=family is None,
    )

    if family is None:
        return AcquiredLora(
            "downloaded",
            version,
            None,
            downloaded,
            "Conversion unsupported",
            trigger_words=words,
        )
    await mark_downloaded(state, downloaded.sha256)
    if cancel is not None and cancel.is_set():
        raise ConversionCancelled("Conversion cancelled; downloaded file kept.")
    note = await asyncio.to_thread(_detector_note, downloaded.path, family)

    async def kept(reason: str, *, refused: bool) -> AcquiredLora:
        await mark_not_convertible(state, downloaded.sha256, reason, refused=refused)
        diagnostic_event(
            log,
            "lora_download.not_convertible",
            level=logging.WARNING,
            data={"version_id": version.version_id, "family": family.key},
        )
        return AcquiredLora(
            "not_convertible",
            version,
            family,
            downloaded,
            reason,
            None,
            False,
            note,
            words,
        )

    try:
        metadata = await _metadata(state, version, family, downloaded.display_name)
        prepared = await convert_for_prepare(
            state,
            downloaded.path,
            family.key,
            metadata.identifier,
            progress=progress,
            cancel=cancel,
            allow_experimental=family.experimental,  # owner decision: SDXL passes the consent automatically
            metadata=metadata,
        )
    except ConversionCancelled:
        raise
    except ConversionError as exc:
        return await kept(exc.user_message, refused=True)
    except (ValidationError, OSError) as exc:
        return await kept(str(exc) or "The converted LoRA could not be retained.", refused=False)

    retained = prepared.retained
    warnings: list[str] = []
    try:
        # Removal and rename share this lease. Keep the verified checkpoint in place until source cleanup finishes.
        async with resource_lease(state, f"content:{retained.sha256}:{retained.size}"):
            await settle(asyncio.to_thread(LoraStore(state).verify, retained))
            # Optional metadata failure preserves the source, not a misleading "not converted" lifecycle state.
            deleted = await settle(
                finish_conversion(
                    state,
                    downloaded.sha256,
                    retained.sha256,
                    retained.path,
                    keep_source=not (prepared.source_metadata_retained and provider_metadata_retained),
                )
            )
    except (AssetsBusyError, ValidationError, OSError) as exc:
        deleted = False
        warnings.append(f"The downloaded .safetensors was kept: {exc}")
    if words:
        try:
            await _seed_triggers(state, prepared, family, words)
        except (PersistenceError, ValidationError, OSError) as exc:
            warnings.append(f"The trigger words could not be saved for Prepare ({type(exc).__name__}).")
    diagnostic_event(
        log,
        "lora_download.converted",
        data={"version_id": version.version_id, "family": family.key, "source_deleted": deleted},
    )
    return AcquiredLora("converted", version, family, downloaded, None, prepared, deleted, note, words, tuple(warnings))


async def download_and_convert(
    state: Path,
    version: civitai.CivitaiVersion,
    token: str | None = None,
    *,
    manager: civitai.DownloadManager | None = None,
    on_download: Callable[[civitai.DownloadProgress], None] | None = None,
    on_convert: Callable[[ConversionProgress], None] | None = None,
    cancel: threading.Event | None = None,
) -> AcquiredLora:
    """The one Download action: refuse an unsupported family, download, verify, convert, retain."""
    # Keep the conversion-oriented CLI contract: unsupported families fail before any bytes.
    # Downloads uses convert_downloaded after the shared verified raw download instead.
    civitai.supported_family(version)
    if manager is not None:
        handle = manager.submit(version, token, on_download)
        downloaded = await asyncio.wrap_future(handle.future)
    else:
        downloaded = await asyncio.to_thread(
            civitai.download, version, state, token, on_progress=on_download, cancel=cancel
        )
    return await convert_downloaded(state, version, downloaded, progress=on_convert, cancel=cancel)
