"""Opt-in application tracing. Keep library and framework debug modes off."""

import logging
import re
import sys

from yt_dlp.version import __version__ as ytdlp_version

_log = logging.getLogger("acousmaton")
_ansi = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")
_url = re.compile(r"""https?://[^\s<>"']+""", re.I)
_origin = re.compile(r"https?://[\w.:\[\]-]+/?", re.I)
_private_path = re.compile(r"/(?:feeds|audio|chapters)/[^\s?#/]+", re.I)
_private_slug = re.compile(r"[a-f0-9]{24}-[a-f0-9]{32}", re.I)
_client = re.compile(r"\b(AppleCoreMedia|ApplePodcasts|Podcasts|iTunes|CFNetwork|curl)\b", re.I)
_credentials = re.compile(
    r"""\b(?:authorization|cookie|password|(?:access_|refresh_)?token|access_key|acousmaton_session"""
    r"""|sig(?:nature)?|invite(?:_code)?)['"]?\s*[:=]\s*.*""",
    re.I,
)


def debug_enabled() -> bool:
    return _log.isEnabledFor(logging.DEBUG)


def client_hint(user_agent: str) -> str:
    """Keep only a known product name. A full User-Agent can include device details."""
    match = _client.search(user_agent)
    return match[0] if match else "other"


def set_debug(enabled: bool) -> None:
    _log.setLevel(logging.DEBUG if enabled else logging.INFO)
    _log.info("Debug logging %s", "enabled" if enabled else "disabled")
    _log.debug(
        "Python %s yt-dlp %s standalone=%s",
        sys.version.split()[0],
        ytdlp_version,
        getattr(sys, "frozen", False),
    )


def redact(message: str) -> str:
    message = _ansi.sub("", message)
    message = _url.sub(lambda m: m[0] if _origin.fullmatch(m[0]) else "[URL]", message)
    message = _private_path.sub("/[private]", message)
    message = _private_slug.sub("[private]", message)
    return _credentials.sub("[redacted]", message)


class LogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Scrub tracebacks and framework errors as well as application messages.
        return redact(super().format(record))
