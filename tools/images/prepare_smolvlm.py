"""One-time experimental export of the SmolVLM-256M Base checkpoint.

Run on a modern machine in an isolated uv environment (see smolvlm-poc.md).
The exported graphs are for one 512 x 512 global image and greedy caption continuation.
No DTFlow saved images, production dependencies or ratings are modified.
"""

import hashlib
import json
import shutil
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = ROOT / "tmp" / "smolvlm_poc"
BASE_REPO = "HuggingFaceTB/SmolVLM-256M-Base"
BASE_DIR = SCRATCH / "models" / "base"
BASE_ASSETS = ("config.json", "tokenizer.json", "preprocessor_config.json", "vision.onnx", "embed.onnx", "decoder.onnx")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def base_manifest():
    """Return provenance only if all prepared files match the recorded hashes."""
    try:
        record = json.loads((BASE_DIR / "manifest.json").read_text(encoding="utf-8"))
        if record["repo"] != BASE_REPO or record["format"] != 1:
            return None
        if all(digest(BASE_DIR / name) == record["assets"][name] for name in BASE_ASSETS):
            return record
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def prepare():
    if base_manifest() is not None:
        print(f"Prepared Base assets already available: {BASE_DIR}")
        return
    import onnx
    import torch
    import transformers
    from huggingface_hub import snapshot_download
    from onnxruntime.quantization import QuantType, quantize_dynamic
    from transformers import Idefics3ForConditionalGeneration

    BASE_DIR.mkdir(parents=True, exist_ok=True)
    # Resolve the current upstream revision once, then retain its commit and bytes.
    snapshot = Path(
        snapshot_download(
            BASE_REPO,
            revision="main",
            cache_dir=str(SCRATCH / "hf_cache"),
            allow_patterns=["*.json", "*.safetensors"],
        )
    )
    model = Idefics3ForConditionalGeneration.from_pretrained(
        str(snapshot),
        local_files_only=True,
        torch_dtype=torch.float32,
        attn_implementation="eager",
    ).eval()
    config = model.config
    vision_config = config.vision_config
    if (vision_config.image_size, vision_config.patch_size, config.scale_factor) != (512, 16, 4):
        raise ValueError("Unexpected Base vision configuration.")
    torch.set_num_threads(2)

    class Vision(torch.nn.Module):
        def __init__(self, backbone, connector):
            super().__init__()
            self.backbone = backbone
            self.connector = connector

        def forward(self, pixel_values):
            # For a single full square, every patch is valid and the pretrained
            # position grid is used in raster order. Avoid dynamic bucketization
            # in the upstream variable-size embedding path during ONNX tracing.
            embeddings = self.backbone.embeddings
            hidden = embeddings.patch_embedding(pixel_values).flatten(2).transpose(1, 2)
            hidden = hidden + embeddings.position_embedding.weight.unsqueeze(0)
            hidden = self.backbone.encoder(
                inputs_embeds=hidden,
                attention_mask=None,
                return_dict=True,
            ).last_hidden_state
            return self.connector(self.backbone.post_layernorm(hidden))

    class Decoder(torch.nn.Module):
        def __init__(self, backbone, head):
            super().__init__()
            self.backbone = backbone
            self.head = head

        def forward(self, inputs_embeds, position_ids):
            # All positions are real tokens; construct a dynamic causal mask.
            allowed = position_ids[:, :, None] >= position_ids[:, None, :]
            zero = torch.zeros((), dtype=inputs_embeds.dtype, device=inputs_embeds.device)
            negative = torch.full_like(zero, torch.finfo(inputs_embeds.dtype).min)
            mask = torch.where(allowed, zero, negative).unsqueeze(1)
            hidden = self.backbone(
                inputs_embeds=inputs_embeds,
                attention_mask=mask,
                position_ids=position_ids,
                use_cache=False,
                return_dict=True,
            ).last_hidden_state
            return self.head(hidden[:, -1:, :])

    vision = Vision(model.model.vision_model, model.model.connector).eval()
    embedding = model.get_input_embeddings().eval()
    decoder = Decoder(model.model.text_model, model.lm_head).eval()
    with tempfile.TemporaryDirectory(dir=BASE_DIR) as folder:
        staging = Path(folder)
        for name in ("config.json", "tokenizer.json", "preprocessor_config.json"):
            shutil.copyfile(snapshot / name, staging / name)
        specs = (
            (vision, (torch.zeros(1, 3, 512, 512),), "vision.onnx", ["pixel_values"], "image_features", None, True),
            (
                embedding,
                (torch.zeros(1, 80, dtype=torch.long),),
                "embed.onnx",
                ["input_ids"],
                "inputs_embeds",
                {"input_ids": {1: "sequence"}, "inputs_embeds": {1: "sequence"}},
                False,
            ),
            (
                decoder,
                (torch.zeros(1, 80, config.text_config.hidden_size), torch.arange(80, dtype=torch.long).unsqueeze(0)),
                "decoder.onnx",
                ["inputs_embeds", "position_ids"],
                "logits",
                {"inputs_embeds": {1: "sequence"}, "position_ids": {1: "sequence"}},
                True,
            ),
        )
        for module, example, name, inputs, output, axes, quantize in specs:
            print(f"Exporting Base: {name}", flush=True)
            target = staging / name
            fp32 = staging / ("fp32_" + name) if quantize else target
            with torch.no_grad():
                torch.onnx.export(
                    module,
                    example,
                    str(fp32),
                    input_names=inputs,
                    output_names=[output],
                    dynamic_axes=axes,
                    opset_version=17,
                    dynamo=False,
                )
            if quantize:
                quantize_dynamic(
                    str(fp32),
                    str(target),
                    weight_type=QuantType.QInt8,
                    op_types_to_quantize=["MatMul", "Gemm"],
                    extra_options={"MatMulConstBOnly": True},
                )
            onnx.checker.check_model(str(target))
        record = {
            "format": 1,
            "repo": BASE_REPO,
            "revision": snapshot.name,
            "precision": "dynamic_int8_matmul_fp32_embeddings",
            "torch": torch.__version__,
            "transformers": transformers.__version__,
            "onnx": onnx.__version__,
            "assets": {name: digest(staging / name) for name in BASE_ASSETS},
            "source_weights": {path.name: digest(path) for path in snapshot.glob("*.safetensors")},
        }
        for name in BASE_ASSETS:
            (staging / name).replace(BASE_DIR / name)
        manifest = staging / "manifest.json"
        manifest.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        manifest.replace(BASE_DIR / "manifest.json")
    print(f"Prepared Base assets: {BASE_DIR}")


if __name__ == "__main__":
    prepare()
