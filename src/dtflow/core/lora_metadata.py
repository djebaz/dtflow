"""Bounded, advisory LoRA descriptions. No paths, provider clients or persistence."""

from __future__ import annotations

import json
import re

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


def text(value: object, limit: int = MAX_TEXT_CHARS) -> str | None:
    """Keep wording/whitespace; omit empty, unsupported or oversized optional values, never truncate identities."""
    if not isinstance(value, str) or len(value) > limit or not value.strip():
        return None
    if value.strip().casefold() in {"none", "null", "n/a"}:
        return None
    # NUL and surrogate code points cannot be represented safely by SQLite/UTF-8.
    if "\x00" in value or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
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
            and count >= 0
        ):
            tags.append([tag, min(count, MAX_COUNT)])
    if not fields and not tags:
        return None
    result = {"version": 2, "fields": fields, "tags": tags}
    return result if len(encode(result).encode("utf-8")) <= MAX_RECORD_BYTES else None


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
