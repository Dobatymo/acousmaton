export const $ = (selector, node = document) => node.querySelector(selector);

let toastTimer;
export function notify(message) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 3200);
}

export function showError(selector, message = "") {
  const node = $(selector);
  node.textContent = message;
  node.hidden = !message;
}

// Send only edited fields, along with the values the editor actually saw.
export function editPatch(original, values) {
  const changes = {};
  const expected = {};
  for (const [key, value] of Object.entries(values)) {
    if (value === original[key]) continue;
    changes[key] = value;
    expected[key] = original[key];
  }
  return Object.keys(changes).length ? { ...changes, expected } : null;
}

export async function request(path, method = "GET", body = {}, timeout) {
  const options = { method };
  if (method !== "GET") {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  let timer;
  if (timeout) {
    const controller = new AbortController();
    options.signal = controller.signal;
    timer = setTimeout(() => controller.abort(), timeout);
  }
  try {
    const response = await fetch(path, options);
    const result = response.status === 204 ? null : await response.json();
    if (!response.ok) {
      const error = new Error(result.error || "Request failed. Please try again.");
      error.status = response.status;
      throw error;
    }
    return { result, created: response.status === 201 };
  } finally {
    clearTimeout(timer);
  }
}
