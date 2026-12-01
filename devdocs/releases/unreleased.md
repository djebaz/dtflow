# Unreleased

Changes through 6.6.0 are consolidated in [DTFlow 6.6.0](v6.6.0.md). The published GitHub release and its artifact identity establish availability.

## Highlights

## Added

- Rate each saved image for instruction adherence and image quality in Generate and Images Detail. Choose one of five levels independently in each row. Images Detail shows them in a bottom-right overlay, with number-row and keypad shortcuts that support French AZERTY. Ratings are saved with the individual output. F6 shows ratings in its right panel and offers Rate mode to advance through incomplete ratings. ([#653](https://github.com/djebaz/dtflow/issues/653))

## Changed

- Ratings use compact five-segment blue-to-purple gauges and small visual save indicators instead of stars and a written status column. Shortcuts, stored values and click-again-to-clear behavior are unchanged.

## Fixed

- F6 Rate mode rechecks completed ratings when they finish saving during its initial lookup, preserving automatic advancement.

## Upgrade and compatibility

- The first rating edit adds an optional table to the existing execution database. Existing outputs start unrated and keep their original files and metadata. Ratings from the earlier three-level PR build retain their labels at 2, 3 and 4 stars.

## Validations checklist

## Release audit

- Images can filter saved images by instruction adherence and image quality independently (any, unrated, rated or 1–5), and `dtflow gallery list` accepts `-a/--adherence` and `-q/--quality`. An optional comparison panel groups rated images by model, LoRA, LoRA combination and weight range, trigger use or any recorded setting, with separate rating counts. Results are descriptive and marked Sparse, Observational or Controlled. ([#654](https://github.com/djebaz/dtflow/issues/654))

- PRs: [#658](https://github.com/djebaz/dtflow/pull/658), [#659](https://github.com/djebaz/dtflow/pull/659).
- Scope: Manual per-output image ratings; rating filters and exploration.
