"""Opt-in network smoke test for the real entrypoint or a PyInstaller build."""

import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET


class LiveTest(unittest.TestCase):
    def test_youtube_to_podcast(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        env = os.environ.copy()
        if executable := env.get("ACOUSMATON_EXE"):
            program = Path(executable).resolve()
            command = [str(program)]
            bundle = program.parent
            license_text = (bundle / "LICENSE").read_bytes()
            self.assertIn(b"EUROPEAN UNION PUBLIC LICENCE v. 1.2", license_text)
            metadata = next((bundle / "_internal").glob("acousmaton-*.dist-info"))
            self.assertEqual((metadata / "licenses/LICENSE").read_bytes(), license_text)
            self.assertFalse((metadata / "direct_url.json").exists())
            with tarfile.open(bundle / "acousmaton-source.tar.gz") as source:
                root = source.getnames()[0].split("/")[0]
                self.assertEqual(source.extractfile(f"{root}/LICENSE").read(), license_text)
                for name in ("src/acousmaton/audio.py", "scripts/build.py", "uv.lock"):
                    self.assertTrue(source.getmember(f"{root}/{name}").isfile())
            notice = (bundle / "FFmpeg.txt").read_text(encoding="utf-8")
            encoders = list((bundle / "_internal/imageio_ffmpeg/binaries").glob("ffmpeg-*"))
            self.assertEqual(len(encoders), 1)
            self.assertIn(encoders[0].name, notice)
            with encoders[0].open("rb") as stream:
                self.assertIn(hashlib.file_digest(stream, "sha256").hexdigest(), notice)
            self.assertTrue((bundle / "licenses/FFmpeg-GPL-3.0.txt").is_file())
            # Verify that the bundle works without FFmpeg, Deno or Python from PATH.
            env["PATH"] = (
                str(Path(os.environ["SYSTEMROOT"]) / "System32") if os.name == "nt" else ""
            )
            env.pop("IMAGEIO_FFMPEG_EXE", None)
        else:
            command = [sys.executable, "-m", "acousmaton"]
            # Match multiprocessing on Windows. Terminating the venv launcher
            # alone leaves the real server listening and holding its log open.
            if os.name == "nt" and sys.executable != sys._base_executable:
                command[0] = sys._base_executable
                env["__PYVENV_LAUNCHER__"] = sys.executable
        folder = self.enterContext(tempfile.TemporaryDirectory())
        server = subprocess.Popen(
            [*command, "--debug", "--host", "127.0.0.1", "--port", str(port), "--data-dir", folder],
            cwd=folder,
            env=env,
        )
        self.addCleanup(server.wait, 10)
        self.addCleanup(server.terminate)
        deadline = time.monotonic() + 20
        while server.poll() is None and time.monotonic() < deadline:
            try:
                with urlopen(origin, timeout=3) as page:
                    self.assertIn(b"Acousmaton", page.read())
                break
            except URLError:
                time.sleep(0.25)
        else:
            self.fail("Server did not start")

        instance = Path(folder)
        self.assertTrue((instance / "feeds.sqlite3").is_file())
        self.assertTrue((instance / "Cache").is_dir())
        self.assertTrue((instance / "Logs" / "acousmaton.log").is_file())
        if executable and Path(executable).with_name("acousmaton.toml").is_file():
            self.assertTrue((instance / "acousmaton.toml").is_file())

        def post(path, data, cookie="", expected=200):
            request = Request(
                origin + path,
                data=json.dumps(data).encode(),
                headers={"Content-Type": "application/json", "Cookie": cookie},
            )
            with urlopen(request, timeout=60) as response:
                self.assertEqual(response.status, expected)
                return json.load(response), response.headers.get("Set-Cookie", "").split(";")[0]

        def activity():
            request = Request(origin + "/api/admin/activity", headers={"Cookie": admin})
            with urlopen(request, timeout=10) as response:
                return json.load(response)

        _, admin = post("/api/setup", {"username": "tester", "password": secrets.token_urlsafe()})
        invite, _ = post("/api/admin/invites", {"feed_limit": 1, "transcode_limit": 1}, admin, 201)
        _, member = post(
            "/api/register",
            {"username": "listener", "password": secrets.token_urlsafe(), "code": invite["code"]},
        )
        for path in ("/admin", "/static/admin.js", "/static/common.js"):
            with urlopen(Request(origin + path, headers={"Cookie": admin}), timeout=10) as response:
                self.assertEqual(response.status, 200)

        def subscribe(source, cookie):
            feed, _ = post("/api/feeds", {"url": source}, cookie, 201)
            self.assertTrue(feed["feed_url"].startswith(origin + "/feeds/"))
            with urlopen(feed["feed_url"], timeout=10) as response:
                items = ET.fromstring(response.read()).findall("channel/item")
            self.assertTrue(items)
            for item in items:
                audio = item.find("enclosure").get("url")
                video = urlsplit(audio).path.rsplit("/", 1)[-1].removesuffix(".mp3")
                self.assertEqual(item.findtext("guid"), f"acousmaton-{feed['id']}-{video}")
            return items

        subscribe("https://www.youtube.com/playlist?list=PL2aBZuCeDwlRaF6AIey7ulmW1X0SHI1mQ", admin)
        original = subscribe("@NASA", admin)
        items = subscribe("@NASA", member)
        self.assertNotEqual(original[0].findtext("guid"), items[0].findtext("guid"))
        enclosure = next(
            item.find("enclosure")
            for item in items
            if 0 < int(item.find("enclosure").get("length")) < 5000000
        )
        url = enclosure.get("url")
        length = int(enclosure.get("length"))
        with urlopen(Request(url, method="HEAD"), timeout=10) as response:
            self.assertEqual(int(response.headers["Content-Length"]), length)
        self.assertEqual(activity()["received_bytes"], 0)
        with urlopen(url, timeout=120) as response:
            audio = response.read()
            self.assertEqual(len(audio), length)
            self.assertTrue(audio.startswith(b"ID3" if urlsplit(url).query else b"\xff\xfb"))
        with urlopen(Request(url, headers={"Range": "bytes=1024-2047"}), timeout=10) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.read(), audio[1024:2048])
        for _ in range(100):
            status = activity()
            if not status["active"]:
                break
            time.sleep(0.1)
        self.assertTrue(status["debug"])
        self.assertEqual(status["active"], 0)
        self.assertEqual(status["downloads"], 0)
        self.assertGreater(status["received_bytes"], 0)
        self.assertEqual(status["sent_bytes"], length + 1024)
        log = (instance / "Logs" / "acousmaton.log").read_text(encoding="utf-8")
        self.assertIn("yt-dlp finished bytes=", log)
        self.assertIn("FFmpeg exit=0", log)
        self.assertIn("First MP3 block", log)
        for secret in (admin, member, invite["code"], url.split("/")[-2], "googlevideo.com"):
            self.assertNotIn(secret, log)
