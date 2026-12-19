"""Video generation rules as data: families, frame counts, sizes, playback fps, audio rate and profile defaults.

Pure functions, no I/O besides the bundled profile dataset. Values come from the video POC runs on DT+
(``devdocs/research/2026-11-21-video-generation-poc.md``); a new family adds a row to ``FAMILIES``, not a code branch.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from dtflow.core.model_profiles import ModelProfile, profile_for
from dtflow.core.models import ValidationError


@dataclass(frozen=True, slots=True)
class VideoFamily:
    """One video family: the frame-count rule ``step * k + 1`` and the DTFlow-side playback data (not on the wire)."""

    prefix: str
    label: str
    frame_step: int
    default_frames: int
    fps: int
    audio_rate: int | None  # Hz of the audio tensor DT+ sends, None when the family has no audio
    default_size: tuple[int, int]


# Longest prefix first: the first matching row wins.
FAMILIES: tuple[VideoFamily, ...] = (
    VideoFamily("ltx_2.3", "LTX-2.3", 8, 121, 25, 48000, (320, 320)),
    VideoFamily("ltx_2", "LTX-2", 8, 121, 25, 24000, (320, 320)),
    VideoFamily("ltx", "LTX", 8, 121, 25, 24000, (320, 320)),
    # Recognize the catalogue model as video without admitting its image-edit request path.
    VideoFamily("chronoedit_14b", "ChronoEdit", 4, 29, 16, None, (480, 320)),
    VideoFamily("skyreels_v2_", "SkyReels v2", 4, 81, 24, None, (480, 320)),
    VideoFamily("wan_v2.2", "Wan 2.2", 4, 81, 24, None, (480, 320)),
    VideoFamily("wan_v2.1", "Wan 2.1", 4, 81, 16, None, (480, 320)),
    VideoFamily("wan", "Wan", 4, 81, 16, None, (480, 320)),
)

MIN_FRAMES = 9
CHRONOEDIT_FRAMES = (5, 29)
CHRONOEDIT_PROBES = frozenset({"chronoedit_14b_q6p_svd.ckpt", "chronoedit_14b_q8p.ckpt"})
START_IMAGE_PROBES = dict.fromkeys(CHRONOEDIT_PROBES, "chronoedit-catalogue-probe")
# Owner-approved for normal dispatch, without claiming DT+ smoke evidence.
CATALOGUE_START_IMAGE_MODELS = frozenset(
    {
        "skyreels_v2_i2v_1.3b_540p_f16.ckpt",
        "skyreels_v2_i2v_1.3b_540p_q8p.ckpt",
        "skyreels_v2_i2v_14b_540p_q6p_svd.ckpt",
        "skyreels_v2_i2v_14b_540p_q8p.ckpt",
        "skyreels_v2_i2v_14b_720p_q6p_svd.ckpt",
        "skyreels_v2_i2v_14b_720p_q8p.ckpt",
        "wan_2.1_14b_i2v_fusionx_q6p_svd.ckpt",
    }
)
# Safety ceiling for an exact admitted checkpoint, not a recommended or tested length: it only stops a mistyped
# duration from sending an enormous paid request. DT+ LTX-2.3 clips of 297 and 401 frames are confirmed by owner logs
# (low resolution, #538) and the owner has made clips of more than 700 frames. The ceiling is 60 s at the 25 FPS
# playback rate.
# Checkpoints without an entry keep the conservative default.
DEFAULT_MAX_FRAMES = 361
MAX_FRAMES_BY_MODEL = {
    "ltx_2.3_22b_distilled_1.1_q6p.ckpt": 1500,
    "ltx_2.3_22b_distilled_q8p.ckpt": 1500,
}
# These built-in LTX variants need to be listed by DT+ for start-image requests; no community override is bundled.
INVENTORY_START_IMAGE_MODELS = frozenset(
    {
        "ltx_2.3_22b_distilled_1.1_q8p.ckpt",
        "ltx_2.3_22b_distilled_q6p.ckpt",
    }
)
# Longest length with a confirmed owner log; shown nowhere as a limit.
VERIFIED_FRAMES = 401
# Catalogue admission is not DT+ verification. Wan 2.2 A14B expert pairs still need refiner wiring.
# Start-image support is gated separately to checkpoint evidence or an explicit ChronoEdit probe.
SUPPORTED_VIDEO_MODELS = (
    frozenset(START_IMAGE_PROBES)
    | CATALOGUE_START_IMAGE_MODELS
    | frozenset(
        {
            "ltx_2.3_22b_dev_f16.ckpt",
            "ltx_2.3_22b_dev_q6p.ckpt",
            "ltx_2.3_22b_dev_q8p.ckpt",
            "ltx_2.3_22b_distilled_1.1_f16.ckpt",
            "ltx_2.3_22b_distilled_1.1_q6p.ckpt",
            "ltx_2.3_22b_distilled_1.1_q8p.ckpt",
            "ltx_2.3_22b_distilled_f16.ckpt",
            "ltx_2.3_22b_distilled_q6p.ckpt",
            "ltx_2.3_22b_distilled_q8p.ckpt",
            "ltx_2_19b_dev_q6p.ckpt",
            "ltx_2_19b_dev_q8p.ckpt",
            "ltx_2_19b_distilled_q6p.ckpt",
            "ltx_2_19b_distilled_q8p.ckpt",
            "skyreels_v2_t2v_14b_540p_q6p_svd.ckpt",
            "skyreels_v2_t2v_14b_540p_q8p.ckpt",
            "skyreels_v2_t2v_14b_720p_q6p_svd.ckpt",
            "skyreels_v2_t2v_14b_720p_q8p.ckpt",
            "wan_2.1_14b_i2v_fusionx_q8p.ckpt",
            "wan_2.1_14b_t2v_fusionx_q6p_svd.ckpt",
            "wan_2.1_14b_t2v_fusionx_q8p.ckpt",
            "wan_v2.1_1.3b_480p_f16.ckpt",
            "wan_v2.1_1.3b_480p_q8p.ckpt",
            "wan_v2.1_1.3b_vace_480p_f16.ckpt",
            "wan_v2.1_1.3b_vace_480p_q8p.ckpt",
            "wan_v2.1_14b_720p_f16.ckpt",
            "wan_v2.1_14b_720p_q5p_svd.ckpt",
            "wan_v2.1_14b_720p_q6p_svd.ckpt",
            "wan_v2.1_14b_720p_q8p.ckpt",
            "wan_v2.1_14b_i2v_480p_q8p.ckpt",
            "wan_v2.1_14b_vace_720p_f16.ckpt",
            "wan_v2.1_14b_vace_720p_q8p.ckpt",
            "wan_v2.2_5b_ti2v_f16.ckpt",
            "wan_v2.2_5b_ti2v_q8p.ckpt",
        }
    )
)
START_IMAGE_REQUIRED = (
    frozenset(START_IMAGE_PROBES)
    | CATALOGUE_START_IMAGE_MODELS
    | frozenset({"wan_v2.1_14b_i2v_480p_q8p.ckpt", "wan_2.1_14b_i2v_fusionx_q8p.ckpt"})
)
START_IMAGE_EVIDENCE = {
    "ltx_2.3_22b_distilled_1.1_q6p.ckpt": "video-poc-523",
    "ltx_2.3_22b_distilled_q8p.ckpt": "video-windows-527",
    "wan_v2.1_14b_i2v_480p_q8p.ckpt": "video-poc-523",
    "wan_2.1_14b_i2v_fusionx_q8p.ckpt": "fusionx-i2v-owner-smoke-708",
}
# Real runs took up to 243 s at small sizes; the image default of 600 s is not enough for a bigger clip.
VIDEO_TOTAL_TIMEOUT = 1800.0


def family_of(model_id: str) -> VideoFamily | None:
    name = model_id.lower()
    return next((row for row in FAMILIES if name.startswith(row.prefix)), None)


def is_video_model(model_id: str) -> bool:
    """Recognize a video checkpoint even when this production slice cannot dispatch it."""
    return family_of(model_id) is not None


def supported_video_model(model_id: str) -> bool:
    return model_id in SUPPORTED_VIDEO_MODELS


def accepts_start_image(model_id: str) -> bool:
    return (
        model_id in START_IMAGE_EVIDENCE
        or model_id in START_IMAGE_PROBES
        or model_id in CATALOGUE_START_IMAGE_MODELS
        or model_id in INVENTORY_START_IMAGE_MODELS
    )


def requires_start_image(model_id: str) -> bool:
    return model_id in START_IMAGE_REQUIRED


def snap_side(value: int) -> int:
    """Nearest multiple of 64 (ties go up), kept inside 128..2048."""
    return min(2048, max(128, (value + 32) // 64 * 64))


def max_frames(model_id: str) -> int:
    """The largest frame count accepted for this exact checkpoint (a safety ceiling, see ``MAX_FRAMES_BY_MODEL``)."""
    if model_id in CHRONOEDIT_PROBES:
        return CHRONOEDIT_FRAMES[-1]
    return MAX_FRAMES_BY_MODEL.get(model_id, DEFAULT_MAX_FRAMES)


def valid_frames(model_id: str, frames: int) -> int:
    """The nearest count the family's rule allows (rounded down, never below the minimum); unknown families keep it."""
    family = family_of(model_id)
    if family is None:
        return frames
    if model_id in CHRONOEDIT_PROBES:
        return CHRONOEDIT_FRAMES[-1] if frames >= CHRONOEDIT_FRAMES[-1] else CHRONOEDIT_FRAMES[0]
    frames = max(MIN_FRAMES, min(max_frames(model_id), frames))
    return (frames - 1) // family.frame_step * family.frame_step + 1


def frames_for_duration(model_id: str, seconds: float) -> int:
    """The valid frame count for a requested duration: the playback rate times the seconds, rounded down to the
    family's frame rule. The same function feeds the displayed value and the submitted request."""
    fps = playback_fps(model_id)
    if model_id in CHRONOEDIT_PROBES and seconds >= round(CHRONOEDIT_FRAMES[-1] / fps, 2):
        return CHRONOEDIT_FRAMES[-1]
    return valid_frames(model_id, int(seconds * fps + 1e-6))


def duration_limits(model_id: str) -> tuple[float, float]:
    """The shortest and longest duration (seconds) the frame bounds allow at the model's playback rate."""
    fps = playback_fps(model_id)
    minimum = CHRONOEDIT_FRAMES[0] if model_id in CHRONOEDIT_PROBES else MIN_FRAMES
    return minimum / fps, max_frames(model_id) / fps


def effective_text(model_id: str, seconds: float) -> str:
    """``10.00 s requested → 9.96 s · 249 frames · 25 FPS``; the requested part only when the value is adjusted."""
    frames = frames_for_duration(model_id, seconds)
    effective = duration_seconds(model_id, frames)
    shown = f"{effective:.2f} s · {frames} frames · {playback_fps(model_id)} FPS"
    return shown if abs(effective - seconds) < 0.005 else f"{seconds:.2f} s requested → {shown}"


def frame_problem(model_id: str, frames: int) -> str | None:
    family = family_of(model_id)
    if family is None:
        return None
    if model_id in CHRONOEDIT_PROBES:
        return None if frames in CHRONOEDIT_FRAMES else "ChronoEdit supports 5 or 29 frames in this probe."
    if not MIN_FRAMES <= frames <= max_frames(model_id):
        return f"frames must be in {MIN_FRAMES}..{max_frames(model_id)}."
    if (frames - 1) % family.frame_step:
        return f"{family.label} needs {family.frame_step}k+1 frames (for example {valid_frames(model_id, frames)})."
    return None


def playback_fps(model_id: str) -> int:
    family = family_of(model_id)
    return family.fps if family else 30


def audio_rate(model_id: str) -> int | None:
    family = family_of(model_id)
    return family.audio_rate if family else None


def duration_seconds(model_id: str, frames: int) -> float:
    return frames / playback_fps(model_id)


def duration_text(seconds: float) -> str:
    return f"{seconds:.1f} s" if seconds < 60 else f"{int(seconds // 60)}:{int(seconds % 60):02d}"


def profile_candidates(model_id: str) -> list[str]:
    """The file itself, then without a ``_1.1`` style build tag (the profile dataset has no such entries)."""
    stripped = re.sub(r"_\d+\.\d+(?=_(?:q\d|f16|f32|bf16))", "", model_id)
    return [model_id] if stripped == model_id else [model_id, stripped]


def video_profile(model_id: str) -> ModelProfile | None:
    """The model's own profile (exact entry first); never a profile of another family."""
    for candidate in profile_candidates(model_id):
        profile = profile_for(candidate)
        if profile is not None:
            return profile
    return None


def video_shift(model_id: str) -> float | None:
    profile = video_profile(model_id)
    value = dict(profile.extras).get("shift") if profile else None
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def check_request_fields(model_id: str, frames: int, start_image: str | None) -> None:
    """Request validation shared by the request model: frame rule and start-image support."""
    if not supported_video_model(model_id):
        raise ValidationError("This checkpoint is not supported for video generation.")
    problem = frame_problem(model_id, frames)
    if problem:
        raise ValidationError(f"num_frames: {problem}")
    if start_image is None and requires_start_image(model_id):
        raise ValidationError("This video model requires a start image.")
    if start_image is not None and not accepts_start_image(model_id):
        raise ValidationError("This video model is not verified for a start image; use text-to-video.")


def clip_summary(request: dict) -> tuple[str, str] | None:
    """``(duration, details)`` for a recorded request dict that is a video, else None (images stay unchanged)."""
    frames, model = request.get("num_frames"), request.get("model_id")
    if type(frames) is not int or not isinstance(model, str):
        return None
    seconds = duration_seconds(model, frames)
    sound = "with sound" if audio_rate(model) else "no sound"
    return duration_text(seconds), f"{duration_text(seconds)} · {playback_fps(model)} fps · {frames} frames · {sound}"
