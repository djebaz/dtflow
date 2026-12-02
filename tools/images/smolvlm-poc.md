# SmolVLM-256M CPU experiment (#657)

Separate from the CLIP evaluation POC. Uses the same newest-first saved-image discovery, inclusive ranks, optional random sampling and safe output identities. No source image, metadata, human rating or production runtime is modified. Both modes use ONNX Runtime CPU and a single 512 x 512 global image (64 visual tokens), with gray letterbox by default or center crop, Lanczos resizing, RGB normalized to [-1, 1]. This deliberately omits the upstream high-resolution tiling path to bound cost; it is not a full processor-parity reproduction.

## Instruct: specific visual questions

Uses [SmolVLM-256M-Instruct](https://huggingface.co/HuggingFaceTB/SmolVLM-256M-Instruct/tree/c2bf2d847b92fbb2abe5a5b6e8825c99efcfade2/onnx), Apache-2.0, published INT8 vision, embeddings and decoder graphs (about 260 MB of weights). First run downloads the assets to ignored `tmp/smolvlm_poc/models/instruct/`. No PyTorch dependency.

```powershell
uv run --with "tokenizers==0.22.2" python tools/images/smolvlm_poc.py -m instruct -r 31-33 -t 2 -a "Are the person's feet visible in this image?;Is the person wearing shoes?"
```

The two default questions are the same as those in the example. `-a` supplies other independent semicolon-separated yes/no questions. Image features are computed once; each question runs a fresh decoder prefill with the multimodal Instruct prompt and no generated continuation. The POC reports the probability mass of distinct single-token yes/no spellings (including case and leading-space variants), conditional Yes preference `P(yes)/(P(yes)+P(no))`, and the top token in the local report. This is not a calibrated probability of visual truth. Low combined answer mass means a binary interpretation is particularly unreliable.

## Base: free-form caption continuation

[SmolVLM-256M-Base](https://huggingface.co/HuggingFaceTB/SmolVLM-256M-Base) (Apache-2.0) is evaluated as an image-conditioned text continuation, without forcing a chat or yes/no answer. By default the prompt consists of the beginning-of-sequence token and the global image block. Optionally add a raw continuation prefix, such as `-q "A photo of"`. The caption is generated greedily with at most 32 new tokens by default; change this using `-n` (1–128). EOS, an utterance-ending token, or an unexpected new image token terminates generation. Caption quality, omissions and hallucinations require visual inspection; an omitted detail is not evidence that it is absent.

No published Base ONNX export was verified. Prepare once on a modern machine (not necessarily the legacy Windows CPU) using an isolated uv environment:

```powershell
uv run --no-project --python 3.11 --index https://download.pytorch.org/whl/cpu --with "torch==2.8.0" --with "transformers==4.49.0" --with "onnx==1.19.1" --with "onnxruntime==1.23.2" --with "numpy==2.3.5" python tools/images/prepare_smolvlm.py
```

The helper resolves the upstream revision once, retains the source hashes, exports separate global-image, token embedding and decoder graphs, quantizes constant matrix weights, and records asset hashes. Embeddings remain FP32. Copy `tmp/smolvlm_poc/models/base/` including its manifest and processor configuration to the same repository-relative location on the inference machine. Export and parity remain unverified. The initial Base decoder has no KV cache and recomputes the token prefix on each step; image features are reused. Caption generation is consequently expected to be slower than one Instruct question. The performance comparison is between tasks, not just model sizes.

```powershell
uv run --with "tokenizers==0.22.2" python tools/images/smolvlm_poc.py -m base -r 31-33 -t 2 -n 16
```

## Evidence

Local HTML and shared JSONL are in ignored `tmp/smolvlm_poc/logs/`. The HTML includes original image links, captions or question scores and top tokens, plus timing. Do not share it unintentionally: it contains private image-derived descriptions and question text. JSONL records numeric question preferences and answer mass, safe output IDs, asset identity/hash, timings, peak process RSS, generated token count, finish reason, failures and completion. Captions, question text and custom caption prefixes are not included in shared diagnostics. Compare matched output IDs, not ranks if saved history changes.

Start with a single image or three images; expand only after confirming the expected behavior and cost. No agent-run model download, conversion, tests, inference, renders, or CI dispatch. Legacy CPU compatibility, output quality, runtime and numerical parity remain unverified.
