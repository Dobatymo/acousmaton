"""Dashboard origin checks and sign-in throttling. Players authenticate by URL."""

import threading
import time
from ipaddress import ip_address
from urllib.parse import urlsplit

from flask import Request

COOKIE = "acousmaton_session"


def is_local(request: Request) -> bool:
    # Check both ends. A public request with a spoofed Host header must not gain access.
    return request.remote_addr in {"127.0.0.1", "::1", "::ffff:127.0.0.1"} and urlsplit(
        request.host_url
    ).hostname in {"127.0.0.1", "::1", "localhost"}


def link_origin(request: Request, public_url: str) -> str:
    direct = request.host_url.rstrip("/")
    if not public_url or is_local(request):
        return direct
    try:
        peer = ip_address(request.remote_addr or "")
        host = ip_address(urlsplit(direct).hostname or "")
    except ValueError:
        return public_url
    if peer.is_private and host.is_private and not host.is_loopback:
        return direct
    return public_url


class LoginThrottle:
    """Count all sign-in attempts from a peer in a rolling one-minute window."""

    def __init__(self):
        self._lock = threading.Lock()
        self._attempts: dict[str, list[float]] = {}

    def allow(self, peer: str) -> bool:
        with self._lock:
            now = time.monotonic()
            cutoff = now - 60
            if len(self._attempts) >= 4096:
                self._attempts = {k: v for k, v in self._attempts.items() if v[-1] > cutoff}
                if len(self._attempts) >= 4096 and peer not in self._attempts:
                    return False
            times = [t for t in self._attempts.get(peer, []) if t > cutoff]
            if len(times) >= 10:
                return False
            self._attempts[peer] = [*times, now]
            return True
