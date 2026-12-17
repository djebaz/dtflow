# Private LoRA stack pilot

From the DTFlow checkout on Windows, run:

```powershell
python tools/lora_stack_pilot.py
```

The tool uses only the Python standard library, plus Git to check paths inside a checkout. Run it from the directory containing `.dtflow`, or supply `--state`. Use `--target` with the full LoRA identifier to narrow the results. Once the server is ready, the tool prints the `http://127.0.0.1:<port>/` URL and opens it in your default browser. Use `--no-open` to skip automatic opening. If the browser does not open, use the printed URL manually, not the HTML file directly. The server binds only to loopback on a free port and serves the current gallery and its selected images. Keep the terminal open while reviewing; press **Ctrl+C** there to stop the server. Nothing is uploaded or served to the network.

The tool reports its build stages and throttled counts of attempts processed and usable images, then prints the gallery path and URL. The default output is `./tmp/lora-stack-pilot/` relative to the invocation directory; use `-o DIR` or `--output-dir DIR` to change it. The gallery loads only the current case and its images. There is no case limit by default; use `--limit N` to cap a smoke review. If eligible cases exist but there is nothing left to vote on, the gallery still opens for Results. The output must be outside `.dtflow` and the selected state directory. In a Git checkout, ignore the whole output directory, including the review database and its transaction journal. DTFlow already ignores the default `tmp/` path.

## Scan cache and progress

The progress percentage counts all successful-attempt rows examined, including unusable rows and cache hits. The total and the scan use the same read-only SQLite snapshot. The final scan line reports elapsed time, cache hits, and reprocessed rows before case selection starts.

The private, rebuildable cache is `lora-stack-pilot-scan-cache.jsonl` beside `index.html`. It contains parsed settings and file fingerprints, not image bytes or votes. The CLI still checks that originals and sidecars exist at safe paths and that their identities and file stats match. Missing or invalid caches are rebuilt; if the directory cannot safely hold an ignored, untracked cache, the CLI continues without one. A completed scan can refresh the cache even when it doesn't write a new gallery. The cache is independent of `--limit`, `--target`, and `-r`.

To compare a cold and warm scan, delete **only** `lora-stack-pilot-scan-cache.jsonl` from the output directory, if present. Run the same command twice without changing DTFlow history between runs. Stop the first server with **Ctrl+C** before starting the second:

```powershell
python tools/lora_stack_pilot.py -r --limit 5
python tools/lora_stack_pilot.py -r --limit 5
```

Compare **Scan completed in …** for elapsed time, cache hits, and rows reprocessed. A cold scan should have zero hits; a warm scan can reuse unchanged usable outputs. Ineligible or missing outputs are still reprocessed, so the warm hit count need not equal the attempt total. The eligible cases should be the same; shuffled image labels may differ.

## Saving votes and local history

Each explicit answer or skip is saved in a local SQLite transaction before the next question or case opens. If saving fails, the selected choice stays visible. Keep the page open and use **Retry**. Retrying an acknowledged write whose response was lost does not cast a second vote; an older tab cannot overwrite a newer revision. Notes are saved with the next answer, reveal, or navigation, or immediately with **Save note**.

Queue progress lives in `lora-stack-pilot-review.sqlite3` beside `index.html`, separate from the rebuildable scan cache and old exports. Reload to resume at the first unfinished case with the same labels and reveal history. To resume after stopping the server, rerun with the same state directory, output directory, `--target`, and `--limit`, then use the newly printed URL. Normal runs count completed cases from other local passes and from existing schema-2 vote JSONs beside `index.html`, without modifying those exports. Both questions must be explicitly answered in the same record or export: **Skip** counts; unanswered does not. Partial answers from separate passes or exports are never combined. An unreadable or invalid pilot export stops normal gallery creation and is identified by filename.

On a normal restart, completed history takes precedence over an opened or partially answered case; its saved row stays intact. A capped batch with unfinished cases keeps its order and labels and lets you revisit its completed cases. After finishing a capped batch, rerun the same command to review the next batch from the remaining cases. Finished batches do not consume the next limit, and their votes stay in the database.

Use `-r` or `--ignore-history` to start a fresh pass without applying prior votes to selection. This flag takes no filename; `--target` and `--limit` work as usual. Reloading the browser resumes that active pass. Running the CLI again with `-r` starts a **different** pass without overwriting the earlier one.

## Voting

Review one case at a time. The fixed-height context strip sits immediately above the uncropped images; smaller windows and higher zoom can scroll. Click an image to inspect it at native size. The shared prompt and active companion names do not reveal settings. Target weights, which image has the target disabled or removed, and per-image settings stay hidden until explicit reveal. There are exactly two questions:

1. **Which image best follows the prompt?** The strip shows the shared effective prompt. Use **Full prompt** to read it in a separate scrollable panel. Judge how well the image follows the prompt, not whether you would keep it.
2. **Which image best preserves the intended effects of the other LoRAs?** The strip shows only active companion names, excluding the tested LoRA and zero-weight companions. Scroll the strip if a name doesn't fit. Choose **Cannot tell** if no companions are active or you can't judge their effects; the gallery never answers for you. The answers are not combined into a score.

Use the keyboard or the matching buttons. Each answer or explicit skip advances the review. Shortcuts are off while typing a note or inspecting an image.

- **A/B/C:** Choose one of the displayed images for the current question.
- **T — Tie:** Two or more images are equally best for the current question.
- **N — None fit (fidelity only):** No image follows the prompt well enough, even if one is closer than the others.
- **N — None visible (companion effects only, with at least one active companion):** You know what effects to look for, but none of the displayed images shows them well enough. This is a judgment, not a tie, uncertainty, or a skip.
- **U — Cannot tell:** You cannot make the comparison, for example because you don't know the intended effects of the other LoRAs.
- **S — Skip:** Leave this question unjudged and move on; this is recorded as an explicit skip.

Use **Previous** to revisit a case and **Edit answer** to change one vote without changing the other. The gallery preserves saved notes, image order, and reveal state. You can close the page or stop the server after a save completes without a separate save or export step. DTFlow ratings are never updated.

Vote export schema **2** records the target LoRA identifier and maps each displayed label to its output ID and recorded target weight. Zero weight is `target_weight: 0` with `target_removed: false`; an omitted target is `target_weight: null` with `target_removed: true`. An untouched answer has `choice: null` and `revealed_before_vote: null`, distinct from an explicit `"skip"`. **None visible** is stored as `"none_visible"` under `other_loras`; **None fit** remains `"none_fit"` under `prompt_fidelity`. Existing schema-2 exports remain readable without conversion. Schema 1's `keep` answers are preference votes, not `prompt_fidelity` votes; the gallery does not import or convert older exports.

The gallery and review database are private review material. The database holds case and output IDs, target weights (including zero versus removal), shuffled labels, notes, and answer-time reveal flags. It doesn't copy prompts or output paths into vote records. Notes are saved as entered, so don't paste private prompts or paths into them. Selected images are served in place, not copied. Use the printed loopback URL, not a hosted preview.

## Results

The gallery opens on **Vote**. Open **Results** for a read-only summary of saved SQLite votes. **Refresh** rereads the votes without opening a case or scanning images. The displayed scope is the current ordinary or fresh (`-r`) pass, including earlier capped batches in that same pass. Other passes and legacy JSON exports are not included. Switching back to **Vote** leaves the current case, labels, pending answer and note in place. Voting shortcuts do not work in Results; if a vote or navigation is already saving, let it settle before switching.

Results keeps one card per LoRA, including targets with no recommendation. Discovery measures prompt fidelity and companion effects, not the target's intended effect. A controlled refinement supports a weight recommendation only when both questions pick the same numeric weight. This applies to the tested companion stack and recorded controls, not to nearby weights or a universal range. Expand a card's **Details** for its full identifier and source case, or the page's **Details** for discovery statistics and filters.

**Refine weight** presents a blind pair or triplet: first choose the most useful intended target effect, then the best prompt match. The labels are shuffled once; neither question reveals the mapping. Each answer saves separately from discovery and survives a reload. Open the same card to resume; after the last save you return to that card. The ordinary Vote queue, labels and notes are untouched. Familiar originals may still be recognizable, so this is label blinding, not a way to forget a previously seen image.

**View missing variants** explains which weights or original references are unavailable. Existing matching variants are preferred. A positive-vs-removal pair can call for explicit zero and an intermediate to compare numeric weights; zero is never inferred from removal. Other reviewed pairs may need only one intermediate. If a reference is missing, restore the original; the pilot won't silently replace it.

Use `uv run python tools/lora_stack_pilot.py` from the checkout to enable canonical configuration export. **Prepare commands** writes only the missing variants' credential-free configs to `refinement-configs/` inside the ignored pilot output directory. Commands are for PowerShell, one image per command, and must be run manually with the original DT+ account. The pilot offers no command if the saved request and bindings cannot be represented (including unsupported backend, seed or settings). Each test uses distinct config names, and a different existing config is never overwritten. Configs contain original prompts and are private. Copy reports success only if the browser confirms it; otherwise select and copy manually.

After running the chosen commands yourself, use **Refresh saved images**. The pilot matches the unique config identity recorded by the CLI in request provenance, then verifies committed output metadata against the proposed request and original assets. It does not guess from image filenames. Different recorded server, build, or wire controls make a linked comparison exploratory, not recommendation evidence. Missing or incompatible results stay missing, with no automatic retry. Refinement commands and votes are excluded from discovery statistics. The pilot never runs a command, connects to a provider, submits a queue or writes the main DTFlow database.

The saved DT+ Cloud engine ID `drawthings-cloud` maps to CLI `--backend cloud`. The pilot checks the saved request and looks for the original LoRA receipts in the same local state before offering **Prepare commands**. It does not check the active key with DT+. If the handoff is unavailable, the panel names the engine and the blocker, lists the missing variants, and does not offer a Prepare button.

The primary sample counts each completed case once if both saved answers were cast before reveal. Other completed cases, cases with one answer and cases opened without an answer are counted separately. Pairs and triplets are grouped by their actual choices. Counts use the number of cases known to offer each choice as the denominator: a dash means unavailable, not zero votes. **None visible** shows only the count of saved votes, with no denominator or percentage, because historical option availability was not recorded. Agreement compares saved output identities only when both questions picked one image; it does not guess which images tied or turn the answers into a LoRA score.

The completed-case list puts disagreements first and shows the tested weights, both answers and the position in the live queue, when known. Filter this list by target LoRA or active companion count; these filters do not change the pass summary. **Unknown** means saved evidence could not be matched to the pilot's already loaded cases. Results never shows weights for an unfinished case and does not include prompts, notes, output identities or image paths.

### Windows browser smoke check

Open the loopback URL in Chrome or Edge and answer one question. Reload and verify that the second question is active and the image labels are unchanged. Reveal settings, reload, and answer or skip the second question; verify that the next case opens only after saving. Go back and edit one answer, checking that the other remains. Stop with **Ctrl+C** and try voting from the still-open page: the pending choice should remain visible without advancing. Relaunch with the same normal settings and check that it restores the first unfinished case, including any previously saved labels and disclosure history. For `-r`, verify reload within the active pass, not a new CLI invocation.

- **Completed history overrides an unfinished row.** In an unused ignored output directory, open the first case in a normal `--limit 1` run and stop after one answer. Run the same command with `-r`, confirm that it opens the same case, and answer or skip both questions. Stop and rerun the original normal command: it must not offer that case as unfinished. The original partial row and the separate completed row must both remain in the review database.
- **Completed batch frees the next slot.** In a separate unused ignored output directory with at least two eligible cases, run normally with `--limit 1` and finish the first case. Stop and rerun the same command; it must open a distinct case. Repeat until no eligible cases remain; then the CLI should report completion without starting a server.
- **Results.** In Chrome or Edge, complete a case before reveal (pick different images), then leave a second case unfinished with a typed, unsaved note. Open Results and compare its pass, counts, tested weights and two answers with the saved votes. Check that the unfinished case's weights are absent and voting shortcuts do nothing. Return to Vote and verify the same case, labels, question, note and focus/scroll where applicable. Open the same URL in a second browser tab and save the next answer there. In the first browser tab, refresh Results and verify that the saved coverage or answer counts change as expected without moving the first tab's case. Reload the first tab before voting again if its saved revision is now stale.
- **Results cards at 100% zoom.** In Chrome or Edge on Windows, compare a real split result and an inconclusive result. Check that the verdicts and primary actions are easy to tell apart at a glance, both outcome labels remain legible, and Details is collapsed. Tab to the primary actions and verify visible focus.
- **Blind refinement.** Open a ready comparison, verify the labels expose no weights, answer once and reload. Reopen the same card, finish the second question and verify the recommendation (or no recommendation) against the saved picks. Confirm discovery counts, reveal flags and Vote position are unchanged. A comparison labeled exploratory must not recommend a weight.
- **Missing variants.** Open a card with missing images and prepare commands. Check the unique ignored configs, proposed weights, selectable commands and clipboard feedback. Preparing must not launch anything. If you separately choose to run a command, refresh and verify that only the matching committed output fills the corresponding variant; an unrelated image must not make the comparison ready. Check that references are still required and unavailable variants stay listed.

## What makes a case eligible

- The tool opens the attempts database in read-only mode and uses the committed single-image artifact list, as the application gallery does. It checks matching sidecars and PNG signatures, and reports missing originals and sidecars separately. It does not read ratings or require rated images.
- Matching is limited to straightforward single-output text-to-image attempts with a two- to four-entry ordered stack and recorded prepared-asset hashes. A one-entry result can serve as the removal control for a two-entry stack. The submitted prompt and negative prompt, effective wire configuration, backend and recorded server identity, build, and the rest of the resolved request must match. It only ignores authoring provenance, unique request IDs, and the stack fields checked separately. Missing required evidence, changed trigger text, or changed settings are not treated as matches.
- Cases use the highest available recorded weight and next lighter positive weight, plus a recorded zero-weight or removed-target result if available. A zero-weight entry stays in the submitted stack and is not the same as removing it. Repeated outputs at a weight are represented by one output; case counts are not counts of all pairwise combinations.
- The initial queue covers distinct target LoRAs before repeating one. It favors complete triplets and non-zero recorded seeds, then puts repeats with new companion stacks, prompt pairs, or seeds ahead of less varied repeats. Exact duplicates are removed; lower-ranked eligible cases remain in the uncapped queue. Order is deterministic for the same inputs and options, while display labels are shuffled once per case per pass. The CLI reports cases and distinct targets without printing prompts. No ratings or vote outcomes are used to rank cases, and this is not a statistical sample of the history.
- “Exact” means exact on the recorded controls. A matching checkpoint filename and sampler wire value do not establish the deployed checkpoint hash or independently verify an unrecorded scheduler. This is a screen for useful side-by-side comparisons, not proof of provider determinism, perceived dominance, or attribution to any one LoRA.
