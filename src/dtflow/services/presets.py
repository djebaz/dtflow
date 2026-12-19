"""Durable Draw Things preset library and conservative DTFlow adapter.

The durable library stores the native Draw Things custom_configs.json array unchanged apart from JSON formatting. DTFlow
applies only fields whose semantics are verified and supported by the current generation form; every other field remains
in the native configuration for re-export.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from dtflow.core.advanced import VIDEO_SHIFT_MAX, VIDEO_SHIFT_MIN, AdvancedSettings
from dtflow.core.models import LoRASelection, ValidationError, is_finite_number
from dtflow.core.video import is_video_model

PRESETS_DIR = "presets"
PRESETS_FILE = "custom_configs.json"
MAX_PRESET_BYTES = 4 * 1024 * 1024
_PRESET_WRITES = threading.Lock()
# Draw Things sampler enum order (drawthings-py generated SamplerType); index is the wire/preset value.
SAMPLER_FROM_DRAW_THINGS = dict(
    enumerate(
        (
            "dpmpp_2m_karras euler_a ddim plms dpmpp_sde_karras unipc lcm euler_a_substep dpmpp_sde_substep tcd "
            "euler_a_trailing dpmpp_sde_trailing dpmpp_2m_ays euler_a_ays dpmpp_sde_ays dpmpp_2m_trailing "
            "ddim_trailing unipc_trailing unipc_ays tcd_trailing"
        ).split()
    )
)
SAMPLER_TO_DRAW_THINGS = {value: key for key, value in SAMPLER_FROM_DRAW_THINGS.items()}


@dataclass(frozen=True, slots=True)
class PresetApplication:
    values: dict
    applied: tuple[str, ...]
    preserved: tuple[str, ...]


def preset_path(state: Path) -> Path:
    return Path(state) / PRESETS_DIR / PRESETS_FILE


def _read_json(path: Path, *, missing_ok: bool = False):
    try:
        with path.open("rb") as handle:
            encoded = handle.read(MAX_PRESET_BYTES + 1)
        if len(encoded) > MAX_PRESET_BYTES:
            raise ValidationError("Preset file is larger than 4 MiB.")
        return json.loads(encoded.decode("utf-8"))
    except FileNotFoundError as exc:
        if missing_ok:
            return []
        raise ValidationError("Preset file could not be found.") from exc
    except ValidationError:
        raise
    except (OSError, ValueError) as exc:
        raise ValidationError(f"Preset JSON could not be read: {type(exc).__name__}.") from exc


def validate_native_presets(document: object) -> list[dict]:
    if not isinstance(document, list):
        raise ValidationError("Draw Things presets must be a JSON array.")
    result = []
    names = set()
    for index, item in enumerate(document, start=1):
        if not isinstance(item, dict):
            raise ValidationError(f"Preset {index} must be an object.")
        name, configuration = item.get("name"), item.get("configuration")
        if not isinstance(name, str) or not name.strip():
            raise ValidationError(f"Preset {index} requires a non-empty name.")
        if name in names:
            raise ValidationError(f"Preset name is duplicated: {name}")
        if not isinstance(configuration, dict):
            raise ValidationError(f"Preset {name} requires a configuration object.")
        names.add(name)
        result.append(dict(item))
    return result


def _atomic_json(path: Path, document: object) -> None:
    encoded = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) > MAX_PRESET_BYTES:
        encoded = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_PRESET_BYTES:
            raise ValidationError("Preset file is larger than 4 MiB.")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".presets-", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


BUILTIN_PRESETS = Path(__file__).parents[1] / "resources" / "presets" / "draw_things_configs.json"


def builtin_presets() -> tuple[dict, ...]:
    """Draw Things' official community presets, bundled read-only; never written to the user's preset library."""
    try:
        return tuple(validate_native_presets(_read_json(BUILTIN_PRESETS)))
    except ValidationError:
        return ()


def load_presets(state: Path) -> tuple[dict, ...]:
    return tuple(validate_native_presets(_read_json(preset_path(state), missing_ok=True)))


def import_presets(source: Path, state: Path) -> int:
    presets = validate_native_presets(_read_json(Path(source)))
    with _PRESET_WRITES:
        _atomic_json(preset_path(state), presets)
    return len(presets)


def export_presets(state: Path, target: Path) -> int:
    with _PRESET_WRITES:
        presets = list(load_presets(state))
        _atomic_json(Path(target), presets)
    return len(presets)


def save_preset(
    state: Path,
    name: str,
    values: dict,
    *,
    increment_seed: bool | None = None,
    video_shift: dict | None = None,
) -> None:
    name = name.strip()
    if not name:
        raise ValidationError("Preset name is required.")
    sampler = values.get("sampler")
    if sampler not in SAMPLER_TO_DRAW_THINGS:
        raise ValidationError("The selected sampler has no verified Draw Things preset mapping.")
    configuration = {
        "model": values["model"],
        "width": values["width"],
        "height": values["height"],
        "steps": values["steps"],
        "guidanceScale": values["guidance"],
        "seed": int(values["seed"]),
        "sampler": SAMPLER_TO_DRAW_THINGS[sampler],
        "loras": [
            {"file": item["identifier"], "mode": "all", "weight": item["weight"]} for item in values.get("loras", ())
        ],
    }
    if increment_seed is not None:
        configuration["dtflowIncrementSeed"] = increment_seed
    if video_shift is not None and is_video_model(values["model"]):
        options = AdvancedSettings(
            shift=video_shift.get("shift"),
            resolution_dependent_shift=video_shift.get("resolution_dependent_shift"),
        )
        if options.shift is not None:
            configuration["shift"] = options.shift
        if options.resolution_dependent_shift is not None:
            configuration["resolutionDependentShift"] = options.resolution_dependent_shift
    with _PRESET_WRITES:
        presets = list(load_presets(state))
        replacement = {"name": name, "configuration": configuration}
        for index, item in enumerate(presets):
            if item["name"] == name:
                # Editing supported DTFlow fields must not discard Draw Things fields DTFlow does not currently apply.
                merged_configuration = dict(item["configuration"])
                if "loras" in merged_configuration and "loras" not in apply_preset(item).applied:
                    configuration.pop("loras", None)
                merged_configuration.update(configuration)
                replacement = {**item, "name": name, "configuration": merged_configuration}
                presets[index] = replacement
                break
        else:
            presets.append(replacement)
        _atomic_json(preset_path(state), presets)


def update_preset_lora_names(state: Path, expected: dict, swaps: Mapping[str, str]) -> dict | None:
    """Update only LoRA filenames in the library entry that was actually opened."""
    if not swaps:
        return None
    configuration = expected["configuration"]
    loras = configuration["loras"]
    updated = [{**row, "file": swaps.get(row["file"], row["file"])} for row in loras]
    if updated == loras or len({row["file"] for row in updated}) != len(updated):
        return None
    replacement = {**expected, "configuration": {**configuration, "loras": updated}}
    with _PRESET_WRITES:
        presets = list(load_presets(state))
        for index, item in enumerate(presets):
            if item["name"] != expected["name"]:
                continue
            if item == replacement:
                return item  # a repeated load already saved this exact update
            if item != expected:
                return None
            presets[index] = replacement
            _atomic_json(preset_path(state), presets)
            return replacement
    return None


def apply_preset(preset: dict) -> PresetApplication:
    configuration = preset["configuration"]
    values = {}
    applied = []

    def take(key: str, target: str, kind):
        value = configuration.get(key)
        if type(value) is kind:
            values[target] = value
            applied.append(key)

    take("model", "model", str)
    if is_video_model(values.get("model", "")):
        shift = configuration.get("shift")
        if is_finite_number(shift) and VIDEO_SHIFT_MIN <= shift <= VIDEO_SHIFT_MAX:
            values["shift"] = float(shift)
            applied.append("shift")
        take("resolutionDependentShift", "resolution_dependent_shift", bool)
    take("width", "width", int)
    take("height", "height", int)
    take("steps", "steps", int)
    guidance = configuration.get("guidanceScale")
    if is_finite_number(guidance):
        values["guidance"] = float(guidance)
        applied.append("guidanceScale")
    seed = configuration.get("seed")
    if type(seed) is int and 0 <= seed <= 4294967295:
        values["seed"] = str(seed)
        applied.append("seed")
    take("dtflowIncrementSeed", "increment_seed", bool)
    sampler = configuration.get("sampler")
    if type(sampler) is int and sampler in SAMPLER_FROM_DRAW_THINGS:
        values["sampler"] = SAMPLER_FROM_DRAW_THINGS[sampler]
        applied.append("sampler")

    loras = []
    raw_loras = configuration.get("loras")
    if isinstance(raw_loras, list):
        all_supported = True
        for item in raw_loras:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("file"), str)
                or not item["file"].strip()
                or not is_finite_number(item.get("weight"))
                or item.get("mode", "all") != "all"
            ):
                all_supported = False
                break
            loras.append(LoRASelection(item["file"], float(item["weight"])))
        if all_supported:
            values["loras"] = tuple(loras)
            applied.append("loras")

    preserved = tuple(sorted(key for key in configuration if key not in applied))
    return PresetApplication(values, tuple(applied), preserved)
