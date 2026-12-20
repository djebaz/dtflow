"""Shared, Qt-independent generation session: the one path from a resolved request to a durable saved result.

The CLI and the desktop both call this module; neither re-implements it. Backend creation goes through the composition
root, and every operation is self-contained: it creates and opens its backend, takes the state directory's ownership
lock only while it needs durable state, and closes everything in order. Nothing holds the lock between operations, so a
CLI run next to an open desktop either succeeds between operations or fails with ``StateBusyError`` (nothing is
dispatched) instead of the desktop blocking it for the window's lifetime.
"""

import asyncio
import threading
import hashlib
import logging
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from dtflow.composition import BackendSelection, create_backend, endpoint_label, image_endpoint_label
from dtflow.core.image_inputs import ImageInputSnapshot, PreparedImageInputs
from dtflow.core.image_operations import ImageOperationPermit, ImageOperationSupport, inspect_image_operation
from dtflow.core.model_profiles import exact_model_description_digest
from dtflow.core.models import (
    AssetContent,
    AssetReconciliation,
    BackendError,
    BackendEvent,
    CredentialProvider,
    Designation,
    EventSink,
    RemoteOutcome,
    InventorySnapshot,
    KeyHoldings,
    PreflightDiagnostic,
    PreparedAsset,
    ResolvedGenerationRequest,
    StorageListing,
    TimeoutPolicy,
    ValidationError,
)
from dtflow.core.output_layout import OutputLayout
from dtflow.core.retry_policy import (
    AUTO_RETRY_DELAY,
    auto_retry_limit,
    auto_retry_request,
    auto_retryable,
)
from dtflow.core.tasks import settle
from dtflow.diagnostics import event as diagnostic_event
from dtflow.logging_setup import dev_enabled
from dtflow.persistence.assets import AssetRegistry, AssetsBusyError, newest_per_name
from dtflow.persistence.gallery_snapshot import schedule_publish
from dtflow.persistence.inventory_cache import BUSY, load_inventory_with_reason, save_inventory
from dtflow.persistence.settings import load_dtplus_concurrency
from dtflow.persistence.queues import read_attempt_record
from dtflow.persistence.store import PersistenceError, SQLiteAttempts, StateBusyError
from dtflow.services.assets import AssetService, possible_missing_asset
from dtflow.services.credentials import EnvironmentCredentials, PinnedSavedCredentials, resolve_credentials
from dtflow.services.generation import GenerationService
from dtflow.services.image_inputs import load_committed_inputs, restore_image_inputs
from dtflow.services.lora_store import LoraStore
from dtflow.services.prepare_progress import PrepareEvent
from dtflow.services.lora_auto_naming import normalize_previous_retained
from dtflow.services.lora_naming import LoraPrepareMetadata, ManagedName, name_family, occupied_from_snapshot
from dtflow.services.image_preparation import prepare_image_files, validate_prepared_inputs
from dtflow.services.preflight import apply_trigger_prefixes
from dtflow.services.storage_probe import probe_content
from dtflow.services.timeline import GenerationTimeline

log = logging.getLogger(__name__)


def image_operation_status(
    selection: BackendSelection,
    model_id: str,
    operation: str,
    *,
    image_permits: tuple[ImageOperationPermit, ...] = (),
) -> ImageOperationSupport:
    """Read-only capability line: no backend/client/state open, auth or dispatch.

    Reads bundled local description data only; schedule off Qt for cold imports.
    Caller supplies reviewed permits. Probe status does not grant consent, and
    inspection never verifies deployed checkpoint behavior or creates a permit.
    It does not check installation/availability: keep inventory filtering separate
    and display owner-confirmed evidence, never a general compatible verdict.
    """
    backend_id = {"local": "drawthings-grpc", "cloud": "drawthings-cloud"}.get(selection.name)
    if backend_id is None:
        return ImageOperationSupport("unsupported", "Image editing requires a real selected backend.")
    try:
        endpoint = image_endpoint_label(selection)
    except ValidationError:
        return ImageOperationSupport("missing_endpoint", "Select a valid generation endpoint first.")
    return inspect_image_operation(
        backend_id,
        endpoint,
        model_id,
        operation,
        image_permits,
        exact_description_sha256=exact_model_description_digest(model_id),
    )


def owner_probe_permit(
    selection: BackendSelection, model_id: str, operation: str, evidence_id: str
) -> ImageOperationPermit:
    """Exact-scope owner probe permit; the caller must still pass ``allow_image_probe=True`` after user consent."""
    cloud = selection.name == "cloud"
    digest = exact_model_description_digest(model_id) if cloud else None  # None: nothing is sent for the file
    return ImageOperationPermit(
        backend_id="drawthings-cloud" if cloud else "drawthings-grpc",
        endpoint=image_endpoint_label(selection),
        model_id=model_id,
        operation=operation,
        evidence_id=evidence_id,
        status="owner_probe",
        model_description_sha256=digest,
    )


def image_edit_capability(selection: BackendSelection, model_id: str) -> ImageOperationSupport:
    """Read-only capability line for the editor: no client, credential, state or dispatch."""
    try:
        permit = owner_probe_permit(selection, model_id, "inpaint", "capability-check")
    except ValidationError as exc:
        return ImageOperationSupport("unsupported", str(exc))
    support = image_operation_status(selection, model_id, "inpaint", image_permits=(permit,))
    if support.status == "owner_probe":
        reason = "Unverified checkpoint. Edit image sends the source and mask to the backend; cloud may use credits."
        if selection.name == "cloud" and permit.model_description_sha256 is None:
            reason += " No published model description exists for this file; the cloud may return no image."
        return ImageOperationSupport(support.status, reason, support.evidence_id)
    return support


ASSET_NOTE = (
    "Local registry view of what this machine measured and a server once acknowledged; not remote account "
    "inventory. Reuse is re-validated by a fresh metadata check."
)


@dataclass(frozen=True, slots=True)
class GenerationOutcome:
    """Immutable result of one saved generation; ``final_image`` is the first FINAL artifact for display only."""

    attempt_id: str
    backend_id: str
    output_paths: tuple[str, ...]
    metadata_path: str
    warnings: tuple[str, ...]
    diagnostics: tuple[PreflightDiagnostic, ...]
    request: ResolvedGenerationRequest  # the effective request actually dispatched (after any trigger prefixes)
    fake: bool = False
    final_image: bytes | None = None


@dataclass(frozen=True, slots=True)
class AttemptEvidence:
    """What the durable store recorded for an attempt; the only authority for wording after a local stop."""

    attempt_id: str
    state: str
    submission_stage: str
    remote_outcome: str
    artifacts: tuple[str, ...] = ()
    failure_code: str | None = None


def selection_for(
    name: str,
    endpoint: str | None,
    state: Path,
    *,
    scenario: str = "success",
    delay: float = 0.0,
    previews: bool = False,
) -> BackendSelection:
    """The explicit backend selection, with the Connection page DT+ concurrency default applied for cloud.

    ``scenario``, ``delay`` and ``previews`` configure the fake backend's simulation and mean nothing elsewhere.
    """
    return BackendSelection(
        name, endpoint, load_dtplus_concurrency(state) if name == "cloud" else 4, scenario, delay, previews
    )


def asset_validator(backend, state: Path | None = None) -> AssetService | None:
    """Dispatch-time validation (and restoration from retained copies when ``state`` is given) for cloud backends."""
    return AssetService(backend, state=state) if hasattr(backend, "negotiate_asset") else None


async def load_prepared(
    state: Path, backend_name: str, asset_ids: list[str] | tuple[str, ...]
) -> tuple[PreparedAsset, ...]:
    """Confirmed local receipts by id, from the local registry only (never uploads)."""
    if not asset_ids:
        return ()
    if backend_name != "cloud":
        raise ValidationError("--asset applies to the cloud backend only.")
    registry = AssetRegistry(state)
    await registry.open()
    try:
        prepared = tuple([await registry.prepared(asset_id) for asset_id in asset_ids])
        return await registry.resolve_prepared(prepared)
    finally:
        await registry.aclose()


async def bind_prepared(
    state: Path, backend_name: str, request: ResolvedGenerationRequest, asset_ids: list[str] | tuple[str, ...] | None
) -> ResolvedGenerationRequest:
    """Bind exact selected LoRA names to local content metadata and existing receipts, without uploads."""
    if not asset_ids:
        return request
    if backend_name != "cloud":
        raise ValidationError("--asset applies to the cloud backend only.")
    selected = {item.identifier for item in request.loras}
    registry = AssetRegistry(state)
    await registry.open()
    try:
        choices = await registry.choices(include_missing=True)
        prepared = []
        for asset_id in asset_ids:
            try:
                item = await registry.prepared(asset_id)
            except ValidationError:
                # A still-bound receipt may have become missing since selection. Its acknowledged history can
                # enter the ordinary fresh check/restore path, but never admits unknown or interrupted-only work.
                item = next(
                    (choice for choice in choices if choice.receipt_id == asset_id and choice.identifier in selected),
                    None,
                )
                if item is None:
                    raise
            prepared.append(item)
        # A receipt ID identifies content; keep the logical name that was selected.
        ids = {item.receipt_id for item in prepared}
        named = {
            (item.receipt_id, item.identifier): item
            for item in choices
            if item.receipt_id in ids and item.identifier in selected
        }
        resolved = tuple(
            named[(item.receipt_id, identifier)]
            for item in prepared
            for identifier in (lora.identifier for lora in request.loras)
            if (item.receipt_id, identifier) in named
        )
        prepared = await registry.resolve_prepared(tuple(dict.fromkeys(resolved)) or prepared)
    finally:
        await registry.aclose()
    for item in prepared:
        if item.identifier not in selected:
            raise ValidationError(f"--asset {item.receipt_id[:8]} needs a matching --lora {item.identifier}:WEIGHT.")
    evidence = (*request.resolution_evidence, ("prepared_assets", ",".join(item.receipt_id for item in prepared)))
    return replace(request, prepared_assets=prepared, resolution_evidence=evidence)


async def script_asset_choices(state: Path, backend_name: str) -> tuple[PreparedAsset, ...]:
    """Acknowledged receipt candidates for queues, scripts and workflows, independent of Generate's selection.

    Local reads only. Actual dispatch still validates each selected receipt against
    the active backend/account; historical missing receipts may be checked/restored but are not live holdings.

    One receipt per LoRA name, the one prepared on purpose last (else first seen last): a file converted again under the same
    name has a new hash, and the old receipt must never be bound for it, or the request names the old bytes (#361).
    """
    if backend_name != "cloud":
        return ()
    registry = AssetRegistry(state)
    await registry.open()
    try:
        choices = await registry.choices(include_missing=True)
        selected = newest_per_name(choices, await asyncio.to_thread(LoraStore(state).current_by_name))
        return await registry.resolve_prepared(selected)
    finally:
        await registry.aclose()


async def _timed(selection: BackendSelection, on_event: EventSink | None, body):
    """Run ``body(timeline)`` and record its timeline once, whatever the outcome."""
    timeline = GenerationTimeline(selection.name, on_event)
    try:
        outcome = await body(timeline)
    except BaseException as exc:
        timeline.finish(exc)
        raise
    timeline.finish(None)
    return outcome


@asynccontextmanager
async def open_session(
    selection: BackendSelection,
    state: Path,
    *,
    output: Path | None = None,
    timeouts: TimeoutPolicy | None = None,
    saved: CredentialProvider | None = None,
    durable: bool = True,
    image_permits: tuple[ImageOperationPermit, ...] = (),
    allow_image_probe: bool = False,
    timeline: GenerationTimeline | None = None,
    pose_inputs: bool = False,
) -> AsyncIterator[GenerationService]:
    """Create, open and (always) close the selected backend and, when ``durable``, the state store.

    The backend is built before any state is touched, so invalid selections never open or lock state. ``durable=False``
    skips the store (and its ownership lock) for read-only operations such as inventory refresh; such a service cannot
    generate.
    """
    policy = timeouts or TimeoutPolicy()
    if type(allow_image_probe) is not bool or not isinstance(image_permits, tuple):
        raise ValidationError("Image permits require an immutable tuple and explicit boolean probe policy.")
    if (image_permits or allow_image_probe or pose_inputs) and not durable:
        raise ValidationError("Image generation requires durable state ownership.")
    image_options = {}
    if image_permits or allow_image_probe:
        # The adapter calls this synchronous loader on its worker, never on Qt
        # or the orchestration loop, after the attempt snapshot is committed.
        image_options = {
            "image_permits": image_permits,
            "image_inputs_loader": lambda snapshot: load_committed_inputs(state, snapshot),
            "allow_image_probe": allow_image_probe,
        }
    if pose_inputs:
        if selection.name != "cloud":
            raise ValidationError("Pose experiments require explicit DT+ Cloud selection.")
        image_options["image_inputs_loader"] = lambda snapshot: load_committed_inputs(state, snapshot)
    backend = create_backend(selection, timeouts=policy, saved=saved, **image_options)
    if timeline is not None:
        timeline.mark("backend_created")
    store = SQLiteAttempts(state) if durable else None
    try:
        if store is not None:
            await store.open()
        if timeline is not None:
            timeline.mark("store_opened")
        async with asyncio.timeout(policy.connect):
            await backend.open()
        if timeline is not None:
            timeline.mark("backend_opened")
        yield GenerationService(
            backend,
            store,
            output or state / "outputs",
            timeouts=policy,
            assets=asset_validator(backend, state),
            input_state=state if image_permits or pose_inputs else None,
        )
    finally:
        try:
            async with asyncio.timeout(policy.cleanup):
                await backend.aclose()
        finally:
            if store is not None:
                await store.aclose()
                schedule_publish(state)


async def run_generation(
    service: GenerationService,
    request: ResolvedGenerationRequest,
    *,
    prefix: bool = False,
    on_event: EventSink | None = None,
    prepared_inputs: PreparedImageInputs | None = None,
    attempt_id: str | None = None,
    layout: OutputLayout | None = None,
    timeline: GenerationTimeline | None = None,
    inputs_validated: bool = False,
) -> GenerationOutcome:
    """Refresh inventory, optionally apply trigger prefixes, run LoRA preflight, generate and save.

    A failure that ``auto_retryable`` accepts gets the one automatic retry (#241): after ``AUTO_RETRY_DELAY`` the
    same request (same settings and seed) is sent again under a new request identity, announced to ``on_event`` as a
    ``preparing``/``retrying`` event carrying that identity. A caller that names ``attempt_id`` links its attempts
    itself (Scripts, Workflows) and applies the same rule there, so no retry happens here for it."""
    if request.operation not in service.backend.capabilities.operations:
        raise ValidationError("This backend does not offer the requested operation; inventory/auth was not requested.")
    if request.operation != "txt2img":
        gate = getattr(service.backend, "validate_image_operation", None)
        if not callable(gate) or prepared_inputs is None or service.input_state is None:
            raise ValidationError("Image generation requires a scoped permit and prepared managed inputs.")
        gate(request)
        if (
            ImageInputSnapshot.from_prepared(
                request.image_inputs.attempt_id, prepared_inputs, preserve_outside=request.image_inputs.preserve_outside
            )
            != request.image_inputs
        ):
            raise ValidationError("Prepared image inputs do not match the requested snapshot.")
    elif prepared_inputs is not None and request.pose_control is None:
        raise ValidationError("Text-to-image cannot include prepared image inputs.")
    if request.pose_control is not None:
        if service.backend.capabilities.backend_id != "drawthings-cloud" or service.input_state is None:
            raise ValidationError("Pose requires an explicitly configured durable cloud session.")
        if (
            prepared_inputs is None
            or ImageInputSnapshot.from_prepared(
                request.image_inputs.attempt_id, prepared_inputs, preserve_outside=False
            )
            != request.image_inputs
        ):
            raise ValidationError("Pose input evidence does not match the prepared map.")
    # Real adapters accept only inventory-listed models, so the generation path refreshes inventory first.
    snapshot = await service.get_inventory(refresh=True)
    if request.pose_control is not None and not any(
        entry.identifier == request.pose_control.checkpoint and entry.availability == "listed_in_server_inventory"
        for entry in snapshot.entries
    ):
        raise ValidationError(
            "DT+ does not list the selected Union control in its server inventory. No generation or upload was submitted. "
            "Catalogue/import support is not cloud availability; no backend substitution is permitted."
        )
    if timeline is not None:
        timeline.mark("inventory_refreshed")
    if prefix:
        request = apply_trigger_prefixes(request, snapshot)
    diagnostics = await service.preflight(request) if request.loras else ()
    if timeline is not None:
        timeline.mark("preflight_done")
    options = {"prepared_inputs": prepared_inputs} if prepared_inputs is not None else {}
    if attempt_id is not None:
        options["attempt_id"] = attempt_id
    if layout is not None:
        options["layout"] = layout
    if inputs_validated and prepared_inputs is not None:
        options["inputs_validated"] = True  # the caller ran the pixel validation; the attempt snapshot skips it
    retries = 0
    while True:
        try:
            result = await service.generate(request, on_event=on_event, **options)
            break
        except BackendError as exc:
            failure = exc.failure
            repaired = False
            assets = getattr(service, "assets", None)
            if (
                attempt_id is None
                and assets is not None
                and request.prepared_assets
                and possible_missing_asset(failure)
                and callable(getattr(assets, "recover_missing", None))
            ):
                repaired = await assets.recover_missing(request.prepared_assets, failure=failure)
            # Named child attempts (Workflows/Scripts) own their own retry accounting.
            # A rejected/possibly submitted generation is never silently replayed.
            safe_repair_retry = repaired and failure.remote_outcome == RemoteOutcome.NOT_STARTED
            if (
                attempt_id is not None
                or retries >= auto_retry_limit(request, failure)
                or (not safe_repair_retry and not auto_retryable(failure))
            ):
                raise
        retries += 1
        request = auto_retry_request(request)
        diagnostic_event(
            log,
            "generation.auto_retry",
            level=logging.WARNING,
            data={"code": failure.code, "category": failure.category, "outcome": failure.remote_outcome},
        )
        _preparation_event(on_event, request, "retrying")
        await asyncio.sleep(AUTO_RETRY_DELAY)
    return outcome_of(result, service.backend.capabilities.backend_id, request, diagnostics)


def outcome_of(result, backend_id: str, request: ResolvedGenerationRequest, diagnostics=()) -> GenerationOutcome:
    """The saved result of one generation as Generate shows it; the queue path (#558) builds the same value."""
    final = next((x.encoded for x in result.backend_result.artifacts if x.designation == Designation.FINAL), None)
    if result.display_image is not None:
        final = result.display_image
    return GenerationOutcome(
        result.attempt_id,
        backend_id,
        result.output_paths,
        result.metadata_path,
        result.backend_result.warnings,
        diagnostics,
        result.request or request,
        fake=backend_id == "fake",
        final_image=final,
    )


def image_operation_request(
    request: ResolvedGenerationRequest,
    prepared_inputs: PreparedImageInputs,
    permit: ImageOperationPermit,
    *,
    strength: float,
    preserve_outside: bool,
) -> ResolvedGenerationRequest:
    """The image-operation request built from a txt2img settings base and prepared inputs, with a fresh identity.

    The operation follows the inputs (a mask makes it ``inpaint``); the snapshot names a placeholder attempt that the
    generation service replaces with the real one. The caller has already checked the permit's scope."""
    operation = "inpaint" if prepared_inputs.mask is not None else "img2img"
    snapshot = ImageInputSnapshot.from_prepared(uuid4().hex, prepared_inputs, preserve_outside=preserve_outside)
    return replace(
        request,
        request_id=uuid4().hex,
        operation=operation,
        strength=strength,
        image_inputs=snapshot,
        resolution_evidence=(
            *request.resolution_evidence,
            ("image_permit_evidence", permit.evidence_id),
            ("image_permit_status", permit.status),
        ),
    )


def _preparation_event(on_event, request, stage):
    """Report a local preparation milestone before backend events start."""
    if on_event is not None:
        on_event(BackendEvent(request.request_id, 0, "preparing", datetime.now(UTC).isoformat(), stage=stage))


async def generate_once(
    selection: BackendSelection,
    state: Path,
    request: ResolvedGenerationRequest,
    *,
    prefix: bool = False,
    output: Path | None = None,
    timeouts: TimeoutPolicy | None = None,
    saved: CredentialProvider | None = None,
    on_event: EventSink | None = None,
    asset_ids: tuple[str, ...] = (),
    allow_video_probe: bool = False,
) -> GenerationOutcome:
    """One self-contained generation: the desktop's entry point (the CLI composes the same two functions).

    ``asset_ids`` binds confirmed local receipts (cloud only, never uploads) before any backend or state is opened.
    """
    if request.operation != "txt2img":
        raise ValidationError(
            "Use the explicit permit-scoped image-generation entry; generic dispatch is txt2img-only."
        )
    video_permits = video_start_permits(selection, (request,), allow_probe=allow_video_probe)

    async def run(timeline: GenerationTimeline) -> GenerationOutcome:
        sink = timeline.sink
        _preparation_event(sink, request, "binding_assets")
        bound = await bind_prepared(state, selection.name, request, asset_ids)
        _preparation_event(sink, bound, "opening_session")
        async with open_session(
            selection,
            state,
            output=output,
            timeouts=timeouts,
            saved=saved,
            timeline=timeline,
            image_permits=video_permits,
            allow_image_probe=allow_video_probe,
        ) as service:
            _preparation_event(sink, bound, "session_ready")
            return await run_generation(service, bound, prefix=prefix, on_event=sink, timeline=timeline)

    return await _timed(selection, on_event, run)


def video_start_permits(
    selection: BackendSelection, requests, *, allow_probe: bool = False
) -> tuple[ImageOperationPermit, ...]:
    """Prepare exact permits for verified checkpoints and individually confirmed probes."""
    from dtflow.core.video import (
        CATALOGUE_START_IMAGE_MODELS,
        INVENTORY_START_IMAGE_MODELS,
        START_IMAGE_EVIDENCE,
        START_IMAGE_PROBES,
    )

    models = {request.model_id for request in requests if request.num_frames is not None and request.start_image}
    if models and selection.name != "cloud":
        raise ValidationError("Start-image video requires DT+ Cloud.")
    permits = []
    for model in sorted(models):
        if model in INVENTORY_START_IMAGE_MODELS:
            continue  # the selected DT+ endpoint must list the exact LTX checkpoint at submission
        if model in CATALOGUE_START_IMAGE_MODELS:
            if exact_model_description_digest(model) is None:
                raise ValidationError("This video checkpoint requires its exact published catalogue description.")
            continue  # video-only catalogue admission, checked again at the DT+ wire boundary
        if model in START_IMAGE_PROBES:
            if not allow_probe:
                raise ValidationError("This video checkpoint requires an individual confirmed probe in Generate.")
            permit = owner_probe_permit(selection, model, "img2img", START_IMAGE_PROBES[model])
            if permit.model_description_sha256 is None:
                raise ValidationError("This video probe requires the exact published checkpoint description.")
        elif model in START_IMAGE_EVIDENCE:
            permit = ImageOperationPermit(
                backend_id="drawthings-cloud",
                endpoint=image_endpoint_label(selection),
                model_id=model,
                operation="img2img",
                evidence_id=START_IMAGE_EVIDENCE[model],
                status="owner_verified",
                model_description_sha256=None,
            )
        else:
            raise ValidationError("Start-image video requires an owner-verified exact DT+ checkpoint.")
        permits.append(permit)
    return tuple(permits)


def pose_request(
    request: ResolvedGenerationRequest, control, prepared: PreparedImageInputs, evidence: tuple
) -> ResolvedGenerationRequest:
    """The txt2img request plus one pose control and its prepared map (schema 3), under a fresh input identity.

    Shared by the CLI and the desktop. The caller has checked the checkpoint family; nothing is submitted here."""
    if request.operation != "txt2img":
        raise ValidationError("Pose guidance applies to text-to-image requests only.")
    return replace(
        request,
        schema_version=3,
        pose_control=replace(control, evidence=evidence),
        image_inputs=ImageInputSnapshot.from_prepared(uuid4().hex, prepared, preserve_outside=False),
    )


def _require_pose_family(state: Path, model_id: str, *, control_checkpoint: str | None = None) -> None:
    """Require the control's model family and a text-to-image checkpoint when classified."""
    from dtflow.core.pose import POSE_FAMILY_LABEL, control_family, supports_pose
    from dtflow.services.catalogue import Catalogue

    entry = Catalogue(state).checkpoint(model_id, include_unavailable=True)
    families = (control_family(control_checkpoint),) if control_checkpoint is not None else None
    if (entry is not None and "t2i" not in entry.modes) or not supports_pose(
        model_id, entry.base_model if entry else None, families=families
    ):
        label = families[0] if families else POSE_FAMILY_LABEL
        raise ValidationError(f"Controlnet requires a compatible {label} text-to-image checkpoint.")


async def generate_pose_once(
    selection: BackendSelection,
    state: Path,
    request: ResolvedGenerationRequest,
    prepared_inputs: PreparedImageInputs,
    *,
    prefix: bool = False,
    output: Path | None = None,
    timeouts: TimeoutPolicy | None = None,
    saved: CredentialProvider | None = None,
    on_event: EventSink | None = None,
    asset_ids: tuple[str, ...] = (),
    inputs_validated: bool = False,
) -> GenerationOutcome:
    """One explicit DT+ pose submission (a request built with ``pose_request``): the map leaves the machine and may
    consume credits. No provider fallback; the input snapshot is the one the request records."""
    if request.pose_control is None or request.image_inputs is None:
        raise ValidationError("Pose generation requires a pose request with its prepared map.")
    if selection.name != "cloud":
        raise ValidationError("Pose experiments require explicit DT+ Cloud selection.")
    await settle(
        asyncio.to_thread(
            _require_pose_family, state, request.model_id, control_checkpoint=request.pose_control.checkpoint
        )
    )

    async def run(timeline: GenerationTimeline) -> GenerationOutcome:
        sink = timeline.sink
        _preparation_event(sink, request, "binding_assets")
        bound = await bind_prepared(state, selection.name, request, asset_ids)
        _preparation_event(sink, bound, "opening_session")
        async with open_session(
            selection, state, output=output, timeouts=timeouts, saved=saved, timeline=timeline, pose_inputs=True
        ) as service:
            _preparation_event(sink, bound, "session_ready")
            return await run_generation(
                service,
                bound,
                prefix=prefix,
                on_event=sink,
                prepared_inputs=prepared_inputs,
                timeline=timeline,
                inputs_validated=inputs_validated,
            )

    return await _timed(selection, on_event, run)


async def retry_pose_once(
    selection: BackendSelection,
    state: Path,
    request: ResolvedGenerationRequest,
    **options,
) -> GenerationOutcome:
    """Explicit NEW submission from a recorded pose request: the retained map is read back, never rebuilt, and the
    request gets a new identity with the same settings and seed. Not remote recovery; may consume credits."""
    if request.pose_control is None or request.image_inputs is None:
        raise ValidationError("Retry requires saved pose control settings.")
    prepared = await settle(asyncio.to_thread(restore_image_inputs, state, request.image_inputs))
    return await generate_pose_once(
        selection, state, replace(request, request_id=uuid4().hex), prepared, inputs_validated=True, **options
    )


async def generate_image_once(
    selection: BackendSelection,
    state: Path,
    request: ResolvedGenerationRequest,
    prepared_inputs: PreparedImageInputs,
    *,
    permit: ImageOperationPermit,
    strength: float = 0.75,
    preserve_outside: bool = True,
    allow_image_probe: bool = False,
    prefix: bool = False,
    output: Path | None = None,
    timeouts: TimeoutPolicy | None = None,
    saved: CredentialProvider | None = None,
    on_event: EventSink | None = None,
    asset_ids: tuple[str, ...] = (),
) -> GenerationOutcome:
    """Explicit single-shot submission, never a preview or automatic acceptance run.

    Real generation may consume credits; cloud sends prepared source/mask off-machine.
    Supply an owner-reviewed exact permit, or explicitly authorize a probe for this
    invocation. No permits ship, no provider fallback or automatic retry is added.
    The base must be txt2img; each invocation gets fresh request/attempt identities.
    """
    if request.operation != "txt2img" or request.batch_size * request.batch_count != 1:
        raise ValidationError("Image generation requires a single-output txt2img settings base.")
    if not isinstance(prepared_inputs, PreparedImageInputs) or not isinstance(permit, ImageOperationPermit):
        raise ValidationError("Image generation requires immutable prepared inputs and an exact owner permit.")
    if type(preserve_outside) is not bool or type(allow_image_probe) is not bool:
        raise ValidationError("Preservation and owner-probe authorization must be explicit booleans.")
    operation = "inpaint" if prepared_inputs.mask is not None else "img2img"
    backend_id = {"local": "drawthings-grpc", "cloud": "drawthings-cloud"}.get(selection.name)
    if backend_id is None or (permit.backend_id, permit.model_id, permit.operation) != (
        backend_id,
        request.model_id,
        operation,
    ):
        raise ValidationError("Owner permit does not match the selected backend/checkpoint/operation.")
    permit.validate_scope(
        backend_id, image_endpoint_label(selection), request.model_id, operation, allow_probe=allow_image_probe
    )
    request = image_operation_request(
        request, prepared_inputs, permit, strength=strength, preserve_outside=preserve_outside
    )

    async def run(timeline: GenerationTimeline) -> GenerationOutcome:
        sink = timeline.sink
        _preparation_event(sink, request, "validating_image_inputs")
        await settle(asyncio.to_thread(validate_prepared_inputs, prepared_inputs))
        _preparation_event(sink, request, "binding_assets")
        bound = await bind_prepared(state, selection.name, request, asset_ids)
        _preparation_event(sink, bound, "opening_session")
        async with open_session(
            selection,
            state,
            output=output,
            timeouts=timeouts,
            saved=saved,
            image_permits=(permit,),
            allow_image_probe=allow_image_probe,
            timeline=timeline,
        ) as service:
            _preparation_event(sink, bound, "session_ready")
            return await run_generation(
                service,
                bound,
                prefix=prefix,
                on_event=sink,
                prepared_inputs=prepared_inputs,
                timeline=timeline,
                inputs_validated=True,  # validated above, before anything was bound or opened
            )

    return await _timed(selection, on_event, run)


async def generate_image_files_once(
    selection: BackendSelection,
    state: Path,
    request: ResolvedGenerationRequest,
    source: Path,
    *,
    permit: ImageOperationPermit,
    mask: Path | None = None,
    grow: int = 0,
    feather: float = 0.0,
    strength: float = 0.75,
    preserve_outside: bool = True,
    allow_image_probe: bool = False,
    prefix: bool = False,
    output: Path | None = None,
    timeouts: TimeoutPolicy | None = None,
    saved: CredentialProvider | None = None,
    on_event: EventSink | None = None,
    asset_ids: tuple[str, ...] = (),
) -> GenerationOutcome:
    """Explicit prepare-and-submit action; file decode/normalization runs on a worker.

    Files are read once into immutable snapshots; never reread during submission.
    Cancellation settles the preparation worker before returning, without dispatch.
    This function is not a safe preview entry: invoking it requests real generation.
    """
    prepared = await settle(
        asyncio.to_thread(
            prepare_image_files,
            source,
            request.width_px,
            request.height_px,
            mask=mask,
            grow=grow,
            feather=feather,
        )
    )
    return await generate_image_once(
        selection,
        state,
        request,
        prepared,
        permit=permit,
        strength=strength,
        preserve_outside=preserve_outside,
        allow_image_probe=allow_image_probe,
        prefix=prefix,
        output=output,
        timeouts=timeouts,
        saved=saved,
        on_event=on_event,
        asset_ids=asset_ids,
    )


class _NoSaved:
    async def get(self):
        return None


async def _cache_identity(
    selection: BackendSelection, saved: CredentialProvider | None
) -> tuple[str, str | None, tuple[str, str] | None] | None:
    """Cache kind, expected endpoint and credential for a selection, or ``None`` where nothing is cached."""
    if selection.name == "local":
        return "local", endpoint_label(selection), None
    if selection.name == "cloud":
        credential = await resolve_credentials(EnvironmentCredentials(), saved or _NoSaved())
        return "cloud", None, (credential.source, credential.secret)
    return None


async def cached_inventory(
    selection: BackendSelection,
    state: Path,
    *,
    saved: CredentialProvider | None = None,
    no_cache: bool = False,
) -> InventorySnapshot | None:
    """The disposable startup-prefill snapshot, or ``None`` on any miss; never used to gate a generation."""
    if no_cache:
        return None
    try:
        identity = await _cache_identity(selection, saved)
    except (BackendError, ValidationError):
        diagnostic_event(
            log,
            "inventory.cache_miss",
            level=logging.INFO,
            data={
                "backend": selection.name,
                "reason": "identity",
            },
        )
        return None
    if identity is None:
        return None
    kind, endpoint, credential = identity
    data = {"backend": kind}
    # Other startup cache work (image-removal reconcile, thumbnails, LoRA scans) can hold the shared cache lock longer
    # than one read waits: a busy lock is a false miss, so wait for it in the background, up to about 10 s in all.
    for attempt in range(20):
        snapshot, reason = await asyncio.to_thread(
            load_inventory_with_reason, state, kind, endpoint=endpoint, credential=credential
        )
        if reason != BUSY:
            break
        data["busy_attempts"] = attempt + 1
    if reason is not None and dev_enabled():
        data["reason"] = reason
    data["hit"] = snapshot is not None
    diagnostic_event(log, "inventory.cache_read", level=logging.INFO, data=data)
    return snapshot


class InventoryDisplayMemory:
    """Last successful observations for presentation only, never generation/preflight evidence.

    Keep at most one snapshot per provider. Revalidate endpoint/selected credentials before reuse; store only a
    process-salted identity digest, never the credential. Persistent fallback uses the existing cache contract.
    """

    def __init__(self):
        self._salt = secrets.token_bytes(32)
        self._snapshots: dict[str, tuple[tuple, InventorySnapshot]] = {}

    async def _scope(self, selection, saved):
        identity = await _cache_identity(selection, saved)
        return self._scope_from_identity(selection, identity)

    def _scope_from_identity(self, selection, identity):
        if identity is None:
            return (selection.name, None, None)
        kind, endpoint, credential = identity
        fingerprint = None
        if credential is not None:
            source, key = credential
            fingerprint = (source, hashlib.sha256(self._salt + key.encode()).digest())
        return (kind, endpoint, fingerprint)

    async def restore(
        self,
        selection: BackendSelection,
        state: Path,
        *,
        saved: CredentialProvider | None = None,
        no_cache: bool = False,
    ) -> tuple[InventorySnapshot, str] | None:
        try:
            scope = await self._scope(selection, saved)
        except (BackendError, ValidationError):
            self._snapshots.pop(selection.name, None)
            return None
        previous = self._snapshots.get(selection.name)
        if previous is not None and previous[0] == scope:
            return previous[1], "remembered"
        self._snapshots.pop(selection.name, None)
        snapshot = await cached_inventory(selection, state, saved=saved, no_cache=no_cache)
        try:
            still_matches = await self._scope(selection, saved) == scope
        except (BackendError, ValidationError):
            still_matches = False
        if not still_matches:
            return None
        # A live refresh can finish while the disk read is pending. Never overwrite that newer observation.
        previous = self._snapshots.get(selection.name)
        if previous is not None and previous[0] == scope:
            return previous[1], "remembered"
        if snapshot is None:
            return None
        self._snapshots[selection.name] = (scope, snapshot)
        return snapshot, "cached"

    async def refresh(
        self,
        selection: BackendSelection,
        state: Path,
        *,
        saved: CredentialProvider | None = None,
        no_cache: bool = False,
    ) -> InventorySnapshot:
        scope = await self._scope(selection, saved)
        snapshot = await refresh_inventory(selection, state, saved=saved, no_cache=True)
        identity = await _cache_identity(selection, saved)
        # Failed refreshes never reach this assignment; credential changes never bind old evidence to a new key.
        if self._scope_from_identity(selection, identity) != scope:
            raise ValidationError("Inventory identity changed while refreshing; refresh for the current selection.")
        self._snapshots[selection.name] = (scope, snapshot)
        if not no_cache and identity is not None:
            kind, _, credential = identity
            try:
                await asyncio.to_thread(save_inventory, state, kind, snapshot, credential=credential)
                if dev_enabled():
                    diagnostic_event(
                        log,
                        "inventory.cache_write",
                        level=logging.DEBUG,
                        data={"backend": kind, "entries": len(snapshot.entries)},
                    )
            except OSError as exc:
                diagnostic_event(
                    log,
                    "inventory.cache_not_written",
                    level=logging.WARNING,
                    data={
                        "backend": kind,
                        "reason": type(exc).__name__,
                    },
                )
        return snapshot


async def refresh_inventory(
    selection: BackendSelection,
    state: Path,
    *,
    timeouts: TimeoutPolicy | None = None,
    saved: CredentialProvider | None = None,
    no_cache: bool = False,
) -> InventorySnapshot:
    """Explicit inventory refresh; takes no state lock because it records nothing durable.

    A successful refresh also rewrites the disposable cache unless ``no_cache``; a failed refresh leaves it untouched.
    """
    async with open_session(selection, state, timeouts=timeouts, saved=saved, durable=False) as service:
        snapshot = await service.get_inventory(refresh=True)
    diagnostic_event(
        log,
        "inventory.refresh_ok",
        level=logging.INFO,
        data={
            "backend": selection.name,
            "entries": len(snapshot.entries),
            "metadata": dict(snapshot.diagnostics).get("model_metadata", "unknown"),
        },
    )
    if not no_cache:
        await remember_inventory(selection, state, snapshot, saved)
    return snapshot


async def remember_inventory(
    selection: BackendSelection, state: Path, snapshot: InventorySnapshot, saved: CredentialProvider | None = None
) -> None:
    """Best-effort write of the disposable cache; a failure is logged and never raised."""
    try:
        identity = await _cache_identity(selection, saved)
        if identity is None:
            return
        kind, _, credential = identity
        await asyncio.to_thread(save_inventory, state, kind, snapshot, credential=credential)
        diagnostic_event(
            log,
            "inventory.cache_write",
            level=logging.INFO,
            data={
                "backend": kind,
            },
        )
    except (BackendError, ValidationError, OSError) as exc:
        diagnostic_event(
            log,
            "inventory.cache_not_written",
            level=logging.WARNING,
            data={
                "backend": selection.name,
                "reason": type(exc).__name__,
            },
        )


async def read_attempt(state: Path, request_id: str) -> AttemptEvidence | None:
    """Recorded evidence for the attempt created for ``request_id`` (for example after a local stop), if any."""
    store = SQLiteAttempts(state)
    try:
        await store.open()
        record = next((r for r in await store.inspect() if r["request_id"] == request_id), None)
    except StateBusyError:
        # A dispatch owner (a Generate click's one-item queue, #558) still holds the state: read beside it.
        record = await asyncio.to_thread(read_attempt_record, Path(state), request_id)
    finally:
        await store.aclose()
    if record is None:
        return None
    failure = record["failure"] or {}
    return AttemptEvidence(
        record["attempt_id"],
        record["state"],
        record["submission_stage"],
        record["remote_outcome"],
        tuple(record["artifacts"]),
        failure.get("code"),
    )


async def check_loras(
    selection: BackendSelection,
    state: Path,
    request: ResolvedGenerationRequest,
    *,
    asset_ids: tuple[str, ...] = (),
    timeouts: TimeoutPolicy | None = None,
    saved: CredentialProvider | None = None,
) -> tuple[PreflightDiagnostic, ...]:
    """Explicit LoRA preflight against a freshly refreshed inventory; dispatches nothing and takes no state lock."""
    request = await bind_prepared(state, selection.name, request, asset_ids)
    async with open_session(selection, state, timeouts=timeouts, saved=saved, durable=False) as service:
        await service.get_inventory(refresh=True)
        return await service.preflight(request)


def asset_view(record: dict) -> dict:
    keys = (
        "asset_id", "kind", "identifier", "state", "evidence", "source", "sha256", "size", "backend_id", "origin",
        "remote_id", "created_at_utc", "confirmed_at_utc", "updated_at_utc", "family", "family_source",
        "detected_version", "detected_source", "declared_version", "architecture_conflict",
        "short_name", "managed_identifier", "format_code", "format_source",
    )  # fmt: skip
    view = {key: record.get(key) for key in keys}
    if not view["family"] and view["kind"] == "lora" and isinstance(view["identifier"], str):
        # Same naming fallback as dispatch receipts: the shortcode or one architecture word in the name, labelled as such.
        if family := name_family(view["identifier"]):
            view["family"], view["family_source"] = family, "shortcode"
    if "last_prepared_at_utc" in record:
        view["last_prepared_at_utc"] = record["last_prepared_at_utc"]
    if "operations" in record:
        view["operations"] = record["operations"]
    return view


@asynccontextmanager
async def open_assets(
    state: Path,
    *,
    saved: CredentialProvider | None = None,
    timeouts: TimeoutPolicy | None = None,
    read_only: bool = False,
) -> AsyncIterator[AssetService]:
    """Cloud asset service; mutations use short transactions, storage inspection is read-only."""
    policy = timeouts or TimeoutPolicy()
    backend = create_backend(BackendSelection("cloud"), timeouts=policy, saved=saved)
    registry = AssetRegistry(state, writer=not read_only)
    try:
        if not hasattr(backend, "negotiate_asset"):
            raise ValidationError("The selected backend cannot prepare cloud assets.")
        await registry.open()
        yield AssetService(backend, registry, state=state)
    finally:
        try:
            async with asyncio.timeout(policy.cleanup):
                await backend.aclose()
        finally:
            await registry.aclose()


async def prepare_asset(
    state: Path,
    file: Path,
    name: str | None = None,
    *,
    provenance: str,
    saved: CredentialProvider | None = None,
    metadata: LoraPrepareMetadata | None = None,
    progress: Callable[[PrepareEvent], None] | None = None,
    cancel: threading.Event | None = None,
) -> dict:
    """Explicitly Prepare using accepted naming metadata and a stable technical identifier.

    The editor supplies metadata only after authorization; the registry accepts
    its final managed identifier in the same transaction as the Prepare intent.
    """
    async with open_assets(state, saved=saved) as service:
        prepared = await service.prepare(
            file, name, provenance=provenance, metadata=metadata, progress=progress, cancel=cancel
        )
        record = await service.registry.get(prepared.receipt_id)
        # The historical content row can have another filename/key. Present this
        # exact successful preparation, rather than the first name to share its bytes.
        record.update(
            identifier=prepared.identifier,
            remote_id=prepared.remote_id,
            confirmed_at_utc=prepared.confirmed_at_utc,
            state="confirmed",
        )
        return record


async def accepted_managed_identifier(state: Path, sha256: str, size: int) -> str | None:
    """The managed filename this exact content already has in the local registry (no provider call)."""
    registry = AssetRegistry(state)
    await registry.open()
    try:
        saved = await registry.lora_metadata(sha256, size)
    finally:
        await registry.aclose()
    accepted = saved.get("managed_identifier") if saved else None
    return accepted if isinstance(accepted, str) else None


async def occupied_managed_lora_names(state: Path) -> tuple[ManagedName, ...]:
    """Read content-scoped accepted managed names once per batch, without provider calls.

    This is advisory preview data. An explicit Prepare always rechecks uniqueness
    under the existing registry writer's SQLite transaction.
    """
    registry = AssetRegistry(state)
    await registry.open()
    try:
        return occupied_from_snapshot(await registry.lora_name_snapshot())
    finally:
        await registry.aclose()


async def saved_lora_trigger_words(state: Path) -> dict[tuple[str, int], str]:
    """Trigger words the user already saved per content identity (Prepare must never replace them by a suggestion).

    An empty saved value counts as not set (it is also what every record holds before it is ever edited), so it is
    left out and the file's declared trigger can be offered again."""
    registry = AssetRegistry(state)
    await registry.open()
    try:
        return {
            (record["sha256"], record["size"]): record["trigger_words"]
            for record in await registry.lora_records()
            if isinstance(record.get("trigger_words"), str) and record["trigger_words"].strip()
        }
    finally:
        await registry.aclose()


async def reconcile_asset(
    state: Path, asset_id: str, *, identifier: str | None = None, saved: CredentialProvider | None = None
) -> tuple[dict, AssetReconciliation]:
    """Metadata-only check of the named LoRA under the selected DT+ key; never uploads."""
    async with open_assets(state, saved=saved) as service:
        return await service.reconcile(asset_id, identifier)


async def storage_listing(
    state: Path, content: AssetContent, *, saved: CredentialProvider | None = None, protect: tuple[str, ...] = ()
) -> StorageListing:
    """Explicit read of the selected DT+ key's stored files (one metadata request; nothing is uploaded or changed)."""
    async with open_assets(state, saved=saved, read_only=True) as service:
        return await service.storage_listing(content, protect=protect)


async def observe_key(
    state: Path, content: AssetContent, *, saved: CredentialProvider | None = None
) -> tuple[StorageListing, KeyHoldings]:
    """One read of the selected key: its stored list and the comparison with this computer's receipts.

    A single backend resolves the key once, so the list and the receipts always belong to the same key, and the
    result carries that key's opaque identity (``KeyHoldings.owner``). The read is read-only. Receipts the complete
    list lacks are then marked stale for that same identity in a scoped write (no startup recovery of other
    operations); a busy or unwritable registry leaves them as they were and reports ``updated=False``."""
    async with open_assets(state, saved=saved, read_only=True) as service:
        # Receipts are read before the request: a Prepare finishing meanwhile is newer than the list and must win.
        try:
            snapshot = await service.receipt_snapshot()
        except (PersistenceError, BackendError, ValidationError, OSError) as exc:
            diagnostic_event(log, "assets.holdings_unread", level=logging.WARNING, data={"reason": type(exc).__name__})
            snapshot = None
        listing = await service.storage_listing(content)
        if snapshot is None:
            # No pre-request evidence: never judge newer receipts against this older remote list.
            return listing, KeyHoldings(False, frozenset(), 0, 0, False)
        holdings = await service.key_holdings(listing, snapshot)
    if not holdings.stale or holdings.owner is None:
        return listing, holdings
    registry = AssetRegistry(state, writer=True, recover=False)
    try:
        try:
            await registry.open()
            changed = await registry.invalidate_observed(holdings.owner, holdings.stale)
        finally:
            await registry.aclose()
    except (PersistenceError, AssetsBusyError, OSError) as exc:
        diagnostic_event(
            log,
            "assets.stale_receipts_not_updated",
            level=logging.WARNING,
            data={"reason": type(exc).__name__, "stale": len(holdings.stale)},
        )
        return listing, replace(holdings, updated=False)
    diagnostic_event(log, "assets.stale_receipts_marked", data={"stale": len(holdings.stale), "marked": changed})
    return listing, replace(holdings, marked_stale=changed)


async def discover_keys(
    state: Path,
    listing: StorageListing | None,
    owner: str,
    *,
    saved: CredentialProvider | None,
    store=None,
    skip: frozenset[str] = frozenset(),
) -> tuple[tuple[str, ...], dict[str, int]]:
    """Record LoRAs DT+ confirms its keys hold, after (never inside) the Connection storage read.

    First the selected key, from the ``listing`` that read already returned for ``owner`` (``None`` skips it); then each
    other saved key in
    ``store`` not in ``skip``, through a backend pinned to that key (one storage list each; never the environment key,
    never generation). Each discovery makes a bounded number of metadata-only requests and uploads nothing. Receipts
    stay scoped to the key that holds the file. Returns the names recorded on the selected key and
    ``{key identity: receipts recorded}`` for every other key attempted, read or not, so a failing key is not retried
    on every refresh."""
    selected: tuple[str, ...] = ()
    if listing is not None:
        try:
            async with open_assets(state, saved=saved, read_only=True) as service:
                credential, rows = await service.receipt_snapshot()
                if credential == owner:  # the selected key changed meanwhile: its own next read discovers it
                    selected = await service.discover_stored_loras(listing, owner, rows)
        except (PersistenceError, AssetsBusyError, BackendError, ValidationError, OSError) as exc:
            diagnostic_event(log, "assets.cloud_discovery_failed", data={"reason": type(exc).__name__})
    others: dict[str, int] = {}
    if store is None:
        return selected, others
    try:
        entries = await asyncio.to_thread(store.entries)
    except (BackendError, OSError, AttributeError) as exc:  # no secure store, or a provider without saved keys
        diagnostic_event(log, "assets.saved_keys_unread", data={"reason": type(exc).__name__})
        return selected, others
    failed = 0
    for entry in entries:
        if entry.credential_id in skip or entry.credential_id == owner:
            continue
        others[entry.credential_id] = 0  # attempted: not asked again this run unless explicitly refreshed
        try:
            async with open_assets(state, saved=PinnedSavedCredentials(store, entry.id), read_only=True) as service:
                credential, rows = await service.receipt_snapshot()
                if credential != entry.credential_id:
                    failed += 1
                    continue  # the pinned key could not be resolved; never read another key's storage for it
                key_listing = await service.storage_listing(probe_content())
                others[entry.credential_id] = len(await service.discover_stored_loras(key_listing, credential, rows))
        except (PersistenceError, AssetsBusyError, BackendError, ValidationError, OSError) as exc:
            failed += 1
            diagnostic_event(log, "assets.saved_key_discovery_failed", data={"reason": type(exc).__name__})
    diagnostic_event(
        log,
        "assets.saved_keys_discovered",
        data={"keys": len(others), "failed": failed, "added": sum(others.values())},
    )
    return selected, others


async def delete_storage(
    state: Path, selected: tuple, *, saved: CredentialProvider | None = None, expected_owner: str | None = None
) -> dict:
    """Owner-confirmed delete of the chosen stored files under the selected DT+ key, once and without retry."""
    async with open_assets(state, saved=saved) as service:
        if expected_owner is not None and await service.backend.asset_credential_identity() != expected_owner:
            raise ValidationError("The selected DT+ key changed. Read its storage again before deleting.")
        return await service.delete_storage(selected)


async def list_assets(state: Path, *, named: bool = False) -> list[dict]:
    """List assets, first aligning eligible retained names locally without provider calls."""
    try:
        normalized = await normalize_previous_retained(state)
        if normalized:
            diagnostic_event(log, "assets.retained_auto_named", data={"count": normalized})
    except (OSError, ValidationError) as exc:
        diagnostic_event(
            log,
            "assets.retained_auto_naming_unavailable",
            level=logging.WARNING,
            data={"reason": type(exc).__name__},
        )
    registry = AssetRegistry(state)
    await registry.open()
    try:
        records = await registry.list()
        if not named:
            return [asset_view(record) for record in records]
        parents = {record["asset_id"]: record for record in records}
        dates = await asyncio.to_thread(LoraStore(state).prepared_dates)
        shown = {
            (record["asset_id"], record["identifier"]): asset_view(record)
            for record in records
            if record["state"] != "confirmed"
        }
        confirmed = await registry.choices()
        confirmed_names = {(item.receipt_id, item.identifier) for item in confirmed}
        for alias in await registry.choices(include_missing=True):
            record = dict(parents[alias.receipt_id])
            # Only a retained successful Prepare/changed-source update for these exact bytes and name counts.
            # Key confirmation and passive storage discovery are not preparation dates.
            record["last_prepared_at_utc"] = dates.get((record["sha256"], record["size"], alias.identifier))
            record.update(
                identifier=alias.identifier,
                remote_id=alias.remote_id,
                state="confirmed" if (alias.receipt_id, alias.identifier) in confirmed_names else "missing",
                confirmed_at_utc=alias.confirmed_at_utc,
            )
            shown[(alias.receipt_id, alias.identifier)] = asset_view(record)
        return list(shown.values())
    finally:
        await registry.aclose()
