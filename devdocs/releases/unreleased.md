# Unreleased

Changes through 6.6.0 are consolidated in [DTFlow 6.6.0](v6.6.0.md). The published GitHub release and its artifact identity establish availability.

## Highlights

## Added

- Images → Analysis has an Overview with observed LoRA weight ranges, joint combinations, categorical resolution comparisons, sampler/step costs and guidance evidence. Rankings are descriptive, preserve independent Fidelity/Quality counts, and open the exact contributing images. Balanced uses only paired ratings. No prediction models, generation or new store. ([#661](https://github.com/djebaz/dtflow/issues/661))

- Rate each saved image for instruction fidelity and image quality in Generate and Images Detail. Choose one of five levels independently in each row. Images Detail shows them in a bottom-right overlay, with number-row and keypad shortcuts that support French AZERTY. Ratings are saved with the individual output. F6 shows ratings in its right panel and offers Rate mode to advance through incomplete ratings. ([#653](https://github.com/djebaz/dtflow/issues/653))

- Images has two independent rating filters, Fidelity and Quality, and `dtflow gallery list` accepts `-i/--fidelity` and `-q/--quality`. Images also has an Analysis view next to Grid, List and Detail, with LoRAs, Weights, Combinations, Prompt Terms and Triggers tabs. It shows how fidelity and quality ratings are distributed per LoRA, weight, LoRA combination, prompt term and trigger word, and lets you open the matching saved images in the Gallery. Only rated outputs are read. Results are descriptive observations from your own images, not recommendations. ([#654](https://github.com/djebaz/dtflow/issues/654))

- `dtflow gallery clear-ratings` permanently resets all image ratings, including legacy adherence ratings, after explicit interactive confirmation; images and generation metadata are retained.

## Changed

- Ratings use compact five-segment blue-to-purple gauges and small visual save indicators instead of stars and a written status column. Shortcuts, stored values and click-again-to-clear behavior are unchanged.

## Fixed

- F6 Rate mode rechecks completed ratings when they finish saving during its initial lookup, preserving automatic advancement.

## Upgrade and compatibility

- The first rating edit adds an optional table to the existing execution database. Existing outputs start unrated and keep their original files and metadata. Legacy adherence-named rating tables are read as unrated and replaced on the next rating edit; the cleanup command can also empty them explicitly.

## Validations checklist

## Release audit

- PRs: [#658](https://github.com/djebaz/dtflow/pull/658), [#659](https://github.com/djebaz/dtflow/pull/659), [#662](https://github.com/djebaz/dtflow/pull/662).
- Scope: Manual per-output image ratings; rating filters and exploration; descriptive Insights Overview and review corrections.
