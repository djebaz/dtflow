"""Bundled/user catalogue metadata resolved against one provider inventory.

The bundled catalogue classifies artifacts DTFlow knows about. User custom LoRA metadata is durable user data under the
state directory. Neither source establishes provider availability: selectors are always resolved against an
``InventorySnapshot``. Unknown inventory checkpoints remain explicitly discoverable so the editable raw model field can
use them without DTFlow inventing compatibility metadata.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from tempfile import NamedTemporaryFile

from dtflow.core.model_profiles import community_model_ids, profile_for
from dtflow.core.models import InventorySnapshot, listed_loras
from dtflow.core.video import supported_video_model
from dtflow.diagnostics import event as diagnostic_event

log = logging.getLogger(__name__)

CATALOGUE_DIR = Path(__file__).parents[1] / "resources" / "catalogue"
USER_CATALOGUE_DIR = "catalogue"
USER_LORAS_FILE = "custom_loras.json"
IMAGE_MODES = frozenset(("t2i", "i2i"))
VIDEO_MODES = frozenset(("t2v", "i2v"))
DOMAINS = ("all", "image", "video")

FAMILY_LABELS = {
    "sd_1": "SD 1.x",
    "sd_2": "SD 2.x",
    "sdxl": "SDXL",
    "sd3": "SD3",
    "flux_1": "FLUX.1",
    "flux_2": "FLUX.2",
    "flux_3": "FLUX.3",
    "z_image": "Z-Image",
    "qwen_image": "Qwen Image",
    "wan_2_1": "WAN 2.1",
    "wan_2_2": "WAN 2.2",
    "ltx_2": "LTX-2 / 2.3",
    "pixart": "PixArt",
    "auraflow": "AuraFlow",
    "kandinsky": "Kandinsky",
    "wurstchen": "Würstchen",
    "hidream_i1": "HiDream-I1",
    "anima": "Anima",
    "ideogram_4": "Ideogram 4",
    "krea_2": "Krea 2",
    "moss_image": "MOSS Image",
    "minimax_h3": "MiniMax H3",
    "ernie_image": "ERNIE Image",
    "hunyuan_video": "Hunyuan Video",
    "svd": "SVD",
}
FAMILY_ORDER = tuple(FAMILY_LABELS)

# Draw Things companion files that are never selectable checkpoints: per-checkpoint CLIP encoders, textual inversions,
# VAEs, text/vision encoders and language models, upscalers and preprocessors. They are kept out of the inspector list.
_COMPANION = re.compile(
    r"(_clip_vit_l14|_open_clip_vit_bigg14)_f16\.ckpt$|_ti_f16\.ckpt$|(^|_)vae(_|\.)|vae_f(16|32)\.ckpt$|_vae_|"
    r"encoder|_clip_|^clip_|^open_clip|siglip|^qwen_[23]|gemma|mistral|ministral|llama|llava|moondream|whisper|"
    r"xlm_roberta|chatglm|^opt_|blip2|dino|arcface|depth_anything|segment_anything|^sam_|schp_|^hed_|realesrgan|esrgan|"
    r"remacri|^4x_|^2dn_f16|seedvr|ootd_|^film_|pulid|redux|upscaler|taesd|consistencydecoder|previewer|stage_a|"
    r"longcat|^eva02|(^|_)vit_|^dis_v|^is_net|parsenet|restoreformer"
)


@dataclass(frozen=True, slots=True)
class CatalogueEntry:
    identifier: str
    kind: str
    base_model: str | None
    modes: frozenset[str]
    tier: str | None = None
    source: str = "bundled"
    name: str | None = None
    prefix: str | None = None

    @property
    def domains(self) -> frozenset[str]:
        result = set()
        if self.modes & IMAGE_MODES:
            result.add("image")
        if self.modes & VIDEO_MODES:
            result.add("video")
        return frozenset(result)

    def supports_domain(self, domain: str) -> bool:
        return domain == "all" or domain in self.domains


@dataclass(frozen=True, slots=True)
class CatalogueView:
    checkpoints: tuple[CatalogueEntry, ...]
    loras: tuple[CatalogueEntry, ...]
    unclassified_checkpoints: tuple[str, ...]
    other_files: tuple[str, ...] = ()


def _records(path: Path) -> list[dict]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        diagnostic_event(
            log,
            "catalogue.ignored",
            level=logging.WARNING,
            data={
                "reason": type(exc).__name__,
            },
        )
        return []
    if not isinstance(document, list):
        diagnostic_event(
            log,
            "catalogue.ignored",
            level=logging.WARNING,
            data={
                "reason": "shape",
            },
        )
        return []
    return [item for item in document if isinstance(item, dict)]


# These bundled family names are also exact Draw Things model version IDs.
# Broad catalogue groups (SDXL, FLUX.2, Qwen Image) are not exact versions.
# Catalogue family -> exact version for families that map to exactly one: FLUX.1 files (dev, schnell, kontext, ...)
# all run as "flux1".
_EXACT_BUNDLED_FAMILIES = {"z_image": "z_image", "krea_2": "krea_2", "moss_image": "moss_image", "flux_1": "flux1"}


@cache
def _bundled_exact_versions() -> dict[str, str]:
    versions: dict[str, str] = {}
    for name in ("Models_prime.json", "Models_niche.json"):
        for item in _records(CATALOGUE_DIR / name):
            family, filename = item.get("base_model"), item.get("file")
            if family in _EXACT_BUNDLED_FAMILIES and isinstance(filename, str):
                versions.setdefault(filename, _EXACT_BUNDLED_FAMILIES[family])
    return versions


# Catalogue family -> the exact versions its checkpoints can have, for families with no single one. Used only to
# filter LoRA pickers when a checkpoint has no exact version of its own; preflight never reads it.
_FAMILY_VERSIONS = {
    "sdxl": ("sdxl_base_v0.9", "ssd_1b"),
    "sd_1": ("v1",),
    "sd_2": ("v2",),
    "sd3": ("sd3", "sd3_large"),
    "pixart": ("pixart",),
    "hidream_i1": ("hidream_i1",),
    "qwen_image": ("qwen_image", "qwen_image_2.1"),
    "wan_2_1": ("wan_v2.1_1.3b", "wan_v2.1_14b"),
    "wan_2_2": ("wan_v2.1_14b", "wan_v2.2_5b"),
    "flux_2": ("flux2", "flux2_4b", "flux2_9b"),
    "ltx_2": ("ltx2", "ltx2.3"),
    "anima": ("cosmos2.5_2b",),
    "ernie_image": ("ernie_image",),
    "flux_3": ("flux3_5b",),
    "minimax_h3": ("minimax_h3",),
    "ideogram_4": ("ideogram_4",),
    "hunyuan_video": ("hunyuan_video",),
}


@cache
def _bundled_families() -> dict[str, str]:
    families: dict[str, str] = {}
    for name in ("Models_prime.json", "Models_niche.json"):
        for item in _records(CATALOGUE_DIR / name):
            family, filename = item.get("base_model"), item.get("file")
            if isinstance(family, str) and isinstance(filename, str):
                families.setdefault(filename, family)
    return families


def checkpoint_family(model_id: str) -> str | None:
    """Catalogue family of a bundled checkpoint file; None for a checkpoint the catalogue does not classify."""
    return _bundled_families().get(model_id)


def single_family_version(base_model: str | None) -> str | None:
    """The one exact version a catalogue family stands for; None when it has several or is unknown."""
    if base_model in _EXACT_BUNDLED_FAMILIES:
        return _EXACT_BUNDLED_FAMILIES[base_model]
    versions = _FAMILY_VERSIONS.get(base_model or "", ())
    return versions[0] if len(versions) == 1 else None


def catalogue_family_versions(base_model: str | None) -> frozenset[str]:
    """Exact versions a catalogue family allows; empty when unknown."""
    if base_model in _EXACT_BUNDLED_FAMILIES:
        return frozenset((_EXACT_BUNDLED_FAMILIES[base_model],))
    return frozenset(_FAMILY_VERSIONS.get(base_model or "", ()))


def family_for_version(version: str | None) -> str | None:
    """The one catalogue family an exact Draw Things version belongs to; None when unknown or shared."""
    if not version:
        return None
    families = {family for family, exact in _EXACT_BUNDLED_FAMILIES.items() if exact == version}
    families.update(family for family, versions in _FAMILY_VERSIONS.items() if version in versions)
    return next(iter(families)) if len(families) == 1 else None


def bundled_family_versions(model_id: str) -> frozenset[str]:
    """Exact versions a bundled checkpoint's catalogue family allows; empty when the family is unknown."""
    exact = bundled_exact_version(model_id)
    if exact is not None:
        return frozenset((exact,))
    return frozenset(_FAMILY_VERSIONS.get(_bundled_families().get(model_id, ""), ()))


def bundled_exact_version(model_id: str) -> str | None:
    """Exact version for known unambiguous bundled checkpoints; otherwise Unknown."""
    return _bundled_exact_versions().get(model_id)


def _entry(record: dict, *, kind: str, tier: str | None = None, source: str = "bundled") -> CatalogueEntry | None:
    identifier = record.get("file")
    base_model = record.get("base_model")
    modes = record.get("modes", ())
    if not isinstance(identifier, str) or not identifier.strip():
        return None
    if base_model is not None and not isinstance(base_model, str):
        base_model = None
    if not isinstance(modes, list) or any(not isinstance(mode, str) for mode in modes):
        modes = []
    name = record.get("name")
    prefix = record.get("prefix")
    return CatalogueEntry(
        identifier.strip(),
        kind,
        base_model if base_model and base_model != "unknown" else None,
        frozenset(modes),
        tier=tier,
        source=source,
        name=name if isinstance(name, str) and name.strip() else None,
        prefix=prefix if isinstance(prefix, str) else None,
    )


def validate_user_loras_document(document: object) -> list[dict]:
    """Validate imported user LoRA metadata without inferring missing compatibility."""
    if not isinstance(document, list):
        raise ValueError("Custom LoRA JSON must contain a list of LoRA definitions.")
    validated: list[dict] = []
    seen: set[str] = set()
    allowed_modes = IMAGE_MODES | VIDEO_MODES
    for index, record in enumerate(document, start=1):
        if not isinstance(record, dict):
            raise ValueError(f"Custom LoRA entry {index} must be an object.")
        identifier = record.get("file")
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError(f"Custom LoRA entry {index} requires a non-empty 'file'.")
        identifier = identifier.strip()
        if identifier in seen:
            raise ValueError(f"Custom LoRA file is duplicated: {identifier}")
        seen.add(identifier)
        base_model = record.get("base_model")
        if base_model is not None and (not isinstance(base_model, str) or not base_model.strip()):
            raise ValueError(f"Custom LoRA entry {index} has an invalid 'base_model'.")
        modes = record.get("modes", [])
        if not isinstance(modes, list) or any(not isinstance(mode, str) for mode in modes):
            raise ValueError(f"Custom LoRA entry {index} has an invalid 'modes' list.")
        unknown_modes = set(modes) - allowed_modes
        if unknown_modes:
            raise ValueError(f"Custom LoRA entry {index} has unsupported mode(s): {', '.join(sorted(unknown_modes))}.")
        for key in ("name", "prefix"):
            value = record.get(key)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"Custom LoRA entry {index} has an invalid '{key}'.")
        validated.append(dict(record, file=identifier))
    return validated


def import_user_loras(source: Path, state_dir: Path) -> int:
    """Validate and atomically replace the durable user-owned custom LoRA catalogue."""
    try:
        document = json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Custom LoRA JSON could not be read: {type(exc).__name__}.") from exc
    validated = validate_user_loras_document(document)
    target = Path(state_dir) / USER_CATALOGUE_DIR / USER_LORAS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=target.parent,
            prefix=".custom-loras-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(validated, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return len(validated)


class Catalogue:
    """Static classification plus one active provider's availability."""

    def __init__(self, state_dir: Path, *, bundled_dir: Path = CATALOGUE_DIR, deferred: bool = False):
        self.state_dir = Path(state_dir)
        self.bundled_dir = Path(bundled_dir)
        self._prime = () if deferred else self._load("Models_prime.json", kind="checkpoint", tier="prime")
        self._niche = () if deferred else self._load("Models_niche.json", kind="checkpoint", tier="niche")
        self._bundled_loras = () if deferred else self._load("Loras.json", kind="lora")
        self._controls = () if deferred else self._load("Control.json", kind="control")
        self._snapshot = deferred
        self._inventory: InventorySnapshot | None = None
        self._cached_view: CatalogueView | None = None
        self._cached_user_loras: tuple[CatalogueEntry, ...] = ()
        self._cached_user_loras_signature: tuple[int, int] | None = None

    def _load(
        self, filename: str, *, kind: str, tier: str | None = None, source: str = "bundled"
    ) -> tuple[CatalogueEntry, ...]:
        entries = (
            _entry(record, kind=kind, tier=tier, source=source) for record in _records(self.bundled_dir / filename)
        )
        return tuple(entry for entry in entries if entry is not None)

    def user_loras(self) -> tuple[CatalogueEntry, ...]:
        if self._snapshot:
            return self._cached_user_loras
        path = self.user_loras_path
        try:
            stat = path.stat()
            signature = (stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            signature = None
        except OSError:
            # Let _records() report the read failure; do not reuse stale user metadata.
            signature = None

        if signature == self._cached_user_loras_signature:
            return self._cached_user_loras

        entries = (_entry(record, kind="lora", source="user") for record in _records(path))
        loaded = tuple(entry for entry in entries if entry is not None)
        self._cached_user_loras = loaded
        self._cached_user_loras_signature = signature
        self._cached_view = None
        return loaded

    @classmethod
    def read_snapshot(cls, state_dir: Path, inventory: InventorySnapshot | None) -> "Catalogue":
        """Worker-owned read, then an in-memory classification snapshot for desktop presentation.

        No Qt objects or provider calls. Callers replace the snapshot after metadata/inventory changes;
        GUI consumers never stat or reread the user catalogue through this instance.
        """
        result = cls(state_dir)
        result.user_loras()
        result.set_inventory(inventory)
        result.view()
        community_model_ids()
        profile_for("")
        _bundled_exact_versions()
        _bundled_families()
        result._snapshot = True
        return result

    @property
    def user_loras_path(self) -> Path:
        return self.state_dir / USER_CATALOGUE_DIR / USER_LORAS_FILE

    def set_inventory(self, snapshot: InventorySnapshot | None) -> None:
        self._inventory = snapshot
        self._cached_view = None

    def _available_ids(self) -> set[str]:
        if self._inventory is None:
            return set()
        return {entry.identifier for entry in self._inventory.entries}

    def unconfirmed_cloud_lora_ids(self) -> frozenset[str]:
        """Bundled candidates omitted by cloud Echo; never evidence of availability."""
        if self._inventory is None or not self._inventory.backend_id.endswith("cloud"):
            return frozenset()
        observed = self._available_ids()
        return frozenset(entry.identifier for entry in self._bundled_loras if entry.identifier not in observed)

    def dt_plus_lora_names(self) -> tuple[str, ...]:
        """DT+'s own LoRA names for relinking: recognized in cloud Echo, plus bundled ones Echo omits.

        Relinking must keep these exact names and never swap them for a local prepared file. Availability of the
        bundled ones stays unconfirmed; this is a naming rule, not availability evidence."""
        listed = tuple(entry.identifier for entry in listed_loras(self._inventory))
        return tuple(dict.fromkeys((*listed, *sorted(self.unconfirmed_cloud_lora_ids()))))

    def lora_definitions(self) -> tuple[CatalogueEntry, ...]:
        """Known classification, including unlisted LoRAs; never availability evidence."""
        return self._merged_loras(self.user_loras())

    def _merged_loras(self, user_entries: tuple[CatalogueEntry, ...]) -> tuple[CatalogueEntry, ...]:
        entries = {entry.identifier: entry for entry in self._bundled_loras}
        for entry in user_entries:
            bundled = entries.get(entry.identifier)
            if bundled is not None:
                entry = CatalogueEntry(
                    entry.identifier,
                    "lora",
                    entry.base_model or bundled.base_model,
                    entry.modes or bundled.modes,
                    source="user",
                    name=entry.name or bundled.name,
                    prefix=entry.prefix if entry.prefix is not None else bundled.prefix,
                )
            entries[entry.identifier] = entry
        return tuple(entries.values())

    def view(self) -> CatalogueView:
        user_loras = self.user_loras()
        if self._cached_view is not None:
            return self._cached_view

        available = self._available_ids()
        checkpoints_by_id: dict[str, CatalogueEntry] = {}
        for entry in (*self._niche, *self._prime):  # Prime wins an accidental exact-ID overlap.
            if entry.identifier in available:
                checkpoints_by_id[entry.identifier] = entry
        checkpoints = tuple(checkpoints_by_id.values())
        candidates = available | self.unconfirmed_cloud_lora_ids()
        loras_by_id = {
            entry.identifier: entry for entry in self._merged_loras(user_loras) if entry.identifier in candidates
        }
        for observed in listed_loras(self._inventory):
            loras_by_id.setdefault(
                observed.identifier,
                CatalogueEntry(
                    observed.identifier,
                    "lora",
                    family_for_version(observed.architecture),  # the provider's own architecture, when it gives one
                    frozenset(),
                    source="provider",
                    name=observed.display_name,
                ),
            )
        loras = tuple(loras_by_id.values())
        known_entries = (*self._prime, *self._niche)
        known = {entry.identifier for entry in known_entries}
        known_nonmodels = {entry.identifier for entry in (*self._bundled_loras, *user_loras, *self._controls)}
        known_nonmodels.update(loras_by_id)
        unknown = ()
        other = ()
        if self._inventory is not None:
            metadata = dict(self._inventory.diagnostics).get("model_metadata") == "present"
            # Without server model metadata (direct DT+ cloud) every listed file is "unknown": checkpoints, LoRAs,
            # controls, VAEs, text encoders, upscalers. Only files with an exact community model description are
            # evidence of a checkpoint; the rest stay out of the model list and are only inspectable.
            community = community_model_ids()
            raw_unknown = set()
            raw_other = set()
            for entry in self._inventory.entries:
                if entry.identifier in known or entry.identifier in known_nonmodels:
                    continue
                if _COMPANION.search(entry.identifier):
                    continue
                if entry.kind == "model":
                    raw_unknown.add(entry.identifier)
                elif entry.kind == "unknown" and not metadata:
                    (raw_unknown if entry.identifier in community else raw_other).add(entry.identifier)
            classified_unknown = {
                entry.identifier
                for entry in known_entries
                if entry.identifier in available and (entry.base_model is None or not entry.domains)
            }
            unknown = tuple(sorted(raw_unknown | classified_unknown))
            other = tuple(sorted(raw_other))
        self._cached_view = CatalogueView(checkpoints, loras, unknown, other)
        return self._cached_view

    @staticmethod
    def default_checkpoint_tier(entry: CatalogueEntry, domain: str) -> bool:
        """Show admitted video checkpoints in the video view without retiering the catalogue."""
        return entry.tier == "prime" or (domain == "video" and supported_video_model(entry.identifier))

    def checkpoints(
        self,
        *,
        domain: str = "all",
        base_model: str | None = None,
        include_niche: bool = False,
        include_unavailable: bool = False,
    ) -> tuple[CatalogueEntry, ...]:
        if domain not in DOMAINS:
            raise ValueError("Catalogue domain must be all, image or video.")
        source = (*self._prime, *self._niche) if include_unavailable else self.view().checkpoints
        entries = (
            entry
            for entry in source
            if (include_niche or self.default_checkpoint_tier(entry, domain))
            and entry.supports_domain(domain)
            and (base_model is None or entry.base_model == base_model)
        )
        return tuple(sorted(entries, key=lambda item: (item.tier == "niche", item.identifier.casefold())))

    def families(
        self, *, domain: str = "all", include_niche: bool = False, include_unavailable: bool = False
    ) -> tuple[tuple[str, str], ...]:
        present = {
            entry.base_model
            for entry in self.checkpoints(
                domain=domain, include_niche=include_niche, include_unavailable=include_unavailable
            )
            if entry.base_model is not None
        }
        ordered = [family for family in FAMILY_ORDER if family in present]
        ordered.extend(sorted(present - set(ordered)))
        return tuple((family, FAMILY_LABELS.get(family, family)) for family in ordered)

    def checkpoint(self, identifier: str, *, include_unavailable: bool = False) -> CatalogueEntry | None:
        entries = (*self._prime, *self._niche) if include_unavailable else self.view().checkpoints
        return next((entry for entry in entries if entry.identifier == identifier), None)

    def controls(self, *, domain: str = "all", base_model: str | None = None) -> tuple[CatalogueEntry, ...]:
        """Known available conditioning artifacts; no Control-specific UI is introduced by this change."""
        if domain not in DOMAINS:
            raise ValueError("Catalogue domain must be all, image or video.")
        available = self._available_ids()
        entries = (
            entry
            for entry in self._controls
            if entry.identifier in available
            and entry.supports_domain(domain)
            and (base_model is None or entry.base_model == base_model)
        )
        return tuple(sorted(entries, key=lambda item: item.identifier.casefold()))

    def compatible_loras(
        self, checkpoint_id: str, *, domain: str = "all", include_unavailable: bool = False
    ) -> tuple[CatalogueEntry, ...]:
        checkpoint = self.checkpoint(checkpoint_id, include_unavailable=include_unavailable)
        if checkpoint is None or checkpoint.base_model is None:
            return ()
        candidates = []
        for lora in self.view().loras:
            if lora.base_model is not None and lora.base_model != checkpoint.base_model:
                continue
            if lora.modes and domain != "all" and not lora.supports_domain(domain):
                continue
            if checkpoint.modes and lora.modes and not (checkpoint.modes & lora.modes):
                continue
            candidates.append(lora)
        return tuple(sorted(candidates, key=lambda item: ((item.name or item.identifier).casefold(), item.identifier)))
