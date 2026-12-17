"""Live Civitai gallery listing and in-memory thumbnails (#466, epic #327).

Qt-free and blocking: call from a worker thread. Design: ``devdocs/plans/2026-11-15-civitai-downloads-design.md``.

- The listing is ``GET /api/v1/models`` with ``types=LORA``; converter support, unrestricted browsing and explicit
  provider-family selections are separate filters. Paging uses the cursor, and NSFW is always requested.
- A card keeps only bounded fields the API returned. Thumbnails live in a small in-memory LRU and are never written to
  disk; only ``https`` addresses on ``civitai.com`` and its subdomains are fetched, without credentials.
"""

from __future__ import annotations

import re
import threading
from collections import Counter, OrderedDict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from urllib.parse import quote, urljoin, urlsplit

import httpx

from dtflow.core.lora_metadata import (
    capture_provider_details,
    capture_provider_example,
    capture_provider_examples,
    capture_provider_statistics,
    civitai_model_page_url,
    matching_provider_example_key,
    provider,
)
from dtflow.services import civitai
from dtflow.services.lora_convert.registry import (
    MAX_PROVIDER_LABEL,
    family_for_label,
    provider_browse_group,
    provider_families,
    provider_family_key,
    provider_labels,
    supported_families,
)

ALL_FAMILIES = "__all__"
UNSUPPORTED_CONVERSION_TEXT = "CKPT conversion unsupported"

PAGE_SIZE = 100  # owner-selected cursor batch size; the view appends results as you scroll
SORTS = (
    "Most Downloaded",
    "Highest Rated",
    "Newest",
    "Most Liked",
    "Most Discussed",
    "Most Collected",
    "Most Images",
)  # Seven supported sort choices; Oldest is deliberately excluded (#479).
PERIODS = ("AllTime", "Year", "Month", "Week", "Day")  # the values the API documents for ``period``
MAX_QUERY = 100
MAX_TAG_LENGTH = 200
MAX_TAGS = 8  # Bound the number of independent Civitai tag listing cursors (#479).
THUMB_WIDTH = 320
MAX_EXAMPLE_THUMBNAILS = 64  # Same per-version limit as generation example retention.
MAX_THUMB_BYTES = 1024 * 1024
MAX_THUMB_ENTRIES = 300
MAX_THUMB_TOTAL = 48 * 1024 * 1024
THUMB_HOPS = 3
WITHHELD_MIN_CARDS = 12  # a page this large with only the lowest cover level suggests withheld mature content

# Civitai's ``nsfwLevel`` is a bit flag; the lowest value is general-audience content.
NSFW_LABELS = {2: "Soft", 4: "Mature", 8: "X", 16: "XXX"}

_WIDTH = re.compile(r"/(?:width=\d+|original=true)(?=/)")
_THUMBS = threading.Semaphore(4)


@dataclass(frozen=True, slots=True)
class VersionOption:
    """One downloadable version of a card's model."""

    version: civitai.CivitaiVersion
    family: str  # mapped display group, or the unchanged provider label without converter support
    converter_supported: bool = True

    @property
    def support_text(self) -> str:
        return "DTFlow conversion supported" if self.converter_supported else UNSUPPORTED_CONVERSION_TEXT

    @property
    def key(self) -> tuple[int, int | None]:
        """Exact Civitai version/file identity."""
        return (self.version.version_id, self.version.file.id)

    @property
    def label(self) -> str:
        size = self.version.file.size_bytes
        text = f"{size / 1024**2:.0f} MB" if size else ""
        return " · ".join(
            part
            for part in (
                self.version.version_name or "Version",
                self.version.base_model or "Unknown base",
                self.family,
                self.support_text,
                f"ID {self.version.version_id}",
                self.version.file.name,
                text,
            )
            if part
        )


@dataclass(frozen=True, slots=True)
class GalleryCard:
    """One LoRA model with family/support metadata and explicitly downloadable version/file choices."""

    model_id: int
    version_id: int
    name: str
    version_name: str
    creator: str | None
    downloads: int | None
    thumbs_up: int | None
    thumbs_down: int | None
    size_bytes: int | None
    base_model: str | None
    family: str  # family of the representative version
    families: tuple[str, ...]  # display groups/provider labels across retained versions, in first-seen order
    nsfw_level: int  # the cover image's level (1 = general audience)
    availability: str | None
    trained_words: tuple[str, ...]
    tags: tuple[str, ...]
    published: str | None  # the date part of ``publishedAt``
    cover_url: str | None
    version: civitai.CivitaiVersion | None  # None: not downloadable here, see ``problem``
    problem: str | None = None
    options: tuple[VersionOption, ...] = ()
    family_badges: tuple[tuple[str, bool], ...] = ()  # (display label, converter support), independent of card colour
    base_model_labels: tuple[str, ...] = ()  # Exact observed provider labels, including versions without files.
    family_versions: tuple[tuple[str, int], ...] = ()  # Includes versions that cannot be downloaded in DTFlow.
    inspection_only: tuple[dict, ...] = ()  # Bounded listing projections for versions with no download option.
    # Session-only (version ID, example key, public thumbnail URL); never part of retained provenance.
    example_thumbnails: tuple[tuple[int, str, str], ...] = field(default=(), repr=False)

    def family_page(self, label: str) -> tuple[str | None, bool]:
        """Prefer a unique downloadable version, otherwise use the known family versions."""
        versions = {option.version.version_id for option in self.options if option.family == label}
        if not versions:
            versions = {version for family, version in self.family_versions if family == label}
        version = next(iter(versions)) if len(versions) == 1 else None
        return civitai_model_page_url(self.model_id, version, nsfw=bool(self.nsfw_label)), version is not None

    @property
    def key(self) -> tuple[int, int | None]:
        """The downloads list key of this card's file: (version id, file id)."""
        return (self.version_id, self.version.file.id if self.version else None)

    @property
    def downloadable(self) -> bool:
        return bool(self.options)

    @property
    def nsfw_label(self) -> str | None:
        """A badge text when the cover is above the lowest level, else None."""
        if self.nsfw_level <= 1:
            return None
        top = max((flag for flag in NSFW_LABELS if self.nsfw_level & flag), default=0)
        return NSFW_LABELS.get(top, "Mature")

    def tooltip(self) -> str:
        lines = [f"{self.name} · {self.version_name}" if self.version_name else self.name]
        if self.creator:
            lines.append(f"by {self.creator}")
        if self.trained_words:
            lines.append("Trigger words: " + ", ".join(self.trained_words[:8]))
        if self.tags:
            lines.append("Tags: " + ", ".join(self.tags))
        if self.thumbs_up is not None or self.thumbs_down is not None:
            lines.append(f"👍 {self.thumbs_up or 0}   👎 {self.thumbs_down or 0}")
        if self.published:
            lines.append(f"Published {self.published}")
        if self.options:
            lines.append(f"{len(self.options)} version/file choices: Download lets you choose.")
        for label, supported in self.family_badges:
            status = "DTFlow conversion supported" if supported else UNSUPPORTED_CONVERSION_TEXT
            lines.append(f"{label}: {status}")
        if self.problem:
            lines.append(self.problem)
        return "\n".join(lines)


def merge_cards(existing: GalleryCard, incoming: GalleryCard) -> GalleryCard:
    """Keep one model card while retaining all version/file choices seen in later API pages."""
    if existing.model_id != incoming.model_id:
        raise ValueError("Cannot merge different Civitai models.")

    options = {option.key: option for option in existing.options}
    for option in incoming.options:
        options.setdefault(option.key, option)

    thumbnails: dict[int, dict[str, str]] = {}
    for version_id, key, url in (*existing.example_thumbnails, *incoming.example_thumbnails):
        version_thumbnails = thumbnails.setdefault(version_id, {})
        if len(version_thumbnails) < MAX_EXAMPLE_THUMBNAILS:
            version_thumbnails.setdefault(key, url)

    # Keep the displayed representative stable unless the first response had no usable file.
    primary, secondary = (existing, incoming) if existing.options or not incoming.options else (incoming, existing)
    cover = primary if primary.cover_url else secondary
    return replace(
        primary,
        options=tuple(options.values()),
        example_thumbnails=tuple(
            (version_id, key, url)
            for version_id, version_thumbnails in thumbnails.items()
            for key, url in version_thumbnails.items()
        ),
        inspection_only=tuple(
            observation
            for observation in {
                entry["version_id"]: entry for entry in (*existing.inspection_only, *incoming.inspection_only)
            }.values()
            if observation["version_id"] not in {option.version.version_id for option in options.values()}
        ),
        families=tuple(dict.fromkeys((*existing.families, *incoming.families))),
        family_badges=tuple(dict.fromkeys((*existing.family_badges, *incoming.family_badges))),
        family_versions=tuple(dict.fromkeys((*existing.family_versions, *incoming.family_versions))),
        base_model_labels=tuple(dict.fromkeys((*existing.base_model_labels, *incoming.base_model_labels))),
        tags=tuple(dict.fromkeys((*existing.tags, *incoming.tags)))[:24],
        trained_words=tuple(dict.fromkeys((*existing.trained_words, *incoming.trained_words)))[:16],
        cover_url=cover.cover_url,
        nsfw_level=cover.nsfw_level,
        creator=primary.creator or secondary.creator,
        published=primary.published or secondary.published,
        availability=primary.availability or secondary.availability,
        downloads=primary.downloads if primary.downloads is not None else secondary.downloads,
        thumbs_up=primary.thumbs_up if primary.thumbs_up is not None else secondary.thumbs_up,
        thumbs_down=primary.thumbs_down if primary.thumbs_down is not None else secondary.thumbs_down,
        problem=None if options else primary.problem or secondary.problem,
    )


@dataclass(frozen=True, slots=True)
class GalleryPage:
    cards: tuple[GalleryCard, ...]
    next_cursor: str | None
    skipped: int  # non-LoRA/malformed results or cards outside the explicit family filter
    withheld_note: bool  # mature content looks withheld for this region


def family_choices(labels: tuple[str, ...] = ()) -> tuple[tuple[str, str], ...]:
    """Supported groups first, then explicit browse-only groups and exact unfamiliar labels."""
    return tuple((choice.key, choice.label) for choice in provider_families("civitai", labels))


def filter_labels(family: str | tuple[str, ...] | None) -> tuple[str, ...]:
    if family == ALL_FAMILIES:
        return ()
    selected = (family,) if isinstance(family, str) else family or ()
    if not selected:
        return provider_labels("civitai")
    known = {spec.key: spec for spec in supported_families()}
    labels: list[str] = []
    for key in selected:
        if key in known:
            labels.extend(known[key].aliases.get("civitai", ()))
        elif (group := provider_browse_group("civitai", key)) is not None and key == group.key:
            labels.extend(group.labels)
        elif key.startswith("civitai:"):
            label = key.removeprefix("civitai:")
            if not 0 < len(label) <= MAX_PROVIDER_LABEL or any(ord(char) < 32 for char in label):
                raise ValueError("Invalid Civitai family filter.")
            normalized = provider_family_key("civitai", label)
            if normalized in known:
                labels.extend(known[normalized].aliases.get("civitai", ()))
            elif (group := provider_browse_group("civitai", label)) is not None:
                labels.extend(group.labels)
            else:
                labels.append(label)
        else:
            raise ValueError("Unknown Civitai family filter.")
    return tuple(dict.fromkeys(labels))


def listing_query(
    query: str,
    sort: str,
    cursor: str | None,
    limit: int = PAGE_SIZE,
    *,
    family: str | tuple[str, ...] | None = None,
    period: str | None = None,
    tag: str | None = None,
) -> str:
    """Request LoRAs with optional exact, OR-combined family labels; All has no baseModels restriction."""
    labels = filter_labels(family)
    sort = sort if sort in SORTS else SORTS[0]
    parts = [("types", "LORA"), ("nsfw", "true"), ("limit", str(max(1, min(limit, 100))))]
    parts.append(("sort", sort))
    if period in PERIODS and period != PERIODS[0]:
        parts.append(("period", period))
    parts.extend(("baseModels", label) for label in labels)
    text = " ".join((query or "").split())[:MAX_QUERY]
    if text:
        parts.append(("query", text))
    if tag:
        parts.append(("tag", tag[:MAX_TAG_LENGTH]))
    if cursor:
        parts.append(("cursor", cursor))
    return "&".join(f"{key}={quote(value, safe='')}" for key, value in parts)


def thumbnail_url(url: str | None) -> str | None:
    """The cover's ``width=320`` rendition of an ``image.civitai.com`` address, or None for anything else."""
    if not isinstance(url, str) or not url:
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or not _civitai_host(parts.hostname) or parts.username or parts.password:
        return None
    resized = _WIDTH.sub(f"/width={THUMB_WIDTH}", url, count=1)
    return resized


def _civitai_host(host: str | None) -> bool:
    return bool(host) and (host == civitai.HOST or host.endswith("." + civitai.HOST))


def _cover(version: dict) -> tuple[str | None, int]:
    """First still image (a video cover falls back to the next still image): its address and level."""
    image = civitai.first_still_image(version)
    level = image.get("nsfwLevel")
    return thumbnail_url(image.get("url")), level if type(level) is int and level > 0 else 1


def _example_thumbnails(version: dict, observations: dict) -> tuple[tuple[int, str, str], ...]:
    """Collect only public still thumbnails, using the same keys as retained generation examples."""
    images = version.get("images")
    if not isinstance(images, list):
        return ()
    result: dict[str, str] = {}
    for raw in images[:MAX_EXAMPLE_THUMBNAILS]:
        if not isinstance(raw, dict) or raw.get("type") != "image":
            continue
        address = raw.get("url")
        if not isinstance(address, str) or len(address) > 2048:
            continue
        try:
            url = thumbnail_url(urlsplit(address)._replace(query="", fragment="").geturl())
        except ValueError:
            continue
        if not url:
            continue
        captured = capture_provider_example(raw) or capture_provider_example(
            {"id": raw.get("id"), "type": "image", "url": address}
        )
        if captured is None:
            continue
        key, item = captured
        key = matching_provider_example_key(key, item, observations) or key
        result.setdefault(key, url)
    return tuple((version["id"], key, url) for key, url in result.items())


def _stat(stats, key: str) -> int | None:
    value = stats.get(key) if isinstance(stats, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def fetch_detail_examples(model_id: int, version_id: int) -> tuple[dict, dict[str, str]]:
    """Best-effort public metadata for the active Details version; never called by browsing."""
    try:
        detail = civitai.fetch_exact_version_metadata(model_id, version_id)
    except civitai.CivitaiError:
        return {}, {}
    examples = capture_provider_examples(detail)
    media = {key: url for _, key, url in _example_thumbnails(detail, examples)}
    return examples, media


def match_detail_examples(examples: dict, media: dict[str, str], listing_media: dict[str, str]) -> dict:
    """Fill listed images by ID or identical public rendition, never by order or filename alone."""
    by_url: dict[str, list[str]] = {}
    for key, url in media.items():
        by_url.setdefault(url, []).append(key)
    listing_counts = Counter(listing_media.values())
    matched = {}
    for key, url in listing_media.items():
        if key in examples:
            matched[key] = examples[key]
            continue
        candidates = by_url.get(url, ())
        if listing_counts[url] == 1 and len(candidates) == 1:
            other = candidates[0]
            if other in examples and not (key.startswith("id:") and other.startswith("id:")):
                matched[key] = examples[other]
    return matched


def _resolve(model: dict, version: dict, model_id: int, version_id: int) -> civitai.CivitaiVersion:
    primary = [
        f.get("id")
        for f in version.get("files") or []
        if isinstance(f, dict) and f.get("primary") is True and str(f.get("name", "")).lower().endswith(".safetensors")
    ]
    return civitai.normalise(model, version, model_id, version_id, primary[0] if len(primary) == 1 else None)


def _inspection_observation(model: dict, version: dict) -> dict:
    """Preserve already-listed metadata even when no file can be downloaded."""
    creator = model.get("creator")
    observation = provider(
        {
            "provider": "civitai",
            "model_id": model["id"],
            "version_id": version["id"],
            "model_name": model.get("name"),
            "version_name": version.get("name"),
            "creator": creator.get("username") if isinstance(creator, dict) else None,
            "model_description": model.get("description"),
            "version_description": version.get("description"),
            "base_model_label": version.get("baseModel"),
            "tags": model.get("tags"),
            "trigger_words": version.get("trainedWords"),
            "availability": version.get("availability"),
            "license": civitai._permissions(model),
            "details": capture_provider_details(model, version, {}),
        }
    )
    observation["statistics"] = capture_provider_statistics(model, version, datetime.now(timezone.utc).isoformat())
    observation["examples"] = capture_provider_examples(version)
    return observation


def _card(model: dict, family: str | tuple[str, ...] | None = None) -> GalleryCard | None:
    """Keep unsupported versions in All or browse-only selections; supported-only retains its original projection."""
    versions = [v for v in model.get("modelVersions") or [] if isinstance(v, dict)]
    model_id = model.get("id")
    if not versions or not isinstance(model_id, int) or model.get("type") != civitai.LORA_TYPE:
        return None
    shown: tuple[dict, int] | None = None
    options: list[VersionOption] = []
    inspection_only: list[dict] = []
    example_thumbnails: list[tuple[int, str, str]] = []
    families: list[str] = []
    badges: list[tuple[str, bool]] = []
    family_versions: list[tuple[str, int]] = []
    family_keys: set[str] = set()
    raw_labels: list[str] = []
    selected = {family} if isinstance(family, str) else set(family or ())
    include_unsupported = family == ALL_FAMILIES or any(
        key.startswith(("civitai:", "civitai-group:")) for key in selected
    )
    selected = {
        provider_family_key("civitai", key.removeprefix("civitai:")) if key.startswith("civitai:") else key
        for key in selected
    }
    problem: str | None = None
    for candidate in versions:
        candidate_id = candidate.get("id")
        candidate_spec = family_for_label("civitai", candidate.get("baseModel"))
        if not isinstance(candidate_id, int):
            continue
        if candidate_spec is None and not include_unsupported:
            continue
        raw_label = civitai._text(candidate.get("baseModel"), MAX_PROVIDER_LABEL)
        family_keys.add(provider_family_key("civitai", raw_label))
        if raw_label and raw_label not in raw_labels:
            raw_labels.append(raw_label)
        group = provider_browse_group("civitai", raw_label)
        label = (
            candidate_spec.label + (" (experimental)" if candidate_spec.experimental else "")
            if candidate_spec
            else group.label
            if group
            else raw_label or "Unknown base"
        )
        badge = (label, candidate_spec is not None)
        family_versions.append((label, candidate_id))
        if badge not in badges:
            badges.append(badge)
        if label not in families:
            families.append(label)
        if shown is None:
            shown = (candidate, candidate_id)
        safetensors = [
            f
            for f in (candidate.get("files") or [])
            if isinstance(f, dict)
            and isinstance(f.get("id"), int)
            and str(f.get("name", "")).lower().endswith(".safetensors")
        ]
        if not safetensors:
            problem = problem or "No downloadable .safetensors file is listed."
        previous_count = len(options)
        for file in safetensors:
            try:
                resolved = civitai.normalise(model, candidate, model_id, candidate_id, file["id"])
                options.append(VersionOption(resolved, label, candidate_spec is not None))
            except civitai.CivitaiError as exc:
                problem = problem or str(exc)
        if len(options) == previous_count:
            observation = _inspection_observation(model, candidate)
            if "model_id" in observation and "version_id" in observation:
                inspection_only.append(observation)
            examples = observation.get("examples", {})
        else:
            examples = options[previous_count].version.descriptive.get("examples", {})
        example_thumbnails.extend(_example_thumbnails(candidate, examples))
    if not selected:
        selected = {spec.key for spec in supported_families()}
    if shown is None or (family != ALL_FAMILIES and selected.isdisjoint(family_keys)):
        return None
    version, version_id = shown
    if options:
        version_id = options[0].version.version_id
        version = next(v for v in versions if v.get("id") == version_id)
        problem = None
    resolved = options[0].version if options else None
    cover, level = _cover(version)
    stats = version.get("stats")
    creator = model.get("creator")
    published = version.get("publishedAt")
    size = resolved.file.size_bytes if resolved else None
    words = version.get("trainedWords")
    tags = model.get("tags")
    return GalleryCard(
        model_id=model_id,
        version_id=version_id,
        name=civitai._text(model.get("name")) or f"Model {model_id}",
        version_name=civitai._text(version.get("name")) or "",
        creator=civitai._text(creator.get("username"), 80) if isinstance(creator, dict) else None,
        downloads=_stat(stats, "downloadCount"),
        thumbs_up=_stat(stats, "thumbsUpCount"),
        thumbs_down=_stat(stats, "thumbsDownCount"),
        size_bytes=size,
        base_model=civitai._text(version.get("baseModel"), MAX_PROVIDER_LABEL),
        family=options[0].family if options else badges[0][0],
        families=tuple(families),
        nsfw_level=level,
        availability=civitai._text(version.get("availability"), 40),
        trained_words=tuple(w[:60] for w in (words if isinstance(words, list) else []) if isinstance(w, str) and w)[
            :16
        ],
        tags=tuple(t[:MAX_TAG_LENGTH] for t in (tags if isinstance(tags, list) else []) if isinstance(t, str))[:24],
        published=published[:10] if isinstance(published, str) else None,
        cover_url=cover,
        version=resolved,
        problem=problem,
        options=tuple(options),
        family_badges=tuple(badges),
        family_versions=tuple(dict.fromkeys(family_versions)),
        base_model_labels=tuple(raw_labels),
        inspection_only=tuple(inspection_only),
        example_thumbnails=tuple(example_thumbnails),
    )


def list_page(
    client: httpx.Client,
    query: str = "",
    sort: str = SORTS[0],
    cursor: str | None = None,
    limit: int = PAGE_SIZE,
    *,
    family: str | tuple[str, ...] | None = None,
    period: str | None = None,
    tag: str | None = None,
    selected_tags: tuple[str, ...] = (),
    tag_match_mode: str = "or",
) -> GalleryPage:
    """One page of the gallery, with optional local AND/OR checks for selected tags."""
    body = civitai.get_listing(client, listing_query(query, sort, cursor, limit, family=family, period=period, tag=tag))
    items = [item for item in body.get("items") or [] if isinstance(item, dict)]
    total = len(items)
    if selected_tags:
        selected = {value.casefold() for value in selected_tags}
        items = [
            item
            for item in items
            if isinstance(item.get("tags"), list)
            and (
                selected.issubset({name.casefold() for name in item["tags"] if isinstance(name, str)})
                if tag_match_mode == "and"
                else any(isinstance(name, str) and name.casefold() in selected for name in item["tags"])
            )
        ]
    cards = tuple(card for card in (_card(item, family) for item in items) if card is not None)
    meta = body.get("metadata")
    nxt = meta.get("nextCursor") if isinstance(meta, dict) else None
    # Mature content is requested on every call; Civitai ignores that in some regions. There is no flag for it, so a
    # full page whose covers are all the lowest level is reported as a likely withholding, never as a certainty.
    withheld = len(cards) >= WITHHELD_MIN_CARDS and all(card.nsfw_level <= 1 for card in cards)
    return GalleryPage(cards, nxt if isinstance(nxt, str) and nxt else None, total - len(cards), withheld)


@dataclass(slots=True)
class _ListingStream:
    """One Civitai search source with its own opaque cursor and loop protection."""

    query: str
    tag: str | None
    check_tags: bool = True
    cursor: str | None = None
    seen: set[str] = field(default_factory=set)
    finished: bool = False


class GallerySearch:
    """Bounded keyword/tag discovery: at most one 100-model API page per fetch.

    Civitai has no documented multi-tag operator. OR uses a stream per selected tag; AND
    anchors to one tag and checks the others locally. Keywords use Civitai's query
    parameter only; selected tag pills use the tag parameter. Independent cursors
    mean merged sort is approximate.
    """

    def __init__(
        self,
        query: str,
        tags: tuple[str, ...],
        sort: str,
        family: str | tuple[str, ...],
        period: str | None,
        *,
        keyword_tag_mode: str = "and",
        tag_match_mode: str = "or",
    ):
        self.sort, self.family, self.period = sort, family, period
        self.keyword_tag_mode = keyword_tag_mode if keyword_tag_mode in ("and", "or") else "and"
        self.tag_match_mode = tag_match_mode if tag_match_mode in ("and", "or") else "or"
        keyword = " ".join(query.split())[:MAX_QUERY]
        unique: dict[str, str] = {}
        for value in tags:
            tag = value.strip()[:MAX_TAG_LENGTH]
            if tag:
                unique.setdefault(tag.casefold(), tag)
        self.tags = tuple(unique.values())[:MAX_TAGS]
        anchors = self.tags[:1] if self.tag_match_mode == "and" else self.tags
        if keyword and self.tags:
            if self.keyword_tag_mode == "and":
                # One query+tag stream per selected tag (one total when a single tag is selected).
                self._streams = [_ListingStream(keyword, tag) for tag in anchors]
            else:
                # Keyword sources are unrestricted; the tag-group sources are checked locally.
                self._streams = [_ListingStream(keyword, None, False)]
                self._streams.extend(_ListingStream("", tag) for tag in anchors)
        elif keyword:
            self._streams = [_ListingStream(keyword, None)]
        else:
            self._streams = [_ListingStream("", tag) for tag in anchors]
        self._index = 0
        self._page = 0

    @property
    def source_count(self) -> int:
        return len(self._streams)

    @property
    def active(self) -> bool:
        return any(not stream.finished for stream in self._streams)

    @property
    def initial_pending(self) -> bool:
        """Fetch each stream's first page once; subsequent pages require a user action."""
        return self.active and self._page < len(self._streams)

    def next_page(self, client: httpx.Client) -> GalleryPage:
        """Advance one stream by at most one API request; preserve its cursor on failure."""
        if not self.active:
            return GalleryPage((), None, 0, False)
        for offset in range(len(self._streams)):
            index = (self._index + offset) % len(self._streams)
            source = self._streams[index]
            if not source.finished:
                break
        page = list_page(
            client,
            source.query,
            self.sort,
            source.cursor,
            family=self.family,
            period=self.period,
            tag=source.tag,
            selected_tags=self.tags if source.check_tags else (),
            tag_match_mode=self.tag_match_mode,
        )
        self._index = (index + 1) % len(self._streams)
        if source.cursor is not None:
            source.seen.add(source.cursor)
        cursor = page.next_cursor
        source.finished = not cursor or cursor == source.cursor or cursor in source.seen
        source.cursor = None if source.finished else cursor
        self._page += 1
        # The UI's existing numeric seen-cursor guard works with these monotonic page tokens.
        return GalleryPage(page.cards, str(self._page) if self.active else None, page.skipped, page.withheld_note)


# ------------------------------------------------------------------------------------------------------ thumbnails


class ThumbnailCache:
    """Bounded in-memory LRU of encoded cover bytes. Nothing is written to disk."""

    def __init__(self, entries: int = MAX_THUMB_ENTRIES, total: int = MAX_THUMB_TOTAL):
        self._entries, self._total = entries, total
        self._data: OrderedDict[str, bytes] = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()

    def get(self, url: str) -> bytes | None:
        with self._lock:
            data = self._data.get(url)
            if data is not None:
                self._data.move_to_end(url)
            return data

    def put(self, url: str, data: bytes) -> None:
        with self._lock:
            old = self._data.pop(url, None)
            if old is not None:
                self._size -= len(old)
            self._data[url] = data
            self._size += len(data)
            while self._data and (len(self._data) > self._entries or self._size > self._total):
                _key, dropped = self._data.popitem(last=False)
                self._size -= len(dropped)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._size = 0


def fetch_thumbnail(client: httpx.Client, url: str, cache: ThumbnailCache) -> bytes | None:
    """The cover's bytes from the cache or from Civitai (blocking); None when it cannot be had. No credentials are
    sent, redirects stay on civitai.com hosts over https, and the body is bounded."""
    cached = cache.get(url)
    if cached is not None:
        return cached
    with _THUMBS:
        current = url
        for _ in range(THUMB_HOPS + 1):
            parts = urlsplit(current)
            if parts.scheme != "https" or not _civitai_host(parts.hostname) or parts.username or parts.password:
                return None
            try:
                with client.stream("GET", current) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            return None
                        current = urljoin(current, location)
                        continue
                    kind = response.headers.get("content-type", "")
                    if response.status_code != 200 or not kind.startswith("image/"):
                        return None
                    raw = b""
                    for chunk in response.iter_bytes():
                        raw += chunk
                        if len(raw) > MAX_THUMB_BYTES:
                            return None
            except httpx.HTTPError:
                return None
            cache.put(url, raw)
            return raw
    return None
