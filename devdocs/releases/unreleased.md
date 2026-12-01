# Unreleased

Changes through 6.6.0 are consolidated in [DTFlow 6.6.0](v6.6.0.md). The published GitHub release and its artifact identity establish availability.

## Highlights

## Added

- Rate each saved image for instruction adherence and image quality in Generate and Images Detail. Choose Poor, Acceptable, Good or Unrated independently, with 1–3 and 4–6 shortcuts supporting French AZERTY and the numeric keypad. Ratings are saved with the individual output. ([#653](https://github.com/djebaz/dtflow/issues/653))

## Changed

## Fixed

## Upgrade and compatibility

- The first rating edit adds an optional table to the existing execution database. Existing outputs start unrated and keep their original files and metadata.

## Validations checklist

## Release audit

- PRs: [#658](https://github.com/djebaz/dtflow/pull/658).
- Scope: Manual per-output image ratings.
