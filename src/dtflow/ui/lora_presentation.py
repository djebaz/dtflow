"""Read-only LoRA usage presentation shared by desktop metadata surfaces.

Fields are selected from the existing detached descriptive lookup. No provider,
persistence, compatibility or generation authority belongs in this module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from html.parser import HTMLParser

from dtflow.services.lora_convert.source_metadata import detail_model


@dataclass(frozen=True)
class MetadataSection:
    """A labeled group of selectable display values, with its source in the heading."""

    title: str
    rows: tuple[tuple[str, str], ...]
    kind: str = "usage"
    chips: tuple[tuple[str, tuple[str, ...]], ...] = ()
    icon: str = ""
    thumbnail_url: str | None = field(default=None, repr=False)


class _DescriptionText(HTMLParser):
    """Extract readable paragraphs from provider descriptions without rendering provider HTML."""

    _BLOCKS = {"p", "div", "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "br"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs) -> None:
        if tag in {"script", "style"}:
            self._hidden += 1
        elif not self._hidden and tag in self._BLOCKS:
            self.parts.append("\n")
            if tag == "li":
                self.parts.append("• ")

    def handle_endtag(self, tag) -> None:
        if tag in {"script", "style"} and self._hidden:
            self._hidden -= 1
        elif not self._hidden and tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data) -> None:
        if not self._hidden:
            self.parts.append(data)


def description_text(value: str) -> str:
    """Keep author wording; HTML formatting is reduced to inert text and paragraph breaks."""
    if not re.search(r"</?(?:p|br|div|ul|ol|li|h[1-6]|b|strong|em|i|span|a|script|style)\b", value, re.I):
        return value
    parser = _DescriptionText()
    parser.feed(value)
    parser.close()
    return re.sub(r"\n[ \t]*\n(?:[ \t]*\n)*", "\n\n", "".join(parser.parts)).strip()


def _value(value: object) -> str:
    if isinstance(value, str):
        return value if value.strip() else ""
    if type(value) in (int, float, bool):
        return str(value)
    if isinstance(value, (list, tuple)):
        return " · ".join(part for item in value if (part := _value(item)))
    return ""


def _section(title: str, rows, *, kind: str = "usage", icon: str = "") -> MetadataSection | None:
    rows = tuple(rows)
    fields = tuple((label, shown) for label, value in rows if (shown := _value(value)))
    chips = tuple(
        (label, tuple(part for item in values if (part := _value(item))))
        for label, value in rows
        if label in ("Provider trigger words", "Provider tags", "File-declared trigger words")
        for values in (value if isinstance(value, (tuple, list)) else (value,),)
        if _value(value)
    )
    return MetadataSection(title, fields, kind, chips, icon) if fields else None


# Keep the generation context separate from training and provenance. Aliases
# with distinct supplied values remain visible rather than silently overriding.
_SETTINGS = (
    ("Checkpoint", "Model", "model", "Checkpoint", "checkpoint"),
    ("VAE", "VAE", "vae"),
    ("LoRA/resource models", "models"),
    ("VAEs", "vaes"),
    ("Sampler", "sampler"),
    ("Scheduler", "scheduler", "Schedule type"),
    ("Steps", "steps"),
    ("Guidance / CFG", "cfgScale", "CFG scale", "guidance", "guidanceScale"),
    ("Seed", "seed"),
    ("Size", "Size", "size", "resolution"),
    ("Width", "width"),
    ("Height", "height"),
    ("Clip skip", "clipSkip", "Clip skip"),
    ("Denoising strength", "denoisingStrength", "denoising_strength", "Denoising strength", "denoise"),
    ("Strength", "strength"),
    ("Hi-res upscale", "hiresUpscale", "Hires upscale"),
    ("Hi-res steps", "hiresSteps", "Hires steps"),
    ("Hi-res sampler", "hiresSampler"),
    ("Hi-res upscaler", "hiresUpscaler", "Hires upscaler"),
    ("RNG", "RNG"),
    ("Engine", "engine"),
    ("Ecosystem", "ecosystem"),
    ("Quantity", "quantity"),
    ("Output format", "outputFormat"),
    ("Priority", "priority"),
    ("Version", "Version"),
    ("Module 1", "Module 1"),
    ("Module 2", "Module 2"),
    ("Module 3", "Module 3"),
    ("Module 4", "Module 4"),
)


def _aliases(meta: dict, label: str, *keys: str):
    values = tuple(dict.fromkeys(shown for key in keys if (shown := _value(meta.get(key)))))
    if values:
        yield label, " · ".join(values)


def _resource(value: dict) -> str:
    parts = []
    for label, key in (
        ("", "name"),
        ("Type", "type"),
        ("Model type", "modelType"),
        ("Base model", "baseModel"),
        ("Model ID", "modelId"),
        ("Version ID", "modelVersionId"),
        ("Version ID", "versionId"),
        ("Resource ID", "resourceId"),
        ("ID", "id"),
        ("Weight", "weight"),
        ("Strength", "strength"),
        ("AIR", "air"),
    ):
        if shown := _value(value.get(key)):
            part = f"{label}: {shown}" if label else shown
            if part not in parts:
                parts.append(part)
    return " · ".join(parts)


_LORA_TAG = re.compile(r"<lora:([^<>:\r\n]+):([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)>", re.IGNORECASE)


def example_section(title: str, example: dict, *, details: bool = False) -> MetadataSection | None:
    """One retained example, keeping its prompts, parameters and resources together."""
    meta = example.get("meta") or {}
    rows = list(_aliases(meta, "Positive prompt", "prompt"))
    negative = _value(meta.get("negativePrompt"))
    alternate = _value(meta.get("negative_prompt"))
    if negative and alternate and negative != alternate:
        # Preserve conflicting originals separately; neither is an unambiguous draft value.
        rows.extend((("Negative prompt (negativePrompt)", negative), ("Negative prompt (negative_prompt)", alternate)))
    elif negative or alternate:
        rows.append(("Negative prompt", negative or alternate))
    for label, *keys in _SETTINGS:
        rows.extend(_aliases(meta, label, *keys))
    if details:
        if not any(label == "Checkpoint" for label, _ in rows):
            checkpoints = dict.fromkeys(
                _resource(item)
                for key in ("resources", "civitaiResources", "additionalResources")
                for item in meta.get(key, ())
                if str(item.get("modelType") or item.get("type")).lower() in {"model", "checkpoint"}
            )
            if checkpoints:
                rows.append(("Checkpoint resource", "\n".join(checkpoints)))
        # Some examples declare LoRA names/weights only in literal generation prompt tags.
        # Keep them distinct from structured provider resources; never default a missing weight.
        tags = dict.fromkeys(
            tag
            for key in ("prompt", "negativePrompt", "negative_prompt")
            for tag in _LORA_TAG.findall(_value(meta.get(key)))
        )
        if tags:
            rows.append(("LoRAs in prompt", "\n".join(f"{name} · Weight: {weight}" for name, weight in tags)))
    for label, key in (
        ("Resources", "resources"),
        ("Civitai resources", "civitaiResources"),
        ("Additional resources", "additionalResources"),
    ):
        if resources := meta.get(key):
            rows.append((label, "\n".join(part for item in resources if (part := _resource(item)))))
    for key in ("Template", "Negative Template"):
        if templates := meta.get(key):
            rows.append((key, "\n".join(f"{name}: {value}" for name, value in templates.items())))
    if ratio := meta.get("aspectRatio"):
        rows.append(("Aspect ratio", " · ".join(f"{key}: {value}" for key, value in ratio.items())))
    if details and rows and not any(label in {"Size", "Width", "Height"} for label, _ in rows):
        width, height = example.get("width"), example.get("height")
        if type(width) is int and type(height) is int and width > 0 and height > 0:
            rows.append(("Image dimensions", f"{width} × {height}"))
    return _section(title, rows, kind="example")


def _provider_title(provider: dict) -> str:
    name = _value(provider.get("provider"))
    return " · ".join(
        part
        for part in (
            "Civitai" if name.casefold() == "civitai" else name or "Provider",
            _value(provider.get("model_name")),
            _value(provider.get("version_name")),
        )
        if part
    )


def usage_sections(metadata: dict, *, include_examples: bool = True) -> tuple[MetadataSection, ...]:
    """Generation-relevant local declarations and examples, with no training settings or media."""
    sections = []
    examples = []
    for provider in metadata.get("providers", ()):
        title = _provider_title(provider)
        rows = (
            ("Version description", description_text(_value(provider.get("version_description")))),
            ("Model description", description_text(_value(provider.get("model_description")))),
            ("Provider trigger words", provider.get("trigger_words")),
            ("Provider tags", provider.get("tags")),
        )
        if section := _section(title, rows):
            sections.append(section)
        if include_examples:
            for index, example in enumerate(provider.get("examples", {}).values(), 1):
                identifier = _value(example.get("id"))
                heading = f"Example {index} · {title}" + (f" · image {identifier}" if identifier else "")
                if section := example_section(heading, example):
                    examples.append(section)

    for key, origin in (("embedded_sources", "Embedded source"), ("legacy_outputs", "Legacy output")):
        observations = metadata.get(key, ())
        for index, observation in enumerate(observations, 1):
            record = observation["metadata"]
            fields = record.get("fields", {})
            model = detail_model(record)
            tags = " · ".join(f"{tag} ({count})" for tag, count in model.tag_counts)
            if not tags:
                tags = " · ".join(model.tags)
            rows = (
                ("Usage instructions", fields.get("modelspec.usage_hint")),
                ("File description", fields.get("modelspec.description")),
                ("File-declared trigger words", fields.get("modelspec.trigger_phrase")),
                ("Training/class phrase", fields.get("ss_class_tokens")),
                ("Training tags (not necessarily triggers)", tags),
            )
            title = f"{origin} {index}" if len(observations) > 1 else origin
            if section := _section(title, rows):
                sections.append(section)
    return tuple(sections + examples)


_FACT_LABELS = {
    "id": "ID",
    "modelId": "Model ID",
    "modelVersionId": "Version ID",
    "baseModelId": "Base model ID",
    "baseModelVersionId": "Base model version ID",
    "userId": "Creator ID",
    "vaeId": "VAE ID",
    "clipSkip": "CLIP skip",
    "sizeKB": "File size",
    "fp": "Precision",
    "SHA256": "SHA-256",
    "SHA256_12": "SHA-256 (short)",
    "allowNoCredit": "Use without credit",
    "allowCommercialUse": "Commercial use",
    "allowDerivatives": "Allow derivatives",
    "allowDifferentLicense": "Allow a different license",
    "downloadCount": "Downloads",
    "thumbsUpCount": "Likes",
    "thumbsDownCount": "Dislikes",
    "ratingCount": "Ratings",
    "commentCount": "Comments",
    "collectedCount": "Collections",
    "imageCount": "Images",
    "networkDim": "Rank",
    "networkAlpha": "Alpha",
    "learningRate": "Learning rate",
    "unetLR": "U-Net learning rate",
    "textEncoderLR": "Text encoder learning rate",
}


def _field_label(key: str) -> str:
    """Readable labels for supplementary fields already allowlisted by the metadata service."""
    if key in _FACT_LABELS:
        return _FACT_LABELS[key]
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", key.replace("_", " "))
    return words[:1].upper() + words[1:]


def _size_text(size: int | float) -> str:
    if size >= 1024**3:
        return f"{size / 1024**3:,.2f} GiB"
    if size >= 1024**2:
        return f"{size / 1024**2:,.1f} MiB"
    if size >= 1024:
        return f"{size / 1024:,.1f} KiB"
    return f"{size:,.0f} bytes"


def _date_text(value: str) -> str:
    return value.replace("T", " ", 1).replace("+00:00", " UTC").removesuffix("Z") + (
        " UTC" if value.endswith("Z") else ""
    )


def _fact_value(key: str, value: object) -> str:
    if type(value) is bool:
        return "Yes" if value else "No"
    if key == "sizeKB" and type(value) in (int, float):
        return f"≈ {_size_text(value * 1024)}"
    if isinstance(value, str) and re.match(r"^\d{4}-\d{2}-\d{2}T", value):
        return _date_text(value)
    return _value(value)


def _fact_rows(fields: dict, *, prefix: str = ""):
    """Present retained structured facts as labeled, human-readable values."""
    for key, value in fields.items():
        label = prefix + _field_label(key)
        if isinstance(value, dict):
            yield from _fact_rows(value, prefix=label + " · ")
        elif isinstance(value, list) and value and isinstance(value[0], dict):
            for index, item in enumerate(value, 1):
                yield from _fact_rows(item, prefix=f"{label} {index} · ")
        elif shown := _fact_value(key, value):
            yield label, description_text(shown) if "description" in key.lower() else shown


def _details_examples(providers, thumbnails: dict[str, str]) -> tuple[MetadataSection, ...]:
    """Keep the original photo and its own creation data together, including photo-only examples."""
    examples = []
    for provider in providers:
        observed = provider.get("examples", {})
        media = thumbnails if len(providers) == 1 else {}
        origin = (
            "Civitai" if len(providers) == 1 and provider.get("provider") == "civitai" else _provider_title(provider)
        )
        for key in dict.fromkeys((*media, *observed)):
            item = observed.get(key, {})
            url = media.get(key)
            number = len(examples) + 1
            identifier = _value(item.get("id"))
            title = f"Example {number} · {origin}" + (f" · image {identifier}" if identifier else "")
            section = example_section(title, item, details=True)
            if section is None and url is None:
                continue
            if section is None:
                section = MetadataSection(title, (), kind="example")
            examples.append(replace(section, icon="image", thumbnail_url=url))
    note = (
        "Example photos and the creation settings supplied for each image. Photos load as you scroll."
        if examples
        else "No example photos or creation settings were provided for this version or retained locally."
    )
    heading = MetadataSection("Generation examples", (("", note),), kind="note", icon="image")
    return (heading, *sorted(examples, key=lambda section: not section.rows))


def details_sections(
    metadata: dict, *, example_thumbnails: dict[str, str] | None = None
) -> tuple[MetadataSection, ...]:
    """Full read-only projection; prioritize usage and keep technical provenance lower down."""
    providers = metadata.get("providers", ())
    sections = list(usage_sections(metadata, include_examples=False))
    # The hero already identifies the model and exact version; avoid repeating them in every heading.
    if len(providers) == 1:
        observation = providers[0]
        full_title = _provider_title(observation)
        origin = "Civitai" if observation.get("provider") == "civitai" else "Provider"
        sections = [
            replace(
                section,
                title=f"Description and usage · {origin}" if section.title == full_title else section.title,
                icon="document",
            )
            for section in sections
        ]
    if section := _section(
        "Saved metadata", (("Saved trigger words", metadata.get("saved_trigger_words")),), icon="list-checks"
    ):
        sections.insert(0, section)
    sections.extend(_details_examples(providers, example_thumbnails or {}))

    def append(title, rows, *, icon="info", kind="facts"):
        if section := _section(title, rows, kind=kind, icon=icon):
            sections.append(section)

    for observation in providers:
        title = (
            ("Civitai" if observation.get("provider") == "civitai" else "Provider")
            if len(providers) == 1
            else _provider_title(observation)
        )
        details = observation.get("details", {})
        version = details.get("version", {})
        file = details.get("file", {})
        append(
            f"File and version · {title}",
            (
                ("File", observation.get("original_filename") or file.get("name")),
                ("File size", _fact_value("sizeKB", file.get("sizeKB"))),
                ("Format", observation.get("file_format") or file.get("metadata", {}).get("format")),
                ("Precision", observation.get("file_precision") or file.get("metadata", {}).get("fp")),
                (
                    "Published",
                    _fact_value("publishedAt", observation.get("version_published_at") or version.get("publishedAt")),
                ),
                ("Availability", observation.get("availability") or version.get("availability")),
                ("Base model type", observation.get("base_model_type") or version.get("baseModelType")),
            ),
            icon="hard-drive",
        )
        append(f"Training · {title}", _fact_rows(version.get("trainingDetails", {})), icon="settings")
        for scope, metrics in observation.get("statistics", {}).items():
            scope_label = {"model": "Model", "version": "Selected version"}.get(
                scope, scope.replace("version:", "Version ")
            )
            append(
                f"{scope_label} statistics · {title}",
                (
                    (_field_label(key), f"{value['value']:,} · observed {_date_text(value['observed_at'])}")
                    for key, value in metrics.items()
                ),
                icon="calendar",
            )
        for key, label in (("files", "Related files"), ("versions", "Related versions")):
            rows = []
            for index, item in enumerate(details.get(key, ()), 1):
                name = _value(item.get("name")) or f"{label} {index}"
                parts = [
                    _fact_value("baseModel", item.get("baseModel")),
                    _fact_value("type", item.get("type")),
                    _fact_value("sizeKB", item.get("sizeKB")),
                    _fact_value("availability", item.get("availability")),
                    "Primary file" if item.get("primary") is True else "",
                    f"ID: {item['id']}" if item.get("id") is not None else "",
                ]
                values = [" · ".join(part for part in parts if part)]
                values.extend(
                    f"{field}: {value}"
                    for field, value in _fact_rows({k: item[k] for k in ("metadata", "hashes") if k in item})
                )
                for related_file in item.get("files", ()):
                    file_name = _value(related_file.get("name"))
                    file_id = _value(related_file.get("id"))
                    if file_name or file_id:
                        values.append(
                            " · ".join(part for part in (file_name, f"ID: {file_id}" if file_id else "") if part)
                        )
                rows.append((name, "\n".join(part for part in values if part)))
            append(f"{label} · {title}", rows, icon="layers", kind="inventory")
        append(f"License · {title}", _fact_rows(observation.get("license", {})), icon="shield-check")

        size = observation.get("source_size")
        append(
            f"Source and identifiers · {title}",
            (
                ("Creator", observation.get("creator")),
                ("Model ID", observation.get("model_id")),
                ("Version ID", observation.get("version_id")),
                ("File ID", observation.get("file_id")),
                ("Source SHA-256", observation.get("source_sha256")),
                ("Source size", f"{_size_text(size)} ({size:,} bytes)" if type(size) is int else None),
            ),
            icon="info",
        )
        # The prominent sections above cover ordinary use. Keep the remaining
        # retained declarations inspectable without repeating identical identity fields.
        for group, label in (("model", "Model"), ("version", "Version"), ("file", "File")):
            fields = details.get(group, {})
            excluded = {"description", "tags", "trainedWords", "trainingDetails", "name", "id"}
            if group == "version":
                excluded |= {"baseModel", "baseModelType", "availability", "publishedAt"}
            elif group == "file":
                excluded |= {"sizeKB"}
            append(
                f"Additional {label.lower()} declarations · {title}",
                _fact_rows({k: v for k, v in fields.items() if k not in excluded}),
                icon="settings",
            )

    for key, title in (("embedded_sources", "Embedded source"), ("legacy_outputs", "Legacy output")):
        for index, observation in enumerate(metadata.get(key, ()), 1):
            record = observation["metadata"]
            fields = record.get("fields", {})
            append(
                f"Training and provenance · {title} {index}",
                (
                    ("Title", fields.get("modelspec.title")),
                    ("Author", fields.get("modelspec.author")),
                    ("Date", fields.get("modelspec.date")),
                    ("License", fields.get("modelspec.license")),
                    ("Architecture", fields.get("modelspec.architecture")),
                    ("Trained as", fields.get("ss_output_name")),
                    ("Base model", fields.get("ss_base_model_version")),
                    ("Checkpoint", fields.get("ss_sd_model_name")),
                    ("Network module", fields.get("ss_network_module")),
                    ("Rank", fields.get("ss_network_dim")),
                    ("Alpha", fields.get("ss_network_alpha")),
                    ("Resolution", fields.get("ss_resolution")),
                    ("ModelSpec resolution", fields.get("modelspec.resolution")),
                    ("Epochs", fields.get("ss_num_epochs")),
                    ("Source SHA-256", observation.get("source_sha256")),
                    ("Source size (bytes)", observation.get("source_size")),
                ),
                icon="settings",
            )
    return tuple(sections)
