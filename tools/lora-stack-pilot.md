# Private LoRA stack pilot

From the DTFlow checkout on Windows, run:

```powershell
python tools/lora_stack_pilot.py --limit 5
```

The tool uses only the Python standard library, plus Git to check paths inside a checkout. Run it from the directory containing `.dtflow`, or supply `--state`. Use `--target` with the full LoRA identifier to narrow the results. Open `./tmp/lora-stack-pilot/index.html` directly in a local browser. The default is relative to the invocation directory; use `-o DIR` or `--output-dir DIR` to change it.

The tool creates missing directories and writes directly to `DIR/index.html`. It can replace that file on a rerun but does not touch other files or votes. If no cases qualify, it writes nothing and leaves any previous gallery in place. The output must be outside `.dtflow` and the selected state directory. Inside a Git checkout, `index.html` must be ignored and untracked (the default `tmp/` path is already ignored in DTFlow).

Compare images at the shared display scale, or click any image to inspect it at native size. Answer the overall preference and other-LoRA questions independently; use **Cannot tell** when you don't know what the other LoRAs were intended to do. You can leave either question at **Skip**. The gallery records whether settings had been revealed at the time of each current answer, even if subsequently hidden. Export JSON before closing or reloading. The browser saves it to its configured downloads location or asks where to save it; DTFlow ratings are never updated.

The gallery is private review material, not sanitized export: its HTML contains the original local image URLs, prompts, and recorded settings even before reveal. Reveal is a display control, not a security boundary. The vote file contains output IDs and anything entered in the notes. Don't share either file; remove the gallery and vote file when finished if no longer needed. Images are referenced in place, not copied. Use a local file tab, not a hosted preview.

## What makes a case eligible

- The tool opens the attempts database in read-only mode and uses the committed single-image artifact list, as the application gallery does. It checks matching sidecars and PNG signatures, and reports missing originals and sidecars separately. It does not read ratings or require rated images.
- Matching is limited to straightforward single-output text-to-image attempts with a two- to four-entry ordered stack and recorded prepared-asset hashes. A one-entry result can serve as the removal control for a two-entry stack. The submitted prompt and negative prompt, effective wire configuration, backend and recorded server identity, build, and the rest of the resolved request must match. It only ignores authoring provenance, unique request IDs, and the stack fields checked separately. Missing required evidence, changed trigger text, or changed settings are not treated as matches.
- Cases use the highest available recorded weight and next lighter positive weight, plus a recorded zero-weight or removed-target result if available. A zero-weight entry stays in the submitted stack and is not the same as removing it. Repeated outputs at a weight are represented by one output; case counts are not counts of all pairwise combinations.
- “Exact” means exact on the recorded controls. A matching checkpoint filename and sampler wire value do not establish the deployed checkpoint hash or independently verify an unrecorded scheduler. This is a screen for useful side-by-side comparisons, not proof of provider determinism, perceived dominance, or attribution to any one LoRA.
