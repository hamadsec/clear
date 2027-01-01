// Today and the work-through: their small rules (Phase 5 Task 6). Every text here is made up.
import { expect, test } from "vitest";
import type { components } from "./api/schema";
import { action, item } from "./test-fixtures";
import { focusKey, href, parse, type Route } from "./routes";
import {
  dateLine,
  dayWords,
  decisionsFor,
  isLaterDay,
  quoteLabel,
  stateWords,
  todayIn,
  todayStatus,
  tomorrowIn,
} from "./today-state";

type ActionOut = components["schemas"]["ActionOut"];

test("parse and href round-trip today, work, calendar and reminders", () => {
  const routes: Route[] = [
    { page: "today" },
    { page: "work" },
    { page: "work", after: "0190a0b0-0000-7000-8000-0000000000a1" },
    { page: "calendar" },
    { page: "calendar", month: "2027-01" },
    { page: "reminders" },
  ];
  for (const r of routes) expect(parse(href(r))).toEqual(r);
  expect(href({ page: "today" })).toBe("#/today");
  expect(href({ page: "calendar", month: "2027-01" })).toBe("#/calendar?month=2027-01");
  expect(href({ page: "reminders" })).toBe("#/reminders");
  expect(parse("#/calendar?month=2027-13")).toEqual({ page: "calendar" });
  expect(parse("#/calendar?month=27-01")).toEqual({ page: "calendar" });
  expect(parse("#/work?after=")).toEqual({ page: "work" });
  // The notification opens /#/today.
  expect(parse("#/today")).toEqual({ page: "today" });
  // A month change keeps focus on its button; the next action moves focus to its heading.
  expect(focusKey({ page: "calendar", month: "2027-01" })).toBe(focusKey({ page: "calendar" }));
  expect(focusKey({ page: "work", after: "a" })).not.toBe(focusKey({ page: "work", after: "b" }));
});

test("decisionsFor never offers more than four at once", () => {
  const states: ActionOut["state"][] = ["proposed", "open", "waiting_gate", "wish", "closed", "left"];
  for (const state of states) {
    for (const title_proposed of [true, false]) {
      const d = decisionsFor(action({ state, title_proposed }));
      expect(d.length).toBeLessThanOrEqual(4);
      expect(new Set(d.map((x) => x.op)).size).toBe(d.length);
    }
  }
  const labels = (a: ActionOut) => decisionsFor(a).map((d) => d.label);
  expect(labels(action({ state: "proposed", title_proposed: true }))).toEqual(["Accept", "Change", "Later", "Not for me"]);
  // An open action whose next step Clear proposed is still to be accepted.
  expect(labels(action({ state: "open", title_proposed: true }))).toEqual(["Accept", "Change", "Later", "Not for me"]);
  expect(labels(action({ state: "open" }))).toEqual(["Done", "Drop", "Later", "Change kind"]);
  expect(labels(action({ state: "waiting_gate" }))).toEqual(["Start now", "Not for me"]);
  expect(labels(action({ state: "closed" }))).toEqual([]);
  expect(labels(action({ state: "left" }))).toEqual([]);
  expect(decisionsFor(action({ state: "open" })).map((d) => d.op)).toEqual(["done", "drop", "defer", "kind"]);
});

test("Today empty state reads as success", () => {
  const empty = { line: "Nothing is due in the next three days.", actions: [], more: false };
  const s = todayStatus(empty, "");
  expect(s.line).toBe("Nothing is due in the next three days.");
  expect(s.calm).toBe(true);
  expect(s.offerWorkThrough).toBe(false);
  expect(s.line.toLowerCase()).not.toMatch(/no actions|nothing to show|error|empty|missed|streak/);
  expect(todayStatus(null, "").line).toBe("Loading…");
  expect(todayStatus(null, "Clear cannot be reached.").line).toBe("Clear cannot be reached.");
  const one = todayStatus({ line: "Next: pay made-up bill 1 by Thursday 7 January 2027.", actions: [action()], more: false }, "");
  expect(one.offerWorkThrough).toBe(true);
  expect(one.calm).toBe(false);
});

test("dates on Today and Calendar use the configured zone", () => {
  // 23:30 UTC on 1 January is already 2 January in Helsinki and still 1 January in New York.
  const moment = new Date("2027-01-01T23:30:00Z");
  expect(todayIn(moment, "Europe/Helsinki")).toBe("2027-01-02");
  expect(todayIn(moment, "America/New_York")).toBe("2027-01-01");
  expect(tomorrowIn(moment, "Europe/Helsinki")).toBe("2027-01-03");
  expect(tomorrowIn(new Date("2027-12-31T12:00:00Z"), "UTC")).toBe("2028-01-01");
  // A local day is shown as that day wherever the browser is: never shifted by a zone.
  expect(dayWords("2027-01-02")).toBe("Saturday 2 January 2027");
  expect(dayWords("2027-01-04")).toBe("Monday 4 January 2027");
  expect(dayWords("not a day")).toBe("not a day");
  // Later refuses today and the past, in the configured zone.
  expect(isLaterDay("2027-01-02", moment, "Europe/Helsinki")).toBe(false);
  expect(isLaterDay("2027-01-02", moment, "America/New_York")).toBe(true);
  expect(isLaterDay("2026-12-31", moment, "UTC")).toBe(false);
  expect(isLaterDay("", moment, "UTC")).toBe(false);
});

test("a card's date is absolute, and late says the word Late", () => {
  expect(dateLine(action())).toBe("Due Thursday 7 January 2027");
  expect(dateLine(action({ late: true, due_on: "2027-01-02" }))).toBe("Late since Saturday 2 January 2027");
  expect(dateLine(action({ late: true, due_on: "2027-01-01", ends_on: "2027-01-02" }))).toBe(
    "Late since Saturday 2 January 2027",
  );
  expect(dateLine(action({ due_on: "2027-01-04", ends_on: "2027-01-08", under_way: true }))).toBe(
    "From Monday 4 January 2027 to Friday 8 January 2027",
  );
  expect(dateLine(action({ deferred_to: "2027-01-10" }))).toBe("Later: back on Sunday 10 January 2027");
  expect(dateLine(action({ due_on: null, kind: "waiting_on", since: "2027-01-02" }))).toBe(
    "Waiting since Saturday 2 January 2027",
  );
  expect(dateLine(action({ due_on: null }))).toBe(null);
  for (const a of [action(), action({ late: true })]) {
    expect(dateLine(a) ?? "").not.toMatch(/today|tomorrow|yesterday|ago|in \d|overdue|missed/i);
  }
});

test("the quote says whose words it is", () => {
  expect(quoteLabel(action())).toBe("From your note");
  expect(quoteLabel(action({ derived: true, quote_source: "reading", item: item({ form: "image" }) }))).toBe(
    "Read by AI from the photo",
  );
  expect(quoteLabel(action({ derived: true, quote_source: "reading", item: item({ form: "audio" }) }))).toBe(
    "Written down by AI from the recording",
  );
  expect(quoteLabel(action({ item: item({ form: "document" }) }))).toBe("From the item");
});

test("an action's state in words, never a code", () => {
  expect(stateWords(action({ state: "proposed" }))).toBe("Proposed by Clear");
  expect(stateWords(action({ state: "open" }))).toBe("Open");
  expect(stateWords(action({ state: "closed", reason: "made-up: paid" }))).toBe("Closed. Your reason: made-up: paid");
  expect(stateWords(action({ state: "closed" }))).toBe("Closed");
  expect(stateWords(action({ state: "waiting_gate" }))).toBe("Waiting for something to happen first");
  expect(stateWords(action({ state: "wish" }))).toBe("Kept as a wish");
  expect(stateWords(action({ state: "left" }))).toBe("Left: the words it came from were undone");
});
