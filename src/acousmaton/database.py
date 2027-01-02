"""SQLite schema and transactional access to the library."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

SCHEMA_VERSION = 3
DEFAULT_FEEDS = 20
DEFAULT_TRANSCODES = 2
DEFAULT_WORKERS = 4


class EditConflict(Exception):
    """A value changed after a form was opened."""


def check_edit(current: dict, expected: dict) -> None:
    """Compare only edited fields while holding the SQLite write transaction."""
    if any(current[key] != value for key, value in expected.items()):
        raise EditConflict("These settings have changed. Reload the page before saving.")


@contextmanager
def connect(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        # Feed permissions and the subsequent snapshot read must see the same state.
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


def initialize(path: Path) -> None:
    with connect(path, write=True) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
            raise sqlite3.DatabaseError(
                f"Unsupported database schema in {path}. Use an empty --data-dir for a new library."
            )
        db.execute("""
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                admin INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                feed_limit INTEGER NOT NULL CHECK(feed_limit >= 0),
                transcode_limit INTEGER NOT NULL CHECK(transcode_limit >= 0)
            )
        """)
        db.execute("""
            CREATE TABLE invites (
                id INTEGER PRIMARY KEY AUTOINCREMENT, digest TEXT UNIQUE NOT NULL,
                expires INTEGER NOT NULL, feed_limit INTEGER NOT NULL,
                transcode_limit INTEGER NOT NULL, issuer INTEGER NOT NULL REFERENCES users
            )
        """)
        db.execute("""
            CREATE TABLE sessions (
                digest TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users,
                expires INTEGER NOT NULL
            )
        """)
        db.execute(
            "CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK(id=1), workers INTEGER NOT NULL)"
        )
        db.execute("INSERT INTO settings VALUES(1,?)", (DEFAULT_WORKERS,))
        db.execute("CREATE TABLE snapshots (id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
        db.execute("""
            CREATE TABLE feeds (
                id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL REFERENCES users,
                url TEXT NOT NULL, interval INTEGER NOT NULL,
                checked INTEGER NOT NULL, updated INTEGER NOT NULL, error TEXT NOT NULL,
                snapshot_id INTEGER NOT NULL REFERENCES snapshots,
                public INTEGER NOT NULL DEFAULT 0, access_key TEXT NOT NULL,
                UNIQUE(owner_id,url)
            )
        """)
        db.execute("CREATE INDEX sources ON feeds(url,updated)")
        db.execute("CREATE INDEX references_snapshot ON feeds(snapshot_id)")
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
