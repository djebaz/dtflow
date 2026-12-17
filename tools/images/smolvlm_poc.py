"""CPU-only SmolVLM-256M captioning and visual-question POC (Refs #657).

Use uv run --with "tokenizers==0.22.2" python tools/images/smolvlm_poc.py.
See smolvlm-poc.md for Base preparation and comparison details.
"""

import argparse
import hashlib
import json
import logging
import os
import platform
import random
import sys
from html import escape
from pathlib import Path
from time import perf_counter, process_time
from urllib.parse import quote
from uuid import uuid4

from dtflow.diagnostics import event
from dtflow.logging_setup import configure_logging

from evaluation_poc import cpu_features, discover, failure_data, image_range, resources
from prepare_evaluation_models import download
from prepare_smolvlm import BASE_DIR, BASE_REPO, ROOT, SCRATCH, base_manifest

INSTRUCT_REPO = "HuggingFaceTB/SmolVLM-256M-Instruct"
INSTRUCT_REVISION = "c2bf2d847b92fbb2abe5a5b6e8825c99efcfade2"
INSTRUCT_ASSETS = {
    "config": "config.json",
    "tokenizer": "tokenizer.json",
    "processor": "preprocessor_config.json",
    "vision": "onnx/vision_encoder_int8.onnx",
    "embed": "onnx/embed_tokens_int8.onnx",
    "decoder": "onnx/decoder_model_merged_int8.onnx",
}
BASE_NAMES = dict(
    config="config.json",
    tokenizer="tokenizer.json",
    processor="preprocessor_config.json",
    vision="vision.onnx",
    embed="embed.onnx",
    decoder="decoder.onnx",
)
DEFAULT_CAPTION_PREFIX = "A detailed photograph showing"
DEFAULT_MIN_TOKENS = 32
DEFAULT_QUESTIONS = ("Are the person's feet visible in this image?", "Is the person wearing shoes?")
LOG = logging.getLogger("dtflow.smolvlm_poc")


def emit(name, **data):
    event(LOG, "smolvlm_poc." + name, data=data)


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-m", "--model", choices=["instruct", "base"], default="instruct")
    parser.add_argument("-r", "--range", type=image_range)
    parser.add_argument("-s", "--sample", type=int)
    parser.add_argument("-d", "--seed", type=int)
    parser.add_argument("-o", "--out", type=Path, default=ROOT / ".dtflow" / "outputs")
    parser.add_argument("-t", "--threads", type=int, choices=[1, 2, 4], default=2)
    parser.add_argument("-a", "--add", help="Instruct: semicolon-separated yes/no questions.")
    parser.add_argument(
        "-q", "--prompt", help='Base: caption prefix (default: "A detailed photograph showing"; empty string disables).'
    )
    parser.add_argument(
        "-l", "--min-tokens", type=int, help="Base: minimum new tokens before EOS (0–128; default 32, capped by -n)."
    )
    parser.add_argument(
        "-n", "--tokens", type=int, default=128, help="Base: maximum new caption tokens (1–128; default 128)."
    )
    parser.add_argument("-p", "--preprocess", choices=["letterbox", "center-crop"], default="letterbox")
    args = parser.parse_args()
    if args.sample is not None and args.sample < 1:
        parser.error("--sample must be positive.")
    if args.sample is None and args.seed is not None:
        parser.error("--seed requires --sample.")
    if not 1 <= args.tokens <= 128:
        parser.error("--tokens must be between 1 and 128.")
    if args.model == "base" and args.add is not None:
        parser.error("--add is for Instruct; Base generates a caption.")
    if args.model == "instruct" and args.prompt is not None:
        parser.error("--prompt is for Base; use --add for Instruct questions.")
    if args.model == "instruct" and args.min_tokens is not None:
        parser.error("--min-tokens is for Base.")
    if args.model == "base":
        if args.min_tokens is None:
            args.min_tokens = min(DEFAULT_MIN_TOKENS, args.tokens)
        if not 0 <= args.min_tokens <= args.tokens:
            parser.error("--min-tokens must be between 0 and --tokens.")
        if args.prompt is None:
            args.prompt = DEFAULT_CAPTION_PREFIX
    else:
        args.min_tokens = 0
    args.questions = tuple(part.strip() for part in args.add.split(";")) if args.add is not None else DEFAULT_QUESTIONS
    if not all(args.questions):
        parser.error("Questions must be nonblank.")
    args.range = args.range or ((1, 5000) if args.sample is not None else (1, 10))
    if args.sample is not None and args.seed is None:
        args.seed = random.SystemRandom().randrange(2**32)
    return args


def acquire(args):
    started = perf_counter()
    if args.model == "base":
        manifest = base_manifest()
        if manifest is None:
            print("Base needs a one-time export. See tools/images/smolvlm-poc.md.", file=sys.stderr)
            raise FileNotFoundError("Prepared Base assets missing or invalid.")
        paths = {key: BASE_DIR / name for key, name in BASE_NAMES.items()}
        emit(
            "checkpoint",
            repo=BASE_REPO,
            revision=manifest["revision"],
            precision=manifest["precision"],
            preparation_ms=(perf_counter() - started) * 1000,
        )
        cached = {key: True for key in paths}
    else:
        directory = SCRATCH / "models" / "instruct"
        cached = {
            key: (directory / name).is_file() and (directory / name).stat().st_size > 0
            for key, name in INSTRUCT_ASSETS.items()
        }
        paths = {
            key: download(INSTRUCT_REPO, INSTRUCT_REVISION, name, directory) for key, name in INSTRUCT_ASSETS.items()
        }
        emit(
            "checkpoint",
            repo=INSTRUCT_REPO,
            revision=INSTRUCT_REVISION,
            precision="upstream_int8",
            preparation_ms=(perf_counter() - started) * 1000,
        )
    for key, path in paths.items():
        with path.open("rb") as stream:
            sha = hashlib.file_digest(stream, "sha256").hexdigest()
        emit("asset", role=key, size_bytes=path.stat().st_size, sha256=sha, cache_hit=cached[key])
    return paths


def preprocess(np, Image, path, mode):
    """Use one full 512-pixel global view with no image tiling."""
    with Image.open(path) as source:
        rgb = source.convert("RGB")
        w, h = rgb.size
        scale = 512 / (max(w, h) if mode == "letterbox" else min(w, h))
        resized = rgb.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.Resampling.LANCZOS)
        if mode == "letterbox":
            frame = Image.new("RGB", (512, 512), (128, 128, 128))
            frame.paste(resized, ((512 - resized.width) // 2, (512 - resized.height) // 2))
        else:
            left, top = (resized.width - 512) // 2, (resized.height - 512) // 2
            frame = resized.crop((left, top, left + 512, top + 512))
        pixels = np.asarray(frame, dtype=np.float32) / 127.5 - 1
    return np.ascontiguousarray(pixels.transpose(2, 0, 1)[None]), w, h


def run(args, rows):
    import numpy as np
    import onnxruntime as ort
    import tokenizers
    from PIL import Image
    from tokenizers import Tokenizer

    emit("runtime", numpy=np.__version__, onnxruntime=ort.__version__, tokenizers=tokenizers.__version__)
    discovered = discover(args.out)
    first, last = args.range
    pool = list(enumerate(discovered[first - 1 : last], first))
    selected = (
        sorted(random.Random(args.seed).sample(pool, min(args.sample, len(pool)))) if args.sample is not None else pool
    )
    emit(
        "selection",
        available=len(discovered),
        selected=len(selected),
        first=first,
        last=last,
        sample_seed=args.seed,
        requested=args.sample if args.sample is not None else last - first + 1,
    )
    if not selected:
        raise ValueError("No saved images selected.")
    print(f"Selected {len(selected)} images. Preparing {args.model} model...", flush=True)
    paths = acquire(args)
    config = json.loads(paths["config"].read_text(encoding="utf-8"))
    tc = config["text_config"]
    vc = config["vision_config"]
    if (vc["image_size"], vc["patch_size"], config["scale_factor"]) != (512, 16, 4):
        raise ValueError("Unsupported SmolVLM image configuration.")
    proc = json.loads(paths["processor"].read_text(encoding="utf-8"))
    if proc["image_mean"] != [0.5] * 3 or proc["image_std"] != [0.5] * 3:
        raise ValueError("Unexpected image normalization.")
    tok = Tokenizer.from_file(str(paths["tokenizer"]))
    tok.no_padding()
    tok.no_truncation()
    image_id = config["image_token_id"]
    image_block = "<fake_token_around_image><global-img>" + "<image>" * 64 + "<fake_token_around_image>"
    if tok.token_to_id("<image>") != image_id:
        raise ValueError("Unexpected image token identity.")
    stop_ids = {tc["eos_token_id"]}
    for special in ("<end_of_utterance>", "<|endoftext|>", "<|im_end|>"):
        value = tok.token_to_id(special)
        if value is not None:
            stop_ids.add(value)

    def prompt_ids(text):
        ids = tok.encode(text, add_special_tokens=False).ids
        if ids.count(image_id) != 64:
            raise ValueError("Expected exactly 64 visual placeholders.")
        return np.asarray([ids], dtype=np.int64)

    if args.model == "base":
        # Raw image-conditioned continuation: no conversational wrapper or
        # forced binary response. A textual prefix guides caption continuation.
        bos = tok.id_to_token(tc["bos_token_id"])
        if not bos:
            raise ValueError("Missing Base beginning-of-sequence token.")
        prompts = [prompt_ids(bos + image_block + (args.prompt or ""))]
    else:
        prompts = [
            prompt_ids(
                "<|im_start|>User:" + image_block + question + " Answer yes or no.<end_of_utterance>\nAssistant:"
            )
            for question in args.questions
        ]

    def answer_ids(words):
        # Deduplicate case/leading-space variants and ignore multi-token forms.
        ids = set()
        for word in words:
            encoded = tok.encode(word, add_special_tokens=False).ids
            if len(encoded) == 1:
                ids.add(encoded[0])
        if not ids:
            raise ValueError("No single-token answer variant.")
        return sorted(ids)

    if args.model == "instruct":
        yes_ids = answer_ids(("Yes", " yes", " Yes", "yes"))
        no_ids = answer_ids(("No", " no", " No", "no"))
        if set(yes_ids) & set(no_ids):
            raise ValueError("Overlapping answer token sets.")

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = args.threads
    opts.inter_op_num_threads = 1
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL

    def load(role):
        print(f"Loading {role} model...", flush=True)
        before = perf_counter()
        session = ort.InferenceSession(str(paths[role]), sess_options=opts, providers=["CPUExecutionProvider"])
        emit(
            "model_loaded",
            role=role,
            load_ms=(perf_counter() - before) * 1000,
            providers=session.get_providers(),
            input_count=len(session.get_inputs()),
            peak_rss_bytes=resources(),
        )
        return session

    vision, embed, decoder = (load(role) for role in ("vision", "embed", "decoder"))
    vision_names = {node.name for node in vision.get_inputs()}
    decoder_inputs = {node.name: node for node in decoder.get_inputs()}
    required = {"inputs_embeds", "position_ids"}
    if args.model == "instruct":
        required.add("attention_mask")
    if not required <= decoder_inputs.keys():
        raise ValueError("Unexpected decoder input contract.")
    cache_names = {name for name in decoder_inputs if name.startswith("past_key_values.")}
    if args.model == "instruct" and len(cache_names) != 2 * tc["num_hidden_layers"]:
        raise ValueError("Unexpected Instruct KV cache contract.")
    if set(decoder_inputs) - required - cache_names - {"use_cache_branch"}:
        raise ValueError("Unsupported decoder inputs.")

    def encode_image(pixels):
        if args.model == "instruct":
            if vision_names != {"pixel_values", "pixel_attention_mask"}:
                raise ValueError("Unexpected Instruct vision input contract.")
            feed = {"pixel_values": pixels[:, None], "pixel_attention_mask": np.ones((1, 1, 512, 512), dtype=np.bool_)}
        else:
            if vision_names != {"pixel_values"}:
                raise ValueError("Unexpected Base vision input contract.")
            feed = {"pixel_values": pixels}
        result = vision.run(["image_features"], feed)[0].reshape(-1, tc["hidden_size"])
        if result.shape[0] != 64 or not np.isfinite(result).all():
            raise ValueError("Invalid visual embeddings.")
        return result

    def next_logits(ids, features):
        embeddings = embed.run(None, {"input_ids": ids})[0].copy()
        embeddings[ids == image_id] = features
        length = ids.shape[1]
        # The published Instruct sample uses one-based position IDs; Base
        # export uses the usual zero-based positions.
        offset = 1 if args.model == "instruct" else 0
        feed = {"inputs_embeds": embeddings, "position_ids": np.arange(offset, length + offset, dtype=np.int64)[None]}
        if "attention_mask" in required:
            feed["attention_mask"] = np.ones_like(ids)
        for name in cache_names:
            dtype = np.float16 if decoder_inputs[name].type == "tensor(float16)" else np.float32
            feed[name] = np.zeros((1, tc["num_key_value_heads"], 0, tc["head_dim"]), dtype=dtype)
        if "use_cache_branch" in decoder_inputs:
            feed["use_cache_branch"] = np.asarray([False], dtype=np.bool_)
        logits = decoder.run(["logits"], feed)[0][0, -1].astype(np.float64)
        if not np.isfinite(logits).all():
            raise ValueError("Non-finite decoder logits.")
        return logits

    def question_score(ids, features):
        logits = next_logits(ids, features)
        weights = np.exp(logits - logits.max())
        yes, no = float(weights[yes_ids].sum()), float(weights[no_ids].sum())
        if not yes + no:
            raise ValueError("No measurable yes/no probability mass.")
        return dict(
            yes_preference=yes / (yes + no),
            answer_mass=(yes + no) / float(weights.sum()),
            top_answer=tok.decode([int(logits.argmax())], skip_special_tokens=False),
        )

    def caption(ids, features, progress):
        # Keep the exact prompt and selected tokens locally, even when decoding
        # removes every generated token. No private token IDs enter diagnostics.
        input_ids = ids[0].tolist()
        generated = []
        first_ms = None
        first_candidates = []
        suppressed_stops = []
        terminal = None
        finish = "token_limit"
        caption_started = perf_counter()
        for _ in range(args.tokens):
            before = perf_counter()
            logits = next_logits(ids, features)
            token = int(logits.argmax())
            if first_ms is None:
                first_ms = (perf_counter() - before) * 1000
                top = np.argsort(logits)[-5:][::-1]
                for candidate in top:
                    candidate = int(candidate)
                    first_candidates.append(
                        dict(
                            token_id=candidate,
                            piece=tok.id_to_token(candidate),
                            logit=float(logits[candidate]),
                        )
                    )
            if token in stop_ids and len(generated) < args.min_tokens:
                # Preserve raw first-step candidates above; only prevent
                # termination before the requested minimum. Never invent
                # features for a predicted image or exceed the token cap.
                suppressed_stops.append(dict(step=len(generated) + 1, token_id=token))
                logits[list(stop_ids)] = -np.inf
                token = int(logits.argmax())
            if token in stop_ids:
                terminal, finish = token, "eos"
                break
            if token == image_id:
                # A Base continuation can predict another image; we do not
                # fabricate visual features for a second image.
                terminal, finish = token, "image_token"
                break
            generated.append(token)
            ids = np.concatenate((ids, np.asarray([[token]], dtype=np.int64)), axis=1)
            elapsed = perf_counter() - caption_started
            progress(f"Caption {len(generated)}/{args.tokens} tokens | {len(generated) / elapsed:.1f} tok/s")

        def token_details(token_ids):
            return [
                dict(
                    token_id=token,
                    piece=tok.id_to_token(token),
                    decoded=tok.decode([token], skip_special_tokens=False),
                    visible=tok.decode([token], skip_special_tokens=True),
                )
                for token in token_ids
            ]

        predicted = generated + ([terminal] if terminal is not None else [])
        text = tok.decode(generated, skip_special_tokens=True)
        return dict(
            caption=text,
            token_count=len(generated),
            finish_reason=finish,
            first_token_ms=first_ms,
            caption_empty=not bool(text.strip()),
            suppressed_stop_count=len(suppressed_stops),
            caption_trace=dict(
                input_ids=input_ids,
                input_raw=tok.decode(input_ids, skip_special_tokens=False),
                input_pieces=[tok.id_to_token(token) for token in input_ids],
                generated_ids=generated,
                generated_raw=tok.decode(generated, skip_special_tokens=False),
                predicted_raw=tok.decode(predicted, skip_special_tokens=False),
                predicted_tokens=token_details(predicted),
                terminal_id=terminal,
                first_candidates=first_candidates,
                suppressed_stops=suppressed_stops,
            ),
        )

    timings = []
    failures = 0
    interactive = sys.stdout.isatty()
    line_width = 0
    last_update = 0.0

    def progress(message, *, force=False):
        """Show completed work in the console without adding diagnostic events."""
        nonlocal line_width, last_update
        now = perf_counter()
        if not interactive and not force and now - last_update < 5:
            return
        line = f"[{position}/{len(selected)}] #{rank} {message} | {now - started:.1f}s"
        if interactive:
            print("\r" + line.ljust(line_width), end="", flush=True)
            line_width = len(line)
        else:
            print(line, flush=True)
        last_update = now

    def finish_progress():
        nonlocal line_width
        if line_width:
            print(flush=True)
            line_width = 0

    for position, (rank, row) in enumerate(selected, 1):
        _, attempt, ordinal, image, _, _ = row
        identity = f"{attempt}:{ordinal}"
        stage = "preprocess"
        started, cpu = perf_counter(), process_time()
        item = dict(rank=rank, output_id=identity, image=image)
        try:
            progress("Preprocessing", force=True)
            before = perf_counter()
            pixels, w, h = preprocess(np, Image, image, args.preprocess)
            preprocess_ms = (perf_counter() - before) * 1000
            stage = "vision"
            progress("Encoding vision...", force=True)
            before = perf_counter()
            features = encode_image(pixels)
            vision_ms = (perf_counter() - before) * 1000
            stage = "decoder"
            if args.model == "base":
                progress(f"Caption 0/{args.tokens} tokens | vision {vision_ms / 1000:.1f}s", force=True)
            else:
                progress(f"Questions 0/{len(prompts)} | vision {vision_ms / 1000:.1f}s", force=True)
            before = perf_counter()
            if args.model == "base":
                item.update(caption(prompts[0], features, progress))
                evidence = dict(
                    generated_count=item["token_count"],
                    finish_reason=item["finish_reason"],
                    first_token_ms=item["first_token_ms"],
                    caption_empty=item["caption_empty"],
                    suppressed_stop_count=item["suppressed_stop_count"],
                )
            else:
                answers = []
                for index, ids in enumerate(prompts, 1):
                    qstart = perf_counter()
                    answer = question_score(ids, features)
                    answer["question_ms"] = (perf_counter() - qstart) * 1000
                    answers.append(answer)
                    progress(f"Questions {index}/{len(prompts)}", force=True)
                    emit(
                        "question",
                        rank=rank,
                        output_id=identity,
                        question_index=index,
                        yes_preference=answer["yes_preference"],
                        answer_mass=answer["answer_mass"],
                        question_ms=answer["question_ms"],
                    )
                item["answers"] = answers
                evidence = dict(question_count=len(answers))
            decoder_ms = (perf_counter() - before) * 1000
            total = (perf_counter() - started) * 1000
            item.update(total_ms=total, image_ms=vision_ms, decoder_ms=decoder_ms)
            measurement = dict(
                rank=rank,
                output_id=identity,
                image_width=w,
                image_height=h,
                preprocess_ms=preprocess_ms,
                image_ms=vision_ms,
                decoder_ms=decoder_ms,
                total_ms=total,
                cpu_core_percent=100 * (process_time() - cpu) / (total / 1000),
                peak_rss_bytes=resources(),
                **evidence,
            )
            finish_progress()
            if item.get("caption_empty", False):
                failures += 1
                item.update(error_type="EmptyCaption", stage="decoder")
                emit("evaluation_failed", stage="decoder", error_type="EmptyCaption", **measurement)
                print(
                    f"[{position}/{len(selected)}] #{rank}: empty caption after {item['token_count']} tokens "
                    f"({item['finish_reason']}); {total:.1f} ms. See local HTML token trace.",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                timings.append(total)
                emit("evaluation", **measurement)
                result = (
                    f"{item['token_count']} tokens ({item['finish_reason']})"
                    if args.model == "base"
                    else f"{len(prompts)} questions"
                )
                print(
                    f"[{position}/{len(selected)}] #{rank}: succeeded, {result}; "
                    f"{total / 1000:.1f}s (vision {vision_ms / 1000:.1f}s, decoder {decoder_ms / 1000:.1f}s)",
                    flush=True,
                )
        except Exception as exc:
            finish_progress()
            failures += 1
            item.update(error_type=type(exc).__name__, stage=stage)
            emit("evaluation_failed", rank=rank, output_id=identity, stage=stage, **failure_data(exc))
            print(
                f"[{position}/{len(selected)}] #{rank}: failed during {stage} ({type(exc).__name__})",
                file=sys.stderr,
                flush=True,
            )
        finally:
            finish_progress()
        rows.append(item)
    warm = [row["total_ms"] for row in rows[1:] if "total_ms" in row and "error_type" not in row]
    emit(
        "summary",
        selected=len(selected),
        succeeded=len(timings),
        failed=failures,
        warm_median_ms=float(np.median(warm)) if warm else None,
        warm_p95_ms=float(np.percentile(warm, 95)) if warm else None,
        successful_images_per_second=1000 * len(timings) / sum(timings) if timings else None,
        peak_rss_bytes=resources(),
    )
    print(f"Completed {len(selected)} images: {len(timings)} succeeded, {failures} failed.", flush=True)
    return 1 if failures else 0


def report(path, args, rows, status):
    parts = []
    for row in rows:
        try:
            url = quote(Path(os.path.relpath(row["image"].resolve(), path.parent.resolve())).as_posix(), safe="/")
        except ValueError:
            url = row["image"].resolve().as_uri()
        if "caption" in row:
            trace = row["caption_trace"]
            detail = (
                "<p><strong>Failed: empty caption</strong></p>"
                if row["caption_empty"]
                else f"<p>{escape(row['caption'])}</p>"
            )
            detail += (
                f"<p>Prefix: <code>{escape(repr(args.prompt))}</code></p>"
                f"<p>{row['token_count']} generated tokens; requested {args.min_tokens}–{args.tokens}; "
                f"{escape(row['finish_reason'])}; {row['suppressed_stop_count']} early stop predictions suppressed.</p>"
            )

            # repr makes otherwise invisible whitespace and control characters
            # inspectable. Escape all model-derived content before rendering.
            def inspect_value(value):
                return escape(repr(value))

            detail += (
                "<details open><summary>Base token diagnostics (private)</summary>"
                f"<p>Input IDs: <code>{inspect_value(trace['input_ids'])}</code></p>"
                f"<p>Input pieces: <code>{inspect_value(trace['input_pieces'])}</code></p>"
                f"<p>Input decoded: <code>{inspect_value(trace['input_raw'])}</code></p>"
                f"<p>Generated IDs: <code>{inspect_value(trace['generated_ids'])}</code></p>"
                f"<p>Raw continuation: <code>{inspect_value(trace['generated_raw'])}</code></p>"
                f"<p>Raw output including termination: <code>{inspect_value(trace['predicted_raw'])}</code></p>"
                f"<p>Terminal token ID: {inspect_value(trace['terminal_id'])}</p>"
                f"<p>Suppressed stop predictions: <code>{inspect_value(trace['suppressed_stops'])}</code></p>"
                "<table><thead><tr><th>ID</th><th>Token piece</th><th>Raw decoded</th>"
                "<th>Decoded without special tokens</th></tr></thead><tbody>"
            )
            for token in trace["predicted_tokens"]:
                detail += (
                    f"<tr><td>{token['token_id']}</td><td>{inspect_value(token['piece'])}</td>"
                    f"<td>{inspect_value(token['decoded'])}</td><td>{inspect_value(token['visible'])}</td></tr>"
                )
            detail += "</tbody></table><p>First-step alternatives (raw logits, descending):</p><ul>"
            for candidate in trace["first_candidates"]:
                detail += (
                    f"<li>{candidate['token_id']}: {inspect_value(candidate['piece'])} ({candidate['logit']:.4f})</li>"
                )
            detail += "</ul></details>"
        elif "answers" in row:
            detail = ""
            for question, answer in zip(args.questions, row["answers"], strict=True):
                yes = 100 * answer["yes_preference"]
                no = 100 - yes
                mass = 100 * answer["answer_mass"]
                gauge_label = f"No {no:.1f}%; Yes {yes:.1f}% (conditional preference)"
                detail += (
                    '<div class="question">'
                    f"<h3>{escape(question)}</h3>"
                    '<div class="answer-labels">'
                    f"<span>No {no:.1f}%</span><span>Yes {yes:.1f}%</span></div>"
                    f'<div class="answer-gauge" role="img" aria-label="{gauge_label}">'
                    f'<span class="answer-no" style="width:{no:.4f}%"></span>'
                    f'<span class="answer-yes" style="width:{yes:.4f}%"></span>'
                    "</div>"
                    f'<p class="answer-meta">Answer mass: {mass:.1f}% &middot; '
                    f"Top token: <code>{escape(repr(answer['top_answer']))}</code> &middot; "
                    f"{answer['question_ms']:.0f} ms</p></div>"
                )
        else:
            detail = f"<p>Failed: {escape(row['error_type'])} ({escape(row['stage'])})</p>"
        if "total_ms" in row:
            detail += f"<p>Total {row['total_ms']:.1f} ms; vision {row['image_ms']:.1f} ms; decoder {row['decoder_ms']:.1f} ms.</p>"
        parts.append(
            f'<article><img src="{escape(url, quote=True)}" loading="lazy"><section><h2>#{row["rank"]}</h2>{detail}</section></article>'
        )
    text = (
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>SmolVLM POC</title>'
        "<style>body{background:#24262a;color:#eee;font:16px sans-serif;margin:24px}"
        "article{display:flex;gap:24px;padding:12px;border-bottom:1px solid #555}"
        "img{width:40%;height:420px;object-fit:contain}section{flex:1;min-width:0;overflow-wrap:anywhere}"
        "table{border-collapse:collapse;font-size:13px}th,td{border:1px solid #555;padding:4px;text-align:left}"
        "code{white-space:pre-wrap;overflow-wrap:anywhere}"
        ".question{margin:0 0 16px;padding:12px;background:#303238;border-radius:8px}"
        ".question h3{margin:0 0 10px;font-size:16px;font-weight:600}"
        ".answer-labels{display:flex;justify-content:space-between;font-size:14px;font-weight:600}"
        ".answer-gauge{display:flex;height:14px;margin:6px 0 8px;overflow:hidden;"
        "border-radius:7px;background:#555;position:relative}"
        ".answer-no{background:#bd5555}.answer-yes{background:#3d9b70}"
        '.answer-gauge:after{content:"";position:absolute;left:50%;top:0;bottom:0;'
        "border-left:1px solid #eee;opacity:.65}"
        ".answer-meta{font-size:13px;color:#ccc;margin:0}</style>"
        f"<h1>SmolVLM-256M {escape(args.model)}</h1><p>{escape(status)}; {escape(args.preprocess)}; {args.threads} threads.</p>"
        "<p>Local private report. No/Yes gauges show relative preference within the selected single-token "
        "answer forms (sum = 100%), not calibrated visual accuracy. Answer mass is their combined "
        "probability in the full vocabulary; low mass weakens the binary interpretation. "
        "Top token is the single most likely next token across the full vocabulary.</p>" + "".join(parts) + "</html>"
    )
    with path.open("x", encoding="utf-8") as stream:
        stream.write(text)


def main():
    args = arguments()
    session = configure_logging(directory=SCRATCH / "logs", dev=True, session=uuid4().hex)
    rows = []
    code, status = 1, "failed"
    try:
        emit(
            "start",
            model=args.model,
            threads=args.threads,
            os=platform.platform(),
            logical_cpus=os.cpu_count(),
            cpu_features=cpu_features(),
            preprocess=args.preprocess,
            image_size=512,
            visual_tokens=64,
            first=args.range[0],
            last=args.range[1],
            question_count=len(args.questions) if args.model == "instruct" else 0,
            min_new_tokens=args.min_tokens,
            max_new_tokens=args.tokens if args.model == "base" else 0,
        )
        code = run(args, rows)
        status = "succeeded" if code == 0 else "failed"
    except KeyboardInterrupt:
        code, status = 130, "interrupted"
    except Exception as exc:
        data = failure_data(exc)
        emit("run_failed", **data)
        frame = data["frames"][-1] if data["frames"] else {}
        print(
            f"Run failed: {type(exc).__name__} at {frame.get('module', '?')}:{frame.get('line', '?')}. Check diagnostics.",
            file=sys.stderr,
        )
    finally:
        try:
            path = session.path.with_suffix(".html")
            report(path, args, rows, status)
            emit("report_written", filename=path.name, rows=len(rows))
            print(f"HTML: {path.relative_to(ROOT)}")
        except Exception as exc:
            emit("report_failed", **failure_data(exc))
            code, status = 1, "failed"
        emit("finished", status=status, peak_rss_bytes=resources())
        session.close()
        print(f"Diagnostics: {session.path.relative_to(ROOT)}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
