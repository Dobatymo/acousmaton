"""Persist full snapshots so a failed lookup never empties an existing feed."""

import json
import logging
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from . import youtube
from .accounts import AccountError, User, check_session
from .database import check_edit, connect, initialize
from .youtube import Collection, Episode, SourceError, VideoMetadata

DEFAULT_INTERVAL = 60
log = logging.getLogger(__name__)


def interval_minutes(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 10080:
        raise ValueError("Choose a refresh interval from 1 to 10,080 whole minutes.")
    return value


@dataclass(frozen=True)
class FeedSummary:
    id: str
    url: str
    interval: int
    checked: int
    updated: int
    error: str
    title: str
    artwork: str
    first_video_id: str
    episode_count: int
    public: bool
    access_key: str
    owner_id: int
    owner: str
    enabled: bool
    transcode_limit: int
    workers: int

    @property
    def private_slug(self) -> str:
        return f"{self.id}-{self.access_key}"

    @property
    def slug(self) -> str:
        return self.id if self.public else self.private_slug

    @property
    def due(self) -> int:
        return self.checked + self.interval * 60


@dataclass(frozen=True)
class Feed(FeedSummary):
    collection: Collection


def _valid_episode(ep: dict) -> bool:
    if not isinstance(ep["id"], str) or not youtube.VIDEO_ID.fullmatch(ep["id"]):
        return False
    if not all(isinstance(ep[key], str) for key in ("title", "description", "author")):
        return False
    if ep["watch_description"] is not None and not isinstance(ep["watch_description"], str):
        return False
    numbers = (
        ep["duration"],
        ep["published"],
        ep["metadata_checked"],
        ep.get("metadata_recheck", 0),
    )
    if type(ep["published_exact"]) is not bool or any(type(n) is not int or n < 0 for n in numbers):
        return False
    markers = ep["chapters"]
    return markers is None or (
        isinstance(markers, list)
        and all(
            isinstance(marker, dict)
            and isinstance(marker.get("title"), str)
            and type(marker.get("startTime")) in (int, float)
            and 0 <= marker["startTime"] < float("inf")
            for marker in markers
        )
    )


def _check_snapshots(path: Path) -> None:
    # The SQLite layout alone does not describe the embedded episode JSON.
    allowed = {field.name for field in fields(Episode)}
    required = allowed - {"metadata_recheck"}
    with connect(path) as db:
        for row in db.execute("SELECT id,data FROM snapshots"):
            try:
                collection = Collection(**json.loads(row["data"]))
                text = (
                    collection.title,
                    collection.author,
                    collection.description,
                    collection.artwork,
                )
                if (
                    not all(isinstance(value, str) for value in text)
                    or type(collection.dates_updated) is not int
                ):
                    raise ValueError
                episodes = collection.episodes
                if not isinstance(episodes, list) or not episodes:
                    raise ValueError
                for ep in episodes:
                    if not isinstance(ep, dict) or not required <= ep.keys() <= allowed:
                        raise ValueError
                    if not _valid_episode(ep):
                        raise ValueError
            except (TypeError, ValueError, RecursionError):
                raise sqlite3.DatabaseError(
                    f"Unsupported snapshot {row['id']} in {path}. "
                    "Use an empty --data-dir for a new library."
                ) from None


def _prepare_snapshot(
    db: sqlite3.Connection, url: str, collection: Collection, now: int, *, recheck: bool = False
) -> tuple[dict, dict[int, dict[str, int]]]:
    # The subscription that started a refresh may not have seen every episode.
    # Read each retained snapshot of this source once, oldest first, inside the
    # write transaction so simultaneous fetches converge on the same metadata.
    estimates = {}
    known = {}
    requested = {}
    verified = {}
    history = db.execute(
        "SELECT id,data FROM snapshots WHERE id IN "
        "(SELECT f.snapshot_id FROM feeds f JOIN users u ON u.id=f.owner_id "
        "WHERE f.url=? AND u.enabled) ORDER BY id",
        (url,),
    )
    for row in history:
        dates = verified[row["id"]] = {}
        for ep in json.loads(row["data"])["episodes"]:
            key = ep["id"]
            info = VideoMetadata.from_episode(ep)
            known[key] = known[key].merged(info) if key in known else info
            if pending := ep.get("metadata_recheck"):
                requested[key] = max(pending, requested.get(key, 0))
            if ep["published_exact"]:
                dates[key] = ep["published"]
            else:
                estimates.setdefault(key, ep["published"])

    snapshot = asdict(collection)
    empty = VideoMetadata()
    requested_at = time.time_ns() if recheck else 0
    for i, ep in enumerate(snapshot["episodes"]):
        key = ep["id"]
        incoming = VideoMetadata.from_episode(ep)
        if incoming.has_details:
            incoming.checked = now
        else:
            ep["metadata_recheck"] = requested_at or requested.get(key, 0)
        known.get(key, empty).merged(incoming).apply_to(ep)
        if not ep["published_exact"]:
            ep["published"] = estimates.get(key, ep["published"] or now - i)
    return snapshot, verified


def _store_snapshot(db: sqlite3.Connection, snapshot: dict) -> int:
    data = json.dumps(snapshot, ensure_ascii=False)
    return db.execute("INSERT INTO snapshots(data) VALUES(?)", (data,)).lastrowid


def _fields(row: sqlite3.Row) -> dict:
    fields = dict(row)
    fields["public"] = bool(fields["public"])
    fields["enabled"] = bool(fields["enabled"])
    fields.pop("snapshot_id")
    return fields


def _snapshot(db: sqlite3.Connection, snapshot_id: int) -> dict:
    row = db.execute("SELECT data FROM snapshots WHERE id=?", (snapshot_id,)).fetchone()
    return json.loads(row["data"])


def _summary(data: dict) -> dict:
    return {
        "title": data["title"],
        "artwork": data["artwork"],
        "first_video_id": data["episodes"][0]["id"],
        "episode_count": len(data["episodes"]),
    }


def _decode(db: sqlite3.Connection, row: sqlite3.Row) -> Feed:
    data = _snapshot(db, row["snapshot_id"])
    summary = _summary(data)
    data["episodes"] = [Episode(**ep) for ep in data["episodes"]]
    return Feed(**_fields(row), **summary, collection=Collection(**data))


_FEEDS = "FROM feeds f JOIN users u ON f.owner_id=u.id"
_SELECT = f"""
    SELECT f.*,u.username AS owner,u.enabled,u.transcode_limit,settings.workers
    {_FEEDS} CROSS JOIN settings
"""

_LATEST_ACTIVE = """
    SELECT f.snapshot_id,f.updated FROM feeds f JOIN users u ON u.id=f.owner_id
    WHERE f.url=? AND u.enabled ORDER BY f.updated DESC,f.snapshot_id DESC LIMIT 1
"""


class FeedMissing(Exception):
    """The requested feed was removed or never existed."""


def _feed_row(db: sqlite3.Connection, feed_id: str) -> sqlite3.Row:
    row = db.execute(_SELECT + " WHERE f.id=?", (feed_id,)).fetchone()
    if row is None:
        raise FeedMissing
    return row


def _get(db: sqlite3.Connection, feed_id: str) -> Feed:
    return _decode(db, _feed_row(db, feed_id))


def _cleanup(db: sqlite3.Connection) -> None:
    db.execute("DELETE FROM snapshots WHERE id NOT IN (SELECT snapshot_id FROM feeds)")


def _owns(db: sqlite3.Connection, feed_id: str, owner_id: int) -> bool:
    return (
        db.execute("SELECT 1 FROM feeds WHERE id=? AND owner_id=?", (feed_id, owner_id)).fetchone()
        is not None
    )


def _check_writer(db: sqlite3.Connection, actor: User, feed_id: str | None = None) -> None:
    check_session(db, actor)
    if feed_id is not None and not actor.admin and not _owns(db, feed_id, actor.id):
        raise FeedMissing


class FeedLimit(Exception):
    """The owner has no more feed slots."""


class Library:
    def _fetch_youtube(self, url: str) -> Collection:
        with connect(self.path) as db:
            row = db.execute(
                f"SELECT data FROM snapshots JOIN ({_LATEST_ACTIVE}) ON id=snapshot_id", (url,)
            ).fetchone()
        episodes = json.loads(row["data"])["episodes"] if row else []
        dates = {ep["id"]: ep["published"] for ep in episodes if ep["published_exact"]}
        return youtube.fetch(url, known_dates=dates)

    def __init__(self, path: Path, fetch: Callable[[str], Collection] | None = None):
        self.path = path
        self.fetch = fetch or self._fetch_youtube
        self._busy: dict[str, Future[Collection]] = {}
        self._lock = threading.Lock()
        initialize(path)
        _check_snapshots(path)

    def _fetch_once(self, url: str) -> Collection:
        # Never hold a database transaction or block unrelated URLs during a network call.
        with self._lock:
            pending = self._busy.get(url)
            if pending is None:
                self._busy[url] = job = Future()
        if pending is not None:
            log.debug("Sharing in-progress YouTube lookup")
            return pending.result()
        started = time.monotonic()
        log.debug("YouTube lookup started playlist=%s", youtube.is_playlist(url))
        try:
            collection = self.fetch(url)
        except Exception as exc:
            log.debug(
                "YouTube lookup failed after %.2fs", time.monotonic() - started, exc_info=True
            )
            job.set_exception(exc)
            raise
        else:
            job.set_result(collection)
            log.debug(
                "YouTube lookup finished episodes=%d elapsed=%.2fs",
                len(collection.episodes),
                time.monotonic() - started,
            )
            return collection
        finally:
            with self._lock:
                del self._busy[url]

    def all(self, *, owner_id: int | None = None, public_only: bool = False) -> list[FeedSummary]:
        where, args = "", ()
        if public_only:
            where = " WHERE u.enabled AND f.public"
        elif owner_id is not None:
            where, args = " WHERE u.enabled AND (f.owner_id=? OR f.public)", (owner_id,)
        # Read the large JSON column once per distinct visible snapshot.
        visible = f"SELECT f.snapshot_id {_FEEDS}{where}"
        with connect(self.path) as db:
            rows = db.execute(f"SELECT id,data FROM snapshots WHERE id IN ({visible})", args)
            summaries = {row["id"]: _summary(json.loads(row["data"])) for row in rows}
            return [
                FeedSummary(**_fields(row), **summaries[row["snapshot_id"]])
                for row in db.execute(_SELECT + where + " ORDER BY f.rowid DESC", args)
            ]

    def owns(self, feed_id: str, owner_id: int) -> bool:
        with connect(self.path) as db:
            return _owns(db, feed_id, owner_id)

    def get(self, feed_id: str) -> Feed:
        with connect(self.path) as db:
            return _get(db, feed_id)

    def subscription(self, slug: str) -> Feed:
        feed_id, separator, key = slug.partition("-")
        with connect(self.path) as db:
            row = _feed_row(db, feed_id)
            public = not separator and row["public"]
            private = key and key.isascii() and secrets.compare_digest(key, row["access_key"])
            if not row["enabled"] or not (public or private):
                raise FeedMissing
            return _decode(db, row)

    @staticmethod
    def _check_slot(db: sqlite3.Connection, owner_id: int, url: str) -> Feed | None:
        account = db.execute(
            "SELECT feed_limit, (SELECT COUNT(*) FROM feeds WHERE owner_id=u.id) AS used "
            "FROM users u WHERE u.id=? AND enabled",
            (owner_id,),
        ).fetchone()
        if not account:
            raise FeedMissing
        existing = db.execute(
            _SELECT + " WHERE f.owner_id=? AND f.url=?", (owner_id, url)
        ).fetchone()
        if existing:
            return _decode(db, existing)
        if account["used"] >= account["feed_limit"]:
            raise FeedLimit(
                "Feed limit reached. Remove a feed or ask an admin to raise your limit."
            )
        return None

    def add(
        self, source: str, interval: int = DEFAULT_INTERVAL, *, actor: User
    ) -> tuple[Feed, bool]:
        owner_id = actor.id
        url = youtube.normalize_url(source)
        interval_minutes(interval)
        with connect(self.path) as db:
            if existing := self._check_slot(db, owner_id, url):
                return existing, False
            latest = db.execute(_LATEST_ACTIVE, (url,)).fetchone()
        collection = None
        if latest is None or latest["updated"] + interval * 60 <= time.time():
            collection = self._fetch_once(url)
        # Recheck the cap inside a write transaction even when separate URLs raced.
        with connect(self.path, write=True) as db:
            _check_writer(db, actor)
            if existing := self._check_slot(db, owner_id, url):
                return existing, False
            now = int(time.time())
            other = db.execute(_LATEST_ACTIVE, (url,)).fetchone()
            if other and other["updated"] + interval * 60 > now:
                snapshot_id, updated = other
            elif collection is not None:
                snapshot, _ = _prepare_snapshot(db, url, collection, now)
                snapshot_id = _store_snapshot(db, snapshot)
                updated = now
            elif other:
                snapshot_id, updated = other
            else:
                # The final reference to our source disappeared while waiting for the lock.
                raise SourceError("Source changed. Try adding it again.")
            feed_id = secrets.token_hex(12)
            db.execute(
                """INSERT INTO feeds(id,owner_id,url,interval,checked,updated,error,snapshot_id,
                                    access_key) VALUES(?,?,?,?,?,?,'',?,?)""",
                (
                    feed_id,
                    owner_id,
                    url,
                    interval,
                    updated,
                    updated,
                    snapshot_id,
                    secrets.token_hex(16),
                ),
            )
            return _get(db, feed_id), True

    def rotate(self, feed_id: str, *, actor: User) -> Feed:
        with connect(self.path, write=True) as db:
            _check_writer(db, actor, feed_id)
            db.execute("UPDATE feeds SET access_key=? WHERE id=?", (secrets.token_hex(16), feed_id))
            return _get(db, feed_id)

    def configure(self, feed_id: str, changes: dict, *, expected: dict, actor: User) -> Feed:
        if not changes or changes.keys() - {"interval", "public"}:
            raise ValueError("Choose a refresh interval or visibility.")
        if "public" in changes and type(changes["public"]) is not bool:
            raise ValueError("Visibility must be true or false.")
        interval = interval_minutes(changes["interval"]) if "interval" in changes else None
        with connect(self.path, write=True) as db:
            _check_writer(db, actor, feed_id)
            if "public" in changes and not actor.admin:
                raise AccountError("Only admins can publish or hide feeds.")
            row = db.execute("SELECT interval,public FROM feeds WHERE id=?", (feed_id,)).fetchone()
            if row is None:
                raise FeedMissing
            check_edit({"interval": row["interval"], "public": bool(row["public"])}, expected)
            db.execute(
                "UPDATE feeds SET interval=COALESCE(?,interval), "
                "public=COALESCE(?,public) WHERE id=?",
                (interval, changes.get("public"), feed_id),
            )
            return _get(db, feed_id)

    def remove(self, feed_id: str, *, actor: User) -> None:
        with connect(self.path, write=True) as db:
            _check_writer(db, actor, feed_id)
            if not db.execute("DELETE FROM feeds WHERE id=?", (feed_id,)).rowcount:
                raise FeedMissing
            _cleanup(db)

    def _refresh(self, feed_id: str, *, actor: User | None) -> None:
        with connect(self.path) as db:
            row = db.execute(
                "SELECT url, checked+interval*60 AS due, enabled FROM feeds f "
                "JOIN users u ON u.id=f.owner_id WHERE f.id=?",
                (feed_id,),
            ).fetchone()
        if not row:
            raise FeedMissing
        scheduled = actor is None
        if not row["enabled"] or (scheduled and row["due"] > time.time()):
            return
        url = row["url"]
        log.debug("Feed refresh scheduled=%s", scheduled)
        # Share a refresh with other subscriptions that are due, without moving
        # the next check or changing the snapshot of any slower subscription.
        targets = """WHERE url=? AND (id=? OR checked+interval*60<=?)
                     AND owner_id IN (SELECT id FROM users WHERE enabled)"""
        try:
            collection = self._fetch_once(url)
        except Exception as exc:
            message = str(exc) if isinstance(exc, SourceError) else "Refresh failed. Try again."
            now = int(time.time())
            with connect(self.path, write=True) as db:
                if actor is not None:
                    _check_writer(db, actor, feed_id)
                db.execute(
                    "UPDATE feeds SET checked=?,error=? " + targets,
                    (now, message, url, feed_id, now),
                )
            raise
        with connect(self.path, write=True) as db:
            if actor is not None:
                _check_writer(db, actor, feed_id)
            now = int(time.time())
            snapshot, verified = _prepare_snapshot(db, url, collection, now, recheck=not scheduled)
            params = (url, feed_id, now)
            previous = db.execute(
                "SELECT DISTINCT snapshot_id FROM feeds " + targets, params
            ).fetchall()
            # Share the listing and watch details. Subscriptions can have different
            # verified dates after one of their owners was disabled for a while.
            episodes = snapshot["episodes"]
            defaults = {ep["id"]: ep["published"] for ep in episodes}
            variants = {}
            for (old_id,) in previous:
                dates = tuple(verified[old_id].get(key, date) for key, date in defaults.items())
                if dates not in variants:
                    for ep, date in zip(episodes, dates, strict=True):
                        ep["published"] = date
                    variants[dates] = _store_snapshot(db, snapshot)
                db.execute(
                    "UPDATE feeds SET checked=?,updated=?,error='',snapshot_id=? "
                    + targets
                    + " AND snapshot_id=?",
                    (now, now, variants[dates], *params, old_id),
                )
            _cleanup(db)

    def refresh(self, feed_id: str, *, actor: User) -> Feed:
        self._refresh(feed_id, actor=actor)
        return self.get(feed_id)

    def refresh_due(self) -> None:
        with connect(self.path) as db:
            due = db.execute(
                "SELECT f.id FROM feeds f JOIN users u ON u.id=f.owner_id "
                "WHERE u.enabled AND checked + interval * 60 <= ? ORDER BY checked",
                (int(time.time()),),
            ).fetchall()
        for row in due:
            try:
                self._refresh(row["id"], actor=None)
            except (FeedMissing, SourceError):
                continue
            except Exception:
                logging.exception("Could not refresh %s", row["id"])

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.refresh_due()
            except sqlite3.Error:
                logging.exception("Failed to check refresh schedule")
            stop.wait(10)
