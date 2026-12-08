const get = (id) => document.getElementById(id);
const form = get("watch");
const dateInput = get("day");
const dateFormat = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", weekday: "short", month: "short", day: "numeric",
});
const clockFormat = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", hour: "numeric", minute: "2-digit",
});
const timeLabel = (stamp) => clockFormat.format(new Date(stamp));
const dateLabel = (stamp) => dateFormat.format(new Date(stamp));

let session = "";
let macNotifications = false;
let refreshing = false;
let lastAlert = null;
let watchSnapshot = "";
let alertSnapshot = "";
let submitting = false;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function status(id, text, isError = false) {
  const node = get(id);
  node.textContent = text;
  node.classList.toggle("error", isError);
}

function renderList(id, entries, render, emptyMessage) {
  const nodes = entries.length
    ? entries.map(render)
    : [element("li", emptyMessage, "empty")];
  get(id).replaceChildren(...nodes);
}

function watchStatus(watch) {
  if (new Date(watch.end) <= new Date()) return "Window ended";
  if (watch.error) return watch.error;
  if (!watch.checked) return "Waiting for the first check";
  if (!watch.matches) return "No matching times available";
  return watch.matches === 1 ? "1 matching start" : `${watch.matches} matching starts`;
}

function renderWatch(watch) {
  const row = element("li", "", "entry");
  const detail = element("div", "", "details");
  detail.append(
    element("h3", `${dateLabel(watch.start)}, ${timeLabel(watch.start)}–${timeLabel(watch.end)}`),
    element("p", `${watch.group_size} people · ${watch.duration} minutes minimum`, "muted"),
    element("p", watchStatus(watch), watch.error ? "error" : "muted"),
  );
  if (watch.checked) {
    detail.append(element("p", `Last successful check ${dateLabel(watch.checked)}, ${timeLabel(watch.checked)} ET`, "muted"));
  }
  const remove = element("button", "Remove", "secondary");
  remove.type = "button";
  remove.dataset.watch = watch.id;
  remove.setAttribute("aria-label", `Remove watch for ${dateLabel(watch.start)} at ${timeLabel(watch.start)}`);
  row.append(detail, remove);
  return row;
}

function renderAlert(alert, bookingUrl, demo) {
  const row = element("li", "", "entry");
  const detail = element("div", "", "details");
  detail.append(
    element("h3", `Opening · ${dateLabel(alert.slots[0].start)}`),
    element("p", `Found ${dateLabel(alert.created)}, ${timeLabel(alert.created)} ET`, "muted"),
  );
  const slots = element("ul", "", "slot-list");
  for (const slot of alert.slots) {
    const text = `${slot.room} · ${timeLabel(slot.start)}–${timeLabel(slot.end)} · up to ${slot.capacity} people`;
    slots.append(element("li", text));
  }
  detail.append(slots);
  if (!demo && alert.slots.some((slot) => new Date(slot.start) > new Date())) {
    const link = element("a", "Check and book on Pitt ↗", "booking-link");
    link.href = bookingUrl;
    detail.append(link);
  }
  row.append(detail);
  return row;
}

function updateNotifications() {
  get("notification-help").textContent = macNotifications
    ? "macOS can show new alerts while this page is closed."
    : "Keep this page open to receive browser notifications.";
  get("enable").hidden = true;
  if (macNotifications) {
    status("notification-status", "macOS notifications are enabled.");
  } else if (!("Notification" in window) || !isSecureContext) {
    status("notification-status", "Browser notifications are unavailable here. The alert list still updates.");
  } else if (Notification.permission === "granted") {
    status("notification-status", "Browser notifications are enabled.");
  } else if (Notification.permission === "denied") {
    status("notification-status", "Allow notifications in your browser settings to receive them here.");
  } else {
    get("enable").hidden = false;
    status("notification-status", "");
  }
}

async function api(path, method = "GET", data = null) {
  const headers = {};
  if (method !== "GET") headers["X-Hillman-Session"] = session;
  if (data !== null) headers["Content-Type"] = "application/json";
  let response;
  try {
    response = await fetch(path, { method, headers, body: data === null ? null : JSON.stringify(data) });
  } catch {
    throw new Error("Could not reach the local service.");
  }
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

function notify(alert, demo) {
  if (macNotifications || !("Notification" in window) || Notification.permission !== "granted") return;
  const first = alert.slots[0];
  const count = alert.slots.length;
  try {
    const notification = new Notification(demo ? "Sample study room opening" : "Hillman study room available", {
      body: `${first.room} · ${dateLabel(first.start)}, ${timeLabel(first.start)} ET${count > 1 ? ` · ${count} matching starts` : ""}`,
      tag: `hillman-${alert.id}`,
    });
    notification.onclick = () => window.focus();
  } catch {
    status("notification-status", "This browser could not show a notification. Check the alert list.");
  }
}

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    const state = await api("/api/state");
    if (session !== state.session) {
      session = state.session;
      lastAlert = null;
      macNotifications = state.macNotifications;
      updateNotifications();
    }
    dateInput.min = state.today;
    dateInput.max = state.latest;
    if (!dateInput.value) dateInput.value = state.tomorrow;
    get("add").disabled = submitting;
    get("sample").hidden = !state.demo;
    get("example").textContent = state.exampleAvailable ? "Mark example rooms as booked" : "Release example rooms";
    get("poll-info").textContent = state.demo
      ? "Watching example availability."
      : `LibCal checks run about every ${state.pollSeconds / 60} minutes.`;
    const watchKey = JSON.stringify(state.watches.map((watch) => [watch, watchStatus(watch)]));
    if (watchKey !== watchSnapshot) {
      renderList("watches", state.watches, renderWatch, "No watches yet.");
      watchSnapshot = watchKey;
    }
    const alertKey = JSON.stringify(state.alerts.map((alert) => [
      alert, alert.slots.some((slot) => new Date(slot.start) > new Date()),
    ]));
    if (alertKey !== alertSnapshot) {
      renderList("alerts", state.alerts, (alert) => renderAlert(alert, state.bookingUrl, state.demo),
        "New matching openings will appear here.");
      alertSnapshot = alertKey;
    }
    if (lastAlert !== null) {
      for (const alert of [...state.alerts].reverse()) {
        if (alert.id > lastAlert && alert.slots.some((slot) => new Date(slot.start) > new Date())) {
          notify(alert, state.demo);
        }
      }
    }
    lastAlert = Math.max(lastAlert ?? 0, state.alerts[0]?.id ?? 0);
    status("service-error", "");
  } catch (error) {
    status("service-error", error.message, true);
  } finally {
    refreshing = false;
  }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (submitting) return;
  submitting = true;
  get("add").disabled = true;
  try {
    await api("/api/watches", "POST", {
      day: dateInput.value,
      start: get("start").value,
      end: get("end").value,
      group: get("group").valueAsNumber,
      duration: Number(get("duration").value),
    });
    status("form-message", "Watch saved.");
    await refresh();
  } catch (error) {
    status("form-message", error.message, true);
  } finally {
    submitting = false;
    get("add").disabled = false;
  }
});

get("watches").addEventListener("click", async (event) => {
  const id = event.target.dataset.watch;
  if (!id) return;
  event.target.disabled = true;
  try {
    await api(`/api/watches/${id}`, "DELETE");
    status("form-message", "Watch removed.");
    await refresh();
  } catch (error) {
    status("form-message", error.message, true);
    event.target.disabled = false;
  }
});

get("example").addEventListener("click", async (event) => {
  event.target.disabled = true;
  try {
    await api("/api/example", "POST");
    await refresh();
  } catch (error) {
    status("form-message", error.message, true);
  } finally {
    event.target.disabled = false;
  }
});

get("enable").addEventListener("click", async () => {
  try {
    await Notification.requestPermission();
    updateNotifications();
  } catch {
    status("notification-status", "This browser could not enable notifications.");
  }
});

refresh();
setInterval(refresh, 5000);
