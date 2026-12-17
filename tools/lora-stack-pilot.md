# Private LoRA stack pilot

From the DTFlow checkout on Windows, run:

```powershell
python tools/lora_stack_pilot.py --limit 5
```

The tool uses only the Python standard library, plus Git to check paths inside a checkout. Run it from the directory containing `.dtflow`, or supply `--state`. Use `--target` with the full LoRA identifier to narrow the results. Open `./tmp/lora-stack-pilot/index.html` directly in a local browser. The default is relative to the invocation directory; use `-o DIR` or `--output-dir DIR` to change it.

The tool reports its build stages and throttled counts of attempts processed and usable images, then prints the gallery path. It creates missing directories and writes directly to `DIR/index.html`. It can replace that file on a rerun but does not touch other files or votes. If no cases qualify, or all eligible cases have been reviewed, it writes nothing and leaves any previous gallery in place. The output must be outside `.dtflow` and the selected state directory. Inside a Git checkout, keep the gallery and the `dtflow-lora-pilot-votes-*.json` files ignored and untracked (DTFlow already ignores the default `tmp/` path).

## Saving votes and local history

Open `index.html` directly; no server is needed. In a browser that supports folder access, click **Choose vote folder**, select the directory shown in the gallery, and grant read/write access. The page checks that the folder contains the current gallery but cannot see or verify the folder's absolute path. Click **Save votes** to write a new, randomly named `dtflow-lora-pilot-votes-*.json` next to `index.html`. The open page can reuse the folder while permission lasts; after reloading or reopening, choose it again. The page confirms the save only after closing the written file successfully.

If folder access is unsupported, denied, or blocked for local files, **Download JSON** is a separate fallback you must click explicitly. If the browser downloads elsewhere, move that JSON beside `index.html` to include it in history. Keep both files local and don't replace an earlier vote export.

On the next run, the tool reads schema-2 pilot vote exports beside `index.html`, including `dtflow-lora-pilot-votes.json` and browser-numbered copies. It excludes cases by stable case ID before applying the diversified selection and `--limit`, and reports how many it excluded. Both questions must have a valid explicit answer in one export: **Skip** counts, but unanswered does not. Partial answers from separate exports are not combined. An unreadable or invalid pilot export stops gallery creation and is identified by filename.

Use `-r` or `--ignore-history` to skip reading vote history entirely and review from the full eligible set again. This flag takes no filename; `--target` and `--limit` work as usual. Image labels are shuffled, and old answers are never loaded into the new gallery or changed.

## Voting

Review one case at a time. On desktop, the uncropped images fill the space between the compact shared context and the voting controls. Smaller windows and higher zoom can scroll. Use **Full prompt** to read the shared effective prompt in a separate scrollable panel, or click an image to inspect it at native size. Neither opens the settings. A companion at zero weight throughout the case is marked inactive; judge only effects you recognize from active companions. Target weights, which image has the target disabled or removed, and per-image settings stay hidden until explicit reveal. There are exactly two questions:

1. **Which image best follows the prompt?** Judge how well the image follows the prompt, not whether you would keep it.
2. **Which image best preserves the intended effects of the other LoRAs?** Judge those effects independently of prompt fidelity. The answers are not combined into a score.

Use the keyboard or the matching buttons. Each answer or explicit skip advances the review. Shortcuts are off while typing a note or inspecting an image.

- **A/B/C:** Choose one of the displayed images for the current question.
- **T — Tie:** Two or more images are equally best for the current question.
- **N — None fit (fidelity only):** No image follows the prompt well enough, even if one is closer than the others.
- **U — Cannot tell:** You cannot make the comparison, for example because you don't know the intended effects of the other LoRAs.
- **S — Skip:** Leave this question unjudged and move on; this is recorded as an explicit skip.

Use **Previous** to revisit a case and **Edit answer** to change one vote without changing the other. The gallery preserves notes, image order, and reveal state during navigation, and records whether settings had already been revealed for each current answer. Use **Save votes** before closing or reloading; DTFlow ratings are never updated.

Vote export schema **2** records the target LoRA identifier and maps each displayed label to its output ID and recorded target weight. Zero weight is `target_weight: 0` with `target_removed: false`; an omitted target is `target_weight: null` with `target_removed: true`. An untouched answer has `choice: null` and `revealed_before_vote: null`, distinct from an explicit `"skip"`. Schema 1's `keep` answers are preference votes, not `prompt_fidelity` votes; the gallery does not import or convert older exports.

The gallery is private review material, not sanitized export: its HTML contains the original local image URLs, prompts, and recorded settings even before reveal. Reveal is a display control, not a security boundary. Vote JSON does not copy prompts or paths from the gallery; notes are exported as entered, so don't paste private prompts or paths into them. Don't share either file; remove the gallery and vote file when finished if no longer needed. Images are referenced in place, not copied. Use a local file tab, not a hosted preview.

### Windows browser smoke check

Open the generated `index.html` directly in Chrome or Edge, choose the expected vote folder, answer or explicitly skip both questions in at least one case, and click **Save votes**. Verify that a new JSON appears beside `index.html` and that a second save leaves the first file intact. Run the CLI again with the same output directory, without `-r`, and verify that it reports excluding the completed case. If the browser blocks folder access, verify that it explains the limitation and that only an explicit **Download JSON** click requests a download.

## What makes a case eligible

- The tool opens the attempts database in read-only mode and uses the committed single-image artifact list, as the application gallery does. It checks matching sidecars and PNG signatures, and reports missing originals and sidecars separately. It does not read ratings or require rated images.
- Matching is limited to straightforward single-output text-to-image attempts with a two- to four-entry ordered stack and recorded prepared-asset hashes. A one-entry result can serve as the removal control for a two-entry stack. The submitted prompt and negative prompt, effective wire configuration, backend and recorded server identity, build, and the rest of the resolved request must match. It only ignores authoring provenance, unique request IDs, and the stack fields checked separately. Missing required evidence, changed trigger text, or changed settings are not treated as matches.
- Cases use the highest available recorded weight and next lighter positive weight, plus a recorded zero-weight or removed-target result if available. A zero-weight entry stays in the submitted stack and is not the same as removing it. Repeated outputs at a weight are represented by one output; case counts are not counts of all pairwise combinations.
- `--limit` covers distinct target LoRAs before repeating one. Within that priority it favors complete triplets, non-zero recorded seeds, and variety in companion stacks, prompt pairs, and seeds. A repeat needs a previously unused prompt pair or seed for its target, so the gallery can contain fewer cases than the limit. Selection is deterministic for the same history and options; display labels are still shuffled. The CLI reports cases and distinct targets selected, without printing prompts. No ratings or votes are used, and this subset is not a statistical sample of the history.
- “Exact” means exact on the recorded controls. A matching checkpoint filename and sampler wire value do not establish the deployed checkpoint hash or independently verify an unrecorded scheduler. This is a screen for useful side-by-side comparisons, not proof of provider determinism, perceived dominance, or attribution to any one LoRA.
