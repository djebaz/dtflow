"""Pure descriptive grouping of recorded configurations, never predictions."""

import hashlib
import json
import math
import re
from dataclasses import dataclass

from dtflow.core.models import ValidationError

GROUPS = {
    "Model (request)": "request.model_id",
    "LoRA": "lora",
    "LoRA combination / exact weights": "combination",
    "LoRA weight range (0.25)": "weight",
    "Trigger use (current metadata)": "trigger",
    "Recorded trigger prefixes": "prefix",
    "Mode (request)": "request.operation",
    "Sampler (request)": "request.sampler_id",
    "Steps (request)": "request.steps",
    "CFG (request)": "request.guidance",
    "Width (request)": "request.width_px",
    "Height (request)": "request.height_px",
    "Seed (request)": "request.seed",
}
UNKNOWN = "Unknown (not recorded)"


@dataclass(frozen=True, slots=True)
class ComparisonRow:
    label: str
    outputs: int
    attempts: int
    adherence: tuple[int, ...]  # unrated, 1, 2, 3, 4, 5
    quality: tuple[int, ...]
    missing_metadata: int


@dataclass(frozen=True, slots=True)
class RatingReport:
    rows: tuple[ComparisonRow, ...]
    scanned: int
    missing_metadata: int
    partial: str = ""
    trigger_metadata_unavailable: bool = False
    # Non-empty when every analyzed output shares one prompt, negative prompt, seed and size, so groups differ only
    # in the compared setting (and anything tied to it). Otherwise comparisons are observational.
    controlled_basis: str = ""


def group_path(text: str) -> str:
    value = GROUPS.get(text.strip(), text.strip())
    if value in ("lora", "combination", "weight", "trigger", "prefix"):
        return value
    if len(value) > 160 or not re.fullmatch(r"(?:request|effective|output)(?:\.[A-Za-z_][A-Za-z_0-9]*)+", value):
        raise ValidationError("Choose a comparison or enter a scalar path such as request.advanced.shift.")
    if re.search(r"prepared_assets|resolution_evidence|remote_id|origin|token|key|secret|credential", value, re.I):
        raise ValidationError("Private connection and prepared-asset fields are not comparison parameters.")
    return value


def _value(value) -> str:
    if value is None:
        return "Not set (recorded null)"
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _label(value: str) -> str:
    if len(value) <= 512:
        return value
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
    return f"{value[:490]}… [{digest}]"


def trigger_use(prompt: str | None, words: str | None) -> str:
    """Conservative literal phrase matching; explicit (phrase:number) is the only weighted grammar here."""
    if words is None:
        return "Unknown trigger metadata"
    if not words.strip():
        # A record exists for this exact content and lists no trigger words: known absent, not unknown.
        return "No triggers recorded (known)"
    if not isinstance(prompt, str):
        return "Unknown prompt"
    phrases = tuple(word.strip() for word in words.split(",") if word.strip())
    if not phrases:
        return "Unknown trigger metadata"
    evidence = []
    for phrase in phrases[:32]:
        # Do not call a substring inside another word a trigger match.
        pattern = re.compile(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", re.I)
        if not pattern.search(prompt):
            evidence.append(f"{phrase}: absent")
            continue
        weighted = re.findall(r"\(" + re.escape(phrase) + r":([+-]?(?:\d+(?:\.\d*)?|\.\d+))\)", prompt, re.I)
        # Other parenthesis/bracket grammars can change emphasis. Never assume a unit weight.
        state = "explicit weight " + "/".join(sorted(set(weighted))) if weighted else "present; emphasis unclassified"
        evidence.append(f"{phrase}: {state}")
    if len(phrases) > 32:
        evidence.append("additional triggers not classified")
    return "; ".join(evidence)


def comparison_keys(request: dict, effective: dict, output: dict, mode: str, triggers: dict) -> tuple[str, ...]:
    if mode == "prefix":
        evidence = request.get("resolution_evidence")
        if not isinstance(evidence, list):
            return ("Unknown recorded prefixes",)
        prefixes = [
            x[1]
            for x in evidence
            if isinstance(x, list) and len(x) == 2 and x[0] == "trigger_prefixes" and isinstance(x[1], str)
        ]
        if not prefixes:
            return ("Unknown recorded prefixes",)
        # preflight records several prefixes joined by "|"; trigger_use expects a comma list.
        phrases = [part.strip() for p in prefixes for part in p.split("|") if part.strip()]
        if not phrases:
            return ("No prefixes recorded",)
        return tuple(
            dict.fromkeys(_label("Recorded prefix · " + trigger_use(request.get("prompt"), ph)) for ph in phrases)
        )
    if mode.startswith(("request.", "effective.", "output.")):
        value = {"request": request, "effective": effective, "output": output}
        for part in mode.split("."):
            if not isinstance(value, dict) or part not in value:
                return (UNKNOWN,)
            value = value[part]
        if isinstance(value, (dict, list)):
            return ("Non-scalar (choose a nested field)",)
        return (_value(value),)
    loras = request.get("loras")
    if not isinstance(loras, list) or len(loras) > 64:
        return (UNKNOWN,)
    if not loras:
        return ("No LoRAs (recorded)",)
    if mode == "combination":
        if any(
            not isinstance(x, dict)
            or not isinstance(x.get("identifier"), str)
            or type(x.get("weight")) not in (int, float)
            or not math.isfinite(x["weight"])
            or abs(x["weight"]) > 1000
            for x in loras
        ):
            return (UNKNOWN,)
        return (_value(sorted((x["identifier"], x["weight"]) for x in loras)),)
    result = []
    for selection in loras:
        if not isinstance(selection, dict) or not isinstance(selection.get("identifier"), str):
            result.append(UNKNOWN)
            continue
        name, weight = selection["identifier"], selection.get("weight")
        if mode == "lora":
            result.append("LoRA · " + name)
        elif mode == "weight":
            if type(weight) not in (int, float) or not math.isfinite(weight) or abs(weight) > 1000:
                result.append(f"{name} · Unknown weight")
            else:
                low = math.floor(weight * 4) / 4
                result.append(f"{name} · [{low:g}, {low + 0.25:g})")
        else:
            assets = request.get("prepared_assets")
            bound = [
                x
                for x in (assets if isinstance(assets, list) else [])
                if isinstance(x, dict) and x.get("identifier") == name
            ]
            words = None
            if len(bound) == 1 and isinstance(bound[0].get("sha256"), str) and type(bound[0].get("size")) is int:
                words = triggers.get((bound[0]["sha256"], bound[0]["size"]))
            result.append(f"{name} · {trigger_use(request.get('prompt'), words)}")
    return tuple(dict.fromkeys(_label(value) for value in result))


def bounded_label(value: str) -> str:
    return _label(value)
