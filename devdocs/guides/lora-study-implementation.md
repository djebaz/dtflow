# LoRA Study: implementation handoff

The design Preview for #718 (part of #714, following #652) is the visual reference for native **Images → Analysis → LoRA Study**. The first implementation should preserve the standalone pilot’s evaluation semantics; embedding the HTML or porting its HTTP server is not required.

## Sources of truth

- `tools/lora_stack_pilot.html`: standalone screens, vocabulary, action availability and keyboard interactions.
- `tools/lora_stack_pilot.py`, `tools/lora_stack_discovery.py`, `tools/lora_stack_refine.py`, `tools/lora_stack_results.py`: matching, refinement, session and evidence rules.
- `src/dtflow/ui/forms/lora_study.ui`, shared Qt styling, and the `lora-study` Preview category: native visual reference.
- `tools/ui/preview_lora_study*.py`: synthetic fixture data, not a production persistence or dispatch implementation.

## #716: voting and session continuity

- Keep Vote, Results and LoRAs to test as separate sub-tabs. Keep the question above the images and lock the artwork geometry within a case. Use the existing native focus/selection styles and display shortcut hints using the actual bindings. Scope vote shortcuts to the active Vote view without hijacking text entry or global shortcuts; include physical AZERTY number-row and numpad verification on Windows.
- Preserve the pilot’s case matching, result ordering, questions and answer options, note handling, skip/tie semantics, edits and resume position. Do not expose variant identity or weight before reveal. In Refine’s target-effect question only, label the zero control; distinguish zero from removal. Reveal does not delete existing answers or stop further voting; judging after reveal must not count as blind evidence.
- Reuse the pilot’s stable case and output identities for the native session. Store native votes separately in `<state>/lora-study.sqlite3`; native Review resumes the first unfinished case, or an unfinished saved refinement. Do not read, import, or modify standalone review files. Preserve the display order, committed question-level evidence and Reveal state across restarts. Do not migrate per-image ratings into blind votes.
- Preserve the standalone workflow until native parity and Windows usability have been reviewed.

## #715: results and LoRAs to test

- Preserve Analysis priority groups and A–Z ordering, target and active-companion filters, completed-case scope, answer summaries, coverage, preference tables and Discovery set evidence. Keep per-LoRA diagnostics inside its card and global session details at the bottom, both collapsed by default. Keep diagnostic tables dense.
- Render Prompt match and LoRA effect on the same axis. Directly judged accepted bands, direct overlap, separate Discovery halos and estimated sweet spots are distinct evidence. Rejected/uncertain grades interrupt confirmed runs; Discovery barriers clip halos. Axis ticks are judged weights. Keep an estimate visually distinct from acceptance, and keep removal outside the numeric axis.
- Use the existing pilot projection for counts, denominators, coverage and ordering. The same saved session and filters should produce the same results. Preserve star-rating charts separately; opening LoRA Study must not rewrite them.
- Match the checklist: filter names, check or uncheck all, apply or reset a draft. Unchecked LoRAs are excluded as targets **and companions**; saved votes remain intact. Applying changes updates eligibility and the results projection. Do not silently drop votes when the scope changes.
- Results read the native review session only, with one result per case identity; standalone votes and sessions remain in the standalone tool. A saved case can be inspected without silently revealing the variant mapping. Saved-image voting is live. Refinement proposals and queue-backed handoffs follow the rules below.

## #717: refinement and Queues

Project enabled actions from the actual pilot state and recorded engine. Do not infer queue readiness from elapsed time or from a widget being visible.

| State | Native destination or action |
| --- | --- |
| All required saved variants verified | Start or resume the blind refinement vote. |
| Variants missing; generation eligible | Show saved and missing weights. Recheck saved images, add/remove the comparison from a draft batch, or offer explicit generation confirmation. |
| Manual commands eligible | Show prepared commands by variant with copy controls; offer Prepare only if the pilot permits it. The Preview uses inert example text. |
| Existing run in progress or failed | Show a compact readiness summary and open the corresponding lot in Queues. Progress stays in DTFlow’s bottom activity bar; retry/cancel belong to Queues. |
| Narrow interval or recoverable blocker | Allow checking saved images when the pilot permits it, without exposing an unavailable generation action. |
| Unsupported engine or other hard blocker | Show the reason, with no generate action. |
| Grid or boundary eligible | Show this action only when the pilot’s rule applies. Preview proposed weights, reuse saved anchors, and require explicit confirmation for missing variants. |

- Keep the effective prompt, seed, checkpoint, companion stack and other recorded controls fixed within each comparison. Prefer eligible saved images; vary only the target according to the pilot’s rules.
- Confirmation shows image count, engine, credit implications and applicable asset handling. **Create paused queue** creates no generation request to the provider and opens the exact lot. Only **Start** in Queues permits dispatch. Never dispatch from opening a view, checking saved images, preparing PowerShell commands, or running Preview.
- Return to the blind vote only when the required outputs are verified. The native review database pins the queue ID and the original slot requests; in-place retries and variants returned to pending before submission retain the slot, including on restart. Only the matching committed PNG and sidecar from its current request can unlock its vote. A missing queue or an unknown outcome is not permission to recreate a batch. Standalone review files stay separate.

## Review and validation

The local Preview is synthetic and checks visual and interaction coverage, not live queue, persistence, shortcut or rendering performance parity. Use the existing render command:

```sh
uv run --frozen python tools/ui/preview_states.py --category lora-study --fast --out tmp/ui-previews/lora-study
```

Compare the catalogued standard and compact states, inspect/reveal/edit, conditional Results destinations, checklist and in-progress/failed/ready follow-ups. For functional PRs, use the existing acceptance comments in #716, #715 and #717, with Windows verification of keyboard focus, native vote resumption and explicit Queues handoff.
