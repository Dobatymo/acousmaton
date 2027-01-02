"""Invited accounts, revocable dashboard sessions and administrative limits."""

import hashlib
import re
import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash

from .database import DEFAULT_FEEDS, DEFAULT_TRANSCODES, check_edit, connect

SESSION_SECONDS = 12 * 3600
INVITE_SECONDS = 24 * 3600


class AccountError(Exception):
    """The requested account operation is unavailable."""


@dataclass(frozen=True)
class User(UserMixin):
    id: int
    username: str
    admin: bool
    feed_limit: int
    transcode_limit: int
    token: str

    def get_id(self) -> str:
        return self.token


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _limit(value: int, maximum: int, label: str) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError(f"{label} must be a whole number from 0 to {maximum}.")
    return value


def _limits(fields: dict) -> tuple[int, int]:
    return (
        _limit(fields.get("feed_limit", DEFAULT_FEEDS), 10000, "Feed limit"),
        _limit(fields.get("transcode_limit", DEFAULT_TRANSCODES), 64, "Transcode limit"),
    )


def _password(password: str) -> str:
    if not isinstance(password, str) or not 8 <= len(password) <= 256:
        raise ValueError("Use a password with 8 to 256 characters.")
    return generate_password_hash(password, method="scrypt")


def _user(row: sqlite3.Row, token: str) -> User:
    return User(
        row["id"],
        row["username"],
        bool(row["admin"]),
        row["feed_limit"],
        row["transcode_limit"],
        token,
    )


def _sign_in(db: sqlite3.Connection, user_id: int) -> User:
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
    db.execute(
        "INSERT INTO sessions VALUES(?,?,?)", (_digest(token), user_id, now + SESSION_SECONDS)
    )
    row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return _user(row, token)


def load_session(db: sqlite3.Connection, token: str) -> User | None:
    row = db.execute(
        "SELECT users.* FROM sessions JOIN users ON user_id=users.id "
        "WHERE digest=? AND expires>? AND enabled",
        (_digest(token), int(time.time())),
    ).fetchone()
    return _user(row, token) if row else None


def check_session(db: sqlite3.Connection, actor: User) -> None:
    # Recheck after acquiring the write lock. A password reset preserves the role.
    current = load_session(db, actor.token)
    if not current or current.id != actor.id or current.admin != actor.admin:
        raise AccountError("Your access changed. Sign in again.")


class Accounts:
    def __init__(self, path: Path):
        self.path = path

    def needs_setup(self) -> bool:
        with connect(self.path) as db:
            return db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None

    def register(self, username: str, password: str, *, invitation: str | None) -> User:
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
            raise ValueError("Use 3 to 32 letters, numbers, dots, underscores or hyphens.")
        if invitation is not None and (not isinstance(invitation, str) or not invitation):
            raise ValueError("Enter an invitation code.")
        password_hash = _password(password)
        with connect(self.path, write=True) as db:
            admin = invitation is None
            if admin:
                if db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                    raise AccountError("An administrator already exists.")
                limits = DEFAULT_FEEDS, DEFAULT_TRANSCODES
            else:
                invite = db.execute(
                    "SELECT * FROM invites WHERE digest=? AND expires>?",
                    (_digest(invitation.strip()), int(time.time())),
                ).fetchone()
                if not invite:
                    raise AccountError("This invitation is invalid or expired.")
                if db.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                    raise ValueError("That username is taken.")
                limits = invite["feed_limit"], invite["transcode_limit"]
                db.execute("DELETE FROM invites WHERE id=?", (invite["id"],))
            result = db.execute(
                "INSERT INTO users(username,password_hash,admin,feed_limit,transcode_limit) "
                "VALUES(?,?,?,?,?)",
                (username, password_hash, admin, *limits),
            )
            return _sign_in(db, result.lastrowid)

    @contextmanager
    def admin_write(self, actor: User) -> Iterator[sqlite3.Connection]:
        with connect(self.path, write=True) as db:
            check_session(db, actor)
            if not actor.admin:
                raise AccountError("Administrator access required.")
            yield db

    def invite(self, actor: User, fields: dict) -> tuple[str, dict]:
        if fields.keys() - {"feed_limit", "transcode_limit"}:
            raise ValueError("Only feed and transcode limits can be set on an invitation.")
        feeds, transcodes = _limits(fields)
        token = secrets.token_urlsafe(24)
        now = int(time.time())
        expires = now + INVITE_SECONDS
        with self.admin_write(actor) as db:
            db.execute("DELETE FROM invites WHERE expires<=?", (now,))
            row = db.execute(
                "INSERT INTO invites(digest,expires,feed_limit,transcode_limit,issuer) "
                "VALUES(?,?,?,?,?)",
                (_digest(token), expires, feeds, transcodes, actor.id),
            )
            return token, {
                "id": row.lastrowid,
                "expires": expires,
                "feed_limit": feeds,
                "transcode_limit": transcodes,
            }

    def revoke(self, actor: User, invite_id: int) -> None:
        with self.admin_write(actor) as db:
            db.execute("DELETE FROM invites WHERE id=?", (invite_id,))

    def login(self, username: str, password: str) -> User | None:
        if not isinstance(username, str) or not isinstance(password, str) or len(password) > 256:
            return None
        with connect(self.path) as db:
            row = db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if not row:
            # Use the same password work factor for an unknown name.
            generate_password_hash(password, method="scrypt")
            return None
        if not check_password_hash(row["password_hash"], password) or not row["enabled"]:
            return None
        with connect(self.path, write=True) as db:
            if not db.execute(
                "SELECT 1 FROM users WHERE id=? AND enabled AND password_hash=?",
                (row["id"], row["password_hash"]),
            ).fetchone():
                return None
            return _sign_in(db, row["id"])

    def load(self, token: str) -> User | None:
        with connect(self.path) as db:
            return load_session(db, token)

    def logout(self, token: str) -> None:
        with connect(self.path, write=True) as db:
            db.execute("DELETE FROM sessions WHERE digest=?", (_digest(token),))

    def reset_password(self, username: str, password: str) -> None:
        password_hash = _password(password)
        with connect(self.path, write=True) as db:
            row = db.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone()
            if row is None:
                raise ValueError("Unknown username.")
            db.execute("UPDATE users SET password_hash=? WHERE id=?", (password_hash, row["id"]))
            db.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))

    def overview(self) -> dict:
        with connect(self.path) as db:
            users = db.execute("""
                SELECT u.id,username,admin,enabled,feed_limit,transcode_limit,COUNT(f.id) AS feeds
                FROM users u LEFT JOIN feeds f ON u.id=f.owner_id
                GROUP BY u.id ORDER BY u.id
            """).fetchall()
            invites = db.execute(
                "SELECT id,expires,feed_limit,transcode_limit FROM invites "
                "WHERE expires>? ORDER BY id DESC",
                (int(time.time()),),
            ).fetchall()
            return {
                "users": [
                    dict(row, admin=bool(row["admin"]), enabled=bool(row["enabled"]))
                    for row in users
                ],
                "invites": [dict(row) for row in invites],
                "workers": db.execute("SELECT workers FROM settings").fetchone()[0],
                "defaults": {"feed_limit": DEFAULT_FEEDS, "transcode_limit": DEFAULT_TRANSCODES},
            }

    def set_workers(self, actor: User, workers: int, *, expected: dict) -> None:
        limit = _limit(workers, 64, "Server limit")
        with self.admin_write(actor) as db:
            current = db.execute("SELECT workers FROM settings").fetchone()
            check_edit(dict(current), expected)
            db.execute("UPDATE settings SET workers=?", (limit,))

    def update(self, actor: User, user_id: int, changes: dict, *, expected: dict) -> dict:
        if not changes or changes.keys() - {"admin", "enabled", "feed_limit", "transcode_limit"}:
            raise ValueError("Choose a role, account status or limits.")
        with self.admin_write(actor) as db:
            row = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            if not row:
                raise ValueError("Unknown account.")
            for key in ("admin", "enabled"):
                if key in changes and type(changes[key]) is not bool:
                    raise ValueError("Use true or false for account switches.")
            current = {
                "admin": bool(row["admin"]),
                "enabled": bool(row["enabled"]),
                "feed_limit": row["feed_limit"],
                "transcode_limit": row["transcode_limit"],
            }
            updated = current | changes
            limits = _limits(updated)
            check_edit(current, expected)
            admin = updated["admin"]
            enabled = updated["enabled"]
            if (admin, enabled) != (row["admin"], row["enabled"]):
                if actor.id == user_id:
                    raise AccountError("You cannot disable or change your own role.")
                db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
                db.execute("DELETE FROM invites WHERE issuer=?", (user_id,))
            db.execute(
                "UPDATE users SET admin=?, enabled=?, feed_limit=?, transcode_limit=? WHERE id=?",
                (admin, enabled, *limits, user_id),
            )
            return updated
