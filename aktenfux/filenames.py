"""Safe filename and path generation for archived documents."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Collection
from pathlib import Path

# Maximum total length for a suggested filename (without extension).
_MAX_STEM_LENGTH = 120

# Characters that are safe in filenames across all platforms.
# Includes ASCII word characters (\w), spaces, hyphens, dots, and German umlauts.
# If you need to support additional Unicode characters, extend this pattern.
_SAFE_PATTERN = re.compile(r"[^\w\s\-_.äöüÄÖÜß]", re.UNICODE)
_WHITESPACE_PATTERN = re.compile(r"\s+")
_PATH_SEPARATOR_PATTERN = re.compile(r"[\\/]+")
_WINDOWS_RESERVED_NAME = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", re.IGNORECASE)


def sanitize_component(value: str) -> str:
    """Remove unsafe characters and collapse whitespace in a filename component."""
    # Replace unsafe characters with nothing (keep letters, digits, spaces, hyphens,
    # underscores, dots, and German umlauts).
    sanitized = _SAFE_PATTERN.sub("", value)
    # Collapse repeated whitespace to a single space.
    sanitized = _WHITESPACE_PATTERN.sub(" ", sanitized).strip()
    return sanitized


def sanitize_path_component(value: str) -> str:
    """Sanitize a single path component (folder name)."""
    sanitized = sanitize_component(value)
    # Replace spaces with hyphens for folder names.
    return sanitized.replace(" ", "-")


def make_suggested_filename(
    document_date: str | None,
    correspondent: str | None,
    document_type: str,
    topic: str,
    extension: str = ".pdf",
) -> str:
    """Build a safe filename from document metadata.

    Format: YYYY-MM-DD_Sender_DocumentType_Topic.pdf
    """
    date_part = document_date if document_date else "no_date"
    sender_part = sanitize_component(correspondent) if correspondent else "Unknown"
    type_part = sanitize_component(document_type)
    topic_part = sanitize_component(topic)

    # Replace spaces with hyphens in each component.
    sender_part = sender_part.replace(" ", "-")
    type_part = type_part.replace(" ", "-")
    topic_part = topic_part.replace(" ", "-")

    # Remove empty components.
    parts = [p for p in [date_part, sender_part, type_part, topic_part] if p]
    stem = "_".join(parts)

    # Truncate if necessary.
    if len(stem) > _MAX_STEM_LENGTH:
        stem = stem[:_MAX_STEM_LENGTH]

    return stem + extension


def make_suggested_folder(category: str, correspondent: str | None, topic: str) -> str:
    """Build a relative archive folder path from document metadata.

    Example: Insurance/HUK-COBURG/Car
    """
    parts = [sanitize_path_component(category)]
    if correspondent:
        parts.append(sanitize_path_component(correspondent))
    if topic:
        # Use only the first two words of the topic to keep paths short.
        short_topic = " ".join(topic.split()[:2])
        parts.append(sanitize_path_component(short_topic))
    return "/".join(p for p in parts if p)


def _archive_folder_component(value: str) -> str:
    component = sanitize_path_component(unicodedata.normalize("NFC", value))
    if component.endswith(".") or _WINDOWS_RESERVED_NAME.fullmatch(component.split(".", 1)[0]):
        return ""
    return component


def category_to_archive_folder(category: str, *, allowed_categories: Collection[str]) -> str:
    """Return the portable folder uniquely assigned to an allowed category."""
    if category not in allowed_categories:
        raise ValueError("Category is not allowed by the current configuration.")
    folder = _archive_folder_component(category)
    if not folder:
        raise ValueError("Category does not map to a usable archive folder.")
    key = unicodedata.normalize("NFC", folder).casefold()
    if any(
        unicodedata.normalize("NFC", _archive_folder_component(other)).casefold() == key
        for other in allowed_categories if other != category
    ):
        raise ValueError("Multiple configured categories map to the same archive folder.")
    return folder


def category_scoped_archive_folder(
    category: str, suggested_folder: str, *, allowed_categories: Collection[str],
) -> str:
    """Build a category-scoped archive folder from sidecar metadata.

    The top-level component is always derived from *category*.
    Lower-level components are retained from *suggested_folder* through
    sanitization, excluding its untrusted top-level component.
    """
    top_level = category_to_archive_folder(category, allowed_categories=allowed_categories)
    parts = [segment for segment in _PATH_SEPARATOR_PATTERN.split(suggested_folder or "") if segment]
    lower_levels = [_archive_folder_component(part) for part in parts[1:]]
    return "/".join(part for part in [top_level, *lower_levels] if part)


def resolve_collision(target: Path, *, is_occupied: Callable[[Path], bool] = Path.exists) -> Path:
    """If *target* exists, append a counter suffix (_001, _002, …) until unique."""
    if not is_occupied(target):
        return target

    stem = target.stem
    suffix = target.suffix
    parent = target.parent

    for i in range(1, 1000):
        candidate = parent / f"{stem}_{i:03d}{suffix}"
        if not is_occupied(candidate):
            return candidate

    raise RuntimeError(f"Could not find a free filename for {target}")


def normalize_unicode(text: str) -> str:
    """NFC-normalize a Unicode string (safe to call even without umlauts)."""
    return unicodedata.normalize("NFC", text)
