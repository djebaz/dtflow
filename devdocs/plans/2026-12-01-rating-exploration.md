# Rating filtering and exploration (#654)

## Scope and decisions

Build on #653 and merged PR #658. Keep both five-level ratings independent. Reuse Gallery's query, availability and saved-output identities; do not copy configurations or ratings into another store. No prediction, training, model downloads, image decoding or generation is part of analysis.

- Add independent Any / Unrated / Rated / 1–5 filters to the existing Gallery filter row. Apply the same predicates to counts, paging, anchor lookup, bulk selection/export and F6 Rate lookup; restore them through existing viewer preferences. Snapshot publications have no ratings, so rating-filtered browsing must clearly refuse snapshot substitution rather than treating missing rating data as unrated.
- Put an optional, explicitly refreshed comparison panel inside Images instead of adding a desktop tab. It uses the current filters across saved outputs, not only the loaded page. A bounded worker scan publishes a detached table model on the GUI thread; cancellation, navigation, filter changes and shutdown invalidate earlier work. No automatic analysis polling.
- Show separate adherence and quality distributions (unrated plus levels 1–5), output counts and distinct-attempt counts. Keep negative feedback and missing values visible. Label all results as descriptive associations, not causal findings or recommendations; flag sparse rated samples. Multiple outputs from one attempt are not independent experiments.
- Group by model, individual LoRA, exact LoRA/weight combination, quarter-point LoRA weight ranges, trigger usage or a user-selected request/effective JSON field. Arbitrary available parameter paths avoid an exhaustive new configuration schema. Recorded requests remain distinct from provider-reported effective settings; unavailable sidecars/effective fields remain unknown.
- Reuse the validated bounded sidecar reader for effective settings. For triggers, use exact-content-bound local metadata where available, explicitly label it as current metadata rather than historical evidence, and fall back to recorded trigger-prefix evidence without guessing per-LoRA provenance. Unknown metadata is not evidence that triggers were absent. Support only clearly documented explicit emphasis syntax; disclose unsupported or ambiguous syntax.
- Bound output scan, bytes, groups and elapsed work, and disclose partial results and omitted data rather than presenting a sample as a complete census. Read-only work must not initialize or recover execution/asset state or touch providers.

## Acceptance and evidence

The first comment on #654 owns AC-1–AC-8; copy it unchanged into the draft PR. AC-1–AC-4 are Must. New five-level semantics follow owner-approved #653 deviations. Every runtime criterion remains unverified until eligible GitHub CI and/or owner smoke supplies applicable evidence.

Implementation status: implemented in PR #659. Gallery rating filters (`GalleryQuery.adherence/quality`, applied through one shared clause builder), the pure grouping core (`core/rating_analysis.py`), the read-only worker (`services/rating_analysis.py`), the optional panel in Images (`ui/rating_explorer.py`) and the CLI flags `gallery list -a/-q` exist. Worker limits: 2000 outputs, 8 MiB request bytes, 16 MiB sidecar metadata, 300 groups and 15 s, with cooperative cancel; any limit hit is shown as a partial result.

Decisions made while implementing:

- Recorded trigger prefixes are stored joined by `|`; analysis splits them before matching.
- Trigger metadata: no record for the exact LoRA content is "unknown"; a record with an empty trigger list is "No triggers recorded (known)".
- A result is marked Controlled only when every analyzed output shares prompt, negative prompt, seed and size and there are at least two groups; otherwise rows read Observational, and rows with fewer than 10 rated outputs read Sparse.
- Trigger classification uses current LoRA metadata, so re-preparing a LoRA later changes past results (disclosed in the panel).

Development agents did not add, modify or execute tests or render fixtures. Runtime, native Windows/DPI and packaged acceptance remain separate and need owner smoke or CI.
