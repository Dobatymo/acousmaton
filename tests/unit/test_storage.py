import io
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from acousmaton import cli
from acousmaton.audio import AudioCache
from acousmaton.storage import Storage
from acousmaton.youtube import Episode


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dirs = SimpleNamespace(
            user_data_path=self.root / "data",
            user_config_path=self.root / "config",
            user_cache_path=self.root / "cache",
            user_log_path=self.root / "logs",
        )
        self.platform = self.enterContext(
            patch("acousmaton.storage.PlatformDirs", return_value=self.dirs)
        )
        self.enterContext(chdir(self.root))
        self.paths = Storage.resolve()
        self.episode = Episode("abcdefghijk", "Example", "", 0, 1234, published_exact=False)

    def test_show_paths_uses_platformdirs_without_writing(self):
        self.platform.assert_called_once_with("Acousmaton", appauthor=False)
        self.assertEqual(self.paths.database, self.dirs.user_data_path / "feeds.sqlite3")
        self.assertEqual(self.paths.config, self.dirs.user_config_path / "acousmaton.toml")
        self.assertEqual(self.paths.cache, self.dirs.user_cache_path)
        self.assertEqual(self.paths.log, self.dirs.user_log_path / "acousmaton.log")
        with (
            patch.object(sys, "argv", ["acousmaton", "--show-paths"]),
            redirect_stdout(io.StringIO()) as out,
        ):
            cli.main()
        for path in (self.paths.database, self.paths.config, self.paths.cache, self.paths.log):
            self.assertIn(str(path), out.getvalue())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_prepare_only_creates_directories(self):
        self.paths.prepare()
        self.assertTrue(self.paths.database.parent.is_dir())
        self.assertTrue(self.paths.cache.is_dir())
        self.assertTrue(self.paths.log.parent.is_dir())
        self.assertFalse(self.paths.database.exists())
        self.assertFalse(self.paths.config.exists())

    def test_config_import_respects_edits_and_cli_overrides(self):
        template = self.root / "acousmaton.toml"
        template.write_text('port=8080\nhost="*"\n', encoding="utf-8")
        self.assertEqual(self.paths.read_config()["port"], 8080)
        self.paths.config.write_text('port=12345\nhost="127.0.0.1"\n', encoding="utf-8")
        with (
            patch.object(sys, "argv", ["acousmaton", "--port", "15555"]),
            patch.object(cli, "_configure_logging") as logging,
            patch.object(cli, "serve") as serve,
        ):
            cli.main()
        self.assertEqual(serve.call_args.kwargs["port"], 15555)
        self.assertEqual(serve.call_args.kwargs["host"], "127.0.0.1")
        logging.assert_called_once_with(self.paths.log)
        self.assertTrue(self.paths.database.exists())
        self.assertEqual(self.paths.read_config()["port"], 12345)

    def test_invalid_template_is_not_installed(self):
        (self.root / "acousmaton.toml").write_text("bad toml", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.paths.read_config()
        self.assertFalse(self.paths.config.exists())

    def test_logging_and_chapter_defaults_config_and_cli_overrides(self):
        self.paths.config.parent.mkdir()
        config = "debug=true\nlog_requests=true\nembed_mp3_chapters=false"
        for settings, flags, debug, requests, embed in (
            ("", [], False, False, True),
            (config, [], True, True, False),
            (
                config,
                ["--no-debug", "--no-log-requests", "--embed-mp3-chapters"],
                False,
                False,
                True,
            ),
            ("debug=false", ["--debug"], True, False, True),
            ("", ["--log-requests", "--no-embed-mp3-chapters"], False, True, False),
        ):
            self.paths.config.write_text(settings, encoding="utf-8")
            with (
                self.subTest(settings=settings, flags=flags),
                patch.object(sys, "argv", ["acousmaton", *flags]),
                patch.object(cli, "_configure_logging"),
                patch.object(cli, "set_debug") as configure,
                patch.object(cli, "create_app") as create,
                patch.object(cli, "serve"),
            ):
                cli.main()
                configure.assert_called_once_with(debug)
                self.assertEqual(create.call_args.kwargs["log_requests"], requests)
                self.assertEqual(create.call_args.kwargs["embed_mp3_chapters"], embed)

    def test_config_switches_require_booleans(self):
        self.paths.config.parent.mkdir()
        for name in ("debug", "log_requests", "embed_mp3_chapters"):
            self.paths.config.write_text(f'{name}="false"', encoding="utf-8")
            with (
                self.subTest(name=name),
                patch.object(sys, "argv", ["acousmaton"]),
                redirect_stderr(io.StringIO()) as output,
                self.assertRaises(SystemExit),
            ):
                cli.main()
            self.assertIn(f"Set {name} to true or false", output.getvalue())

    def test_explicit_instance_uses_bundle_template_and_no_default_library(self):
        self.paths.database.parent.mkdir()
        self.paths.database.write_bytes(b"default instance")
        exe = self.root / "dist" / "acousmaton.exe"
        exe.parent.mkdir()
        exe.with_name("acousmaton.toml").write_text("port=8080", encoding="utf-8")
        instance = self.root / "independent"
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "executable", str(exe)),
        ):
            paths = Storage.resolve(instance)
            self.assertEqual(paths.read_config(), {"port": 8080})
            paths.prepare()
        self.assertFalse(paths.database.exists())
        self.assertEqual(self.paths.database.read_bytes(), b"default instance")
        self.assertFalse(self.dirs.user_config_path.exists())
        for path in (paths.database, paths.config, paths.cache, paths.log):
            self.assertTrue(path.is_relative_to(instance))

    def test_audio_uses_temporary_file_in_configured_cache(self):
        self.paths.prepare()
        with patch(
            "acousmaton.audio.tempfile.TemporaryFile", wraps=tempfile.TemporaryFile
        ) as temporary:
            cache = AudioCache(lambda _: iter([b"audio"]), cache_dir=self.paths.cache)
            stream = cache.get(self.episode, owner_id=1, transcode_limit=2, workers=4)
            self.assertEqual(stream.wait(), 5)
            temporary.assert_called_once_with(dir=self.paths.cache)
            del stream, cache
        self.assertEqual(list(self.paths.cache.iterdir()), [])
