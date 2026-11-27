#!/usr/bin/env python3
"""Album Cover Fetcher — find and save album artwork on Linux, Windows, and macOS.

Folders are scanned recursively. Audio tags supply artist and album; when they are
unavailable, folder names are used as a fallback. The downloaded image is saved
inside each album folder as "<Album Title>.jpg" (or its native image extension if
Pillow is not installed). Supports both a desktop GUI and a headless CLI mode.
"""
from __future__ import annotations

import argparse
import ctypes
import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

try:
    from mutagen import File as MutagenFile
except ImportError:  # Handled gracefully in CLI and GUI startup checks.
    MutagenFile = None

try:
    from send2trash import send2trash
except ImportError:
    send2trash = None

try:
    from PIL import Image
except ImportError:
    Image = None

APP_NAME = "Album Cover Fetcher"
APP_VERSION = "1.1.0"
USER_AGENT = f"AlbumCoverFetcher/{APP_VERSION} (https://github.com/Lindomsd/album-cover-fetcher)"

AUDIO_EXTENSIONS = {
    ".mp3", ".flac", ".m4a", ".mp4", ".ogg", ".opus", ".aac", ".wma", ".wav", ".aiff", ".aif",
}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
COVER_OUTPUT_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")

WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
SKIP_DIR_NAMES = {
    "$recycle.bin", "system volume information", "@eadir", "__macosx", ".git", "node_modules",
}
DISC_FOLDER_RE = re.compile(r"^(?:cd|disc|disk)\s*0*\d+(?:\s*[-_:].*)?$", re.IGNORECASE)
EDITION_NOISE_RE = re.compile(
    r"\s*[\(\[](?:deluxe|expanded|special|collector'?s?|anniversary|remaster(?:ed)?|"
    r"bonus(?:\s+track)?s?|explicit|clean|standard|platinum|super\s+deluxe|mono|stereo|"
    r"\d{4}\s+remaster).*?[\)\]]\s*$",
    re.IGNORECASE,
)

MAX_IMAGE_BYTES = 25 * 1024 * 1024
TRANSIENT_HTTP_CODES = {429, 500, 502, 503, 504}
MB_MIN_INTERVAL_SECONDS = 1.05

_mb_rate_lock = threading.Lock()
_mb_last_request_time = 0.0


@dataclass(frozen=True)
class AlbumFolder:
    folder: Path
    artist: str
    album: str


@dataclass(frozen=True)
class ProcessSummary:
    total: int
    saved: int
    skipped: int
    missing: int
    cancelled: bool


def clean_text(value: object) -> str:
    """Extract and normalise a textual tag value from mutagen's varied shapes."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    if hasattr(value, "text"):
        inner = getattr(value, "text")
        if isinstance(inner, (list, tuple)):
            value = inner[0] if inner else ""
        else:
            value = inner
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return str(value or "").strip()


def safe_filename(title: str) -> str:
    """Sanitise an album title into a filename safe on both Windows and Linux."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title or "").strip().rstrip(" .")
    cleaned = cleaned[:180].rstrip(" .")
    if not cleaned:
        return "Album Cover"
    stem = cleaned.split(".", 1)[0].upper()
    if cleaned.upper() in WINDOWS_RESERVED_NAMES or stem in WINDOWS_RESERVED_NAMES:
        cleaned = f"{cleaned}_"
    return cleaned


def detect_image_format(data: bytes) -> Optional[str]:
    """Identify common image formats from magic bytes."""
    if len(data) < 4:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:2] == b"BM":
        return "bmp"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    return None


def prepare_cover_bytes(data: bytes) -> tuple[bytes, str]:
    """Convert non-JPEG cover artwork to JPEG when Pillow is available."""
    fmt = detect_image_format(data)
    if fmt is None:
        raise ValueError("Downloaded data is not a recognised image format")
    if fmt == "jpg":
        return data, ".jpg"
    if Image is not None:
        try:
            with Image.open(io.BytesIO(data)) as img:
                if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
                    rgba = img.convert("RGBA")
                    background = Image.new("RGB", rgba.size, (255, 255, 255))
                    background.paste(rgba, mask=rgba.split()[3])
                    rgb = background
                elif img.mode != "RGB":
                    rgb = img.convert("RGB")
                else:
                    rgb = img
                out = io.BytesIO()
                rgb.save(out, format="JPEG", quality=92, optimize=True)
                return out.getvalue(), ".jpg"
        except Exception:
            pass
    return data, f".{fmt}"


def _sleep_with_cancel(seconds: float, cancel_event: Optional[threading.Event]) -> bool:
    """Sleep up to ``seconds``, returning True if cancelled."""
    if seconds <= 0:
        return bool(cancel_event and cancel_event.is_set())
    if cancel_event is not None:
        return cancel_event.wait(seconds)
    time.sleep(seconds)
    return False


def _wait_musicbrainz_rate_limit(cancel_event: Optional[threading.Event]) -> bool:
    """Ensure MusicBrainz API requests stay under ~1 req/s across threads."""
    global _mb_last_request_time
    with _mb_rate_lock:
        now = time.monotonic()
        wait_for = MB_MIN_INTERVAL_SECONDS - (now - _mb_last_request_time)
        if wait_for > 0:
            if _sleep_with_cancel(wait_for, cancel_event):
                return True
        _mb_last_request_time = time.monotonic()
    return bool(cancel_event and cancel_event.is_set())


def _urlopen_with_retry(
    request: urllib.request.Request,
    timeout: int,
    max_bytes: Optional[int] = None,
    cancel_event: Optional[threading.Event] = None,
) -> tuple[bytes, str]:
    """Perform an HTTP GET with bounded retries on transient 429/5xx failures."""
    last_exc: Optional[Exception] = None
    for attempt in range(3):
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Cancelled")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                content_type = (response.headers.get("Content-Type") or "").lower()
                if max_bytes is not None:
                    data = response.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        raise ValueError("Image exceeds maximum allowed size")
                else:
                    data = response.read()
                return data, content_type
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in TRANSIENT_HTTP_CODES or attempt == 2:
                raise
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            delay = min(5.0, float(retry_after)) if retry_after and retry_after.isdigit() else 1.2 * (attempt + 1)
            if _sleep_with_cancel(delay, cancel_event):
                raise InterruptedError("Cancelled") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_exc = exc
            if attempt == 2:
                raise
            if _sleep_with_cancel(0.8 * (attempt + 1), cancel_event):
                raise InterruptedError("Cancelled") from exc
    if last_exc:
        raise last_exc
    raise RuntimeError("Unexpected HTTP retry failure")


def request_json(url: str, cancel_event: Optional[threading.Event] = None) -> object:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    data, _ = _urlopen_with_retry(request, timeout=18, cancel_event=cancel_event)
    return json.loads(data.decode("utf-8"))


def request_bytes(url: str, cancel_event: Optional[threading.Event] = None) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "image/jpeg,image/png,image/webp,image/*;q=0.8"},
    )
    data, content_type = _urlopen_with_retry(
        request,
        timeout=30,
        max_bytes=MAX_IMAGE_BYTES,
        cancel_event=cancel_event,
    )
    if not data:
        raise ValueError("The source returned an empty response")
    fmt = detect_image_format(data)
    if fmt is None:
        raise ValueError("The source did not return a valid image")
    if content_type and not (
        content_type.startswith("image/") or content_type.startswith("application/octet-stream")
    ):
        raise ValueError(f"Unexpected content type: {content_type}")
    return data


def first_tag(audio: object, keys: tuple[str, ...]) -> str:
    tags = getattr(audio, "tags", None)
    if not tags:
        return ""
    for key in keys:
        try:
            value = tags.get(key)
        except Exception:
            continue
        text = clean_text(value)
        if text:
            return text
    return ""


def read_album_tags(audio_path: Path) -> tuple[str, str]:
    """Read (artist, album) from audio tags, supporting both easy and raw tag frames."""
    if MutagenFile is None:
        raise RuntimeError("Mutagen is not installed. Run: pip install -r requirements.txt")

    artist = album = ""
    try:
        audio = MutagenFile(audio_path, easy=True)
    except Exception:
        audio = None

    if audio is not None:
        artist = first_tag(audio, ("albumartist", "album artist", "artist", "performer"))
        album = first_tag(audio, ("album",))

    if not artist or not album:
        try:
            raw_audio = MutagenFile(audio_path, easy=False)
        except Exception:
            raw_audio = None
        if raw_audio is not None:
            if not artist:
                artist = first_tag(
                    raw_audio,
                    ("TPE2", "TPE1", "aART", "\xa9ART", "Author", "WM/AlbumArtist", "ALBUMARTIST", "ARTIST"),
                )
            if not album:
                album = first_tag(
                    raw_audio,
                    ("TALB", "\xa9alb", "WM/AlbumTitle", "ALBUM"),
                )
    return artist, album


def infer_artist_album_from_folder(folder: Path) -> tuple[str, str]:
    """Infer (artist, album) from a folder name (handling disc subfolders and 'Artist - Album')."""
    base_name = folder.name
    if DISC_FOLDER_RE.match(base_name) and folder.parent != folder and folder.parent.name:
        base_name = folder.parent.name
    if " - " in base_name:
        left, right = base_name.split(" - ", 1)
        if left.strip() and right.strip():
            return left.strip(), right.strip()
    return "", base_name.strip() or "Album Cover"


def find_existing_cover(folder: Path, album_title: str) -> Optional[Path]:
    """Find an existing cover matching ``safe_filename(album_title)`` case-insensitively."""
    stem_lower = safe_filename(album_title).lower()
    try:
        entries = list(folder.iterdir())
    except OSError:
        return None
    for ext in COVER_OUTPUT_EXTENSIONS:
        for entry in entries:
            if entry.is_file() and entry.suffix.lower() == ext and entry.stem.lower() == stem_lower:
                return entry
    return None


def move_other_images_to_trash(folder: Path, keep: set[Path]) -> tuple[int, list[str]]:
    """Move other images in one album folder to the OS Recycle Bin/Trash.

    This is recoverable and never scans child folders or deletes audio files.
    """
    if send2trash is None:
        return 0, ["Image cleanup is unavailable: install Send2Trash from requirements.txt first."]
    kept = {os.path.normcase(str(path.resolve())) for path in keep}
    moved = 0
    warnings: list[str] = []
    try:
        entries = list(folder.iterdir())
    except OSError as exc:
        return 0, [f"Could not list {folder.name} for image cleanup: {exc}"]

    for path in entries:
        if not path.is_file() or path.suffix.lower() not in IMAGE_EXTENSIONS:
            continue
        if os.path.normcase(str(path.resolve())) in kept:
            continue
        try:
            send2trash(str(path))
            moved += 1
        except PermissionError:
            warnings.append(f"Permission denied — kept {path.name}")
        except (OSError, RuntimeError) as exc:
            warnings.append(f"Could not move {path.name} to Recycle Bin / Trash: {exc}")
        except Exception as exc:
            warnings.append(f"Could not move {path.name} to Recycle Bin / Trash: {exc}")
    return moved, warnings


def scan_album_folders(
    root: Path,
    log: Callable[[str], None],
    cancel_event: Optional[threading.Event] = None,
) -> list[AlbumFolder]:
    """Scan ``root`` (including ``root`` itself) for folders containing audio files."""
    albums: list[AlbumFolder] = []
    discovered_dirs: list[Path] = []
    mutagen_missing_logged = False

    def _on_walk_error(exc: OSError) -> None:
        log(f"Skipped unreadable folder ({exc.filename or 'unknown'}): {exc.strerror or exc}")

    for dirpath, dirnames, _filenames in os.walk(root, onerror=_on_walk_error):
        if cancel_event and cancel_event.is_set():
            return []
        dirnames[:] = sorted(
            d for d in dirnames
            if d.lower() not in SKIP_DIR_NAMES and not d.lower().startswith(".trash-")
        )
        discovered_dirs.append(Path(dirpath))

    discovered_dirs.sort(key=lambda p: str(p).lower())

    for folder in discovered_dirs:
        if cancel_event and cancel_event.is_set():
            return []
        try:
            audio_files = [
                p for p in folder.iterdir()
                if p.is_file()
                and not p.name.startswith("._")
                and p.suffix.lower() in AUDIO_EXTENSIONS
            ]
        except OSError as exc:
            log(f"Could not read folder {folder.name}: {exc}")
            continue
        if not audio_files:
            continue

        artist = album = ""
        for audio_path in audio_files[:5]:  # A few tracks are ample for imperfect collections.
            try:
                candidate_artist, candidate_album = read_album_tags(audio_path)
            except RuntimeError as exc:
                if not mutagen_missing_logged:
                    log(str(exc))
                    mutagen_missing_logged = True
                break
            except Exception as exc:
                log(f"Could not read tags in {audio_path.name}: {exc}")
                continue
            artist = artist or candidate_artist
            album = album or candidate_album
            if artist and album:
                break

        inferred_artist, inferred_album = infer_artist_album_from_folder(folder)
        if not album:
            album = inferred_album
        if not artist:
            artist = inferred_artist
        albums.append(AlbumFolder(folder, artist, album))
    return albums


def _album_search_variants(album: str) -> list[str]:
    """Generate clean search variants (exact first, then edition suffixes stripped)."""
    variants = [album.strip()]
    stripped = EDITION_NOISE_RE.sub("", album).strip()
    if stripped and stripped.lower() != variants[0].lower():
        variants.append(stripped)
    return [v for v in variants if v]


def _normalize_match_text(text: str) -> str:
    return re.sub(r"\W+", "", text or "").lower()


def find_cover_art_archive(
    artist: str,
    album: str,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[bytes]:
    """Search MusicBrainz, then retrieve its official Cover Art Archive front image."""
    for album_variant in _album_search_variants(album):
        if _wait_musicbrainz_rate_limit(cancel_event):
            return None
        query_parts = [f'release:"{album_variant.replace(chr(34), "")}"']
        if artist:
            query_parts.append(f'artist:"{artist.replace(chr(34), "")}"')
        query = " AND ".join(query_parts)
        url = "https://musicbrainz.org/ws/2/release/?" + urllib.parse.urlencode(
            {"query": query, "fmt": "json", "limit": 5}
        )
        data = request_json(url, cancel_event=cancel_event)
        releases = data.get("releases", []) if isinstance(data, dict) else []
        for release in releases:
            if cancel_event and cancel_event.is_set():
                return None
            release_id = release.get("id")
            if not release_id:
                continue
            try:
                art = request_json(f"https://coverartarchive.org/release/{release_id}", cancel_event=cancel_event)
            except InterruptedError:
                return None
            except Exception:
                continue

            images = art.get("images", []) if isinstance(art, dict) else []
            front_images = [img for img in images if img.get("front")] or images[:1]
            for image in front_images:
                thumbs = image.get("thumbnails") if isinstance(image.get("thumbnails"), dict) else {}
                candidates = [
                    image.get("image"),
                    thumbs.get("1200"),
                    thumbs.get("large"),
                    thumbs.get("500"),
                ]
                for img_url in candidates:
                    if not img_url:
                        continue
                    try:
                        return request_bytes(img_url, cancel_event=cancel_event)
                    except InterruptedError:
                        return None
                    except Exception:
                        continue
    return None


def find_apple_music_artwork(
    artist: str,
    album: str,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[bytes]:
    """Fallback search on Apple's iTunes catalogue; scores artist/album matches."""
    wanted_album = _normalize_match_text(album)
    wanted_stripped = _normalize_match_text(EDITION_NOISE_RE.sub("", album))
    wanted_artist = _normalize_match_text(artist)

    for album_variant in _album_search_variants(album):
        term = " ".join(part for part in (artist, album_variant) if part).strip()
        if not term:
            continue
        url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(
            {"term": term, "entity": "album", "limit": 12}
        )
        data = request_json(url, cancel_event=cancel_event)
        results = data.get("results", []) if isinstance(data, dict) else []

        scored: list[tuple[int, str]] = []
        for result in results:
            artwork_url = result.get("artworkUrl100")
            if not artwork_url:
                continue
            collection = _normalize_match_text(str(result.get("collectionName", "")))
            result_artist = _normalize_match_text(str(result.get("artistName", "")))

            album_score = 0
            if wanted_album and collection == wanted_album:
                album_score = 4
            elif wanted_stripped and collection == wanted_stripped:
                album_score = 3
            elif wanted_album and (wanted_album in collection or collection in wanted_album):
                album_score = 2
            elif wanted_stripped and (wanted_stripped in collection or collection in wanted_stripped):
                album_score = 1
            if album_score == 0 and wanted_album:
                continue

            artist_score = 0
            if wanted_artist:
                if result_artist == wanted_artist:
                    artist_score = 4
                elif wanted_artist in result_artist or result_artist in wanted_artist:
                    artist_score = 2
                elif album_score < 4:
                    # Reject weak album substring matches from unrelated artists.
                    continue

            scored.append((album_score * 10 + artist_score, artwork_url))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        for _score, artwork_url in scored:
            for size in ("1200x1200bb", "600x600bb", ""):
                candidate_url = re.sub(r"/\d+x\d+bb", f"/{size}", artwork_url) if size else artwork_url
                try:
                    return request_bytes(candidate_url, cancel_event=cancel_event)
                except InterruptedError:
                    return None
                except Exception:
                    continue
    return None


def find_google_images_artwork(
    artist: str,
    album: str,
    api_key: str,
    search_engine_id: str,
    cancel_event: Optional[threading.Event] = None,
) -> Optional[bytes]:
    """Use the official Google Programmable Search API as the final fallback."""
    if not api_key or not search_engine_id:
        return None
    search_terms = f'"{artist}" "{album}" album cover' if artist else f'"{album}" album cover'
    url = "https://www.googleapis.com/customsearch/v1?" + urllib.parse.urlencode(
        {
            "key": api_key,
            "cx": search_engine_id,
            "q": search_terms,
            "searchType": "image",
            "imgSize": "large",
            "num": 5,
            "safe": "active",
        }
    )
    data = request_json(url, cancel_event=cancel_event)
    items = data.get("items", []) if isinstance(data, dict) else []
    for item in items:
        link = item.get("link")
        if not link:
            continue
        try:
            return request_bytes(link, cancel_event=cancel_event)
        except InterruptedError:
            return None
        except Exception:
            continue
    return None


def fetch_cover(
    artist: str,
    album: str,
    google_api_key: str = "",
    google_search_engine_id: str = "",
    cancel_event: Optional[threading.Event] = None,
) -> tuple[Optional[bytes], str]:
    """Query configured artwork sources in priority order."""
    sources: list[tuple[str, Callable[[], Optional[bytes]]]] = [
        ("Cover Art Archive / MusicBrainz", lambda: find_cover_art_archive(artist, album, cancel_event)),
        ("Apple Music / iTunes", lambda: find_apple_music_artwork(artist, album, cancel_event)),
    ]
    if google_api_key and google_search_engine_id:
        sources.append(
            (
                "Google Images (Programmable Search)",
                lambda: find_google_images_artwork(
                    artist, album, google_api_key, google_search_engine_id, cancel_event
                ),
            )
        )

    for source_name, fetcher in sources:
        if cancel_event and cancel_event.is_set():
            return None, "Cancelled"
        try:
            cover = fetcher()
            if cover:
                return cover, source_name
        except InterruptedError:
            return None, "Cancelled"
        except Exception:
            continue
    return None, "No matching artwork found"


def process_library(
    root: Path,
    overwrite: bool = False,
    trash_images: bool = False,
    dry_run: bool = False,
    google_api_key: str = "",
    google_search_engine_id: str = "",
    cancel_event: Optional[threading.Event] = None,
    on_status: Optional[Callable[[str], None]] = None,
    on_log: Optional[Callable[[str, str], None]] = None,
    on_maximum: Optional[Callable[[int], None]] = None,
    on_progress: Optional[Callable[[int], None]] = None,
    on_counts: Optional[Callable[[int, int, int], None]] = None,
) -> ProcessSummary:
    """Scan ``root`` and fetch/save covers for each album folder."""
    def emit_status(msg: str) -> None:
        if on_status:
            on_status(msg)

    def emit_log(level: str, msg: str) -> None:
        if on_log:
            on_log(level, msg)

    emit_status("Scanning album folders…")
    albums = scan_album_folders(root, lambda m: emit_log("warn", m), cancel_event=cancel_event)
    if on_maximum:
        on_maximum(len(albums))

    if cancel_event and cancel_event.is_set():
        return ProcessSummary(len(albums), 0, 0, 0, cancelled=True)

    if not albums:
        return ProcessSummary(0, 0, 0, 0, cancelled=False)

    saved = skipped = missing = 0
    if on_counts:
        on_counts(saved, skipped, missing)

    for number, item in enumerate(albums, start=1):
        if cancel_event and cancel_event.is_set():
            return ProcessSummary(len(albums), saved, skipped, missing, cancelled=True)

        label = f"{item.artist or 'Unknown artist'} — {item.album}"
        emit_status(f"{number}/{len(albums)}: {label}")

        existing = find_existing_cover(item.folder, item.album)
        if existing is not None and not overwrite:
            skipped += 1
            emit_log("skip", f"Skipped existing cover: {existing.name} ({item.folder.name})")
        else:
            raw_image, source = fetch_cover(
                item.artist,
                item.album,
                google_api_key,
                google_search_engine_id,
                cancel_event=cancel_event,
            )
            if cancel_event and cancel_event.is_set():
                return ProcessSummary(len(albums), saved, skipped, missing, cancelled=True)

            if raw_image:
                try:
                    image_bytes, extension = prepare_cover_bytes(raw_image)
                except ValueError as exc:
                    missing += 1
                    emit_log("warn", f"Invalid artwork ignored for {label}: {exc}")
                    if on_counts:
                        on_counts(saved, skipped, missing)
                    if on_progress:
                        on_progress(number)
                    continue

                target = item.folder / f"{safe_filename(item.album)}{extension}"
                if dry_run:
                    saved += 1
                    emit_log("saved", f"[Dry run] Would save: {target.name}  [{source}]")
                else:
                    try:
                        # Write the new cover first so existing artwork stays intact on write errors.
                        target.write_bytes(image_bytes)
                    except PermissionError:
                        missing += 1
                        emit_log(
                            "error",
                            f"Permission denied — could not save {target.name}. Allow this app access to the music folder, then try again.",
                        )
                        if on_counts:
                            on_counts(saved, skipped, missing)
                        if on_progress:
                            on_progress(number)
                        continue
                    except OSError as exc:
                        missing += 1
                        emit_log("error", f"Could not save {target.name}: {exc}")
                        if on_counts:
                            on_counts(saved, skipped, missing)
                        if on_progress:
                            on_progress(number)
                        continue

                    saved += 1
                    emit_log("saved", f"Saved: {target.name}  [{source}]")
                    if trash_images:
                        moved, warnings = move_other_images_to_trash(item.folder, {target})
                        if moved:
                            emit_log("info", f"Moved {moved} other image(s) to Recycle Bin / Trash: {item.folder.name}")
                        for warning in warnings:
                            emit_log("warn", warning)
            else:
                missing += 1
                emit_log("warn", f"No cover found: {label}")

        if on_counts:
            on_counts(saved, skipped, missing)
        if on_progress:
            on_progress(number)

    return ProcessSummary(len(albums), saved, skipped, missing, cancelled=False)


def open_folder_in_file_manager(folder: Path) -> None:
    """Open a folder in the OS default file browser (Windows, macOS, Ubuntu/Linux)."""
    if sys.platform == "win32":
        os.startfile(str(folder))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


def _enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()  # type: ignore[attr-defined]
        except Exception:
            pass


def _launch_gui() -> int:
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except ImportError:
        print("Error: Tkinter is not installed for this Python interpreter.", file=sys.stderr)
        if sys.platform.startswith("linux"):
            print("On Ubuntu/Debian, install it with:\n  sudo apt update && sudo apt install -y python3-tk", file=sys.stderr)
        elif sys.platform == "win32":
            print("Re-run the Python installer from python.org and ensure 'tcl/tk and IDLE' is checked.", file=sys.stderr)
        print("\nTip: You can still run in terminal/CLI mode right now:\n  python3 app.py --cli /path/to/music", file=sys.stderr)
        return 1

    _enable_windows_dpi_awareness()

    class AlbumCoverApp(tk.Tk):
        def __init__(self) -> None:
            super().__init__()
            self.title(f"{APP_NAME} v{APP_VERSION}")
            self.minsize(780, 660)
            self._configure_theme()

            self.folder_var = tk.StringVar()
            self.overwrite_var = tk.BooleanVar(value=False)
            self.trash_images_var = tk.BooleanVar(value=False)
            self.dry_run_var = tk.BooleanVar(value=False)
            self.google_key_var = tk.StringVar()
            self.google_cx_var = tk.StringVar()
            self.status_var = tk.StringVar(value="Choose the top-level folder containing your albums.")
            self.counts_var = tk.StringVar(value="Saved: 0   Skipped: 0   Not found: 0")

            self.events: queue.Queue[tuple[str, object]] = queue.Queue()
            self.cancel_event = threading.Event()
            self.worker_thread: Optional[threading.Thread] = None

            self._build_ui()
            self.protocol("WM_DELETE_WINDOW", self._on_close)
            self.after(100, self._consume_events)

        def _configure_theme(self) -> None:
            style = ttk.Style(self)
            available = set(style.theme_names())
            if sys.platform == "win32":
                for theme in ("vista", "winnative", "clam"):
                    if theme in available:
                        style.theme_use(theme)
                        break
            elif "clam" in available:
                style.theme_use("clam")

        def _build_ui(self) -> None:
            shell = ttk.Frame(self, padding=18)
            shell.pack(fill="both", expand=True)

            ttk.Label(shell, text=APP_NAME, font=("TkDefaultFont", 18, "bold")).pack(anchor="w")
            ttk.Label(
                shell,
                text="Find trusted artwork for every album folder in your music library.",
            ).pack(anchor="w", pady=(2, 14))

            folder_row = ttk.Frame(shell)
            folder_row.pack(fill="x")
            ttk.Entry(folder_row, textvariable=self.folder_var).pack(side="left", fill="x", expand=True)
            ttk.Button(folder_row, text="Choose music folder…", command=self.choose_folder).pack(side="left", padx=(8, 0))
            ttk.Button(folder_row, text="Open", command=self.open_selected_folder).pack(side="left", padx=(6, 0))

            ttk.Checkbutton(
                shell,
                text="Refresh covers already in album folders",
                variable=self.overwrite_var,
            ).pack(anchor="w", pady=(10, 2))
            ttk.Checkbutton(
                shell,
                text="After saving a cover, move other images in that album folder to Recycle Bin / Trash",
                variable=self.trash_images_var,
            ).pack(anchor="w", pady=2)
            ttk.Checkbutton(
                shell,
                text="Dry run (preview matches without saving or moving any files)",
                variable=self.dry_run_var,
            ).pack(anchor="w", pady=(2, 10))

            google_box = ttk.LabelFrame(shell, text="Optional final fallback — Google Images", padding=10)
            google_box.pack(fill="x", pady=(0, 10))
            ttk.Label(
                google_box,
                text="Uses Google's official Programmable Search API only after the music sources fail. These details stay only in this session.",
            ).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 6))
            ttk.Label(google_box, text="API key").grid(row=1, column=0, sticky="w")
            ttk.Entry(google_box, textvariable=self.google_key_var, show="•", width=28).grid(
                row=1, column=1, sticky="ew", padx=(6, 14)
            )
            ttk.Label(google_box, text="Search engine ID").grid(row=1, column=2, sticky="w")
            ttk.Entry(google_box, textvariable=self.google_cx_var, width=28).grid(
                row=1, column=3, sticky="ew", padx=(6, 0)
            )
            google_box.columnconfigure(1, weight=1)
            google_box.columnconfigure(3, weight=1)

            action_row = ttk.Frame(shell)
            action_row.pack(fill="x")
            self.start_button = ttk.Button(action_row, text="Find and save album covers", command=self.start)
            self.start_button.pack(side="left")
            self.stop_button = ttk.Button(action_row, text="Stop", command=self.stop, state="disabled")
            self.stop_button.pack(side="left", padx=(8, 0))
            self.progress = ttk.Progressbar(action_row, mode="determinate")
            self.progress.pack(side="left", fill="x", expand=True, padx=(12, 0))

            status_row = ttk.Frame(shell)
            status_row.pack(fill="x", pady=(10, 4))
            ttk.Label(status_row, textvariable=self.status_var).pack(side="left", anchor="w")
            ttk.Label(status_row, textvariable=self.counts_var).pack(side="right", anchor="e")

            log_frame = ttk.Frame(shell)
            log_frame.pack(fill="both", expand=True)
            self.log = tk.Text(log_frame, height=16, state="disabled", wrap="word")
            scrollbar = ttk.Scrollbar(log_frame, orient="vertical", command=self.log.yview)
            self.log.configure(yscrollcommand=scrollbar.set)
            self.log.pack(side="left", fill="both", expand=True)
            scrollbar.pack(side="right", fill="y")

            self.log.tag_configure("saved", foreground="#1b7f3b")
            self.log.tag_configure("skip", foreground="#6b7280")
            self.log.tag_configure("warn", foreground="#b45309")
            self.log.tag_configure("error", foreground="#b91c1c")
            self.log.tag_configure("done", font=("TkDefaultFont", 10, "bold"))

            self.bind("<Control-o>", lambda _e: self.choose_folder())

        def choose_folder(self) -> None:
            initial = self.folder_var.get().strip() or str(Path.home())
            selected = filedialog.askdirectory(title="Choose your music library folder", initialdir=initial)
            if selected:
                self.folder_var.set(selected)

        def open_selected_folder(self) -> None:
            raw = self.folder_var.get().strip()
            if not raw:
                messagebox.showinfo(APP_NAME, "Choose a music folder first.")
                return
            folder = Path(raw).expanduser()
            if not folder.is_dir():
                messagebox.showerror(APP_NAME, "The selected folder does not exist.")
                return
            try:
                open_folder_in_file_manager(folder)
            except Exception as exc:
                messagebox.showerror(APP_NAME, f"Could not open folder: {exc}")

        def append_log(self, text: str, level: str = "info") -> None:
            self.log.configure(state="normal")
            tag = level if level in {"saved", "skip", "warn", "error", "done"} else ""
            if tag:
                self.log.insert("end", text + "\n", (tag,))
            else:
                self.log.insert("end", text + "\n")
            self.log.see("end")
            self.log.configure(state="disabled")

        def start(self) -> None:
            if MutagenFile is None:
                messagebox.showerror(
                    APP_NAME,
                    "Mutagen is not installed.\n\nInstall dependencies first:\n  pip install -r requirements.txt",
                )
                return
            raw = self.folder_var.get().strip()
            root = Path(raw).expanduser() if raw else Path("")
            if not raw or not root.is_dir():
                messagebox.showerror(APP_NAME, "Please choose a valid music folder first.")
                return
            if self.trash_images_var.get() and send2trash is None and not self.dry_run_var.get():
                messagebox.showwarning(
                    APP_NAME,
                    "Send2Trash is not installed, so older images cannot be moved to Recycle Bin / Trash.\n\n"
                    "Install it with: pip install -r requirements.txt",
                )

            self.cancel_event.clear()
            self.start_button.configure(state="disabled")
            self.stop_button.configure(state="normal")
            self.progress.configure(value=0)
            self.counts_var.set("Saved: 0   Skipped: 0   Not found: 0")

            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            self.log.configure(state="disabled")

            self.worker_thread = threading.Thread(
                target=self._worker,
                args=(
                    root,
                    self.overwrite_var.get(),
                    self.trash_images_var.get(),
                    self.dry_run_var.get(),
                    self.google_key_var.get().strip(),
                    self.google_cx_var.get().strip(),
                ),
                daemon=True,
            )
            self.worker_thread.start()

        def stop(self) -> None:
            if self.worker_thread and self.worker_thread.is_alive():
                self.cancel_event.set()
                self.stop_button.configure(state="disabled")
                self.status_var.set("Stopping after current request…")

        def _on_close(self) -> None:
            self.cancel_event.set()
            self.destroy()

        def _worker(
            self,
            root: Path,
            overwrite: bool,
            trash_images: bool,
            dry_run: bool,
            google_api_key: str,
            google_search_engine_id: str,
        ) -> None:
            summary = process_library(
                root=root,
                overwrite=overwrite,
                trash_images=trash_images,
                dry_run=dry_run,
                google_api_key=google_api_key,
                google_search_engine_id=google_search_engine_id,
                cancel_event=self.cancel_event,
                on_status=lambda msg: self.events.put(("status", msg)),
                on_log=lambda level, msg: self.events.put(("log", (level, msg))),
                on_maximum=lambda total: self.events.put(("maximum", total)),
                on_progress=lambda current: self.events.put(("progress", current)),
                on_counts=lambda s, k, m: self.events.put(("counts", (s, k, m))),
            )
            if summary.total == 0 and not summary.cancelled:
                self.events.put(("done", "No folders containing supported audio files were found."))
            elif summary.cancelled:
                self.events.put(
                    (
                        "done",
                        f"Stopped — saved {summary.saved}, skipped {summary.skipped}, not found {summary.missing}.",
                    )
                )
            else:
                prefix = "Dry run finished" if dry_run else "Finished"
                self.events.put(
                    (
                        "done",
                        f"{prefix} — saved {summary.saved}, skipped {summary.skipped}, not found {summary.missing}.",
                    )
                )

        def _consume_events(self) -> None:
            try:
                while True:
                    kind, value = self.events.get_nowait()
                    if kind == "log":
                        level, msg = value  # type: ignore[misc]
                        self.append_log(str(msg), str(level))
                    elif kind == "status":
                        self.status_var.set(str(value))
                    elif kind == "maximum":
                        self.progress.configure(maximum=max(1, int(value)), value=0)
                    elif kind == "progress":
                        self.progress.configure(value=int(value))
                    elif kind == "counts":
                        s, k, m = value  # type: ignore[misc]
                        self.counts_var.set(f"Saved: {s}   Skipped: {k}   Not found: {m}")
                    elif kind == "done":
                        self.status_var.set(str(value))
                        self.start_button.configure(state="normal")
                        self.stop_button.configure(state="disabled")
                        self.append_log(str(value), "done")
            except queue.Empty:
                pass
            self.after(100, self._consume_events)

    AlbumCoverApp().mainloop()
    return 0


def _run_cli(args: argparse.Namespace) -> int:
    if not args.folder:
        print("Error: Please provide a music folder path when using --cli.", file=sys.stderr)
        return 2
    root = Path(args.folder).expanduser()
    if not root.is_dir():
        print(f"Error: Not a valid directory: {root}", file=sys.stderr)
        return 1
    if MutagenFile is None:
        print("Error: mutagen is not installed. Run: pip install -r requirements.txt", file=sys.stderr)
        return 1
    if args.trash_images and send2trash is None and not args.dry_run:
        print("Warning: Send2Trash is not installed; image cleanup will be skipped.", file=sys.stderr)

    cancel_event = threading.Event()
    google_key = args.google_key or os.environ.get("GOOGLE_API_KEY", "")
    google_cx = args.google_cx or os.environ.get("GOOGLE_CSE_ID", "")

    def on_log(level: str, msg: str) -> None:
        stream = sys.stderr if level in ("warn", "error") else sys.stdout
        print(msg, file=stream, flush=True)

    try:
        summary = process_library(
            root=root,
            overwrite=args.overwrite,
            trash_images=args.trash_images,
            dry_run=args.dry_run,
            google_api_key=google_key.strip(),
            google_search_engine_id=google_cx.strip(),
            cancel_event=cancel_event,
            on_status=lambda msg: print(f"-> {msg}", flush=True),
            on_log=on_log,
        )
    except KeyboardInterrupt:
        cancel_event.set()
        print("\nInterrupted.", file=sys.stderr)
        return 130

    if summary.total == 0:
        print("No folders containing supported audio files were found.")
        return 0

    prefix = "Dry run finished" if args.dry_run else "Finished"
    print(f"{prefix} — saved {summary.saved}, skipped {summary.skipped}, not found {summary.missing}.")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="app.py",
        description="Find and save album covers for a music library (GUI by default, or headless CLI).",
    )
    parser.add_argument("folder", nargs="?", help="Top-level music folder (runs CLI mode automatically if provided)")
    parser.add_argument("--cli", action="store_true", help="Run in headless terminal mode instead of launching the GUI")
    parser.add_argument("--overwrite", action="store_true", help="Refresh covers already in album folders")
    parser.add_argument(
        "--trash-images",
        action="store_true",
        help="After saving a cover, move other images in that folder to Recycle Bin / Trash",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview matches without saving or moving any files")
    parser.add_argument("--google-key", default="", help="Optional Google Programmable Search API key")
    parser.add_argument("--google-cx", default="", help="Optional Google Programmable Search Engine ID")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {APP_VERSION}")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.cli or args.folder:
        return _run_cli(args)
    return _launch_gui()


if __name__ == "__main__":
    raise SystemExit(main())
