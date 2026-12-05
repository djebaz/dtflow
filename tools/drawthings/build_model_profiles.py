"""Generate src/dtflow/resources/catalogue/model_profiles.json from Draw Things' community configs.json.

Usage: uv run python tools/drawthings/build_model_profiles.py [configs.json] [output.json]

Per-checkpoint settings (recommended sampler, steps, guidance, shift and version-specific fields) are copied from the
official presets. Compatible-sampler lists are inferred from the sampler family the presets use (flow models use the
Trailing samplers, older epsilon models do not); they are not Draw Things evidence and are marked as such.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "src"))

from dtflow.core.model_profiles import model_key  # noqa: E402

SOURCE = ROOT / "src" / "dtflow" / "resources" / "presets" / "draw_things_configs.json"
TARGET = ROOT / "src" / "dtflow" / "resources" / "catalogue" / "model_profiles.json"

# Draw Things sampler enum order (drawthings-py generated SamplerType).
SAMPLERS = (
    "dpmpp_2m_karras euler_a ddim plms dpmpp_sde_karras unipc lcm euler_a_substep dpmpp_sde_substep tcd "
    "euler_a_trailing dpmpp_sde_trailing dpmpp_2m_ays euler_a_ays dpmpp_sde_ays dpmpp_2m_trailing "
    "ddim_trailing unipc_trailing unipc_ays tcd_trailing"
).split()
FLOW_SAMPLERS = [x for x in SAMPLERS if x.endswith("_trailing")]
EPSILON_SAMPLERS = [x for x in SAMPLERS if not x.endswith("_trailing")]
# Fields that change how a model is run beyond DTFlow's own request fields; GenConfig keyword names.
EXTRAS = {
    "shift": "shift",
    "resolutionDependentShift": "resolution_dependent_shift",
    "guidanceEmbed": "guidance_embed",
    "speedUpWithGuidanceEmbed": "speed_up_with_guidance_embed",
    "t5TextEncoder": "t5_text_encoder",
    "clipSkip": "clip_skip",
    "teaCacheThreshold": "tea_cache_threshold",
    "teaCacheStart": "tea_cache_start",
    "teaCacheEnd": "tea_cache_end",
    "teaCacheMaxSkipSteps": "tea_cache_max_skip_steps",
}


def catalogue_families() -> dict[str, str]:
    families: dict[str, str] = {}
    for name in ("Models_prime.json", "Models_niche.json"):
        for item in json.loads((ROOT / "src/dtflow/resources/catalogue" / name).read_text(encoding="utf-8")):
            families[item["file"]] = item["base_model"]
    return families


def profile(preset: dict) -> dict:
    configuration = preset["configuration"]
    sampler = SAMPLERS[configuration["sampler"]]
    return {
        "name": preset["name"],
        "sampler": sampler,
        "steps": configuration["steps"],
        "guidance": configuration["guidanceScale"],
        # Epsilon models (SD 1.x/SDXL) run on the library defaults today; only flow models need extra fields.
        "extras": {EXTRAS[k]: v for k, v in configuration.items() if k in EXTRAS and sampler.endswith("_trailing")},
        "samplers": FLOW_SAMPLERS if sampler.endswith("_trailing") else EPSILON_SAMPLERS,
    }


# PixelWave Schnell 04 has no upstream preset; use the matching Schnell schedule,
# not the generic FLUX Dev family default. An exact upstream preset wins.
PROFILE_ALIASES = {"pixelwave_flux_1_schnell_04": "flux_1_schnell"}

# Advisory checkpoint defaults; upstream presets take precedence.
# Evidence: devdocs/guides/desktop.md, SD 1.x suggested defaults.
SD1_SUGGESTIONS = {
    "counterfeit_v3.0": ("Counterfeit V3.0", 24, 9, "dpmpp_2m_karras"),
    "deliberate_v2": ("Deliberate V2", 20, 7, "dpmpp_2m_karras"),
    "dreamshaper_v8": ("DreamShaper V8", 25, 5, "dpmpp_2m_ays"),
    "juggernaut_reborn": ("Juggernaut Reborn", 35, 7, "dpmpp_2m_karras"),
    "majicmix_realistic_v7": ("MajicMIX Realistic V7", 30, 5, "euler_a"),
    "realistic_vision_v5.1": ("Realistic Vision V5.1", 16, 5, "dpmpp_2m_karras"),
    "rev_animated_v1.22": ("Rev Animated V1.2.2", 30, 8.5, "dpmpp_2m_karras"),
}


def build(source: Path) -> dict:
    catalogue = catalogue_families()
    models: dict[str, dict] = {}
    families: dict[str, dict] = {}
    for preset in json.loads(source.read_text(encoding="utf-8")):
        file = preset["configuration"]["model"]
        entry = profile(preset)
        # Variant presets (Lightning, Turbo adapters) share a checkpoint; the plain preset describes the checkpoint.
        if " with " not in preset["name"]:
            models.setdefault(model_key(file), entry)
            keys = {preset.get("version")}
            if "SkyReels" not in preset["name"] and catalogue.get(file) not in (None, "unknown"):
                keys.add(catalogue[file])
            if not any(word in preset["name"] for word in ("Fill", "Edit")):
                for key in keys - {None}:
                    # The family default is its fullest (most-steps) preset: Flux 1 dev, not the 4-step schnell.
                    if key not in families or entry["steps"] > families[key]["steps"]:
                        families[key] = entry
    for alias, original in PROFILE_ALIASES.items():
        if original in models:
            models.setdefault(alias, models[original])
    for key, (name, steps, guidance, sampler) in SD1_SUGGESTIONS.items():
        models.setdefault(
            key,
            {
                "name": name,
                "sampler": sampler,
                "steps": steps,
                "guidance": guidance,
                "extras": {},
                "samplers": EPSILON_SAMPLERS,
            },
        )
    return {
        "schema": "dtflow.model-profiles",
        "version": 1,
        "source": "Draw Things community configs.json plus documented DTFlow SD 1.x suggestions",
        "samplers_inferred": True,
        "families": dict(sorted(families.items())),
        "models": dict(sorted(models.items())),
    }


def main(argv: list[str]) -> int:
    source = Path(argv[1]) if len(argv) > 1 else SOURCE
    target = Path(argv[2]) if len(argv) > 2 else TARGET
    document = build(source)
    target.write_text(json.dumps(document, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {target}: {len(document['models'])} models, {len(document['families'])} families")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
