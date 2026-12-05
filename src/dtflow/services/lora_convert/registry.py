"""Family registry: the supported families (data in ``data/families.json``) and their conversion runners (code).

Registration is explicit (``families/__init__.py`` imports each family module once); there is
no directory scanning, so PyInstaller sees static imports.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from dtflow.services.lora_convert.errors import FamilyDataError, UnsupportedFamilyError

if TYPE_CHECKING:
    import numpy as np

    from dtflow.services.lora_convert.context import ConversionContext
    from dtflow.services.lora_convert.models import ConversionRequest
    from dtflow.services.lora_convert.safetensors_io import SafeTensors

Status = Literal["verified", "unverified_on_dt_plus", "experimental"]
# (open source file, request, context) -> converted tensors by checkpoint name
FamilyRunner = Callable[["SafeTensors", "ConversionRequest", "ConversionContext"], "dict[str, np.ndarray]"]


@dataclass(frozen=True, slots=True)
class FamilyCode:
    """What stays in code for one family: its runner, kind and notes. Everything else is in ``data/families.json``."""

    key: str  # "krea2"
    kind: Literal["resolver", "tables"]
    run: FamilyRunner
    notes: str = ""


@dataclass(frozen=True, slots=True)
class FamilySpec:
    key: str  # "krea2"
    label: str  # "Krea 2"
    exact_architecture: str  # Draw Things version string, "krea_2"
    status: Status
    experimental: bool  # follows the status from families.json; conversion asks for consent only if experimental
    kind: Literal["resolver", "tables"]
    run: FamilyRunner
    notes: str = ""
    aliases: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # provider -> labels, e.g. "civitai"


FAMILIES_FILE = Path(__file__).with_name("data") / "families.json"
_STATUSES = ("verified", "unverified_on_dt_plus", "experimental")
_ENTRY_FIELDS = {"key", "label", "exact_architecture", "status", "experimental", "aliases"}
_PROVIDER = re.compile(r"[a-z][a-z0-9_]{0,31}\Z")

_CODE: dict[str, FamilyCode] = {}
_SPECS: dict[str, FamilySpec] | None = None
_ALIASES: dict[str, dict[str, str]] = {}  # provider -> casefolded label -> family key
_LOCK = threading.Lock()


def register(code: FamilyCode) -> FamilyCode:
    if code.key in _CODE:
        raise ValueError(f"LoRA family {code.key!r} is registered twice.")
    _CODE[code.key] = code
    return code


def _refuse(message: str) -> FamilyDataError:
    return FamilyDataError(f"families.json: {message}")


def _text(value: object, what: str, limit: int = 80) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > limit:
        raise _refuse(f"{what} must be a non-empty text of at most {limit} characters without edge spaces.")
    return value


def _parse(document: object, runners: Mapping[str, FamilyCode]) -> tuple[dict[str, FamilySpec], dict]:
    """Validate the whole file against the registered runners; any problem refuses all of it."""
    from dtflow.services.lora_naming import ARCHITECTURE_TAGS

    if not isinstance(document, dict) or set(document) != {"schema", "families"} or document["schema"] != 1:
        raise _refuse('the file must be an object with "schema": 1 and "families".')
    entries = document["families"]
    if not isinstance(entries, list) or not entries:
        raise _refuse('"families" must be a non-empty list.')
    specs: dict[str, FamilySpec] = {}
    aliases: dict[str, dict[str, str]] = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != _ENTRY_FIELDS:
            raise _refuse("every family needs exactly " + ", ".join(sorted(_ENTRY_FIELDS)) + " and nothing else.")
        key = _text(entry["key"], "key", 32)
        if key in specs:
            raise _refuse(f"family {key!r} is listed twice.")
        code = runners.get(key)
        if code is None:
            raise _refuse(f"family {key!r} has no converter runner registered in code.")
        label = _text(entry["label"], f"{key}: label")
        architecture = _text(entry["exact_architecture"], f"{key}: exact_architecture")
        if architecture not in ARCHITECTURE_TAGS:
            raise _refuse(f"{key}: exact_architecture {architecture!r} has no managed-name tag.")
        status = entry["status"]
        experimental = entry["experimental"]
        if status not in _STATUSES:
            raise _refuse(f"{key}: status must be one of {', '.join(_STATUSES)}.")
        if type(experimental) is not bool or experimental != (status == "experimental"):
            raise _refuse(f"{key}: experimental must be true exactly when the status is experimental.")
        provider_labels = entry["aliases"]
        if not isinstance(provider_labels, dict):
            raise _refuse(f"{key}: aliases must map a provider to a list of labels.")
        mapped: dict[str, tuple[str, ...]] = {}
        for provider, labels in provider_labels.items():
            if not isinstance(provider, str) or not _PROVIDER.match(provider):
                raise _refuse(f"{key}: provider names are lowercase words such as 'civitai'.")
            if not isinstance(labels, list) or not labels:
                raise _refuse(f"{key}: {provider} aliases must be a non-empty list.")
            kept = []
            for raw in labels:
                alias = _text(raw, f"{key}: {provider} alias")
                owner = aliases.setdefault(provider, {}).get(alias.casefold())
                if owner is not None:
                    raise _refuse(f"the {provider} label {alias!r} is claimed by both {owner!r} and {key!r}.")
                aliases[provider][alias.casefold()] = key
                kept.append(alias)
            mapped[provider] = tuple(kept)
        specs[key] = FamilySpec(
            key=key,
            label=label,
            exact_architecture=architecture,
            status=status,
            experimental=experimental,
            kind=code.kind,
            run=code.run,
            notes=code.notes,
            aliases=mapped,
        )
    for key in runners:
        if key not in specs:
            raise _refuse(f"the converter runner {key!r} has no entry.")
    return specs, aliases


def _load() -> dict[str, FamilySpec]:
    global _SPECS, _ALIASES
    if _SPECS is not None:
        return _SPECS
    with _LOCK:
        if _SPECS is None:
            from dtflow.services.lora_convert import families  # noqa: F401  (registers every runner)

            try:
                document = json.loads(FAMILIES_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise _refuse("the file is missing or is not valid JSON.") from exc
            _SPECS, _ALIASES = _parse(document, dict(_CODE))
    return _SPECS


def lookup(key: str) -> FamilySpec:
    spec = _load().get(key)
    if spec is None:
        from dtflow.services.lora_convert.errors import COLAB_HINT

        raise UnsupportedFamilyError(f"Family {key!r} is not supported by the Python converter.", hint=COLAB_HINT)
    return spec


def supported_families() -> tuple[FamilySpec, ...]:
    """Specs in the stable display order (the order of ``families.json``)."""
    return tuple(_load().values())


def family_for_label(provider: str, label: str | None) -> FamilySpec | None:
    """The converter family a provider's base-model label maps to, or None. Exact label match, no guessing."""
    specs = _load()
    if not isinstance(label, str):
        return None
    key = _ALIASES.get(provider, {}).get(label.strip().casefold())
    return specs.get(key) if key else None


def provider_labels(provider: str) -> tuple[str, ...]:
    """Every label of ``provider`` that maps to a supported family, in file order (for a gallery's exact filter)."""
    return tuple(label for spec in supported_families() for label in spec.aliases.get(provider, ()))


MAX_PROVIDER_LABEL = 200
MAX_PROVIDER_FAMILIES = 512


@dataclass(frozen=True, slots=True)
class ProviderFamily:
    """Discovery metadata, not a converter specification or a promise of conversion."""

    key: str
    label: str
    labels: tuple[str, ...]
    converter: FamilySpec | None = None


# Explicit browsing groups based on adapter architecture evidence. These never register converters.
_CIVITAI_BROWSE_GROUPS = (
    ProviderFamily("civitai-group:flux2-klein-4b", "Flux 2 Klein 4B", ("Flux.2 Klein 4B", "Flux.2 Klein 4B-base")),
    ProviderFamily("civitai-group:flux2-klein-9b", "Flux 2 Klein 9B", ("Flux.2 Klein 9B", "Flux.2 Klein 9B-base")),
    ProviderFamily("civitai-group:flux3-klein", "Flux 3 Klein", ("Flux.3 Klein", "Flux.3 Klein-base")),
    ProviderFamily("civitai-group:sd2", "SD 2.x", ("SD 2.0", "SD 2.0 768", "SD 2.1", "SD 2.1 768")),
    ProviderFamily("civitai-group:sd3-medium", "SD 3 Medium", ("SD 3", "SD 3.5 Medium")),
    ProviderFamily("civitai-group:sd35-large", "SD 3.5 Large", ("SD 3.5 Large", "SD 3.5 Large Turbo")),
    ProviderFamily("civitai-group:fibo2", "Fibo 2.0", ("Fibo 2.0", "Fibo 2.0 Turbo")),
    ProviderFamily("civitai-group:svd", "SVD", ("SVD", "SVD XT")),
    ProviderFamily("civitai-group:wan21-i2v-14b", "Wan 2.1 I2V 14B", ("Wan Video 14B i2v 480p", "Wan Video 14B i2v 720p")),
)


def provider_browse_group(provider: str, value: str | None) -> ProviderFamily | None:
    """Find an explicitly grouped label or its stable browsing key."""
    if provider != "civitai":
        return None
    return next(
        (group for group in _CIVITAI_BROWSE_GROUPS if value == group.key or value in group.labels), None
    )


def provider_family_key(provider: str, label: str | None) -> str:
    """A converter key, explicit browsing group, or exact provider-scoped identity."""
    spec = family_for_label(provider, label)
    if spec:
        return spec.key
    group = provider_browse_group(provider, label)
    return group.key if group else f"{provider}:{label or ''}"


def provider_families(provider: str, labels: tuple[str, ...]) -> tuple[ProviderFamily, ...]:
    """Supported groups first; explicitly grouped or unfamiliar labels remain browse-only."""
    supported = tuple(
        ProviderFamily(spec.key, spec.label, spec.aliases[provider], spec)
        for spec in supported_families()
        if spec.aliases.get(provider)
    )
    unknown: dict[str, ProviderFamily] = {}
    for label in labels:
        if family_for_label(provider, label) is not None:
            continue
        group = provider_browse_group(provider, label)
        if group:
            unknown[group.key] = group
        else:
            key = provider_family_key(provider, label)
            unknown[key] = ProviderFamily(key, label, (label,))
    return supported + tuple(sorted(unknown.values(), key=lambda choice: choice.label.casefold()))
