// Clear's service worker (Phase 5): it shows the daily reminder and opens Clear when tapped.
// Plain JavaScript with no build step; tested by src/sw.test.ts against a fake `self`.
// No fetch handler and no caching: the offline shell is Phase 6. Nothing here counts anything.
"use strict";

const TITLE = "Clear";
const FALLBACK = "Something in Clear is dated soon.";

// Only an address inside Clear's own page, never another site.
function own(url) {
  return typeof url === "string" && url.startsWith("/#/") ? url : "/";
}

function message(event) {
  try {
    const data = event.data ? JSON.parse(event.data.text()) : null;
    if (data && typeof data === "object" && typeof data.body === "string" && data.body) {
      return { body: data.body, url: own(data.url) };
    }
  } catch (e) {
    // Not JSON: show the plain line below.
  }
  return { body: FALLBACK, url: "/#/today" };
}

// Always show a notification for a push: Safari withdraws permission from a site whose push
// shows nothing.
self.addEventListener("push", (event) => {
  const m = message(event);
  event.waitUntil(
    self.registration.showNotification(TITLE, { body: m.body, tag: "clear-daily", data: { url: m.url } }),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const data = event.notification.data;
  const url = own(data && data.url);
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((windows) => {
      const open = windows.find((w) => w.url.startsWith(self.location.origin + "/"));
      return open ? open.focus() : self.clients.openWindow(url);
    }),
  );
});
