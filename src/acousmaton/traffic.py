"""Process-local media traffic. One download may serve many HTTP requests."""

import logging
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager

log = logging.getLogger(__name__)


class Traffic:
    WINDOW = 5
    HISTORY = 60

    def __init__(self):
        self._lock = threading.Lock()
        self._downloads = self._streams = 0
        self._received = self._sent = 0
        self._seconds: deque[list[int]] = deque(maxlen=self.HISTORY + 1)

    @contextmanager
    def download(self) -> Iterator[None]:
        with self._lock:
            self._downloads += 1
        try:
            yield
        finally:
            with self._lock:
                self._downloads -= 1

    def serve(self, blocks: Iterator[bytes], video_id: str) -> Iterator[bytes]:
        started = time.monotonic()
        sent = 0
        complete = False
        with self._lock:
            self._streams += 1
        try:
            for block in blocks:
                self.record(sent=len(block))
                sent += len(block)
                yield block
            complete = True
        finally:
            with self._lock:
                self._streams -= 1
            log.debug(
                "Audio response video=%s bytes=%d complete=%s elapsed=%.2fs",
                video_id,
                sent,
                complete,
                time.monotonic() - started,
            )

    def record(self, *, received: int = 0, sent: int = 0) -> None:
        with self._lock:
            now = int(time.monotonic())
            if not self._seconds or self._seconds[-1][0] != now:
                self._seconds.append([now, 0, 0])
            self._seconds[-1][1] += received
            self._seconds[-1][2] += sent
            self._received += received
            self._sent += sent

    def snapshot(self) -> dict:
        with self._lock:
            now = int(time.monotonic())
            samples = {t: (rx, tx) for t, rx, tx in self._seconds}
            result = {
                "downloads": self._downloads,
                "streams": self._streams,
                "received_bytes": self._received,
                "sent_bytes": self._sent,
            }
        # Use completed seconds so a partial bucket never lowers a steady rate.
        history = [samples.get(t, (0, 0)) for t in range(now - self.HISTORY, now)]
        recent = history[-self.WINDOW :]
        return dict(
            **result,
            history=history,
            received_bytes_per_second=sum(rx for rx, _ in recent) / self.WINDOW,
            sent_bytes_per_second=sum(tx for _, tx in recent) / self.WINDOW,
        )
