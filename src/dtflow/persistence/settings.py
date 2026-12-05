"""Shared application settings (the DT+, local and segmentation concurrency defaults, and UI preferences) in ``<state>/settings.json``.

The concurrency values are user-selected client policy, not verified cloud entitlement. The file is credential-free, versioned
independently of the application and of the SQLite store, and written atomically. A newer schema is rejected rather
than rewritten.
"""

import json
import os
import threading
from pathlib import Path
from tempfile import NamedTemporaryFile

from dtflow.core.models import MAX_LOCAL_CONCURRENCY, MAX_QUEUE_CONCURRENCY, ValidationError
from dtflow.persistence.runtime_environment import environment_key

SCHEMA_VERSION = 1
MAX_CLOUD_CONCURRENCY = MAX_QUEUE_CONCURRENCY
_SETTINGS_LOCK = threading.Lock()  # All preference groups replace the same document.


class SettingsError(ValidationError):
    pass


def validate_concurrency(value: object, maximum: int = MAX_CLOUD_CONCURRENCY) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise SettingsError(f"Concurrency must be an integer in 1..{maximum}.")
    return value


def _read(state: Path) -> dict:
    """The validated settings document ({} when there is no file); a newer or malformed file is refused."""
    path = Path(state) / "settings.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise SettingsError("Settings file could not be read.") from exc
    if not isinstance(document, dict) or type(document.get("schema_version")) is not int:
        raise SettingsError("Settings file is malformed.")
    if document["schema_version"] != SCHEMA_VERSION:
        raise SettingsError("Unsupported settings schema version; the file was left unchanged.")
    return document


def _write(state: Path, document: dict) -> Path:
    target = Path(state) / "settings.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=target.parent,
            prefix=".settings-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump({**document, "schema_version": SCHEMA_VERSION}, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


LORA_PICKER_SORTS = ("name_asc", "name_desc", "date_desc", "date_asc")


def load_lora_picker_sort(state: Path) -> str:
    """Read the application-wide display sort; invalid or missing values use A–Z."""
    value = _read(state).get("lora_picker_sort")
    return value if value in LORA_PICKER_SORTS else "name_asc"


def save_lora_picker_sort(state: Path, value: str) -> None:
    """Persist the display sort atomically without changing other preferences."""
    if value not in LORA_PICKER_SORTS:
        raise SettingsError("Unknown LoRA picker sort.")
    with _SETTINGS_LOCK:
        document = _read(state)
        if document.get("lora_picker_sort") != value:
            document["lora_picker_sort"] = value
            _write(state, document)


# Downloads Auto-Prepare is a global opt-in for the selected DT+ Cloud account.
# It authorizes uploads of newly converted downloads; it never changes backend or account.
def load_downloads_auto_prepare(state: Path) -> bool:
    """Return the persisted Auto-prepare preference; missing is disabled."""
    return _read(state).get("downloads_auto_prepare") is True


def save_downloads_auto_prepare(state: Path, enabled: bool) -> None:
    """Save a boolean preference without clobbering other application settings."""
    if type(enabled) is not bool:
        raise SettingsError("Auto-prepare must be enabled or disabled.")
    with _SETTINGS_LOCK:
        document = _read(state)
        if document.get("downloads_auto_prepare") is enabled:
            return
        document["downloads_auto_prepare"] = enabled
        _write(state, document)


# Civitai Browse inputs are lightweight user preferences, not a search result cache.
# Preserve them across restarts, but let the user explicitly submit a search.
def _browse_preferences(raw: object) -> dict:
    """Read known, bounded Browse Civitai fields without trusting stale/invalid saved values."""
    if not isinstance(raw, dict):
        return {}
    values = {}
    query = raw.get("query")
    if isinstance(query, str) and len(query) <= 100 and "\x00" not in query:
        values["query"] = query
    sort = raw.get("sort")
    if sort in (
        "Most Downloaded",
        "Highest Rated",
        "Newest",
        "Most Liked",
        "Most Discussed",
        "Most Collected",
        "Most Images",
    ):
        values["sort"] = sort
    period = raw.get("period")
    if period in ("AllTime", "Year", "Month", "Week", "Day"):
        values["period"] = period
    families = raw.get("families")
    if (
        isinstance(families, list)
        and len(families) <= 512
        and all(isinstance(key, str) and 0 < len(key) <= 208 and not any(ord(c) < 32 for c in key) for key in families)
    ):
        values["families"] = list(dict.fromkeys(families))
    mode = raw.get("family_mode")
    # Legacy empty selection meant all *supported* families, never unrestricted discovery.
    if mode not in ("supported", "all", "selected"):
        mode = "selected" if values.get("families") else "supported"
    values["family_mode"] = "supported" if mode == "selected" and not values.get("families") else mode
    tags = raw.get("tags")
    if (
        isinstance(tags, list)
        and len(tags) <= 8
        and all(isinstance(tag, str) and 0 < len(tag.strip()) <= 200 and "\x00" not in tag for tag in tags)
    ):
        unique: dict[str, str] = {}
        for tag in tags:
            clean = tag.strip()
            unique.setdefault(clean.casefold(), clean)
        values["tags"] = list(unique.values())
    for key in ("keyword_tag_mode", "tag_match_mode"):
        if raw.get(key) in ("and", "or"):
            values[key] = raw[key]
    return values


def load_civitai_browse_preferences(state: Path) -> dict:
    """Return saved Browse inputs and AND/OR filter modes, if present."""
    return _browse_preferences(_read(state).get("civitai_browse"))


def save_civitai_browse_preferences(state: Path, values: dict) -> None:
    """Persist Browse inputs atomically while preserving unrelated application settings."""
    cleaned = _browse_preferences(values)
    with _SETTINGS_LOCK:
        document = _read(state)
        if document.get("civitai_browse") == cleaned:
            return
        document["civitai_browse"] = cleaned
        _write(state, document)


# Workflow concurrency defaults (#286), used when a workflow file or node does not set its own.
WORKFLOW_DEFAULT_KEYS = {"cloud": "workflow_cloud", "local": "workflow_local", "segmentation": "workflow_segmentation"}
WORKFLOW_DEFAULTS = {"cloud": 10, "local": 2, "segmentation": 2}


def load_workflow_defaults(state: Path) -> dict[str, int]:
    """The workflow concurrency defaults (DT+, local, local segmentation nodes); a missing value is the built-in one."""
    document = _read(state)
    return {
        name: validate_concurrency(
            document.get(key, WORKFLOW_DEFAULTS[name]),
            MAX_CLOUD_CONCURRENCY if name == "cloud" else MAX_LOCAL_CONCURRENCY,
        )
        for name, key in WORKFLOW_DEFAULT_KEYS.items()
    }


def load_dtplus_concurrency(state: Path) -> int:
    """The DT+ concurrency default (Connection page): the bound of workflow runs and of DT+ queues (#492).

    Read each time a queue is started. An older ``cloud_concurrency`` key in the file is never read.
    """
    return validate_concurrency(_read(state).get(WORKFLOW_DEFAULT_KEYS["cloud"], WORKFLOW_DEFAULTS["cloud"]))


def save_workflow_defaults(state: Path, values: dict[str, int]) -> Path:
    with _SETTINGS_LOCK:
        document = _read(state)
        for name, key in WORKFLOW_DEFAULT_KEYS.items():
            if name in values:
                document[key] = validate_concurrency(
                    values[name], MAX_CLOUD_CONCURRENCY if name == "cloud" else MAX_LOCAL_CONCURRENCY
                )
        return _write(state, document)


# Local video encoding (#550): how many FFmpeg encoders may run at once and how many codec threads each one uses.
# 0 means Unlimited encoders (up to the 10 local encoding workers) and Auto threads (chosen from the CPU count).
MAX_VIDEO_ENCODERS = 10  # independent local codec resource policy
MAX_VIDEO_THREADS = 16
VIDEO_ENCODING_KEYS = ("video_max_encoders", "video_encoder_threads")


def _bounded_int(value: object, maximum: int) -> int:
    return value if type(value) is int and 0 <= value <= maximum else 0


def load_video_encoding(state: Path) -> tuple[int, int]:
    """The saved ``(max encoders, threads per encoder)``; a missing or invalid value is 0 (Unlimited / Auto)."""
    document = _read(state)
    return (
        _bounded_int(document.get(VIDEO_ENCODING_KEYS[0]), MAX_VIDEO_ENCODERS),
        _bounded_int(document.get(VIDEO_ENCODING_KEYS[1]), MAX_VIDEO_THREADS),
    )


def save_video_encoding(state: Path, encoders: int, threads: int) -> None:
    """Save both video encoding preferences without touching other settings."""
    if (
        type(encoders) is not int
        or not 0 <= encoders <= MAX_VIDEO_ENCODERS
        or type(threads) is not int
        or not 0 <= threads <= MAX_VIDEO_THREADS
    ):
        raise SettingsError("Video encoding settings are out of range.")
    with _SETTINGS_LOCK:
        document = _read(state)
        values = dict(zip(VIDEO_ENCODING_KEYS, (encoders, threads), strict=True))
        if all(document.get(key) == value for key, value in values.items()):
            return
        document.update(values)
        _write(state, document)


# Small, durable Logs view preferences.  The reader remains independent of these choices.
# Text can contain user-entered search terms: never include preferences in diagnostic events.
LOG_STRING_LIMITS = {
    "search": 512,
    "component": 200,
    "event": 200,
    "min_level": 16,
    "from_ts": 64,
    "to_ts": 64,
    "field": 128,
    "operator": 16,
    "value": 512,
}
LOG_BOOL_KEYS = ("follow", "compact", "advanced")


def _logs_preferences(document: dict) -> dict:
    """Return only bounded, supported preference fields; ignore corrupt individual values."""
    raw = document.get("logs_preferences")
    if not isinstance(raw, dict):
        return {}
    result = {
        key: value
        for key, limit in LOG_STRING_LIMITS.items()
        if isinstance((value := raw.get(key)), str) and len(value) <= limit and "\x00" not in value
    }
    result.update({key: raw[key] for key in LOG_BOOL_KEYS if type(raw.get(key)) is bool})
    if type(raw.get("sort")) is int and 0 <= raw["sort"] <= 9:
        result["sort"] = raw["sort"]
    return result


def load_logs_preferences(state: Path) -> dict:
    """Restore a prior Logs view without reading or querying any diagnostic sessions."""
    return _logs_preferences(_read(state))


def save_logs_preferences(state: Path, preferences: dict) -> bool:
    """Atomically save one validated view state, preserving all other shared settings."""
    values = _logs_preferences({"logs_preferences": preferences})
    with _SETTINGS_LOCK:
        document = _read(state)
        if document.get("logs_preferences") == values:
            return False
        document["logs_preferences"] = values
        _write(state, document)
    return True


# Remembered file and folder dialog locations (#312): ``dialog_paths[runtime][key] = {"path", "title"}``. Windows and WSL
# can share one state directory, so each runtime keeps its own spelling and a path is never translated between them.
MAX_DIALOG_PATH = 4096
MAX_DIALOG_KEY = 128
MAX_DIALOG_ENTRIES = 128
MAX_DIALOG_TITLE = 200
MAX_DIALOG_RUNTIMES = 8


def _dialog_entries(document: dict, runtime: str) -> dict[str, dict]:
    """This runtime's valid entries in recency order (oldest first); anything malformed is dropped, not fatal."""
    runtimes = document.get("dialog_paths")
    entries = runtimes.get(runtime) if isinstance(runtimes, dict) else None
    if not isinstance(entries, dict):
        return {}
    valid = {}
    for key, entry in entries.items():
        path = entry.get("path") if isinstance(entry, dict) else None
        title = entry.get("title", "") if isinstance(entry, dict) else ""
        if (
            isinstance(key, str)
            and 0 < len(key) <= MAX_DIALOG_KEY
            and isinstance(path, str)
            and 0 < len(path) <= MAX_DIALOG_PATH
            and "\x00" not in path
            and isinstance(title, str)
        ):
            valid[key] = {"path": path, "title": title[:MAX_DIALOG_TITLE]}
    return valid


def load_dialog_paths(state: Path, *, runtime: str | None = None) -> dict[str, dict]:
    """Remembered dialog folders of this runtime as ``{key: {"path", "title"}}`` (oldest first)."""
    return _dialog_entries(_read(state), runtime or environment_key())


def save_dialog_path(state: Path, key: str, path: str, title: str = "", *, runtime: str | None = None) -> bool:
    """Remember ``path`` for ``key``; returns False when the value was already stored. Other keys are preserved."""
    runtime = runtime or environment_key()
    if not 0 < len(key) <= MAX_DIALOG_KEY or not 0 < len(path) <= MAX_DIALOG_PATH or "\x00" in path:
        raise SettingsError("Dialog folder cannot be remembered.")
    with _SETTINGS_LOCK:
        document = _read(state)  # refuse to overwrite an unreadable or newer file
        entries = _dialog_entries(document, runtime)
        entry = {"path": path, "title": title[:MAX_DIALOG_TITLE]}
        if list(entries)[-1:] == [key] and entries[key] == entry:
            return False
        entries.pop(key, None)
        entries[key] = entry  # most recently used last
        while len(entries) > MAX_DIALOG_ENTRIES:
            entries.pop(next(iter(entries)))
        _store_dialog_entries(state, document, runtime, entries)
    return True


def forget_dialog_paths(state: Path, keys: list[str] | None = None, *, runtime: str | None = None) -> None:
    """Forget the given keys of this runtime, or every remembered folder of it when ``keys`` is None."""
    runtime = runtime or environment_key()
    with _SETTINGS_LOCK:
        document = _read(state)
        entries = _dialog_entries(document, runtime)
        for key in list(entries) if keys is None else keys:
            entries.pop(key, None)
        _store_dialog_entries(state, document, runtime, entries)


def _store_dialog_entries(state: Path, document: dict, runtime: str, entries: dict[str, dict]) -> None:
    runtimes = document.get("dialog_paths")
    runtimes = dict(runtimes) if isinstance(runtimes, dict) else {}
    if entries:
        runtimes[runtime] = entries
    else:
        runtimes.pop(runtime, None)
    if len(runtimes) > MAX_DIALOG_RUNTIMES:
        raise SettingsError("Too many runtimes share remembered folders.")
    if runtimes:
        document["dialog_paths"] = runtimes
    else:
        document.pop("dialog_paths", None)
    _write(state, document)


# Use LoRA trigger prefixes (#373): one application default plus an independent saved choice per execution path.
# A path without its own saved choice follows the default; changing the default never rewrites a saved choice.
TRIGGER_PATHS = ("generate", "queues", "workflows", "scripts")


def _trigger_document(document: dict) -> tuple[bool, dict[str, bool]]:
    stored = document.get("lora_trigger_prefixes")
    if not isinstance(stored, dict):
        return False, {}
    default = stored.get("default") is True
    paths = stored.get("paths")
    chosen = (
        {name: value for name, value in paths.items() if name in TRIGGER_PATHS and type(value) is bool}
        if isinstance(paths, dict)
        else {}
    )
    return default, chosen


def load_trigger_prefixes(state: Path) -> dict[str, bool]:
    """The effective trigger-prefix switches: ``default`` plus each execution path (its own choice, else the default)."""
    default, chosen = _trigger_document(_read(state))
    return {"default": default, **{name: chosen.get(name, default) for name in TRIGGER_PATHS}}


def load_trigger_choices(state: Path) -> tuple[bool, frozenset[str]]:
    """The saved application default and the paths that hold a choice of their own."""
    default, chosen = _trigger_document(_read(state))
    return default, frozenset(chosen)


def save_trigger_prefix(state: Path, name: str, value: bool) -> Path:
    """Save the application default (``default``) or one execution path's own choice, leaving the others untouched."""
    if name not in ("default", *TRIGGER_PATHS) or type(value) is not bool:
        raise SettingsError("Unknown LoRA trigger prefix setting.")
    with _SETTINGS_LOCK:
        document = _read(state)  # refuse to overwrite an unreadable or newer file
        default, chosen = _trigger_document(document)
        if name == "default":
            default = value
        else:
            chosen[name] = value
        document["lora_trigger_prefixes"] = {"default": default, "paths": chosen}
        return _write(state, document)


def trigger_prefix_enabled(state: Path, path: str) -> bool:
    """Whether one execution path inserts trigger prefixes; an unreadable settings file means no insertion."""
    try:
        return load_trigger_prefixes(state)[path]
    except (SettingsError, KeyError):
        return False
