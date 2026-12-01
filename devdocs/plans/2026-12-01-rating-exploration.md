# Rating filtering and exploration (#654)

## Scope and decisions

Build on #653 and merged PR #658. Keep both five-level ratings independent. Reuse Gallery's query, availability and saved-output identities; do not copy configurations or ratings into another store. No prediction, training, model downloads, image decoding or generation is part of analysis.

- Add independent Any / Unrated / Rated / 1–5 filters to the existing Gallery filter row. Apply the same predicates to counts, paging, anchor lookup, bulk selection/export and F6 Rate lookup; restore them through existing viewer preferences. Snapshot publications have no ratings, so rating-filtered browsing must clearly refuse snapshot substitution rather than treating missing rating data as unrated.
- Add an Analysis view as a fourth page of the Images content stack (Grid, List, Detail, Analysis) with LoRAs, Weights, Combinations, Prompt Terms and Triggers sub-tabs, not a desktop tab. Its own scope bar (model family, checkpoint, LoRA, date, minimum rated samples, Analyze) never applies the Gallery's rating filters. One explicit scan off the GUI thread builds compact typed records; every tab, sort, bin width and minimum is an in-memory projection on the worker. Results are kept and marked stale, not cleared. No automatic analysis polling.
- Show separate fidelity and quality five-level stacked bars with counts, poor (1–2 star) share and means; unrated is separate. Insufficient or one-sided data is drawn in a dark neutral. Results are descriptive associations, never causal findings or recommendations; outputs from one attempt are not independent experiments. Charts are custom `QPainter` widgets using the existing color tokens (`ui/rating_charts.py`).
- Keys are typed (LoRA, weight bin, LoRA set, term, trigger state), formatted only in the UI. Prompt terms and trigger presence compare with/without inside the same checkpoint (and the selected LoRA) and pool only checkpoints where both sides have the minimum rated outputs. A dimension with no such set shows raw totals over every set containing the term; drill-down selects from the same sets, so counts and Inspect agree.
- The scan reads only the rated outputs (an fidelity or a quality rating) of the execution database (`request_json`, ratings) and the exact-content trigger metadata (asset registry, one 2 s deadline across its batches: reaching it marks triggers unknown); sidecars are not read. Unrated outputs are counted with cheap COUNTs for the info strip and never read (owner direction: filter unrated first, no disk cache). Outputs whose recorded request lacks the model or valid LoRA fields are counted as lacking readable metadata. There is no output cap or group cap and no deadline on the main read; progress and Cancel replace them. Unmeasured: scan time on a large real library.
- Click-to-inspect passes the exact identities to Gallery (`GalleryQuery.identities`) and returns to the unchanged Analysis result. Model family comes from the catalogue (`checkpoint_family`); an unclassified checkpoint is listed under Other.

## Acceptance and evidence

The first comment on #654 owns AC-1–AC-8; copy it unchanged into the draft PR. AC-1–AC-4 are Must. New five-level semantics follow owner-approved #653 deviations. Every runtime criterion remains unverified until eligible GitHub CI and/or owner smoke supplies applicable evidence.

Implementation status: Gallery rating filters (`GalleryQuery.fidelity/quality`, one shared clause builder) and the CLI flags `gallery list -i/-q` exist. The Analysis view replaces the earlier comparison panel: `core/rating_analysis.py` (records and projections), `services/rating_analysis.py` (scan and worker projections), `ui/rating_explorer.py` and `ui/rating_charts.py`.

Decisions made while implementing:

- Owner-requested test-data maintenance: `gallery clear-ratings` requires an interactive confirmation and deletes all current or legacy rating records, without touching saved outputs or generation metadata. No UI action or new store. Close the desktop before running. Runtime acceptance remains pending.

- Recorded trigger prefixes and the per-parameter grouping of the first version are gone with the comparison table; effective-configuration parameters would need sidecar reads and are not part of this view.
- Trigger metadata: no record for the exact LoRA content is "unknown"; a record with an empty trigger list has nothing to observe. Trigger classification uses current LoRA metadata, so re-preparing a LoRA later changes past results.
- One minimum rated-sample control, applied to each dimension on its own rated count: a cell, bar or point for fidelity is judged on rated fidelity outputs and one for quality on rated quality outputs. Displayed `n` is that rated count, never the matching-output total (tooltips give both). Term and trigger comparisons pool strata per dimension.
- Model family: the catalogue's family of the recorded checkpoint file; checkpoints it does not classify (for example custom ones) appear as Other / unclassified. No separate list was invented.
- Analysis selections persist in the existing viewer preferences (`viewer.json`, `analysis` key), selections only; the temporary Inspect query is never saved.
- Results are no longer cleared when the page is hidden; they are marked stale when the scope changes or a rating is saved.

No tests were added or modified. The development session rendered every tab and the Gallery hand-off offscreen with synthetic records; real-library timing, native Windows/DPI and packaged acceptance remain separate and need owner smoke or CI.
