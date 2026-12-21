# Runtime and test evidence layout

Video queues retain original start-image bytes under `<state>/inputs/video/<sha256>.source` through `persistence/video_inputs.py`, not cache. Explicit capture verifies bounded source bytes, writes and fsyncs a unique same-directory pending file, then atomically replaces the final entry; an existing verified identical entry is reused. Capture may repair a damaged copy only from newly verified bytes with the exact same digest. Redirected paths refuse; execution/manual Retry verify the retained digest and never repair it automatically. Queue authoring/execution paths bind to that durable copy, so deleting the external original cannot silently change queued input. These are durable queue inputs, not outputs or Trash targets. Retention is indefinite in this slice: queue deletion, refused creation and cache cleanup do not remove source copies or crash-left `.pending` files. There is no startup/orphan garbage collector; future cleanup needs reference-aware ownership across drafts, queues and attempt history. See [video queues](../guides/queues.md#video-queues).

`<state>/lora_files/.convert/job-<uuid>/` holds disposable Prepare conversion staging, not retained LoRAs. Each new job has a stable one-byte ownership file in `.convert/.owners/`, locked before the job directory exists and held until final cleanup. These tiny markers are deliberately retained; bounded cleanup scans job entries only and never removes active, unowned legacy or redirected jobs. Neither cache cleanup nor `--no-cache` owns this boundary. See [conversion staging](lora-convert.md#prepare-integration-401-402).

`<state>/script_preferences.sqlite3` is an independent schema-1 bounded authoring-preference store for exact script source versions (128 source SHAs, 256 KiB ASCII JSON per version). It holds private prompts/settings and identifier-based LoRA selections, not output PNG markers, execution cursors, queue admission or current backend availability. Unsupported/unreadable schemas are not reset; new-version capacity fails without removing existing records. Reads are local and writes follow explicit form answers; cache cleanup and `--no-cache` do not own this durable store. See the [mixer guide](../guides/krea2-mixer.md).

`<state>/queue_templates.sqlite3` is an independent schema-1 durable authoring library, not execution state or cache. `core/queue_authoring.py` owns the shared composer-source projection; `services/queue_templates.py` supports text-only recipe v1 and pose recipe v2, removing request identities, resolution/extraction evidence and prepared references. A v2 recipe owns a Base64 RGB body-map PNG (at most 128 KiB decoded, verified by SHA-256) plus exact controls, not an attempt/file reference or original photograph. Recipe and map share the same transactional JSON row, so update/delete needs no separate asset cleanup and cannot change existing queues or loaded drafts. `persistence/queue_templates.py` retains short SQLite transactions and revision-checked mutations, bounded to 128 names, 256 KiB per complete recipe and 4 MiB total recipe data. Unsupported/corrupt schemas or entries are left unchanged; old clients refuse v2 recipes, not silently downgrade them. The library contains private prompts/settings/maps and must not be attached as diagnostic evidence. Queue/history removal, cache cleanup and no-cache mode do not own it; there is no new cross-runtime concurrent SQLite-writer support. See the [queue template plan](../plans/2026-10-25-queue-templates.md) and [pose extension](../plans/2026-11-20-pose-queue-review-fixes.md).

`<state>/settings.json` also holds `logs_preferences` (#332): bounded search, severity, Component, Event, time, characteristic, sort, Follow and one-line Compact view choices. This is durable user preference state, never an index of log data; it does not trigger startup/session-open scans or provider calls, is untouched by cache cleanup and `--no-cache`, and saves only after user changes. The persisted free-text search/value fields may contain private text typed by the user; never include them in logs or issue attachments.

`<state>/settings.json` also holds `dialog_paths` (#312): per runtime key (the shared runtime-environment key), a map from selector key to the last accepted `path` and its dialog `title`, at most 128 selectors per runtime. It stores only folders, never file contents, and paths are not translated between runtimes. Reads are bounded and malformed entries dropped; an unreadable or newer file is left unchanged and means "nothing remembered". It is outside disposable cache categories, including with `--no-cache`. The retired `prepare_preferences.json` is read once as the starting folder of the Prepare picker and never rewritten. See [remembered file-dialog folders](../guides/file-dialogs.md).
Within a process, all shared settings updates serialize their read, edit and atomic replacement of the document.


The disposable browsing publication is `<state>/cache/derived/gallery_snapshot.sqlite3` (independent snapshot schema 1). It projects committed gallery metadata and removal availability for read-only Windows/WSL fallback, not execution or mutation authority. Session completion and clean close request publication only when changed or missing; Derived cleanup may remove it and `--no-cache` bypasses it. It contains private saved prompts/settings/paths, so never attach it as a public diagnostic log. See [publication, concurrency and pending acceptance](gallery-snapshot.md).

## Ownership and current implementation

Development application state uses `.dtflow/attempts.sqlite3` and final outputs use `.dtflow/outputs/<run folder>/` (one folder per queue, readable file names that carry the attempt id; images saved before issue #296 stay under `.dtflow/outputs/<attempt-id>/`, see [output layout](output-layout.md)). Output placement is backend-neutral; metadata and durable records identify the backend. Each attempt groups its image(s) and metadata. Outputs are durable artifacts, not disposable cache. The independent durable asset registry is `<state>/assets.sqlite3` (schema version 3, WAL, `synchronous=FULL`) with an exclusive `assets.lock` held by asset Prepare, Reconcile and an automatic restoration/rebind while it owns a receipt operation; `assets list|show` read without a lock. The restoration writer stays open through the upload so another writer cannot mark its active transfer interrupted. It holds local receipts and unresolved/unknown preparation operations (checksum, size, backend, API origin, server reference, state, sanitized evidence code, timestamps) and never raw credentials, signed URLs or file contents. Schema 3 stores per-key **and per-logical-filename** remote references using the stable opaque `key_identity` digest. Schema-1 and schema-2 records and operations are retained during the versioned migration, without assigning old unscoped evidence to a guessed key; a failed key-B operation cannot mark key A's confirmed receipt unknown. It is durable state, not cache: cache cleanup and `-nc` never touch it, newer schemas are refused without reset, and an interrupted `intent`/`transferring` operation becomes explicit `unknown` the next time a writer opens it. A receipt is only a local candidate until confirmed for the currently selected key; confirmed per-key references are trusted thereafter without BYOM polling. A first use under another key checks that key's bucket, with concurrent lookup batching. A relevant provider failure can trigger one shared metadata probe and automatic restoration of positively missing files. The state directory's `owner.lock` is held per operation by the shared session service (`services/session.py`): a generation takes it for its duration, a queue dispatch (CLI `queue start` or the desktop Start) takes it for the whole run while queue reads and posted controls take none, inventory refresh and connection checks take none, and the desktop never holds it between operations. A second owner fails with an explicit "state is busy" outcome before anything is dispatched. SQLite manages its WAL/SHM sidecars in the database directory. Since queue schema version 2 the same database also holds queues, items, posted controls and queue events. The schema-3 writer now upgrades v1/v2 request JSON to explicit request v2 under one transaction with existing no-replay reconciliation, first writing a fresh consistent `attempts.pre-v3-from-v<old>-<uuid>.sqlite3` backup beside it. Schema 4 adds the `queued` (up next) queue state and its order column; v1–v3 databases migrate in the same transaction after a fresh `attempts.pre-v4-from-v<old>-<uuid>.sqlite3` backup, and every new owner open (and every dispatch end) returns waiting queues to paused. A paused queue may also be inserted over a short shared connection while another process owns the state. Schema 7 adds the `cloud_usage` table described in [cloud usage counters](cloud-integration.md#local-completed-image-counters-issue-221), after the same fresh `attempts.pre-v7-from-v<old>-<uuid>.sqlite3` backup. Old output files and metadata remain unchanged; read-only gallery supports DB v1–v7 (queue listing v2–v4 and 7) and queue listing v2–v4. See [image-operation schemas](image-operations.md#request-and-execution-schema-source-implementation) for upgrade/refusal and owner acceptance boundaries.

Explicit live tests retain a separate repository-root `test-runs/<run-id>/`, ignored by Git. A run ID combines UTC time and a random suffix. Local/cloud checks share that root; generation uses its own SQLite state and output root. Ordinary offline tests use temporary directories, never the application root. Live-test evidence is retained until deliberately removed; application cache cleanup does not touch it.

| Current live-run path | Contents |
| --- | --- |
| `test-runs/<run-id>/inventory/local_inventory.json` | Local Echo inventory snapshot |
| `test-runs/<run-id>/inventory/cloud_inventory.json` | DT+ inventory snapshot |
| `test-runs/<run-id>/inventory/lora_inventory.json` | Derived local/cloud LoRA availability evidence |
| `test-runs/<run-id>/state/attempts.sqlite3` | Durable live generation attempts, including unknown outcomes |
| `test-runs/<run-id>/outputs/<attempt-id>/final-1.png` | Validated final output |
| `test-runs/<run-id>/outputs/<attempt-id>/metadata.json` | Reproducibility metadata |
| `test-runs/<run-id>/results.json` | One build/check summary, including failed check outcomes |

Fixed names distinguish the current single local and single cloud connection without another directory level. Inventory snapshots contain endpoint, observed server identity, observation/provenance fields and `cache_version`. Neither a LAN IP nor Echo's server identifier is established as a permanent device/account identity; keep these values inside JSON rather than using them as filename keys. The terminal summary prints the run directory. No API keys, tokens or authentication blobs are written. A forced process termination can leave a partial run without `results.json`; saved artifacts and attempt state remain evidence, not proof that every check completed.

## Planned application cache, logs and packaged paths

The derived LoRA cache writer is implemented. A successful `dtflow models` or desktop Refresh models also writes the raw local or cloud snapshot (`persistence/inventory_cache.py`); the desktop restores it on startup and provider returns when no matching in-run observation exists, marked cached, and generation always refreshes live. InventoryDisplayMemory in services/session.py retains at most one last-successful display snapshot per provider, checks the resolved local endpoint or selected cloud credential source/key before reuse, and keeps only a process-salted credential identity digest in memory. Failed refreshes never replace those observations; failed or obsolete completions cannot overwrite the current selectors. The UI preserves model/LoRA counts and original observed-at timestamps alongside loading/error status. These presentation observations are not generation/preflight authorization. No-cache skips persistent reads/writes; retaining the current run's observed presentation history does not write cache files. A read is a miss, never an error, when the file is missing, unreadable, another `cache_version`, another endpoint or, for cloud, another credential source or key (the file holds the source and a salted SHA-256 of the key, never the key). `-nc/--no-cache` (also on `dtflow gui`) disables reads and writes. Retained live checks write all three inventory files under `test-runs/`. Use the same filenames in development application cache, packaged application cache and test/scratch roots when inventory snapshots are saved. Create optional folders only on demand:

| Development path | Ownership |
| --- | --- |
| `.dtflow/cache/inventory/local_inventory.json` | Disposable local inventory cache |
| `.dtflow/cache/inventory/cloud_inventory.json` | Disposable cloud inventory cache |
| `.dtflow/cache/inventory/lora_inventory.json` | Derived local-gRPC + DT+ LoRA availability cache; rebuildable from live evidence |
| `.dtflow/cache/thumbnails/<shard>/<identity-hash>.<fingerprint-hash>.{jpg,webp}` | Regenerable 600 px gallery thumbnail, with a best-effort pruning target of 20,000 entries; fingerprint hashes original size/mtime/file ID, side and selected format; JPEG 85 default, developer WebP 80 override, alpha-channel fallback to WebP |
| `.dtflow/cache/derived/image_analysis.json` | Implemented disposable source-only checksum/advisory pixel-analysis cache, reused across export destinations; bounded/versioned, no prompts, source paths or destination records; included in Derived cleanup and no-cache |
| `.dtflow/cache/derived/<artifact-id>_<transformation-id>.png` | Regenerable derived asset |
| `logs/dtflow-<session>.jsonl` (plus `.1`–`.3`) | Structured diagnostic stream, one active session per process; 1,000,000-byte rotation target, intact lines up to 1 MiB including LF, best-effort target of 20 sessions, skipping active/unknown owners; historical text/CSV is not pruned or converted |
| `.dtflow/settings.json` | Versioned shared settings (cloud/workflow concurrency, remembered dialog folders and Logs filters/view density); durable, not cache. Logs Search/Value are user-entered local text and may contain sensitive terms; never include them in diagnostic events |
| `.dtflow/usage_preferences.json` | Version-1 durable reset timezone (IANA name, default Europe/Paris) for the local DT+ completed-image counters. Reads have a 4 KiB file limit. Unreadable or unknown values fall back to the default. Saving preserves unreadable files and unsupported schemas. The file is credential-free and independent of cache. |
| `.dtflow/last_session.json` | Versioned, credential-free last desktop session (provider, local endpoint, Generate form incl. prompts, plus each provider's own fields under `forms`: model, seed, size, steps, guidance, sampler, LoRAs, catalogue domain/base-family/Niche preference and bound cloud receipts for fake, local and cloud separately); durable, written on submit, successful connection check and quit; ignored if unreadable or a newer schema; `-nc` and cache cleanup never touch it |
| `.dtflow/export_preferences.json` | Schema-2 durable export folder per runtime (Windows, WSL, platform) and shared prompt/JSON-sidecar/routing preferences; reads schema 1; no credentials; independent of cache and no-cache |
| `.dtflow/presets/custom_configs.json` | Durable Draw Things-compatible named preset library; native configuration fields are preserved for re-export, while DTFlow applies only supported verified mappings; never cache-cleaned |
| `.dtflow/workflows/library/<name>.json` | Durable Workflows library (#223): one ComfyUI v1.0-shaped DTFlow workflow per file, written only by `dump_workflow` and read back by the strict `load_workflow` (draft rules); the file name is the workflow name. Private prompts/settings; not cache, never cache-cleaned or touched by `-nc`; Delete removes only the file, never saved images |
| `.dtflow/queue_templates.sqlite3` | Independent schema-1 authoring library: text-only recipe v1 or map-owning DT+ pose recipe v2, with revision-checked save/update/rename/delete; no execution identities, receipts, endpoints or consent; never cache/history-cleaned |
| `.dtflow/lora_files/` | Durable retained copies of converted LoRA files (original names, `index.json` with SHA-256 and size, re-verified before use; a damaged indexed copy is repaired atomically from verified original bytes on a later Prepare). Kept automatically on every Prepare and retained until explicitly removed, without an opt-in setting or expiry. A missing DT+ LoRA is restored before submission only after a fresh positive "upload required" response, once per distinct LoRA/key recovery episode; a new server reference for identical bytes is rebound without uploading. Not cache: cache cleanup and `-nc` never touch it. Connection > Custom LoRAs shows file names/total size and lets users select a file and click Remove or press Delete with no confirmation; only the managed local copy is removed, not the original, remote asset, receipt or saved results. CLI `assets files [--remove SHA256]` also manages retained copies. Removing a copy disables future automatic restoration until the bytes are prepared again. |
| `.dtflow/lora_sources/` | Durable downloaded Civitai `.safetensors` sources named by SHA-256, with disposable `.staging/`; a source is deleted after its conversion is retained and verified, and kept when conversion fails or is refused. Provenance is the additive `lora_sources` table in `assets.sqlite3` |
| `.dtflow/catalogue/custom_loras.json` | Optional user-owned normalized custom-LoRA metadata (exact file, base-model family, modes and optional display/prefix fields); durable, credential-free and independent of bundled catalogue updates; availability still comes from the active provider inventory; `-nc` and cache cleanup never touch it |
| `logs/tests/<run-id>.log` | Optional live-run diagnostics when implemented |
| `tmp/<operation-id>/` | Disposable operation scratch; no predetermined backend categories |

Do not duplicate run summaries under `reports/`, create a second `run.json`, or separate output roots by backend. Packaged Windows defaults to `%LOCALAPPDATA%\DTFlow\` with `attempts.sqlite3`, `outputs/`, `cache/`, `logs/` and `tmp/` beneath that root when those features exist. Development `test-runs/` is not part of packaged application state. Cache/log cleanup preserves durable records, outputs, credentials and model assets.

For the current single-local/single-cloud setup, no endpoint/pair hash is needed in filenames. Temporary snapshots use an operation-owned `inventory/` directory with the same names; do not create a shared scratch inventory that mixes operations. Future cache readers must check connection configuration and freshness, refresh/invalidate on endpoint or credential changes, and never reuse account-dependent BYOM evidence across changed credentials. There is no verified stable cloud account ID in the inspected API contract. Multiple saved connections may later use explicit application connection-profile IDs; do not infer permanent identity from IPs or server identifiers.

Derived LoRA inventory stores `resolved_at_utc` separately from each source's original `observed_at_utc`, backend/server/endpoint observations, refreshed flag and stale diagnostics. Resolution does not make cached evidence fresh. A newer negative `FilesExist` observation reports local absence even if the older Echo snapshot listed it. The application cache writer uses a unique same-directory temporary file before atomic replacement, so simultaneous writers cannot share a staging filename.

## Cache format version

Use an integer `CACHE_VERSION = 2`, written as `cache_version` in inventory JSON. Application inventory persistence owns this constant and the live evidence writer imports it rather than maintaining an independent copy. Increment it when that format changes incompatibly, not on every release or inventory refresh. It is independent of application version, run identity and SQLite schema version. Version 2 adds raw endpoint metadata and replaces the derived inventory's single observation timestamp with resolution time plus source provenance.

Future disposable-cache readers must treat a missing or mismatched version as a cache miss and fetch a fresh inventory. No conversion, legacy folder search or old-tree fallback is required. Retained live snapshots are historical evidence and are not rewritten on a version change. Existing old-layout files are neither read, moved nor deleted.

## Legacy Windows references viewed from WSL 1

The database and metadata retain original paths unchanged. `services/artifact_paths.py`
discovers bounded `/proc/self/mountinfo` snapshots on Microsoft WSL kernels and
recognizes only whole-drive `drvfs` mounts with drive-root sources. No `/mnt/c`
assumption, `wslpath` subprocess, basename search or reverse Linux-to-Windows
translation is used. Multiple mount roots for one drive, redirected components,
traversal, device/UNC/drive-relative paths and missing mappings are refused.
Arbitrary `9p`, bind and network mounts are not inferred as drive mappings.

Gallery models carry optional local access aliases separately from authoritative `path` and `metadata_path`. Queries discover once per worker page; image decodes and metadata reads refresh the foreign-path mapping at the read boundary. No process-global mount cache persists across refreshes. Metadata artifact matching still compares the exact stored path, never the alias. Thumbnail identity keys include the access alias so changing mounts invalidates retained presentation. Copy path(s), Open folder and external viewing use local read paths; provenance inspection continues to show the stored reference. Foreign Windows items disable edit/use/regenerate and export refuses foreign Windows sources before reading/encoding. Trash retains its native-path/root/ownership checks. Explicit permanent mode has a separate reviewed mutation boundary; read aliases alone never authorize destruction.

WSL shared-drive original-file and removal-batch leases now use the narrow source-only native Windows helper because focused probes showed `msvcrt` and Linux `flock`/`lockf` do not exclude each other. Missing checkout Windows `.venv` or unsupported mount/helper support refuses shared access, not a Linux-only lock fallback. Native root filesystems keep POSIX leases. This is not general cross-platform SQLite/generation/state-owner concurrency support; avoid concurrent Windows/WSL generation/state writes. Portable-reference migration and external-root mappings remain separate work.

`image_recycle.sqlite3` schema 2 preserves schema-1 records and adds permanent intent/outcomes without altering attempt metadata/history. Old applications reject the upgraded ledger. Environment-specific `image_removal.<environment>.json` files (schema `dtflow.image-removal`, version 1) contain only mode preferences, not consent/identities; cache cleanup and `--no-cache` do not own them. See [removal architecture](image-recycling.md) for exact eligibility, helper, uncertainty and no-replay boundaries. Source presence and lock-only probes do not establish removal runtime acceptance.

## Native LoRA Study sessions

`<state>/lora-study.sqlite3` is a private durable review database with a separate application ID and schema version. It stores stable case/attempt identities, the pending queue, shuffled label assignments, committed answers and notes, Reveal state and saved-image refinement judgments. It contains no credentials, never changes Gallery ratings or generation records, and is not owned by cache cleanup. Case eligibility and image paths come from committed local attempts and sidecars. Do not copy standalone pilot databases into the native store; the pilot retains its own independent session files. See the [implementation handoff](../guides/lora-study-implementation.md#716-voting-and-session-continuity).

## Manual output ratings

`attempts.sqlite3` stores optional human feedback in the additive
`output_ratings` table. Its primary key is the existing Gallery identity
`attempt_id:ordinal`, whose ordinal is the final image's zero-based position in
the committed attempt's artifact list. `fidelity` and `quality` each hold an
integer from 1 to 5 or NULL. A missing row means both dimensions are unrated.
Clearing the last value removes the row. The attempt, effective request,
artifact list, image files and metadata sidecars are independent of these writes.

A saved clip uses the identity of its committed Gallery entry, which points to its poster in the artifact list. The MP4 companion and poster represent one rated clip, not two outputs. Video and still-image scores share the optional table and are distinguished by the recorded request; Gallery filters can include both, while the existing Analysis scan and counts remain still-image only.

The table is created on the first rating edit. It is an optional addition to
supported execution stores and leaves their schema version and existing migration
path intact. A store without the table reads as unrated. Ratings recorded on
the earlier three-level PR build keep their labels at 2, 3 and 4 stars. A
read projects those values immediately. The first edit converts that rating
table and applies the edit in the same transaction. A short worker-side
SQLite transaction uses the existing live Gallery record and availability rules
to check the exact output before updating one column. An update does not take
dispatch ownership or write to the removal ledger. Separate connections on the
same runtime use SQLite's normal write serialization. Concurrent Windows and
WSL access continues to follow the runtime's SQLite ownership limitations.

Generate and Gallery Detail use one shared Designer form and a window-owned
controller. Gallery mounts it in the bottom-right canvas overlay and moves that same form into the F6 information panel during playback. Rate mode queries the next incomplete output identity (image or clip) in the existing filtered sort after both values commit. State is read
when a committed output is selected or its rating panel is shown again. The
controller presents compact blue-to-purple segmented gauges with visual status indicators, full tooltips and accessible status labels. It serializes requests across both surfaces and shows pending changes
separately for each rating. Successful writes confirm the stored values.
If the initial Rate lookup returns the current image after its ratings have finished saving, it rechecks the next incomplete image once the lookup settles so completion signals received during the lookup are not lost.
Failed writes return the row to its last confirmed value. Callbacks for other
selections cannot change the visible ratings. The UI leaves generation,
navigation and metadata loading independent
of these operations. The snapshot remains a browsing-only projection and omits
ratings. Cache cleanup and image removal leave rating records intact. The
explicit `gallery clear-ratings` CLI maintenance action clears all rows from
the known current or legacy rating table in a single transaction on the
existing execution database. It does not initialize or migrate the store or
change other records. Run with the desktop closed; there is no cross-process
notification to invalidate an open Analysis result.

## Analysis Insights Overview

`core/rating_insights.py` is a Qt-free, descriptive projection of the existing compact `rating_analysis.Record` scan, not a model or another store. Optional resolved-request parameters, the Gallery's canonical output dimensions and exact editing/conditioning semantics accompany each rating. Supported historical missing/null advanced settings retain the existing request-decoder semantics. Nuisance settings can vary in descriptive groups and are disclosed; checkpoint/backend/mode and editing semantics are not pooled. Sampler comparisons choose one common evidenced editing context per checkpoint. `persistence/gallery.rating_durations` reads successful `queue_events.item_settled` evidence by exact attempt; `services/queue.py` supplies that attempt and `backend_elapsed_seconds` from the saved generation result. Conflicting or absent evidence remains unknown. No sidecar reads or event timestamp subtraction are introduced.

The worker publishes bounded chart projections (12 ranked rows per panel, at most 80 actual detail points); it retains fixed-scan typed membership rules for full Inspect resolution without expanding Cartesian LoRA combinations. The UI's canonical `insights_overview.ui` mounts visual chart seams and optional collapsed data tables. The controller stages a new scan and its scope/time until the matching projection succeeds; pending target views cannot accept selections, and inspection always uses the committed result scan/view. Failed/cancelled scans or projections retain the last successful result and scope. No new cache, durable state, retry, provider or submission boundary exists. The [plan](../plans/2026-12-01-insights-overview.md) records statistical rules and evidence limits.

## User-selected image exports

Connection's middle-panel export hub copies committed outputs into one
user-selected folder, independent of `.dtflow/outputs/<attempt-id>/`. JPGs and
optional JSONs use that folder root except the optional advisory noise/blank sorting below. No destination index is written; full output-ID filenames supply transient membership, with EXIF fallback for legacy/renamed files. Export never moves originals or changes
durable references; cache cleanup does not own these user files. See
[image export architecture](image-export.md) for metadata/privacy, bounded snapshots,
collision safety and cancellation; runtime/packaged acceptance remains separate.

Noise/blank export routing is a default-on advisory option: flagged copies and matching sidecars go only into noise/ or blank/ below the chosen export folder; normal copies stay at root. Disable it for flat export. Original attempt outputs remain untouched.

## Disposable-cache coordination

`<state>/cache.lock` is the shared OS-lock coordination file for cache readers/writers and cleanup. It is outside `cache/` categories, not durable generation ownership, and must not be deleted to clear active ownership. Inventory/image-analysis persistence, export computation/checkpoints and bounded category measurement/purge use the common nonblocking lease. No-cache export bypasses persistent cache; busy cache export falls back to uncached work. See [cache-management architecture](cache-management.md) for redirected-path refusal, partial-failure semantics and acceptance boundaries.


### Thumbnail cache review boundary (PR #102)

Thumbnail entries are regenerable private pixel copies, not originals or mutation authority. JPEG 85 is the default; the developer WebP 80 selection changes cache fingerprints, while alpha-channel images retain WebP. Successful replacement removes older same-output entries of either extension; shard pruning is best effort and count-based, not a strict byte quota. Old flat legacy files are outside that pruning traversal.

Thumbnail deletion now validates the cache/category, lexical direct-shard membership, shard and leaf under the shared deletion lease; traversal checks the shard before inspecting its entries. This addresses issue #103's preexisting redirected-parent finding. The cooperating-process lease does not make hostile filesystem replacement impossible; source checks and platform-specific fixtures do not themselves establish native runtime acceptance. Removal still cannot prevent an already queued thumbnail write from republishing after cleanup, and oversized flat legacy-cache cleanup remains separate. See the [pre-merge review and remaining gates](../plans/2026-10-17-images-hybrid-pagination.md#evidence-and-remaining-gates). Issue #103's source fix changes thumbnail refusal checks only, not export/original-removal authority, dispatch or provider behavior.

## Image-operation input snapshots (source-only helpers)

The [image-operation architecture](image-operations.md) defines `<state>/inputs/<attempt-id>/` for durable immutable source/mask/blend/transform snapshots. Worker-facing snapshot/restore helpers are called by the dedicated permit-scoped single-shot session, not generic txt2img dispatch. A fresh set contains fixed `source.png`, `image.png`, optional `source_mask.png`, `mask.png`, `blend_mask.png`, and the last-written `manifest.json` commit marker. Partial sets remain failure evidence and cannot be reused or automatically purged. Input schema v1 is independent of execution DB v3 and request v2. Raw/final evidence stays in `outputs/<attempt-id>/`; only explicitly registered final gallery artifacts participate in export/recycle. Inputs/masks/raw evidence are not disposable cache and must never become export/recycle targets by scanning attempt folders. The owned execution store handles its schema-3 migration separately. Dedicated dispatch commits inputs before submission, retains raw-1.png separately and registers final-1.png plus metadata only. No automatic input/raw cleanup is introduced; runtime acceptance remains pending.


### Diagnostic reader location and retention limits

The native Logs workspace reads the active logging destination, including `-q` / `--logs`, through `logging_setup.configured_directory()`. Read-only browsing, raw details and explicit exports do not change source logs. Permanent `.owner` files coordinate sessions and are not automatically removed. Active/unknown owners can exceed the nominal session-retention target. Capacity/loss/retention/storage acceptance remains [#107](https://github.com/djebaz/dtflow/issues/107); end-to-end reader/display byte limits remain [#106](https://github.com/djebaz/dtflow/issues/106).
