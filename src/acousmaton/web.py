"""HTTP interface for feed administration and private podcast players."""

import logging
import secrets
import time
from itertools import chain
from urllib.parse import urlsplit

from flask import Flask, Response, g, jsonify, request, session
from flask.sessions import SecureCookieSessionInterface
from flask_login import LoginManager, current_user, login_user, logout_user
from werkzeug.http import parse_range_header

from . import rss
from .access import COOKIE, LoginThrottle, is_local, link_origin
from .accounts import SESSION_SECONDS, AccountError, Accounts
from .audio import AudioCache, AudioError, TranscodeLimit, WorkersBusy, mp3_length
from .chapters import chapter_markers, chapter_tag, chapter_version
from .database import EditConflict
from .diagnostics import client_hint, debug_enabled, set_debug
from .library import DEFAULT_INTERVAL, Feed, FeedLimit, FeedMissing, FeedSummary, Library
from .youtube import VIDEO_ID, Episode, SourceError, is_playlist

log = logging.getLogger(__name__)


def public_origin(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or any(c.isspace() for c in value)
    ):
        raise ValueError("Use an HTTP(S) origin, for example https://pod.example.org")
    if parsed.port == 0:
        raise ValueError("Invalid port")
    return value.rstrip("/")


def audio_response(cache: AudioCache, episode: Episode, *, feed: Feed) -> Response:
    def get_stream():
        return cache.get(
            episode,
            owner_id=feed.owner_id,
            transcode_limit=feed.transcode_limit,
            workers=feed.workers,
        )

    stream = None
    versions = request.args.getlist("chapters")
    tag = chapter_tag(episode) if versions else b""
    if versions and (not tag or versions != [chapter_version(tag)]):
        return Response(status=410, headers={"Cache-Control": "no-store"})
    g.mp3 = "tagged" if tag else "plain"
    size = mp3_length(episode.duration, tag)
    requested = request.headers.get("Range")
    start, end = 0, None
    if requested:
        ranges = parse_range_header(requested)
        if not ranges or ranges.units != "bytes" or len(ranges.ranges) != 1:
            headers = {"Content-Range": f"bytes */{size}"} if size else {}
            return Response(status=416, headers=headers)
        start, end = ranges.ranges[0]  # Exclusive end, or a negative start for a suffix.

    # The ID3 prefix is available even when the total length is unknown until EOF.
    tag_only = end is not None and end <= len(tag)
    if not size and not tag_only and (requested or request.method == "HEAD"):
        stream = get_stream()
        size = len(tag) + stream.wait()
    if size:
        if start >= size:
            return Response(status=416, headers={"Content-Range": f"bytes */{size}"})
        if start < 0:
            start = max(0, size + start)
        end = min(end, size) if end is not None else size
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-transform",
    }
    if requested:
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{size or '*'}"
    if end is not None:
        headers["Content-Length"] = str(end - start)
    log.debug("Audio request video=%s start=%d end=%s size=%d", episode.id, start, end, size)
    body = None
    if request.method != "HEAD":
        # The shared cache holds only MP3 audio frames. A range can cover the
        # chapter tag, the frames, or both. Tag-only probes need no transcode.
        prefix = (tag[start:end],) if start < len(tag) else ()
        frames = ()
        if end is None or end > len(tag):
            offset = max(0, start - len(tag))
            stream = stream or get_stream()
            stream.wait(offset)  # Fail cleanly before committing a 200/206 response.
            frames = stream.read(offset, None if end is None else end - len(tag))
        body = cache.traffic.serve(chain(prefix, frames), episode.id)
    return Response(body, status=206 if requested else 200, headers=headers, mimetype="audio/mpeg")


class DashboardCookies(SecureCookieSessionInterface):
    def get_cookie_secure(self, app: Flask) -> bool:
        return request.is_secure


def payload() -> dict:
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ValueError("Expected a JSON object.")
    return body


def edit_payload() -> tuple[dict, dict]:
    changes = payload().copy()
    expected = changes.pop("expected", None)
    if (
        not isinstance(expected, dict)
        or expected.keys() != changes.keys()
        or any(type(value) is not type(changes[key]) for key, value in expected.items())
    ):
        raise ValueError("Provide the original value of each edited field.")
    return changes, expected


def create_app(
    library: Library,
    base_url: str = "",
    audio: AudioCache | None = None,
    *,
    log_requests: bool = False,
    embed_mp3_chapters: bool = True,
) -> Flask:
    app = Flask(__name__)
    request_level = logging.INFO if log_requests else logging.DEBUG
    app.config.update(
        MAX_CONTENT_LENGTH=8192,
        SECRET_KEY=secrets.token_bytes(32),
        SESSION_COOKIE_NAME=COOKIE,
        SESSION_COOKIE_SAMESITE="Strict",
        SESSION_COOKIE_HTTPONLY=True,
        PERMANENT_SESSION_LIFETIME=SESSION_SECONDS,
        SESSION_REFRESH_EACH_REQUEST=False,
    )
    app.session_interface = DashboardCookies()
    audio = audio or AudioCache()
    accounts = Accounts(library.path)
    manager = LoginManager(app)
    throttle = LoginThrottle()
    base_url = public_origin(base_url) if base_url else ""

    @manager.user_loader
    def load_user(token):
        # Keep remote HTTP sessions separate from localhost and HTTPS sessions.
        return accounts.load(token) if session.get("remote_http") == g.remote_http else None

    def subscription_links(slug: str) -> dict:
        return {
            "feed_url": rss.feed_url(g.origin, slug),
            "external_url": rss.feed_url(base_url, slug) if base_url else None,
        }

    def session_json(*args, **kwargs):
        # The account can be revoked while feed or admin data is being collected.
        if g.viewer:
            viewer = accounts.load(g.viewer.token)
            if not viewer or viewer.admin != g.admin:
                raise AccountError("Your access changed. Sign in again.")
        return jsonify(*args, **kwargs)

    def summary(feed: FeedSummary) -> dict:
        own = g.viewer is not None and g.viewer.id == feed.owner_id
        manage = own or g.admin
        result = {
            "id": feed.id,
            "own": own,
            "manage": manage,
            "owner": feed.owner if g.admin else None,
            "paused": not feed.enabled,
            "url": feed.url,
            "kind": "Playlist" if is_playlist(feed.url) else "Channel",
            "title": feed.title,
            "cover": rss.cover(feed),
            "episodes": feed.episode_count,
            "interval": feed.interval,
            "updated": feed.updated,
            "due": feed.due,
            "error": feed.error if manage else "",
            "public": feed.public,
            **subscription_links(feed.slug),
        }
        if feed.public and manage:
            result["private_links"] = subscription_links(feed.private_slug)
        return result

    def feed_response(feed: Feed):
        return session_json(summary(feed))

    def check_sign_in():
        if request.endpoint == "setup" and not g.local:
            return jsonify(error="Set up the first administrator on localhost."), 403
        if not throttle.allow(request.remote_addr or ""):
            return jsonify(error="Too many attempts. Try again in a minute."), 429
        return None

    def check_management(admin_route: bool):
        if not g.viewer:
            return jsonify(error="Sign in to manage feeds."), 401
        if admin_route and not g.admin:
            raise AccountError("Administrator access required.")
        feed_id = (request.view_args or {}).get("feed_id")
        if feed_id and not g.admin and not library.owns(feed_id, g.viewer.id):
            raise FeedMissing
        return None

    @app.before_request
    def protect_management():
        if log.isEnabledFor(request_level) and request.endpoint not in {"activity", "static"}:
            g.started = time.monotonic()
        admin_route = request.path == "/admin" or request.path.startswith("/api/admin")
        read = request.method in {"GET", "HEAD", "OPTIONS"}
        public_read = read and not admin_route
        if public_read and request.endpoint != "index":
            return None

        g.local = is_local(request)
        g.remote_http = not g.local and not request.is_secure
        if not read:
            browser_origin = request.headers.get("Origin")
            if (
                not request.is_json
                or request.headers.get("Sec-Fetch-Site") == "cross-site"
                or (browser_origin and browser_origin != request.host_url.rstrip("/"))
            ):
                return jsonify(error="Use a same-origin JSON request."), 415
            if request.endpoint in {"login", "register", "setup"}:
                return check_sign_in()

        g.viewer = current_user if current_user.is_authenticated else None
        g.admin = bool(g.viewer and g.viewer.admin)
        if not admin_route:
            g.origin = link_origin(request, base_url)
        return None if public_read else check_management(admin_route)

    @app.after_request
    def set_headers(response: Response) -> Response:
        if "started" in g:
            # Endpoint names avoid logging feed keys, invite codes or query parameters.
            video = (request.view_args or {}).get("video_id", "")
            log.log(
                request_level,
                "HTTP %s endpoint=%s status=%d elapsed=%.3fs client=%s%s%s",
                request.method,
                request.endpoint,
                response.status_code,
                time.monotonic() - g.started,
                client_hint(request.headers.get("User-Agent", "")),
                f" video={video}" if VIDEO_ID.fullmatch(video) else "",
                f" mp3={g.mp3}" if "mp3" in g else "",
            )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' https://i.ytimg.com "
            "https://yt3.ggpht.com https://yt3.googleusercontent.com; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        if request.path.startswith("/api/") or request.path == "/admin":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(FeedMissing)
    def missing(_):
        return jsonify(error="Feed or episode not found."), 404

    @app.errorhandler(SourceError)
    @app.errorhandler(AudioError)
    def unavailable(exc):
        return jsonify(error=str(exc)), 502

    @app.get("/")
    def dashboard():
        return app.send_static_file("index.html")

    @app.errorhandler(AccountError)
    def denied(exc):
        return jsonify(error=str(exc)), 403

    @app.errorhandler(ValueError)
    def bad_request(exc):
        return jsonify(error=str(exc)), 400

    @app.errorhandler(FeedLimit)
    def full(exc):
        return jsonify(error=str(exc)), 409

    @app.errorhandler(EditConflict)
    def conflict(exc):
        return jsonify(error=str(exc)), 409

    @app.errorhandler(TranscodeLimit)
    @app.errorhandler(WorkersBusy)
    def busy(exc):
        status = 429 if isinstance(exc, TranscodeLimit) else 503
        return jsonify(error=str(exc)), status, {"Retry-After": "15"}

    def clear_session():
        if current_user.is_authenticated:
            accounts.logout(current_user.token)
            logout_user()
        session.clear()

    def signed_in(user):
        clear_session()
        session.permanent = True
        session["remote_http"] = g.remote_http
        login_user(user)
        return jsonify(ok=True)

    @app.post("/api/setup")
    def setup():
        data = payload()
        return signed_in(
            accounts.register(data.get("username"), data.get("password"), invitation=None)
        )

    @app.post("/api/register")
    def register():
        data = payload()
        return signed_in(
            accounts.register(
                data.get("username"), data.get("password"), invitation=data.get("code") or ""
            )
        )

    @app.post("/api/login")
    def login():
        data = payload()
        user = accounts.login(data.get("username"), data.get("password"))
        if not user:
            return jsonify(error="Invalid username or password."), 401
        return signed_in(user)

    @app.post("/api/logout")
    def logout():
        clear_session()
        return jsonify(ok=True)

    @app.get("/admin")
    def admin_page():
        return app.send_static_file("admin.html")

    @app.get("/api/admin")
    def administration():
        result = accounts.overview()
        active = audio.active_by_owner()
        for user in result["users"]:
            user["active"] = active[user["id"]]
        return session_json(
            **result, active=active.total(), viewer=current_user.id, debug=debug_enabled()
        )

    @app.get("/api/admin/activity")
    def activity():
        active = audio.active_by_owner()
        return session_json(
            **audio.traffic.snapshot(),
            active=active.total(),
            by_owner=active,
            debug=debug_enabled(),
        )

    @app.patch("/api/admin/debug")
    def change_debug():
        data = payload()
        if data.keys() != {"debug"} or not isinstance(data["debug"], bool):
            raise ValueError("Set debug to true or false.")
        with accounts.admin_write(g.viewer):
            set_debug(data["debug"])
        return jsonify(debug=debug_enabled())

    @app.patch("/api/admin")
    def workers():
        changes, expected = edit_payload()
        if changes.keys() != {"workers"}:
            raise ValueError("Choose the server transcode limit.")
        accounts.set_workers(g.viewer, changes["workers"], expected=expected)
        return jsonify(ok=True)

    @app.patch("/api/admin/users/<int:user_id>")
    def change_user(user_id):
        changes, expected = edit_payload()
        settings = accounts.update(g.viewer, user_id, changes, expected=expected)
        return jsonify(ok=True, settings=settings)

    @app.post("/api/admin/invites")
    def invite():
        code, pending = accounts.invite(g.viewer, payload())
        # Prefer configured HTTPS without downgrading an admin's current connection.
        address = base_url if urlsplit(base_url).scheme == "https" else request.host_url.rstrip("/")
        return jsonify(code=code, invite_url=f"{address}/#invite={code}", pending=pending), 201

    @app.delete("/api/admin/invites/<int:invite_id>")
    def revoke(invite_id):
        accounts.revoke(g.viewer, invite_id)
        return "", 204

    @app.get("/api/feeds")
    def index():
        user = g.viewer
        feeds = library.all(
            owner_id=user.id if user and not g.admin else None, public_only=user is None
        )
        viewer = None
        if user:
            viewer = {
                "username": user.username,
                "feed_limit": user.feed_limit,
                "transcode_limit": user.transcode_limit,
                "active": audio.active(user.id),
                "feeds": sum(feed.owner_id == user.id for feed in feeds),
            }
        return session_json(
            feeds=[summary(feed) for feed in feeds],
            viewer=viewer,
            admin=g.admin,
            local=g.local,
            remote_http=g.remote_http,
            setup=g.local and accounts.needs_setup(),
        )

    @app.post("/api/feeds")
    def add():
        data = payload()
        feed, created = library.add(
            data.get("url"), data.get("interval", DEFAULT_INTERVAL), actor=g.viewer
        )
        return feed_response(feed), 201 if created else 200

    @app.patch("/api/feeds/<feed_id>")
    def update(feed_id):
        changes, expected = edit_payload()
        return feed_response(library.configure(feed_id, changes, expected=expected, actor=g.viewer))

    @app.post("/api/feeds/<feed_id>/rotate")
    def rotate(feed_id):
        return feed_response(library.rotate(feed_id, actor=g.viewer))

    @app.delete("/api/feeds/<feed_id>")
    def delete(feed_id):
        library.remove(feed_id, actor=g.viewer)
        return "", 204

    @app.post("/api/feeds/<feed_id>/refresh")
    def refresh(feed_id):
        return feed_response(library.refresh(feed_id, actor=g.viewer))

    def conditional(response: Response) -> Response:
        response.cache_control.private = True
        response.cache_control.no_cache = True
        response.add_etag()
        return response.make_conditional(request)

    @app.get("/feeds/<slug>.xml")
    def xml(slug):
        body = rss.render(
            library.subscription(slug),
            link_origin(request, base_url),
            slug=slug,
            embed_mp3_chapters=embed_mp3_chapters,
        )
        return conditional(Response(body, mimetype="application/rss+xml"))

    def subscription_episode(slug: str, video_id: str) -> tuple[Feed, Episode]:
        feed = library.subscription(slug)
        for episode in feed.collection.episodes:
            if episode.id == video_id:
                return feed, episode
        raise FeedMissing

    @app.get("/chapters/<slug>/<video_id>.json")
    def chapters(slug, video_id):
        _, episode = subscription_episode(slug, video_id)
        markers = chapter_markers(episode)
        if not markers:
            raise FeedMissing
        response = jsonify(
            version="1.2.0",
            chapters=[{"startTime": start / 1000, "title": title} for start, title in markers],
        )
        response.mimetype = rss.CHAPTERS_TYPE
        return conditional(response)

    @app.get("/audio/<slug>/<video_id>.mp3")
    def media(slug, video_id):
        feed, episode = subscription_episode(slug, video_id)
        return audio_response(audio, episode, feed=feed)

    return app
