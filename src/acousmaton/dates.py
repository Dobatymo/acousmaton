"""Fill in episode metadata without delaying subscriptions or refreshes."""

import json
import logging
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import youtube
from .database import connect
from .youtube import VideoMetadata

METADATA_TTL = 24 * 60 * 60


@dataclass(slots=True)
class _Video:
    info: VideoMetadata
    sources: list[str] = field(default_factory=list)
    recheck: bool = False
    share: bool = False

    def include(self, cached: VideoMetadata) -> None:
        # Keep only one description and chapter list per video, even across playlists.
        current = self.info
        if current.checked == cached.checked and current == cached:
            return
        self.info = current.merged(cached)
        # Each copy keeps its own verified publication date.
        self.share |= (
            current.checked != cached.checked
            or self.info != current
            or cached.merged(self.info) != cached
        )


def _snapshots(db: sqlite3.Connection, source: str | None = None):
    # Refresh replaces snapshot IDs. Resolve each source's current snapshots
    # again when writing, including only subscriptions that are still enabled.
    # Deduplicate subscribers before reading the potentially large snapshot JSON.
    active = """SELECT DISTINCT f.snapshot_id, f.url FROM feeds f
                JOIN users u ON u.id=f.owner_id WHERE u.enabled"""
    if source is not None:
        active += " AND f.url=?"
    return db.execute(
        f"SELECT s.id, a.url, s.data FROM ({active}) a JOIN snapshots s ON s.id=a.snapshot_id",
        (source,) if source is not None else (),
    )


def _pending(path: Path) -> dict[str, _Video]:
    videos = {}
    cutoff = int(time.time()) - METADATA_TTL
    with connect(path) as db:
        for row in _snapshots(db):
            for ep in json.loads(row["data"])["episodes"]:
                key = ep["id"]
                cached = VideoMetadata.from_episode(ep)
                if key in videos:
                    video = videos[key]
                    video.include(cached)
                else:
                    video = videos[key] = _Video(cached)
                video.sources.append(row["url"])
                video.recheck |= bool(ep.get("metadata_recheck"))
    pending = {}
    for key, video in videos.items():
        video.recheck |= video.info.checked <= cutoff
        if video.recheck or video.share or not video.info.complete:
            pending[key] = video
    return pending


def _apply(
    path: Path, results: dict[str, dict[str, VideoMetadata]], verified: dict[str, int]
) -> None:
    if not results:
        return
    with connect(path, write=True) as db:
        now = int(time.time())
        for source, videos in results.items():
            for row in _snapshots(db, source):
                data = json.loads(row["data"])
                changed = False
                for ep in data["episodes"]:
                    info = videos.get(ep["id"])
                    if not info:
                        continue
                    cached = VideoMetadata.from_episode(ep)
                    updated = cached.merged(info)
                    # A manual request can arrive while this batch is in flight.
                    if 0 < ep.get("metadata_recheck", 0) <= verified.get(ep["id"], 0):
                        ep["metadata_recheck"] = 0
                        changed = True
                    details_changed = updated != cached
                    if details_changed:
                        data["dates_updated"] = now
                    if details_changed or updated.checked != cached.checked:
                        updated.apply_to(ep)
                        changed = True
                if changed:
                    db.execute(
                        "UPDATE snapshots SET data=? WHERE id=?",
                        (json.dumps(data, ensure_ascii=False), row["id"]),
                    )


def repair(path: Path, stop: threading.Event, retry_after: dict[str, float]) -> bool:
    """Process one batch and report whether more work is ready."""
    pending = _pending(path)
    for key in retry_after.keys() - pending.keys():
        del retry_after[key]
    now = time.monotonic()
    results = defaultdict(dict)
    verified = {}
    lookups = 0
    more = False
    for key, video in pending.items():
        if stop.is_set():
            break
        info = video.info
        if (video.recheck or not info.complete) and retry_after.get(key, 0) <= now:
            if lookups >= 8:
                more = True
                continue
            lookups += 1
            started = time.time_ns()
            lookup = youtube.watch_metadata(key)
            if lookup.has_details:
                lookup.checked = int(time.time())
                verified[key] = started
            info = info.merged(lookup)
            if not info.complete or (video.recheck and not lookup.has_details):
                delay = 3600 if key in retry_after else 60
                retry_after[key] = time.monotonic() + delay
            else:
                retry_after.pop(key, None)
            stop.wait(0.5)
        # A second snapshot can supply missing fields even during backoff.
        # Take a write lock only if at least one copy needs to change.
        if video.share or key in verified or info != video.info:
            for source in video.sources:
                results[source][key] = info
    _apply(path, results, verified)
    return more


def run(path: Path, stop: threading.Event) -> None:
    retry_after = {}
    while not stop.is_set():
        try:
            if repair(path, stop, retry_after):
                continue
        except Exception:
            logging.exception("Could not check episode metadata")
        stop.wait(30)
