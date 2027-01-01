/// <reference types="vite/client" />
// The service worker (web/public/sw.js, Phase 5 Task 5) run against a fake `self`: it has no
// build step, so the test loads its source as it ships.
import { expect, test } from "vitest";

const sources = import.meta.glob("../public/sw.js", { query: "?raw", import: "default", eager: true });
const SW = String(sources["../public/sw.js"] ?? "");

type Listener = (event: FakeEvent) => void;
type Shown = { title: string; options: Record<string, unknown> };

interface FakeEvent {
  data?: { text(): string } | null;
  notification?: { data?: unknown; close(): void };
  waitUntil(p: Promise<unknown>): void;
}

function load() {
  const listeners: Record<string, Listener> = {};
  const shown: Shown[] = [];
  const opened: string[] = [];
  const focused: string[] = [];
  const windows: { url: string; focus(): Promise<void> }[] = [];
  const self = {
    addEventListener(type: string, fn: Listener) {
      listeners[type] = fn;
    },
    registration: {
      showNotification(title: string, options: Record<string, unknown>) {
        shown.push({ title, options });
        return Promise.resolve();
      },
    },
    location: { origin: "https://clear.example" },
    clients: {
      matchAll() {
        return Promise.resolve(windows);
      },
      openWindow(url: string) {
        opened.push(url);
        return Promise.resolve(null);
      },
    },
  };
  new Function("self", SW)(self);
  const fire = async (type: string, event: Omit<FakeEvent, "waitUntil">) => {
    const waits: Promise<unknown>[] = [];
    listeners[type]({ ...event, waitUntil: (p) => waits.push(p) });
    await Promise.all(waits);
  };
  const addWindow = (url: string) =>
    windows.push({
      url,
      focus() {
        focused.push(url);
        return Promise.resolve();
      },
    });
  return { listeners, shown, opened, focused, fire, addWindow };
}

const data = (text: string) => ({ text: () => text });

test("sw: a push always shows a notification, even with no or broken data", async () => {
  const sw = load();
  const good = JSON.stringify({ title: "Clear", body: "Something in Clear is dated for Friday 8 January 2027.", url: "/#/today" });
  await sw.fire("push", { data: data(good) });
  await sw.fire("push", { data: null });
  await sw.fire("push", { data: data("{not json") });
  await sw.fire("push", { data: data(JSON.stringify({ body: 42 })) });
  await sw.fire("push", { data: data(JSON.stringify(["a list"])) });
  expect(sw.shown).toHaveLength(5);
  expect(sw.shown.map((s) => s.title)).toEqual(["Clear", "Clear", "Clear", "Clear", "Clear"]);
  expect(sw.shown[0].options.body).toBe("Something in Clear is dated for Friday 8 January 2027.");
  for (const s of sw.shown.slice(1)) {
    expect(s.options.body).toBe("Something in Clear is dated soon.");
  }
});

test("sw: notification options carry no badge, actions or requireInteraction", async () => {
  const sw = load();
  await sw.fire("push", { data: data(JSON.stringify({ title: "Other", body: "b", url: "/#/today" })) });
  const { title, options } = sw.shown[0];
  expect(title).toBe("Clear"); // the title is Clear's own, whatever the payload says
  expect(Object.keys(options).sort()).toEqual(["body", "data", "tag"]);
  expect(options.tag).toBe("clear-daily");
  expect(options.data).toEqual({ url: "/#/today" });
  for (const word of ["badge", "requireInteraction", "renotify", "actions", "vibrate", "silent"]) {
    expect(SW.includes(word), word).toBe(false);
  }
  expect(Object.keys(sw.listeners).sort()).toEqual(["notificationclick", "push"]); // no fetch handler
});

test("sw: a click opens only a /#/ address of Clear", async () => {
  const cases: [unknown, string][] = [
    ["/#/today", "/#/today"],
    ["https://evil.example/#/today", "/"],
    ["//evil.example/#/", "/"],
    ["/elsewhere", "/"],
    ["javascript:alert(1)", "/"],
    [undefined, "/"],
    [42, "/"],
  ];
  for (const [url, expected] of cases) {
    const sw = load();
    let closed = false;
    await sw.fire("notificationclick", {
      notification: { data: { url }, close: () => (closed = true) },
    });
    expect(closed).toBe(true);
    expect(sw.opened).toEqual([expected]);
  }
  // An open Clear window is focused instead of opening another.
  const sw = load();
  sw.addWindow("https://clear.example/#/items");
  await sw.fire("notificationclick", { notification: { data: { url: "/#/today" }, close: () => {} } });
  expect(sw.focused).toEqual(["https://clear.example/#/items"]);
  expect(sw.opened).toEqual([]);
});

test("no setAppBadge anywhere in web/", () => {
  const files = import.meta.glob(["../*.{html,json,ts}", "../public/**/*", "./**/*.{ts,tsx,css}"], {
    query: "?raw",
    import: "default",
    eager: true,
  });
  const names = Object.keys(files);
  expect(names).toContain("../public/sw.js");
  expect(names).toContain("../index.html");
  expect(names).toContain("./App.tsx");
  const words = [["set", "AppBadge"].join(""), ["clear", "AppBadge"].join("")];
  for (const [name, text] of Object.entries(files)) {
    for (const word of words) expect(String(text).includes(word), name).toBe(false);
  }
});

test("the manifest makes Clear a home-screen app", () => {
  const files = import.meta.glob("../public/manifest.webmanifest", { query: "?raw", import: "default", eager: true });
  const manifest = JSON.parse(String(files["../public/manifest.webmanifest"]));
  expect(manifest).toMatchObject({ name: "Clear", id: "/", start_url: "/", display: "standalone" });
  expect(manifest.icons.map((i: { sizes: string }) => i.sizes).sort()).toEqual(["192x192", "512x512"]);
  const html = import.meta.glob("../index.html", { query: "?raw", import: "default", eager: true });
  const page = String(html["../index.html"]);
  expect(page).toContain('<link rel="manifest" href="/manifest.webmanifest">');
  expect(page).toContain('<link rel="apple-touch-icon" href="/apple-touch-icon.png">');
});
