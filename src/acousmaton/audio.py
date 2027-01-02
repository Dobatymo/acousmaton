"""Live MP3 conversion with a small, process-local file cache for seeking."""

import logging
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from functools import partial
from pathlib import Path
from typing import BinaryIO

from deno import find_deno_bin
from imageio_ffmpeg import get_ffmpeg_exe

from .database import DEFAULT_WORKERS
from .diagnostics import debug_enabled, redact
from .traffic import Traffic
from .youtube import VIDEO_ID, Episode

log = logging.getLogger(__name__)
PROGRESS = "acousmaton-bytes:"
STDERR_LIMIT = 4096
STALL_SECONDS = 120

# MPEG-1 Layer III at 48 kHz and 128 kb/s has exactly 384 bytes per 24 ms frame.
FRAME_BYTES = 384
BLOCK = 64 * 1024


class AudioError(Exception):
    """The upstream stream or encoder failed."""


class _DownloadError(AudioError):
    """yt-dlp failed to supply the audio source."""


class TranscodeLimit(AudioError):
    """All of this owner's transcode slots are in use."""


class WorkersBusy(AudioError):
    """The whole server has reached its transcode limit."""


def mp3_length(duration: int, tag: bytes = b"") -> int:
    if not duration:
        return 0
    # Allow for whole-second timestamps and encoder delay. FFmpeg pads the tail
    # and caps the frame count so HEAD and Range work before the first download.
    return len(tag) + ((duration * 1000 + 1000 + 23) // 24) * FRAME_BYTES


def downloader_args(video_id: str, *, debug: bool = False) -> list[str]:
    if not VIDEO_ID.fullmatch(video_id):
        raise ValueError("Invalid video ID")
    return [
        "--ignore-config",
        "--no-cache-dir",
        "--no-playlist",
        *([] if debug else ["--quiet", "--no-warnings"]),
        # With -o -, yt-dlp sends progress to stderr, separate from the media pipe.
        "--progress",
        "--newline",
        "--progress-delta",
        "0.5",
        "--progress-template",
        "download:" + PROGRESS + "%(progress.downloaded_bytes)s",
        "--js-runtimes",
        f"deno:{find_deno_bin()}",
        "--socket-timeout",
        "20",
        "--retries",
        "2",
        "--extractor-retries",
        "2",
        "--format",
        "bestaudio[protocol=https]/bestaudio/best",
        "--output",
        "-",
        f"https://www.youtube.com/watch?v={video_id}",
    ]


def _read_stderr(pipe: BinaryIO, stage: str, traffic: Traffic | None) -> None:
    """Drain both workers concurrently, even when diagnostics are disabled."""
    received = 0
    last_report = 0.0
    with traffic.download() if traffic else nullcontext():
        while line := pipe.readline(STDERR_LIMIT):
            message = line.decode("utf-8", errors="replace").strip()
            # Discard the rest of an oversized line. Its tail could contain
            # part of a signed URL without the scheme needed for redaction.
            while len(line) == STDERR_LIMIT and not line.endswith(b"\n"):
                line = pipe.readline(STDERR_LIMIT)
            if message.startswith(PROGRESS):
                value = message.removeprefix(PROGRESS)
                if traffic and value.isascii() and value.isdecimal() and len(value) <= 20:
                    # Retries and the final report can repeat a byte offset.
                    current = int(value)
                    if current > received:
                        traffic.record(received=current - received)
                        received = current
                        now = time.monotonic()
                        if now - last_report >= 10:
                            log.debug("yt-dlp progress bytes=%d", received)
                            last_report = now
                continue
            if message:
                level = logging.ERROR if message.startswith("ERROR:") else logging.DEBUG
                log.log(level, "%s | %s", stage, redact(message)[:1024])
    if traffic:
        log.debug("yt-dlp finished bytes=%d", received)


@contextmanager
def _process(command: list[str], stdin, stage: str, traffic: Traffic | None = None):
    started = time.monotonic()
    with subprocess.Popen(
        command, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        reader = threading.Thread(
            target=_read_stderr,
            args=(process.stderr, stage, traffic),
            name=f"{threading.current_thread().name}-{stage}",
            daemon=True,
        )
        try:
            reader.start()
            log.debug("%s started pid=%d", stage, process.pid)
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            if reader.ident is not None:
                reader.join()
            log.debug(
                "%s exit=%d elapsed=%.2fs", stage, process.returncode, time.monotonic() - started
            )


@contextmanager
def _watch_output(encoder: subprocess.Popen):
    """Bound a blocked pipe read even when no HTTP readers remain."""
    finished = threading.Event()
    deadline = time.monotonic() + STALL_SECONDS

    def progress():
        nonlocal deadline
        deadline = time.monotonic() + STALL_SECONDS

    def watch():
        while not finished.wait(deadline - time.monotonic()):
            if time.monotonic() >= deadline:
                # Unblock stdout so the normal process cleanup stops the downloader too.
                log.error("No audio output for %s seconds. Stopping FFmpeg.", STALL_SECONDS)
                encoder.kill()
                return

    watcher = threading.Thread(target=watch, name="audio-watch", daemon=True)
    watcher.start()
    try:
        yield progress
    finally:
        finished.set()
        watcher.join()


def encode(command: list[str], duration: int, *, traffic: Traffic) -> Iterator[bytes]:
    remaining = mp3_length(duration) if duration else None
    ffmpeg = [
        get_ffmpeg_exe(),
        "-nostdin",
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "info" if debug_enabled() else "error",
        "-i",
        "pipe:0",
        "-map",
        "0:a:0",
        "-map_metadata",
        "-1",
        "-codec:a",
        "libmp3lame",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-b:a",
        "128k",
        "-write_xing",
        "0",
        "-id3v2_version",
        "0",
    ]
    if remaining:
        ffmpeg += ["-af", "apad=pad_dur=3", "-frames:a", str(remaining // FRAME_BYTES)]
    ffmpeg += ["-f", "mp3", "pipe:1"]
    with (
        _process(command, subprocess.DEVNULL, "yt-dlp", traffic) as source,
        _process(ffmpeg, source.stdout, "FFmpeg") as encoder,
        _watch_output(encoder) as progress,
    ):
        source.stdout.close()
        # FFmpeg can flush a few extra MP3 frames after reaching -frames:a.
        while chunk := encoder.stdout.read1(16 * 1024):
            progress()
            if remaining is not None:
                chunk = chunk[:remaining]
                remaining -= len(chunk)
            if chunk:
                yield chunk
        if encoder.wait():
            if source.poll():
                raise _DownloadError(
                    f"Exit codes: yt-dlp {source.returncode}, FFmpeg {encoder.returncode}."
                )
            raise AudioError(f"FFmpeg exited with status {encoder.returncode}.")
        try:
            if source.wait(timeout=15):
                raise AudioError(f"yt-dlp exited with status {source.returncode}.")
        except subprocess.TimeoutExpired:
            raise AudioError("yt-dlp did not exit within 15 seconds of FFmpeg.") from None


def transcode(episode: Episode, *, traffic: Traffic) -> Iterator[bytes]:
    debug = debug_enabled()
    if getattr(sys, "frozen", False):
        command = [sys.executable, "--audio-worker", episode.id]
        if debug:
            command.append("--debug")
    else:
        command = [sys.executable, "-m", "yt_dlp", *downloader_args(episode.id, debug=debug)]
    started = False
    try:
        for block in encode(command, episode.duration, traffic=traffic):
            started = True
            yield block
    except _DownloadError as exc:
        # YouTube can reject a freshly selected media URL with HTTP 403. Get
        # fresh URLs once, before any MP3 bytes have reached the shared stream.
        if started:
            raise
        log.warning("Retrying audio with format checks video=%s: %s", episode.id, exc)
        yield from encode([*command, "--check-formats"], episode.duration, traffic=traffic)


class Stream:
    """One writer and potentially many independent HTTP readers."""

    def __init__(self, owner_id: int, cache_dir: Path | None = None):
        self.owner_id = owner_id
        # Eviction can precede the last HTTP reader releasing this stream.
        self._file = tempfile.TemporaryFile(dir=cache_dir)  # noqa: SIM115
        weakref.finalize(self, self._file.close)
        self._condition = threading.Condition()
        self.written = 0
        self.done = False
        self.failed = False

    def produce(self, episode: Episode, convert: Callable[[Episode], Iterator[bytes]]):
        started = time.monotonic()
        expected = mp3_length(episode.duration)
        log.debug("Conversion started duration=%ds expected_bytes=%d", episode.duration, expected)
        try:
            for block in convert(episode):
                if not self.written:
                    log.debug("First MP3 block after %.2fs", time.monotonic() - started)
                with self._condition:
                    self._file.seek(self.written)
                    self.written += self._file.write(block)
                    self._condition.notify_all()
            if not self.written or (expected and self.written != expected):
                raise AudioError(f"Incomplete audio: {self.written} bytes, expected {expected}.")
        except Exception:
            log.exception("Audio conversion failed for %s", episode.id)
            self.failed = True
        finally:
            log.debug(
                "Conversion ended bytes=%d elapsed=%.2fs", self.written, time.monotonic() - started
            )
            with self._condition:
                self.done = True
                self._condition.notify_all()

    def wait(self, offset: int | None = None) -> int:
        with self._condition:
            ready = self._condition.wait_for(
                lambda: self.done or (offset is not None and self.written > offset), timeout=120
            )
            if not ready or self.failed:
                log.debug(
                    "Audio wait failed offset=%s available=%d timeout=%s",
                    offset,
                    self.written,
                    not ready,
                )
                raise AudioError("Audio unavailable. Check the server log and try again.")
            return self.written

    def read(self, start: int, end: int | None) -> Iterator[bytes]:
        while end is None or start < end:
            available = self.wait(start)
            if start >= available:
                break
            size = min(BLOCK, (min(available, end) if end is not None else available) - start)
            with self._condition:
                self._file.seek(start)
                block = self._file.read(size)
            start += len(block)
            yield block


class AudioCache:
    def __init__(
        self,
        convert: Callable[[Episode], Iterator[bytes]] | None = None,
        *,
        cache_dir: Path | None = None,
    ):
        self.traffic = Traffic()
        self._convert = convert or partial(transcode, traffic=self.traffic)
        self._cache_dir = cache_dir
        self._lock = threading.Lock()
        self._streams: OrderedDict[tuple[str, int], Stream] = OrderedDict()

    def active(self, owner_id: int | None = None) -> int:
        counts = self.active_by_owner()
        return counts.total() if owner_id is None else counts[owner_id]

    def active_by_owner(self) -> Counter[int]:
        with self._lock:
            return Counter(s.owner_id for s in self._streams.values() if not s.done)

    def get(
        self,
        episode: Episode,
        *,
        owner_id: int,
        transcode_limit: int,
        workers: int,
    ) -> Stream:
        key = (episode.id, episode.duration)
        with self._lock:
            stream = self._streams.get(key)
            if stream and not stream.failed:
                # A second listener, seek or cache hit starts no new work.
                log.debug(
                    "Reusing %s audio video=%s", "cached" if stream.done else "active", episode.id
                )
                self._streams.move_to_end(key)
                return stream
            active = [s.owner_id for s in self._streams.values() if not s.done]
            if active.count(owner_id) >= transcode_limit:
                log.debug(
                    "Owner transcode limit reached video=%s limit=%d", episode.id, transcode_limit
                )
                raise TranscodeLimit("This feed owner has reached their transcode limit.")
            if len(active) >= workers:
                log.debug("Server transcode limit reached video=%s limit=%d", episode.id, workers)
                raise WorkersBusy("All audio workers are busy. Try again shortly.")
            for old_key, old in list(self._streams.items()):
                if len(self._streams) < max(workers, DEFAULT_WORKERS):
                    break
                if old.done:
                    # Active readers still hold their file until they finish.
                    log.debug("Evicting audio video=%s", old_key[0])
                    del self._streams[old_key]
            stream = Stream(owner_id, self._cache_dir)
            threading.Thread(
                target=stream.produce,
                args=(episode, self._convert),
                name=f"audio-{episode.id}",
                daemon=True,
            ).start()
            self._streams[key] = stream
            return stream
