import io
import logging
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from acousmaton.audio import AudioError, _read_stderr, encode
from acousmaton.diagnostics import LogFormatter
from acousmaton.traffic import Traffic


class TrafficTests(unittest.TestCase):
    @patch("acousmaton.traffic.time.monotonic")
    def test_rates_cover_five_completed_seconds_then_drop_to_zero(self, clock):
        traffic = Traffic()
        clock.return_value = 100.5
        traffic.record(received=1000, sent=500)
        self.assertEqual(traffic.snapshot()["sent_bytes_per_second"], 0)
        clock.return_value = 101
        traffic.record(received=500)
        traffic.record(sent=1000)
        clock.return_value = 105
        result = traffic.snapshot()
        self.assertEqual(result["received_bytes_per_second"], 300)
        self.assertEqual(result["sent_bytes_per_second"], 300)
        self.assertEqual(len(result["history"]), 60)
        self.assertEqual(result["history"][-5:-3], [(1000, 500), (500, 1000)])
        clock.return_value = 106
        self.assertEqual(traffic.snapshot()["received_bytes_per_second"], 100)
        clock.return_value = 200
        result = traffic.snapshot()
        self.assertEqual(result["history"], [(0, 0)] * 60)
        self.assertEqual(result["sent_bytes_per_second"], 0)
        self.assertEqual(result["received_bytes"], 1500)
        self.assertEqual(result["sent_bytes"], 1500)

    def test_interrupted_readers_and_shared_download(self):
        traffic = Traffic()
        with traffic.download():
            first = traffic.serve(iter([b"MP3", b"trailing"]), "abcdefghijk")
            second = traffic.serve(iter([b"MP3"]), "abcdefghijk")
            self.assertEqual(next(first), next(second))
            result = traffic.snapshot()
            self.assertEqual(result["downloads"], 1)
            self.assertEqual(result["streams"], 2)
            first.close()
            self.assertEqual(traffic.snapshot()["streams"], 1)
            self.assertEqual(list(second), [])
        result = traffic.snapshot()
        self.assertEqual(result["downloads"], 0)
        self.assertEqual(result["streams"], 0)
        self.assertEqual(result["sent_bytes"], 6)

    def test_concurrent_progress_handles_repeated_and_invalid_reports(self):
        traffic = Traffic()

        def worker(_):
            reports = b"".join(
                b"acousmaton-bytes:" + value + b"\r\n"
                for value in (b"100", b"100", b"NA", b"-10", b"\xff", b"50", b"150")
            )
            _read_stderr(io.BytesIO(reports), "yt-dlp", traffic)

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(worker, range(50)))
        result = traffic.snapshot()
        self.assertEqual(result["downloads"], 0)
        self.assertEqual(result["received_bytes"], 50 * 150)
        self.assertEqual(result["sent_bytes"], 0)


class LoggingTests(unittest.TestCase):
    def test_formatter_scrubs_credentials_and_framework_tracebacks(self):
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        handler.setFormatter(LogFormatter("%(message)s"))
        logger = logging.Logger("test")
        logger.addHandler(handler)
        logger.error("Serving on http://127.0.0.1:8080/")
        logger.error("Authorization: Bearer secret\nCookie: secret\npassword=secret")
        logger.error("acousmaton_session=secret\naccess_token=secret\ninvite_code=secret")
        slug = "a" * 24 + "-" + "f" * 32
        logger.error("Invalid slug %s", slug)
        logger.error("Exception on /audio/private-secret/a.mp3\nGET /feeds/private-secret.xml")
        logger.error("GET /chapters/private-secret/a.json")
        try:
            raise ValueError("HTTP 403 https://user:secret@host/media?sig=secret")
        except ValueError:
            logger.exception("downloader failed")
        message = output.getvalue()
        self.assertIn("http://127.0.0.1:8080/", message)
        self.assertIn("HTTP 403", message)
        self.assertNotIn("secret", message)
        self.assertNotIn(slug, message)

    def test_worker_failure_diagnostics_drain_stderr_and_redact_signed_links(self):
        traffic = Traffic()
        source = (
            "import sys; sys.stderr.write('https://host/path?' + 'private' * 15000 + '\\n'); "
            "print('ERROR: HTTP 403 https://example.org/file?sig=private', file=sys.stderr); "
            "print('acousmaton-bytes:123', file=sys.stderr); sys.exit(1)"
        )
        with (
            self.assertLogs("acousmaton", level="DEBUG") as captured,
            self.assertRaises(AudioError),
        ):
            list(encode([sys.executable, "-c", source], 1, traffic=traffic))
        output = "\n".join(captured.output)
        self.assertIn("yt-dlp | ERROR: HTTP 403", output)
        self.assertIn("FFmpeg exit=", output)
        self.assertNotIn("private", output)
        self.assertEqual(traffic.snapshot()["downloads"], 0)
        self.assertEqual(traffic.snapshot()["received_bytes"], 123)
