# SmolVLM-256M CPU experiment (#657)

Separate from the CLIP evaluation POC. Uses the same newest-first saved-image discovery, inclusive ranks, optional random sampling and safe output identities. No source image, metadata, human rating or production runtime is modified. Both modes use ONNX Runtime CPU and a single 512 x 512 global image (64 visual tokens), with gray letterbox by default or center crop, Lanczos resizing, RGB normalized to [-1, 1]. This deliberately omits the upstream high-resolution tiling path to bound cost; it is not a full processor-parity reproduction.

## Instruct: specific visual questions

Uses [SmolVLM-256M-Instruct](https://huggingface.co/HuggingFaceTB/SmolVLM-256M-Instruct/tree/c2bf2d847b92fbb2abe5a5b6e8825c99efcfade2/onnx), Apache-2.0, published INT8 vision, embeddings and decoder graphs (about 260 MB of weights). First run downloads the assets to ignored `tmp/smolvlm_poc/models/instruct/`. No PyTorch dependency.

```powershell
uv run --with "tokenizers==0.22.2" python tools/images/smolvlm_poc.py -m instruct -r 31-33 -t 2 -a "Are the person's feet visible in this image?;Is the person wearing shoes?"
```

The two default questions are the same as those in the example. `-a` supplies other independent semicolon-separated yes/no questions. Image features are computed once; each question runs a fresh decoder prefill with the multimodal Instruct prompt and no generated continuation. The POC reports the probability mass of distinct single-token yes/no spellings (including case and leading-space variants), conditional Yes preference `P(yes)/(P(yes)+P(no))`, and the top token in the local report. The report displays one horizontal No/Yes gauge per question, with percentages summing to 100% and a 50% reference marker. The gauge shows conditional preference, not calibrated visual accuracy. Answer mass is the combined probability of the selected Yes/No tokens across the full vocabulary; low mass makes a binary interpretation particularly unreliable. Top token is the single most likely next token in the full vocabulary, and need not be a Yes or No token. The report preserves its whitespace using a quoted representation and shows per-question latency.

Use naturally phrased binary questions ending in question marks, separated by semicolons in `-a`. Question marks are recommended, not required. The script preserves supplied question punctuation for reproducible comparisons and appends `Answer yes or no.` to each question. No inference or scoring changes are needed for the gauges.

## Base: free-form caption continuation

[SmolVLM-256M-Base](https://huggingface.co/HuggingFaceTB/SmolVLM-256M-Base) (Apache-2.0) is evaluated as an image-conditioned text continuation, without forcing a chat or yes/no answer. The prompt contains the beginning-of-sequence token, the global image block and the default text prefix `A detailed photograph showing`. Override the prefix with `-q`, or use an explicitly empty prefix (`-q ""`) to reproduce image-only continuation. Greedy generation defaults to a minimum of 32 new tokens (`-l`, `--min-tokens`) and a maximum of 128 (`-n`, `--tokens`). The minimum defaults to the smaller of 32 and the requested maximum; an explicit minimum must be between zero and the maximum. A minimum of zero permits natural EOS. EOS and other configured stop tokens are excluded from selection before the minimum, but an unexpected image token still ends generation immediately. The minimum counts generated tokens, not words or visible text. Forced continuation can cause repetition, irrelevant text or hallucinations and may substantially increase latency. Caption quality, omissions and hallucinations require visual inspection; an omitted detail is not evidence that it is absent.

No published Base ONNX export was verified. Prepare once on a modern machine (not necessarily the legacy Windows CPU) using an isolated uv environment:

```powershell
uv run --no-project --python 3.11 --index https://download.pytorch.org/whl/cpu --with "torch==2.8.0" --with "transformers==4.49.0" --with "onnx==1.19.1" --with "onnxruntime==1.23.2" --with "numpy==2.3.5" python tools/images/prepare_smolvlm.py
```

The helper resolves the upstream revision once, retains the source hashes, exports separate global-image, token embedding and decoder graphs, quantizes constant matrix weights, and records asset hashes. Embeddings remain FP32. Copy `tmp/smolvlm_poc/models/base/` including its manifest and processor configuration to the same repository-relative location on the inference machine. The owner confirmed both conversion jobs succeeded through the manual workflow from PR #669. Numerical parity remains unverified. The initial Base decoder has no KV cache and recomputes the token prefix on each step; image features are reused. Caption generation is consequently expected to be slower than one Instruct question. The performance comparison is between tasks, not just model sizes.

```powershell
uv run --with "tokenizers==0.22.2" python tools/images/smolvlm_poc.py -m base -r 1 -t 2 -l 32 -n 128
```

## Diagnosing an empty Base caption

The owner has successfully converted the Base graphs using GitHub Actions and loaded and executed them on legacy Windows. The owner reported an empty decoded caption even though the decoder generated eight tokens. The local token trace confirmed that all eight were image-layout/control tokens. With the prefix `A photograph of`, the owner obtained an eight-token natural-language continuation followed by EOS. This confirms that the prefix affects the continuation; it does not establish PyTorch/ONNX parity or caption accuracy. The default prefix and minimum length now target longer descriptions.

To reproduce the original two experiments without forcing additional tokens, use the same image and explicitly disable the minimum:

```powershell
uv run --with "tokenizers==0.22.2" python tools/images/smolvlm_poc.py -m base -r 1 -t 2 -l 0 -n 32 -q ""
uv run --with "tokenizers==0.22.2" python tools/images/smolvlm_poc.py -m base -r 1 -t 2 -l 0 -n 32 -q "A photograph of"
```

The existing prepared Base assets can be reused; no export or download is required for this diagnostic change. Inspect **Base token diagnostics (private)** under the image in the HTML report. It shows the exact prompt IDs, token pieces and raw decoding, generated IDs and raw continuation, the terminal token, per-token decoding with and without special tokens, and five first-step logit candidates. Quoted representations expose otherwise invisible whitespace. The raw continuation excludes the stop token; the full raw output includes it when present.

Empty or whitespace-only decoded captions are now counted as unsuccessful evaluations, produce an `EmptyCaption` failure record with numeric timing and token counts, and are excluded from successful latency and throughput summaries. The report still contains the failed image and token trace. A run containing an empty caption returns a nonzero exit code. Nonempty captions may still be inaccurate; caption correctness requires visual inspection. The report records the minimum and maximum, number of early stop predictions suppressed, and their step/token IDs. First-step alternatives are raw, before any suppression. Image-layout tokens are not suppressed; the failure remains visible if no text is produced.

Token IDs, pieces, decoded text and logits for individual candidate tokens stay in the local report. Share only the diagnostic excerpt if comfortable with its contents. Numerical comparison against the original PyTorch checkpoint (using matched pixels and input IDs) remains a separate investigation; ONNX loading or nonempty output does not establish parity.

## Console progress

Both modes show model preparation and loading, the selected image count, and the current image's position in the batch and saved-image rank. While evaluating an image, the console identifies preprocessing, vision encoding, and decoder work. Base updates after each generated token, with its current count relative to the maximum token budget, average decoder tokens per second, and elapsed image time. Instruct updates after each completed question. The completion line reports the actual token count and stop reason (Base) or question count (Instruct), together with total, vision and decoder times. Failures are shown explicitly and the batch ends with succeeded/failed counts.

In an interactive console, the current progress line is updated in place. When stdout is redirected, progress is written as ordinary lines at stage/question boundaries and approximately every five seconds of token generation. No extra dependency, background timer, console flag, or model preparation is needed. Progress is updated between inference calls; there is no invented percentage or ETA during a single vision encoder or decoder call. Caption text and questions remain private in the HTML report. Structured JSONL event names and payloads are unchanged; measured decoder time includes the small console-update overhead.

## Evidence

Local HTML and shared JSONL are in ignored `tmp/smolvlm_poc/logs/`. The HTML includes original image links, captions or question scores and top tokens, plus timing. Do not share it unintentionally: it contains private image-derived descriptions and question text. JSONL records numeric question preferences and answer mass, safe output IDs, asset identity/hash, timings, peak process RSS, generated token count, requested minimum/maximum, early-stop suppression count, finish reason, failures and completion. Captions, question text and custom caption prefixes are not included in shared diagnostics. Compare matched output IDs, not ranks if saved history changes.

Start with a single image or three images; expand only after confirming the expected behavior and cost. No agent-run model download, conversion, tests, inference, renders, or CI dispatch. The owner confirmed Instruct execution on legacy Windows, Base image-only control-token output and a short text continuation with an explicit prefix. Longer-caption behavior, semantic quality and numerical parity remain unverified.
