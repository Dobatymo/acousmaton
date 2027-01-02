# Developing Acousmaton

## Dashboard state

Each browser tab shows its own snapshot. **A tab showing older data after a change in another tab is expected behavior.** Reload the page to see the latest state. This applies to feeds, sharing links, account settings, invitations and sign-in status.

- Update the current tab from its own successful requests. A feed action returns one feed, and creating an invitation returns the pending row alongside the single-use credentials.
- Feed creation can take long enough for the user to type the next URL. Clear the input on success only if it still holds the submitted URL.
- Avoid cross-tab messages, automatic page refreshes, retries or merging form values. A short notice is enough when a write conflicts. Keep the user's input intact.
- The live bandwidth monitor updates activity figures only. If a debug setting change is unconfirmed, show its status as unknown until the user reloads. Scheduled server-side feed refreshes continue independently of the dashboard.
- Keep same-tab operations consistent. Allow one write per feed at a time and lock only the account row being saved. Serialize sign-in, registration and sign-out even if the dialog closes. Signing out clears this tab's private data immediately. If the reply is lost, offer a retry and wait for confirmation before loading the guest view. Late responses must never restore private data.
- The browser can accept a session cookie before the sign-in or registration reply arrives. Keep the dashboard and feed dialog inert until the request finishes. If the result is uncertain, clear private data and show a page-level notice with a way to sign out, even when a guest has dismissed the dialog. Keep the form open for a confirmed validation error.
- Count password length in Unicode code points in both the browser and Python. HTML length attributes count UTF-16 units and can truncate valid passwords.

## Server checks

The server authorizes every request. A stale tab grants no access. Use `Accounts.admin_write` to check the live session and admin role under the write lock for account, invitation, capacity and debug changes. A password reset can invalidate a session while leaving the account enabled and the role unchanged.

Recheck the session, role and ownership inside the feed write transaction. A role change can revoke the session while a feed refresh waits for YouTube. Keep network calls outside the transaction. Use `session_json` after collecting private feed, admin overview or activity data so a revoked session cannot receive the result.

PATCH requests send only edited fields and their original values in `expected`. Check these in the write transaction so an old form cannot silently overwrite a newer change. On HTTP 409, show the error, leave the form alone and let the user reload.

Check the feed key and enabled status before reading a subscription's episode data. The dashboard reads each distinct visible snapshot once. Keep these reads in one transaction so visibility and snapshot references stay consistent.

## Episode metadata and playback

Support only the current snapshot and feed formats. Check the embedded JSON layout at startup as well as the SQLite schema. Reject incompatible data without rewriting it.

Skip the Atom lookup when every playable video already has a verified date. Share watch-page results by video ID. A refresh can replace a snapshot during a lookup, so apply the result to current, enabled subscriptions that still include that video. Keep any verified publication date. For chapters, `None` means the lookup was inconclusive and should be retried. Only a confirmed empty list should remove saved markers.

Reuse snapshots from enabled accounts. Choose watch details by their last successful check, since a newer playlist snapshot can contain older notes and chapters. The worker keeps one set of details per video and the source URLs that use it. Reconcile overlapping copies from that cache before requesting another watch page. Skip the write transaction when nothing changed, including during retry delays.

Manual refresh records its request time in `metadata_recheck` (Unix nanoseconds) and preserves `metadata_checked` (Unix seconds). An absent or zero request time means no request is pending. Carry the latest request through scheduled refreshes, failed lookups and restarts. Clear it only when a lookup started at or after that request confirms both the description and chapters. Cache bookkeeping alone must not change the RSS update time.

Use `VideoMetadata.merged` when storing a listing and when applying watch results. Keep each subscription's first verified date. If two subscriptions disagree, share the network lookup and retain separate snapshots until the conflicting videos leave the listing. Prefer confirmed watch details over playlist previews. Treat an incomplete chapter list as unknown, including a list with only some valid markers.

RSS uses a content ETag. Keep poll times and internal metadata timestamps out of the XML so a refresh with identical content still returns HTTP 304 for a matching validator.

Keep the original chapter markers in the snapshot. Use `chapter_markers` when serving RSS, JSON and MP3 so millisecond rounding, duplicates and the current duration produce the same timeline. A later duration correction can make a previously hidden marker valid again.

The MP3 cache holds audio frames. Plain MP3 URLs omit the `chapters` parameter. Tagged URLs must specify the current ID3 prefix version exactly once. Reject invalid or obsolete versions with HTTP 410 before starting a transcode. Serve ranges entirely within the prefix without starting a transcode, using `*` for an unknown total length.

## Checks

Run `uv run --locked python -m unittest discover -s tests` for the offline suite. See the [README](README.md#checks-and-packaging) for lint, packaging and optional live tests.

For a manual check, open a feed in two tabs. Save a new interval in one tab. The other tab should keep its existing form. Saving a conflicting interval should leave the first change in place. Reloading should show the saved interval.
