"""Cross-account and anonymous podcast access through the Flask HTTP interface."""

import json
import logging
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from deno import find_deno_bin

from acousmaton.accounts import Accounts
from acousmaton.audio import AudioCache
from acousmaton.database import connect
from acousmaton.diagnostics import debug_enabled
from acousmaton.library import Library
from acousmaton.web import create_app
from acousmaton.youtube import Collection, Episode

PUBLIC = "https://podcast.example.org:8080"
OWNER = {"username": "owner", "password": "only-for-tests"}
MEMBER = {"username": "Listener", "password": "only-for-tests"}


def dashboard_edit(original, **edits):
    """Run the dashboard's patch builder with all the values in a stale form."""
    script = """
        import { editPatch } from "./common.js";
        const [original, values] = JSON.parse(Deno.args[0]);
        console.log(JSON.stringify(editPatch(original, values)));
    """
    args = json.dumps([original, original | edits])
    return json.loads(
        subprocess.check_output(
            [find_deno_bin(), "eval", "--no-config", script, args],
            cwd=Path(__file__).resolve().parents[2] / "src/acousmaton/static",
            timeout=10,
        )
    )


class AccountTests(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "test.db"
        episodes = [
            Episode("abcdefghij" + str(n), str(n), "", 0, n + 1, published_exact=False)
            for n in range(4)
        ]
        self.fetch = Mock(
            return_value=Collection("Shared", "Author", "", "", episodes, dates_updated=0)
        )
        self.library = Library(path, self.fetch)
        self.finish = threading.Event()
        self.addCleanup(self.finish.set)
        self.cache = AudioCache(self.convert)
        self.app = create_app(self.library, PUBLIC, self.cache)
        self.app.testing = True
        self.admin = self.app.test_client()
        self.guest = self.app.test_client()
        self.member = self.app.test_client()
        self.assertTrue(self.admin.get("/api/feeds").json["setup"])
        self.assertEqual(self.admin.post("/api/setup", json=OWNER).status_code, 200)
        self.assertFalse(self.guest.get("/api/feeds").json["setup"])

    def convert(self, episode):
        yield b"start"
        self.finish.wait(10)
        yield b"end"

    def join(self, **limits):
        invite = self.admin.post("/api/admin/invites", json=limits)
        self.assertEqual(invite.status_code, 201)
        credentials = dict(MEMBER, code=invite.json["code"])
        self.assertEqual(self.member.post("/api/register", json=credentials).status_code, 200)
        self.assertEqual(self.guest.post("/api/register", json=credentials).status_code, 403)
        return self.admin.get("/api/admin").json["users"][1]["id"]

    def add(self, client, source="@source"):
        response = client.post("/api/feeds", json={"url": source})
        self.assertEqual(response.status_code, 201)
        return response.json

    def test_revoking_admin_access_during_a_read_discards_the_response(self):
        accounts = Accounts(self.library.path)
        owner = accounts.login(**OWNER)
        member_id = self.join()
        active = self.cache.active_by_owner

        def demote_during_read():
            accounts.update(owner, member_id, {"admin": False}, expected={"admin": True})
            return active()

        for path in ("/api/admin", "/api/admin/activity"):
            with self.subTest(path=path):
                accounts.update(owner, member_id, {"admin": True}, expected={"admin": False})
                self.assertEqual(self.member.post("/api/login", json=MEMBER).status_code, 200)
                self.assertEqual(self.member.get(path).status_code, 200)
                with patch.object(self.cache, "active_by_owner", demote_during_read):
                    response = self.member.get(path)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(set(response.json), {"error"})
                self.assertEqual(self.member.get(path).status_code, 401)

    def test_only_admins_can_monitor_activity_and_toggle_logging(self):
        activity = "/api/admin/activity"
        debug = "/api/admin/debug"
        self.join()
        for client, status in ((self.guest, 401), (self.member, 403)):
            self.assertEqual(client.get(activity).status_code, status)
            self.assertEqual(client.patch(debug, json={"debug": True}).status_code, status)
        for data in ({}, {"debug": 1}, {"debug": "yes"}, {"debug": True, "extra": 0}):
            self.assertEqual(self.admin.patch(debug, json=data).status_code, 400)
        denied = self.admin.patch(debug, json={"debug": True}, headers={"Origin": "https://other"})
        self.assertEqual(denied.status_code, 415)
        logger = logging.getLogger("acousmaton")
        self.addCleanup(logger.setLevel, logger.level)
        logger.setLevel(logging.INFO)
        result = self.admin.get(activity)
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        self.assertFalse(result.json["debug"])
        self.assertEqual(self.admin.patch(debug, json={"debug": True}).json, {"debug": True})
        self.assertTrue(debug_enabled())
        self.assertFalse(self.app.debug)
        self.assertTrue(self.admin.get("/api/admin").json["debug"])
        self.assertTrue(self.admin.get(activity).json["debug"])
        with self.assertLogs("acousmaton", level="DEBUG") as logged:
            self.admin.get("/feeds/test-private-key.xml?token=test-secret")
            self.guest.post("/api/login", json=dict(MEMBER, password="test-password"))
        output = "\n".join(logged.output)
        self.assertIn("endpoint=xml status=404", output)
        self.assertIn("endpoint=login status=401", output)
        self.assertNotIn("test-private-key", output)
        self.assertNotIn("test-secret", output)
        self.assertNotIn("test-password", output)
        self.assertEqual(self.admin.patch(debug, json={"debug": False}).json, {"debug": False})
        self.assertFalse(debug_enabled())

    def test_first_setup_rejects_remote_peers_even_with_localhost_header(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        app = create_app(Library(Path(folder) / "fresh.db"), PUBLIC)
        client = app.test_client()
        spoof = {"REMOTE_ADDR": "203.0.113.22"}
        self.assertFalse(client.get("/api/feeds", environ_overrides=spoof).json["setup"])
        denied = client.post("/api/setup", json=OWNER, environ_overrides=spoof)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(client.post("/api/setup", json=OWNER, base_url=PUBLIC).status_code, 403)
        self.assertTrue(client.get("/api/feeds").json["setup"])

    def test_setup_login_and_transport(self):
        self.assertEqual(self.guest.get("/api/admin").status_code, 401)
        self.assertEqual(self.guest.get("/admin").status_code, 401)
        with self.admin.get("/admin") as page:
            self.assertEqual(page.status_code, 200)
        http = PUBLIC.replace("https", "http")
        self.assertEqual(self.guest.post("/api/setup", json=OWNER, base_url=http).status_code, 403)
        self.assertEqual(
            self.guest.post("/api/setup", json=OWNER, base_url=PUBLIC).status_code, 403
        )
        self.assertEqual(self.guest.post("/api/register", json=OWNER).status_code, 400)
        self.assertEqual(
            self.guest.post(
                "/api/login", json=OWNER, headers={"Origin": "https://different.invalid"}
            ).status_code,
            415,
        )
        response = self.guest.post("/api/login", json=OWNER, base_url=PUBLIC)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Secure", response.headers["Set-Cookie"])
        dashboard = self.guest.get("/api/feeds", base_url=PUBLIC).json
        self.assertTrue(dashboard["admin"])
        self.assertFalse(dashboard["remote_http"])
        self.assertFalse(self.guest.get("/api/feeds", base_url=http).json["admin"])
        self.assertFalse(self.guest.get("/api/feeds").json["admin"])

    def test_successful_login_does_not_reset_the_peer_limit(self):
        # The initial setup used one slot. These attempts share the same peer.
        for _ in range(8):
            self.assertEqual(self.guest.post("/api/register", json={}).status_code, 400)
        self.assertEqual(self.admin.post("/api/login", json=OWNER).status_code, 200)
        self.assertEqual(self.guest.post("/api/register", json={}).status_code, 429)
        self.assertEqual(self.admin.get("/api/admin").status_code, 200)

    def test_http_invitation_registration_and_session(self):
        http = PUBLIC.replace("https", "http")
        invite = self.admin.post("/api/admin/invites", json={}).json
        credentials = dict(MEMBER, code=invite["code"])
        joined = self.guest.post("/api/register", base_url=http, json=credentials)
        self.assertEqual(joined.status_code, 200)
        viewer = self.guest.get("/api/feeds", base_url=http).json["viewer"]
        self.assertEqual(viewer["username"], MEMBER["username"])
        self.assertIsNone(self.guest.get("/api/feeds", base_url=PUBLIC).json["viewer"])
        replay = self.member.post("/api/register", base_url=http, json=credentials)
        self.assertEqual(replay.status_code, 403)

    def test_independent_libraries_rotation_and_guest_access(self):
        self.join()
        first = self.add(self.admin)
        self.assertEqual(self.member.get("/api/feeds").json["feeds"], [])
        second = self.add(self.member)
        self.fetch.assert_called_once()
        self.assertNotEqual(first["id"], second["id"])
        self.assertNotEqual(first["feed_url"], second["feed_url"])
        self.assertEqual(len(self.admin.get("/api/feeds").json["feeds"]), 2)
        path = "/api/feeds/" + first["id"]
        other_path = "/api/feeds/" + second["id"]
        for method, suffix in (
            ("PATCH", ""),
            ("DELETE", ""),
            ("POST", "/refresh"),
            ("POST", "/rotate"),
        ):
            body = {"interval": 1, "expected": {"interval": 60}} if method == "PATCH" else {}
            response = self.member.open(path + suffix, method=method, json=body)
            self.assertEqual(response.status_code, 404)
        self.assertEqual(
            self.member.patch(
                other_path, json={"public": True, "expected": {"public": False}}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.member.patch(
                other_path, json={"interval": 15, "expected": {"interval": 60}}
            ).status_code,
            200,
        )
        self.assertEqual(self.library.get(first["id"]).interval, 60)
        self.assertEqual(self.member.get("/api/admin").status_code, 403)
        self.assertEqual(self.member.get("/admin").status_code, 403)
        self.assertEqual(self.member.post("/api/admin/invites", json={}).status_code, 403)
        self.assertEqual(
            self.member.patch(
                "/api/admin/users/2", json={"admin": True, "expected": {"admin": False}}
            ).status_code,
            403,
        )
        self.assertEqual(self.guest.get("/api/feeds").json["feeds"], [])
        self.admin.patch(path, json={"public": True, "expected": {"public": False}})
        listed = self.guest.get("/api/feeds").json["feeds"][0]
        self.assertFalse(listed["manage"])
        self.assertIsNone(listed["owner"])
        self.assertEqual(len(self.member.get("/api/feeds").json["feeds"]), 2)
        self.assertEqual(self.member.delete(path, json={}).status_code, 404)
        xml = self.guest.get(second["feed_url"])
        old_audio = ET.fromstring(xml.data).find(".//enclosure").get("url")
        fresh = self.member.post(other_path + "/rotate", json={}).json["feed_url"]
        self.assertEqual(self.guest.get(second["feed_url"]).status_code, 404)
        self.assertEqual(self.guest.get(old_audio).status_code, 404)
        self.assertEqual(self.guest.get(fresh).status_code, 200)
        self.assertEqual(self.guest.get(first["feed_url"]).status_code, 200)

    def test_only_owner_and_admin_can_see_and_rotate_private_links_while_public(self):
        self.join()
        feed = self.add(self.member)
        path = "/api/feeds/" + feed["id"]
        self.admin.patch(path, json={"public": True, "expected": {"public": False}})
        public = self.guest.get("/api/feeds").json["feeds"][0]
        self.assertNotIn("private_links", public)
        self.assertEqual(self.guest.post(path + "/rotate", json={}).status_code, 401)
        private_url = feed["feed_url"]
        for manager in (self.member, self.admin):
            current = manager.get("/api/feeds").json["feeds"][0]
            self.assertEqual(current["private_links"]["feed_url"], private_url)
            rotated = manager.post(path + "/rotate", json={}).json
            self.assertEqual(rotated["feed_url"], public["feed_url"])
            self.assertNotEqual(rotated["private_links"]["feed_url"], private_url)
            private_url = rotated["private_links"]["feed_url"]
            self.assertEqual(self.guest.get("/api/feeds").json["feeds"], [public])

        other = self.add(self.admin, "@other")
        path = "/api/feeds/" + other["id"]
        self.admin.patch(path, json={"public": True, "expected": {"public": False}})
        feeds = self.member.get("/api/feeds").json["feeds"]
        listed = next(item for item in feeds if item["id"] == other["id"])
        self.assertNotIn("private_links", listed)
        self.assertNotIn(self.library.get(other["id"]).access_key, json.dumps(listed))
        self.assertEqual(self.member.post(path + "/rotate", json={}).status_code, 404)

    def test_revocation_before_admin_write_prevents_any_change(self):
        member = self.join()
        invite = self.admin.post("/api/admin/invites", json={}).json["pending"]
        accounts = Accounts(self.library.path)
        before = accounts.overview()

        def revoke_before_write(database, *, write=False):
            if write:
                with connect(database, write=True) as db:
                    db.execute("DELETE FROM sessions")
            return connect(database, write=write)

        for method, path, changes in (
            ("PATCH", f"/api/admin/users/{member}", {"admin": True, "expected": {"admin": False}}),
            ("POST", "/api/admin/invites", {}),
            ("DELETE", f"/api/admin/invites/{invite['id']}", {}),
            ("PATCH", "/api/admin", {"workers": 3, "expected": {"workers": 4}}),
            ("PATCH", "/api/admin/debug", {"debug": True}),
        ):
            with self.subTest(path=path), patch("acousmaton.web.set_debug") as debug:
                with patch("acousmaton.accounts.connect", revoke_before_write):
                    result = self.admin.open(path, method=method, json=changes)
                self.assertEqual(result.status_code, 403)
                debug.assert_not_called()
                self.assertEqual(accounts.overview(), before)
                self.assertEqual(self.admin.post("/api/login", json=OWNER).status_code, 200)

    def test_demotion_before_feed_write_prevents_any_change(self):
        member = self.join()
        accounts = Accounts(self.library.path)
        owner = accounts.login(**OWNER)
        feed = self.library.get(self.add(self.admin)["id"])
        path = "/api/feeds/" + feed.id

        def demote_before_write(database, *, write=False):
            if write:
                accounts.update(owner, member, {"admin": False}, expected={"admin": True})
            return connect(database, write=write)

        for method, url, changes in (
            ("PATCH", path, {"public": True, "expected": {"public": False}}),
            ("POST", path + "/rotate", {}),
            ("DELETE", path, {}),
        ):
            with self.subTest(method=method):
                accounts.update(owner, member, {"admin": True}, expected={"admin": False})
                self.assertEqual(self.member.post("/api/login", json=MEMBER).status_code, 200)
                with patch("acousmaton.library.connect", demote_before_write):
                    result = self.member.open(url, method=method, json=changes)
                self.assertEqual(result.status_code, 403)
                self.assertEqual(self.library.get(feed.id), feed)

    def test_session_revoked_during_creation_leaves_no_feed(self):
        def revoke(_):
            Accounts(self.library.path).reset_password(OWNER["username"], "replacement-password")
            return self.fetch.return_value

        self.fetch.side_effect = revoke
        response = self.admin.post("/api/feeds", json={"url": "@example"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.library.all(), [])

    def test_refresh_cannot_disclose_a_new_private_link_after_demotion(self):
        member = self.join()
        accounts = Accounts(self.library.path)
        owner = accounts.login(**OWNER)
        accounts.update(owner, member, {"admin": True}, expected={"admin": False})
        self.assertEqual(self.member.post("/api/login", json=MEMBER).status_code, 200)
        feed = self.add(self.admin)
        path = "/api/feeds/" + feed["id"] + "/refresh"
        self.library.configure(
            feed["id"], {"public": True}, expected={"public": False}, actor=owner
        )
        allowed = self.member.post(path, json={})
        self.assertEqual(allowed.json["private_links"]["feed_url"], feed["feed_url"])

        def during_lookup(_):
            accounts.update(owner, member, {"admin": False}, expected={"admin": True})
            self.library.rotate(feed["id"], actor=owner)
            return self.fetch.return_value

        self.fetch.side_effect = during_lookup
        denied = self.member.post(path, json={})
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn(self.library.get(feed["id"]).access_key, denied.get_data(as_text=True))
        self.assertEqual(self.member.post(path, json={}).status_code, 401)

    def test_refresh_requires_a_live_session_even_for_the_owner(self):
        member = self.join()
        feed = self.add(self.member)
        accounts = Accounts(self.library.path)
        owner = accounts.login(**OWNER)

        def during_lookup(_):
            accounts.update(owner, member, {"enabled": False}, expected={"enabled": True})
            return self.fetch.return_value

        self.fetch.side_effect = during_lookup
        response = self.member.post("/api/feeds/" + feed["id"] + "/refresh", json={})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("feed_url", response.json)

    def test_stale_edits_preserve_untouched_fields_and_reject_conflicts(self):
        uid = self.join(feed_limit=10, transcode_limit=2)
        user = f"/api/admin/users/{uid}"
        feed = "/api/feeds/" + self.add(self.member)["id"]
        second = self.app.test_client()
        self.assertEqual(second.post("/api/login", json=OWNER).status_code, 200)
        listed = self.admin.patch(feed, json={"public": True, "expected": {"public": False}}).json
        form = {key: listed[key] for key in ("interval", "public")}
        self.assertIsNone(dashboard_edit(form))
        self.admin.patch(feed, json={"public": False, "expected": {"public": True}})

        # A tab opened while the feed was public edits just the interval.
        changed = second.patch(feed, json=dashboard_edit(form, interval=15))
        self.assertEqual(changed.status_code, 200)
        self.assertFalse(changed.json["public"])
        self.assertEqual(self.guest.get("/api/feeds").json["feeds"], [])
        stale = self.admin.patch(
            feed,
            json={"interval": 30, "public": True, "expected": {"interval": 60, "public": False}},
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(set(stale.json), {"error"})
        self.assertEqual(self.member.get("/api/feeds").json["feeds"][0]["interval"], 15)
        self.assertFalse(self.member.get("/api/feeds").json["feeds"][0]["public"])

        settings = second.get("/api/admin").json["users"][1]
        limits = {
            key: settings[key] for key in ("feed_limit", "transcode_limit", "admin", "enabled")
        }
        self.admin.patch(user, json={"transcode_limit": 0, "expected": {"transcode_limit": 2}})
        saved = second.patch(user, json=dashboard_edit(limits, feed_limit=12))
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json["settings"]["transcode_limit"], 0)
        conflict = second.patch(user, json=dashboard_edit(limits, transcode_limit=3, enabled=False))
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(set(conflict.json), {"error"})
        viewer = self.member.get("/api/feeds").json["viewer"]
        self.assertEqual((viewer["feed_limit"], viewer["transcode_limit"]), (12, 0))

        self.admin.patch("/api/admin", json={"workers": 3, "expected": {"workers": 4}})
        stale = second.patch("/api/admin", json={"workers": 6, "expected": {"workers": 4}})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(set(stale.json), {"error"})
        self.assertEqual(self.admin.get("/api/admin").json["workers"], 3)

    def test_edits_require_an_original_value_for_every_change(self):
        feed = self.add(self.admin)
        for path, changes in (
            ("/api/feeds/" + feed["id"], {"interval": 15}),
            ("/api/admin", {"workers": 1}),
            ("/api/admin/users/1", {"feed_limit": 0}),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.admin.patch(path, json=changes).status_code, 400)
        self.assertEqual(self.library.get(feed["id"]).interval, 60)
        settings = self.admin.get("/api/admin").json
        self.assertEqual(settings["workers"], 4)
        self.assertEqual(settings["users"][0]["feed_limit"], 20)

    def test_edit_baselines_are_scoped_to_submitted_fields(self):
        path = "/api/feeds/" + self.add(self.admin)["id"]
        for invalid in (
            {},
            None,
            {"interval": False},
            {"public": False},
            {"interval": 60, "extra": 0},
        ):
            response = self.admin.patch(path, json={"interval": 1, "expected": invalid})
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.admin.get("/api/feeds").json["feeds"][0]["interval"], 60)

    def test_feed_limits_and_disabling(self):
        uid = self.join(feed_limit=1, transcode_limit=1)
        first = self.add(self.member)
        path = "/api/feeds/" + first["id"]
        account = "/api/admin/users/" + str(uid)
        self.assertEqual(self.member.post("/api/feeds", json={"url": "@source"}).status_code, 200)
        for body in ({"url": "@other"}, {"url": "@other", "owner_id": 1}):
            self.assertEqual(self.member.post("/api/feeds", json=body).status_code, 409)
        self.fetch.assert_called_once()
        self.add(self.admin, "@other")
        self.admin.patch(account, json={"feed_limit": 2, "expected": {"feed_limit": 1}})
        self.add(self.member, "@other")
        self.admin.patch(account, json={"feed_limit": 0, "expected": {"feed_limit": 2}})
        viewer = self.member.get("/api/feeds").json["viewer"]
        self.assertEqual((viewer["feeds"], viewer["feed_limit"]), (2, 0))
        self.assertEqual(self.member.post("/api/feeds", json={"url": "@third"}).status_code, 409)
        url = self.admin.patch(path, json={"public": True, "expected": {"public": False}}).json[
            "feed_url"
        ]
        self.assertEqual(self.guest.get(url).status_code, 200)
        self.admin.patch(account, json={"enabled": False, "expected": {"enabled": True}})
        self.assertIsNone(self.member.get("/api/feeds").json["viewer"])
        self.assertEqual(self.guest.get("/api/feeds").json["feeds"], [])
        self.assertEqual(self.guest.get(url).status_code, 404)
        self.assertEqual(self.guest.get(first["feed_url"]).status_code, 404)
        self.assertEqual(self.member.post("/api/login", json=MEMBER).status_code, 401)
        self.admin.patch(account, json={"enabled": True, "expected": {"enabled": False}})
        self.assertIsNone(self.member.get("/api/feeds").json["viewer"])
        self.assertEqual(self.guest.get(url).status_code, 200)
        self.assertEqual(self.member.post("/api/login", json=MEMBER).status_code, 200)

    def test_limits_follow_owner_on_public_anonymous_playback(self):
        uid = self.join(transcode_limit=1)
        feed = self.add(self.member)
        public = self.admin.patch(
            "/api/feeds/" + feed["id"], json={"public": True, "expected": {"public": False}}
        ).json
        admin = self.add(self.admin)

        def links(feed):
            xml = self.guest.get(feed["feed_url"])
            return [
                urlsplit(item.get("url")).path for item in ET.fromstring(xml.data).iter("enclosure")
            ]

        member_urls = links(public)
        admin_urls = links(admin)
        self.admin.patch("/api/admin", json={"workers": 2, "expected": {"workers": 4}})
        first = self.guest.get(member_urls[0], buffered=False)
        self.addCleanup(first.close)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.cache.active(uid), 1)
        self.assertEqual(self.member.get("/api/feeds").json["viewer"]["active"], 1)
        for request in (self.guest.head, self.guest.get):
            blocked = request(member_urls[1])
            self.assertEqual(blocked.status_code, 429)
            self.assertIn("Retry-After", blocked.headers)
        shared = self.guest.get(admin_urls[0], buffered=False)
        self.addCleanup(shared.close)
        self.assertEqual(shared.status_code, 200)
        self.assertEqual(self.cache.active(1), 0)
        second = self.guest.get(admin_urls[1], buffered=False)
        self.addCleanup(second.close)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(self.guest.get(admin_urls[2]).status_code, 503)
        self.assertEqual(self.admin.get("/api/admin").json["active"], 2)
        activity = self.admin.get("/api/admin/activity").json
        self.assertEqual(activity["by_owner"], {"1": 1, str(uid): 1})
        self.assertEqual(activity["streams"], 3)
        self.assertEqual(activity["sent_bytes"], 3 * len(b"start"))
        self.finish.set()
        self.assertEqual(first.data, b"startend")
        self.assertEqual(second.data, b"startend")
        self.assertEqual(self.cache.active(), 0)
        shared.close()
        self.assertEqual(self.admin.get("/api/admin/activity").json["streams"], 0)
        self.admin.patch(
            "/api/admin/users/" + str(uid),
            json={"transcode_limit": 0, "expected": {"transcode_limit": 1}},
        )
        self.assertEqual(self.guest.get(member_urls[1]).data, b"startend")
        self.assertEqual(self.guest.get(member_urls[2]).status_code, 429)
        self.admin.patch("/api/admin", json={"workers": 0, "expected": {"workers": 2}})
        self.assertEqual(self.guest.get(admin_urls[2]).status_code, 503)
        self.assertEqual(Accounts(self.library.path).overview()["workers"], 0)

    def test_invitation_link_uses_https_and_shares_one_code(self):
        issued = self.admin.post("/api/admin/invites", json={"feed_limit": 3})
        self.assertEqual(issued.status_code, 201)
        self.assertEqual(issued.headers["Cache-Control"], "no-store")
        code = issued.json["code"]
        link = issued.json["invite_url"]
        self.assertEqual(link, f"{PUBLIC}/#invite={code}")
        with self.guest.get(link) as page:
            self.assertEqual(page.status_code, 200)
            self.assertNotIn(code.encode(), page.data)
        self.assertNotIn(code, self.admin.get("/api/admin").get_data(as_text=True))
        credentials = dict(MEMBER, code=code)
        joined = self.guest.post("/api/register", base_url=PUBLIC, json=credentials)
        self.assertEqual(joined.status_code, 200)
        viewer = self.guest.get("/api/feeds", base_url=PUBLIC).json["viewer"]
        self.assertEqual(viewer["feed_limit"], 3)
        other = dict(MEMBER, username="other", code=code)
        self.assertEqual(self.member.post("/api/register", json=other).status_code, 403)

    def test_accounts_revoke_invites_and_protect_admin(self):
        issued = self.admin.post("/api/admin/invites", json={}).json
        pending = self.admin.get("/api/admin").json["invites"][0]
        self.assertEqual(issued["pending"], pending)
        self.assertNotIn("code", pending)
        self.assertNotIn("invite_url", pending)
        self.admin.delete("/api/admin/invites/" + str(pending["id"]), json={})
        self.assertEqual(self.member.post("/api/register", json=MEMBER | issued).status_code, 403)
        for bad in (None, -1, 1.5, True, "2", 1000000):
            self.assertEqual(
                self.admin.patch(
                    "/api/admin", json={"workers": bad, "expected": {"workers": 4}}
                ).status_code,
                400,
            )
            for key, default in (("feed_limit", 20), ("transcode_limit", 2)):
                self.assertEqual(
                    self.admin.post("/api/admin/invites", json={key: bad}).status_code, 400
                )
                self.assertEqual(
                    self.admin.patch(
                        "/api/admin/users/1",
                        json={key: bad, "expected": {key: default}},
                    ).status_code,
                    400,
                )
        for key in ("enabled", "admin"):
            changes = {key: False, "expected": {key: True}}
            self.assertEqual(self.admin.patch("/api/admin/users/1", json=changes).status_code, 403)
        uid = self.join()
        self.admin.patch(
            "/api/admin/users/" + str(uid), json={"admin": True, "expected": {"admin": False}}
        )
        self.assertEqual(self.member.get("/api/admin").status_code, 401)
        self.member.post("/api/login", json=MEMBER)
        self.assertEqual(self.member.get("/api/admin").status_code, 200)
