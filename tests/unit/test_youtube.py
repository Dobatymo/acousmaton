import gzip
import json
import unittest
from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import patch

from acousmaton.youtube import (
    ORIGIN,
    SourceError,
    VideoMetadata,
    fetch,
    normalize_url,
    parse_collection,
    watch_metadata,
)


class YouTubeTests(unittest.TestCase):
    def test_canonical_channel_and_playlist_links(self):
        for source, path in {
            "@NASA": "@NASA/videos",
            "youtube.com/@NASA?si=ignore": "@NASA/videos",
            "http://m.youtube.com/user/A/shorts/": "user/A/shorts",
            "https://youtube.com/c/History": "c/History/videos",
            "youtube.com/channel/UC123/streams": "channel/UC123/streams",
            "youtube.com/@Gr%C3%BCn": "@Gr%C3%BCn/videos",
            "youtube.com/playlist?list=PL_1&si=x": "playlist?list=PL_1",
            "https://music.youtube.com/watch?v=abc&list=PL_1": "playlist?list=PL_1",
            "youtu.be/xyz?list=PL_1": "playlist?list=PL_1",
        }.items():
            with self.subTest(source=source):
                normalized = normalize_url(source)
                self.assertEqual(normalized, f"{ORIGIN}/{path}")
                self.assertEqual(normalize_url(normalized), normalized)

    def test_reject_non_collections_and_untrusted_hosts(self):
        for source in (
            None,
            12,
            "",
            "file:///a",
            "example.com/@x",
            "youtube.com@evil.test/@x",
            "youtube.com/playlist?list=../../",
            "https://youtu.be/abc",
            "https://youtube.com/",
            "youtube.com/watch?v=abc",
            "youtube.com/@x/../videos",
            "youtube.com/user/%2Fetc",
            "http://[",
            "youtube.com:8000/@example",
            "https://youtube.com.evil.org/@abc",
        ):
            with self.subTest(source=source), self.assertRaises(ValueError):
                normalize_url(source)

    def test_metadata_skips_duplicates_and_unavailable_videos(self):
        entry = {"id": "AbcDefg_-01", "title": "Listen", "duration": 60, "timestamp": 120}
        info = {
            "channel": "Owner",
            "title": "Playlist",
            "thumbnails": [{"url": "http://invalid/"}],
            "entries": [
                None,
                entry,
                entry,
                dict(entry, id="invalid"),
                dict(entry, id="abcdefghijk", live_status="is_live"),
                dict(entry, id="abcdefghijl", live_status="is_upcoming"),
                dict(entry, id="abcdefghijm", availability="private"),
                dict(entry, id="abcdefghijn", title="[Deleted video]"),
            ],
        }
        result = parse_collection(info, playlist=True)
        self.assertEqual(result.title, "Playlist")
        self.assertFalse(result.artwork)
        self.assertEqual(len(result.episodes), 1)
        self.assertEqual(result.episodes[0].published, 120)
        self.assertEqual(parse_collection(info, playlist=False).title, "Owner")

    def test_empty_collection_does_not_replace_a_feed(self):
        with self.assertRaises(SourceError):
            parse_collection({"entries": []}, playlist=False)

    def test_collection_keeps_only_titled_ordered_chapters(self):
        entry = {
            "id": "abcdefghijk",
            "title": "Video",
            "chapters": [
                {"start_time": 0, "title": " Intro ", "end_time": 12},
                {"start_time": -1, "title": "Invalid"},
                {"start_time": float("nan"), "title": "Invalid"},
                {"start_time": 12.5, "title": "Café"},
                {"start_time": 12.5, "title": "Duplicate"},
                {"start_time": 13, "title": " "},
                None,
            ],
        }
        result = parse_collection({"entries": [entry]}, playlist=True)
        self.assertEqual(
            result.episodes[0].chapters,
            [{"startTime": 0, "title": "Intro"}, {"startTime": 12.5, "title": "Café"}],
        )

    @patch("acousmaton.youtube.urlopen")
    @patch("acousmaton.youtube.yt_dlp.YoutubeDL")
    def test_atom_matches_by_video_id_and_uses_published_not_updated(self, ydl, open_url):
        ydl.return_value.__enter__.return_value.extract_info.return_value = {
            "channel_id": "UC123",
            "id": "PL456",
            "entries": [
                {"id": "abcdefghijk", "title": "First", "timestamp": 100},
                {"id": "abcdefghijl", "title": "Second", "timestamp": 100},
            ],
        }
        atom = b"""<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
            <entry><yt:videoId>other000000</yt:videoId>
            <published>2026-12-25T00:00:00Z</published></entry>
            <entry><yt:videoId>abcdefghijl</yt:videoId>
            <published>2026-12-20T08:43:47Z</published>
            <updated>2026-12-29T14:50:49Z</updated></entry>
            <entry><yt:videoId>abcdefghijk</yt:videoId>
            <published>unknown</published></entry></feed>"""
        for source, query in (
            ("@test", "channel_id=UC123"),
            ("youtube.com/playlist?list=PL456", "playlist_id=PL456"),
        ):
            open_url.return_value = BytesIO(atom)
            result = fetch(normalize_url(source))
            open_url.assert_called_with(f"{ORIGIN}/feeds/videos.xml?{query}", timeout=5)
            first, second = result.episodes
            self.assertFalse(first.published_exact)
            self.assertEqual(first.published, 100)
            self.assertTrue(second.published_exact)
            expected = datetime(2026, 12, 20, 8, 43, 47, tzinfo=UTC)
            self.assertEqual(second.published, expected.timestamp())

        open_url.side_effect = [TimeoutError(), BytesIO(b"not XML")]
        for _ in range(2):
            episodes = fetch(normalize_url("@test")).episodes
            self.assertEqual([ep.published for ep in episodes], [100, 100])
            self.assertFalse(any(ep.published_exact for ep in episodes))

    @patch("acousmaton.youtube.urlopen")
    def test_watch_page_uses_timezone_and_publication_instead_of_upload(self, open_url):
        link = b'<link rel="canonical" href="https://www.youtube.com/watch?v=abcdefghijk">'
        meta = b'<meta itemprop="datePublished" content="2025-01-02T05:52:26-08:00">'
        for tags in (meta, b'{"publishDate":"2025-01-02T14:52:26+01:00"}'):
            page = link + b'<meta itemprop="uploadDate" content="2024-12-18T14:00:00Z">' + tags
            open_url.return_value = BytesIO(gzip.compress(page))
            open_url.return_value.headers = {"Content-Encoding": "gzip"}
            expected = datetime(2025, 1, 2, 13, 52, 26, tzinfo=UTC)
            self.assertEqual(watch_metadata("abcdefghijk"), VideoMetadata(expected.timestamp()))
        for page in (meta, link, link + b'{"publishDate":"2025-01-02"}'):
            open_url.return_value = BytesIO(page)
            open_url.return_value.headers = {}
            self.assertEqual(watch_metadata("abcdefghijk"), VideoMetadata())
        open_url.side_effect = TimeoutError()
        self.assertEqual(watch_metadata("abcdefghijk"), VideoMetadata())
        open_url.reset_mock()
        self.assertEqual(watch_metadata("../bad?id=1"), VideoMetadata())
        open_url.assert_not_called()

    @patch("acousmaton.youtube.urlopen")
    def test_watch_details_require_matching_video(self, open_url):
        for video in ("abcdefghijk", "wrongvideo1"):
            details = {"videoId": video, "shortDescription": "A\nB", "author": "Creator"}
            page = '<link href="https://www.youtube.com/watch?v=abcdefghijk">'
            page += "var ytInitialPlayerResponse = " + json.dumps({"videoDetails": details}) + ";"
            open_url.return_value = BytesIO(page.encode())
            open_url.return_value.headers = {}
            result = watch_metadata("abcdefghijk")
            if video == "abcdefghijk":
                self.assertEqual(result.watch_description, "A\nB")
                self.assertEqual(result.author, "Creator")
            else:
                self.assertEqual(result, VideoMetadata())

    @patch("acousmaton.youtube.urlopen")
    def test_incomplete_watch_page_does_not_confirm_chapter_removal(self, open_url):
        details = {"videoId": "abcdefghijk", "shortDescription": ""}
        watch = {"contents": {"twoColumnWatchNextResults": {"results": {}}}}
        error = {"alerts": [{"message": "Try again later"}]}
        for status, data, expected in (
            ("ERROR", watch, None),
            ("LOGIN_REQUIRED", error, None),
            ("OK", error, None),
            ("OK", watch, []),
        ):
            with self.subTest(status=status, data=data):
                player = {"videoDetails": details, "playabilityStatus": {"status": status}}
                page = (
                    '<link href="https://www.youtube.com/watch?v=abcdefghijk">'
                    f"var ytInitialPlayerResponse = {json.dumps(player)};"
                    f"var ytInitialData = {json.dumps(data)};"
                )
                open_url.return_value = BytesIO(page.encode())
                open_url.return_value.headers = {}
                self.assertEqual(watch_metadata("abcdefghijk").chapters, expected)

    @patch("acousmaton.youtube.urlopen")
    def test_watch_page_chapters_from_player_markers(self, open_url):
        def read(markers):
            bar = {"multiMarkersPlayerBarRenderer": {"markersMap": markers}}
            data = {"playerBar": bar}
            for key in (
                "decoratedPlayerBarRenderer",
                "decoratedPlayerBarRenderer",
                "playerOverlayRenderer",
                "playerOverlays",
            ):
                data = {key: data}
            page = (
                '<link href="https://www.youtube.com/watch?v=abcdefghijk">'
                '<meta itemprop="datePublished" content="2025-01-02T13:52:26Z">'
                'var ytInitialPlayerResponse = {"videoDetails":{"videoId":"abcdefghijk"},'
                '"playabilityStatus":{"status":"OK"}};'
                f"<script>var ytInitialData = {json.dumps(data)};</script>"
            )
            open_url.return_value = BytesIO(page.encode())
            open_url.return_value.headers = {}
            return watch_metadata("abcdefghijk")

        heatmap = {"key": "HEATSEEKER", "value": {"heatmap": {}}}
        self.assertEqual(read([heatmap]).chapters, [])
        self.assertIsNone(read([{"value": {"chapters": "broken"}}]).chapters)
        self.assertIsNone(read([{"value": {"chapters": [{"broken": True}]}}]).chapters)
        chapters = [
            {"chapterRenderer": {"timeRangeStartMillis": t, "title": {"simpleText": title}}}
            for t, title in [(0, "Intro"), (12250, "Q&A"), (90000, "Closing")]
        ]
        for value in ({}, {"chapters": None}, {"chapters": {}}, {"chapters": [chapters[0], {}]}):
            with self.subTest(value=value):
                incomplete = {"key": "DESCRIPTION_CHAPTERS", "value": value}
                self.assertIsNone(read([heatmap, incomplete]).chapters)
        cleared = {"key": "DESCRIPTION_CHAPTERS", "value": {"chapters": []}}
        self.assertEqual(read([heatmap, cleared]).chapters, [])
        self.assertEqual(read([{"key": "HEATSEEKER"}, cleared]).chapters, [])
        for source in ("DESCRIPTION_CHAPTERS", "AUTO_CHAPTERS"):
            result = read([heatmap, {"key": source, "value": {"chapters": chapters}}])
            self.assertEqual(result.published, 1735825946)
            self.assertEqual(
                result.chapters,
                [
                    {"startTime": 0, "title": "Intro"},
                    {"startTime": 12.25, "title": "Q&A"},
                    {"startTime": 90, "title": "Closing"},
                ],
            )

    @patch("acousmaton.youtube.yt_dlp.YoutubeDL")
    def test_only_requests_flat_metadata(self, ydl):
        extract = ydl.return_value.__enter__.return_value.extract_info
        extract.return_value = {"entries": [{"id": "abcde123456", "title": "Test"}]}
        for source, limit in (("@nasa", 50), ("youtube.com/playlist?list=PLabc", None)):
            url = normalize_url(source)
            fetch(url)
            extract.assert_called_with(url, download=False)
            options = ydl.call_args.args[0]
            self.assertEqual(options["playlistend"], limit)
            self.assertEqual(options["extract_flat"], "in_playlist")
