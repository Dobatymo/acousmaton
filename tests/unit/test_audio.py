import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask
from mutagen.id3 import ID3

from acousmaton.audio import (
    AudioCache,
    AudioError,
    TranscodeLimit,
    _DownloadError,
    downloader_args,
    encode,
    mp3_length,
    transcode,
)
from acousmaton.chapters import chapter_tag, chapter_version
from acousmaton.cli import main
from acousmaton.web import audio_response
from acousmaton.youtube import Episode


class AudioTests(unittest.TestCase):
    def setUp(self):
        self.ep = Episode("abcdefghijk", "Episode", "", 1, 1, published_exact=False)
        self.feed = SimpleNamespace(owner_id=1, transcode_limit=2, workers=1)
        self.data = bytes(range(128)) * (mp3_length(1) // 128)
        self.cache = AudioCache(lambda _: iter([self.data[:10], self.data[10:]]))
        self.app = Flask(__name__)

    def test_file_size_is_a_whole_number_of_frames(self):
        self.assertEqual(mp3_length(0), 0)
        for duration in (1, 5, 234, 3600):
            size = mp3_length(duration)
            self.assertEqual(size % 384, 0)
            self.assertAlmostEqual(size / 16000, duration + 1, delta=0.024)
        with self.assertRaises(ValueError):
            downloader_args("--anything")

    def test_range_forms_and_invalid_ranges(self):
        size = len(self.data)
        for spec, expected in [
            ("0-1", self.data[:2]),
            ("8-", self.data[8:]),
            ("-100", self.data[-100:]),
            (f"-{size + 1}", self.data),
            (f"1-{size + 99}", self.data[1:]),
            (f"{size}-", None),
            ("5-1", None),
            ("0-1,10-20", None),
            ("invalid", None),
        ]:
            with (
                self.subTest(spec=spec),
                self.app.test_request_context("/", headers={"Range": "bytes=" + spec}),
            ):
                response = audio_response(self.cache, self.ep, feed=self.feed)
                if expected is None:
                    self.assertEqual(response.status_code, 416)
                    self.assertEqual(response.headers["Content-Range"], f"bytes */{size}")
                else:
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(response.get_data(), expected)
                    self.assertEqual(response.content_length, len(expected))

    def test_unknown_duration_can_still_seek(self):
        with self.app.test_request_context("/", headers={"Range": "bytes=-4"}):
            response = audio_response(self.cache, replace(self.ep, duration=0), feed=self.feed)
            self.assertEqual(response.get_data(), self.data[-4:])

    def test_unknown_duration_chapter_probes_do_not_start_a_transcode(self):
        episode = replace(self.ep, duration=0, chapters=[{"title": "Hello", "startTime": 0}])
        tag = chapter_tag(episode)
        url = f"/?chapters={chapter_version(tag)}"
        with patch.object(self.cache, "get", side_effect=AssertionError):
            for method, start, end in (("GET", 0, 10), ("GET", 10, len(tag)), ("HEAD", 0, 10)):
                span = f"{start}-{end - 1}"
                with self.app.test_request_context(
                    url, method=method, headers={"Range": f"bytes={span}"}
                ):
                    response = audio_response(self.cache, episode, feed=self.feed)
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(response.headers["Content-Range"], f"bytes {span}/*")
                    self.assertEqual(response.content_length, end - start)
                    self.assertEqual(
                        response.get_data(), tag[start:end] if method == "GET" else b""
                    )
        # A request spanning the boundary still needs the audio and full length.
        with self.app.test_request_context(url, headers={"Range": f"bytes=0-{len(tag)}"}):
            response = audio_response(self.cache, episode, feed=self.feed)
            self.assertEqual(response.get_data(), tag + self.data[:1])
            self.assertEqual(
                response.headers["Content-Range"], f"bytes 0-{len(tag)}/{len(tag) + len(self.data)}"
            )

    def test_tagged_unknown_duration_counts_header_and_seeks_from_end(self):
        episode = replace(self.ep, duration=0, chapters=[{"title": "Hello", "startTime": 0}])
        tag = chapter_tag(episode)
        url = f"/?chapters={chapter_version(tag)}"
        size = len(tag) + len(self.data)
        self.assertEqual(mp3_length(0, tag), 0)
        with self.app.test_request_context(url, method="HEAD"):
            response = audio_response(self.cache, episode, feed=self.feed)
            self.assertEqual(response.content_length, size)
        with self.app.test_request_context(url, headers={"Range": "bytes=-4"}):
            response = audio_response(self.cache, episode, feed=self.feed)
            self.assertEqual(response.get_data(), self.data[-4:])
            self.assertEqual(
                response.headers["Content-Range"], f"bytes {size - 4}-{size - 1}/{size}"
            )

    def test_chapter_times_fit_the_mp3_and_stay_in_order_without_a_table(self):
        markers = [{"startTime": i, "title": "X" * (256 - i)} for i in range(256)]
        markers.append({"startTime": 256, "title": "Past the end"})
        tag = chapter_tag(replace(self.ep, duration=256, chapters=markers))
        parsed = ID3(BytesIO(tag))
        self.assertFalse(parsed.getall("CTOC"))
        self.assertEqual(
            [c.start_time for c in parsed.getall("CHAP")], [i * 1000 for i in range(256)]
        )

    def test_plays_before_end_and_shares_worker(self):
        finish = threading.Event()
        self.addCleanup(finish.set)

        def convert(ep):
            yield self.data[:100]
            finish.wait(5)
            yield self.data[100:]

        cache = AudioCache(convert)
        stream = cache.get(self.ep, **vars(self.feed))
        self.assertEqual(b"".join(stream.read(10, 20)), self.data[10:20])
        self.assertFalse(stream.done)
        self.assertIs(cache.get(self.ep, **vars(self.feed)), stream)
        other = replace(self.ep, id="abcdefghij1")
        with self.assertRaises(AudioError):
            cache.get(other, **vars(self.feed))
        finish.set()
        self.assertEqual(stream.wait(), len(self.data))
        self.assertEqual(cache.get(other, **vars(self.feed)).wait(), len(self.data))
        self.assertEqual(b"".join(stream.read(0, None)), self.data)

    def test_simultaneous_conversions_cannot_exceed_owner_limit(self):
        finish = threading.Event()
        self.addCleanup(finish.set)
        start = threading.Barrier(5, timeout=5)

        def convert(_):
            finish.wait(8)
            yield self.data

        cache = AudioCache(convert)

        def play(number):
            start.wait()
            try:
                return cache.get(
                    replace(self.ep, id=f"abcdefghij{number}"),
                    owner_id=2,
                    transcode_limit=2,
                    workers=4,
                )
            except TranscodeLimit:
                return None

        with ThreadPoolExecutor(5) as pool:
            streams = [s for s in pool.map(play, range(5)) if s]
        self.assertEqual(len(streams), 2)
        self.assertEqual(cache.active(2), 2)
        streams.append(cache.get(self.ep, owner_id=1, transcode_limit=1, workers=4))
        self.assertEqual(cache.active(), 3)
        finish.set()
        for stream in streams:
            stream.wait()
        self.assertEqual(cache.active(), 0)

    @patch("acousmaton.audio.STALL_SECONDS", 0.3)
    def test_stalled_encoder_releases_worker_without_a_reader(self):
        def convert(episode):
            if episode == self.ep:
                source = [sys.executable, "-c", "import time; time.sleep(6)"]
                yield from encode(source, episode.duration, traffic=cache.traffic)
            else:
                yield self.data

        cache = AudioCache(convert)
        with self.assertLogs("acousmaton.audio", level="ERROR") as logs:
            stream = cache.get(self.ep, **vars(self.feed))
            with stream._condition:
                self.assertTrue(stream._condition.wait_for(lambda: stream.done, timeout=4))
        self.assertIn("No audio output", " ".join(logs.output))
        with self.assertRaises(AudioError):
            stream.wait()
        self.assertEqual(cache.traffic.snapshot()["downloads"], 0)
        self.assertEqual(cache.active(), 0)
        other = replace(self.ep, id="abcdefghij1")
        self.assertEqual(cache.get(other, **vars(self.feed)).wait(), len(self.data))

    def test_bad_audio_is_evicted_for_retry(self):
        def incomplete(_):
            yield b"x"

        cache = AudioCache(incomplete)
        with self.assertLogs(level="ERROR"):
            first = cache.get(self.ep, **vars(self.feed))
            with self.assertRaises(AudioError):
                first.wait()
            self.assertEqual(cache.active(1), 0)
            retry = cache.get(self.ep, **vars(self.feed))
            self.assertIsNot(retry, first)
            with self.assertRaises(AudioError):
                retry.wait()

    @patch("acousmaton.audio.encode")
    def test_rejected_source_gets_a_fresh_lookup_with_format_checks(self, run):
        traffic = self.cache.traffic
        rejected = [
            sys.executable,
            "-c",
            "import sys; sys.exit('ERROR: HTTP Error 403: Forbidden')",
        ]
        run.side_effect = [encode(rejected, self.ep.duration, traffic=traffic), iter([self.data])]
        with self.assertLogs("acousmaton.audio", level="WARNING") as logs:
            self.assertEqual(b"".join(transcode(self.ep, traffic=traffic)), self.data)
        self.assertIn("403", " ".join(logs.output))
        first, retry = run.call_args_list
        self.assertNotIn("--check-formats", first.args[0])
        self.assertEqual(retry.args[0], [*first.args[0], "--check-formats"])
        self.assertEqual(traffic.snapshot()["downloads"], 0)

    @patch("acousmaton.audio.encode")
    def test_source_retry_is_bounded_and_never_replays_partial_audio(self, run):
        run.side_effect = _DownloadError("unavailable")
        with self.assertLogs("acousmaton.audio", level="WARNING"), self.assertRaises(AudioError):
            list(transcode(self.ep, traffic=self.cache.traffic))
        self.assertEqual(run.call_count, 2)

        def partial():
            yield b"first"
            raise _DownloadError("interrupted")

        run.reset_mock(side_effect=True)
        run.return_value = partial()
        stream = transcode(self.ep, traffic=self.cache.traffic)
        self.assertEqual(next(stream), b"first")
        with self.assertRaises(AudioError):
            next(stream)
        run.assert_called_once()

    @patch("acousmaton.cli.yt_dlp.main")
    def test_bundled_worker_passes_only_supported_options(self, download):
        args = ["acousmaton", "--audio-worker", self.ep.id, "--check-formats", "--unexpected"]
        with patch.object(sys, "argv", args):
            main()
        download.assert_called_once_with([*downloader_args(self.ep.id), "--check-formats"])
