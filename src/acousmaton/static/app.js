import { $, editPatch, notify, request, showError } from "./common.js";

const main = $("main");
const feeds = $("#feeds");
const details = $("#details");
const guide = $("#guide");
const statusLine = $("#status");
let dashboard = { feeds: [] };
let view = "own";
let selected;

function showLink() {
  const { feed, usePrivate, useExternal } = selected;
  const links = usePrivate && feed.private_links ? feed.private_links : feed;
  const url = useExternal ? links.external_url : links.feed_url;
  $("#link-label").textContent = usePrivate ? "Private feed URL" : "Public feed URL";
  $("#switch-privacy").hidden = !feed.private_links;
  $("#switch-privacy").textContent = usePrivate ? "Show public link" : "Show private link";
  $("#secret").hidden = !usePrivate;
  $("#feed-url").value = url;
  $("#open").href = url;
  $("#copy-url").lastChild.textContent = "Copy";
  const alternate = links.external_url && links.external_url !== links.feed_url;
  $("#switch-link").hidden = !alternate;
  $("#switch-link span").textContent = useExternal ? "For other networks." :
    (dashboard.local ? "For this computer only." : "For this network.");
  $("#switch-link button").textContent = useExternal ? "Use local URL" : "Use external URL";
  $("#local").hidden = !dashboard.local || Boolean(alternate);
}

$("#switch-link button").onclick = () => {
  selected.useExternal = !selected.useExternal;
  showLink();
};
$("#switch-privacy").onclick = () => {
  selected.usePrivate = !selected.usePrivate;
  showLink();
};

function showFeed(feed, reason = feed.manage ? "Manage feed" : "Subscribe") {
  if (main.inert || feed.busy) return;
  const original = { interval: feed.interval, public: feed.public };
  selected = { feed, original, useExternal: false, usePrivate: !feed.public };
  $("#reason").textContent = reason;
  $("#feed-title").textContent = feed.title;
  $("#edit").value = feed.interval;
  $("#public").checked = feed.public;
  $("#public").onchange();
  $("#manage").hidden = !feed.manage;
  $("#manage").disabled = false;
  $("#visibility").hidden = $("#publish-help").hidden = !dashboard.admin;
  $("#rotation").hidden = true;
  $("#rotate").hidden = !feed.manage;
  $("#confirm").hidden = true;
  $(".bottom").hidden = false;
  showLink();
  showError("#dialog-error");
  if (!details.open) details.showModal();
}

async function copy(feed) {
  const button = $("#copy-url");
  if (button.disabled) return notify("A copy is already in progress.");
  button.disabled = true;
  const input = $("#feed-url");
  const inDialog = details.open;
  const url = inDialog ? input.value : feed.feed_url;
  const stillCurrent = () => dashboard.feeds.includes(feed) && details.open === inDialog &&
    (!inDialog || input.value === url);
  try {
    await navigator.clipboard.writeText(url);
    if (!stillCurrent()) return;
    if (inDialog) button.lastChild.textContent = "Copied";
    else notify("Feed URL copied");
  } catch {
    if (feed.busy || !stillCurrent()) return;
    // Clipboard APIs may be unavailable on HTTP over a home network.
    if (!inDialog) showFeed(feed, "Copy the selected link");
    input.focus();
    input.select();
    showError("#dialog-error", "Use your device’s Copy command on the selected URL.");
  } finally {
    button.disabled = false;
  }
}

function cadence(minutes) {
  if (minutes === 60) return "Hourly";
  if (minutes === 1440) return "Daily";
  return minutes % 60 === 0 ? `Every ${minutes / 60} hours` : `Every ${minutes} min`;
}

function feedRow(feed) {
  const row = $("#feed").content.firstElementChild.cloneNode(true);
  $("img", row).src = feed.cover;
  $(".title", row).textContent = feed.title;
  $(".title", row).href = feed.url;
  const count = feed.episodes + (feed.episodes === 1 ? " episode" : " episodes");
  const age = Math.floor((Date.now() / 1000 - feed.updated) / 60);
  const ago = age < 1 ? "just now" : age < 60 ? age + "m ago" : Math.floor(age / 60) + "h ago";
  const meta = $(".meta", row);
  const parts = [feed.kind, count, cadence(feed.interval), "Updated " + ago];
  if (feed.manage) parts.unshift(feed.public ? "Public" : "Private");
  if (feed.owner && !feed.own) parts.unshift(feed.owner);
  if (feed.paused) parts.unshift("Paused");
  meta.textContent = parts.join(" · ");
  meta.title = "Next check " + new Date(feed.due * 1000).toLocaleString();
  const warning = $(".error", row);
  warning.hidden = !feed.error;
  warning.textContent = feed.error;
  $(".copy", row).onclick = () => copy(feed);
  const more = $(".more", row);
  more.disabled = Boolean(feed.busy);
  more.onclick = () => showFeed(feed);
  if (feed.paused) {
    $(".copy", row).hidden = $(".refresh", row).hidden = true;
    meta.title = "Account disabled";
  }
  if (!feed.manage) {
    $(".refresh", row).remove();
    more.title = "Subscribe";
    more.setAttribute("aria-label", "Subscribe");
    return row;
  }
  const refresh = $(".refresh", row);
  refresh.disabled = Boolean(feed.busy);
  refresh.onclick = () => {
    more.disabled = refresh.disabled = true;
    return changeFeed(feed, "refresh");
  };
  return row;
}

function renderFeeds() {
  const { viewer, admin, feeds: library } = dashboard;
  const scope = viewer ? view : "public";
  const rows = library.filter(feed => scope === "all" || feed[scope]);
  const titles = { own: "Your feeds", public: "Public feeds", all: "All feeds" };
  $("#library-title").textContent = titles[scope];
  $("#empty h3").textContent = scope === "public" ? "No public feeds yet" : "No feeds yet";
  $("#empty p").textContent = scope === "public"
    ? "Feeds will appear here when an admin publishes them."
    : "Add a channel or playlist to create a feed.";
  $("#empty p").hidden = scope !== "public" && $("#create").hidden;
  $("#view").hidden = !viewer;
  for (const button of $("#view").children) {
    button.hidden = button.dataset.view === "all" && !admin;
    button.setAttribute("aria-pressed", String(button.dataset.view === scope));
  }
  feeds.replaceChildren(...rows.map(feedRow));
  $("#count").textContent = rows.length;
  $("#count").hidden = false;
  $("#empty").hidden = rows.length > 0;
}

for (const button of $("#view").children) {
  button.onclick = () => {
    view = button.dataset.view;
    renderFeeds();
  };
}

function clearSession(signOutLabel) {
  // Discard private links immediately, even if loading the next session fails.
  dashboard = { feeds: [], local: dashboard.local, remote_http: dashboard.remote_http, signOutLabel };
  view = "own";
  selected = null;
  details.close();
  $("#feed-title").textContent = "";
  $("#feed-url").value = $("#url").value = "";
  $("#open").removeAttribute("href");
  showError("#dialog-error");
  showError("#form-error");
  render();
}

function render() {
  const { viewer, admin, setup } = dashboard;
  $("#account").hidden = setup;
  $("#account").textContent = viewer ? "Sign out" : dashboard.signOutLabel || "Sign in";
  $("#setup-hero").hidden = !setup;
  $("#guest-hero").hidden = Boolean(viewer) || setup;
  $("#owner-hero").hidden = $("#usage").hidden = $("#how-create").hidden = !viewer;
  $("#admin-link").hidden = !admin;
  $("#at-limit").hidden = !viewer || viewer.feeds < viewer.feed_limit;
  $("#create").hidden = !viewer || !$("#at-limit").hidden;
  if (viewer) {
    $("#username").textContent = viewer.username;
    $("#quotas").textContent = "Feeds " + viewer.feeds + " / " + viewer.feed_limit +
      " · Active transcodes " + viewer.active + " / " + viewer.transcode_limit;
  } else {
    $("#username").textContent = $("#quotas").textContent = "";
  }
  renderFeeds();
}

async function load() {
  const page = dashboard;
  try {
    const { result } = await request("/api/feeds");
    if (page !== dashboard) return;
    dashboard = result;
  } catch {
    if (page !== dashboard) return;
    statusLine.textContent = "Offline";
    statusLine.classList.remove("online");
    showError("#load-error", "Could not reach Acousmaton. Check that the server is running.");
    return;
  }
  render();
  openInvitation();
  statusLine.textContent = "Server online";
  statusLine.classList.add("online");
  showError("#load-error");
  return true;
}

$("#interval").onchange = () => {
  $("#custom").hidden = $("#interval").value !== "custom";
  $("#minutes").disabled = $("#custom").hidden;
  if (!$("#custom").hidden) $("#minutes").focus();
};
$("#create").onsubmit = async event => {
  event.preventDefault();
  if (main.inert) return;
  const page = dashboard;
  const button = $("#submit");
  const url = $("#url").value;
  const choice = $("#interval").value;
  const interval = Number(choice === "custom" ? $("#minutes").value : choice);
  showError("#form-error");
  button.disabled = true;
  $("span", button).textContent = "Creating…";
  try {
    const { result, created } = await request("/api/feeds", "POST", { url, interval });
    if (page !== dashboard) return;
    if ($("#url").value === url) $("#url").value = "";
    view = "own";
    const existing = dashboard.feeds.find(feed => feed.id === result.id);
    if (!existing) {
      dashboard.feeds.unshift(result);
      dashboard.viewer.feeds++;
    }
    render();
    if (!details.open) showFeed(existing || result, created ? "Feed ready" : "Already in your feeds");
  } catch (error) {
    if (page === dashboard) showError("#form-error", error.message);
  } finally {
    button.disabled = false;
    $("span", button).textContent = "Create feed";
  }
};

async function changeFeed(feed, action, body = {}) {
  if (main.inert || feed.busy) return;
  const editor = action === "refresh" ? null : selected;
  if (editor) {
    $("#manage").disabled = true;
    showError("#dialog-error");
  }
  feed.busy = true;
  const method = action === "save" ? "PATCH" : action === "delete" ? "DELETE" : "POST";
  const path = "/api/feeds/" + feed.id + (method === "POST" ? "/" + action : "");
  try {
    const { result } = await request(path, method, body);
    const index = dashboard.feeds.indexOf(feed);
    if (index === -1) return; // Signed out while the request was pending.
    if (result) {
      dashboard.feeds[index] = result;
    } else {
      dashboard.feeds.splice(index, 1);
      if (feed.own) dashboard.viewer.feeds--;
    }

    if (!editor) return notify("Feed refreshed");
    if (!details.open || selected !== editor) return;
    if (action === "rotate") {
      showReplacement(result);
    } else if ("public" in body) {
      showFeed(result, result.public ? "Published · New public URL" : "Private · Public URL disabled");
    } else {
      details.close();
      notify(result ? "Feed saved" : "Feed removed");
    }
  } catch (error) {
    if (!dashboard.feeds.includes(feed)) return;
    if (editor && details.open && selected === editor) showError("#dialog-error", error.message);
    else notify(error.message);
    if (!editor && error.status === 502) feed.error = error.message;
  } finally {
    feed.busy = false;
    if (editor && selected === editor) $("#manage").disabled = false;
    render();
  }
}

$("#schedule").onsubmit = event => {
  event.preventDefault();
  const values = { interval: Number($("#edit").value) };
  if (dashboard.admin) values.public = $("#public").checked;
  const changes = editPatch(selected.original, values);
  if (!changes) return details.close();
  return changeFeed(selected.feed, "save", changes);
};
$("#public").onchange = () => {
  $("#publish-help").textContent = selected.feed.public && !$("#public").checked
    ? "Saving will disable existing public feed and audio links."
    : "Anyone can find and subscribe to a public feed without signing in.";
};
$("#rotate").onclick = () => {
  $("#rotation").hidden = false;
  $("#rotate").hidden = true;
  $("#keep").focus();
};
$("#keep").onclick = () => {
  $("#rotation").hidden = true;
  $("#rotate").hidden = false;
};

function showReplacement(feed) {
  // A rotation changes the links, leaving the form and its original values alone.
  selected.feed = feed;
  if (!feed.public) selected.usePrivate = true;
  $("#reason").textContent = feed.public
    ? "Private link replaced · Public URL unchanged" : "New private link";
  $("#rotation").hidden = true;
  $("#rotate").hidden = false;
  showLink();
}

$("#replace").onclick = () => changeFeed(selected.feed, "rotate");
$("#remove").onclick = () => {
  $(".bottom").hidden = true;
  $("#confirm").hidden = false;
  $("#cancel").focus();
};
$("#cancel").onclick = () => {
  $("#confirm").hidden = true;
  $(".bottom").hidden = false;
};
$("#delete").onclick = () => changeFeed(selected.feed, "delete");
$("#copy-url").onclick = () => copy(selected.feed);
$("#feed-url").onclick = event => event.target.select();
$("#help").onclick = $("#local button").onclick = () => guide.showModal();
const access = $("#access");
for (const dialog of [guide, details, access]) {
  $(".close", dialog).onclick = () => dialog.close();
}

let action;
function openInvitation() {
  const code = new URLSearchParams(location.hash.slice(1)).get("invite");
  if (code === null) return;
  // Keep the code out of requests and remove it from this history entry.
  history.replaceState(history.state, "", location.pathname + location.search);
  if (dashboard.setup || !code || code.length > $("#code").maxLength) return;
  $("#login").reset();
  $("#code").value = code;
  showAccess("register");
}

function showAccess(mode) {
  const { setup, viewer } = dashboard;
  action = mode;
  const joining = mode === "register";
  const creating = mode !== "login";
  const title = joining ? "Join Acousmaton" : creating ? "Create admin account" : "Sign in";
  $("#access-title").textContent = $("#enter").textContent = title;
  $("#account-help").textContent = creating
    ? "Choose a username and a password of at least 8 characters."
    : "Sign in to manage your feeds. Anyone can listen to public feeds.";
  if (joining && viewer) {
    $("#account-help").textContent += " Creating an account will sign you out of " + viewer.username + ".";
  }
  $("#transport").hidden = !dashboard.remote_http;
  $("#code-label").hidden = $("#code").disabled = !joining;
  $("#password").autocomplete = creating ? "new-password" : "current-password";
  $("#join").hidden = setup || Boolean(viewer);
  $("#join").textContent = joining ? "Back to sign in" : "Use an invitation code";
  showError("#access-error");
  if (!access.open) access.showModal();
  $(joining && !$("#code").value ? "#code" : "#name").focus();
}

access.onclose = () => $("#login").reset();
$("#begin").onclick = () => showAccess("setup");
$("#join").onclick = () => showAccess(action === "login" ? "register" : "login");

// The cookie may switch accounts before the response body reaches this tab.
function setAuthBusy(busy) {
  main.inert = details.inert = busy;
  $("#account").disabled = $("#enter").disabled = $("#join").disabled = busy;
}

$("#account").onclick = async () => {
  if ($("#account").disabled) return;
  if (!dashboard.viewer && !dashboard.signOutLabel) return showAccess("login");
  setAuthBusy(true);
  clearSession();
  showError("#load-error");
  try {
    await request("/api/logout", "POST", {}, 8000);
  } catch (error) {
    if (error.status !== 401) {
      // Loading the dashboard now could reveal the previous session again.
      dashboard.signOutLabel = "Retry sign out";
      render();
      showError("#load-error", "Could not confirm sign-out. Your session may still be active. Retry before leaving this device.");
      return;
    }
  } finally {
    setAuthBusy(false);
  }
  notify("Signed out");
  await load();
};
$("#login").onsubmit = async event => {
  event.preventDefault();
  if ($("#account").disabled) return;
  const password = $("#password").value;
  // Count Unicode code points like Python. HTML length limits count UTF-16 units.
  const length = [...password].length;
  const minimum = action === "login" ? 1 : 8;
  if (length < minimum || length > 256) {
    return showError("#access-error", `Use a password with ${minimum} to 256 characters.`);
  }
  setAuthBusy(true);
  showError("#access-error");
  try {
    const credentials = { username: $("#name").value.trim(), password };
    if (action === "register") credentials.code = $("#code").value;
    await request("/api/" + action, "POST", credentials);
    access.close();
    clearSession("Sign out");
    if (!await load()) return;
    const { viewer } = dashboard;
    notify(viewer ? "Signed in as " + viewer.username : "Enable cookies and sign in again.");
  } catch (error) {
    if (!error.status || error.status >= 500) {
      // The browser may have accepted the new session cookie before losing the reply.
      access.close();
      clearSession("Sign out");
      showError("#load-error", "You may be signed in. Reload to check or sign out before leaving this device.");
    } else {
      showError("#access-error", error.message);
    }
  } finally {
    setAuthBusy(false);
  }
};

addEventListener("hashchange", openInvitation);
load();
