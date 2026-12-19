# Unreleased

Changes through 6.6.1 are consolidated in [DTFlow 6.6.1](v6.6.1.md). The published GitHub release and its artifact identity establish availability.

## Highlights

## Added

- Try ChronoEdit 14B from Generate with one start image and per-run confirmation. Choose a short 5- or 29-frame edit. ChronoEdit remains unverified on DT+, and probes cannot run in queues.
- The Video model filter includes admitted checkpoints without **Include niche models**. FusionX T2V has a starting suggestion of 8 steps, UniPC Trailing and guidance 1; individual quantizations may behave differently.

- Video generation exposes **Shift** and **Auto Shift** below Sampler. Leave them unchanged to use the checkpoint defaults, or turn off Auto Shift to use a fixed value. Named video presets remember both controls.

- Plan a LoRA refinement grid at weights 0, 0.2, 0.5, 0.8, and 1. The pilot reuses exact-context images and sends only missing weights in one confirmed DT+ queue.

- Private LoRA Discovery voting supports multi-image pass/fail answers: Ctrl+click or 1–4 toggles images, and Enter confirms the current question. Results separates this evidence from legacy preferences and controlled refinement (#690).

- The private [LoRA stack pilot](../../tools/lora-stack-pilot.md#results) shows overlapping prompt-match and target-effect bands. Soft discovery halos suggest weights worth a closer look; blind two-question refinement confirms which tested weights pass both criteria in the same context (#687). Generate missing images in a DT+ batch with an inline confirmation and a loading indicator, see which images were saved or failed, and vote as soon as the pair is ready. Copyable commands remain available as a fallback. Open **Batch history** from Results to inspect generation progress, cancel active batches, or remove finished batches from the list without deleting their images, votes, or records. Retry eligible failed images individually, as a pair, or by batch without regenerating saved images. Retry also resumes the original queue, with its original request IDs, if no image in that batch was sent. The pilot shows live generation steps when available, explains DT+ LoRA storage failures, and offers opt-in diagnostics in `./logs/` (#688). Results can also group cards by the next useful action, with ready votes first, or show an alphabetical list with group badges. The pilot remembers the selected order across restarts.

- Browse Civitai cards offer read-only LoRA Details before and after download. Example thumbnails sit beside their own prompts and settings, with expandable prompt previews and full settings values on hover, and photos without settings share a compact grid. Details can fill in missing settings from Civitai when you open it or switch versions, without downloading the LoRA or changing your download selection (#677, iteration 2).

- Retain LoRA source descriptions, file-declared metadata and Civitai model/version descriptions locally, separately from your saved trigger words. Open the Civitai page from a family pill in Downloads or from Edit metadata when a saved source is available. Existing training metadata moves safely into the asset database; original source files are not needed to read migrated information (#668). Descriptions, tags, public model/version statistics and available example generation metadata from existing Civitai responses are stored in separate JSON columns; richer provider file, training and example-generation declarations are captured, including a best-effort exact-version metadata request after an explicitly requested download when not already resolved. No automatic refresh or historical backfill.

- Sort the shared LoRA picker by name ascending/descending or latest successful preparation/update newest/oldest first; remember the choice application-wide without changing effective LoRA execution order (#672).

- Downloads can browse all Civitai LoRA families, not only those with DTFlow converters. Related model variants share browsing groups where appropriate; exact version/file choices remain available. Unsupported CKPT conversion no longer prevents downloading and retaining the original safetensors file (#670).

## Changed

- Generate supports all bundled LTX-2 and LTX-2.3 checkpoints for text-to-video, plus single-checkpoint Wan text-to-video models, including FusionX and SkyReels v2. FusionX I2V and SkyReels v2 I2V support normal Generate and Queues with one required start image, as does the verified Wan 2.1 14B I2V 480p Q8P. LTX-2.3 Distilled 1.1 Q8P and Distilled Q6P also accept an optional start image when listed by DT+. Catalogue admission does not imply a verified DT+ run for every quantization (#532).

- **Live** in Logs automatically follows the current session when you open it. Scroll back to the top of the newest page or click **Refresh** to resume following. Older sessions stay in manual-refresh mode (#704).

- Generate now repeats a fixed seed across Images and Quick Repeat by default. Enable **Increment seed per item** under Seed for successive seeds. Named presets remember their own choice; seed 0 and the independent Queues composer keep their existing behavior (#698).

- Images Detail keeps your zoom and framing as you browse. Switching between Cover, 100%, and Custom keeps the relative scroll position, while the mouse wheel zooms around the cursor. Fit recenters the image temporarily; leaving it brings back your framing (#699).

- The LoRA pilot can persist a searchable checklist of LoRAs to test. Excluded LoRAs remove their stacks from Discovery and Refine and their prior votes from active calculations, without deleting evidence.

- Discovery explores diverse LoRAs, companion stacks and image contexts before repeating a subject, using informative blind evidence to guide priorities. Stack comparisons prioritize saved one- and two-LoRA removals over additions and swaps. Ranking refreshes in the background after batches of five completed comparisons, preserving opened cases and the next five prepared slots. Previously opened comparisons retain their original comparison kind, shared stack and answers even if candidate selection changes. Seed, sampler and canvas dimensions no longer split comparable saved images in Discovery or fixed-stack Refine. Startup reuses ranking reasons and reports separate scan, case selection and queue preparation timings (#694).

- Discovery and Refine only select stacks with every LoRA at 1.0 or below, including fixed companions. Refine checks explicit 0, fixed anchors 0.5 and 1, and at least one low (0.2–0.3) and high (0.7–0.8) weight. Only missing images enter one confirmed concurrent DT+ queue. If no weight passes both criteria after coverage, Refine stops proposing generation. The effect question identifies the zero control without revealing positive weights. Prior votes and batch records are retained.

- The LoRA pilot only proposes new refinement generations for weight gaps of at least 0.08. When eligible, adaptive proposals prefer 0.2 and 0.8 over 0.25 and 0.75. Closer comparisons still work with saved images.

- Pilot debug logs include DTFlow queue dispatch validation. A missing cloud API key is identified without recording its value.

- LoRA prompt hints in Generate, Queues and Workflows use native full-width, collapsed-by-default accordion headers (only one open at a time), with locally retained descriptions, distinct trigger/tag declarations and text-only generation examples loaded on expansion. In Generate, explicit per-field actions apply representable example prompts and generation settings without submitting; other fields, selections and weights remain unchanged (#677, iteration 1).

- Add advisory model-specific SD 1.x suggestions for seven established checkpoints, shared across quantizations. Retain existing family defaults and CyberRealistic's prior derived-description eligibility. No new UI messages.

- Downloads family filters distinguish Supported only, All and individual OR-combined choices. Blue and grey tags identify converter support, not Draw Things model compatibility. Auto-prepare applies only to eligible conversions and shows the eligible selection count.

- Faster manual image rating shortcuts: 1–5 for Fidelity and 7/8/9 for Quality scores 1/3/5. All five Quality levels remain available with the mouse; 6 sets both ratings to 5/5 and 0 sets both to 1/5.

## Fixed

- Connection, Generate, Browse Civitai and Images share standard and compact dropdown sizing, while Browse filters and Gallery Detail fit their labels to the space Qt actually gives the text (#702).

- Use a meaningful final Civitai download filename for new LoRA short names, including Downloads Auto-prepare. Fall back to API or model/version metadata without additional download requests or renaming existing assets. Preserve all meaningful normalized name tokens when they fit within 20 characters instead of shortening to two words (#676).

- Expand the default SD 1.x checkpoint catalogue with 16 existing representative entries, including SD 1.5, DreamShaper, Realistic Vision and Juggernaut Reborn. Correct eight misclassified niche checkpoints using exact published Draw Things architecture metadata (SkyReels Hunyuan Video, AnimateLCM SVD and Artsy Vibe FLUX.1). Catalogue tiers do not establish provider availability.

- F6 New can advance available images while passive gallery refresh runs. During healthy live playback it reuses bounded head records instead of repeating full page/facet work, keeps arrival navigation identity-based and rebuilds hidden gallery views on exit. Pending arrivals are bounded, so some may be skipped during large bursts; saved outputs remain available. No generation or queue settings change.

## Upgrade and compatibility

- LoRA descriptive metadata is imported once from the legacy index into SQLite. If you run an older DTFlow build afterward, new descriptive metadata that it writes only to the index will not be imported automatically. Use the upgraded build for further LoRA preparation.

## Validations checklist

## Release audit

- PRs: #664, #666, #671, #673, #674, #675, #687, #704.
- Scope: Changes since 6.6.1: rating shortcuts, bounded F6 New playback, expanded Civitai browsing, SD 1.x catalogue/profile corrections, chronological LoRA picker sorting, centralized descriptive LoRA metadata with legacy migration, and discovery estimates, blind refinement, and DT+ generation with progress and manual retries in the private LoRA stack pilot, and Live following for the current Logs session.
