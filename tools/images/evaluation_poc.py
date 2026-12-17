"""CPU-only CLIP evaluation POC (Refs #657).

Run with uv run --with "tokenizers==0.22.2" python tools/images/evaluation_poc.py -r 1-10.
Random sample: add -s 100 to draw 100 distinct images from the latest 5000.
Use -r to override the sampling pool and -d to repeat a draw on unchanged history.
Use -p letterbox to compare full-frame evaluation against the default center crop.
Use -m s2 for MobileCLIP2-S2 INT8 or -m oc for OpenCLIP LAION-2B FP32; the default is S0.
Use -m tiny, tiny-fp32, tiny40, or tiny39 for TinyCLIP; -m ov for OpenVision Small INT8.
Use -q "red jacket, sitting on a bench" to replace the text used for similarity scoring.
Use -a "red jacket; sitting on a bench; standing" to score independent additional descriptions.
Source outputs are read-only; all benchmark evidence and assets live under tmp.
"""

import argparse
import hashlib
import json
import logging
import os
import platform
import random
import shutil
import sys
import traceback
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from time import perf_counter, process_time
from urllib.parse import quote
from urllib.request import urlopen
from uuid import uuid4

from dtflow.core.output_layout import companion_names, parse_final
from dtflow.diagnostics import event
from dtflow.logging_setup import configure_logging
from prepare_evaluation_models import (
    OV,
    OV_REPO,
    OV_REVISION,
    SPLIT_ASSETS,
    TINY_ALIASES,
    TINY_VARIANTS,
    prepared_assets,
    prepare_tiny,
)

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = ROOT / "tmp" / "evaluation_poc"
MODELS = {
    "mobileclip2-s0-int8": "AX1Y2JP/MobileCLIP2-S0-ONNX",
    "mobileclip2-s2-int8": "AX1Y2JP/MobileCLIP2-S2-ONNX",
    "openclip-vit-b32-laion2b-fp32": "amikos/openclip-vit-b-32-laion2b-s34b-b79k-onnx",
    **{model: spec[0] for model, spec in TINY_VARIANTS.items()},
    OV: OV_REPO,
}
ASSETS = ("tokenizer.json", "onnx/vision_model_int8.onnx", "onnx/text_model_int8.onnx")
OPENCLIP = "openclip-vit-b32-laion2b-fp32"
OPENCLIP_ASSETS = ("tokenizer.json", "vision_model.onnx", "text_model.onnx")
# Pinned split export; see upstream manifest for the source checkpoint and I/O contract.
OPENCLIP_REVISION = "248a2ed76a7189fc080e654e36930171331ef085"
OPENCLIP_HASHES = {
    "tokenizer.json": "b556ac8c99757ffb677208af34bc8c6721572114111a6e0aaf5fa69ff0b8d842",
    "vision_model.onnx": "7e14f76233d0c840c0621b1ef68f5877efe9357850782b1bbaf0c01693f73b43",
    "text_model.onnx": "252b86e0ef1fc95b22cfd52fbf647142727fdbecc152556ffe0fba0b10a80370",
}
# Experimental CLIP-IQA-style pairs; margins are not calibrated human ratings.
QUALITY_PAIRS = {
    "quality": ("Good photo.", "Bad photo."),
    "sharpness": ("Sharp photo.", "Blurry photo."),
    "aesthetic": ("Beautiful photo.", "Ugly photo."),
}
LOG = logging.getLogger("dtflow.evaluation_poc")


def preprocessing_description(args):
    """Describe the actual image preprocessing for the selected model."""
    if args.model == OV:
        size, interpolation, normalization = 224, "bilinear", "ImageNet mean/std"
    elif args.model == OPENCLIP or args.model in TINY_VARIANTS:
        size, interpolation, normalization = 224, "bicubic", "CLIP mean/std"
    else:
        size, interpolation, normalization = 256, "bilinear", "/255"
    mode = (
        "longest-edge gray letterbox (RGB 128, 128, 128)"
        if args.preprocess == "letterbox"
        else "shortest-edge center crop"
    )
    return f"RGB {size} × {size}; {mode}; {interpolation} resize; {normalization}"


def emit(name, **data):
    event(LOG, "evaluation_poc." + name, data=data)


def failure_data(exc):
    """Record actionable failure locations without logging prompts, paths or locals."""
    frames = traceback.extract_tb(exc.__traceback__)
    data = {
        "error_type": type(exc).__name__,
        "frames": [
            {"module": Path(frame.filename).name, "function": frame.name, "line": frame.lineno} for frame in frames[-8:]
        ],
    }
    if isinstance(exc, AttributeError):
        name = exc.name
        if isinstance(name, str) and name.isidentifier() and len(name) <= 100:
            data["missing_attribute"] = name
        if exc.obj is not None:
            data["object_type"] = type(exc.obj).__name__
    return data


def image_range(value):
    try:
        first, sep, last = value.partition("-")
        start, stop = int(first), int(last if sep else first)
        if not 1 <= start <= stop:
            raise ValueError
        return start, stop
    except ValueError:
        raise argparse.ArgumentTypeError("Use a positive inclusive range, e.g. 1-10.") from None


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-o", "--out", type=Path, default=ROOT / ".dtflow" / "outputs")
    parser.add_argument(
        "-r", "--range", type=image_range, help="Inclusive newest-first ranks (default: 1-10, or 1-5000 with --sample)."
    )
    parser.add_argument("-s", "--sample", type=int, help="Randomly select this many distinct outputs from the range.")
    parser.add_argument("-d", "--seed", type=int, help="Repeat a random draw on unchanged output history.")
    parser.add_argument(
        "-m",
        "--model",
        choices=["s0", "s2", "oc", *TINY_ALIASES, "ov", *MODELS],
        default="s0",
        help="Model: s0/s2, oc, tiny/tiny-fp32/tiny40/tiny39, or ov; default s0.",
    )
    parser.add_argument("-t", "--threads", type=int, choices=[1, 2, 4], default=1)
    parser.add_argument(
        "-p",
        "--preprocess",
        choices=["center-crop", "letterbox"],
        default="center-crop",
        help="Image preprocessing: original center crop or full-frame resize with gray padding.",
    )
    parser.add_argument("-q", "--prompt", help="Override the evaluation prompt for every selected image.")
    parser.add_argument("-a", "--add", help="Additional independent text descriptions, separated by semicolons.")
    args = parser.parse_args()
    if args.add is None:
        args.add = []
    else:
        args.add = [part.strip() for part in args.add.split(";")]
        if not all(args.add):
            parser.error("--add requires nonblank semicolon-separated descriptions.")
    if args.prompt is not None and not args.prompt.strip():
        parser.error("--prompt must not be blank.")
    args.model = {
        "s0": "mobileclip2-s0-int8",
        "s2": "mobileclip2-s2-int8",
        "oc": OPENCLIP,
        **TINY_ALIASES,
        "ov": OV,
    }.get(args.model, args.model)
    if args.sample is not None and args.sample < 1:
        parser.error("--sample must be positive.")
    if args.sample is None and args.seed is not None:
        parser.error("--seed requires --sample.")
    if args.range is None:
        args.range = (1, 5000) if args.sample is not None else (1, 10)
    if args.sample is not None and args.seed is None:
        args.seed = random.SystemRandom().randrange(2**32)
    return args


def discover(root):
    """Select modern final PNGs only, with sidecar mtime as a save-time proxy."""
    if not root.is_dir():
        raise FileNotFoundError("Output folder does not exist.")
    rows = []
    for folder in root.iterdir():
        if not folder.is_dir():
            continue
        for image in folder.glob("*.png"):
            parsed = parse_final(image.name)
            if not parsed or parsed[0] is None:
                continue
            attempt, ordinal = parsed
            companions = companion_names(folder.name, image.name, attempt, ordinal)
            if not companions:
                continue
            sidecar = folder / companions[0]
            try:
                timestamp = sidecar.stat().st_mtime_ns
                basis = "sidecar_mtime"
            except OSError:
                timestamp = image.stat().st_mtime_ns
                basis = "image_mtime_fallback"
            rows.append((timestamp, attempt, ordinal, image, sidecar, basis))
    return sorted(rows, key=lambda row: (-row[0], row[1], row[2], row[3].as_posix()))


def prompt_for(row):
    _, attempt, ordinal, image, sidecar, _ = row
    doc = json.loads(sidecar.read_text(encoding="utf-8"))
    if doc.get("attempt_id") != attempt or doc.get("schema_version") != 2:
        raise ValueError("Sidecar identity or schema mismatch.")
    artifacts = doc["artifacts"]
    if ordinal >= len(artifacts):
        raise ValueError("Output ordinal missing in sidecar.")
    artifact = artifacts[ordinal]
    recorded_name = artifact["path"].replace(chr(92), "/").rsplit("/", 1)[-1]
    if recorded_name != image.name:
        raise ValueError("Final image is not declared by the sidecar.")
    prompt = doc["request"]["prompt"]
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Original prompt is missing.")
    return prompt


def acquire(model):
    """Download only selected assets into the selected model cache."""
    upstream = MODELS[model]
    if model in TINY_VARIANTS or model == OV:
        started = perf_counter()
        paths = prepared_assets(model)
        cached = paths is not None
        if not cached:
            if model == OV:
                print(
                    "OpenVision requires a one-time export on a modern machine. See tools/images/evaluation-poc.md.",
                    file=sys.stderr,
                )
                raise FileNotFoundError("OpenVision prepared encoders unavailable.")
            print(
                "Preparing TinyCLIP split encoders; see tools/images/evaluation-poc.md if ONNX is missing.", flush=True
            )
            prepare_tiny(model)
            paths = prepared_assets(model)
        if paths is None:
            raise ValueError("Prepared encoders missing or invalid.")
        manifest = json.loads((SCRATCH / "models" / model / "manifest.json").read_text(encoding="utf-8"))
        emit(
            "prepared_model",
            model=upstream,
            provenance=manifest["provenance"],
            preparation_ms=(perf_counter() - started) * 1000,
            cache_hit=cached,
        )
        for name, path in paths.items():
            emit(
                "asset",
                model=upstream,
                asset=name,
                cache_hit=cached,
                size_bytes=path.stat().st_size,
                sha256=manifest["assets"][name],
            )
        return paths
    model_dir = SCRATCH / "models" / model
    paths = {}
    revision = OPENCLIP_REVISION if model == OPENCLIP else "main"
    for name in OPENCLIP_ASSETS if model == OPENCLIP else ASSETS:
        path = model_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        cached = path.is_file() and path.stat().st_size > 0
        started = perf_counter()
        expected_hash = OPENCLIP_HASHES.get(name) if model == OPENCLIP else None
        digest = None
        if cached and expected_hash:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            cached = digest == expected_hash
        if not cached:
            temp = path.with_name(path.name + "." + uuid4().hex + ".part")
            try:
                print(f"Downloading {model}: {name}", flush=True)
                with urlopen(f"https://huggingface.co/{upstream}/resolve/{revision}/{name}", timeout=60) as response:
                    expected = response.headers.get("Content-Length")
                    with temp.open("xb") as output:
                        shutil.copyfileobj(response, output)
                size = temp.stat().st_size
                if size == 0 or (expected and size != int(expected)):
                    raise ValueError("Incomplete model download.")
                if expected_hash:
                    with temp.open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    if digest != expected_hash:
                        print(f"Model download checksum mismatch: {name}", file=sys.stderr)
                        raise ValueError("Model download checksum mismatch.")
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
        if digest is None:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        emit(
            "asset",
            model=upstream,
            asset=name,
            cache_hit=cached,
            size_bytes=path.stat().st_size,
            sha256=digest,
            acquisition_ms=(perf_counter() - started) * 1000,
        )
        paths[name] = path
    return paths


def resources():
    """Return process-lifetime peak RSS in bytes, or None when unsupported."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    *(
                        (name, ctypes.c_size_t)
                        for name in (
                            "PeakWorkingSetSize",
                            "WorkingSetSize",
                            "QuotaPeakPagedPoolUsage",
                            "QuotaPagedPoolUsage",
                            "QuotaPeakNonPagedPoolUsage",
                            "QuotaNonPagedPoolUsage",
                            "PagefileUsage",
                            "PeakPagefileUsage",
                        )
                    ),
                ]

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetCurrentProcess.restype = wintypes.HANDLE
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
            counters = Counters()
            counters.cb = ctypes.sizeof(counters)
            if psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                return int(counters.PeakWorkingSetSize)
            return None
        import resource

        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(value if sys.platform == "darwin" else value * 1024)
    except (OSError, ImportError, AttributeError):
        return None


def cpu_features():
    if sys.platform == "win32":
        import ctypes

        fn = ctypes.windll.kernel32.IsProcessorFeaturePresent
        return {name: bool(fn(index)) for name, index in (("avx", 39), ("avx2", 40))}
    if sys.platform.startswith("linux"):
        try:
            line = next(line for line in Path("/proc/cpuinfo").read_text().splitlines() if line.startswith("flags"))
            flags = line.partition(":")[2].split()
            return {name: name in flags for name in ("avx", "avx2")}
        except (OSError, StopIteration):
            pass
    return {"avx": None, "avx2": None}


def clip_tokens(tokenizer, prompt, start_id, end_id, pad_id=0, *, openvision=False):
    """Encode raw content once and build the fixed CLIP context."""
    encoded = tokenizer.encode(prompt, add_special_tokens=False)
    ids = list(encoded.ids)
    limit = 77 if openvision else 75
    used = ids[:limit]
    result = [start_id, *used, end_id]
    padding_count = (79 if openvision else 77) - len(result)
    assembled = result + [pad_id] * padding_count
    if openvision:
        assembled.append(101)  # Upstream CLIPS tokenizer pools the final CLS position.
    evidence = dict(
        content_count=len(ids),
        retained_count=len(used),
        dropped_count=len(ids) - len(used),
        padding_count=padding_count,
        eos_position=len(used) + 1,
    )
    # Private text and IDs are exclusively for the local HTML report.
    private = dict(
        encoded_text=tokenizer.decode(used, skip_special_tokens=False),
        content_pieces=encoded.tokens[:limit],
        omitted_pieces=encoded.tokens[limit:],
        input_ids=assembled,
    )
    return private["input_ids"], evidence, private


def clip_special_ids(config):
    """Resolve CLIP boundary tokens from the downloaded vocabulary."""
    vocabulary = dict(config["model"]["vocab"])
    vocabulary.update({item["content"]: item["id"] for item in config.get("added_tokens", [])})
    for start, end in (("<|startoftext|>", "<|endoftext|>"), ("<start_of_text>", "<end_of_text>")):
        if start in vocabulary and end in vocabulary:
            return vocabulary[start], vocabulary[end]
    raise ValueError("CLIP start/end tokens not found in tokenizer vocabulary.")


def cosine_similarity(np, image_embedding, text_embedding):
    """Return the finite cosine similarity of two encoder outputs."""
    denominator = float(np.linalg.norm(image_embedding) * np.linalg.norm(text_embedding))
    score = float(np.dot(image_embedding, text_embedding) / denominator) if denominator > 0 else float("nan")
    if not np.isfinite(score):
        raise ValueError("Non-finite cosine similarity.")
    return score


def image_geometry_label(row):
    """Describe the actual spatial transformation in the local report."""
    size = row["encoder_image_size"]
    if row["preprocess_mode"] == "letterbox":
        return (
            f"{size} × {size} letterbox · Gray padding (RGB 128, 128, 128)"
            f" · Left/top/right/bottom: {row['pad_left']}/{row['pad_top']}/"
            f"{row['pad_right']}/{row['pad_bottom']} px"
            f" · Image content retained: 100%"
        )
    return (
        f"{size} × {size} center crop at ({row['crop_left']}, {row['crop_top']})"
        f" · Image area retained: {row['retained_area_percent']:.1f}%"
    )


def display_score(value, *, signed=False):
    """Format a raw cosine or preference margin as readable score points."""
    return f"{100 * value:+.2f}" if signed else f"{100 * value:.2f}"


def write_report(path, args, rows, status):
    """Write a local review report without copying images or logging prompts."""

    def image_url(image):
        try:
            relative = Path(os.path.relpath(image.resolve(), path.parent.resolve())).as_posix()
            return quote(relative, safe="/")
        except ValueError:
            return image.resolve().as_uri()

    def timing(value):
        return "—" if value is None else f"{value:.1f} ms"

    cards = []
    for row in rows:
        url = escape(image_url(row["image"]), quote=True)
        prompt = escape(row["prompt"] if row["prompt"] is not None else "Original prompt unavailable.")
        heading = f"#{row['rank']} · {escape(row['output_id'])}"
        if "cosine_similarity" in row:
            score = display_score(row["cosine_similarity"])
            preferences = []
            for name, (positive, negative) in QUALITY_PAIRS.items():
                margin = row[f"{name}_margin"]
                preferences.append(
                    f"<p><b>{name.capitalize()} preference: {display_score(margin, signed=True)}</b>"
                    f" · {escape(positive)} {display_score(row[f'{name}_positive'])}"
                    f" · {escape(negative)} {display_score(row[f'{name}_negative'])}</p>"
                )
            additional = ""
            if args.add:
                additional = "<h3>Additional semantic scores</h3>" + "".join(
                    f'<p class="prompt">{escape(description)}: <b>{display_score(row["additional_scores"][f"ADD {index}"])}</b></p>'
                    for index, description in enumerate(args.add, 1)
                )
            detail = (
                f"<strong>Prompt cosine similarity: {score}</strong>"
                + additional
                + "<h3>Experimental visual scores</h3>"
                + "".join(preferences)
                + f"<p>Prompt truncated: {'Yes' if row['prompt_truncated'] else 'No'}"
                f" · Text embedding: {'Cached' if row['cache_hit'] else 'New'}</p>"
                f"<p>Content tokens: {row['content_count']} · Used: {row['retained_count']}/{77 if args.model == OV else 75}"
                f" · Omitted: {row['dropped_count']} · Padding: {row['padding_count']}"
                f" · EOS index (zero-based): {row['eos_position']}</p>"
                f"<p>Image: {row['image_width']} × {row['image_height']}"
                f" · Resized: {row['resized_width']} × {row['resized_height']}"
                f" · {image_geometry_label(row)}</p>"
                f'<h3>Decoded content sent to text encoder</h3><p class="prompt">{escape(row["encoded_text"])}</p>'
                f"<details><summary>Tokenization details</summary>"
                f'<h3>Retained token pieces</h3><p class="prompt">{escape(json.dumps(row["content_pieces"], ensure_ascii=False))}</p>'
                f'<h3>Omitted token pieces</h3><p class="prompt">{escape(json.dumps(row["omitted_pieces"], ensure_ascii=False))}</p>'
                f'<h3>Actual input IDs ({80 if args.model == OV else 77} positions)</h3><p class="prompt">{escape(json.dumps(row["input_ids"]))}</p></details>'
                f"<p>Total: {timing(row['total_ms'])} · Image: {timing(row['image_ms'])}"
                f" · Text: {timing(row['text_ms'])} · Tokenization: {timing(row['tokenize_ms'])}"
                f" · Preprocessing: {timing(row['preprocess_ms'])}"
                f" · Visual scoring: {timing(row['quality_score_ms'])}</p>"
            )
        else:
            detail = f"<strong>Failed: {escape(row['error_type'])} ({escape(row['stage'])})</strong>"
        cards.append(
            f'<article><a href="{url}"><img loading="lazy" src="{url}" alt="Output {row["rank"]}"></a>'
            f'<section><h2>{heading}</h2>{detail}<h3>Original prompt</h3><p class="prompt">{prompt}</p></section></article>'
        )

    succeeded = sum("cosine_similarity" in row for row in rows)
    truncated_count = sum(row.get("dropped_count", 0) > 0 for row in rows)

    def flag(name):
        value = getattr(args, name, None)
        return "Unknown" if value is None else ("Yes" if value else "No")

    body = "\n".join(cards)
    start, stop = args.range
    selection = f"Requested ranks: {start}–{stop}"
    if args.sample is not None:
        selection = f"Random sample: {args.sample} · Pool ranks: {start}–{stop} · Seed: {args.seed}"
    text_source = "Original saved prompts" if args.prompt is None else "Shared prompt override"
    override_html = (
        "" if args.prompt is None else f'<h3>Evaluation prompt override</h3><p class="prompt">{escape(args.prompt)}</p>'
    )
    document = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>DTFlow image evaluation</title>
<style>
:root {{color-scheme:dark}}
* {{box-sizing:border-box}} body {{font:15px/1.5 system-ui,sans-serif;color:#e4e7eb;background:#202124;margin:24px auto;padding:0 18px;max-width:1400px}}
article {{display:grid;grid-template-columns:minmax(0,340px) minmax(0,1fr);gap:20px;background:#2c2e32;border:1px solid #494c52;border-radius:8px;padding:16px;margin:16px 0}}
a {{color:#9fc7ff}} details {{background:#24262a;border:1px solid #494c52;border-radius:6px;padding:10px}} summary {{cursor:pointer;color:#c4d8f5}}
img {{display:block;max-width:100%;max-height:520px;object-fit:contain;margin:auto}} h2 {{font-size:16px;overflow-wrap:anywhere;margin:0 0 12px}} h3 {{font-size:14px;margin-bottom:4px}}
strong {{font-size:20px;color:#a8d2ff}} .prompt {{white-space:pre-wrap;overflow-wrap:anywhere;margin-top:0}}
@media(max-width:650px) {{article {{grid-template-columns:1fr}}}}
</style></head><body><h1>DTFlow image evaluation</h1>
<p>Session: {escape(path.stem)} · Model: {escape(args.model)} · Threads: {args.threads} · {escape(selection)}</p>
<p>Text source: {text_source}</p>
{override_html}
<p>Image preprocessing: {escape(args.preprocess)} · {escape(preprocessing_description(args))}. The displayed original image is not modified.</p>
<p>Status: {escape(status)} · Evaluated successfully: {succeeded} · Failed: {len(rows) - succeeded} · Actually truncated: {truncated_count}/{succeeded}</p>
<p>Text context: {80 if args.model == OV else 77} positions, {77 if args.model == OV else 75} content tokens maximum · Export had padding: {flag("export_padding")} · Export had truncation: {flag("export_truncation")}. Both export settings are disabled in memory before manual input assembly. {"CLIPS BOS/EOS, zero padding, final CLS" if args.model == OV else "EOS padding; attention mask when required" if (args.model == OPENCLIP or args.model in TINY_VARIANTS) else "Zero padding"}.</p>
<p>All displayed scores are raw values multiplied by 100 (score points, not percentages). JSONL diagnostics retain raw values. Prompt cosine ranges from −100 to +100 and measures image-text alignment, not a calibrated adherence rating.
Visual preferences are experimental CLIP-IQA-style cosine margins (positive description minus negative description, displayed range −200 to +200; higher favors the positive description). They are independent of the original prompt, not calibrated ratings, and are not combined into an overall score. Style and subject matter can affect them.
Additional semantic scores are independent image-text cosines, in input order, not probabilities or an aggregate rating. Additional descriptions stay in this local report; JSONL records only numbered raw scores.
A dash means no measurement (including cached text encoding). The full original prompt and decoded retained content are shown separately. When an override is active, tokenization and prompt cosine refer to the shared evaluation prompt, not the saved prompt. Decoded text may differ from original whitespace or capitalization because of tokenizer normalization. Raw text and input IDs stay in this local report, not the shared JSONL.
This local report contains private prompts and links to original images; keep it on your machine unless you intend to share them.</p>
{body}</body></html>"""
    temp = path.with_suffix(".html.part")
    try:
        with temp.open("x", encoding="utf-8") as stream:
            stream.write(document)
        if path.exists():
            raise FileExistsError("Report already exists.")
        temp.rename(path)
    finally:
        temp.unlink(missing_ok=True)


def run(args, report_rows):
    emit("stage", stage="import_runtime")
    import numpy as np
    import onnxruntime as ort
    import tokenizers
    from PIL import Image
    from tokenizers import Tokenizer

    emit(
        "runtime",
        onnxruntime=ort.__version__,
        numpy=np.__version__,
        tokenizers=tokenizers.__version__,
        cpu_provider="CPUExecutionProvider",
    )
    rows = discover(args.out)
    start, stop = args.range
    pool = list(enumerate(rows[start - 1 : stop], start))
    requested = args.sample if args.sample is not None else stop - start + 1
    if args.sample is not None:
        selected = sorted(random.Random(args.seed).sample(pool, min(requested, len(pool))))
    else:
        selected = pool
    emit(
        "selection",
        available=len(rows),
        requested=requested,
        selected=len(selected),
        pool_size=len(pool),
        first=start,
        last=stop,
        selection_mode="random" if args.sample is not None else "range",
        sample_seed=args.seed,
        ordering="newest_sidecar_mtime_then_attempt_ordinal",
    )
    print(f"Selected {len(selected)}/{requested} images from {len(pool)} available pool outputs.", flush=True)
    if args.sample is not None:
        print(f"Random sample seed: {args.seed}", flush=True)
    if args.prompt is not None:
        print("Using a shared evaluation prompt override.", flush=True)
    if not selected:
        raise ValueError("No modern saved images in the selected range.")
    assets = acquire(args.model)
    openclip = args.model == OPENCLIP
    tiny = args.model in TINY_VARIANTS
    openvision = args.model == OV
    named_embeddings = openclip or tiny or openvision
    clip_norm = openclip or tiny
    context = 80 if openvision else 77
    size = 224 if named_embeddings else 256
    resampling = Image.Resampling.BICUBIC if clip_norm else Image.Resampling.BILINEAR
    emit("stage", stage="session_options")
    options = ort.SessionOptions()
    options.intra_op_num_threads = args.threads
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    emit("stage", stage="tokenizer_load")
    before = perf_counter()
    config = json.loads(assets["tokenizer.json"].read_text(encoding="utf-8"))
    emit("stage", stage="tokenizer_configure")
    start_id, end_id = (1, 2) if openvision else clip_special_ids(config)
    pad_id = end_id if clip_norm else 0
    args.export_padding = config.get("padding") is not None
    args.export_truncation = config.get("truncation") is not None
    emit(
        "text_input_config",
        export_padding=args.export_padding,
        export_truncation=args.export_truncation,
        context_length=context,
        content_limit=77 if openvision else 75,
        preprocessing_revision=3 if (tiny or openvision) else 2,
    )
    # Disable serialized padding/truncation without changing the cached asset.
    config["padding"] = None
    config["truncation"] = None
    tokenizer = Tokenizer.from_str(json.dumps(config))
    emit(
        "tokenizer_api",
        tokenizer_type=type(tokenizer).__name__,
        tokenizer_module=type(tokenizer).__module__,
        encode_available=callable(getattr(tokenizer, "encode", None)),
    )
    if not callable(getattr(tokenizer, "encode", None)):
        print('Incompatible tokenizer API. Use uv run --with "tokenizers==0.22.2".', file=sys.stderr)
        raise AttributeError("Tokenizer.encode is unavailable.", name="encode", obj=tokenizer)
    tokenizer_ms = (perf_counter() - before) * 1000

    def load(name, expected):
        emit("stage", stage="encoder_load", asset=name)
        before = perf_counter()
        session = ort.InferenceSession(str(assets[name]), sess_options=options, providers=["CPUExecutionProvider"])
        actual = [node.name for node in session.get_inputs()]
        emit("encoder_inputs", asset=name, expected=expected, actual=actual)
        if set(actual) != set(expected) and not (
            tiny and expected == ["input_ids", "attention_mask"] and actual == ["input_ids"]
        ):
            raise ValueError("Unexpected encoder input contract.")
        emit(
            "model_loaded",
            asset=name,
            load_ms=(perf_counter() - before) * 1000,
            providers=session.get_providers(),
            input_name=expected[0],
            input_names=expected,
            threads=args.threads,
            peak_rss_bytes=resources(),
        )
        return session

    names = SPLIT_ASSETS if (tiny or openvision) else OPENCLIP_ASSETS if openclip else ASSETS
    vision = load(names[1], ["pixel_values"])
    text = load(names[2], ["input_ids", "attention_mask"] if clip_norm else ["input_ids"])
    use_mask = any(node.name == "attention_mask" for node in text.get_inputs())
    if named_embeddings:
        for session, name in ((vision, "image_embeds"), (text, "text_embeds")):
            if [node.name for node in session.get_outputs()] != [name]:
                raise ValueError("Unexpected named embedding output contract.")

    def encode_text(token_ids, evidence):
        ids = np.asarray([token_ids], dtype=np.int64)
        feed = {"input_ids": ids}
        if use_mask:
            mask = [1] * (context - evidence["padding_count"]) + [0] * evidence["padding_count"]
            feed["attention_mask"] = np.asarray([mask], dtype=np.int64)
        return text.run(["text_embeds"] if named_embeddings else None, feed)[0].reshape(-1)

    emit(
        "tokenizer_loaded",
        load_ms=tokenizer_ms,
        context_length=context,
        start_token_id=start_id,
        end_token_id=end_id,
        pad_token_id=pad_id,
        truncation="manual",
    )
    # Encode six fixed reference descriptions once per session, outside image timings.
    emit("stage", stage="quality_reference_encoding")
    before = perf_counter()
    references = {}
    for name, pair in QUALITY_PAIRS.items():
        embeddings = []
        for description in pair:
            token_ids, evidence, _ = clip_tokens(
                tokenizer, description, start_id, end_id, pad_id, openvision=openvision
            )
            embeddings.append(encode_text(token_ids, evidence))
        references[name] = embeddings
    emit(
        "quality_references_loaded",
        count=2 * len(references),
        load_ms=(perf_counter() - before) * 1000,
        score_method="cosine_margin_v1",
    )
    cache = {}
    additional_embeddings = {}
    if args.add:
        emit("stage", stage="additional_text_encoding")
        before = perf_counter()
        for index, description in enumerate(args.add, 1):
            token_ids, evidence, _ = clip_tokens(
                tokenizer, description, start_id, end_id, pad_id, openvision=openvision
            )
            additional_embeddings[f"ADD {index}"] = encode_text(token_ids, evidence)
        emit("additional_references_loaded", count=len(additional_embeddings), load_ms=(perf_counter() - before) * 1000)
    successes, failures = [], 0
    total_cpu, total_wall = 0.0, 0.0
    for rank, row in selected:
        timestamp, attempt, ordinal, image, _, basis = row
        identity = f"{attempt}:{ordinal}"
        emit(
            "input",
            rank=rank,
            output_id=identity,
            saved_time_proxy=datetime.fromtimestamp(timestamp / 1e9, UTC).isoformat(),
            timestamp_basis=basis,
        )
        stage = "metadata"
        prompt = None
        try:
            prompt = prompt_for(row)
            evaluation_prompt = prompt if args.prompt is None else args.prompt
            emit("prompt_available", rank=rank, output_id=identity, available=True)
            wall, cpu = perf_counter(), process_time()
            stage = "preprocess"
            before = perf_counter()
            with Image.open(image) as source:
                rgb = source.convert("RGB")
                w, h = rgb.size
                if args.preprocess == "letterbox":
                    ratio = size / max(w, h)
                    rgb = rgb.resize((max(1, round(w * ratio)), max(1, round(h * ratio))), resampling)
                    left, top = (size - rgb.width) // 2, (size - rgb.height) // 2
                    frame = Image.new("RGB", (size, size), (128, 128, 128))
                    frame.paste(rgb, (left, top))
                    geometry = dict(
                        pad_left=left,
                        pad_top=top,
                        pad_right=size - rgb.width - left,
                        pad_bottom=size - rgb.height - top,
                        retained_area_percent=100.0,
                    )
                else:
                    ratio = size / min(w, h)
                    rgb = rgb.resize((round(w * ratio), round(h * ratio)), resampling)
                    left, top = (rgb.width - size) // 2, (rgb.height - size) // 2
                    frame = rgb.crop((left, top, left + size, top + size))
                    geometry = dict(
                        crop_left=left, crop_top=top, retained_area_percent=100 * size * size / (rgb.width * rgb.height)
                    )
                geometry.update(
                    preprocess_mode=args.preprocess,
                    encoder_image_size=size,
                    image_width=w,
                    image_height=h,
                    resized_width=rgb.width,
                    resized_height=rgb.height,
                )
                pixels = np.asarray(frame, dtype=np.float32) / 255
                if openvision:
                    mean = np.asarray([0.485, 0.456, 0.406], dtype=np.float32)
                    std = np.asarray([0.229, 0.224, 0.225], dtype=np.float32)
                    pixels = (pixels - mean) / std
                elif clip_norm:
                    mean = np.asarray([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
                    std = np.asarray([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
                    pixels = (pixels - mean) / std
                pixels = np.ascontiguousarray(pixels.transpose(2, 0, 1)[None])
            preprocess_ms = (perf_counter() - before) * 1000
            stage = "text"
            hit = evaluation_prompt in cache
            tokenize_ms = text_ms = None
            if hit:
                txt, text_evidence, private_text = cache[evaluation_prompt]
            else:
                before = perf_counter()
                token_ids, text_evidence, private_text = clip_tokens(
                    tokenizer, evaluation_prompt, start_id, end_id, pad_id, openvision=openvision
                )
                tokenize_ms = (perf_counter() - before) * 1000
                before = perf_counter()
                txt = encode_text(token_ids, text_evidence)
                text_ms = (perf_counter() - before) * 1000
                cache[evaluation_prompt] = (txt, text_evidence, private_text)
            truncated = text_evidence["dropped_count"] > 0
            stage = "vision"
            before = perf_counter()
            img = vision.run(["image_embeds"] if named_embeddings else None, {"pixel_values": pixels})[0].reshape(-1)
            vision_ms = (perf_counter() - before) * 1000
            stage = "score"
            score = cosine_similarity(np, img, txt)
            before = perf_counter()
            visual_scores = {}
            for name, (positive, negative) in references.items():
                pos = cosine_similarity(np, img, positive)
                neg = cosine_similarity(np, img, negative)
                visual_scores.update({f"{name}_positive": pos, f"{name}_negative": neg, f"{name}_margin": pos - neg})
            quality_score_ms = (perf_counter() - before) * 1000
            additional_data = {}
            if additional_embeddings:
                before = perf_counter()
                additional_scores = {
                    name: cosine_similarity(np, img, embedding) for name, embedding in additional_embeddings.items()
                }
                additional_data = dict(
                    additional_scores=additional_scores, additional_score_ms=(perf_counter() - before) * 1000
                )
            elapsed, consumed = perf_counter() - wall, process_time() - cpu
            total_cpu += consumed
            total_wall += elapsed
            result = dict(
                rank=rank,
                output_id=identity,
                model=args.model,
                cosine_similarity=score,
                cache_hit=hit,
                prompt_truncated=truncated,
                tokenize_ms=tokenize_ms,
                text_ms=text_ms,
                image_ms=vision_ms,
                preprocess_ms=preprocess_ms,
                total_ms=elapsed * 1000,
                cpu_core_percent=100 * consumed / elapsed,
                peak_rss_bytes=resources(),
                quality_score_ms=quality_score_ms,
                **visual_scores,
                **text_evidence,
                **geometry,
                **additional_data,
            )
            successes.append(result)
            report_rows.append(dict(result, image=image, prompt=prompt, **private_text))
            emit("evaluation", **result)
            additional_log = "".join(
                f", {name}={value:.4f}" for name, value in additional_data.get("additional_scores", {}).items()
            )
            print(
                f"{rank}: cosine={display_score(score)}, quality={display_score(visual_scores['quality_margin'], signed=True)} (×100){additional_log}, "
                f"{elapsed * 1000:.1f} ms (text cache: {hit})",
                flush=True,
            )
        except Exception as exc:
            failures += 1
            report_rows.append(
                dict(
                    rank=rank,
                    output_id=identity,
                    image=image,
                    prompt=prompt,
                    error_type=type(exc).__name__,
                    stage=stage,
                )
            )
            emit("evaluation_failed", rank=rank, output_id=identity, stage=stage, **failure_data(exc))
            print(f"{rank}: failed during {stage} ({type(exc).__name__})", file=sys.stderr)
    warm = [item["total_ms"] for item in successes if item["rank"] != selected[0][0]]
    emit(
        "summary",
        selected=len(selected),
        succeeded=len(successes),
        failed=failures,
        preprocess_mode=args.preprocess,
        score_method="cosine_margin_v1",
        quality_score_median_ms=float(np.median([item["quality_score_ms"] for item in successes]))
        if successes
        else None,
        warm_count=len(warm),
        warm_median_ms=float(np.median(warm)) if warm else None,
        warm_p95_ms=float(np.percentile(warm, 95)) if warm else None,
        cached_count=sum(item["cache_hit"] for item in successes),
        uncached_count=sum(not item["cache_hit"] for item in successes),
        truncated_count=sum(item["dropped_count"] > 0 for item in successes),
        successful_images_per_second=len(successes) / total_wall if total_wall else None,
        cpu_core_percent=100 * total_cpu / total_wall if total_wall else None,
        peak_rss_bytes=resources(),
    )
    return 1 if failures else 0


def main():
    args = arguments()
    run_id = uuid4().hex
    directory = SCRATCH / "logs"
    session = configure_logging(directory=directory, dev=True, session=run_id)
    status = "failed"
    code = 1
    report_rows = []
    report_path = session.path.with_suffix(".html")
    try:
        emit(
            "start",
            run_id=run_id,
            model=args.model,
            upstream=MODELS[args.model],
            precision=TINY_VARIANTS[args.model][3]
            if args.model in TINY_VARIANTS
            else "fp32"
            if args.model == OPENCLIP
            else "dynamic_int8_matmul"
            if args.model == OV
            else "int8_weight_only",
            license="apache-2.0"
            if args.model == OV
            else "mit"
            if (args.model == OPENCLIP or args.model in TINY_VARIANTS)
            else "apple-amlr",
            revision={
                OPENCLIP: OPENCLIP_REVISION,
                OV: OV_REVISION,
                **{model: spec[1] for model, spec in TINY_VARIANTS.items()},
            }.get(args.model, "main"),
            threads=args.threads,
            first=args.range[0],
            last=args.range[1],
            selection_mode="random" if args.sample is not None else "range",
            sample_count=args.sample,
            sample_seed=args.seed,
            default_source=args.out.resolve() == (ROOT / ".dtflow" / "outputs").resolve(),
            os=platform.platform(),
            cpu=os.environ.get("PROCESSOR_IDENTIFIER") or platform.processor() or None,
            logical_cpus=os.cpu_count(),
            cpu_features=cpu_features(),
            log_directory="tmp/evaluation_poc/logs",
            text_source="original" if args.prompt is None else "override",
            additional_count=len(args.add),
            preprocess_mode=args.preprocess,
            preprocessing=preprocessing_description(args),
            score="cosine",
        )
        code = run(args, report_rows)
        status = "succeeded" if code == 0 else "failed"
    except KeyboardInterrupt:
        status = "interrupted"
        code = 130
    except Exception as exc:
        details = failure_data(exc)
        emit("run_failed", **details)
        frame = details["frames"][-1] if details["frames"] else {}
        location = f"{frame.get('module', '?')}:{frame.get('line', '?')}"
        attribute = details.get("missing_attribute")
        suffix = f": missing attribute {attribute}" if attribute else ""
        print(f"Benchmark failed ({type(exc).__name__}) at {location}{suffix}. Check diagnostics.", file=sys.stderr)
        code = 1
    finally:
        try:
            write_report(report_path, args, report_rows, status)
            emit("report_written", filename=report_path.name, rows=len(report_rows))
            print(f"HTML report: {report_path.relative_to(ROOT)}")
        except Exception as exc:
            emit("report_failed", **failure_data(exc))
            print(f"HTML report failed ({type(exc).__name__}). Check diagnostics.", file=sys.stderr)
            if code == 0:
                code = 1
                status = "failed"
        emit("finished", status=status, peak_rss_bytes=resources())
        session.close()
        print(f"Diagnostics: {session.path.relative_to(ROOT)}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
