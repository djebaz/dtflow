# Unreleased

Changes through 6.6.1 are consolidated in [DTFlow 6.6.1](v6.6.1.md). The published GitHub release and its artifact identity establish availability.

## Highlights

## Added

- Sort the shared LoRA picker by name ascending/descending or latest successful preparation/update newest/oldest first; remember the choice application-wide without changing effective LoRA execution order (#672).

- Downloads can browse all Civitai LoRA families, not only those with DTFlow converters. Related model variants share browsing groups where appropriate; exact version/file choices remain available. Unsupported CKPT conversion no longer prevents downloading and retaining the original safetensors file (#670).

## Changed

- Add advisory model-specific SD 1.x suggestions for seven established checkpoints, shared across quantizations. Retain existing family defaults and CyberRealistic's prior derived-description eligibility. No new UI messages.

- Downloads family filters distinguish Supported only, All and individual OR-combined choices. Blue and grey tags identify converter support, not Draw Things model compatibility. Auto-prepare applies only to eligible conversions and shows the eligible selection count.

- Faster manual image rating shortcuts: 1–5 for Fidelity and 7/8/9 for Quality scores 1/3/5. All five Quality levels remain available with the mouse; 6 sets both ratings to 5/5 and 0 sets both to 1/5.

## Fixed

- Expand the default SD 1.x checkpoint catalogue with 16 existing representative entries, including SD 1.5, DreamShaper, Realistic Vision and Juggernaut Reborn. Correct eight misclassified niche checkpoints using exact published Draw Things architecture metadata (SkyReels Hunyuan Video, AnimateLCM SVD and Artsy Vibe FLUX.1). Catalogue tiers do not establish provider availability.

- F6 New can advance available images while passive gallery refresh runs. During healthy live playback it reuses bounded head records instead of repeating full page/facet work, keeps arrival navigation identity-based and rebuilds hidden gallery views on exit. Pending arrivals are bounded, so some may be skipped during large bursts; saved outputs remain available. No generation or queue settings change.

## Upgrade and compatibility

## Validations checklist

## Release audit

- PRs: #664, #666.
- Scope: Changes since 6.6.1: faster manual rating shortcuts and responsive, bounded F6 New playback with focused opt-in diagnostics.
