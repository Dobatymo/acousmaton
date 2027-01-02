import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from acousmaton import dates, rss
from acousmaton.accounts import Accounts
from acousmaton.database import connect
from acousmaton.library import Library
from acousmaton.youtube import Collection, Episode, VideoMetadata, parse_collection


class DateTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "test.db"
        self.episode = Episode("abcdefghijk", "Video", "", 30, 100000, published_exact=False)
        self.data = Collection("Title", "Owner", "", "", [self.episode], dates_updated=0)
        self.fetch = Mock(return_value=self.data)
        self.library = Library(self.path, self.fetch)
        self.owner = Accounts(self.path).register("owner", "test-password", invitation=None)
        self.feed, _ = self.library.add("@test", actor=self.owner)
        self.stop = Mock(spec=threading.Event)
        self.stop.is_set.return_value = False
        self.lookup = self.enterContext(patch("acousmaton.youtube.watch_metadata"))
        self.retry = {}

    def repair(self):
        return dates.repair(self.path, self.stop, self.retry)

    def scheduled_refresh(self):
        with patch("acousmaton.library.time.time", return_value=self.feed.due):
            self.library.refresh_due()
        return self.library.get(self.feed.id)

    def test_verify_shared_episode_once_and_keep_source_schedules(self):
        other, _ = self.library.add("youtube.com/playlist?list=PL123", actor=self.owner)
        chapters = [{"startTime": 0, "title": "Intro"}, {"startTime": 17.5, "title": "Music"}]
        self.lookup.return_value = VideoMetadata(80000, chapters, "")
        self.assertFalse(self.repair())
        self.lookup.assert_called_once_with(self.episode.id)
        self.lookup.reset_mock()
        reopened = Library(self.path, self.fetch)
        for before in (self.feed, other):
            after = reopened.subscription(before.slug)
            self.assertEqual(after.checked, before.checked)
            self.assertEqual(after.updated, before.updated)
            self.assertEqual(after.due, before.due)
            self.assertTrue(after.collection.dates_updated)
            ep = after.collection.episodes[0]
            self.assertTrue(ep.published_exact)
            self.assertEqual(ep.published, 80000)
            self.assertEqual(ep.chapters, chapters)
            self.assertEqual(
                reopened.refresh(before.id, actor=self.owner).collection.episodes[0], ep
            )
        self.assertFalse(self.repair())
        self.lookup.assert_called_once_with(self.episode.id)

    def test_fill_description_and_author_without_changing_chapters(self):
        episode = replace(self.episode, published_exact=True, chapters=[], description="Snippet...")
        self.fetch.return_value = replace(self.data, episodes=[episode])
        self.feed = self.scheduled_refresh()
        notes = "A & B <live>\nSecond line"
        self.lookup.return_value = VideoMetadata(80000, [], notes, "Creator")
        self.repair()
        feed = self.scheduled_refresh()
        item = ET.fromstring(rss.render(feed, "https://example.org", slug=feed.slug)).find(
            "channel/item"
        )
        self.assertEqual(item.findtext("description"), notes)
        self.assertEqual(item.findtext("{*}author"), "Creator")
        self.assertEqual(feed.collection.episodes[0].chapters, [])
        self.repair()
        self.lookup.assert_called_once_with(self.episode.id)

    def test_preserve_exact_date_and_cache_confirmed_empty_chapters(self):
        self.fetch.return_value = replace(
            self.data, episodes=[replace(self.episode, published_exact=True)]
        )
        self.feed = self.scheduled_refresh()
        self.assertIsNone(self.feed.collection.episodes[0].chapters)
        self.lookup.return_value = VideoMetadata(80000, [], "")
        self.repair()
        after = self.scheduled_refresh()
        self.assertEqual(after.collection.episodes[0].chapters, [])
        self.assertEqual(after.collection.episodes[0].published, self.episode.published)
        self.repair()
        self.lookup.assert_called_once_with(self.episode.id)

    def test_reenabled_subscription_cannot_replace_another_verified_date(self):
        accounts = Accounts(self.path)
        member = accounts.register(
            "listener", "test-password", invitation=accounts.invite(self.owner, {})[0]
        )
        self.library.remove(self.feed.id, actor=self.owner)
        first = replace(self.episode, published=80000, published_exact=True)
        self.fetch.return_value = replace(self.data, episodes=[first])
        older, _ = self.library.add("@test", actor=member)
        accounts.update(self.owner, member.id, {"enabled": False}, expected={"enabled": True})
        self.fetch.return_value = replace(self.data, episodes=[replace(first, published=90000)])
        newer, _ = self.library.add("@test", actor=self.owner)
        accounts.update(self.owner, member.id, {"enabled": True}, expected={"enabled": False})
        self.lookup.return_value = VideoMetadata(95000, [], "Shared notes")
        self.repair()

        def check_dates():
            for feed, date in ((older, 80000), (newer, 90000)):
                ep = self.library.get(feed.id).collection.episodes[0]
                self.assertEqual(ep.published, date)
                self.assertTrue(ep.published_exact)
                self.assertEqual(ep.watch_description, "Shared notes")

        check_dates()
        self.library.refresh(newer.id, actor=self.owner)
        self.repair()
        check_dates()
        self.fetch.reset_mock()
        with patch("acousmaton.library.time.time", return_value=newer.due + 60):
            self.library.refresh_due()
        self.fetch.assert_called_once()
        check_dates()

    def test_manual_refresh_rechecks_even_when_another_feed_has_cached_details(self):
        self.library.add("@second", actor=self.owner)
        self.lookup.return_value = VideoMetadata(80000, [], "Original", "Author")
        self.repair()
        before = self.library.get(self.feed.id)
        refreshed = self.library.refresh(self.feed.id, actor=self.owner)
        self.assertEqual(refreshed.collection.episodes, before.collection.episodes)
        chapters = [{"title": "New intro", "startTime": 0}]
        self.lookup.return_value = VideoMetadata(90000, chapters, "Revised", "New author")
        self.repair()
        self.repair()
        self.assertEqual(self.lookup.call_count, 2)
        updated = self.library.get(self.feed.id)
        ep = updated.collection.episodes[0]
        self.assertEqual(ep.published, 80000)
        self.assertEqual(ep.chapters, chapters)
        self.assertEqual(ep.watch_description, "Revised")
        self.assertEqual(ep.author, "New author")
        self.assertEqual(updated.slug, before.slug)
        self.assertEqual(updated.due, refreshed.due)

    def test_overlapping_feeds_share_one_daily_recheck(self):
        self.lookup.return_value = VideoMetadata(80000, [], "Original")
        self.repair()
        checked = self.library.get(self.feed.id).collection.episodes[0].metadata_checked
        with patch("acousmaton.dates.time.time", return_value=checked + 3600) as clock:
            other, _ = self.library.add("@other", actor=self.owner)
            self.repair()
            self.lookup.assert_called_once()
            clock.return_value = checked + dates.METADATA_TTL
            self.lookup.return_value = VideoMetadata(80000, [], "Updated")
            self.repair()
            updated = self.library.get(other.id)
            self.assertEqual(updated.collection.episodes[0].watch_description, "Updated")
            self.assertEqual(updated.due, other.due)
            clock.return_value += 3600
            self.repair()
            self.assertEqual(self.lookup.call_count, 2)

    def test_overlapping_feeds_reuse_the_most_recent_metadata(self):
        self.lookup.return_value = VideoMetadata(80000, [], "Latest", "Creator")
        self.repair()
        latest = self.library.get(self.feed.id).collection.episodes[0]
        older = replace(
            latest, watch_description="Older", chapters=[{"startTime": 0, "title": "Old"}]
        )
        self.fetch.return_value = replace(self.data, episodes=[older])
        with patch("acousmaton.dates.time.time", return_value=latest.metadata_checked - 3600):
            self.library.add("@older", actor=self.owner)
        self.fetch.return_value = self.data
        added, _ = self.library.add("@added", actor=self.owner)
        self.repair()
        self.lookup.assert_called_once()
        for feed in (self.feed, added):
            ep = self.library.get(feed.id).collection.episodes[0]
            self.assertEqual(ep, latest)
            self.assertEqual(ep.metadata_checked, latest.metadata_checked)

    def prepare_paused_snapshot(self):
        """The newest playlist snapshot belongs to a paused user with older watch details."""
        accounts = Accounts(self.path)
        code, _ = accounts.invite(self.owner, {})
        member = accounts.register("listener", "test-password", invitation=code)
        paused, _ = self.library.add("@test", 1, actor=member)
        other, _ = self.library.add("@other", actor=self.owner)
        self.lookup.return_value = VideoMetadata(80000, [], "Original", "First")
        self.repair()
        clock = self.enterContext(patch("acousmaton.dates.time.time", return_value=paused.due))
        self.library.refresh_due()
        accounts.update(self.owner, member.id, {"enabled": False}, expected={"enabled": True})
        clock.return_value += 60
        self.library.refresh(other.id, actor=self.owner)
        chapters = [{"startTime": 0, "title": "New"}]
        self.lookup.return_value = VideoMetadata(80000, chapters, "Revised", "Second")
        self.repair()
        latest = self.library.get(self.feed.id).collection.episodes[0]
        self.assertEqual(latest.chapters, chapters)
        return clock, latest, member

    def test_scheduled_refresh_uses_latest_check_even_if_paused_snapshot_has_higher_id(self):
        clock, latest, _ = self.prepare_paused_snapshot()
        clock.return_value = self.feed.due
        self.library.refresh_due()
        self.repair()
        ep = self.library.get(self.feed.id).collection.episodes[0]
        self.assertEqual(ep, latest)
        self.assertEqual(ep.metadata_checked, latest.metadata_checked)
        self.assertEqual(self.lookup.call_count, 2)

    def test_subscribe_reuses_active_snapshot_and_reenabled_owner_catches_up(self):
        _, latest, paused = self.prepare_paused_snapshot()
        accounts = Accounts(self.path)
        code, _ = accounts.invite(self.owner, {})
        member = accounts.register("newcomer", "test-password", invitation=code)
        self.fetch.reset_mock()
        added, _ = self.library.add("@test", actor=member)
        self.assertEqual(added.collection.episodes, [latest])
        self.assertNotEqual(added.slug, self.feed.slug)
        self.fetch.assert_not_called()
        accounts.update(self.owner, paused.id, {"enabled": True}, expected={"enabled": False})
        self.repair()
        for feed in self.library.all():
            self.assertEqual(self.library.get(feed.id).collection.episodes, [latest])
        self.assertEqual(self.lookup.call_count, 2)

    def test_manual_recheck_survives_failure_scheduled_refresh_and_restart(self):
        clock, latest, _ = self.prepare_paused_snapshot()
        clock.return_value += 10
        refreshed = self.library.refresh(self.feed.id, actor=self.owner)
        self.lookup.return_value = VideoMetadata()
        with patch("acousmaton.dates.time.monotonic", return_value=100) as retry:
            self.repair()
            clock.return_value += 60
            retry.return_value += 60
            self.repair()
            clock.return_value = refreshed.due
            retry.return_value += 3540
            self.library.refresh_due()
            self.repair()
        self.assertEqual(self.lookup.call_count, 4)
        self.library = Library(self.path, self.fetch)
        saved = self.library.get(self.feed.id).collection.episodes[0]
        self.assertEqual(saved, latest)
        self.assertEqual(saved.metadata_checked, latest.metadata_checked)
        self.retry.clear()
        self.lookup.return_value = VideoMetadata(90000, [], "", "Third")
        self.repair()
        self.repair()
        self.assertEqual(self.lookup.call_count, 5)
        updated = self.library.get(self.feed.id).collection.episodes[0]
        self.assertEqual(updated.published, latest.published)
        self.assertEqual((updated.chapters, updated.watch_description), ([], ""))
        self.assertEqual(updated.metadata_checked, clock.return_value)

    def test_manual_recheck_in_same_second_clears_request_even_if_nothing_changed(self):
        with patch("acousmaton.dates.time.time", return_value=self.feed.checked):
            self.lookup.return_value = VideoMetadata(80000, [], "Original")
            self.repair()
            self.library.refresh(self.feed.id, actor=self.owner)
            self.repair()
            self.repair()
        self.assertEqual(self.lookup.call_count, 2)

    def test_manual_refresh_during_a_batch_keeps_requests_newer_than_the_lookup(self):
        other = replace(self.episode, id="abcdefghij2")
        self.fetch.return_value = replace(self.data, episodes=[self.episode, other])
        self.library.refresh(self.feed.id, actor=self.owner)

        def lookup(key):
            if key == other.id:
                # Both lookups started before this refresh. Neither should clear it.
                self.library.refresh(self.feed.id, actor=self.owner)
            return VideoMetadata(80000, [], "Before")

        with patch("acousmaton.dates.time.time", return_value=self.feed.checked):
            self.lookup.side_effect = lookup
            self.repair()
            self.lookup.side_effect = None
            self.lookup.return_value = VideoMetadata(80000, [], "After")
            self.repair()
            self.repair()
        self.assertEqual(self.lookup.call_count, 4)
        saved = self.library.get(self.feed.id).collection.episodes
        self.assertEqual([ep.watch_description for ep in saved], ["After", "After"])

    def test_overlapping_snapshots_keep_one_pending_metadata_record_per_video(self):
        for n in range(8):
            self.library.add(f"@playlist{n}", actor=self.owner)
        self.lookup.return_value = VideoMetadata(None, [], "A long description" * 200)
        self.repair()
        pending = dates._pending(self.path)
        self.assertEqual(list(pending), [self.episode.id])
        video = pending[self.episode.id]
        self.assertEqual(video.info.watch_description, self.lookup.return_value.watch_description)
        self.assertCountEqual(video.sources, [feed.url for feed in self.library.all()])

    def test_unusable_playlist_chapters_do_not_clear_verified_markers(self):
        markers = [{"startTime": 0, "title": "Intro"}]
        self.lookup.return_value = VideoMetadata(80000, markers, "")
        self.repair()
        for raw in (
            [],
            [{"start_time": 0, "title": None}],
            1,
            [{"start_time": 0, "title": "Flat"}],
        ):
            with self.subTest(raw=raw):
                entry = {"id": self.episode.id, "title": "Video", "chapters": raw}
                self.fetch.return_value = parse_collection({"entries": [entry]}, playlist=True)
                self.feed = self.scheduled_refresh()
                self.assertEqual(self.feed.collection.episodes[0].chapters, markers)
                self.repair()
        self.lookup.assert_called_once()

    def test_expired_details_survive_failed_lookup_and_retry(self):
        markers = [{"title": "Intro", "startTime": 0}]
        self.lookup.return_value = VideoMetadata(80000, markers, "Original", "Author")
        self.repair()
        before = self.scheduled_refresh()
        cutoff = before.collection.episodes[0].metadata_checked + dates.METADATA_TTL
        with (
            patch("acousmaton.dates.time.time", return_value=cutoff - 1) as clock,
            patch("acousmaton.dates.time.monotonic", return_value=10) as retry,
        ):
            self.repair()
            self.lookup.assert_called_once()
            clock.return_value = cutoff
            self.lookup.return_value = VideoMetadata()
            self.repair()
            self.repair()
            self.assertEqual(self.lookup.call_count, 2)
            self.assertEqual(self.library.get(self.feed.id), before)
            self.lookup.return_value = VideoMetadata(80000, [], "Revised", "Author")
            retry.return_value += 60
            self.repair()
            self.repair()
        self.assertEqual(self.lookup.call_count, 3)
        after = self.library.get(self.feed.id)
        self.assertEqual(after.collection.episodes[0].watch_description, "Revised")
        self.assertEqual(after.collection.episodes[0].chapters, [])
        self.assertEqual(after.collection.dates_updated, cutoff)

    def test_unchanged_recheck_extends_cache_without_changing_rss(self):
        self.lookup.return_value = VideoMetadata(80000, [], "Notes")
        self.repair()
        before = self.library.get(self.feed.id).collection
        cutoff = before.episodes[0].metadata_checked + dates.METADATA_TTL
        with patch("acousmaton.dates.time.time", return_value=cutoff):
            self.repair()
            self.repair()
        after = self.library.get(self.feed.id).collection
        self.assertEqual(self.lookup.call_count, 2)
        self.assertEqual(after.episodes[0].metadata_checked, cutoff)
        self.assertEqual(after, before)

    def test_atom_supersedes_estimate_and_supplies_same_video_on_another_feed(self):
        second, _ = self.library.add("@other", actor=self.owner)
        exact = replace(
            self.episode, published=85000, published_exact=True, chapters=[], watch_description=""
        )
        self.fetch.return_value = replace(self.data, episodes=[exact])
        self.assertEqual(
            self.library.refresh(self.feed.id, actor=self.owner).collection.episodes, [exact]
        )
        self.repair()
        self.lookup.assert_not_called()
        self.assertEqual(self.library.get(second.id).collection.episodes, [exact])
        self.fetch.return_value = self.data
        self.assertEqual(
            self.library.refresh(second.id, actor=self.owner).collection.episodes, [exact]
        )

    def test_failure_preserves_dates_and_backs_off_without_blocking_verified_dates(self):
        self.lookup.side_effect = [VideoMetadata(), VideoMetadata(), VideoMetadata(84000, [], "")]
        with patch("acousmaton.dates.time.monotonic", return_value=10) as clock:
            self.repair()
            self.repair()
            self.assertEqual(self.lookup.call_count, 1)
            clock.return_value += 60
            self.repair()
            clock.return_value += 90
            self.repair()
            self.assertEqual(self.lookup.call_count, 2)
            self.assertEqual(self.library.get(self.feed.id), self.feed)
            clock.return_value += 3600
            self.repair()
            self.assertEqual(self.library.get(self.feed.id).collection.episodes[0].published, 84000)

    def test_share_atom_date_during_backoff_then_retry_only_missing_chapters(self):
        chapters = [{"startTime": 0, "title": "Start"}]
        self.lookup.side_effect = [VideoMetadata(), VideoMetadata(80000, chapters, "")]
        with patch("acousmaton.dates.time.monotonic", return_value=10) as clock:
            self.repair()
            exact = replace(self.episode, published=85000, published_exact=True)
            self.fetch.return_value = replace(self.data, episodes=[exact])
            second, _ = self.library.add("@other", actor=self.owner)
            self.repair()
            self.assertEqual(self.lookup.call_count, 1)
            self.assertEqual(self.library.get(self.feed.id).collection.episodes, [exact])
            clock.return_value += 60
            self.repair()
            self.assertEqual(self.lookup.call_count, 2)
            for feed in (self.feed, second):
                self.assertEqual(
                    self.library.get(feed.id).collection.episodes,
                    [replace(exact, chapters=chapters, watch_description="")],
                )

    def test_shared_missing_date_does_not_renew_checks_or_write_on_failure_or_backoff(self):
        second, _ = self.library.add("@other", actor=self.owner)
        self.lookup.side_effect = [VideoMetadata(None, [], "Notes"), VideoMetadata()]
        checked = self.feed.checked
        with (
            patch("acousmaton.dates.time.time", return_value=checked) as clock,
            patch("acousmaton.dates.time.monotonic", return_value=10) as retry,
        ):
            self.repair()
            with patch("acousmaton.dates.connect", wraps=connect) as connections:
                for elapsed in (30, 60, 90):
                    clock.return_value = checked + elapsed
                    retry.return_value = 10 + elapsed
                    self.repair()
        self.assertEqual(self.lookup.call_count, 2)
        for feed in (self.feed, second):
            ep = self.library.get(feed.id).collection.episodes[0]
            self.assertEqual(ep.metadata_checked, checked)
            self.assertFalse(ep.published_exact)
        self.assertFalse(any(call.kwargs.get("write") for call in connections.call_args_list))

    def test_deleting_during_network_lookup_does_not_recreate_data(self):
        def remove(_):
            self.library.remove(self.feed.id, actor=self.owner)
            return VideoMetadata(5000, [])

        self.lookup.side_effect = remove
        self.repair()
        self.assertEqual(self.library.all(), [])
        with connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM snapshots").fetchone()[0], 0)

    def test_scheduled_refresh_during_lookup_keeps_result_and_new_atom_date(self):
        chapters = [{"startTime": 0, "title": "Start"}]

        def refresh(_):
            updated = replace(self.episode, title="Renamed", published=85000, published_exact=True)
            self.fetch.return_value = replace(self.data, episodes=[updated])
            self.scheduled_refresh()
            return VideoMetadata(80000, chapters, "Notes", "Creator")

        self.lookup.side_effect = refresh
        self.repair()
        self.repair()
        self.lookup.assert_called_once_with(self.episode.id)
        ep = self.library.get(self.feed.id).collection.episodes[0]
        self.assertEqual(ep.title, "Renamed")
        self.assertEqual(ep.published, 85000)
        self.assertEqual(ep.chapters, chapters)
        self.assertEqual((ep.watch_description, ep.author), ("Notes", "Creator"))

    def test_lookup_does_not_update_replacement_video(self):
        replacement = replace(self.episode, id="abcdefghij2", title="New")

        def refresh(_):
            self.fetch.return_value = replace(self.data, episodes=[replacement])
            self.scheduled_refresh()
            return VideoMetadata(80000, [], "Old notes", "Creator")

        self.lookup.side_effect = refresh
        self.repair()
        self.assertEqual(self.library.get(self.feed.id).collection.episodes, [replacement])

    def test_disabling_an_owner_during_lookup_skips_their_snapshot(self):
        accounts = Accounts(self.path)
        code, _ = accounts.invite(self.owner, {})
        member = accounts.register("listener", "test-password", invitation=code)
        other, _ = self.library.add("@other", actor=member)

        def disable(_):
            accounts.update(self.owner, member.id, {"enabled": False}, expected={"enabled": True})
            return VideoMetadata(80000, [], "Notes", "Creator")

        self.lookup.side_effect = disable
        self.repair()
        self.lookup.assert_called_once()
        self.assertEqual(self.library.get(other.id).collection, other.collection)
        self.assertEqual(
            self.library.get(self.feed.id).collection.episodes[0].watch_description, "Notes"
        )

    def test_large_import_runs_in_batches_and_skips_removed_episodes(self):
        self.fetch.return_value = replace(
            self.data,
            episodes=[replace(self.episode, id=f"abcdefghij{n}") for n in range(10)],
        )
        self.library.refresh(self.feed.id, actor=self.owner)
        self.lookup.return_value = VideoMetadata(80000, [], "")
        self.assertTrue(self.repair())
        self.assertEqual(self.lookup.call_count, 8)
        self.library.remove(self.feed.id, actor=self.owner)
        self.assertFalse(self.repair())
        self.assertEqual(self.lookup.call_count, 8)
