"""Read-only LoRA usage presentation shared by desktop metadata surfaces.

Fields are selected from the existing detached descriptive lookup. No provider,
persistence, compatibility or generation authority belongs in this module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser

from dtflow.services.lora_convert.source_metadata import detail_model


@dataclass(frozen=True)
class MetadataSection:
    """A labeled group of selectable display values, with its source in the heading."""

    title: str
    rows: tuple[tuple[str, str], ...]
    kind: str = "usage"
    chips: tuple[tuple[str, tuple[str, ...]], ...] = ()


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


def _section(title: str, rows, *, kind: str = "usage") -> MetadataSection | None:
    rows = tuple(rows)
    fields = tuple((label, shown) for label, value in rows if (shown := _value(value)))
    chips = tuple(
        (label, tuple(part for item in values if (part := _value(item))))
        for label, value in rows
        if label in ("Provider trigger words", "Provider tags", "File-declared trigger words")
        for values in (value if isinstance(value, (tuple, list)) else (value,),)
        if _value(value)
    )
    return MetadataSection(title, fields, kind, chips) if fields else None


# Keep the generation context separate from training and provenance. Aliases
# with distinct supplied values remain visible rather than silently overriding.
_SETTINGS = (
    ("Checkpoint", "Model", "model"),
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


def example_section(title: str, example: dict) -> MetadataSection | None:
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


def usage_sections(metadata: dict) -> tuple[MetadataSection, ...]:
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


def _field_label(key: str) -> str:
    """Readable labels for supplementary fields already allowlisted by the metadata service."""
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", key.replace("_", " "))
    return words[:1].upper() + words[1:]


def _fact_rows(fields: dict, *, prefix: str = ""):
    """Flatten retained structured facts into selectable key/value rows, not raw JSON."""
    for key, value in fields.items():
        label = prefix + _field_label(key)
        if isinstance(value, dict):
            yield from _fact_rows(value, prefix=label + " · ")
        elif isinstance(value, list) and value and isinstance(value[0], dict):
            for index, item in enumerate(value, 1):
                yield from _fact_rows(item, prefix=f"{label} {index} · ")
        elif shown := _value(value):
            yield label, description_text(shown) if "description" in key.lower() else shown


def details_sections(metadata: dict) -> tuple[MetadataSection, ...]:
    """Full read-only projection; reuse the usage and example sections verbatim."""
    sections = list(usage_sections(metadata))
    if section := _section("Saved metadata", (("Saved trigger words", metadata.get("saved_trigger_words")),)):
        sections.insert(0, section)

    def append(title, rows):
        if section := _section(title, rows, kind="facts"):
            sections.append(section)

    for observation in metadata.get("providers", ()):
        title = _provider_title(observation)
        details = observation.get("details", {})
        append(
            f"Identity and provenance · {title}",
            (
                ("Creator", observation.get("creator")),
                ("Model ID", observation.get("model_id")),
                ("Version ID", observation.get("version_id")),
                ("File ID", observation.get("file_id")),
                ("Base model", observation.get("base_model_label")),
                ("Original filename", observation.get("original_filename")),
                ("Source SHA-256", observation.get("source_sha256")),
                ("Source size (bytes)", observation.get("source_size")),
                ("Availability", observation.get("availability")),
                ("File format", observation.get("file_format")),
                ("File precision", observation.get("file_precision")),
            ),
        )
        for group, label in (("model", "Model"), ("version", "Version"), ("file", "File")):
            fields = details.get(group, {})
            excluded = {"description", "tags", "trainedWords", "trainingDetails"}
            append(f"{label} information · {title}", _fact_rows({k: v for k, v in fields.items() if k not in excluded}))
        append(f"Training · {title}", _fact_rows(details.get("version", {}).get("trainingDetails", {})))
        for key, label in (("files", "Related files"), ("versions", "Related versions")):
            rows = []
            for index, item in enumerate(details.get(key, ()), 1):
                name = _value(item.get("name")) or f"{label} {index}"
                # Inventories are compact; the selected version/file has its own complete facts above.
                facts = {
                    k: item[k]
                    for k in ("id", "baseModel", "availability", "type", "sizeKB", "primary", "metadata", "hashes")
                    if k in item
                }
                values = [f"{field}: {value}" for field, value in _fact_rows(facts)]
                for file in item.get("files", ()):
                    file_name = _value(file.get("name"))
                    file_id = _value(file.get("id"))
                    if file_name or file_id:
                        values.append(" · ".join(part for part in (file_name, f"ID: {file_id}" if file_id else "") if part))
                rows.append((name, "\n".join(values)))
            append(f"{label} · {title}", rows)
        append(f"License · {title}", _fact_rows(observation.get("license", {})))
        for scope, metrics in observation.get("statistics", {}).items():
            append(
                f"Statistics ({scope}) · {title}",
                (
                    (_field_label(key), f"{value['value']} · observed {value['observed_at']}")
                    for key, value in metrics.items()
                ),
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
            )
    return tuple(sections)
