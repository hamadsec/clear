/// <reference types="vite/client" />
// Turning on phone reminders (Phase 5 Task 6), against a fake browser. Every key here is made up.
import { expect, test } from "vitest";
import { deviceState, keyBytes, turnOnRemindersIn, type PushEnv } from "./push";

// A made-up 65-byte P-256 point, base64url without padding.
const KEY = "B" + "A".repeat(86);

function env(over: Partial<PushEnv> = {}) {
  const calls: string[] = [];
  const posted: unknown[] = [];
  let permission: NotificationPermission = "default";
  const subscription = {
    options: { applicationServerKey: keyBytes(KEY).buffer },
    toJSON: () => ({ endpoint: "https://web.push.apple.com/made-up", keys: { p256dh: "x", auth: "y" } }),
    unsubscribe: async () => {
      calls.push("unsubscribe");
      return true;
    },
  };
  const e: PushEnv = {
    userAgent: "Mozilla/5.0 (X11; Linux x86_64) Chrome/140.0",
    standalone: false,
    hasServiceWorker: true,
    hasPushManager: true,
    hasNotification: true,
    permission: () => permission,
    requestPermission: async () => {
      calls.push("requestPermission");
      permission = "granted";
      return permission;
    },
    register: async (url) => {
      calls.push(`register ${url}`);
      return {
        pushManager: {
          getSubscription: async () => null,
          subscribe: async (o) => {
            calls.push(`subscribe userVisibleOnly=${o.userVisibleOnly}`);
            return subscription;
          },
        },
      };
    },
    publicKey: async () => {
      calls.push("key");
      return KEY;
    },
    save: async (s) => {
      posted.push(s);
      return true;
    },
    ...over,
  };
  return { e, calls, posted };
}

test("turnOnReminders asks for permission only from a call, and reports not installed on iPhone Safari", async () => {
  // Loading the module asks nothing: push.ts has no top-level call to the browser.
  const sources = import.meta.glob(["./*.tsx", "./*.ts"], { query: "?raw", import: "default", eager: true });
  for (const [name, text] of Object.entries(sources)) {
    if (name.endsWith(".test.ts") || name === "./push.ts") continue;
    expect(String(text).includes("requestPermission"), name).toBe(false);
  }
  const reminders = String(sources["./Reminders.tsx"]);
  expect(reminders).toContain("turnOnReminders");
  expect(reminders).not.toMatch(/useEffect\([^)]*turnOnReminders/s);

  // iPhone Safari, not opened from the home screen: no PushManager, and nothing is asked.
  const iphone = env({
    userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Safari/604.1",
    standalone: false,
    hasPushManager: false,
  });
  expect(await turnOnRemindersIn(iphone.e)).toBe("not installed");
  expect(iphone.calls).toEqual([]);
  expect(deviceState(iphone.e)).toBe("not installed");

  // The same iPhone, opened from the home screen: it works.
  const home = env({
    userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Safari/604.1",
    standalone: true,
  });
  expect(await turnOnRemindersIn(home.e)).toBe("on");
  expect(home.calls[0]).toBe("requestPermission"); // first, while the tap still counts
  expect(home.calls).toContain("register /sw.js");
  expect(home.calls).toContain("subscribe userVisibleOnly=true");
  expect(home.posted).toEqual([{ endpoint: "https://web.push.apple.com/made-up", keys: { p256dh: "x", auth: "y" } }]);
});

test("turnOnReminders reports not supported, denied and no key plainly", async () => {
  const old = env({ hasServiceWorker: false });
  expect(await turnOnRemindersIn(old.e)).toBe("not supported");
  expect(old.calls).toEqual([]);

  const blocked = env({ permission: () => "denied" });
  expect(deviceState(blocked.e)).toBe("denied");
  expect(await turnOnRemindersIn(blocked.e)).toBe("denied");
  expect(blocked.calls).toEqual([]); // a blocked prompt is never asked again

  const says = env({ requestPermission: async () => "denied" });
  expect(await turnOnRemindersIn(says.e)).toBe("denied");

  const noKey = env({ publicKey: async () => null });
  expect(await turnOnRemindersIn(noKey.e)).toBe("no key");
  expect(noKey.posted).toEqual([]);

  const refused = env({ save: async () => false });
  expect(await turnOnRemindersIn(refused.e)).toBe("not saved");

  expect(deviceState(env().e)).toBe(null);
});

test("keyBytes reads a base64url key", () => {
  expect(Array.from(keyBytes("AQID"))).toEqual([1, 2, 3]);
  expect(Array.from(keyBytes("-_8"))).toEqual([251, 255]);
  expect(keyBytes(KEY).length).toBe(65);
});
