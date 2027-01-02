"""Exercise real HTTP, SQLite and FFmpeg with deterministic offline YouTube substitutes."""

import json
import subprocess
import tempfile
import threading
import unittest
from dataclasses import replace
from email.utils import parsedate_to_datetime
from http.client import HTTPConnection
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from imageio_ffmpeg import get_ffmpeg_exe
from mutagen.id3 import ID3, CTOCFlags
from werkzeug.serving import WSGIRequestHandler, make_server

from acousmaton import dates
from acousmaton.audio import AudioCache, encode
from acousmaton.library import Library
from acousmaton.web import create_app
from acousmaton.youtube import Collection, Episode, SourceError, VideoMetadata

PUBLIC = "http://podcast.example.org:8080"
NS = {
    "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
    "atom": "http://www.w3.org/2005/Atom",
    "podcast": "https://podcastindex.org/namespace/1.0",
}
CHAPTERS = [
    {"startTime": 0, "title": "Intro"},
    {"startTime": 0.75, "title": "Café & music"},
    {"startTime": 1.5, "title": "Closing"},
]


class QuietHandler(WSGIRequestHandler):
    def log(self, *_):
        pass


class ServerTests(unittest.TestCase):
    def setUp(self):
        db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.db"
        self.ep = Episode(
            "abcdefghijk",
            "Café <one> & two",
            "Sound\x01 and music",
            2,
            1725645363,
            published_exact=False,
        )
        self.data = Collection("A & B", "Author", "Description", "", [self.ep], dates_updated=0)
        self.conversions = 0
        self.library = Library(db, lambda _: self.data)
        self.cache = AudioCache(self.convert)
        app = create_app(self.library, PUBLIC, self.cache)
        self.server = make_server("127.0.0.1", 0, app, request_handler=QuietHandler, threaded=True)
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.local = f"http://127.0.0.1:{self.server.server_port}"
        self.credentials = {"username": "owner", "password": "only-for-tests"}
        self.cookie = ""
        headers, _ = self.http("POST", "/api/setup", self.credentials)
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def convert(self, episode):
        self.conversions += 1
        tone = [
            get_ffmpeg_exe(),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=d=2",
            "-f",
            "wav",
            "pipe:1",
        ]
        yield from encode(tone, episode.duration, traffic=self.cache.traffic)

    def http(self, method, url, body=None, *, guest=False, cookie=None, expected=200, headers=None):
        parts = urlsplit(url)
        host = parts.netloc or (urlsplit(PUBLIC).netloc if guest else urlsplit(self.local).netloc)
        options = {"Host": host, "Content-Type": "application/json", **(headers or {})}
        if cookie is None and host == urlsplit(self.local).netloc and not guest:
            cookie = self.cookie
        if cookie:
            options["Cookie"] = cookie
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            path = parts.path + ("?" + parts.query if parts.query else "")
            client.request(method, path, json.dumps(body) if body is not None else None, options)
            response = client.getresponse()
            data = response.read()
            self.assertEqual(response.status, expected, (url, data[:200]))
            if response.getheader("Content-Type", "").startswith("application/json") and data:
                data = json.loads(data)
            return response.headers, data
        finally:
            client.close()

    def add(self):
        _, feed = self.http("POST", "/api/feeds", {"url": "@example"}, expected=201)
        self.assertEqual(feed["interval"], 60)
        self.assertFalse(feed["public"])
        self.assertTrue(feed["feed_url"].startswith(self.local + "/feeds/"))
        self.assertTrue(feed["external_url"].startswith(PUBLIC + "/feeds/"))
        return feed

    def test_identical_refresh_preserves_rss_and_real_edits_invalidate_it(self):
        feed = self.add()
        url = feed["feed_url"]
        headers, original = self.http("GET", url)
        conditional = {"If-None-Match": headers["ETag"]}
        with patch("acousmaton.library.time.time", return_value=feed["due"]) as clock:
            self.library.refresh_due()
            self.http("GET", url, headers=conditional, expected=304)
            self.assertEqual(self.http("GET", url)[1], original)
            self.assertGreater(self.library.get(feed["id"]).due, feed["due"])
            clock.return_value += 30
            self.http("POST", f"/api/feeds/{feed['id']}/refresh", {})
            self.http("HEAD", url, headers=conditional, expected=304)
            self.data = replace(self.data, title="New title")
            clock.return_value += 3600
            self.library.refresh_due()
            updated, body = self.http("GET", url, headers=conditional)
            self.assertNotEqual(headers["ETag"], updated["ETag"])
            self.assertEqual(ET.fromstring(body).findtext("channel/title"), "New title")

    def test_correcting_publication_dates_invalidates_rss_without_changing_links(self):
        feed = self.add()
        url = feed["feed_url"]
        headers, body = self.http("GET", url)
        old = ET.fromstring(body).find("channel/item")
        with patch("acousmaton.youtube.watch_metadata", return_value=VideoMetadata(1735825946, [])):
            dates.repair(self.library.path, threading.Event(), {})
        _, body = self.http("GET", url, headers={"If-None-Match": headers["ETag"]})
        item = ET.fromstring(body).find("channel/item")
        self.assertEqual(item.findtext("pubDate"), "Thu, 02 Jan 2025 13:52:26 +0000")
        self.assertEqual(item.findtext("guid"), old.findtext("guid"))
        self.assertEqual(item.find("enclosure").attrib, old.find("enclosure").attrib)
        self.assertIsNone(item.find("podcast:chapters", NS))

    def test_chapters_update_existing_feed_without_changing_identity_or_date(self):
        self.data = replace(self.data, episodes=[replace(self.ep, published_exact=True)])
        feed = self.add()
        url = feed["feed_url"]
        headers, body = self.http("GET", url)
        old = ET.fromstring(body).find("channel/item")
        self.assertIsNone(old.find("podcast:chapters", NS))
        slug = self.library.get(feed["id"]).slug
        link = f"{self.local}/chapters/{slug}/{self.ep.id}.json"
        self.http("GET", link, expected=404, guest=True)
        with patch("acousmaton.youtube.watch_metadata", return_value=VideoMetadata(None, CHAPTERS)):
            dates.repair(self.library.path, threading.Event(), {})
        _, body = self.http("GET", url, headers={"If-None-Match": headers["ETag"]})
        item = ET.fromstring(body).find("channel/item")
        self.assertEqual(item.findtext("pubDate"), old.findtext("pubDate"))
        self.assertEqual(item.findtext("guid"), old.findtext("guid"))
        original = old.find("enclosure")
        tagged = item.find("enclosure")
        self.assertTrue(tagged.get("url").startswith(original.get("url") + "?chapters="))
        self.assertGreater(int(tagged.get("length")), int(original.get("length")))
        self.assertEqual(
            item.find("podcast:chapters", NS).attrib,
            {"url": link, "type": "application/json+chapters"},
        )
        headers, doc = self.http("GET", link, guest=True)
        self.assertEqual(headers["Content-Type"], "application/json+chapters")
        self.assertIn("private", headers["Cache-Control"])
        self.assertEqual(doc, {"version": "1.2.0", "chapters": CHAPTERS})
        self.http("GET", link, guest=True, headers={"If-None-Match": headers["ETag"]}, expected=304)
        self.http("GET", link.replace(self.ep.id, "abcdefghijl"), expected=404)
        self.http("GET", link.replace(slug, feed["id"]), expected=404)
        self.assertEqual(self.conversions, 0)

    def test_mp3_chapters_survive_streaming_seeking_and_cached_untagged_audio(self):
        self.data = replace(self.data, episodes=[replace(self.ep, chapters=CHAPTERS)])
        _, xml = self.http("GET", self.add()["external_url"])
        enclosure = ET.fromstring(xml).find("channel/item/enclosure")
        url = enclosure.get("url")
        size = int(enclosure.get("length"))
        head, _ = self.http("HEAD", url)
        self.assertEqual(int(head["Content-Length"]), size)
        _, probe = self.http("GET", url, headers={"Range": "bytes=0-9"}, expected=206)
        self.assertTrue(probe.startswith(b"ID3\x03"))
        self.assertEqual(self.conversions, 0)
        _, raw = self.http("GET", url.partition("?")[0])
        self.assertTrue(raw.startswith(b"\xff\xfb"))
        _, audio = self.http("GET", url)
        self.assertEqual(len(audio), size)
        tags = ID3(BytesIO(audio))
        self.assertEqual(audio[tags.size :], raw)
        toc = tags["CTOC:toc"]
        self.assertEqual(toc.flags, CTOCFlags.TOP_LEVEL | CTOCFlags.ORDERED)
        chapters = [tags["CHAP:" + key] for key in toc.child_element_ids]
        self.assertEqual([c.start_time for c in chapters], [0, 750, 1500])
        self.assertEqual([c.end_time for c in chapters], [750, 1500, 2000])
        self.assertEqual(
            [str(c.sub_frames["TIT2"]) for c in chapters], [c["title"] for c in CHAPTERS]
        )
        for start, end in [
            (0, tags.size),
            (tags.size - 3, tags.size + 7),
            (tags.size, tags.size + 512),
            (size - 10, size),
        ]:
            headers, part = self.http(
                "GET", url, headers={"Range": f"bytes={start}-{end - 1}"}, expected=206
            )
            self.assertEqual(headers["Content-Range"], f"bytes {start}-{end - 1}/{size}")
            self.assertEqual(part, audio[start:end])
        self.assertEqual(self.conversions, 1)
        decoded = subprocess.run(
            [
                get_ffmpeg_exe(),
                "-hide_banner",
                "-xerror",
                "-i",
                "pipe:0",
                "-map_chapters",
                "-1",
                "-f",
                "null",
                "-",
            ],
            input=audio,
            capture_output=True,
            check=True,
            timeout=10,
        )
        self.assertEqual(decoded.stderr.count(b"Chapter #"), len(CHAPTERS))
        self.assertLess(decoded.stderr.index(b"Caf"), decoded.stderr.index(b"Closing"))

    def test_duration_changes_filter_chapters_consistently_without_losing_source_markers(self):
        markers = [
            {"startTime": 1, "title": "Main"},
            {"startTime": 1.0001, "title": "Same millisecond"},
            {"startTime": 1.5, "title": "End"},
            {"startTime": 1.9999, "title": "Rounds to the end"},
            {"startTime": 2, "title": "Outside"},
        ]
        self.data = replace(self.data, episodes=[replace(self.ep, chapters=markers)])
        feed = self.add()

        def item():
            _, xml = self.http("GET", feed["feed_url"])
            return ET.fromstring(xml).find("channel/item")

        before = item()
        link = before.find("podcast:chapters", NS).get("url")
        url = before.find("enclosure").get("url")
        _, doc = self.http("GET", link)
        self.assertEqual(doc["chapters"], [markers[0], markers[2]])
        _, audio = self.http("GET", url)
        frames = ID3(BytesIO(audio)).getall("CHAP")
        self.assertEqual([frame.start_time for frame in frames], [1000, 1500])

        for duration in (1, 0, 2):
            self.data = replace(self.data, episodes=[replace(self.ep, duration=duration)])
            self.http("POST", f"/api/feeds/{feed['id']}/refresh", {})
            current = item()
            if duration == 1:
                self.assertIsNone(current.find("podcast:chapters", NS))
                self.assertNotIn("?", current.find("enclosure").get("url"))
                self.http("GET", link, expected=404)
                self.http("HEAD", url, expected=410)
            else:
                self.assertEqual(current.find("podcast:chapters", NS).get("url"), link)
                _, doc = self.http("GET", link)
                expected = [markers[0], markers[2]]
                if not duration:
                    expected.append({"startTime": 2, "title": "Rounds to the end"})
                self.assertEqual(doc["chapters"], expected)

    def test_chapter_edits_cannot_splice_different_mp3_ranges(self):
        def item():
            _, xml = self.http("GET", feed["external_url"])
            return ET.fromstring(xml).find("channel/item")

        self.data = replace(self.data, episodes=[replace(self.ep, chapters=CHAPTERS)])
        feed = self.add()
        first = item()
        url = first.find("enclosure").get("url")
        plain = url.partition("?")[0]
        for invalid in (plain + "?chapters=1", plain + "?chapters=", url + "&chapters=1"):
            with self.subTest(invalid=invalid):
                self.http("HEAD", invalid, expected=410)
                self.http("GET", invalid, expected=410)
                self.http("GET", invalid, headers={"Range": "bytes=1024-"}, expected=410)
        self.assertEqual(self.conversions, 0)
        _, original = self.http("GET", url)
        start = ID3(BytesIO(original)).size + 384
        resume = {"Range": f"bytes={start}-"}
        _, part = self.http("GET", url, headers=resume, expected=206)
        self.assertEqual(part, original[start:])

        # Same-size edits, longer tags and chapter removal all invalidate the old URL.
        for markers in (
            [dict(CHAPTERS[0], title="Start"), *CHAPTERS[1:]],
            [dict(CHAPTERS[0], title="A longer introduction"), *CHAPTERS[1:]],
            [],
        ):
            self.data = replace(self.data, episodes=[replace(self.ep, chapters=markers)])
            self.http("POST", f"/api/feeds/{feed['id']}/refresh", {})
            updated = item()
            self.assertEqual(updated.findtext("guid"), first.findtext("guid"))
            self.http("GET", url, headers=resume, expected=410)
            self.http("HEAD", url, expected=410)
            url = updated.find("enclosure").get("url")
            _, current = self.http("GET", url)
            _, part = self.http("GET", url, headers=resume, expected=206)
            self.assertEqual(part, current[start:])
        self.assertEqual(url, plain)
        self.assertEqual(current, original[ID3(BytesIO(original)).size :])
        self.assertEqual(self.conversions, 1)

    def test_manual_refresh_picks_up_late_chapters_and_removed_description(self):
        feed = self.add()
        url = feed["feed_url"]
        original = VideoMetadata(self.ep.published, [], "Initial notes", "First author")
        updated = VideoMetadata(self.ep.published, CHAPTERS, "", "New author")
        with patch("acousmaton.youtube.watch_metadata", side_effect=[original, updated]):
            dates.repair(self.library.path, threading.Event(), {})
            _, body = self.http("GET", url)
            before = ET.fromstring(body).find("channel/item")
            self.assertEqual(before.findtext("description"), "Initial notes")
            self.assertIsNone(before.find("podcast:chapters", NS))
            self.http("POST", f"/api/feeds/{feed['id']}/refresh", {})
            dates.repair(self.library.path, threading.Event(), {})

        _, body = self.http("GET", url)
        item = ET.fromstring(body).find("channel/item")
        self.assertEqual(item.findtext("guid"), before.findtext("guid"))
        self.assertEqual(item.findtext("pubDate"), before.findtext("pubDate"))
        self.assertEqual(
            item.findtext("description"), self.ep.title + "\n\n" + item.findtext("link")
        )
        self.assertEqual(item.findtext("itunes:author", namespaces=NS), "New author")
        _, doc = self.http("GET", item.find("podcast:chapters", NS).get("url"))
        self.assertEqual(doc["chapters"], CHAPTERS)
        url = item.find("enclosure").get("url")
        _, tag = self.http("GET", url, headers={"Range": "bytes=0-2"}, expected=206)
        self.assertEqual(tag, b"ID3")
        self.assertEqual(self.conversions, 0)

    def test_json_only_feed_preserves_current_versioned_audio(self):
        self.data = replace(self.data, episodes=[replace(self.ep, chapters=CHAPTERS)])
        url = self.add()["external_url"]
        headers, body = self.http("GET", url)
        old = ET.fromstring(body).find("channel/item")
        client = create_app(
            self.library, PUBLIC, self.cache, embed_mp3_chapters=False
        ).test_client()
        with patch("acousmaton.rss.chapter_tag", side_effect=AssertionError):
            response = client.get(url, headers={"If-None-Match": headers["ETag"]})
        self.assertEqual(response.status_code, 200)
        item = ET.fromstring(response.data).find("channel/item")
        self.assertEqual(item.findtext("guid"), old.findtext("guid"))
        link = item.find("podcast:chapters", NS).get("url")
        self.assertEqual(link, old.find("podcast:chapters", NS).get("url"))
        self.assertEqual(json.loads(client.get(link).data)["chapters"], CHAPTERS)
        enclosure = item.find("enclosure")
        tagged = old.find("enclosure").get("url")
        self.assertTrue(tagged.startswith(enclosure.get("url") + "?chapters="))
        plain = client.get(enclosure.get("url")).data
        self.assertTrue(plain.startswith(b"\xff\xfb"))
        self.assertEqual(len(plain), int(enclosure.get("length")))
        probe = client.get(tagged, headers={"Range": "bytes=0-2"})
        self.assertEqual(probe.status_code, 206)
        self.assertEqual(probe.data, b"ID3")

    def test_request_logging_identifies_chapter_fetches_without_private_links(self):
        self.data = replace(self.data, episodes=[replace(self.ep, chapters=CHAPTERS)])
        url = self.add()["external_url"]
        with self.assertNoLogs("acousmaton.web", level="INFO"):
            self.http("GET", url)
        client = create_app(self.library, PUBLIC, self.cache, log_requests=True).test_client()
        with self.assertLogs("acousmaton.web", level="INFO") as captured:
            item = ET.fromstring(client.get(url).data).find("channel/item")
            link = item.find("podcast:chapters", NS).get("url")
            doc = client.get(link + "?private-query", headers={"User-Agent": "Podcasts/secret"})
            client.get(link, headers={"If-None-Match": doc.headers["ETag"]})
            client.get(link.replace(self.ep.id, "invalid-secret"))
            tagged = item.find("enclosure").get("url")
            client.head(tagged)
            client.head(tagged.partition("?")[0], headers={"User-Agent": "AppleCoreMedia/secret"})
        output = "\n".join(captured.output)
        self.assertIn("GET endpoint=xml status=200", output)
        self.assertIn("GET endpoint=chapters status=200", output)
        self.assertIn(f"client=Podcasts video={self.ep.id}", output)
        self.assertIn("GET endpoint=chapters status=304", output)
        self.assertIn("GET endpoint=chapters status=404", output)
        self.assertIn("HEAD endpoint=media status=200", output)
        self.assertIn("mp3=tagged", output)
        self.assertIn(f"client=AppleCoreMedia video={self.ep.id} mp3=plain", output)
        self.assertNotIn(link.split("/")[-2], output)
        self.assertNotIn("private-query", output)
        self.assertNotIn("secret", output)

    def test_dashboard_lifecycle_and_conditional_rss(self):
        self.assertTrue(self.cookie.startswith("acousmaton_session="))
        self.assertIn(b"Create feed", self.http("GET", "/")[1])
        self.assertIn(b"Acousmaton", self.http("GET", "/admin")[1])
        self.assertIn(b"Acousmaton", self.http("GET", "/static/app.js")[1])
        feed = self.add()
        _, duplicate = self.http("POST", "/api/feeds", {"url": "youtube.com/@example/videos"})
        self.assertEqual(duplicate["id"], feed["id"])
        headers, body = self.http("GET", feed["feed_url"])
        self.assertTrue(headers["Content-Type"].startswith("application/rss+xml"))
        self.assertTrue(body.startswith(b'<?xml version="1.0" encoding="UTF-8"?>'))
        channel = ET.fromstring(body).find("channel")
        self.assertEqual(channel.findtext("generator"), "Acousmaton")
        self.assertEqual(channel.findtext("title"), "A & B")
        self.assertEqual(channel.find("atom:link", NS).get("href"), feed["feed_url"])
        self.assertEqual(channel.findtext("itunes:block", namespaces=NS), "Yes")
        item = channel.find("item")
        guid = item.findtext("guid")
        self.assertEqual(guid, f"acousmaton-{feed['id']}-{self.ep.id}")
        self.assertEqual(item.findtext("title"), self.ep.title)
        self.assertEqual(item.findtext("description"), "Sound and music")
        self.assertEqual(
            parsedate_to_datetime(item.findtext("pubDate")).timestamp(), self.ep.published
        )
        self.assertEqual(item.findtext("itunes:duration", namespaces=NS), "2")
        self.http("GET", feed["feed_url"], headers={"If-None-Match": headers["ETag"]}, expected=304)
        self.http("HEAD", feed["feed_url"])
        path = "/api/feeds/" + feed["id"]
        self.http("PATCH", path, {"interval": 15, "expected": {"interval": 60}})
        self.http("POST", path + "/refresh", {})
        xml = ET.fromstring(self.http("GET", feed["feed_url"])[1])
        self.assertEqual(xml.findtext("channel/ttl"), "15")
        self.assertEqual(xml.findtext("channel/item/guid"), guid)
        self.http("DELETE", path, expected=204)
        self.http("GET", feed["feed_url"], expected=404)
        self.assertEqual(self.http("GET", "/api/feeds")[1]["feeds"], [])

    def test_real_stream_head_range_and_decoding(self):
        feed = self.add()
        _, rss = self.http("GET", feed["external_url"])
        enclosure = ET.fromstring(rss).find("channel/item/enclosure")
        url = enclosure.get("url")
        self.assertTrue(url.startswith(PUBLIC + "/audio/"))
        head, empty = self.http("HEAD", url)
        self.assertEqual(empty, b"")
        self.assertEqual(head["Content-Type"], "audio/mpeg")
        self.assertEqual(head["Accept-Ranges"], "bytes")
        self.assertEqual(head["Content-Length"], enclosure.get("length"))
        self.assertEqual(self.conversions, 0)
        self.assertEqual(self.http("GET", "/api/admin/activity")[1]["sent_bytes"], 0)
        partial, start = self.http("GET", url, headers={"Range": "bytes=0-1"}, expected=206)
        self.assertEqual(partial["Content-Range"], "bytes 0-1/" + enclosure.get("length"))
        self.assertEqual(start, b"\xff\xfb")
        _, audio = self.http("GET", url)
        self.assertEqual(len(audio), int(enclosure.get("length")))
        _, seek = self.http("GET", url, headers={"Range": "bytes=99-1222"}, expected=206)
        self.assertEqual(seek, audio[99:1223])
        self.http("GET", url, headers={"Range": "bytes=9999999-"}, expected=416)
        self.http("GET", url.replace(self.ep.id, "invalid"), expected=404)
        self.assertEqual(self.conversions, 1)
        activity = self.http("GET", "/api/admin/activity")[1]
        self.assertEqual(activity["sent_bytes"], len(audio) + len(start) + len(seek))
        self.assertEqual(activity["received_bytes"], 0)  # Synthetic tone, no YouTube download.
        subprocess.run(
            [get_ffmpeg_exe(), "-v", "error", "-xerror", "-i", "pipe:0", "-f", "null", "-"],
            input=audio,
            check=True,
            timeout=10,
        )

    def test_public_access_and_revocation(self):
        private = self.add()
        path = "/api/feeds/" + private["id"]
        self.assertEqual(self.http("GET", "/api/feeds", guest=True)[1]["feeds"], [])
        self.http("GET", PUBLIC + "/feeds/" + private["id"] + ".xml", expected=404)
        self.http(
            "PATCH", path, {"public": True, "expected": {"public": False}}, guest=True, expected=401
        )
        self.http("PATCH", path, {"public": True, "expected": {"public": False}})
        public = self.http("GET", "/api/feeds", guest=True)[1]["feeds"][0]
        self.assertTrue(public["public"])
        self.assertNotIn(private["external_url"], json.dumps(public))
        self.assertEqual(public["feed_url"], PUBLIC + "/feeds/" + public["id"] + ".xml")
        # Players already following the private subscription refresh it while listed.
        private_xml = ET.fromstring(self.http("GET", private["external_url"])[1])
        self.assertEqual(
            private_xml.find("channel/atom:link", NS).get("href"), private["external_url"]
        )
        private_audio = private_xml.find(".//enclosure").get("url")
        xml = ET.fromstring(self.http("GET", public["feed_url"])[1])
        self.assertEqual(xml.find("channel/atom:link", NS).get("href"), public["feed_url"])
        audio = xml.find(".//enclosure").get("url")
        self.assertNotEqual(private_audio, audio)
        self.assertEqual(
            private_xml.findtext("channel/item/guid"), xml.findtext("channel/item/guid")
        )
        self.http("HEAD", audio)
        self.http("PATCH", path, {"public": False, "expected": {"public": True}})
        self.http("GET", public["feed_url"], expected=404)
        self.http("GET", audio, expected=404)
        self.http("GET", private["external_url"])
        self.http("HEAD", private_audio)
        self.http("POST", path + "/rotate", {})
        self.http("GET", private["external_url"], expected=404)
        self.http("HEAD", private_audio, expected=404)

    def test_rotating_private_link_preserves_public_feed_audio_and_chapters(self):
        self.data = replace(self.data, episodes=[replace(self.ep, chapters=CHAPTERS)])
        private = self.add()
        path = "/api/feeds/" + private["id"]
        _, public = self.http("PATCH", path, {"public": True, "expected": {"public": False}})
        for key in ("feed_url", "external_url"):
            self.assertEqual(public["private_links"][key], private[key])
        _, old_xml = self.http("GET", private["external_url"])
        old_audio = ET.fromstring(old_xml).find(".//enclosure").get("url")
        old_chapters = ET.fromstring(old_xml).find(".//podcast:chapters", NS).get("url")
        self.http("GET", old_chapters)
        headers, public_xml = self.http("GET", public["external_url"])
        public_audio = ET.fromstring(public_xml).find(".//enclosure").get("url")
        public_chapters = ET.fromstring(public_xml).find(".//podcast:chapters", NS).get("url")
        self.assertEqual(public_chapters, f"{PUBLIC}/chapters/{public['id']}/{self.ep.id}.json")

        _, rotated = self.http("POST", path + "/rotate", {})
        self.assertTrue(rotated["public"])
        fresh = rotated["private_links"]
        for key in ("feed_url", "external_url"):
            self.assertEqual(rotated[key], public[key])
            self.assertNotEqual(fresh[key], private[key])
            self.http("GET", private[key], expected=404)
            self.http("GET", fresh[key])
        self.http("HEAD", old_audio, expected=404)
        self.http("GET", old_chapters, expected=404)
        self.assertEqual(self.http("GET", public["external_url"])[1], public_xml)
        self.http(
            "GET", public["external_url"], headers={"If-None-Match": headers["ETag"]}, expected=304
        )
        self.http("HEAD", public_audio)
        self.http("GET", public_chapters)
        _, new_xml = self.http("GET", fresh["external_url"])
        new_audio = ET.fromstring(new_xml).find(".//enclosure").get("url")
        new_chapters = ET.fromstring(new_xml).find(".//podcast:chapters", NS).get("url")
        self.assertNotEqual(new_audio, public_audio)
        self.http("HEAD", new_audio)

        _, hidden = self.http("PATCH", path, {"public": False, "expected": {"public": True}})
        self.assertEqual(hidden["feed_url"], fresh["feed_url"])
        self.http("GET", public["external_url"], expected=404)
        self.http("HEAD", public_audio, expected=404)
        self.http("GET", public_chapters, expected=404)
        self.http("GET", private["external_url"], expected=404)
        self.http("GET", fresh["external_url"])
        self.http("HEAD", new_audio)
        self.http("GET", new_chapters)

    def test_invitation_link_uses_local_address_instead_of_public_http(self):
        _, issued = self.http("POST", "/api/admin/invites", {}, expected=201)
        self.assertEqual(issued["invite_url"], f"{self.local}/#invite={issued['code']}")

    def test_remote_http_sign_in_warns_and_allows_authenticated_requests(self):
        self.assertFalse(self.http("GET", "/api/feeds")[1]["remote_http"])
        spoofed = {"X-Forwarded-Proto": "https", "X-Forwarded-For": "127.0.0.1"}
        _, dashboard = self.http("GET", "/api/feeds", guest=True, headers=spoofed)
        self.assertTrue(dashboard["remote_http"])
        self.assertIsNone(dashboard["viewer"])
        self.http("POST", "/api/setup", self.credentials, guest=True, headers=spoofed, expected=403)
        self.http(
            "POST",
            "/api/login",
            self.credentials,
            guest=True,
            headers={"Origin": "https://other.invalid"},
            expected=415,
        )
        headers, _ = self.http(
            "POST", "/api/login", self.credentials, guest=True, headers={"Origin": PUBLIC}
        )
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Secure", cookie)
        token = cookie.split(";")[0]
        self.assertTrue(self.http("GET", "/api/feeds", cookie=token, guest=True)[1]["admin"])
        self.assertIsNone(self.http("GET", "/api/feeds", cookie=token)[1]["viewer"])
        self.http("GET", "/admin", cookie=token, guest=True)
        self.http("POST", "/api/logout", {}, cookie=token, guest=True)
        self.http("GET", "/admin", cookie=token, guest=True, expected=401)

    def test_guest_and_admin_sessions(self):
        self.add()
        for path in ("/api/admin/invites", "/api/feeds", "/api/feeds/any/refresh"):
            self.http("POST", path, {}, guest=True, expected=401)
        self.http("POST", "/api/feeds", {}, headers={"Sec-Fetch-Site": "cross-site"}, expected=415)
        self.http("POST", "/api/setup", self.credentials, expected=403)
        self.http(
            "POST",
            "/api/login",
            {"username": "owner", "password": "wrong"},
            cookie="",
            expected=401,
        )
        headers, _ = self.http("POST", "/api/login", self.credentials, cookie="")
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        token = headers["Set-Cookie"].split(";")[0]
        self.assertTrue(self.http("GET", "/api/feeds", cookie=token)[1]["admin"])
        self.assertFalse(self.http("GET", "/api/feeds", cookie=token, guest=True)[1]["admin"])
        self.http("POST", "/api/logout", {}, cookie=token)
        self.assertFalse(self.http("GET", "/api/feeds", cookie=token)[1]["admin"])
        self.assertTrue(self.http("GET", "/api/feeds")[1]["admin"])

    def test_bad_requests_and_unavailable_source(self):
        self.http("POST", "/api/feeds", {"url": "https://example.com"}, expected=400)
        self.http("POST", "/api/feeds", {"url": "@x", "interval": 0}, expected=400)
        feed = self.add()

        def fail(_):
            raise SourceError("Temporarily unavailable")

        self.library.fetch = fail
        self.http("POST", "/api/feeds/" + feed["id"] + "/refresh", {}, expected=502)
        self.assertIn(b"enclosure", self.http("GET", feed["feed_url"])[1])
        self.assertTrue(self.http("GET", "/api/feeds")[1]["feeds"][0]["error"])
