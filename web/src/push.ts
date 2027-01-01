// Turning on phone reminders on this device (Phase 5 Task 6). Only ever from a tap: nothing here
// runs when the module loads or a page opens. The browser is reached through PushEnv, so the
// rules are tested against a fake one (push.test.ts).

/** Clear's side: the public key and where a subscription is saved. The page passes the api
 * client's functions in (push.ts never loads the client, so it is tested without a page). */
export type PushServer = Pick<PushEnv, "publicKey" | "save">;

export type TurnOn = "on" | "not supported" | "not installed" | "denied" | "no key" | "not saved";

export interface PushSub {
  options: { applicationServerKey: ArrayBufferLike | null };
  toJSON(): unknown;
  unsubscribe(): Promise<boolean>;
}

export interface PushReg {
  pushManager: {
    getSubscription(): Promise<PushSub | null>;
    subscribe(o: { userVisibleOnly: boolean; applicationServerKey: Uint8Array<ArrayBuffer> }): Promise<PushSub>;
  };
}

export interface PushEnv {
  userAgent: string;
  /** Opened from the home screen. */
  standalone: boolean;
  /** iPadOS Safari says "Macintosh": a touch screen tells it apart. */
  touchPoints?: number;
  hasServiceWorker: boolean;
  hasPushManager: boolean;
  hasNotification: boolean;
  permission(): NotificationPermission;
  requestPermission(): Promise<NotificationPermission>;
  /** Registers the service worker and answers with the ready registration. */
  register(url: string): Promise<PushReg>;
  /** The worker's public key, or null when Clear has none; throws when Clear cannot be reached. */
  publicKey(): Promise<string | null>;
  save(subscription: unknown): Promise<boolean>;
}

function apple(env: PushEnv): boolean {
  return /iPhone|iPad|iPod/.test(env.userAgent) || (/Macintosh/.test(env.userAgent) && (env.touchPoints ?? 0) > 1);
}

/** What this device says before anything is asked; null when a tap may turn reminders on. */
export function deviceState(env: PushEnv): "not installed" | "not supported" | "denied" | null {
  // On iPhone and iPad, Web Push exists only in a Home Screen web app.
  if (apple(env) && !env.standalone) return "not installed";
  if (!env.hasServiceWorker || !env.hasPushManager || !env.hasNotification) return "not supported";
  if (env.permission() === "denied") return "denied";
  return null;
}

/** A base64url key as bytes, for applicationServerKey. */
export function keyBytes(key: string): Uint8Array<ArrayBuffer> {
  const b64 = key.replace(/-/g, "+").replace(/_/g, "/");
  const raw = atob(b64 + "=".repeat((4 - (b64.length % 4)) % 4));
  const out = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

function sameKey(a: ArrayBufferLike | null, b: Uint8Array): boolean {
  if (a === null) return false;
  const x = new Uint8Array(a);
  return x.length === b.length && x.every((v, i) => v === b[i]);
}

export async function turnOnRemindersIn(env: PushEnv): Promise<TurnOn> {
  const before = deviceState(env);
  if (before !== null) return before;
  try {
    // First, while the tap still counts as the owner's gesture (Safari asks for one).
    const permission = env.permission() === "granted" ? "granted" : await env.requestPermission();
    if (permission !== "granted") return "denied";
    const reg = await env.register("/sw.js");
    const key = await env.publicKey();
    if (!key) return "no key";
    const bytes = keyBytes(key);
    let sub = await reg.pushManager.getSubscription();
    if (sub && !sameKey(sub.options.applicationServerKey, bytes)) {
      await sub.unsubscribe(); // made with an older key: the worker cannot reach it any more
      sub = null;
    }
    sub ??= await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: bytes });
    return (await env.save(sub.toJSON())) ? "on" : "not saved";
  } catch (e) {
    return e instanceof DOMException && e.name === "NotAllowedError" ? "denied" : "not saved";
  }
}

function browser(server: PushServer): PushEnv {
  const nav = navigator as Navigator & { standalone?: boolean };
  return {
    userAgent: nav.userAgent,
    standalone: window.matchMedia("(display-mode: standalone)").matches || nav.standalone === true,
    touchPoints: nav.maxTouchPoints,
    hasServiceWorker: "serviceWorker" in nav,
    hasPushManager: "PushManager" in window,
    hasNotification: "Notification" in window,
    permission: () => Notification.permission,
    requestPermission: () => Notification.requestPermission(),
    register: async (url) => {
      await nav.serviceWorker.register(url);
      return (await nav.serviceWorker.ready) as unknown as PushReg;
    },
    ...server,
  };
}

/** From a tap only: turn on phone reminders on this device. */
export function turnOnReminders(server: PushServer): Promise<TurnOn> {
  return turnOnRemindersIn(browser(server));
}

/** This device's state for the page, read without asking anything. */
export function thisDevice(): ReturnType<typeof deviceState> {
  const none = () => Promise.reject(new Error("not asked"));
  return deviceState(browser({ publicKey: none, save: none }));
}

/** Each state in plain words. */
export const TURN_ON_WORDS: Record<TurnOn, string> = {
  on: "Phone reminders are on for this device.",
  "not supported": "This browser cannot show reminders from Clear.",
  "not installed": "Open Clear from your home screen to turn on reminders.",
  denied: "Notifications are blocked in this phone's settings.",
  "no key": "Clear has no push key yet, so it cannot send reminders.",
  "not saved": "Clear could not save this device. Try again in a moment.",
};
