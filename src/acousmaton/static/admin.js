import { $, editPatch, notify, request, showError } from "./common.js";

const dialog = $("#invite");
const debug = $("#debug");
const accountUsage = new Map();
const sampleLabel = "5 s average · Last 60 s";
let defaults;
let workers;

function count(value, noun) {
  return value + " " + noun + (value === 1 ? "" : "s");
}

function bytes(value) {
  const units = ["B", "kB", "MB", "GB", "TB"];
  let unit = 0;
  while (value >= 1000 && unit < units.length - 1) {
    value /= 1000;
    unit++;
  }
  return Number(value.toFixed(value < 100 && value > 0 ? 1 : 0)) + " " + units[unit];
}

function meter(id, rate, total, active, samples) {
  const node = $(id);
  $("strong", node).textContent = bytes(rate) + "/s";
  $(".meta", node).textContent = active + " · " + bytes(total) + " since startup";
  const peak = Math.max(1, ...samples);
  const points = samples.map((sample, i) => (i * 2) + "," + (40 - 38 * sample / peak).toFixed(1)).join(" ");
  $("polyline", node).setAttribute("points", points);
  $("polygon", node).setAttribute("points", "0,42 " + points + " 118,42");
}

let polling = false;
let timer;
async function pollActivity() {
  if (document.hidden || polling) return;
  polling = true;
  try {
    const { result } = await request("/api/admin/activity", "GET", {}, 8000);
    meter("#incoming", result.received_bytes_per_second, result.received_bytes,
      count(result.downloads, "active download"), result.history.map(pair => pair[0]));
    meter("#outgoing", result.sent_bytes_per_second, result.sent_bytes,
      count(result.streams, "active stream"), result.history.map(pair => pair[1]));
    $("#total").textContent = count(result.active, "active transcode") + " across all accounts";
    for (const [id, node] of accountUsage) {
      node.textContent = count(result.by_owner[id] || 0, "active transcode");
    }
    $(".bandwidth").classList.remove("stale");
    const sample = $("#sample");
    if (sample.textContent !== sampleLabel) sample.textContent = sampleLabel;
  } catch (error) {
    $(".bandwidth").classList.add("stale");
    if (error.status === 401 || error.status === 403) {
      debug.disabled = true;
      dialog.close();
      clearInterval(timer);
      document.removeEventListener("visibilitychange", pollActivity);
      $("#sample").textContent = "Sign in as an administrator to resume.";
    } else {
      $("#sample").textContent = "Updates paused · Retrying…";
    }
  } finally {
    polling = false;
  }
}

debug.onchange = async () => {
  debug.disabled = true;
  try {
    const { result } = await request("/api/admin/debug", "PATCH", { debug: debug.checked }, 8000);
    debug.checked = result.debug;
    debug.disabled = false;
    notify("Debug logging " + (result.debug ? "enabled" : "disabled"));
  } catch (error) {
    // A missing reply doesn't tell us whether the server applied the change.
    debug.indeterminate = true;
    $("#debug-help").textContent = "Debug logging status unknown. Reload the page to check.";
    notify(error.message);
  }
};

function limits(form) {
  return {
    feed_limit: Number($(".feed-limit", form).value),
    transcode_limit: Number($(".transcode-limit", form).value),
  };
}

function setLimits(form, values) {
  $(".feed-limit", form).value = values.feed_limit;
  $(".transcode-limit", form).value = values.transcode_limit;
}

function userRow(user, viewer) {
  const form = $("#user").content.firstElementChild.cloneNode(true);
  const self = user.id === viewer;
  $("h3", form).textContent = user.username + (self ? " (you)" : "");
  const usage = document.createElement("span");
  usage.textContent = count(user.active, "active transcode");
  $(".meta", form).append(count(user.feeds, "feed") + " · ", usage);
  accountUsage.set(user.id, usage);
  const admin = $(".administrator", form);
  const enabled = $(".enabled", form);
  admin.disabled = enabled.disabled = self;
  const editable = [...form.elements].filter(control => !control.disabled);
  let original;
  function applySettings(settings) {
    original = settings;
    admin.checked = settings.admin;
    enabled.checked = settings.enabled;
    setLimits(form, settings);
  }
  applySettings(user);
  form.onsubmit = async event => {
    event.preventDefault();
    const changes = editPatch(original, { ...limits(form), admin: admin.checked, enabled: enabled.checked });
    if (!changes) return notify("No changes to save");
    if (changes.enabled === false &&
        !confirm("Disable " + user.username + "? This signs them out and pauses all their feeds and playback links.")) return;
    if (changes.admin === true &&
        !confirm("Give " + user.username + " access to all feeds and server settings?")) return;
    const warning = $(".error", form);
    warning.hidden = true;
    for (const control of editable) control.disabled = true;
    try {
      const { result } = await request("/api/admin/users/" + user.id, "PATCH", changes);
      applySettings(result.settings);
      notify("Saved settings for " + user.username);
    } catch (error) {
      warning.textContent = error.message;
      warning.hidden = false;
    } finally {
      for (const control of editable) control.disabled = false;
    }
  };
  return form;
}

function invitationRow(invite) {
  const row = $("#invitation").content.firstElementChild.cloneNode(true);
  const expiry = new Date(invite.expires * 1000).toLocaleString();
  $(".meta", row).textContent = "#" + invite.id + " · " + count(invite.feed_limit, "feed") + " · " +
    count(invite.transcode_limit, "transcode") + " · Expires " + expiry;
  $("button", row).onclick = async () => {
    try {
      await request("/api/admin/invites/" + invite.id, "DELETE");
      row.remove();
      $("#pending").hidden = !$("#invites").children.length;
      notify("Invitation revoked");
    } catch (error) {
      notify(error.message);
    }
  };
  return row;
}

async function load() {
  try {
    const { result } = await request("/api/admin");
    $("#invites").replaceChildren(...result.invites.map(invitationRow));
    $("#pending").hidden = !result.invites.length;
    defaults = result.defaults;
    $("#users").replaceChildren(...result.users.map(user => userRow(user, result.viewer)));
    workers = result.workers;
    $("#workers").value = workers;
    debug.checked = result.debug;
    debug.disabled = false;
    $("#total").textContent = count(result.active, "active transcode") + " across all accounts";
    $("#controls").hidden = false;
    timer = setInterval(pollActivity, 2000);
    document.addEventListener("visibilitychange", pollActivity);
    pollActivity();
  } catch (error) {
    showError("#admin-error", error.message + " Return to the dashboard to sign in.");
  }
}

$("#capacity").onsubmit = async event => {
  event.preventDefault();
  const changes = editPatch({ workers }, { workers: Number($("#workers").value) });
  if (!changes) return notify("No changes to save");
  $("#capacity button").disabled = true;
  try {
    await request("/api/admin", "PATCH", changes);
    workers = changes.workers;
    notify("Server limit saved");
  } catch (error) {
    notify(error.message);
  } finally {
    $("#capacity button").disabled = false;
  }
};

let inviteVersion = 0;
$("#new").onclick = () => {
  ++inviteVersion;
  $("#generated").hidden = true;
  $("#issue").hidden = false;
  setLimits($("#issue"), defaults);
  showError("#invite-error");
  dialog.showModal();
};
$(".close").onclick = () => dialog.close();
dialog.onclose = () => {
  $("#issued").value = $("#invite-link").value = "";
};

function resetCopyButtons() {
  $("#copy-link").textContent = "Copy link";
  $("#copy").textContent = "Copy code";
}

$("#issue").onsubmit = async event => {
  event.preventDefault();
  const version = inviteVersion;
  const button = $("#issue button");
  button.disabled = true;
  showError("#invite-error");
  try {
    const { result } = await request("/api/admin/invites", "POST", limits($("#issue")));
    $("#invites").prepend(invitationRow(result.pending));
    $("#pending").hidden = false;
    if (!dialog.open || version !== inviteVersion) return;
    const host = new URL(result.invite_url).hostname;
    $("#local-invite").hidden = !["localhost", "127.0.0.1", "[::1]"].includes(host);
    $("#invite-link").value = result.invite_url;
    $("#issued").value = result.code;
    $("#issue").hidden = true;
    $("#generated").hidden = false;
    resetCopyButtons();
    $("#invite-link").select();
  } catch (error) {
    if (dialog.open && version === inviteVersion) showError("#invite-error", error.message);
  } finally {
    button.disabled = false;
  }
};
for (const [button, field] of [[$("#copy-link"), $("#invite-link")], [$("#copy"), $("#issued")]]) {
  field.onclick = () => field.select();
  button.onclick = async () => {
    const value = field.value;
    showError("#invite-error");
    resetCopyButtons();
    try {
      await navigator.clipboard.writeText(value);
      if (field.value === value) button.textContent = "Copied";
    } catch {
      if (field.value !== value) return;
      field.select();
      showError("#invite-error", "Use your device’s Copy command on the selected text.");
    }
  };
}

load();
