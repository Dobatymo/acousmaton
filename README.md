# Acousmaton

Turn public YouTube channels and playlists into audio feeds for Apple Podcasts and other RSS players. Acousmaton runs a web dashboard, stores subscriptions in SQLite and converts audio to MP3 on demand.

## Start

From the project directory with [uv](https://docs.astral.sh/uv/) installed, run

```sh
uv run --locked acousmaton
```

Open [localhost on port 8080](http://localhost:8080/) on the server and select **Create admin account**. Choose a username and a password of 8 to 256 characters. After setup, sign in to manage feeds. Keep the server running for playback and updates. Press Ctrl+C in the server console to stop it. The same server starts with `uv run main.py` or `uv run python -m acousmaton`.

The first run installs Python dependencies, including the [Deno runtime](https://pypi.org/project/deno/), the [yt-dlp JavaScript components](https://github.com/yt-dlp/yt-dlp/wiki/EJS) and FFmpeg from the imageio-ffmpeg wheel. The project requires Python 3.12 or newer. There is no frontend build step.

**Windows bundle.** Extract the entire ZIP and run `acousmaton.exe`. Keep the adjacent `_internal` folder and the initial `acousmaton.toml` template. The standalone bundle includes Python, Deno and FFmpeg. A console window shows the local address.

## Create and follow a feed

1. Sign in to the dashboard. Enter an @handle, channel URL, playlist URL or watch link containing a playlist ID. For example, try `@NASA`.
2. Select **Create feed**. The default refresh interval is one hour. You can set any whole number from 1 to 10,080 minutes for each feed.
3. Copy the feed URL. For a phone or another network, select **Use external URL** before copying from localhost. A localhost URL points back to the device opening it.
4. On iPhone, open **Apple Podcasts → Library → … → Follow a Show by URL**, paste the URL and tap **Follow**. Other players often call this **Add by RSS**. See [Apple’s guide to following RSS feeds](https://podcasters.apple.com/support/5108-how-apple-podcasts-distributes-your-shows-to-listeners).

Use the refresh button to check a source immediately. The **…** menu shows the subscription link, visibility, refresh interval, raw RSS and removal controls. Removing a feed disconnects its subscribers.

Episode notes use the YouTube video description when available. Each episode also credits the channel that uploaded it, even in playlists with multiple creators. Acousmaton rechecks these details and chapters in the background after 24 hours. Choose **Refresh now** to request an earlier check. The previous details stay available while the check runs or if YouTube is unavailable.

Acousmaton imports YouTube’s creator-supplied and automatic chapters in the background, including for existing feeds. When your player refreshes the feed, open the [chapter list in Apple Podcasts](https://podcasters.apple.com/support/5482-using-chapters-on-apple-podcasts) to jump to a section. If you downloaded an episode before its chapters were available, remove that download and download it again after refreshing the show.

## Accounts and sharing

| Visitor | Access |
| --- | --- |
| Guest, including on localhost | Browse and follow feeds published by an admin |
| Signed-in user | Create private feeds, manage their own feeds and browse public feeds |
| Admin | Manage all feeds, publish or hide feeds, invite people, set limits and change roles |
| Podcast app | Read a public feed or use a private URL containing its subscription key, without a browser session |

Setup is available once, on localhost only. The first account is the administrator.

Open **Administration → Invite user**, set limits, and generate an invitation. Choose **Copy link** and share it privately. The link opens the account creation form with the invitation code filled in. Alternatively, choose **Copy code** and have the recipient select **Sign in → Use an invitation code**. The link and code share one use and expire after 24 hours. Admins can revoke pending invitations.

Invitation links use the configured HTTPS address when available. Otherwise they use the address you opened Administration on. A localhost link works only on the server itself. For another device, open Administration at a reachable address or share the code and the server’s network address.

Open **All users** on the dashboard to manage another user's feed. Two people can follow the same channel with different URLs and schedules.

New feeds are **private**. Anyone with the full private link can listen. To publish a feed, an admin checks **List this feed publicly** and saves. The dashboard then uses the public URL by default. Unchecking that option disables public access to the feed, audio and chapters. Private links continue to work. Acousmaton does not submit shows to podcast directories.

The feed owner or an admin can choose **… → Replace private link** even while the feed is public. The old private links to the feed, audio and chapters stop working immediately. Public URLs stay the same. Anyone using the old private link must subscribe again. On a public feed, choose **Show private link** to copy the replacement.

Sessions last up to 12 hours and end on server restart. Changing a user's role or disabling them signs them out and revokes invitations they issued. Disabling an account also pauses scheduled updates, hides public listings and blocks its feed, audio and chapter links until re-enabled. An admin cannot disable or demote themselves.

Setup, sign-in and registration share a limit of 10 attempts per minute per client IP address. Successful attempts count toward the limit. If the dashboard cannot confirm a sign-in, reload to check which account is active or select **Sign out** before leaving the device.

To reset a password on the server, run `uv run --locked acousmaton --reset-password USERNAME` or `acousmaton.exe --reset-password USERNAME` with the same data directory. The command prompts for the new password and signs that account out on all devices.

## Feed and transcode limits

| Setting | Default | What counts |
| --- | ---: | --- |
| Feeds per account | 20 | Each saved feed, including public feeds. Adding the same source again reuses the existing feed. |
| Concurrent transcodes per account | 2 | Each new audio conversion started through a feed owned by that account, including guest playback |
| Concurrent transcodes across the server | 4 | All running conversions across accounts |

Admins can change each account’s limits in **Administration**, including their own. Use **Server capacity** to set the shared ceiling. Zero blocks new feeds or conversions. Lowering a limit leaves existing feeds and running jobs intact. Quotas persist in SQLite.

Each dashboard tab keeps its own view. Reload to see changes made elsewhere. The [development guide](DEVELOPMENT.md) explains how the dashboard handles edits and conflicting saves.

When editing a feed, account or server capacity, the dashboard sends only changed fields. API clients must include the original value of each changed field in `expected`. The server returns HTTP 400 for missing values and HTTP 409 if another edit changed a value.

Seeking, cached episodes and additional listeners sharing a conversion consume no extra slots. The feed owner who started the conversion holds the slot until the worker finishes or fails. New conversions over the account limit return HTTP 429. A full server returns HTTP 503. Both responses include a 15-second retry hint.

## Network and storage

The supplied [acousmaton.toml](acousmaton.toml) template listens on all available IPv4 and IPv6 interfaces on port **8080**. Before sharing external links, replace the example `base_url` of `http://podcast.example.org:8080` with your server’s public address.

| Request | Feed, audio and chapter addresses |
| --- | --- |
| Local browser on localhost or a loopback IP | The local address used in the browser |
| Private network client using the server’s LAN IP | The LAN IP and port |
| Other requests, including requests to the public hostname | The configured `base_url` |

**The template uses unencrypted HTTP.** The first admin account must be created on localhost. Sign-in and invitation registration also work over HTTP on other devices. Both forms warn that someone monitoring the network could read your password or take over your session. Anyone who captures a private feed URL can play that feed. Use HTTPS whenever possible.

For remote accounts, put an HTTPS reverse proxy with a valid certificate on this computer. Keep port 8080 as the public port if desired. Bind Acousmaton to a separate loopback port, e.g. `--host 127.0.0.1 --port 8081 --base-url https://podcast.example.org:8080`. Point the proxy at that loopback port, preserve the public Host with port, reject unexpected hosts, and overwrite `X-Forwarded-Proto` and `X-Forwarded-For` with the actual request scheme and client address. Forward Range requests and disable audio buffering. With an HTTPS base URL, Acousmaton accepts these headers only from 127.0.0.1. See [Waitress reverse proxy configuration](https://docs.pylonsproject.org/projects/waitress/en/stable/reverse-proxy.html) and [OWASP session transport guidance](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html#transport-layer-security).

Acousmaton reads its per-user configuration first. If the file is missing, Acousmaton copies the `acousmaton.toml` template from beside the executable or, when running from source, from the working directory. Edit the per-user copy for future changes and restart the server. Command-line flags take precedence. Without a configuration file, the server listens on 127.0.0.1, uses port 8080 and derives links from the incoming address. For a local-only instance run

```sh
uv run acousmaton --host 127.0.0.1 --port 8080 --base-url http://127.0.0.1:8080
```

### File locations

Run `uv run --locked acousmaton --show-paths` or `acousmaton.exe --show-paths` to print the exact locations without starting the server. Acousmaton uses [platformdirs](https://platformdirs.readthedocs.io/en/latest/api.html) for the current operating system account. All Acousmaton users on one instance share its database.

| Files | Windows default | Platform directory |
| --- | --- | --- |
| Database | `%LOCALAPPDATA%\Acousmaton\feeds.sqlite3` | User data |
| Server settings | `%LOCALAPPDATA%\Acousmaton\acousmaton.toml` | User config |
| Temporary audio | `%LOCALAPPDATA%\Acousmaton\Cache` | User cache |
| Rotating server log | `%LOCALAPPDATA%\Acousmaton\Logs\acousmaton.log` | User logs |

Acousmaton initializes an empty database and opens only its current schema. Startup stops if the database or stored episode snapshots use an unsupported layout. Keep the database and any backups private because they contain subscription keys and password hashes.

Use `--data-dir PATH` for an isolated instance. This puts the database and settings in that folder, with `Cache` and `Logs` subfolders. Use the same flag for password resets. Run one server per database and stop it before making a manual file backup.

## Live bandwidth and logging

Open **Administration → Live bandwidth** to see activity across all accounts. The monitor updates every two seconds while the page is visible. Rates average the last five complete seconds. The charts show the last minute, with a separate scale for each direction. Totals reset when the server restarts.

- **From YouTube** counts active yt-dlp jobs, including startup, and uses their reported media bytes. A shared download counts once. Some formats may report bytes only when a download finishes.
- **To listeners** counts active audio responses and MP3 bytes handed to the web server, including cached playback and range requests. A player can buffer ahead or request several ranges. These numbers exclude HTTP overhead, metadata lookups and unrelated computer traffic.

To trace player requests, set `log_requests = true` in your per-user `acousmaton.toml` and restart, or launch with `--log-requests` for one run. The default is off. Request summaries include the method, endpoint, status, elapsed time, a client hint from the User-Agent and, where applicable, video ID and MP3 variant. They omit private URLs, query strings, IP addresses, full User-Agents, static files and activity polling. The client hint can be missing or misleading.

To test RSS chapters alone, start with `--log-requests --no-embed-mp3-chapters` or set `embed_mp3_chapters = false` alongside request logging. Refresh the show and play a fresh copy. Look for `endpoint=xml` (feed), `endpoint=chapters` (JSON) and `endpoint=media` (audio) in `Logs/acousmaton.log` on Windows. Use `--show-paths` to locate the log. A player using a previously issued tagged URL can still resume it while the chapter data is unchanged. The refreshed feed links to `mp3=plain`. A player may also reuse cached chapter data.

For detailed diagnostics, turn on **Debug logging** in Administration, then retry the problem. Start a fresh download for detailed yt-dlp and FFmpeg output. Search for the video ID and check the download stages, retries, first audio block, byte counts, process exits and cache or range handling. Debug logging includes request summaries and feed lookups. The log rotates at 2 MiB and keeps three previous files.

Turn logging off when finished. The admin switch applies immediately and resets on restart. For startup diagnostics, run `acousmaton.exe --debug` or `uv run --locked acousmaton --debug`. Set `debug = true` in your per-user `acousmaton.toml` to keep it enabled across restarts. The default is off and `--no-debug` overrides the file. This controls application logging only. Review any excerpt before sharing it, as video IDs, local paths and third-party messages can reveal private information.

## How playback works

- A channel feed covers the latest 50 entries on the Videos tab. Explicit `/shorts` and `/streams` links select those tabs. Playlists use their full listing. Live, upcoming and known inaccessible videos are filtered. Use content you have permission to share.
- Subscriptions can share a source snapshot. A single fetch refreshes all subscriptions to that source that are due. The server checks for due feeds every 10 seconds and retains the previous snapshot if YouTube fails. Videos that disappear from the listing also leave the feed.
- Acousmaton checks YouTube’s Atom feed when a playable video needs an exact publication time. A background worker fills in missing dates and chapter markers, sharing results across playlists. Until YouTube provides an exact time, the feed keeps a stable estimate. Verified times and chapters persist across restarts and refreshes.
- The [`<podcast:chapters>` RSS tag](https://github.com/Podcastindex-org/podcast-namespace/blob/main/docs/tags/chapters.md) links to a JSON file with chapter titles and start times. By default, Acousmaton also embeds [ID3 chapters](https://id3.org/id3v2-chapters-1.0) in the MP3 (`embed_mp3_chapters = true`). Editing chapters changes the tagged MP3 URL so a resumed download cannot mix two versions. If a download stops after an edit, refresh the show and restart that download. Episode IDs and subscription links stay the same.
- YouTube media links expire. Stable Acousmaton enclosures launch yt-dlp and FFmpeg on first playback and stream 128 kbps MP3 audio. Conversion continues into a temporary file shared by range requests. The cache keeps up to four conversions or recently played episodes by default, growing with the configured server limit. Large episodes need temporary disk space. The cache disappears when the server stops.
- The [RSS enclosures](https://podcasters.apple.com/support/823-podcast-requirements) support HEAD and single byte ranges. For known durations, a fixed MP3 frame count adds about a second for rounding and encoder delay. An incorrect source duration can affect the end of a recording. For an unknown duration RSS reports zero bytes and the first HEAD or range request waits for conversion. A cold seek may take time while the encoder reaches that point.
- If YouTube changes extraction behavior, try `uv lock --upgrade-package yt-dlp --upgrade-package yt-dlp-ejs`, rerun checks, and rebuild the executable. A public listing does not guarantee that every video is playable from the server’s location.

## Checks and packaging

Install the [pre-commit](https://pre-commit.com/) hook once per clone and run it across the project with

```sh
uv run --locked pre-commit install --install-hooks
uv run --locked pre-commit run --all-files
```

[.pre-commit-config.yaml](.pre-commit-config.yaml) uses [Astral’s Ruff hooks](https://github.com/astral-sh/ruff-pre-commit) for Python linting and formatting, [uv-pre-commit](https://github.com/astral-sh/uv-pre-commit) for the lockfile, [pyproject-fmt](https://github.com/tox-dev/pyproject-fmt) for project metadata and [deno-pre-commit](https://github.com/bneijt/deno-pre-commit) for dashboard JavaScript. The only local hook runs Acousmaton’s offline tests with uv.

The hooks check matching staged files without rewriting them. The lockfile check and offline tests run on every commit. To run just the Python linter, use `uv run --locked pre-commit run ruff-check --all-files`.

To run a specific test suite or build the app, use

```sh
uv run --locked python -m unittest discover -s tests/unit
uv run --locked python -m unittest discover -s tests/e2e
uv run --locked python -m unittest tests.e2e.live
uv run --locked --group build python scripts/build.py
```

The end-to-end suite uses a local HTTP server and real FFmpeg with synthetic audio. The separate `live` test contacts YouTube, imports a NASA playlist and channel, and plays and seeks a short episode. Set `ACOUSMATON_EXE` to the executable path to test the bundle instead of the source.

The build script produces a [PyInstaller one-folder bundle](https://pyinstaller.org/en/stable/usage.html) and a platform-specific archive under `dist/`. Build on each target platform. Keeping the files together in a folder avoids unpacking the media runtimes each time the audio worker starts. Stop any running copy in `dist/acousmaton` before rebuilding there, or use `python scripts/build.py --dist-dir build/release` in the build environment. The build uses uv to package the matching Acousmaton source. The archive includes the deployment configuration and excludes the database and audio cache.

## License

Acousmaton is licensed under the [European Union Public Licence, version 1.2](LICENSE) (`EUPL-1.2`). Each standalone archive includes `LICENSE` and `acousmaton-source.tar.gz`. If you distribute or host Acousmaton for others, make the license and matching source available to them, including any modifications you make. The [European Commission’s EUPL guidance](https://interoperable-europe.ec.europa.eu/collection/eupl/how-use-eupl) covers distribution and network access.

### FFmpeg

The [imageio-ffmpeg binary manifest](https://github.com/imageio/imageio-ffmpeg/blob/v0.8.2/tools/ffmpeg-sources.json) lists each platform’s FFmpeg build, download URL and SHA-256 checksum. The Windows x86-64 bundle uses Gyan’s FFmpeg 9.0.2 Essentials under GPLv3 or later. See `FFmpeg.txt` for the installed build details and `licenses/FFmpeg-GPL-3.0.txt` for the license.
