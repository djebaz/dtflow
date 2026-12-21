# Current development status

## In review: LoRA Study refinement queues (#717; 2026-12-21)

Native Results proposes saved and missing variants, records explicit paused-queue or manual-command handoffs, and returns verified outputs to the same blind refinement. Dispatch, progress, retry and cancellation remain in Queues and the existing Activity Bar. Windows end-to-end acceptance remains separate.

## In review: LoRA Study Results and scope (#715; 2026-12-21)

Images → Analysis → LoRA Study reads the native vote history for evidence, filters and drill-down. LoRAs to test applies an explicit target and companion scope without deleting votes. Saved refinements can start from Results; missing-image, grid and boundary views do not dispatch. Standalone session files and existing star ratings remain independent.

## In review: native LoRA Study voting (#716; 2026-12-21)

Images → Analysis → LoRA Study reviews eligible saved images in Discovery and Refine, keeps native votes and Reveal state across restarts, and leaves standalone sessions alone. See the [handoff](guides/lora-study-implementation.md#716-voting-and-session-continuity) for the boundary with Results, the LoRA checklist and generation. Windows shortcut/smoke acceptance is separate from local offline tests.

## In review: LoRA Picker responsiveness (PR #713; 2026-12-20)

Generate, Queues and Workflows display compatible LoRA rows progressively and reuse a window-scoped single-weight cache; Queue multi-weight controls have a separate cache. Both populate from the full provider catalogue without mounting incompatible rows in the current view. The owner verified Windows reuse for both modes and Apply/Cancel behavior. See the [desktop guide](guides/desktop.md#lora-picker-loading-and-reuse) and [performance diagnostics](guides/development.md#lora-picker-performance-diagnostics) for behavior and measurement details.

## In review: manual video ratings (#710; 2026-12-20)

Saved clips use the existing Fidelity and Quality controls and share their Gallery output identity with the poster. Generate, Detail and F6 Rate accept clips, and Gallery filters include them without mixing video scores into still-image Analysis. See the [rating guide](guides/desktop.md#rate-a-saved-image-or-video); runtime acceptance uses saved clips and does not require generation.

## In preparation: 6.6.2 (2026-12-20)

[6.6.2 release notes](releases/v6.6.2.md) consolidate the merged video catalogue, LoRA browsing and metadata, Gallery framing, seed, dropdown and Logs changes through main commit `12aa0c7ca`. Version preparation does not establish a published release or acceptance of a Windows executable.

## In review: centralized LoRA descriptive metadata (#668, PR #675; 2026-12-06)

Phase 5 custom-asset refinement centralizes retained file/provider declarations and legacy training metadata in the existing asset SQLite database. Source-aware records, output-associated legacy migration and shared local readers preserve user edits and keep descriptive data advisory; public provider details, timestamped statistics and generation examples use separately retrievable JSON columns; conversion, provider requests and upload consent are unchanged. The [implementation contract](plans/2026-12-06-lora-descriptive-metadata.md) records bounds, field mapping, diagnostics and failure behavior. Static checks/imports are separate from CI, migration-fault/source-deletion scenarios and owner Windows acceptance, which remain unverified.

## In review: Civitai family browsing and download-only sources (#670, PR #671; 2026-12-05)

Downloads separates catalogue discovery from DTFlow converter support. Supported only, All and explicit OR-combined family choices share the existing search and download pipeline. The packaged 123-label catalogue maps to five converter-backed groups (22 aliases), nine browse-only groups (20 labels) and 81 individual browse-only choices. Unsupported conversion retains the verified raw source, without conversion or Auto-prepare; the conversion-oriented CLI contract is unchanged. See the [desktop guide](guides/desktop.md#downloads-and-auto-prepare-477-479-670), [family compatibility reference](architecture/lora-convert.md#civitai-family-compatibility-and-browsing-670) and [PR #671](https://github.com/djebaz/dtflow/pull/671) for mapping, review follow-ups and evidence. Static catalogue reconciliation and source inspection support the implementation; new alias conversion, adapter interchangeability and final-head Windows/CI acceptance are not established by those checks. Owner acceptance remains recorded in the PR.

## In review: F6 New during saved-image bursts (#665, PR #666; 2026-12-02)

Phase 8 Gallery refinement removes passive-refresh gating from available slideshow navigation, reuses one bounded head read during healthy New playback, and defers facet/hidden-view work until exit. Arrival and resume navigation use verified identities, with bounded pending arrivals rather than exhaustive delivery. The owner reports improved Windows playback; a sealed development log's final 30 presentations had a 1.724 s median display interval at 1.6 s dwell. [The implementation/evidence note](plans/2026-12-02-slideshow-burst-playback.md) separates that observation from final-head CI, concurrent-queue and wider regression acceptance.

## Published: 6.6.1 (2026-12-02)

[6.6.1](https://github.com/djebaz/dtflow/releases/tag/v6.6.1) is published after owner acceptance of the exact Windows executable built from `7a60ae665129896552e4de3cae2f5bf0809a6503`. Its [release notes](releases/v6.6.1.md) cover independent Fidelity and Quality ratings, slideshow Rate mode, rating filters, Analysis and descriptive Insights Overview, plus dependency and Actions maintenance. Build and publication evidence is recorded in [PR #663](https://github.com/djebaz/dtflow/pull/663); the [release plan](plans/2026-12-02-release-6.6.1.md) retains the preparation gates, not current pending release status. That executable's acceptance does not certify this new slideshow revision.

## Merged: descriptive Insights Overview (#661, PR #662; 2026-12-01)

Phase 8 Gallery refinement adds a scrollable Overview inside the existing Analysis view: observed LoRA weights, joint combinations, resolution/aspect-ratio alternatives, sampler/step evidence and guidance. The implementation reuses the rated scan, in-memory projections and exact Inspect/Back membership, without new persistence or predictive modeling. [The implementation plan](plans/2026-12-01-insights-overview.md) owns ranking rules, review corrections and evidence boundaries. Source/static checks are separate from CI, Windows smoke and packaged acceptance, which remain pending for the corrected head.

## Published: 6.6.0 (2026-11-27)

Merged scope through PR #647 is consolidated in the [6.6.0 notes](releases/v6.6.0.md): advanced generation settings (HiRes, seed mode, tiled decoding), Controlnet Canny, depth and segmentation, Constant LoRAs, generation throughput and startup responsiveness, and the next-100-releases forecast. GitHub lists 6.6.0 as published on 2026-11-27; that publication does not establish acceptance of a new 6.6.1 executable. Older release/feature entries below retain their historical evidence boundaries.

## Published: 6.5.5 (2026-11-25)

Merged scope through PR #618 is consolidated in the [6.5.5 notes](releases/v6.5.5.md): cloud-only LoRA discovery, Cross LoRA weights, preset and script limits, long-session and cancellation fixes and Krea 2 previews. [6.5.1](https://github.com/djebaz/dtflow/releases/tag/v6.5.1) is the published baseline; the 6.5.5 executable was smoke-accepted and published.

## Published: 6.5.1 (2026-11-25)

Merged scope through PR #600 is consolidated in the [6.5.1 notes](releases/v6.5.1.md): independent LoRA conversion and Prepare, LoRA and settings integrity, cancellation and restart reliability. [6.5.0](https://github.com/djebaz/dtflow/releases/tag/v6.5.0) is the published baseline; the 6.5.1 executable still needs Windows smoke acceptance before publication.

## Merged: independent LoRA conversion and Prepare (#548, PR #585; 2026-11-23)

Two conversion slots and three Prepare workers replace workflow-wide serialization. Short registry transactions coexist with live upload ownership; same-content/name leases protect retained bytes and receipts. Temporary contention visibly waits and resumes without new upload consent. Local offline evidence and the two retained legacy lock-exclusion assertions are recorded in the [implementation/evidence plan](plans/2026-11-23-lora-concurrency.md); packaged Windows and live DT+ checks remain unverified.

## Published: 6.5.0 (2026-11-23)

Merged scope through PR #583 is consolidated in the [6.5.0 notes](releases/v6.5.0.md): pose guidance/templates, video generation and playback, shared provider admission, Generate result grids, aggregate progress and responsiveness fixes. The owner requested the manual GitHub Actions build/draft path. [6.4.1](https://github.com/djebaz/dtflow/releases/tag/v6.4.1) remains the published baseline; the final 6.5.0 executable still needs Windows smoke acceptance and FFmpeg corresponding-source review before publication. See the [release audit](plans/2026-11-23-release-6.5.0.md). Earlier in-review headings below are historical feature evidence, not current PR status.

## In review: retained-LoRA table and catalogue responsiveness (#565, PR #581; 2026-11-23)

LoRA refreshes reuse cells/controls, batch column sizing and retain selection and eligible actions during bounded updates. Catalogue preparation remains asynchronous with one-turn selector publication. Family/format observations now reuse unchanged per-file fingerprints, and initial inspection waits for SDK preload. Owner Windows evidence at the earlier head supports unchanged-table navigation and switching during generation (largest gap 384 ms); final startup ordering/cache timings and full behavior acceptance remain pending. Generation/provider behavior stays unchanged. See the [implementation and evidence boundary](plans/2026-11-23-lora-table-responsiveness.md).

## In review: video receiving to disk and local encoder controls (#550)

DT+ video frames are received into a per-clip disk spool (original tensors, in order) without starting FFmpeg; after the stream ends the clip waits for a slot of the shared local-encoder limit, then FFmpeg encodes from the spool and muxes audio under that slot. Connection gets **Local video encoding**: max concurrent encoders (0 = Unlimited, default) and codec threads per encoder (0 = Auto, from the CPU count), saved in `settings.json`. The 1800 s deadline covers remote receiving only; the 10-clip admission lease is kept through encoding and saving; the spool reservation is 500 MiB per clip (an estimate, not a cap); item files are deleted on any normal failure. Successful `-encoders`/`-version` readiness checks are cached per process and tool pair. Static, CI and a short owner Windows smoke only; see the PR evidence.

## In review: bounded video queues (#546, PR #547; 2026-11-21)

Ordinary DT+ video items can be captured from Generate Repeat or the independent composer, retaining optional source bytes durably. The existing rolling dispatcher and Connection 1–100 default own concurrency; per-item phases use the existing table/activity bar and bounded item-keyed GUI relay. Shared resource admission, payload/process/disk policy and zero automatic video retries are implemented; **source/static checks are not Windows/provider acceptance**. All behavioral ACs, especially 2/5/10-clip resource/failure/Stop evidence, remain pending. See the [plan](plans/2026-11-21-video-queues.md) and [limits](guides/queues.md#video-resource-policy).

Updated 2026-11-21 for Queue pose editor PR #522; prior release/feature evidence below retains its recorded scope. [6.4.0](https://github.com/djebaz/dtflow/releases/tag/v6.4.0) is published. See [6.4.1 notes](releases/v6.4.1.md) and its [release audit](plans/2026-11-16-release-6.4.1.md) for the next release scope and build gates.

## Merged: video UX alignment (#540, PR #545; 2026-11-21)

Video controls reuse Generate's shared section-card design, 12 px body padding and one control row (Duration/readout left, cover-filled source thumbnail/red × badge right), without reserved blank warning height. Source/Width/Height hover and keyboard focus expose the live centered crop without replacing the result. Draft validation notifies Generate availability; second-pass progress uses only that pass's reported counts. The owner confirmed all PR ACs passed, with exact-head CI/Preview on `7f15b25f` before squash merge `39369d30`; that acceptance does not certify this subsequent video-queue change or a new packaged release. See the [desktop guide](guides/desktop.md#generate).

## Unreleased: Windows video packaging (#529, PR #533)

PR #533 supports five explicit Windows FFmpeg packaging choices: Gyan 8.1.2 Essentials (standalone CLI default, static); TAS-FFMPEG 8.1.2 (experimental shared DLLs); Unpins FFmpeg 8.1.2-1 (experimental multicall without GPU acceleration); imageio-ffmpeg 0.5.1 (FFmpeg 4.2.2 + Gyan ffprobe 8.1.2); and imageio-mini (default for the workflow, local builder and Windows source runs, same encoder + stripped ffmpeg-mini-win64 FFprobe 7.1). Each pins the publisher archive checksum and bundles the required `ffmpeg.exe` / `ffprobe.exe` paths with matching third-party notices and manifest checksums. Unpins uses two named copies of its single multicall EXE; no runtime application change is needed. Frozen video requests use only the bundled tools; Windows source runs use the same staged pinned provider (default imageio-mini, `tools/packaging/ffmpeg_bundle.py`, #549) and no longer use `PATH`; worker-side readiness checks and the existing no-console/encoding policy remain unchanged.

**Evidence status:** the owner triggered a successful Windows Actions build with Gyan on earlier PR head `d04f91a` (EXE 189,480,625 bytes); this is build evidence only, not a completed frozen generation/playback smoke. An owner-triggered TAS Actions build succeeded on `fb88392` (EXE 182,853,916 bytes, run `44881166356`), about 6.6 MB smaller than the earlier Gyan build, but neither is a controlled same-commit comparison. An Unpins Actions build succeeded at `e3ab45e` (EXE 201,977,106 bytes, run `44882530391`), larger than both Gyan and TAS. The imageio + Gyan probe build succeeded on `6f7524d` (EXE 174,997,706 bytes, [run 44883546323](https://github.com/djebaz/dtflow/actions/runs/44883546323)), the smallest measured so far. The imageio-mini Windows EXE built successfully on `9c5caf2` at **140,140,874 bytes** ([run 44884296087](https://github.com/djebaz/dtflow/actions/runs/44884296087)); the owner reported successful real video generation in that standalone EXE. Windows Actions now defaults to this provider; the independent CLI builder defaults to Gyan. Detailed Qt playback, stream/probe metadata and corresponding-source delivery still require itemized review. The owner reported functional frozen video generation; no local smoke or distribution audit was performed by the implementation agent. Public redistribution must satisfy the GPL's corresponding-source requirements; provenance URLs alone are insufficient. See [building](guides/building.md) and [PR #533](https://github.com/djebaz/dtflow/pull/533).

## Delivered since 6.4.0

- DT+ generation timelines, optional `-time` detail and one Echo per generation path; no measured generation-speed claim.
- Performance measurements require `-x -perf`, independently of ordinary developer logging and `-time` detail.
- Taller selected-LoRA list with per-row weights and consistent 0.05 wheel stepping.
- Queue concurrency follows Connection's DT+ default at each start; separate queue controls and stored queue/recipe limits no longer govern dispatch.
- Slideshow New direction shows arrivals next under Newest first sorting, then resumes forward playback.
- Downloads runs bounded stale staging/orphan-source cleanup once at startup, off Qt; failed/refused conversion sources remain retained. Civitai documentation now covers tokens, permissions, file retention and recorded acceptance boundaries.

## Merge preparation: Queue pose editing (#515, PR #522)

- The independent Queue composer exposes exact pose controls, a local worker-prepared map preview and explicit prepared-map replacement without changing Generate or saved queues/templates. The owner reports **“all works”**; supplied logs record eight succeeded cloud Queue items, and automatic CI/Preview passed on rebased code head `c22d8cd8`. Functional ACs are accepted on owner report plus source review, not exhaustive failure/DPI or independently attested packaged acceptance. Non-blocking source-reviewed UI/UX improvements are separately tracked in [#528](https://github.com/djebaz/dtflow/issues/528); no UI changes are added during merge preparation. See the [implementation/evidence plan](plans/2026-11-21-queue-pose-editor.md).

## Unreleased: desktop provider selection (#518, PR #519)

- Connection and Generate no longer offer Fake as a desktop provider. A saved Fake session restores without an active provider, requiring an explicit Local Draw Things or DT+ Cloud selection before generation. Fake remains supported by the CLI, tests and offline previews; saved results and backend registration are retained. Owner-reported manual acceptance and successful CI/Preview on PR #519 are not packaged Windows release acceptance.

## Unreleased: video generation POC (#521, PR #523)

- Throwaway CLI `tools/video_poc/video_poc.py` sends one paid DT+ video generation per call (LTX-2.3 and Wan 2.1 verified through it) and records response shape, timings and the MP4 check in `tmp/`. Owner-reported Windows runs: LTX with sound works, one start image is followed, several start images use only the first frame; storage option B (MP4 plus poster image) accepted. No product video support yet and no acceptance of deliberate error cases or larger sizes. See [the POC findings](research/2026-11-21-video-generation-poc.md).

## Unreleased: Controlnet mode (#503, PR #504)

- Generate Controlnet mode: Pose, Canny, Depth and Segmentation guidance on DT+ Cloud from a photograph (local YOLO26n-pose, OpenCV Canny, Depth Anything V2 Small or Inpaint YOLO segmentation) or a prepared map, for compatible text-to-image checkpoints by model family and implemented input type (FLUX.1 Union Pro 2.0 including Segmentation, SD 1.x official controls, SDXL Xinsir and official Canny/Depth); prior quality observations from #633 are documented, not admission gates; control force, apply from / to, person pick, Gallery Use settings restore. Union Pro 1.0 is retired from new desktop selections; saved records naming it are reported and need an explicit replacement (#635, PR #636; owner reports acceptance of AC-1–5 and AC-7, 2026-11-26; CI and representative Preview passed at code head `cd5db92`). Depth + HiRes investigation (#637) confirms an upstream source-level width/height resize reversal affecting native depth control injection and custom image conditioning (not the separate custom control-injection resize); actual DT+ deployment, failing request details and causal reproduction remain unknown. See [investigation](research/2026-11-27-controlnet-hires-axis.md). Provider quality is not an admission gate. Queueing a pose is implemented in PR #513 (#505), pending owner smoke and review.

## Unreleased: Controlnet pose queues (#505, PR #513)

- Images N, Repeat and Queue plans can retain one locally staged pose map and its DT+ Union control across individual single-image items. The queue dispatcher restores and verifies it before submission; Relaunch/Retry/Edit as new keep the pose evidence. No provider inference or owner acceptance was run by the agent.
- Review repairs correct Generate/Retry queue-behind argument and queue-ID handling. The owner-approved template extension saves bounded body-map bytes and exact controls from live or recorded poses, independent of source execution files; text-only v1 recipes remain supported. Template Save/Load stays local and never grants upload consent.
- Owner Windows/DT+ smoke reports Images N and Repeat → Add to queue preserve controls, but Prepare Queue / New queue plan reused defaults (0.70, Balanced, 0..1). The owner-selected follow-up explicitly refreshes only the pose map/controls through Use Generate settings for Controlnet's New queue plan action, preserving the Queue draft's base settings and configured variation rows; exact pose values are inspectable in the composer and item Parameters tooltip. AC-1 remains unchecked pending runtime retest; the smoke report did not identify the tested executable revision or prove provider-effective values. See [owner findings](https://github.com/djebaz/dtflow/pull/513#issuecomment-7051433713).
- **Pending validation:** owner Windows/DT+ smoke, saved-map failure/retry paths, and full CI. The owner requested updating AC-3 to permit inventory refresh and local durable map staging after scope checks, while preserving Start/Add-to-queue upload consent; its Must level and unchecked behavioral acceptance remain unchanged. See the [review-fix plan](plans/2026-11-20-pose-queue-review-fixes.md) for static evidence and limits.

## Unreleased: queue composer corrections (#507, PR #510)

- **Edit as new queue…** exposes and edits inherited Fixed LoRAs, excludes varying LoRAs from reconstructed legacy bases, and avoids carrying obsolete DT+ bindings into the new draft. **Add model** reads all known inventory families, not the Generate family's picker.
- Owner reports a successful smoke test and supplied Windows PowerShell output of **179 passed in 36.40s**. The test command, tested backend and executable identity were not provided; this is owner-reported evidence, not independent agent execution or final release acceptance. The Fixed LoRAs/weight-chip removal distinction is explicitly accepted by the owner.

## 6.4.0 foundations

- Civitai Downloads/Browse, exact version/file choices, saved filters, optional auto-prepare and managed provenance; bounded search streams do not promise global sort order.
- Managed multicore CPU q8p, DT+ storage/headroom/recovery, version-aware Prepare reuse, descriptive metadata and conversion/overlay reliability fixes.
- The published 6.4.0 EXE includes the refreshed component catalogue and required kmeans1d package data. Its artifact acceptance does not automatically validate a new executable.

## Unreleased: manual image ratings (#653, PR #658)

- Generate results and Images Detail offer two optional five-level segmented rating gauges per saved image, with number-row and keypad shortcuts. Images Detail places them in the bottom-right overlay. The existing execution database holds the values alongside the output identity. Windows keyboard and restart acceptance remain pending. See [desktop guidance](guides/desktop.md#rate-a-saved-image).

## Implemented phase map

| Area | Delivered foundations | Remaining boundary |
| --- | --- | --- |
| Backends, CLI and persistence | Fake/local/DT+, immutable resolved requests, durable queues/attempts, receipts and shared diagnostics. | Wider protocol/media compatibility and remote cancellation are not universal guarantees. |
| Qt, planning and Images | Shared forms/theme, independent drafts, queue planning, Grid/List/Detail, presets, export, snapshots, slideshow and guarded removal. | Windows/DPI, cache budgets, startup performance and platform mappings retain their scoped evidence. |
| Image operations and Workflows | Immutable inputs, local detectors, inpainting, consent-based model provisioning and resumable per-branch workflow execution. | No universal model/control support or stock ComfyUI runtime compatibility. |
| Scripts | Native library/editor/setup, durable linked child execution and bounded batch slots. | Broader samples, virtual pixels/masks and detection/guidance retain existing issue ownership. |

## Current validation and release gate

- Feature PRs record scoped owner Windows/DT+ smoke and Linux offline checks; the release audit identifies their scope. No final-release full-suite result is inferred from those earlier runs.
- The 6.4.0 owner suite (700 passed, 3 skipped) and Fast previews (31/31) are historical evidence for that release, not 6.4.1 results.
- 6.4.1 used the owner-run local Windows build path. The owner has now requested Actions for the 6.5.0 build/draft; clean artifact identity/checksum/manifest and owner acceptance remain required before publication.

## Remaining hardening and compatibility

- Advanced scheduling/fairness, broader verified image/cloud/media operations, script sample coverage and mixer acceptance remain separately scoped.
- Logs #106 memory/byte budgets and #107 fault/native/storage/policy/DPI acceptance remain open; export admission is not full budget compliance. Platform #77, gallery #88 and startup/package #169/#170 retain existing ownership.
- Execution schema remains 9; LoRA asset registry remains 6. Back up complete state and outputs; unsupported registries are refused rather than reset. Queue template database schema remains 1, with text-only recipe v1 and pose recipe v2. Restore a pre-upgrade backup for downgrade.
- No simultaneous Windows/WSL SQLite writers, silent provider/account switch, implicit upload consent or uncertain-work replay. Manual Retry can submit a new billable request; existing bounded automatic retry semantics remain unchanged.
- Older-CPU source observations do not establish compatibility of a new packaged executable. Follow [releasing](guides/releasing.md) and [building](guides/building.md) for artifact acceptance.

