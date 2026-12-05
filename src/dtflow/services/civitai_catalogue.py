"""Bounded public BaseModel catalogue; converter support comes only from the shared registry."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

from dtflow.persistence.cache_coordination import cache_access, category_path, check_path
from dtflow.persistence.inventory_cache import CACHE_VERSION
from dtflow.services import civitai
from dtflow.services.lora_convert.registry import MAX_PROVIDER_FAMILIES, MAX_PROVIDER_LABEL

MAX_BYTES = 256 * 1024
FALLBACK = Path(__file__).with_name("lora_convert") / "data" / "civitai_base_models.json"


def parse_labels(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not 0 < len(value) <= MAX_PROVIDER_FAMILIES:
        raise ValueError("Invalid Civitai BaseModel catalogue.")
    if any(
        not isinstance(label, str)
        or not 0 < len(label) <= MAX_PROVIDER_LABEL
        or label != label.strip()
        or any(ord(char) < 32 for char in label)
        for label in value
    ):
        raise ValueError("Invalid Civitai base-model label.")
    return tuple(dict.fromkeys(value))


def _read(path: Path) -> dict:
    check_path(path)
    with path.open("rb") as handle:
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Civitai catalogue exceeds its size limit.")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("Invalid Civitai catalogue.")
    return value


def load_catalogue(state: Path | None, *, no_cache: bool = False) -> tuple[str, ...]:
    """Last valid public catalogue, or a packaged browse-only snapshot; never account evidence."""
    if state is not None and not no_cache:
        try:
            with cache_access(state):
                document = _read(category_path(state, "inventory") / "civitai_families.json")
                if document.get("cache_version") == CACHE_VERSION:
                    return parse_labels(document.get("BaseModel"))
        except (OSError, ValueError):
            pass
    return parse_labels(_read(FALLBACK).get("BaseModel"))


def refresh_catalogue(state: Path | None, *, no_cache: bool = False) -> tuple[str, ...]:
    """Worker-only refresh. Failure leaves the previous cache untouched and does not block All."""
    with civitai.new_client() as client:
        body = civitai._fetch_json(client, f"{civitai.API_ROOT}/enums", None)
    labels = parse_labels(body.get("BaseModel"))  # never ActiveBaseModel
    if state is not None and not no_cache:
        try:
            with cache_access(state):
                folder = category_path(state, "inventory")
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / "civitai_families.json"
                check_path(path)
                temporary = folder / f".civitai-families-{uuid.uuid4().hex}.tmp"
                try:
                    with temporary.open("x", encoding="utf-8", newline="\n") as handle:
                        json.dump({"cache_version": CACHE_VERSION, "BaseModel": labels}, handle, ensure_ascii=False)
                        handle.write("\n")
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
        except OSError:
            pass  # live choices remain useful even if cache is busy/unwritable
    return labels
