// The Calendar's month grid (Phase 5 Task 6). Every text here is made up.
import { expect, test } from "vitest";
import type { components } from "./api/schema";
import { monthBounds, monthGrid, monthOf, monthWords, shiftMonth } from "./calendar-state";
import { action } from "./test-fixtures";

type CalendarDay = components["schemas"]["CalendarDay"];

const DAYS: CalendarDay[] = [
  { date: "2027-01-02", late: true, actions: [action({ late: true, due_on: "2027-01-02" })] },
  { date: "2027-01-07", late: false, actions: [action(), action({ id: "0190a0b0-0000-7000-8000-0000000000a2" })] },
];

test("monthGrid: Monday first, late days marked by word, no numbers but the day", () => {
  const cells = monthGrid("2027-01", DAYS, "2027-01-05");
  // January 2027 starts on a Friday: Monday 28 December 2026 opens the grid.
  expect(cells[0].date).toBe("2026-12-28");
  expect(cells[0].inMonth).toBe(false);
  expect(cells.length % 7).toBe(0);
  expect(cells.length).toBe(35);
  expect(cells[cells.length - 1].date).toBe("2027-01-31");
  for (let i = 0; i < cells.length; i += 7) expect(new Date(`${cells[i].date}T00:00:00Z`).getUTCDay()).toBe(1);
  const byDate = new Map(cells.map((c) => [c.date, c]));
  expect(byDate.get("2027-01-02")).toMatchObject({ inMonth: true, has: true, late: true, today: false });
  expect(byDate.get("2027-01-07")).toMatchObject({ has: true, late: false });
  expect(byDate.get("2027-01-05")).toMatchObject({ today: true, has: false });
  expect(cells.filter((c) => c.today)).toHaveLength(1);
  // A day outside the month never shows something to do, even if the data held it.
  expect(byDate.get("2026-12-28")).toMatchObject({ has: false, late: false });
  // No per-day count: a cell holds only booleans and its own date, never how many.
  for (const c of cells) {
    expect(Object.keys(c).sort()).toEqual(["date", "has", "inMonth", "label", "late", "today"]);
    expect(c.label).not.toMatch(/\b[0-9]+ (things|actions|items)\b/);
  }
  // February 2027 starts on a Monday and has exactly four weeks.
  const feb = monthGrid("2027-02", [], "2027-01-05");
  expect(feb[0].date).toBe("2027-02-01");
  expect(feb.length).toBe(28);
});

test("monthGrid labels say late / something to do / nothing to do", () => {
  const cells = new Map(monthGrid("2027-01", DAYS, "2027-01-05").map((c) => [c.date, c.label]));
  expect(cells.get("2027-01-02")).toBe("Saturday 2 January 2027, late");
  expect(cells.get("2027-01-07")).toBe("Thursday 7 January 2027, something to do");
  expect(cells.get("2027-01-04")).toBe("Monday 4 January 2027, nothing to do");
});

test("months move by one, and the default month is today's in the configured zone", () => {
  expect(shiftMonth("2027-01", -1)).toBe("2026-12");
  expect(shiftMonth("2027-12", 1)).toBe("2028-01");
  expect(monthOf("2027-01-05")).toBe("2027-01");
  expect(monthWords("2027-01")).toBe("January 2027");
  expect(monthBounds("2027-02")).toEqual({ first: "2027-02-01", last: "2027-02-28" });
  expect(monthBounds("2028-02")).toEqual({ first: "2028-02-01", last: "2028-02-29" });
});
