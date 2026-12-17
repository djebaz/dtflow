"""Prepare experimental split ONNX encoders outside the DTFlow runtime.

TinyCLIP splitting needs only ONNX. OpenVision export needs a modern CPU or
GPU-capable machine with PyTorch; run the documented isolated uv command.
No saved DTFlow image or rating is read or written by this tool.
"""

import argparse
import hashlib
import json
import shutil
import tempfile
from pathlib import Path
from urllib.request import urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
MODELS_DIR = ROOT / "tmp" / "evaluation_poc" / "models"
TINY = "tinyclip-vit-8m16-int8"
OV = "openvision-vit-small16-int8"
TINY_REPO = "onnx-community/TinyCLIP-ViT-8M-16-Text-3M-YFCC15M-ONNX"
TINY_REVISION = "9463a9c508a344c837ffefe9d724f3827bf2dc79"
OV_REPO = "UCSC-VLAA/openvision-vit-small-patch16-224"
OV_REVISION = "f2df52b66536c5e6a6735f006720e28490c5fb1b"
OV_VOCAB_REPO = "UCSC-VLAA/openvision-vit-tiny-patch16-224"
TINY_FP32 = "tinyclip-vit-8m16-fp32"
TINY40 = "tinyclip-vit-40m32-int8"
TINY39 = "tinyclip-vit-39m16-int8"
TINY_ALIASES = {"tiny": TINY, "tiny-fp32": TINY_FP32, "tiny40": TINY40, "tiny39": TINY39}
# Each variant has its own cache and pinned published combined graph.
TINY_VARIANTS = {
    TINY: (TINY_REPO, TINY_REVISION, "onnx/model_int8.onnx", "upstream_int8"),
    TINY_FP32: (TINY_REPO, TINY_REVISION, "onnx/model.onnx", "fp32"),
    TINY40: (
        "onnx-community/TinyCLIP-ViT-40M-32-Text-19M-LAION400M-ONNX",
        "737108a175dc6c043d9e64cf738baa91a272f7cb",
        "onnx/model_int8.onnx",
        "upstream_int8",
    ),
    TINY39: (
        "onnx-community/TinyCLIP-ViT-39M-16-Text-19M-YFCC15M-ONNX",
        "3db5c5bb7947742868eaa7aa12ea4649f9d4f082",
        "onnx/model_int8.onnx",
        "upstream_int8",
    ),
}
SPLIT_ASSETS = ("tokenizer.json", "vision_model.onnx", "text_model.onnx")


def download(repo, revision, name, directory):
    """Reuse a completed source file and publish new downloads atomically."""
    path = directory / name
    if path.is_file() and path.stat().st_size:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid4().hex + ".part")
    try:
        print(f"Downloading {repo}: {name}", flush=True)
        with urlopen(f"https://huggingface.co/{repo}/resolve/{revision}/{name}", timeout=60) as response:
            expected = response.headers.get("Content-Length")
            with temp.open("xb") as stream:
                shutil.copyfileobj(response, stream)
        if not temp.stat().st_size or (expected and temp.stat().st_size != int(expected)):
            raise ValueError(f"Incomplete download: {name}")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return path


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepared_assets(model):
    """Accept only a complete prepared pair with matching recorded hashes."""
    directory = MODELS_DIR / model
    manifest = directory / "manifest.json"
    try:
        record = json.loads(manifest.read_text(encoding="utf-8"))
        if record["model"] != model or record["format"] != 1:
            return None
        paths = {name: directory / name for name in SPLIT_ASSETS}
        if all(path.is_file() and digest(path) == record["assets"][name] for name, path in paths.items()):
            return paths
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def publish(model, staging, provenance):
    """Publish prepared files and a manifest last, retaining source provenance."""
    directory = MODELS_DIR / model
    record = dict(
        format=1, model=model, provenance=provenance, assets={name: digest(staging / name) for name in SPLIT_ASSETS}
    )
    for name in SPLIT_ASSETS:
        (staging / name).replace(directory / name)
    manifest = staging / "manifest.json"
    manifest.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    manifest.replace(directory / "manifest.json")


def prepare_tiny(variant=TINY):
    """Extract independent embedding graphs from the selected published CLIP graph."""
    if prepared_assets(variant) is not None:
        return
    try:
        import onnx
    except ImportError as exc:
        raise RuntimeError("TinyCLIP preparation requires ONNX. See evaluation-poc.md.") from exc

    repo, revision, graph_name, precision = TINY_VARIANTS[variant]
    directory = MODELS_DIR / variant
    source = directory / "source"
    graph = download(repo, revision, graph_name, source)
    tokenizer = download(repo, revision, "tokenizer.json", source)
    # The POC shares CLIP preprocessing across these variants. Check the
    # published processor before preparing a new cache, rather than silently
    # applying that transform to a checkpoint with different requirements.
    processor = download(repo, revision, "preprocessor_config.json", source)
    config = json.loads(processor.read_text(encoding="utf-8"))
    expected = {
        "crop_size": {"height": 224, "width": 224},
        "size": {"shortest_edge": 224},
        "resample": 3,
        "image_mean": [0.48145466, 0.4578275, 0.40821073],
        "image_std": [0.26862954, 0.26130258, 0.27577711],
        "rescale_factor": 1 / 255,
        "do_resize": True,
        "do_center_crop": True,
        "do_rescale": True,
        "do_normalize": True,
        "do_convert_rgb": True,
    }
    if any(config.get(key) != value for key, value in expected.items()):
        raise ValueError("Unexpected TinyCLIP image processor configuration.")
    model = onnx.load(str(graph), load_external_data=False)
    inputs = {value.name for value in model.graph.input}
    outputs = {value.name for value in model.graph.output}
    if not {"pixel_values", "input_ids"} <= inputs or not {"image_embeds", "text_embeds"} <= outputs:
        raise ValueError("Unexpected TinyCLIP graph contract.")
    text_inputs = ["input_ids"] + (["attention_mask"] if "attention_mask" in inputs else [])
    if inputs - {"pixel_values", *text_inputs}:
        raise ValueError("Unexpected additional TinyCLIP input.")
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        staging = Path(folder)
        for name, ins, out in (
            ("vision_model.onnx", ["pixel_values"], "image_embeds"),
            ("text_model.onnx", text_inputs, "text_embeds"),
        ):
            onnx.utils.extract_model(str(graph), str(staging / name), ins, [out])
        shutil.copyfile(tokenizer, staging / "tokenizer.json")
        publish(
            variant,
            staging,
            dict(
                repo=repo,
                revision=revision,
                source_asset=graph_name,
                source_sha256=digest(graph),
                tokenizer_sha256=digest(tokenizer),
                processor_sha256=digest(processor),
                onnx=onnx.__version__,
                precision=precision,
            ),
        )


def prepare_openvision():
    """Export the two OpenVision towers, then dynamically quantize matrix weights."""
    if prepared_assets(OV) is not None:
        return
    import onnx
    import onnxruntime
    import open_clip
    import torch
    from onnxruntime.quantization import QuantType, quantize_dynamic
    from open_clip.model import CLIP
    from tokenizers import BertWordPieceTokenizer

    directory = MODELS_DIR / OV
    source = directory / "source"
    config_path = download(OV_REPO, OV_REVISION, "open_clip_config.json", source)
    checkpoint = download(OV_REPO, OV_REVISION, "open_clip_pytorch_model.bin", source)
    # The upstream OpenVision factory selects CLIPS_Tokenizer and the tiny model's
    # vocabulary even for Small; do not substitute standard BERT special tokens.
    vocab = download(OV_VOCAB_REPO, "main", "vocab.txt", source / "clips_vocab")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    model = CLIP(**config["model_cfg"])
    state = torch.load(checkpoint, map_location="cpu", weights_only=True)
    if "state_dict" in state:
        state = state["state_dict"]
    if all(key.startswith("module.") for key in state):
        state = {key[7:]: value for key, value in state.items()}
    model.load_state_dict(state, strict=True)
    model.eval()
    torch.backends.mha.set_fastpath_enabled(False)

    class Vision(torch.nn.Module):
        def forward(self, pixel_values):
            return self.model.encode_image(pixel_values)

    class Text(torch.nn.Module):
        def forward(self, input_ids):
            return self.model.encode_text(input_ids)

    # Register the model on each wrapper so its parameters are exportable,
    # rather than treating trainable tensors as trace constants.
    vision = Vision()
    vision.model = model
    text = Text()
    text.model = model
    ids = torch.zeros((1, 80), dtype=torch.long)
    ids[0, 0], ids[0, 1], ids[0, -1] = 1, 2, 101
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        staging = Path(folder)
        tokenizer = BertWordPieceTokenizer.from_file(str(vocab), lowercase=True)
        tokenizer.save(str(staging / "tokenizer.json"))
        for wrapper, example, name, input_name, output_name in (
            (vision, torch.zeros((1, 3, 224, 224)), "vision_model.onnx", "pixel_values", "image_embeds"),
            (text, ids, "text_model.onnx", "input_ids", "text_embeds"),
        ):
            fp32 = staging / ("fp32_" + name)
            with torch.no_grad():
                torch.onnx.export(
                    wrapper,
                    (example,),
                    str(fp32),
                    input_names=[input_name],
                    output_names=[output_name],
                    opset_version=17,
                    dynamo=False,
                )
            quantize_dynamic(
                str(fp32),
                str(staging / name),
                weight_type=QuantType.QInt8,
                op_types_to_quantize=["MatMul", "Gemm"],
                extra_options={"MatMulConstBOnly": True},
            )
            onnx.checker.check_model(str(staging / name))
        publish(
            OV,
            staging,
            dict(
                repo=OV_REPO,
                revision=OV_REVISION,
                checkpoint_sha256=digest(checkpoint),
                config_sha256=digest(config_path),
                vocabulary_repo=OV_VOCAB_REPO,
                vocabulary_revision="main",
                vocabulary_sha256=digest(vocab),
                onnx=onnx.__version__,
                onnxruntime=onnxruntime.__version__,
                torch=torch.__version__,
                open_clip=getattr(open_clip, "__version__", "unknown"),
                precision="dynamic_int8_matmul",
            ),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-m", "--model", choices=[*TINY_ALIASES, "ov"], required=True)
    args = parser.parse_args()
    variant = TINY_ALIASES.get(args.model, OV)
    if variant == OV:
        prepare_openvision()
    else:
        prepare_tiny(variant)
    print(f"Prepared assets: {MODELS_DIR / variant}")


if __name__ == "__main__":
    main()
