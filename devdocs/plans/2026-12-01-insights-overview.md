# Insights Overview (#661)

## Scope and implementation decisions

Build on merged #659 (`a3258333`), preserving its Analysis scope, automatic refresh, worker projections, last-successful-result lifecycle and Inspect/Back handoff. Add a vertically scrollable Overview sub-tab with five independent canonical Designer panels: LoRA weights, LoRA combinations, Resolution, Sampling and Guidance. Existing navigation and scope stay outside that scroll area. Owner-supplied reference images are illustrative, not data or validated layouts. No predictive modeling (#655), sidecar scan, inference, training, generation or new store.

- Extend compact scan records with optional resolved-request settings (mode, resolution, sampler, steps, guidance and advanced-settings context) and recorded backend-call duration from successful queue settlement evidence where available. Missing or unsupported evidence remains unknown. Requested settings are not relabeled as independently verified provider overrides. No new sidecar reads or timestamp-subtracted duration estimates.
- After owner review F1–F6, use descriptive aggregation rather than requiring identical nuisance settings. Keep checkpoint, backend, mode and editing semantics (strength, control settings and input normalization/content, excluding staging attempt identity) separate. Show varied samplers, steps, CFG, resolutions, advanced settings and LoRA configurations directly. Keep checkpoint/LoRA pairs distinct. Samplers share one editing context per checkpoint, chosen by supported-sampler count then rated support; steps/CFG curves additionally hold the other parameter constant. Missing/null advanced settings follow `core/request_records.py`'s supported default semantics, not an exclusion rule. Final dimensions come from Gallery's existing canonical projection, including preserve-outside inpainting.
- Select Fidelity, Quality or Balanced ranking. Fidelity/Quality means and minimum samples use their independent rated counts. Balanced is the arithmetic mean of F and Q only on outputs rated in both dimensions, with its own disclosed paired denominator. Negative ratings remain in every distribution. Rank by observed score first, sample count only as a tie-breaker; report ties and confounding, never causal claims.
- Numeric ranges are connected runs of supported observed values within 0.10 stars of the best supported value, including a best-value anchor. Unsupported values and gaps break runs. Never interpolate. With fewer than three distinct supported settings (or near-fixed CFG), show fixed observed values instead of an inferred optimum. Joint LoRA ranges vary one coordinate while holding the others fixed and retain the exact jointly observed vectors, never a Cartesian product of marginal intervals.
- Every selectable row, supported point and range carries a typed membership rule evaluated against the same committed scan by the existing selection service. Contiguous-run bounds compress membership without inventing observations; joint runs vary one coordinate only, never a Cartesian box with multiple varying weights. The chart projection is bounded to 12 rows and 80 actual points, including range endpoints, without limiting scan membership. Sampling displays no more than three supported distinct samplers per checkpoint. Timing is recorded backend-call elapsed time from `services/queue.py`'s successful `item_settled` evidence, counted once per attempt. Missing/conflicting evidence is unknown, not zero or timestamp subtraction.
- Reuse existing Fidelity-only blue and Quality-only purple distributions and chart primitives. Add no literal widget colors. Insufficient evidence is visible and neutral. Keep last successful results on scan/projection failure and cancellation; new projections never perform disk reads.

## Validation and acceptance

AC-1–AC-7 come from the first comment on #661; AC-1–AC-5 are Must. Implementation starts in a draft PR. No agent-created/modified/executed tests or renders. Permitted local checks: syntax/import/configuration, Designer compilation, lint and diff inspection. GitHub CI, owner native smoke and exact packaged-executable acceptance remain separate.

Status: implementation and owner review corrections are present, including score-first range choice, descriptive context, checkpoint-specific LoRAs, common-context samplers, canonical final dimensions, transactional scan/projection publication, selection gating and visual-first panels with optional data tables. The `ObservedRange.metric` Qt-method collision reported by owner smoke was repaired separately in `7b175347`. Timing provenance was traced through the successful settlement producer, not runtime-validated. Ranking thresholds and layout remain source decisions, not statistical significance or native visual acceptance.

## Review correction map

- F1–F3: descriptive nuisance-setting aggregation, common-context sampler comparisons and per-checkpoint LoRA retention.
- F4/F6: explicit editing/conditioning keys; historical default-advanced contract preserved. An incompatible/missing editing context is unknown, not merged into a valid one.
- F5: both numeric and joint run selection rank aggregate score before evidence count. At least three supported values are needed for a range; unsupported settings, gaps above 1.5× the smallest observed spacing, and LoRA gaps above 0.25 split runs. Near-fixed CFG (supported span ≤0.10) and near-fixed steps (supported span below four steps) stay factual.
- F7/F8: pending views are covered and not inspectable; dataset, scope, timestamp and chart commit after projection success. Failure/cancel restores the prior committed view and result.
- F9/F10: owner Windows smoke rejected the oversized full-width cards. The follow-up replaces them with compact comparative charts: shared observed weight scales, joint constituent weights, categorical aspect/pixel-area glyphs, independent F/Q distributions and counts, paired scores, and sampler/steps/CFG/time readouts. Common context is displayed once per panel; row-specific evidence remains inspectable. Point tables start collapsed; fixed settings remain factual and compact.
- F11: selected ranges use the shared selection fill/focus border. Bounded worker point projections remove unbounded quadratic repaint membership work.
- F12: cancellation restores the previously committed LoRA catalogue before restoring the committed view.
- UX follow-up: the five independent panels use the canonical Designer section header/contents structure and existing QSS roles. All chart colors and shared spacing/radius values come from the existing tokens; no theme changes or per-widget stylesheets. Sampling rating and call-time plots sit side by side; the timing axis uses actual observed steps and omits missing durations. Resolution remains categorical rather than drawing a misleading continuous curve. The seven illustrative references were inspected; their unsupported claims and inconsistent colors were not copied.

Local validation performed before the first source commit: Ruff, syntax/import checks, Designer form compilation and theme-token expansion. The corrected source passed focused Ruff, syntax/import checks, Designer compilation and theme-token expansion. The compact-layout follow-up has source/structure inspection only, not a local Ruff, Designer compilation, render or native runtime result. Exact-head GitHub CI and owner acceptance remain separate; owner smoke/Windows/DPI and packaged acceptance remain pending. No agent tests, renders, fixtures, training, inference or billable action ran.

## Design-first dashboard review

The owner rejected the second compact-row presentation in Windows and requested a design-first sequence before binding real projections. The existing production Overview is deliberately left untouched during this stage. The new canonical candidate is `src/dtflow/ui/forms/insights_dashboard.ui`, with shared section-card roles and existing tokens/QSS. The LoRA row places a selected weight trend and evidence on the left, ranked combinations and separate F/Q histograms on the right. Resolution, sampling and guidance have dedicated comparative layouts; sampling uses distinct rating/time axes and guidance separates the two rating curves. The new painted elements accept presentation data only.

From the repository checkout, explicitly render the native form with illustrative numbers:

```powershell
uv run --frozen python -m tools.ui.preview_insights_dashboard --interactive
````

The preview writes a viewport, full dashboard and five panel PNGs to `tmp/ui-previews/insights-dashboard/`. It opens no real Gallery state and calls no provider. This is a standalone design review command, not a test suite or a newly registered Preview Action state. The local agent environment lacks PySide6 and cannot download packages, so native captures have not been executed or visually approved. Do not bind the live projection or claim Windows acceptance before reviewing the native layout. No design-system values have changed.

### Shared analytical design roles

The owner approved extending the design system before production binding. Added opt-in analytical cards, icon headers, summary frames, chart hosts and compact evidence tables in the shared QSS, with 13pt heading and 12pt metric typography tokens documented in DESIGN.md. Existing palettes, default widget roles and live analysis bindings are unchanged. The candidate preview uses these roles, supported-range annotations when they do not obscure data, counts in chart tooltips/evidence tables, five-star shares and duration labels. Designer hosts own chart height. Further analytical content and real-data binding remain pending design approval; no new native render or lint result is claimed for this revision.

### Analytical content and duration presentation

Added a shared observed-domain weight interval ranking above the detailed LoRA panels, paired mean-rating bars alongside resolution distributions, compact sampling and CFG metric summaries, and aggregated within/outside CFG range distributions. The preview uses a neutral observed duration line with points, readable seconds ticks and matching rating-supported interval shading, rather than a second full-width bar chart. It shares the rating plot's observed steps domain and breaks at missing timings. The time tradeoff is descriptive, not a predicted optimum. All numbers remain illustrative; the live Overview and core projections are not rebound yet. No palette changes or new inline styles.

### Production dashboard binding

The approved Designer dashboard now replaces the previous Overview form in the live controller. It binds the existing worker result and selection keys, without an extra scan or provider calls. Full-context outside-range counts, supported duration bounds and independent best means are computed before display compaction. Fixed/near-fixed settings retain numeric evidence without artificial rating curves. The illustrative preview remains separate. Native runtime and Windows acceptance remain pending; no tests or renders were run by the implementation agent.

## Dataviz review revision

Applied the independent dataviz review of the dashboard (project review of head aaa68e6):

- Uncertainty: points below the minimum rated sample are hollow with dashed joins, rated counts sit under each x value, and the legend names the 0.10★ best-range tolerance (`TOLERANCE`). Headlines read "Best observed … (within 0.10★ of the best)".
- Encodings: range bands use a neutral tint; Fidelity circles / Quality diamonds, smaller dots; keys for distribution bars (once per table, tick = end of 1–2★), weight rows and combination weights; all rating axes are 1–5.
- Guidance: one table with the F/Q distribution as a column replaces the table plus list; the constant call-time column is gone (call time stays with sampling). Duplicate metric cards in Sampling and Guidance were removed in favour of the headline.
- Resolution: grouped by nearest common ratio (3% tolerance, else exact ratio) and size band (under 0.7 MP, 0.7–1.4 MP, above 1.4 MP); constants live in `core/rating_insights.py`. Inspect matches exactly the group (ratio within tolerance and band). Exact sizes are in the hover text, the selected row's accessible description (set on click and arrow keys) and a visible "Selected" line under the headline; no separate size table. Unsnapped ratios read "≈0.70:1"; hover lists at most eight exact sizes and then "+N more sizes".
- Scope line: images, rated Fidelity and rated Quality counts.
- Not changed: the 1★–3★ shade tokens are shared with the rest of Analysis; bars are framed instead so their extent stays visible.

## Combination details (owner request, review of the Windows run)

The combination detail lists every tested weight set instead of the best run plus single-coordinate poor alternatives. `core/rating_insights._joint` pools evidence over all sets for the ranking row and keeps up to `MAX_ROWS` sets (best first, with the total count); `weight_set_key` makes each set selectable so Inspect resolves exactly one weight vector (`matching` joint mode with equal bounds). The UI shows a per-LoRA weight grid (`WeightSetGrid`, a dot-map variant `WeightSetMap` is kept for the owner's comparison) over a `DistributionTable` of the sets, with synchronised hover/selection; axis hover snaps to the observed weights and emphasises the best set with that LoRA at that weight. Marks use the shared rating ramp, not the F/Q dimension colours. Keyboard: arrows step through the sets in list order (not per axis); the selected set's text is the accessible description. Not verified on Windows; no tests per owner instruction.
