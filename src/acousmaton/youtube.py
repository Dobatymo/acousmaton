"""Only accept YouTube collections. Never pass arbitrary user URLs to yt-dlp."""

import gzip
import json
import logging
import re
import zlib
from dataclasses import dataclass, field, replace
from datetime import datetime
from http.client import HTTPException
from urllib.parse import parse_qs, quote, unquote, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

import yt_dlp
from yt_dlp.utils import float_or_none, traverse_obj

from .diagnostics import debug_enabled, redact

log = logging.getLogger(__name__)
ORIGIN = "https://www.youtube.com"
HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
TABS = {"videos", "shorts", "streams"}
VIDEO_ID = re.compile(r"[\w-]{11}", re.ASCII)


class SourceError(Exception):
    """A collection could not be read from YouTube."""


@dataclass(slots=True)
class VideoMetadata:
    published: int | None = None
    # None means the watch page still needs checking. An empty list is a known result.
    chapters: list[dict] | None = None
    # An empty string records that the creator supplied no description.
    watch_description: str | None = None
    author: str = ""
    checked: int = field(default=0, compare=False)

    @property
    def has_details(self) -> bool:
        return self.chapters is not None and self.watch_description is not None

    @property
    def complete(self) -> bool:
        return self.published is not None and self.has_details

    @classmethod
    def from_episode(cls, ep: dict) -> "VideoMetadata":
        return cls(
            ep["published"] if ep["published_exact"] else None,
            ep["chapters"],
            ep["watch_description"],
            ep["author"],
            ep["metadata_checked"],
        )

    def merged(self, other: "VideoMetadata") -> "VideoMetadata":
        """Keep the first verified date and the most recently checked watch details."""
        latest, older = (other, self) if other.checked >= self.checked else (self, other)
        notes = latest if latest.watch_description is not None else older
        return VideoMetadata(
            self.published if self.published is not None else other.published,
            latest.chapters if latest.chapters is not None else older.chapters,
            notes.watch_description,
            notes.author,
            latest.checked,
        )

    def apply_to(self, ep: dict) -> None:
        if self.published is not None:
            ep.update(published=self.published, published_exact=True)
        ep.update(
            chapters=self.chapters,
            watch_description=self.watch_description,
            author=self.author,
            metadata_checked=self.checked,
        )


@dataclass(frozen=True)
class Episode:
    id: str
    title: str
    description: str
    duration: int
    published: int
    published_exact: bool
    chapters: list[dict] | None = None
    # An empty string records that the creator supplied no description.
    watch_description: str | None = None
    author: str = ""
    # A cache timestamp is not a change to the episode itself.
    metadata_checked: int = field(default=0, compare=False)
    # A pending manual request is ordered against the start of each watch lookup.
    metadata_recheck: int = field(default=0, compare=False)


@dataclass(frozen=True)
class Collection:
    title: str
    author: str
    description: str
    artwork: str
    episodes: list[Episode]
    dates_updated: int


def normalize_url(value: str) -> str:
    invalid = ValueError("Enter a YouTube channel or playlist URL, or a channel @handle.")
    if not isinstance(value, str) or not 0 < len(value) <= 2048:
        raise invalid
    value = value.strip()
    if value.startswith("@"):
        value = f"{ORIGIN}/{value}"
    if "://" not in value:
        value = "https://" + value
    try:
        parsed = urlsplit(value)
    except ValueError:
        raise invalid from None
    host = parsed.netloc.lower()
    if parsed.scheme not in ("https", "http") or host not in HOSTS:
        raise invalid

    path = parsed.path.strip("/")
    if path in {"watch", "playlist"} or host == "youtu.be":
        playlist = parse_qs(parsed.query).get("list", [""])[0]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{2,128}", playlist):
            raise invalid
        return f"{ORIGIN}/playlist?list={playlist}"

    parts = unquote(path).split("/")
    tab = parts.pop() if len(parts) > 1 and parts[-1] in TABS else "videos"
    if len(parts) == 1 and parts[0].startswith("@"):
        prefix, name = "@", parts[0][1:]
    elif len(parts) == 2 and parts[0] in {"channel", "user", "c"}:
        prefix, name = parts[0] + "/", parts[1]
    else:
        raise invalid
    if not re.fullmatch(r"[\w.\-·]{1,128}", name) or name in {".", ".."}:
        raise invalid
    return f"{ORIGIN}/{prefix}{quote(name)}/{tab}"


def is_playlist(url: str) -> bool:
    return url.startswith(f"{ORIGIN}/playlist?")


def _artwork(info: dict) -> str:
    for image in reversed(info.get("thumbnails") or []):
        url = image.get("url", "")
        if url.startswith(
            ("https://yt3.googleusercontent.com/", "https://yt3.ggpht.com/", "https://i.ytimg.com/")
        ):
            return url
    return ""


def _timestamp(value: str | None) -> int | None:
    if not value:
        return None
    try:
        date = datetime.fromisoformat(value)
        if date.tzinfo is not None:
            return int(date.timestamp())
    except (ValueError, OverflowError):
        pass
    return None


def _recent_dates(info: dict, playlist: bool) -> dict[str, int]:
    """YouTube's Atom feed has precise times, but only for recent videos."""
    key = "playlist_id" if playlist else "channel_id"
    source = info.get("id" if playlist else "channel_id") or ""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{2,128}", source):
        return {}
    try:
        with urlopen(f"{ORIGIN}/feeds/videos.xml?{key}={source}", timeout=5) as response:
            root = ET.fromstring(response.read(1024 * 1024))
    except (OSError, HTTPException, ET.ParseError) as exc:
        log.debug("YouTube Atom dates unavailable: %s", exc)
        return {}
    return {
        video: published
        for entry in root.findall("{*}entry")
        if (video := entry.findtext("{*}videoId"))
        and (published := _timestamp(entry.findtext("{*}published")))
    }


def _chapters(entries: object) -> list[dict]:
    """Keep only titled, strictly increasing start times in seconds."""
    if not isinstance(entries, list):
        return []
    chapters = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        start, title = entry.get("start_time"), entry.get("title")
        if type(start) not in (int, float) or not 0 <= start < float("inf"):
            continue
        if not isinstance(title, str) or not title.strip():
            continue
        if not chapters or start > chapters[-1]["startTime"]:
            chapters.append({"startTime": start, "title": title.strip()})
    return chapters


def _watch_chapters(page: str) -> list[dict] | None:
    # Use the player's chapter list, including automatic chapters. Other markers
    # on the same progress bar (such as the replay heatmap) aren't chapters.
    match = re.search(r'(?:\bytInitialData|window\["ytInitialData"\])\s*=\s*', page)
    if not match:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(page, match.end())
    except (ValueError, RecursionError):
        return None
    bar = traverse_obj(
        data,
        (
            "playerOverlays",
            "playerOverlayRenderer",
            "decoratedPlayerBarRenderer",
            "decoratedPlayerBarRenderer",
            "playerBar",
        ),
    )
    # An error page can have valid ytInitialData but no watch UI. A complete
    # watch page can legitimately have no markers or even no decorated bar.
    if bar is None and traverse_obj(data, ("contents", "twoColumnWatchNextResults")):
        return []
    if not isinstance(bar, dict):
        return None
    # Inspect the marker container before reading chapters. A missing or null
    # payload on a chapter marker is different from a bar with no chapter marker.
    if "multiMarkersPlayerBarRenderer" in bar:
        markers = traverse_obj(bar, ("multiMarkersPlayerBarRenderer", "markersMap"))
        if not isinstance(markers, list):
            return None
        for marker in markers:
            if not isinstance(marker, dict):
                return None
            if marker.get("key") == "HEATSEEKER":
                continue
            value = marker.get("value")
            if not isinstance(value, dict):
                return None
            if "chapters" in value or marker.get("key") in (
                "DESCRIPTION_CHAPTERS",
                "AUTO_CHAPTERS",
            ):
                entries = value.get("chapters")
                break
        else:
            return []
    elif "chapteredPlayerBarRenderer" in bar:
        entries = traverse_obj(bar, ("chapteredPlayerBarRenderer", "chapters"))
    else:
        return []
    if not isinstance(entries, list):
        return None
    chapters = _chapters(
        [
            {
                "start_time": float_or_none(chapter.get("timeRangeStartMillis"), scale=1000),
                "title": traverse_obj(chapter, ("title", "simpleText")),
            }
            for chapter in traverse_obj(entries, (..., "chapterRenderer"), expected_type=dict)
        ]
    )
    return chapters if len(chapters) == len(entries) else None


def watch_metadata(video_id: str) -> VideoMetadata:
    """Read episode details, chapters and release time from one watch page."""
    if not VIDEO_ID.fullmatch(video_id):
        return VideoMetadata()
    url = f"{ORIGIN}/watch?v={video_id}"
    request = Request(url, headers={"Accept-Encoding": "gzip"})
    try:
        with urlopen(request, timeout=8) as response:
            if response.headers.get("Content-Encoding") == "gzip":
                with gzip.GzipFile(fileobj=response) as compressed:
                    body = compressed.read(4 * 1024 * 1024)
            else:
                body = response.read(4 * 1024 * 1024)
    except (OSError, HTTPException, EOFError, zlib.error) as exc:
        log.debug("Watch page lookup failed video=%s: %s", video_id, exc)
        return VideoMetadata()
    page = body.decode("utf-8", errors="replace")
    if f'href="{url}"' not in page:
        log.debug("Watch page did not match requested video=%s", video_id)
        return VideoMetadata()
    match = re.search(r'<meta\s+itemprop="datePublished"\s+content="([^"]+)"', page)
    if not match:
        match = re.search(r'"publishDate"\s*:\s*"([^"]+)"', page)
    result = VideoMetadata(_timestamp(match[1]) if match else None)
    player = re.search(r"\bytInitialPlayerResponse\s*=\s*", page)
    if not player:
        return result
    try:
        response_data, _ = json.JSONDecoder().raw_decode(page, player.end())
    except (ValueError, RecursionError):
        return result
    details = traverse_obj(response_data, "videoDetails", expected_type=dict) or {}
    status = traverse_obj(response_data, ("playabilityStatus", "status"))
    if details.get("videoId") != video_id or status not in (None, "OK"):
        return result
    result.chapters = _watch_chapters(page)
    description = details.get("shortDescription")
    if isinstance(description, str):
        result.watch_description = description.strip()[:5000]
        author = details.get("author")
        if isinstance(author, str):
            result.author = author.strip()
    return result


def parse_collection(
    info: dict, *, playlist: bool, dates: dict[str, int] | None = None
) -> Collection:
    dates = dates or {}
    episodes: dict[str, Episode] = {}
    for entry in info.get("entries") or []:
        if not entry or entry.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
            continue
        vid = entry.get("id") or ""
        title = entry.get("title")
        if not VIDEO_ID.fullmatch(vid) or vid in episodes or not title:
            continue
        if entry.get("availability") in {
            "private",
            "premium_only",
            "subscriber_only",
            "needs_auth",
        }:
            continue
        if title in {"[Private video]", "[Deleted video]"}:
            continue
        episodes[vid] = Episode(
            id=vid,
            title=title,
            description=(entry.get("description") or "")[:4000],
            duration=max(0, int(entry.get("duration") or 0)),
            published=dates.get(vid)
            or int(entry.get("timestamp") or entry.get("release_timestamp") or 0),
            published_exact=vid in dates,
            # Only the watch page can confirm that a video has no chapters.
            chapters=_chapters(entry.get("chapters")) or None,
        )
    if not episodes:
        raise SourceError(
            "No playable episodes found. Check that the source is public and has videos."
        )
    author = info.get("channel") or info.get("uploader") or ""
    title = info.get("title") if playlist else author or info.get("title")
    return Collection(
        title=title or "YouTube",
        author=author or title or "YouTube",
        description=(info.get("description") or "")[:4000],
        artwork=_artwork(info),
        episodes=list(episodes.values()),
        dates_updated=0,
    )


class _ExtractorLog:
    def debug(self, message):
        log.debug("yt-dlp metadata | %s", redact(message)[:1024])

    warning = error = debug


def fetch(url: str, *, known_dates: dict[str, int] | None = None) -> Collection:
    playlist = is_playlist(url)
    options = {
        "logger": _ExtractorLog(),
        "quiet": not debug_enabled(),
        "no_warnings": not debug_enabled(),
        "extract_flat": "in_playlist",
        "extractor_args": {"youtubetab": {"approximate_date": [""]}},
        "socket_timeout": 15,
        "extractor_retries": 2,
        "cachedir": False,
        "playlistend": None if playlist else 50,
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False) or {}
            collection = parse_collection(info, playlist=playlist, dates=known_dates)
            # Only new or undated playable videos need the extra Atom request.
            if all(ep.published_exact for ep in collection.episodes):
                return collection
            recent = _recent_dates(info, playlist)
            if not recent:
                return collection
            return replace(
                collection,
                episodes=[
                    replace(ep, published=recent[ep.id], published_exact=True)
                    if not ep.published_exact and ep.id in recent
                    else ep
                    for ep in collection.episodes
                ],
            )
    except yt_dlp.utils.YoutubeDLError as exc:
        log.warning("YouTube lookup failed: %s", redact(str(exc))[:1024])
        raise SourceError(
            "YouTube could not load this source. Check the URL and public access, then try again."
        ) from exc
