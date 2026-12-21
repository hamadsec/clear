// FR-16.8: the route to help comes before "Saved", and on start when a sign of risk waits.
// Every text and number here is made up.
import { expect, test } from "vitest";
import {
  checkHelpOnReturn,
  firstScreen,
  HELP_FALLBACK,
  helpOfCapture,
  helpOnStart,
  noStatus,
  SAVED,
  showsFallback,
  statusAfterDrain,
  telHref,
  type Help,
} from "./capture-state";
import { drain, type Pending, type QueueStore } from "./queue";

function memory(items: Pending[]): QueueStore & { items: Pending[] } {
  const s = {
    items,
    async all() {
      return [...s.items];
    },
    async put(p: Pending) {
      s.items.push(p);
    },
    async remove(id: string) {
      s.items = s.items.filter((x) => x.id !== id);
    },
  };
  return s;
}

const T = "2027-01-01T09:00:00.000Z";
const ROUTE = { contacts: [{ label: "Made-up line", number: "+00 1234 5678" }], reviewed_on: "2027-01-01", stale: false };

test("a capture answer with help_route shows the panel before 'Saved'", async () => {
  const q = memory([{ id: "a", text: "made-up", locked: false, capturedAt: T }]);
  let help: Help | null = null;
  const outcome = await drain(
    q,
    async () => {
      const shown = helpOfCapture({ help_route: ROUTE });
      return shown ? { help: shown } : "saved";
    },
    () => {},
    (h) => {
      help = h;
    },
  );
  expect(outcome).toBe("empty");
  expect(q.items).toEqual([]); // saved: it left the queue
  const status = statusAfterDrain(noStatus, outcome, true);
  expect(status.text).toBe(SAVED);
  expect(firstScreen(help, status)).toEqual({ help: { contacts: ROUTE.contacts, stale: false } });
  // After Continue: "Saved".
  expect(firstScreen(null, status)).toEqual({ status });
});

test("an answer without help_route is just saved", () => {
  expect(helpOfCapture({ help_route: null })).toBeNull();
  expect(helpOfCapture({})).toBeNull();
  expect(helpOfCapture(undefined)).toBeNull();
});

test("no contacts set: the panel still shows, with the generic line", () => {
  const help = helpOfCapture({ help_route: { contacts: [], reviewed_on: null, stale: false } });
  expect(help).toEqual({ contacts: [], stale: false });
  expect(showsFallback(help!)).toBe(true);
  expect(HELP_FALLBACK).toBe("If you are in danger now, call your local emergency number.");
});

test("on start, GET /v1/help-route saying show opens the panel first", () => {
  expect(helpOnStart({ show: true, route: ROUTE })).toEqual({ contacts: ROUTE.contacts, stale: false });
  expect(helpOnStart({ show: true, route: null })).toEqual({ contacts: [], stale: false });
  expect(helpOnStart({ show: false, route: ROUTE })).toBeNull();
  expect(helpOnStart(null)).toBeNull();
  const status = statusAfterDrain(noStatus, "empty", true);
  expect(firstScreen(helpOnStart({ show: true, route: null }), status)).toEqual({
    help: { contacts: [], stale: false },
  });
});

test("each contact is a tap-to-call link", () => {
  expect(telHref("+00 1234 5678")).toBe("tel:+0012345678");
});

test("contacts past their review date: shown, with the emergency line under them", () => {
  const fresh = helpOfCapture({ help_route: ROUTE })!;
  expect(showsFallback(fresh)).toBe(false);
  const stale = helpOfCapture({ help_route: { ...ROUTE, stale: true } })!;
  expect(stale.contacts).toEqual(ROUTE.contacts);
  expect(showsFallback(stale)).toBe(true);
  expect(showsFallback(helpOnStart({ show: true, route: { ...ROUTE, stale: true } })!)).toBe(true);
});

test("coming back to the page checks again for a waiting route", () => {
  expect(checkHelpOnReturn("visible", "in")).toBe(true);
  expect(checkHelpOnReturn("hidden", "in")).toBe(false);
  expect(checkHelpOnReturn("visible", "out")).toBe(false);
  expect(checkHelpOnReturn("visible", "checking")).toBe(false);
});
