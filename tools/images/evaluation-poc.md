# CPU image evaluation POC (#657)

This standalone experiment reads saved DTFlow images and metadata without modifying them. It runs ONNX Runtime CPU inference and writes local HTML reports and shared JSONL diagnostics under `tmp/evaluation_poc/logs/`. No generation, paid inference, automatic ratings or production integration is involved.

## Model choices

| Alias | Model | Precision / preparation |
| --- | --- | --- |
| `s0` (default) | MobileCLIP2-S0 | Published INT8 split export |
| `s2` | MobileCLIP2-S2 | Published INT8 split export |
| `oc` | OpenCLIP ViT-B/32 LAION-2B | Published FP32 split export |
| `tiny` | TinyCLIP ViT-8M/16 Text-3M YFCC15M | Published combined INT8 ONNX, split locally |
| `ov` | OpenVision ViT-Small/16-224 | Experimental local ONNX export with dynamic INT8 matrix weights |

The new options have not yet been executed or benchmarked. Architecture size does not establish accuracy, speed, or support on a CPU without AVX/AVX2.

## TinyCLIP

The first evaluation downloads the selected pinned [ONNX Community export](https://huggingface.co/onnx-community/TinyCLIP-ViT-8M-16-Text-3M-YFCC15M-ONNX/tree/9463a9c508a344c837ffefe9d724f3827bf2dc79) (MIT; combined INT8 graph approximately 24.3 MB), plus its tokenizer. ONNX is required only to extract the image and text embedding subgraphs, not for subsequent inference. The prepared files and source are cached under `tmp/evaluation_poc/models/tinyclip-vit-8m16-int8/`.

First Windows smoke, from the repository root:

```powershell
uv run --with "tokenizers==0.22.2" --with "onnx==1.19.1" python tools/images/evaluation_poc.py -r 1-10 -t 2 -p letterbox -m tiny
```

If ONNX itself is incompatible with the legacy machine, prepare the assets on a modern machine (same checkout) instead:

```powershell
uv run --no-project --python 3.11 --with "onnx==1.19.1" python tools/images/prepare_evaluation_models.py -m tiny
```

Copy the prepared model directory, including `manifest.json`, to the same repository-relative location on the inference machine. Subsequent benchmark commands only need the usual tokenizers override.

TinyCLIP uses 224 × 224 bicubic resizing, CLIP RGB normalization and 77-position text input with EOS padding and an attention mask if required by the export. The extraction utility validates the graph contract; quantized ONNX execution and parity with the original combined graph are unverified.

## OpenVision Small

The [OpenVision Small checkpoint](https://huggingface.co/UCSC-VLAA/openvision-vit-small-patch16-224/tree/f2df52b66536c5e6a6735f006720e28490c5fb1b) is Apache-2.0, with a 224-pixel vision tower, 384-dimensional joint embeddings and an 80-position text tower. Its PyTorch weights are approximately 222 MB. The source [OpenVision tokenizer factory](https://github.com/UCSC-VLAA/OpenVision/blob/main/src/convert_upload/open_clip/factory.py) selects its custom [CLIPS tokenizer](https://github.com/UCSC-VLAA/OpenVision/blob/main/src/convert_upload/open_clip/tokenizer.py), not ordinary BERT text assembly: BOS 1, up to 77 content tokens, EOS 2, zero padding and CLS 101 at position 79. The exporter uses the tiny variant's upstream WordPiece vocabulary as that factory does; its mutable main revision is recorded together with the actual SHA-256. Full tokenizer-cleaning parity is not established.

There is no verified ready-to-use split ONNX distribution. Prepare the checkpoint once on a modern machine with AVX-capable CPU and sufficient memory. This uses a separate uv environment and does not change DTFlow's locked dependencies. The checkpoint loader uses PyTorch weights-only loading and strict state-dict matching. The exporter uses OpenCLIP 3.2.0's compatible model configuration, static batch-one inputs and ONNX opset 17, then dynamically quantizes constant matrix weights. The exact upstream configuration is read from the pinned checkpoint; numerical parity and quantized performance remain unverified.

```powershell
uv run --no-project --python 3.11 --index https://download.pytorch.org/whl/cpu --with "torch==2.8.0" --with "torchvision==0.23.0" --with "open-clip-torch==3.2.0" --with "onnx==1.19.1" --with "onnxruntime==1.23.2" --with "tokenizers==0.22.2" --with "numpy==2.3.5" python tools/images/prepare_evaluation_models.py -m ov
```

The conversion is CPU-only, even on a GPU-equipped machine. Copy `tmp/evaluation_poc/models/openvision-vit-small16-int8/` (at minimum tokenizer.json, vision_model.onnx, text_model.onnx, manifest.json) to the same relative directory on the inference machine. No PyTorch is needed on that machine.

```powershell
uv run --with "tokenizers==0.22.2" python tools/images/evaluation_poc.py -r 1-10 -t 2 -p letterbox -m ov
```

OpenVision uses 224 × 224 bilinear resizing and ImageNet mean/std normalization. The upstream default is squash resize; this POC deliberately retains the requested center-crop/letterbox alternatives for controlled comparison. Missing or invalid prepared assets fail explicitly; there is no silent model fallback.

## Matched semantic comparison

Use the same selection, seed, thread count, preprocessing and exact descriptions across models. Example, after preparation:

```powershell
uv run --with "tokenizers==0.22.2" python tools/images/evaluation_poc.py -r 5124-5175 -t 2 -p letterbox -m tiny -a "the feet of the person are visible on the photograph;a person with her feet visible in the image;the person display her shoes;the person on the image wears shoes"
```

Repeat with `-m ov` and `-m s0`. Use the same previously labeled shoes batch too; ranks are only stable on unchanged history, so compare safe output IDs. The independent probes are encoded once; cached text embeddings and the image embedding are reused. Raw cosine values are not calibrated probabilities and must not be compared as absolute confidence between models. Compare ranking, ROC-AUC, class separation, model-specific thresholds, latency and RAM.

Preparation time is separate from encoder session loading and measured evaluation intervals. Source hashes, preparation versions, prepared asset hashes and selected model identity are recorded in the manifest and benchmark diagnostics. No weights or prepared artifacts belong in Git. For a damaged prepared cache, remove only the corresponding disposable model directory and prepare again.

Validation remains owner-run: first preparation/download, repeated cache reuse, finite scores, output-ID matching, runtime compatibility on legacy Windows, and subsequent semantic/latency comparison. No agent tests, inference, model downloads, conversions, or paid calls were performed.
