"""
Pure naming/classification helpers for browse-mode captions and paths.

Everything here is a side-effect-free function of the Stash object, shared
by the sync engine and the gallery/image collaborator.
"""
import os
import re
from typing import Any, Dict, List, Optional

from settings import REMOTE_BROWSE_IMAGES, REMOTE_BROWSE_ROOT
from stash_client import file_fingerprint

ALBUM_CHUNK_SIZE = 10

_WS_RE = re.compile(r"\s+")
_NON_WORD_RE = re.compile(r"\W+", re.UNICODE)

IMAGE_EXTENSIONS = {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".webp"}
CAPTION_COMPONENT_LIMIT = 80
CAPTION_FILENAME_LIMIT = 700


def resolve_local_path(path: str) -> str:
    """
    Resolve a Stash-returned file path to a readable local path.

    Stash sometimes stores library paths relative to the filesystem root
    ("data/Porn/...") while the media actually lives at the root ("/data/
    Porn/..."). The exact path wins when it exists; otherwise the root-
    prefixed form is tried, so container/NAS deployments upload the real
    bytes (and archive remote paths mirror /data/...). A path that exists
    in neither form passes through unchanged and fails later with a clear
    "file not found" error.
    """
    if not path:
        return path
    if os.path.exists(path):
        return path
    rooted = path if path.startswith("/") else f"/{path}"
    if os.path.exists(rooted):
        return rooted
    return path


def _caption_text(value: Any, limit: int = CAPTION_COMPONENT_LIMIT) -> str:
    """Make Stash text safe and compact for td's path-derived caption."""
    text = _WS_RE.sub(" ", str(value or "")).strip()
    text = text.replace("/", "∕").replace("\\", "∖")
    return text[:limit].rstrip()


def _hashtag(value: Any) -> str:
    """Build a bare, Telegram-searchable hashtag from a name.

    Bare hashtags make studio, performer, and tag names directly clickable
    and searchable: a prefixed "#studio_X" is a distinct token from "#X" and
    can never be found by searching the name itself, so categories only add
    noise to captions. Names are underscore-joined (Unicode letters
    retained) so multi-word names stay one token. td's own path-derived
    tags are always #td_* and never appear in modern captions, so they
    cannot collide with bare tag names.
    """
    text = _NON_WORD_RE.sub("_", _caption_text(value, 48))
    text = text.strip("_")
    if not text:
        return ""
    return f"#{text}"


def _format_duration(seconds: Any) -> str:
    if seconds is None:
        return ""
    try:
        total = max(int(float(seconds)), 0)
    except (TypeError, ValueError):
        return ""
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:d}:{seconds:02d}"


def _browse_hashtags(obj: Dict[str, Any]) -> List[str]:
    hashtags = []
    studio = (obj.get("studio") or {}).get("name")
    if studio:
        hashtags.append(_hashtag(studio))
    hashtags.extend(
        _hashtag(performer.get("name"))
        for performer in obj.get("performers") or []
        if performer.get("name")
    )
    hashtags.extend(
        _hashtag(tag.get("name"))
        for tag in obj.get("tags") or []
        if tag.get("name")
    )
    return [tag for tag in hashtags if tag]


def _build_entity_details(obj: Dict[str, Any], extras: List[str]) -> List[str]:
    """Details shared by scene, image, and gallery captions: code, date, extras."""
    details = []
    for value in (obj.get("code"), obj.get("date")):
        text = _caption_text(value)
        if text:
            details.append(text)
    details.extend(detail for detail in extras if detail)
    return details


def build_browse_display_name(
    title: str,
    details: List[str],
    hashtags: List[str],
    extension: str,
) -> str:
    """
    Build a td display name that doubles as the human Telegram caption.

    td renders captions from a file's display name and parent path, but its
    cp command deliberately has no arbitrary-caption option. Encoding this
    bounded summary in the display name makes it readable and searchable in
    native Telegram clients without changing original media.
    """
    parts = [title]
    if details:
        parts.append(" · ".join(details))
    if hashtags:
        parts.append(" ".join(hashtags))
    display_name = " | ".join(parts)
    return display_name[:CAPTION_FILENAME_LIMIT - len(extension)].rstrip(" .|") + extension


def build_browse_remote_path(scene: Dict[str, Any], local_path: str, duration: Any, width: Any, height: Any) -> str:
    """Build the browse-only remote path for a scene."""
    scene_id = str(scene.get("id") or "unknown")
    title = _caption_text(scene.get("title") or f"Scene {scene_id}", 240)
    extension = os.path.splitext(os.path.basename(local_path))[1].lower() or ".media"

    details = _build_entity_details(scene, [_format_duration(duration)])
    if width and height:
        details.append(f"{width}x{height}")

    display_name = build_browse_display_name(title, details, _browse_hashtags(scene), extension)
    return f"{REMOTE_BROWSE_ROOT}/{scene_id}/{display_name}"


def build_image_browse_remote_path(image: Dict[str, Any], width: Any, height: Any) -> str:
    """Build the browse-only remote path for a standalone image."""
    image_id = str(image.get("id") or "unknown")
    title = _caption_text(image.get("title") or f"Image {image_id}", 240)
    file_path = _primary_file(image, {}).get("path") or ""
    extension = _browse_extension(file_path, image_id)
    details = _build_entity_details(image, [])
    if width and height:
        details.append(f"{width}x{height}")
    display_name = build_browse_display_name(title, details, _browse_hashtags(image), extension)
    return f"{REMOTE_BROWSE_IMAGES}/{image_id}/{display_name}"


def build_gallery_browse_display_name(gallery: Dict[str, Any], extension: str) -> str:
    """
    Build the display name carrying the gallery caption.

    In an album the single human caption is rendered from the FIRST member's
    display name, so the first member of a gallery album is staged under
    this name (the browse display-name trick applied to galleries).
    """
    gallery_id = str(gallery.get("id") or "unknown")
    title = _caption_text(gallery.get("title") or f"Gallery {gallery_id}", 240)
    image_count = gallery.get("image_count")
    details = _build_entity_details(gallery, [f"{image_count} photos" if image_count else ""])
    return build_browse_display_name(title, details, _browse_hashtags(gallery), extension)


def scene_presentation(local_path: str, upload_mode: str) -> str:
    """Choose the td presentation type for the configured media upload mode."""
    if upload_mode == "archive":
        return "document"
    return "photo" if os.path.splitext(local_path)[1].lower() in IMAGE_EXTENSIONS else "video"


def is_image_file(path: str) -> bool:
    """Whether a file path is an image by extension (Stash images can also be video clips)."""
    return os.path.splitext(path)[1].lower() in IMAGE_EXTENSIONS


def _mirror_remote_path(local_path: str) -> str:
    """Archive-mode remote path mirroring the Stash library path."""
    return local_path if local_path.startswith("/") else f"/{local_path}"


def _primary_file(obj: Dict[str, Any], default: Dict[str, Any]) -> Dict[str, Any]:
    files = obj.get("visual_files") or obj.get("files") or []
    return files[0] if files else default


def _browse_extension(file_path: str, fallback_id: Any) -> str:
    extension = os.path.splitext(os.path.basename(file_path or ""))[1].lower()
    return extension if extension and extension != ".zip" else ".jpg"


def _album_chunks(items: List[Any]) -> List[List[Any]]:
    return [items[i:i + ALBUM_CHUNK_SIZE] for i in range(0, len(items), ALBUM_CHUNK_SIZE)]


def _content_changed(file_dict: Dict[str, Any], row: Optional[Dict[str, Any]]) -> bool:
    """
    Whether a Stash file's content differs from the published ledger row.

    Fingerprints are the reliable signal (md5/oshash/sha256); when either
    side lacks them the size comparison is the fallback. Content-change
    detection must never trigger on metadata-only edits: Stash fingerprints
    only change when the bytes do.
    """
    if not row:
        return False
    fingerprint = file_fingerprint(file_dict)
    stored_fingerprint = row.get("fingerprint") or None
    if fingerprint and stored_fingerprint:
        return fingerprint != stored_fingerprint
    return bool(file_dict.get("size")) and file_dict.get("size") != row.get("size")


def _scene_is_curated(scene: Dict[str, Any]) -> bool:
    """
    Whether a scene qualifies for scene_selection=curated: a human title,
    at least one tag, and a stash-box match (scene_stash_ids).

    These are the library's identified scenes — the ones whose Telegram
    caption and hashtag search add real value. Scenes missing any of the
    three stay un-uploaded under the curated selection.
    """
    if not (scene.get("title") or "").strip():
        return False
    if not any((tag or {}).get("name") for tag in (scene.get("tags") or [])):
        return False
    return any(s.get("stash_id") for s in (scene.get("stash_ids") or []))
