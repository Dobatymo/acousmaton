"""Exercise the dashboard event handlers offline using the bundled Deno runtime."""

import subprocess
import unittest
from pathlib import Path

from deno import find_deno_bin

STATIC = Path(__file__).resolve().parents[2] / "src/acousmaton/static"


def run_dashboard(script):
    setup = """
        import assert from "node:assert/strict";
        const nodes = new Map();
        const loaded = Promise.withResolvers();
        function $(key) {
            if (!nodes.has(key)) nodes.set(key, {
                children: [], lastChild: {}, querySelector: $, replaceChildren: loaded.resolve,
                showModal() { this.open = true; }, close() { this.open = false; },
                removeAttribute(name) { delete this[name]; }, classList: {add() {}, remove() {}},
            });
            return nodes.get(key);
        }
        globalThis.document = {querySelector: $, hidden: true, addEventListener() {}};
        globalThis.location = {hash: ""};
        globalThis.setInterval = globalThis.setTimeout = () => {};
    """
    subprocess.run(
        [find_deno_bin(), "eval", "--no-config", setup + script], cwd=STATIC, check=True, timeout=10
    )


class DashboardTests(unittest.TestCase):
    def test_lost_guest_login_reply_offers_sign_out_outside_the_closed_dialog(self):
        run_dashboard("""
            const reply = Promise.withResolvers();
            const paths = [];
            globalThis.fetch = async path => {
                paths.push(path);
                if (path === "/api/login") return {ok: true, json: () => reply.promise};
                return Response.json({feeds: []});
            };
            $("#name").focus = () => {};
            await import("./app.js");
            await loaded.promise;
            await $("#account").onclick();
            $("#name").value = "Alice";
            $("#password").value = "testpass";
            const pending = $("#login").onsubmit({preventDefault() {}});
            $("#access").close();
            reply.reject(Error("Lost reply"));
            await pending;
            assert.equal($("#load-error").hidden, false);
            assert.match($("#load-error").textContent, /reload/i);
            assert.equal($("#account").textContent, "Sign out");
            await $("#account").onclick();
            assert.deepEqual(paths, ["/api/feeds", "/api/login", "/api/logout", "/api/feeds"]);
            assert.equal($("#account").textContent, "Sign in");
        """)

    def test_password_limits_count_unicode_characters(self):
        run_dashboard("""
            let calls = 0;
            globalThis.fetch = async path => {
                if (path === "/api/feeds") return Response.json({feeds: []});
                calls++;
                return Response.json({error: "Name taken"}, {status: 400});
            };
            $("#name").focus = $("#code").focus = () => {};
            await import("./app.js");
            await loaded.promise;
            await $("#account").onclick();
            $("#name").value = "Alice";
            const submit = async password => {
                $("#password").value = password;
                await $("#login").onsubmit({preventDefault() {}});
            };
            await submit("a".repeat(255) + "🚀");
            await submit("🚀".repeat(257));
            assert.equal(calls, 1);
            $("#join").onclick();
            await submit("🚀".repeat(7));
            assert.equal(calls, 1);
            await submit("🚀".repeat(8));
            assert.equal(calls, 2);
        """)
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertNotRegex(html, r'id="password"[^>]*maxlength')

    def test_creating_a_feed_clears_only_the_submitted_url(self):
        run_dashboard("""
            $("#feed").content = {firstElementChild: {cloneNode: () => document}};
            const viewer = {username: "Listener", feeds: 0, feed_limit: 10};
            globalThis.fetch = async () => Response.json({feeds: [], viewer});
            await import("./app.js");
            await loaded.promise;
            $("#interval").value = "60";
            $("#url").value = "@first";
            for (const id of ["first", "second"]) {
                const reply = Promise.withResolvers();
                globalThis.fetch = async (_, options) => {
                    assert.equal(JSON.parse(options.body).url, "@" + id);
                    await reply.promise;
                    return Response.json({id, own: true, manage: true}, {status: 201});
                };
                const creating = $("#create").onsubmit({preventDefault() {}});
                if (id === "first") $("#url").value = "@second";
                reply.resolve();
                await creating;
                assert.equal($("#url").value, id === "first" ? "@second" : "");
                $("#details").close();
            }
            assert.equal($("#count").textContent, 2);
        """)

    def test_uncertain_account_switch_clears_private_view_until_reload(self):
        run_dashboard("""
            const feed = {own: true, manage: true, title: "Private", feed_url: "secret"};
            $("#feed").content = {firstElementChild: {cloneNode: () => document}};
            const page = {feeds: [feed], viewer: {username: "Alice"}, admin: true};
            location.hash = "#invite=sample";
            globalThis.history = {replaceState() { location.hash = ""; }};
            $("#login").reset = $("#name").focus = () => {};
            $("#code").maxLength = 80;
            const paths = [];
            globalThis.fetch = async path => {
                paths.push(path);
                if (path === "/api/feeds") return Response.json(page);
                if (paths.length === 2) return Response.json({error: "Name taken"}, {status: 400});
                return new Response('{"ok":', {status: 200});
            };
            await import("./app.js");
            await loaded.promise;
            $("#name").value = "Bob";
            $("#password").value = "testpass";
            const submit = () => $("#login").onsubmit({preventDefault() {}});
            await submit();
            assert.equal($("#access-error").textContent, "Name taken");
            assert.equal($("#username").textContent, "Alice");
            assert.equal($("#access").open, true);
            const switching = submit();
            $("#access").close();
            $(".more").onclick();
            assert.ok(!$("#details").open);
            await switching;
            assert.equal($("#username").textContent, "");
            assert.equal($("#count").textContent, 0);
            assert.equal($("#admin-link").hidden, true);
            assert.equal($("#details").open, false);
            assert.equal($("#feed-url").value, "");
            assert.equal($("#open").href, undefined);
            assert.match($("#load-error").textContent, /reload/i);
            assert.deepEqual(paths, ["/api/feeds", "/api/register", "/api/register"]);
        """)

    def test_dismissing_an_invitation_blocks_feed_actions_and_logout_until_reply(self):
        run_dashboard("""
            const reply = Promise.withResolvers();
            const posts = [];
            let viewer = {username: "Alice"};
            globalThis.fetch = async path => {
                if (path === "/api/feeds") return Response.json({feeds: [], viewer});
                posts.push(path);
                if (path === "/api/register") {
                    // The session cookie can change before the response body arrives.
                    viewer = {username: "Bob"};
                    return {ok: true, status: 200, json: () => reply.promise};
                } else viewer = null;
                return Response.json({ok: true});
            };
            location.hash = "#invite=sample";
            globalThis.history = {replaceState() { location.hash = ""; }};
            $("#login").reset = () => {};
            $("#name").focus = () => {};
            $("#code").maxLength = 80;
            await import("./app.js");
            await loaded.promise;
            $("#name").value = "Bob";
            $("#password").value = "testpass";
            const submit = () => $("#login").onsubmit({preventDefault() {}});
            const registering = submit();
            $("#access").close();
            const account = $("#account");
            assert.equal(account.disabled, true);
            assert.equal($("main").inert, true);
            assert.equal($("#details").inert, true);
            await $("#create").onsubmit({preventDefault() {}});
            await account.onclick();
            assert.deepEqual(posts, ["/api/register"]);
            reply.resolve({ok: true});
            await registering;
            assert.equal($("#username").textContent, "Bob");
            assert.equal(account.disabled, false);
            assert.equal($("main").inert, false);
            assert.equal($("#details").inert, false);
            const logout = account.onclick();
            await submit();
            await logout;
            assert.deepEqual(posts, ["/api/register", "/api/logout"]);
            assert.equal(account.textContent, "Sign in");
        """)

    def test_logout_without_abort_signal_timeout(self):
        run_dashboard("""
            Object.defineProperty(AbortSignal, "timeout", {value: undefined});
            globalThis.fetch = async () => Response.json({feeds: [], viewer: {username: "Alice"}});
            await import("./app.js");
            await loaded.promise;
            let posted = false;
            globalThis.fetch = async (path, options) => {
                if (path === "/api/logout") {
                    assert.equal(options.method, "POST");
                    assert.ok(options.signal instanceof AbortSignal);
                    posted = true;
                    return Response.json({ok: true});
                }
                return Response.json({feeds: []});
            };
            await $("#account").onclick();
            assert.ok(posted);
            assert.equal($("#account").textContent, "Sign in");
        """)

    def test_logout_clears_private_data_before_reply_and_allows_retry(self):
        run_dashboard("""
            const feed = {own: true, manage: true, title: "Private", feed_url: "secret"};
            $("#feed").content = {firstElementChild: {cloneNode: () => document}};
            const page = {feeds: [feed], viewer: {username: "Alice"}};
            globalThis.fetch = async () => Response.json(page);
            await import("./app.js");
            await loaded.promise;
            $(".more").onclick();
            $("#details").close();
            assert.equal($("#feed-url").value, "secret");

            const reply = Promise.withResolvers();
            const paths = [];
            globalThis.fetch = async path => {
                paths.push(path);
                if (paths.length === 1) return reply.promise;
                if (path === "/api/logout") return Response.json({}, {status: 401});
                return Response.json({feeds: []});
            };
            const account = $("#account");
            const logout = account.onclick();
            assert.equal(account.disabled, true);
            assert.equal($("#count").textContent, 0);
            assert.equal($("#username").textContent, "");
            assert.equal($("#feed-url").value, "");
            assert.equal($("#open").href, undefined);
            reply.reject(Error("Reply lost"));
            await logout;
            assert.deepEqual(paths, ["/api/logout"]);
            assert.equal(account.disabled, false);
            assert.equal(account.textContent, "Retry sign out");
            assert.match($("#load-error").textContent, /may still be active/);
            await account.onclick();
            assert.deepEqual(paths, ["/api/logout", "/api/logout", "/api/feeds"]);
            assert.equal(account.textContent, "Sign in");
            assert.equal($("#load-error").hidden, true);
        """)

    def test_http_warning_keeps_login_and_invitation_forms_usable(self):
        for remote in ("true", "false"):
            with self.subTest(remote=remote):
                run_dashboard(
                    "const remote = "
                    + remote
                    + ";\n"
                    + """
                    globalThis.fetch = async () => Response.json({feeds: [], remote_http: remote});
                    let focus;
                    $("#name").focus = () => { focus = "username"; };
                    $("#code").focus = () => { focus = "code"; };
                    await import("./app.js");
                    await loaded.promise;
                    await $("#account").onclick();
                    assert.equal($("#transport").hidden, !remote);
                    assert.ok(!$("#login").hidden);
                    assert.equal(focus, "username");
                    $("#join").onclick();
                    assert.equal($("#transport").hidden, !remote);
                    assert.match($("#account-help").textContent, /at least 8 characters/);
                    assert.equal($("#code").disabled, false);
                    assert.equal(focus, "code");
                """
                )

    def test_delayed_copy_does_not_confirm_the_wrong_link(self):
        run_dashboard("""
            const feed = {own: true, manage: true, public: true, interval: 60,
                          feed_url: "public", private_links: {feed_url: "private"}};
            $("#feed").content = {firstElementChild: {cloneNode: () => document}};
            globalThis.fetch = async () => Response.json({feeds: [feed], viewer: {}});
            const clipboard = Promise.withResolvers();
            let copied;
            navigator.clipboard = {writeText(url) { copied = url; return clipboard.promise; }};
            await import("./app.js");
            await loaded.promise;
            $(".more").onclick();
            $("#switch-privacy").onclick();
            const copying = $("#copy-url").onclick();
            $("#switch-privacy").onclick();
            assert.equal($("#copy-url").disabled, true);
            clipboard.resolve();
            await copying;
            assert.equal($("#copy-url").disabled, false);
            assert.equal(copied, "private");
            assert.equal($("#feed-url").value, "public");
            assert.equal($("#copy-url").lastChild.textContent, "Copy");
            await $("#copy-url").onclick();
            assert.equal(copied, "public");
            assert.equal($("#copy-url").lastChild.textContent, "Copied");
        """)

    def test_admin_save_locks_only_editable_controls_and_restores_them(self):
        run_dashboard("""
            const user = {id: 1, username: "Alice", admin: true, enabled: true,
                          feed_limit: 10, transcode_limit: 2};
            const edits = [$(".feed-limit"), $(".transcode-limit"), $("button")];
            const roles = [$(".administrator"), $(".enabled")];
            const form = {querySelector: $, elements: [...edits, ...roles]};
            $("#user").content = {firstElementChild: {cloneNode: () => form}};
            document.createElement = () => ({});
            $(".meta").append = () => {};
            globalThis.fetch = async () => Response.json({users: [user], viewer: 1, invites: []});
            await import("./admin.js");
            await loaded.promise;
            for (const status of [409, 200]) {
                const reply = Promise.withResolvers();
                globalThis.fetch = () => reply.promise;
                $(".feed-limit").value = 20;
                const saving = form.onsubmit({preventDefault() {}});
                assert.ok(form.elements.every(control => control.disabled));
                reply.resolve(Response.json({settings: {...user, feed_limit: 20}}, {status}));
                await saving;
                assert.ok(edits.every(control => !control.disabled));
                assert.ok(roles.every(control => control.disabled));
                assert.equal($(".feed-limit").value, 20);
            }
        """)

    def test_missing_debug_reply_leaves_status_unknown(self):
        run_dashboard("""
            globalThis.fetch = async () => Response.json({users: [], invites: [], debug: false});
            await import("./admin.js");
            await loaded.promise;
            const debug = $("#debug");
            assert.equal(debug.checked, false);
            globalThis.fetch = async () => { throw Error("Reply lost"); };
            debug.checked = true;
            await debug.onchange();
            assert.equal(debug.indeterminate, true);
            assert.equal(debug.disabled, true);
            assert.match($("#debug-help").textContent, /unknown/i);
        """)
