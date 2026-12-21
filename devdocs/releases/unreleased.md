# Unreleased

Changes through the 6.6.2 release candidate are consolidated in [DTFlow 6.6.2](v6.6.2.md). See the [published releases](https://github.com/djebaz/dtflow/releases) for downloadable builds.

## Highlights

## Added

- Propose missing LoRA refinement variants from saved evidence and create a paused DT+ queue after reviewing the batch. Start and retry through Queues; return to blind voting only when the recorded variants are saved and verified (#717).

- Browse native LoRA Study evidence with weight charts, vote details and filters, and choose which LoRAs to include as targets and companions without deleting past votes (#715).

- Review saved LoRA comparisons in Images → Analysis → LoRA Study, with native blind voting and session resumption. Standalone pilot sessions remain separate; this does not add generation or import (#716).

- Rate saved video clips for Fidelity and Quality in Generate, Images Detail and F6 Rate. Each rating covers the whole clip, follows it between views and can be used in Gallery filters without changing still-image Analysis (#710).

## Changed

- Speed up the LoRA Picker in Generate, Queues and Workflows: selected LoRAs are available to edit first, and reopening or switching model families reuses rows already prepared (PR #713).
- The standalone LoRA Stack Pilot shows live generation stages and estimated progress for the batch and each running image using the same model as the desktop Activity Bar. Each image shows activity and elapsed time while preparing or waiting for the first DT+ reply. The saved-image count remains separate.

## Fixed

- The standalone LoRA Stack Pilot can link already-saved refinement images when older source requests omitted unset Shift and Auto Shift fields.
- LoRA Stack Pilot batch history distinguishes an unknown DT+ outcome from a failure and explains when a missing exact LoRA blocked submission.

## Upgrade and compatibility

## Validations checklist

## Release audit

- PRs: #711.
- Scope: Version bump 6.6.2.
