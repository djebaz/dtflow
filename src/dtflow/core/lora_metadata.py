"""Bounded, advisory LoRA descriptions. No paths, provider clients or persistence."""

from __future__ import annotations

import hashlib
import json
import math
import re
from urllib.parse import urlsplit


def civitai_model_page_url(model_id: object, version_id: object = None, *, nsfw: bool = False) -> str | None:
    """Build a public page URL from IDs and a known maturity badge, never a provider-supplied URL."""
    if type(model_id) is not int or model_id <= 0:
        return None
    host = "civitai.red" if nsfw else "civitai.com"
    url = f"https://{host}/models/{model_id}"
    if type(version_id) is int and version_id > 0:
        url += f"?modelVersionId={version_id}"
    return url


TEXT_FIELDS = frozenset(
    (
        "modelspec.title",
        "ss_output_name",
        "modelspec.author",
        "modelspec.description",
        "modelspec.date",
        "modelspec.license",
        "modelspec.architecture",
        "ss_base_model_version",
        "ss_sd_model_name",
        "ss_network_module",
        "ss_network_dim",
        "ss_network_alpha",
        "ss_resolution",
        "modelspec.resolution",
        "ss_num_epochs",
        "ss_class_tokens",
        "modelspec.trigger_phrase",
        "modelspec.usage_hint",
    )
)
MAX_DESCRIPTION_CHARS = 65536
MAX_TEXT_CHARS = 4096
MAX_TAGS = 4096
MAX_TAG_CHARS = 512
MAX_RECORD_BYTES = 2 * 1024 * 1024
MAX_COUNT = 10**12
_PRIVATE_TEXT = re.compile(
    r"(?i)(?:https?://[^\s<>\"]*[?&](?:amp;)?(?:token|api_key|signature|x-amz-[\w-]+|x-goog-[\w-]+)=|"
    r"\bbearer\s+[a-z0-9._-]{8,}|\bsk-[a-z0-9_-]{24,}|\b[a-z]:[\\/]|/(?:home|Users|mnt)/|\\\\[^\\\s]+\\)"
)
PROVIDER_TEXT_FIELDS = frozenset(
    (
        "provider",
        "model_name",
        "version_name",
        "creator",
        "original_filename",
        "base_model_label",
        "trigger_words_state",
        "model_description",
        "version_description",
        "model_created_at",
        "model_updated_at",
        "version_created_at",
        "version_updated_at",
        "version_published_at",
        "base_model_type",
        "availability",
        "file_format",
        "file_precision",
        "file_size_label",
    )
)


def text(value: object, limit: int = MAX_TEXT_CHARS) -> str | None:
    """Keep wording/whitespace; omit empty, unsupported or oversized optional values, never truncate identities."""
    if not isinstance(value, str) or len(value) > limit or not value.strip():
        return None
    if value.strip().casefold() in {"none", "null", "n/a"}:
        return None
    # NUL and surrogate code points cannot be represented safely by SQLite/UTF-8.
    if "\x00" in value or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        return None
    if _PRIVATE_TEXT.search(value):
        return None
    return value


def identity(sha256: object, size: object) -> bool:
    return (
        isinstance(sha256, str)
        and re.fullmatch(r"[0-9a-f]{64}", sha256) is not None
        and isinstance(size, int)
        and not isinstance(size, bool)
        and 0 <= size < 2**63
    )


def embedded(value: object) -> dict | None:
    """Allowlist a descriptive record, retaining legacy values without re-normalizing their wording."""
    if not isinstance(value, dict):
        return None
    version = value.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version not in (1, 2):
        return None
    raw = value.get("fields")
    fields = {}
    if isinstance(raw, dict):
        for key in TEXT_FIELDS:
            limit = MAX_DESCRIPTION_CHARS if key == "modelspec.description" else MAX_TEXT_CHARS
            cleaned = text(raw.get(key), limit)
            if cleaned is not None:
                # This known field is a filename, not authority to retain a private path.
                fields[key] = re.split(r"[\\/]", cleaned)[-1] if key == "ss_sd_model_name" else cleaned
    tags = []
    raw_tags = value.get("tags")
    for pair in raw_tags[:MAX_TAGS] if isinstance(raw_tags, (list, tuple)) else ():
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        tag, count = pair
        if (
            text(tag, MAX_TAG_CHARS) is not None
            and isinstance(count, int)
            and not isinstance(count, bool)
            and 0 <= count <= 10**24
        ):
            tags.append([tag, count])  # legacy aggregates may exceed the new extractor's per-tag cap
    if not fields and not tags:
        return None
    result = {"version": 2, "fields": fields, "tags": tags}
    # Apply the aggregate budget to tag entries, not to their text/identity and not to unrelated fields.
    budget = len(encode({**result, "tags": []}).encode("utf-8"))
    result["tags"] = []
    for pair in tags:
        cost = len(json.dumps(pair, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + bool(result["tags"])
        if budget + cost > MAX_RECORD_BYTES:
            break
        result["tags"].append(pair)
        budget += cost
    return result


def provider(value: object) -> dict:
    """Explicit projection, never a raw provider payload or arbitrary nested training details."""
    if not isinstance(value, dict):
        return {}
    out = {}
    for key in PROVIDER_TEXT_FIELDS:
        limit = MAX_DESCRIPTION_CHARS if key.endswith("_description") else MAX_TEXT_CHARS
        cleaned = text(value.get(key), limit)
        if cleaned is not None:
            out[key] = re.split(r"[\\/]", cleaned)[-1] if key == "original_filename" else cleaned
    for key in ("model_id", "version_id", "file_id", "clip_skip"):
        number = value.get(key)
        if isinstance(number, int) and not isinstance(number, bool) and 0 <= number <= MAX_COUNT:
            out[key] = number
    if isinstance(value.get("nsfw"), bool):
        out["nsfw"] = value["nsfw"]
    for key in ("tags", "trigger_words"):
        values = value.get(key)
        if isinstance(values, (tuple, list)):
            out[key] = [item for item in values[:256] if text(item, MAX_TAG_CHARS) is not None]
    license_value = value.get("license")
    if isinstance(license_value, dict):
        permissions = {}
        for key in ("allowNoCredit", "allowDerivatives", "allowDifferentLicense", "allowCommercialUse"):
            item = license_value.get(key)
            if isinstance(item, bool) or text(item, 60) is not None:
                permissions[key] = item
            elif isinstance(item, list):
                permissions[key] = [part for part in item[:8] if text(part, 60) is not None]
        if permissions:
            out["license"] = permissions
    budget = MAX_RECORD_BYTES - len(encode(out).encode("utf-8")) - 256
    if details := provider_details(value.get("details"), budget=budget):
        out["details"] = details
    for key in ("tags", "trigger_words"):
        while len(encode(out).encode("utf-8")) > MAX_RECORD_BYTES and out.get(key):
            out[key] = out[key][: len(out[key]) // 2]
    return out


# Public provider declarations, separate from the operational projection.
_MODEL_FIELDS = (
    "id name description type checkpointType nsfw nsfwLevel availability supportsGeneration "
    "allowNoCredit allowCommercialUse allowDerivatives allowDifferentLicense minor poi sfwOnly mode "
    "createdAt updatedAt tags baseModels userId hasActivePaidAccess hasSfwFace coverImageId sfwCoverImageId"
).split()
_VERSION_FIELDS = (
    "id modelId name description air nsfwLevel createdAt updatedAt publishedAt status trainedWords "
    "trainingStatus baseModel baseModelType uploadType usageControl supportsGeneration availability "
    "clipSkip vaeId earlyAccessTimeFrame earlyAccessEndsAt licensingFee index flags covered coveredNext"
).split()
_FILE_FIELDS = (
    "id modelVersionId name type sizeKB primary pickleScanResult virusScanResult scannedAt "
    "isRequired required isLinkedComponent componentType overrideName"
).split()
_TRAINING_FIELDS = (
    "baseModel baseModelType baseModelId baseModelVersionId modelVersionId checkpoint checkpointId "
    "epochs numEpochs steps maxTrainSteps trainSteps repeats numRepeats resolution width height "
    "networkDim networkAlpha rank alpha optimizer optimizerType learningRate unetLR textEncoderLR "
    "unetLearningRate textEncoderLearningRate lrScheduler lrSchedulerNumCycles lrWarmupSteps "
    "batchSize trainBatchSize gradientAccumulationSteps seed clipSkip flipAug shuffleCaption "
    "keepTokens minSnrGamma noiseOffset networkModule mixedPrecision precision "
    "enableBucket minBucketReso maxBucketReso bucketResoSteps lr engine ecosystem shuffleTokens "
    "flipAugmentation trainTextEncoder textEncoderLr highPriority mediaType staging type negativePrompt"
).split()
_GENERATION_FIELDS = (
    "prompt negativePrompt negative_prompt seed steps sampler scheduler cfgScale guidance guidanceScale "
    "clipSkip Size size width height Model model Checkpoint checkpoint ModelHash modelHash denoisingStrength "
    "denoising_strength strength VAE vae vaeHash hiresUpscale hiresSteps hiresSampler hiresUpscaler "
    "denoise RNG engine ecosystem models vaes quantity resolution outputFormat priority Version"
).split() + [
    "Hires upscale",
    "Hires steps",
    "Hires upscaler",
    "Denoising strength",
    "CFG scale",
    "Clip skip",
    "Model hash",
    "Schedule type",
    "Created Date",
    "Module 1",
    "Module 2",
    "Module 3",
    "Module 4",
    "Template",
    "Negative Template",
]
_RESOURCE_FIELDS = (
    "id modelId modelVersionId versionId resourceId name type modelType baseModel air hash weight "
    "strength modelHash fileId unmatched"
).split()
_IMAGE_FIELDS = (
    "id postId username type width height nsfw nsfwLevel browsingLevel createdAt "
    "hash blurhash baseModel modelVersionIds hasMeta metadataAvailable onSite hasPositivePrompt "
    "availability minor poi remixOfId"
).split()
_IMAGE_STAT_FIELDS = "cryCount laughCount likeCount dislikeCount heartCount commentCount collectedCount".split()
_MAX_RELATED = 256
_MAX_EXAMPLES = 64
_MAX_EXAMPLE_BYTES = 256 * 1024


def _scalar(value: object, limit: int = MAX_TEXT_CHARS) -> object:
    """Keep bounded public scalar values, not arbitrary nested provider objects."""
    if isinstance(value, str):
        return text(value, limit)
    if type(value) is bool:
        return value
    if type(value) is int and abs(value) < 2**63:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return None


def _fields(value: object, names: list[str]) -> dict:
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in names:
        item = value.get(key)
        if isinstance(item, list):
            clean = [scalar for v in item[:MAX_TAGS] if (scalar := _scalar(v, MAX_TAG_CHARS)) is not None]
            if clean:
                result[key] = clean
        else:
            limit = (
                MAX_DESCRIPTION_CHARS
                if key in ("description", "prompt", "negativePrompt", "negative_prompt")
                else MAX_TEXT_CHARS
            )
            if (clean := _scalar(item, limit)) is not None:
                result[key] = clean
    return result


def _file_details(value: object) -> dict:
    result = _fields(value, _FILE_FIELDS)
    if not isinstance(value, dict):
        return result
    for key, names in (
        ("metadata", "format fp size quantization quantizationType precision isRequired"),
        ("hashes", "AutoV1 AutoV2 AutoV3 SHA256 SHA256_12 BLAKE3 CRC32"),
    ):
        if fields := _fields(value.get(key), names.split()):
            result[key] = fields
    return result


def _training(value: object) -> dict:
    result = _fields(value, _TRAINING_FIELDS)
    if isinstance(value, dict):
        samples = value.get("samplePrompts")
        if isinstance(samples, list):
            prompts = [item for raw in samples[:_MAX_EXAMPLES] if (item := text(raw, MAX_DESCRIPTION_CHARS))]
            if prompts:
                result["samplePrompts"] = prompts
        for key in ("params", "trainingParams", "parameters", "settings"):
            if fields := _fields(value.get(key), _TRAINING_FIELDS):
                result[key] = fields
    return result


def _version_details(value: object, *, include_files: bool = False) -> dict:
    result = _fields(value, _VERSION_FIELDS)
    if not isinstance(value, dict):
        return result
    if training := _training(value.get("trainingDetails")):
        result["trainingDetails"] = training
    if paid := _fields(
        value.get("paidAccess"),
        "type price currency amount startsAt endsAt earlyAccessEndsAt availability permanent".split(),
    ):
        result["paidAccess"] = paid
    if include_files and (files := _related(value.get("files"), _file_details)):
        result["files"] = files
    return result


def _related(value: object, project, limit: int = _MAX_RELATED) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [item for raw in value[:limit] if (item := project(raw))]


def provider_details(value: object, *, budget: int = MAX_RECORD_BYTES - 256) -> dict:
    """Validate supplemental model/version/file observations on capture and on read."""
    if not isinstance(value, dict):
        return {}
    result = {}
    model = _fields(value.get("model"), _MODEL_FIELDS)
    raw_model = value.get("model")
    if isinstance(raw_model, dict):
        if creator := _fields(raw_model.get("creator"), ["id", "username"]):
            model["creator"] = creator
    for key, item in (
        ("model", model),
        ("version", _version_details(value.get("version"))),
        ("file", _file_details(value.get("file"))),
    ):
        if item:
            candidate = {**result, key: item}
            if len(encode(candidate).encode("utf-8")) <= budget:
                result = candidate
    # Keep whole related records; one very large catalogue must not discard every sibling.
    for key, project in (("files", _file_details), ("versions", lambda v: _version_details(v, include_files=True))):
        raw = value.get(key)
        if not isinstance(raw, list):
            continue
        remaining = budget - len(encode({**result, key: []}).encode("utf-8"))
        retained = []
        for entry in raw[:_MAX_RELATED]:
            if item := project(entry):
                cost = len(encode(item).encode("utf-8")) + bool(retained)
                if cost <= remaining:
                    retained.append(item)
                    remaining -= cost
        if retained:
            result[key] = retained
    return result


def capture_provider_details(model: dict, version: dict, file: dict) -> dict:
    """Capture metadata already present in the selected download response."""
    return provider_details(
        {
            "model": model,
            "version": version,
            "file": file,
            "versions": model.get("modelVersions"),
            "files": version.get("files"),
        }
    )


def merge_provider_observations(previous: dict, incoming: dict, *, fill_only: bool = False) -> dict:
    """Merge partial observations without joining distinct provider identities."""
    result = dict(previous)
    for key, value in incoming.items():
        if value in (None, "", [], {}):
            continue
        old = result.get(key)
        if key == "examples" and isinstance(value, dict):
            result[key] = merge_provider_examples(old, value, fill_only=fill_only)
        elif isinstance(old, dict) and isinstance(value, dict):
            result[key] = merge_provider_observations(old, value, fill_only=fill_only)
        elif isinstance(old, list) and isinstance(value, list) and key in ("versions", "files"):
            combined = list(old)
            for item in value:
                identifier = item.get("id")
                index = next(
                    (i for i, entry in enumerate(combined) if identifier is not None and entry.get("id") == identifier),
                    None,
                )
                if index is not None:
                    combined[index] = merge_provider_observations(combined[index], item, fill_only=fill_only)
                elif item not in combined and len(combined) < _MAX_RELATED:
                    combined.append(item)
            result[key] = combined
        elif not fill_only or old in (None, "", [], {}):
            result[key] = value
    return result


def _named_strings(value: object, limit: int = MAX_TEXT_CHARS) -> dict:
    """Retain bounded public named hashes or prompt templates, not arbitrary nested objects."""
    if not isinstance(value, dict):
        return {}
    return {
        key: item
        for key, raw in list(value.items())[:_MAX_RELATED]
        if text(key, MAX_TAG_CHARS) is not None and (item := text(raw, limit)) is not None
    }


def _example(value: object) -> dict:
    result = _fields(value, _IMAGE_FIELDS)
    if not isinstance(value, dict):
        return result
    if stats := _fields(value.get("stats"), _IMAGE_STAT_FIELDS):
        result["stats"] = stats
    if metadata := _fields(value.get("metadata"), "hash size width height nsfwLevelReason".split()):
        result["metadata"] = metadata
    raw = value.get("meta")
    meta = _fields(raw, _GENERATION_FIELDS)
    if isinstance(raw, dict):
        seed = raw.get("seed")
        if type(seed) is int and 2**63 <= seed < 2**64:
            meta["seed"] = str(seed)  # Preserve an explicitly supplied unsigned seed without rounding.
        for key in ("resources", "civitaiResources", "additionalResources"):
            if resources := _related(raw.get(key), lambda item: _fields(item, _RESOURCE_FIELDS)):
                meta[key] = resources
        if hashes := _named_strings(raw.get("hashes")):
            meta["hashes"] = hashes
        for key in ("Template", "Negative Template"):
            if templates := _named_strings(raw.get(key), MAX_DESCRIPTION_CHARS):
                meta[key] = templates
        if ratio := _fields(raw.get("aspectRatio"), ["width", "height", "value"]):
            meta["aspectRatio"] = ratio
        if extra := _fields(raw.get("extra"), ["sourceImageIds"]):
            meta["extra"] = extra
    if meta:
        result["meta"] = meta
    return result if len(encode(result).encode("utf-8")) <= _MAX_EXAMPLE_BYTES else {}


def _example_identity(value: dict) -> tuple | None:
    """Match complementary observations of one preview, not visually similar images."""
    preview_hash = value.get("hash") or value.get("blurhash")
    width, height = value.get("width"), value.get("height")
    if not preview_hash or not width or not height:
        return None
    return preview_hash, width, height, value.get("type")


def matching_provider_example_key(key: str, item: dict, examples: dict) -> str | None:
    """Resolve an exact key or the same unambiguous anonymous/numeric image match used during retention."""
    if key in examples:
        return key
    identity = _example_identity(item)
    matches = [
        other
        for other, value in examples.items()
        if identity is not None
        and _example_identity(value) == identity
        and other.startswith("id:") != key.startswith("id:")
        and not (value.get("meta") and item.get("meta") and value["meta"] != item["meta"])
    ]
    return matches[0] if len(matches) == 1 else None


def _merge_example(examples: dict, key: str, item: dict, *, fill_only: bool = False) -> dict:
    """Prefer a numeric image ID; join an anonymous observation only to one unambiguous counterpart."""
    if key in examples:
        merged = merge_provider_observations(examples[key], item, fill_only=fill_only)
        return {**examples, key: merged}
    if (other := matching_provider_example_key(key, item, examples)) is not None:
        target = key if key.startswith("id:") else other
        merged = merge_provider_observations(examples[other], item, fill_only=fill_only)
        return {k: v for k, v in examples.items() if k != other} | {target: merged}
    return {**examples, key: item}


def merge_provider_examples(previous: object, incoming: object, *, fill_only: bool = False) -> dict:
    """Merge bounded observations without evicting valid retained examples."""
    examples = {}
    for value in (previous, incoming):
        if not isinstance(value, dict):
            continue
        for key, raw in list(value.items())[:_MAX_EXAMPLES]:
            if not isinstance(key, str) or not re.fullmatch(r"(?:id:[0-9]+|media:[0-9a-f]{64})", key):
                continue
            if item := _example(raw):
                candidate = _merge_example(examples, key, item, fill_only=fill_only)
                if (
                    len(candidate) <= _MAX_EXAMPLES
                    and all(len(encode(v).encode("utf-8")) <= _MAX_EXAMPLE_BYTES for v in candidate.values())
                    and len(encode(candidate).encode("utf-8")) <= MAX_RECORD_BYTES
                ):
                    examples = candidate
    return examples


def provider_examples(value: object) -> dict:
    """Project bounded examples and consolidate complementary listing/version observations."""
    return merge_provider_examples({}, value)


def capture_provider_example(raw: object) -> tuple[str, dict] | None:
    """One bounded observation and its stable key, without retaining its media URL."""
    if not isinstance(raw, dict) or not (item := _example(raw)):
        return None
    identifier = item.get("id")
    if type(identifier) is int and identifier > 0:
        return f"id:{identifier}", item
    media = raw.get("url")
    # Listing and exact-version responses describe the same preview with the same media URL.
    # Exclude query/fragment (which can carry authorization) and never persist the URL itself.
    if isinstance(media, str):
        try:
            parts = urlsplit(media)
            media = parts._replace(query="", fragment="").geturl() if parts.scheme == "https" else None
        except ValueError:
            media = None
    else:
        media = None
    return "media:" + hashlib.sha256((media or encode(item)).encode("utf-8")).hexdigest(), item


def capture_provider_examples(version: dict) -> dict:
    """Use image IDs or public media URL identity without storing URLs; fall back to an observation digest."""
    images = version.get("images")
    if not isinstance(images, list):
        return {}
    result = {}
    for raw in images[:_MAX_EXAMPLES]:
        if captured := capture_provider_example(raw):
            key, item = captured
            result[key] = merge_provider_observations(result.get(key, {}), item)
    return provider_examples(result)


# Provider counters are observations, not quality scores. Keep unknown separate from zero.
STATISTIC_FIELDS = (
    "downloadCount",
    "ratingCount",
    "rating",
    "thumbsUpCount",
    "thumbsDownCount",
    "favoriteCount",
    "commentCount",
    "collectedCount",
    "imageCount",
    "tippedAmountCount",
)


def provider_statistics(value: object) -> dict:
    """Validate independently stored, timestamped model and version metrics."""
    if not isinstance(value, dict):
        return {}
    result = {}
    scopes = ["model", "version"] + [
        scope for scope in value if isinstance(scope, str) and re.fullmatch(r"version:[0-9]{1,12}", scope)
    ][:_MAX_RELATED]
    for scope in scopes:
        metrics = value.get(scope)
        if not isinstance(metrics, dict):
            continue
        retained = {}
        for key in STATISTIC_FIELDS:
            observation = metrics.get(key)
            if not isinstance(observation, dict):
                continue
            number = observation.get("value")
            timestamp = text(observation.get("observed_at"), 40)
            if type(number) in (int, float) and 0 <= number <= MAX_COUNT and math.isfinite(number) and timestamp:
                retained[key] = {"value": number, "observed_at": timestamp}
        if retained:
            result[scope] = retained
    return result


def capture_provider_statistics(model: dict, version: dict, observed_at: str) -> dict:
    """Project public statistics from existing responses; never initiate a refresh."""
    result = {}
    sources = [("model", model), ("version", version)]
    siblings = model.get("modelVersions")
    if isinstance(siblings, list):
        sources.extend(
            (f"version:{item['id']}", item)
            for item in siblings[:_MAX_RELATED]
            if isinstance(item, dict)
            and type(item.get("id")) is int
            and 0 < item["id"] < 10**12
            and item["id"] != version.get("id")
        )
    for scope, source in sources:
        metrics = source.get("stats")
        if isinstance(metrics, dict):
            result[scope] = {
                key: {"value": metrics[key], "observed_at": observed_at} for key in STATISTIC_FIELDS if key in metrics
            }
    return provider_statistics(result)


def encode(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def display_record(metadata: dict | None) -> dict | None:
    """Select one source for the existing training-details UI, without merging source or provider declarations."""
    if not metadata:
        return None
    for key in ("embedded_sources", "legacy_outputs"):
        rows = metadata.get(key, ())
        if rows:
            return rows[0]["metadata"]
    return None
