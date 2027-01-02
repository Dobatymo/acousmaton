import unittest
from unittest.mock import patch

from flask import Request
from werkzeug.test import EnvironBuilder

from acousmaton.access import LoginThrottle, is_local, link_origin
from acousmaton.web import public_origin

PUBLIC = "http://podcast.example.org:8080"


def make_request(host, peer):
    builder = EnvironBuilder(
        base_url=f"http://{host}:8080",
        environ_overrides={"REMOTE_ADDR": peer},
        headers={"X-Forwarded-For": "127.0.0.1"},
    )
    return Request(builder.get_environ())


class AccessTests(unittest.TestCase):
    def test_local_lan_and_public_links(self):
        for host, peer, local, direct in (
            ("localhost", "127.0.0.1", True, True),
            ("127.0.0.1", "127.0.0.1", True, True),
            ("[::1]", "::1", True, True),
            ("192.168.1.10", "192.168.1.11", False, True),
            ("localhost", "8.8.8.8", False, False),
            ("127.0.0.1", "8.8.8.8", False, False),
            ("podcast.example.org", "127.0.0.1", False, False),
            ("other.example", "8.8.8.8", False, False),
        ):
            with self.subTest(host=host, peer=peer):
                request = make_request(host, peer)
                self.assertEqual(is_local(request), local)
                self.assertEqual(
                    link_origin(request, PUBLIC), f"http://{host}:8080" if direct else PUBLIC
                )

    def test_origin_validation(self):
        self.assertEqual(public_origin(PUBLIC + "/"), PUBLIC)
        for value in (
            "file:///tmp",
            "https://user@host",
            "example.org",
            "https://example.org/a",
            "http://host:70000",
            "http://host:0",
            "http://ho st/",
        ):
            with self.assertRaises(ValueError):
                public_origin(value)

    @patch("acousmaton.access.time.monotonic", return_value=1)
    def test_throttle_scopes_attempts_to_peer(self, now):
        throttle = LoginThrottle()
        for _ in range(10):
            self.assertTrue(throttle.allow("client"))
        self.assertFalse(throttle.allow("client"))
        self.assertTrue(throttle.allow("other"))
        now.return_value += 61
        self.assertTrue(throttle.allow("client"))
