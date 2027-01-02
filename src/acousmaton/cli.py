import argparse
import logging
import sqlite3
import sys
import threading
from getpass import getpass
from logging.handlers import RotatingFileHandler
from pathlib import Path

import yt_dlp
from waitress import serve

from . import dates
from .accounts import Accounts
from .audio import AudioCache, downloader_args
from .diagnostics import LogFormatter, set_debug
from .library import Library
from .storage import Storage
from .web import create_app, public_origin


def _configure_logging(path: Path) -> None:
    handlers = [
        logging.StreamHandler(),
        RotatingFileHandler(path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"),
    ]
    formatter = LogFormatter("%(asctime)s %(levelname)s [%(threadName)s] %(message)s")
    for handler in handlers:
        handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=handlers)


def main() -> None:
    if len(sys.argv) >= 3 and sys.argv[1] == "--audio-worker":
        # A frozen executable cannot invoke "python -m yt_dlp" to supply audio.
        args = downloader_args(sys.argv[2], debug="--debug" in sys.argv[3:])
        if "--check-formats" in sys.argv[3:]:
            args.append("--check-formats")
        yt_dlp.main(args)
        return

    parser = argparse.ArgumentParser(
        prog="acousmaton", description="Personal YouTube podcast server"
    )
    parser.add_argument("--host", help="Listen address")
    parser.add_argument("--port", type=int, help="HTTP port")
    parser.add_argument("--base-url", help="External URL for feeds and audio")
    parser.add_argument(
        "--debug", action=argparse.BooleanOptionalAction, help="Enable detailed diagnostic logging"
    )
    parser.add_argument(
        "--log-requests", action=argparse.BooleanOptionalAction, help="Log HTTP request summaries"
    )
    parser.add_argument(
        "--embed-mp3-chapters",
        action=argparse.BooleanOptionalAction,
        help="Link to MP3s with embedded chapters in RSS (default on)",
    )
    parser.add_argument(
        "--data-dir", type=Path, help="Use an isolated directory for all Acousmaton files"
    )
    parser.add_argument("--show-paths", action="store_true", help="Print storage paths and exit")
    parser.add_argument(
        "--reset-password", metavar="USERNAME", help="Set a new password on this server and exit"
    )
    args = parser.parse_args()
    paths = Storage.resolve(args.data_dir)
    if args.show_paths:
        print(f"Database  {paths.database}")
        print(f"Config    {paths.config}")
        print(f"Cache     {paths.cache}")
        print(f"Log       {paths.log}")
        return
    try:
        settings = paths.read_config()
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.host is None:
        args.host = settings.get("host", "127.0.0.1")
    if args.port is None:
        args.port = settings.get("port", 8080)
    if args.base_url is None:
        args.base_url = settings.get("base_url")
    for name, default in (("debug", False), ("log_requests", False), ("embed_mp3_chapters", True)):
        if getattr(args, name) is None:
            setattr(args, name, settings.get(name, default))
        if not isinstance(getattr(args, name), bool):
            parser.error(f"Set {name} to true or false.")
    if type(args.port) is not int or not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535.")
    if not isinstance(args.host, str) or not args.host:
        parser.error("Invalid listen address.")
    if args.base_url is not None and not isinstance(args.base_url, str):
        parser.error("Invalid base URL.")
    try:
        if args.base_url is not None:
            args.base_url = public_origin(args.base_url)
        paths.prepare()
        _configure_logging(paths.log)
        set_debug(args.debug)
        library = Library(paths.database)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    if args.reset_password:
        password = getpass("New password: ")
        if password != getpass("Confirm password: "):
            parser.error("Passwords did not match.")
        try:
            Accounts(library.path).reset_password(args.reset_password, password)
        except ValueError as exc:
            parser.error(str(exc))
        logging.info("Password changed and existing sessions signed out.")
        return
    app = create_app(
        library,
        args.base_url,
        AudioCache(cache_dir=paths.cache),
        log_requests=args.log_requests,
        embed_mp3_chapters=args.embed_mp3_chapters,
    )
    stop = threading.Event()
    worker = threading.Thread(target=library.run, args=(stop,), name="refresh", daemon=True)
    worker.start()
    date_worker = threading.Thread(
        target=dates.run, args=(library.path, stop), name="dates", daemon=True
    )
    date_worker.start()
    try:
        logging.info("Acousmaton | Database %s", paths.database)
        logging.info("Configuration %s", paths.config)
        logging.info(
            "log_requests=%s embed_mp3_chapters=%s", args.log_requests, args.embed_mp3_chapters
        )
        logging.info("Manage feeds at http://127.0.0.1:%s/", args.port)
        if args.base_url:
            logging.info("External links use %s", args.base_url)
        proxy = {}
        if args.base_url and args.base_url.startswith("https://"):
            # Only a reverse proxy on this host may supply these headers.
            proxy = dict(
                trusted_proxy="127.0.0.1",
                trusted_proxy_headers={"x-forwarded-proto", "x-forwarded-for"},
            )
        serve(app, host=args.host, port=args.port, threads=10, max_request_body_size=8192, **proxy)
    finally:
        stop.set()
        worker.join(timeout=2)
        date_worker.join(timeout=2)
