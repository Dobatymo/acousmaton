import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from acousmaton.accounts import INVITE_SECONDS, SESSION_SECONDS, AccountError, Accounts
from acousmaton.database import SCHEMA_VERSION, connect
from acousmaton.library import FeedLimit, Library
from acousmaton.youtube import Collection, Episode

PASSWORD = "only-for-tests"


class AccountsTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "library.db"
        self.collection = Collection(
            "First",
            "Maker",
            "",
            "",
            [Episode("ABCDEFGHIJK", "one", "", 15, 100, published_exact=False)],
            dates_updated=0,
        )
        self.fetch = Mock(return_value=self.collection)
        self.library = Library(self.path, self.fetch)
        self.accounts = Accounts(self.path)
        self.admin = self.accounts.register("admin", PASSWORD, invitation=None)

    def invite(self):
        code, _ = self.accounts.invite(self.admin, {})
        return code

    def test_password_length_for_registration_and_reset(self):
        invite = self.invite()
        for length in (7, 257):
            with self.subTest(length=length):
                with self.assertRaisesRegex(ValueError, "8 to 256"):
                    self.accounts.register("member", "x" * length, invitation=invite)
                with self.assertRaisesRegex(ValueError, "8 to 256"):
                    self.accounts.reset_password("admin", "x" * length)
        self.assertIsNotNone(self.accounts.load(self.admin.token))
        self.accounts.register("member", "x" * 8, invitation=invite)
        self.assertIsNotNone(self.accounts.login("member", "x" * 8))
        for length in (8, 256):
            password = "🚀" * length
            self.accounts.reset_password("admin", password)
            self.assertIsNotNone(self.accounts.login("admin", password))

    def test_expiry_duplicate_name_and_password_reset(self):
        with patch("acousmaton.accounts.time.time", return_value=100000) as now:
            code = self.invite()
            with self.assertRaises(ValueError):
                self.accounts.register("Admin", PASSWORD, invitation=code)
            with self.assertRaises(ValueError):
                self.accounts.register("invalid name", PASSWORD, invitation=code)
            with self.assertRaises(ValueError):
                self.accounts.register("member", "short", invitation=code)
            member = self.accounts.register("member", PASSWORD, invitation=code)
            with connect(self.path) as db:
                self.assertNotIn(
                    PASSWORD, db.execute("SELECT password_hash FROM users WHERE id=2").fetchone()[0]
                )
            self.assertIsNotNone(self.accounts.load(member.token))
            expired = self.invite()
            now.return_value += SESSION_SECONDS
            self.assertIsNone(self.accounts.load(member.token))
            now.return_value += INVITE_SECONDS
            with self.assertRaises(AccountError):
                self.accounts.register("other", PASSWORD, invitation=expired)
            self.assertFalse(self.accounts.overview()["invites"])
        self.accounts.reset_password("admin", PASSWORD + "new")
        self.assertIsNone(self.accounts.load(self.admin.token))
        self.assertIsNone(self.accounts.login("admin", PASSWORD))
        self.assertTrue(self.accounts.login("ADMIN", PASSWORD + "new").admin)

    def test_only_one_account_can_redeem_an_invitation(self):
        invite = self.invite()

        def join(name):
            try:
                self.accounts.register(name, PASSWORD, invitation=invite)
            except AccountError:
                return False
            return True

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(join, ["first", "second"])), 1)
        self.assertEqual(len(self.accounts.overview()["users"]), 2)

    def test_admin_writes_recheck_the_actor_after_demotion(self):
        actor = self.accounts.register("second", PASSWORD, invitation=self.invite())
        self.accounts.update(self.admin, actor.id, {"admin": True}, expected={"admin": False})
        actor = self.accounts.login("second", PASSWORD)
        self.accounts.invite(actor, {})
        self.accounts.update(self.admin, actor.id, {"admin": False}, expected={"admin": True})
        self.assertEqual(self.accounts.overview()["invites"], [])

        # A request that passed the HTTP check before demotion can still be waiting to write.
        _, pending = self.accounts.invite(self.admin, {})
        with self.assertRaises(AccountError):
            self.accounts.invite(actor, {})
        with self.assertRaises(AccountError):
            self.accounts.revoke(actor, pending["id"])
        with self.assertRaises(AccountError):
            self.accounts.set_workers(actor, 1, expected={"workers": 4})
        self.assertEqual(self.accounts.overview()["invites"], [pending])

    def test_unsupported_snapshot_stops_startup_without_rewriting_data(self):
        self.library.add("@channel", actor=self.admin)
        with connect(self.path) as db:
            data = json.loads(db.execute("SELECT data FROM snapshots").fetchone()[0])
        episode = data["episodes"][0]
        incomplete = episode.copy()
        del incomplete["chapters"]
        for invalid in (
            [],
            [episode, incomplete],
            [dict(episode, metadata_checked=None)],
            [dict(episode, metadata_recheck=True)],
            [dict(episode, chapters="bad")],
            [dict(episode, id=[])],
            [dict(episode, id="invalid")],
            [dict(episode, chapters=[{}])],
            [dict(episode, chapters=[{"startTime": "now", "title": "Intro"}])],
            [dict(episode, chapters=[{"startTime": 0, "title": None}])],
            [dict(episode, chapters=[{"startTime": float("nan"), "title": "Intro"}])],
        ):
            with self.subTest(episodes=invalid):
                with connect(self.path, write=True) as db:
                    db.execute(
                        "UPDATE snapshots SET data=?", (json.dumps(dict(data, episodes=invalid)),)
                    )
                before = self.path.read_bytes()
                with self.assertRaisesRegex(sqlite3.DatabaseError, "Unsupported snapshot"):
                    Library(self.path)
                self.assertEqual(self.path.read_bytes(), before)

    def test_dashboard_summarizes_each_shared_snapshot_once(self):
        other = self.accounts.register("member", PASSWORD, invitation=self.invite())
        first, _ = self.library.add("@shared", actor=self.admin)
        second, _ = self.library.add("@shared", actor=other)
        with patch("acousmaton.library.json.loads", wraps=json.loads) as decode:
            self.assertTrue(self.library.owns(first.id, self.admin.id))
            self.assertFalse(self.library.owns(first.id, other.id))
            decode.assert_not_called()
            feeds = self.library.all()
            decode.assert_called_once()
        self.assertEqual([feed.id for feed in feeds], [second.id, first.id])
        for feed in feeds:
            self.assertEqual(feed.title, self.collection.title)
            self.assertEqual(feed.episode_count, len(self.collection.episodes))
            self.assertEqual(feed.first_video_id, self.collection.episodes[0].id)
            self.assertFalse(hasattr(feed, "collection"))

    def test_racing_additions_cannot_exceed_feed_limit(self):
        self.accounts.update(
            self.admin,
            self.admin.id,
            {"feed_limit": 1},
            expected={"feed_limit": self.admin.feed_limit},
        )
        start = threading.Barrier(2, timeout=4)

        def fetch(url):
            start.wait()
            return self.collection

        self.library.fetch = fetch

        def create(source):
            try:
                return self.library.add(source, actor=self.admin)[1]
            except FeedLimit:
                return False

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(create, ["@first", "@second"])), 1)
        self.assertEqual(len(self.library.all()), 1)

    def test_independent_refreshes_share_due_snapshots(self):
        other = self.accounts.register("member", PASSWORD, invitation=self.invite())
        with patch("acousmaton.library.time.time", return_value=100000) as now:
            first, _ = self.library.add("@first", 1, actor=self.admin)
            second, _ = self.library.add("@first", 2, actor=other)
            self.fetch.assert_called_once()
            self.assertNotEqual(first.slug, second.slug)
            now.return_value += 60
            self.fetch.return_value = replace(self.collection, title="New")
            self.library.refresh_due()
            self.assertEqual(self.fetch.call_count, 2)
            self.assertEqual(self.library.get(first.id).collection.title, "New")
            self.assertEqual(self.library.get(second.id).collection.title, "First")
            now.return_value += 60
            self.library.refresh_due()
            self.assertEqual(self.fetch.call_count, 3)
            self.assertEqual(self.library.get(second.id).collection.title, "New")
            with connect(self.path) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 1)
            self.accounts.update(
                self.admin, other.id, {"enabled": False}, expected={"enabled": True}
            )
            self.library.remove(first.id, actor=self.admin)
            now.return_value += 3600
            self.library.refresh_due()
            self.assertEqual(self.fetch.call_count, 3)
            self.library.remove(second.id, actor=self.admin)
            with connect(self.path) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0], 0)

    def test_shared_refresh_keeps_undated_episode_first_seen_by_faster_feed(self):
        other = self.accounts.register("member", PASSWORD, invitation=self.invite())
        with patch("acousmaton.library.time.time", return_value=100000) as now:
            fast, _ = self.library.add("@channel", 1, actor=self.admin)
            slow, _ = self.library.add("@channel", 2, actor=other)
            now.return_value += 60
            episode = replace(self.collection.episodes[0], id="newvideo123", published=0)
            self.fetch.return_value = replace(
                self.collection, episodes=[episode, *self.collection.episodes]
            )
            self.library.refresh_due()
            self.assertEqual(self.library.get(fast.id).collection.episodes[0].published, 100060)
            self.assertEqual(self.library.get(slow.id).collection, slow.collection)
            now.return_value += 60
            # The older subscription leads the next refresh, even across restarts.
            reopened = Library(self.path, self.fetch)
            reopened.refresh_due()
            for feed in (fast, slow):
                self.assertEqual(reopened.get(feed.id).collection.episodes[0].published, 100060)
            self.assertEqual(self.fetch.call_count, 3)

    def test_new_subscription_reuses_existing_dates_even_when_refetching(self):
        other = self.accounts.register("member", PASSWORD, invitation=self.invite())
        self.fetch.return_value = replace(
            self.collection, episodes=[replace(self.collection.episodes[0], published=0)]
        )
        with patch("acousmaton.library.time.time", return_value=100000) as now:
            first, _ = self.library.add("@channel", 60, actor=self.admin)
            now.return_value += 120
            second, _ = self.library.add("@channel", 1, actor=other)
            self.assertEqual(self.fetch.call_count, 2)
            self.assertEqual(first.collection, second.collection)
            self.assertEqual(self.library.get(first.id).checked, 100000)
            independent, _ = self.library.add("@other", 1, actor=self.admin)
            self.assertEqual(independent.collection.episodes[0].published, 100120)

    def test_setup_starts_empty_and_only_one_admin_can_claim_it(self):
        path = self.folder / "fresh.db"
        Library(path)
        accounts = Accounts(path)
        self.assertTrue(accounts.needs_setup())
        with connect(path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM users").fetchone()[0], 0)

        def setup(name):
            try:
                return accounts.register(name, PASSWORD, invitation=None).admin
            except AccountError:
                return False

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(pool.map(setup, ("alice", "bob"))), 1)
        self.assertFalse(accounts.needs_setup())
        self.assertEqual(len(accounts.overview()["users"]), 1)

    def test_unsupported_databases_are_rejected_without_changes(self):
        for version in (0, SCHEMA_VERSION - 1, SCHEMA_VERSION + 1):
            with self.subTest(version=version):
                path = self.folder / f"other-{version}.db"
                with connect(path, write=True) as db:
                    db.execute("CREATE TABLE unrelated (value TEXT)")
                    db.execute("INSERT INTO unrelated VALUES ('keep')")
                    db.execute(f"PRAGMA user_version={version}")
                before = path.read_bytes()
                with self.assertRaisesRegex(sqlite3.DatabaseError, "Unsupported database schema"):
                    Library(path)
                self.assertEqual(path.read_bytes(), before)
