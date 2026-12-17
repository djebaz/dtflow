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

The cache header uses a scan compatibility version and the state path, not a script hash. Version 1 caches rebuild once: caches written by different older scripts all used version 1, so that number alone cannot establish compatible scan semantics. From version 2 onward, UI, copy, voting and refinement changes do not invalidate cached scan entries. Bump the version only when the format or meaning of cached scan entries changes.

To compare a cold and warm scan, delete **only** `lora-stack-pilot-scan-cache.jsonl` from the output directory, if present. Run the same command twice without changing DTFlow history between runs. Stop the first server with **Ctrl+C** before starting the second:

```powershell
python tools/lora_stack_pilot.py -r --limit 5
python tools/lora_stack_pilot.py -r --limit 5
```

Compare **Scan completed in …** for elapsed time, cache hits, and rows reprocessed. A cold scan should have zero hits; a warm scan can reuse unchanged usable outputs. Ineligible or missing outputs are still reprocessed, so the warm hit count need not equal the attempt total. The eligible cases should be the same; shuffled image labels may differ.

**Windows cache smoke (no generation):** Use an ignored pilot output directory and disposable saved state with valid artifact paths. Stop the loopback server between launches and keep the same state and output paths throughout.

1. Warm the cache and record hit and reprocessed counts. Temporarily change a display-only label in the Python script, not scan logic or the version. Relaunch: hit and reprocessed counts should stay the same.
2. With no other state changes, update the last-write timestamp of just one previously cached sidecar in the disposable state. Relaunch: there should be one fewer hit and one more reprocessed row than the warm baseline. A repeat launch should be warm again.
3. Temporarily increment `SCAN_CACHE_VERSION` in the smoke checkout and relaunch: the first launch should report zero hits, and the next should be warm. Undo the temporary source edits after smoke.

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

The gallery opens on **Vote**. Open **Results** for a read-only summary of saved SQLite votes. **Refresh** rereads votes and checks refinement readiness without opening a case or scanning the image library. Use **F1** for Vote and **F2** for Results when your browser delivers those keys to the page. If the browser handles either key itself, click the tabs or use Tab, then Left/Right and Enter. The displayed scope is the current ordinary or fresh (`-r`) pass, including earlier capped batches in that same pass. Other passes and legacy JSON exports are not included. Switching back to **Vote** leaves the current case, labels, pending answer and note in place. Voting shortcuts do not work in Results; if a vote or navigation is already saving, let it settle before switching.

Each Results card shows two aligned scales for one recorded context: **Useful target LoRA effect** and **Good enough prompt match**. The first eligible context for each LoRA is held fixed for the gallery. The context includes the exact model, recorded controls (including prompt and seed), ordered companions and target asset. **Sweet spot** marks only observed positive weights accepted on both scales without conflicting grades. An untested weight between accepted points stays untested. Explicit zero and removal stay distinct; neither is eligible for a target-effect grade. Expand **Details** for context and raw judgments, or the page's **Details** for ordinary Vote statistics.

**Vote on this pair** opens a ready pair of matching saved images to resolve missing or conflicting evidence. Each pair asks just one question. The effective prompt is visible first for prompt match; target and active companions are visible first for target effect. Use **A** (A only), **B** (B only), **T** (Both), **N** (Neither), or **U** (Cannot tell). The first four responses grade both images; Cannot tell records uncertainty without giving either image a grade. Labels don't reveal weights. Voting is unavailable until both images load.

A save advances to another useful pair. If images are missing, the panel names the needed weights and why; if there is no useful test, it returns to the same card with the reason. Reload or restart in the same review pass and reopen the card to continue the pending pair. Existing winner-only votes, ties, legacy refinements, and exploratory judgments are not threshold evidence.

If the original engine and assets support an exact CLI handoff, **Prepare N commands** writes configs only for the missing variants. It preserves the original recorded request and ordered LoRA stack except for the target weight, and uses the original LoRA receipts. Each command generates one image and must be run manually in PowerShell from the checkout with the original DT+ account. Running a command can use credits. Use the copy icon for one command or **Copy both commands** for a newline-separated block in the displayed order; Details keeps the text selectable. Configs contain the original prompt; keep them private. Unsupported engines, unverifiable assets and missing original references have no Prepare action. The pilot never runs commands, calls a provider, generates images or writes the DTFlow attempts database.

**Check for saved images** reconciles committed outputs using the exact config filename recorded in CLI provenance, then checks the request and asset stack. Unrelated or incompatible results do not fill a slot. If one of two outputs arrives, its row stays linked and only the other remains missing. The panel reports missing attempts, failed attempts, and rejected outputs separately. When both rows are linked, **Start vote** opens that exact blind pair. Differences in recorded execution controls are explicitly exploratory and cannot mark either scale as accepted or rejected for the controlled context.

The gallery uses the checkout's canonical DTFlow theme tokens and Qt-inspired control states. No distinct pilot color palette is maintained.

The primary sample counts each completed case once if both saved answers were cast before reveal. Other completed cases, cases with one answer and cases opened without an answer are counted separately. Pairs and triplets are grouped by their actual choices. Counts use the number of cases known to offer each choice as the denominator: a dash means unavailable, not zero votes. **None visible** shows only the count of saved votes, with no denominator or percentage, because historical option availability was not recorded. Agreement compares saved output identities only when both questions picked one image; it does not guess which images tied or turn the answers into a LoRA score.

The completed-case list puts disagreements first and shows the tested weights, both answers and the position in the live queue, when known. Filter this list by target LoRA or active companion count; these filters do not change the pass summary. **Unknown** means saved evidence could not be matched to the pilot's already loaded cases. Discovery statistics omit unfinished cases. Scale cards may show available but unjudged weights from the recorded context. Card Details includes recorded settings and output identities from saved threshold judgments; the gallery remains private.

### Windows browser smoke check

Open the loopback URL in Chrome or Edge and answer one question. Reload and verify that the second question is active and the image labels are unchanged. Reveal settings, reload, and answer or skip the second question; verify that the next case opens only after saving. Go back and edit one answer, checking that the other remains. Stop with **Ctrl+C** and try voting from the still-open page: the pending choice should remain visible without advancing. Relaunch with the same normal settings and check that it restores the first unfinished case, including any previously saved labels and disclosure history. For `-r`, verify reload within the active pass, not a new CLI invocation.

- **Completed history overrides an unfinished row.** In an unused ignored output directory, open the first case in a normal `--limit 1` run and stop after one answer. Run the same command with `-r`, confirm that it opens the same case, and answer or skip both questions. Stop and rerun the original normal command: it must not offer that case as unfinished. The original partial row and the separate completed row must both remain in the review database.
- **Completed batch frees the next slot.** In a separate unused ignored output directory with at least two eligible cases, run normally with `--limit 1` and finish the first case. Stop and rerun the same command; it must open a distinct case. Repeat until no eligible cases remain; then the CLI should report completion without starting a server.
- **Results.** In Chrome or Edge, complete a case before reveal (pick different images), then leave a second case unfinished with a typed, unsaved note. Open Results and compare its pass, counts, tested weights and two answers with the saved votes. Check that the unfinished case's weights are absent and voting shortcuts do nothing. Return to Vote and verify the same case, labels, question, note and focus/scroll where applicable. Open the same URL in a second browser tab and save the next answer there. In the first browser tab, refresh Results and verify that the saved coverage or answer counts change as expected without moving the first tab's case. Reload the first tab before voting again if its saved revision is now stale.
- **Tabs and scales:** At 100% and 125% Windows browser zoom, confirm F1/F2 where the browser delivers them, plus click and keyboard tab navigation. Check the two axes align, status symbols remain readable, Details starts closed, and ordinary Vote retains its case, labels and note.
- **Both and Neither:** In a separate ignored review directory with matching saved images, use **Both** on one pair and confirm both markers become accepted for that criterion. Use **Neither** on another pair and confirm both acquire rejection grades (or become conflicting if already accepted). **Cannot tell** supplies no grade. Reopen Results to verify the judgments persist.
- **One scale, both scales, and gaps:** A weight accepted on only one scale must not be a Sweet spot. A positive weight accepted on both without conflict gets exactly one highlighted point on each scale. With accepted points on either side of an unjudged saved weight, verify it stays hollow and the interval stays unfilled. Explicit zero and removal must never appear as target-effect passes.
- **Blind progression:** With images still loading, neither buttons nor shortcuts may save. Confirm each pair asks only one question and shows its own context before the images. After a confirmed answer, the next useful pair opens or the same card explains what's missing. Preparing commands must never launch a generation.

- **Ready pair:** Open a card with two matching saved images. It must open the blind threshold question directly, with no command step.
- **Missing images and partial return:** Use a supported DT+ context with one positive weight and a removal control, complete its ready comparisons, then check the explicit-zero and lighter-weight plan. Prepare only the missing configurations, confirm one image per command, and reload/restart without changing the review pass. If you separately elect to generate, run one prepared command manually: only its matching committed output should fill a slot. An unrelated output must not count. After the other matching output arrives, check for saved images and use Start vote to open the original blind pair. If execution controls differ, it must be marked exploratory, not counted on the scales.
- **Unsupported engine:** Reach a missing-image plan on an engine with no eligible handoff. Confirm the blocker is shown, no Prepare button is present, and Back returns to the same card without reloading Results.

## What makes a case eligible

- The tool opens the attempts database in read-only mode and uses the committed single-image artifact list, as the application gallery does. It checks matching sidecars and PNG signatures, and reports missing originals and sidecars separately. It does not read ratings or require rated images.
- Matching is limited to straightforward single-output text-to-image attempts with a two- to four-entry ordered stack and recorded prepared-asset hashes. A one-entry result can serve as the removal control for a two-entry stack. The submitted prompt and negative prompt, effective wire configuration, backend and recorded server identity, build, and the rest of the resolved request must match. It only ignores authoring provenance, unique request IDs, and the stack fields checked separately. Missing required evidence, changed trigger text, or changed settings are not treated as matches.
- Cases use the highest available recorded weight and next lighter positive weight, plus a recorded zero-weight or removed-target result if available. A zero-weight entry stays in the submitted stack and is not the same as removing it. Repeated outputs at a weight are represented by one output; case counts are not counts of all pairwise combinations.
- The initial queue covers distinct target LoRAs before repeating one. It favors complete triplets and non-zero recorded seeds, then puts repeats with new companion stacks, prompt pairs, or seeds ahead of less varied repeats. Exact duplicates are removed; lower-ranked eligible cases remain in the uncapped queue. Order is deterministic for the same inputs and options, while display labels are shuffled once per case per pass. The CLI reports cases and distinct targets without printing prompts. No ratings or vote outcomes are used to rank cases, and this is not a statistical sample of the history.
- “Exact” means exact on the recorded controls. A matching checkpoint filename and sampler wire value do not establish the deployed checkpoint hash or independently verify an unrecorded scheduler. This is a screen for useful side-by-side comparisons, not proof of provider determinism, perceived dominance, or attribution to any one LoRA.

### Existing 0.52 reconciliation smoke

Reuse the current pilot output directory and its existing pending 0.52 plan. Open its Results action, then check saved images if needed. The existing CLI output should show **Image ready**. **Start vote** should open a normal comparison when only the DTFlow build differs. Build remains technical metadata; an actual difference in effective settings is still exploratory and cannot affect either scale. Already-saved exploratory judgments are not reclassified. Do not regenerate the image. In another pending pair with two prepared commands, use Copy both commands and paste into a plain-text editor, not PowerShell: expect two complete, quoted commands in display order.
