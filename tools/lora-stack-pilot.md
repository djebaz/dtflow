# Private LoRA stack pilot

From the DTFlow checkout on Windows, run:

```powershell
python tools/lora_stack_pilot.py --limit 5
```

The tool uses only the Python standard library, plus Git to check paths inside a checkout. Run it from the directory containing `.dtflow`, or supply `--state`. Use `--target` with the full LoRA identifier to narrow the results. Open the printed `http://127.0.0.1:<port>/` URL in your browser, not the HTML file directly. The server binds only to loopback on a free port and serves the current gallery and its selected images. Keep the terminal open while reviewing; press **Ctrl+C** there to stop the server. Nothing is uploaded or served to the network.

The tool reports its build stages and throttled counts of attempts processed and usable images, then prints the gallery path and URL. The default output is `./tmp/lora-stack-pilot/` relative to the invocation directory; use `-o DIR` or `--output-dir DIR` to change it. The tool creates missing directories and writes directly to `DIR/index.html`. It can replace that file on a rerun but does not replace older votes. If no cases qualify or all eligible cases have been reviewed, it writes nothing and does not start a server. The output must be outside `.dtflow` and the selected state directory. For an output inside a Git checkout, ignore the whole output directory so the gallery, vote files, and temporary save files are ignored and untracked. DTFlow already ignores the default `tmp/` path.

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

Click **Save votes** to send the current answers to the running local server. It validates the session and answers, writes a new `dtflow-lora-pilot-votes-*.json` next to `index.html`, and reports its path only after the completed file is in place. The browser does not need a folder picker and nothing is sent to Downloads. If a save fails, keep the page open: the answers are still there and you can retry after resolving the error.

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

The gallery is private review material, not sanitized export: its HTML contains prompts and recorded settings even before reveal. Reveal is a display control, not a security boundary. Vote JSON does not copy prompts or paths from the gallery; notes are exported as entered, so don't paste private prompts or paths into them. Don't share either file; remove the gallery and vote file when finished if no longer needed. Selected images are served in place, not copied. Use the printed loopback URL, not a hosted preview.

### Windows browser smoke check

Open the printed loopback URL in Chrome or Edge, answer or explicitly skip both questions in at least one case, and click **Save votes**. Verify that the reported JSON path is beside `index.html` and a second save leaves the first file intact. Stop the server with **Ctrl+C**. Try saving again from the still-open page and check that it reports the connection failure without clearing the answers. Rerun the CLI with the same output directory, without `-r`, and verify that it excludes the completed case.

## What makes a case eligible

- The tool opens the attempts database in read-only mode and uses the committed single-image artifact list, as the application gallery does. It checks matching sidecars and PNG signatures, and reports missing originals and sidecars separately. It does not read ratings or require rated images.
- Matching is limited to straightforward single-output text-to-image attempts with a two- to four-entry ordered stack and recorded prepared-asset hashes. A one-entry result can serve as the removal control for a two-entry stack. The submitted prompt and negative prompt, effective wire configuration, backend and recorded server identity, build, and the rest of the resolved request must match. It only ignores authoring provenance, unique request IDs, and the stack fields checked separately. Missing required evidence, changed trigger text, or changed settings are not treated as matches.
- Cases use the highest available recorded weight and next lighter positive weight, plus a recorded zero-weight or removed-target result if available. A zero-weight entry stays in the submitted stack and is not the same as removing it. Repeated outputs at a weight are represented by one output; case counts are not counts of all pairwise combinations.
- `--limit` covers distinct target LoRAs before repeating one. Within that priority it favors complete triplets, non-zero recorded seeds, and variety in companion stacks, prompt pairs, and seeds. A repeat needs a previously unused prompt pair or seed for its target, so the gallery can contain fewer cases than the limit. Selection is deterministic for the same history and options; display labels are still shuffled. The CLI reports cases and distinct targets selected, without printing prompts. No ratings or votes are used, and this subset is not a statistical sample of the history.
- “Exact” means exact on the recorded controls. A matching checkpoint filename and sampler wire value do not establish the deployed checkpoint hash or independently verify an unrecorded scheduler. This is a screen for useful side-by-side comparisons, not proof of provider determinism, perceived dominance, or attribution to any one LoRA.
