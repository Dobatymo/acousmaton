import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from acousmaton import rss
from acousmaton.accounts import AccountError, Accounts
from acousmaton.library import FeedMissing, Library
from acousmaton.youtube import Collection, Episode, SourceError


class LibraryTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "test.db"
        self.ep = Episode("abcdefghijk", "First", "Description", 18, 0, published_exact=False)
        self.collection = Collection("Example", "Author", "", "", [self.ep], dates_updated=0)
        self.fetch = Mock(return_value=self.collection)
        self.library = Library(self.path, self.fetch)
        self.owner = Accounts(self.path).register("owner", "test-password", invitation=None)
        self.now = self.enterContext(patch("acousmaton.library.time.time", return_value=12345678))
        self.feed, _ = self.library.add("@example", actor=self.owner)

    def test_episode_guids_after_refresh_and_restart(self):
        new = replace(self.ep, id="abcdefghij2")
        self.fetch.return_value = replace(self.collection, episodes=[new, self.ep])
        self.library.refresh(self.feed.id, actor=self.owner)
        feed = Library(self.path, self.fetch).subscription(self.feed.slug)
        xml = ET.fromstring(rss.render(feed, "https://example.org", slug=feed.slug))
        self.assertEqual(xml.findtext("channel/generator"), "Acousmaton")
        self.assertEqual(
            [item.findtext("guid") for item in xml.findall("channel/item")],
            [
                f"acousmaton-{feed.id}-{new.id}",
                f"acousmaton-{feed.id}-{self.ep.id}",
            ],
        )

    def test_persists_deduplicates_and_preserves_dates(self):
        reopened = Library(self.path, self.fetch)
        same, created = reopened.add("https://www.youtube.com/@example/videos", 5, actor=self.owner)
        self.assertFalse(created)
        self.assertEqual(same, self.feed)
        self.assertEqual(same.interval, 60)
        self.fetch.assert_called_once()
        self.now.return_value += 3600
        self.fetch.return_value = replace(
            self.collection,
            episodes=[replace(self.ep, id="abcdefghij2"), replace(self.ep, published=100)],
        )
        reopened.refresh_due()
        feed = reopened.get(self.feed.id)
        self.assertEqual(feed.slug, same.slug)
        self.assertEqual(feed.collection.episodes[1].published, 12345678)
        self.assertEqual(feed.collection.episodes[0].published, 12349278)

    def test_default_schedule_and_reschedule(self):
        self.now.return_value += 3599
        self.library.refresh_due()
        self.fetch.assert_called_once()
        self.now.return_value += 1
        self.library.refresh_due()
        self.assertEqual(self.fetch.call_count, 2)
        self.library.configure(
            self.feed.id, {"interval": 5}, actor=self.owner, expected={"interval": 60}
        )
        self.now.return_value += 300
        self.library.refresh_due()
        self.assertEqual(self.fetch.call_count, 3)

    @patch("acousmaton.youtube._recent_dates")
    @patch("acousmaton.youtube.yt_dlp.YoutubeDL")
    def test_refresh_skips_atom_when_playable_dates_are_known(self, ydl, atom):
        entries = [{"id": self.ep.id, "title": "First"}]
        extract = ydl.return_value.__enter__.return_value.extract_info
        extract.return_value = {"channel_id": "UC123", "entries": entries}
        atom.return_value = {self.ep.id: 1000}
        library = Library(self.path)
        feed = library.refresh(self.feed.id, actor=self.owner)
        self.assertTrue(feed.collection.episodes[0].published_exact)
        atom.assert_called_once()

        entries.append({"id": "abcdefghij2", "title": "[Private video]"})
        self.now.return_value = feed.due
        library.refresh_due()
        atom.assert_called_once()
        self.assertEqual(library.get(feed.id).collection.episodes[0].published, 1000)

        entries.append({"id": "abcdefghij3", "title": "New"})
        # An Atom result for a new video must not redetermine an existing exact date.
        atom.return_value = {self.ep.id: 1500, "abcdefghij3": 2000}
        updated = library.refresh(feed.id, actor=self.owner)
        self.assertEqual(extract.call_count, 3)
        self.assertEqual(atom.call_count, 2)
        self.assertEqual([ep.published for ep in updated.collection.episodes], [1000, 2000])

    def test_revoked_link_is_denied_before_reading_episode_data(self):
        current = self.library.rotate(self.feed.id, actor=self.owner)
        with patch("acousmaton.library.json.loads") as read:
            for slug in (self.feed.slug, self.feed.id):
                with self.assertRaises(FeedMissing):
                    self.library.subscription(slug)
            read.assert_not_called()
        self.assertEqual(self.library.subscription(current.slug), current)

    def test_failed_refresh_keeps_snapshot_and_backs_off(self):
        self.fetch.side_effect = SourceError("Offline")
        self.now.return_value += 3600
        self.library.refresh_due()
        self.library.refresh_due()
        self.assertEqual(self.fetch.call_count, 2)
        stored = self.library.get(self.feed.id)
        self.assertEqual(stored.collection, self.feed.collection)
        self.assertEqual(stored.error, "Offline")
        self.assertEqual(stored.updated, self.feed.updated)
        self.assertEqual(stored.due, self.now.return_value + 3600)
        self.fetch.side_effect = None
        self.assertFalse(self.library.refresh(self.feed.id, actor=self.owner).error)

    def test_invalid_settings_cannot_change_a_feed(self):
        for value in (None, 0, 1.0, True, -1, 10081, "5"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.library.configure(
                    self.feed.id, {"interval": value}, actor=self.owner, expected={"interval": 60}
                )
        for obj in ({}, {"public": "yes"}, {"public": True, "url": "@other"}):
            with self.assertRaises(ValueError):
                self.library.configure(
                    self.feed.id, obj, actor=self.owner, expected={"public": False}
                )
        self.assertEqual(self.library.get(self.feed.id), self.feed)

    def test_deleting_during_refresh_never_resurrects_a_feed(self):
        def remove(_):
            self.library.remove(self.feed.id, actor=self.owner)
            return self.collection

        self.fetch.side_effect = remove
        with self.assertRaises(FeedMissing):
            self.library.refresh(self.feed.id, actor=self.owner)
        self.assertEqual(self.library.all(), [])

    def test_logout_during_failed_refresh_cannot_update_feed_status(self):
        def fail(_):
            Accounts(self.path).logout(self.owner.token)
            raise SourceError("Offline")

        self.fetch.side_effect = fail
        with self.assertRaises(AccountError):
            self.library.refresh(self.feed.id, actor=self.owner)
        self.assertEqual(self.library.get(self.feed.id), self.feed)
