// The Calendar's month grid (Phase 5 Task 6): Monday first, one cell a day, whether a day holds
// something and whether it is late, never how many (FR-20.34).
import type { components } from "./api/schema";
import { dayMoment, dayWords, isoDay } from "./today-state";

type CalendarDay = components["schemas"]["CalendarDay"];

export interface Cell {
  date: string;
  inMonth: boolean;
  today: boolean;
  has: boolean;
  late: boolean;
  /** For screen readers: "Saturday 2 January 2027, something to do" | ", late" | ", nothing to do". */
  label: string;
}

const DAY_MS = 86_400_000;

/** "2027-01" of "2027-01-05". */
export function monthOf(day: string): string {
  return day.slice(0, 7);
}

/** The month `by` months from `month`. */
export function shiftMonth(month: string, by: number): string {
  const [y, m] = month.split("-").map(Number);
  return isoDay(new Date(Date.UTC(y, m - 1 + by, 1))).slice(0, 7);
}

export function monthBounds(month: string): { first: string; last: string } {
  const [y, m] = month.split("-").map(Number);
  return { first: `${month}-01`, last: isoDay(new Date(Date.UTC(y, m, 0))) };
}

/** "January 2027". */
export function monthWords(month: string): string {
  const moment = dayMoment(`${month}-01`);
  if (moment === null) return month;
  return new Intl.DateTimeFormat("en-GB", { month: "long", year: "numeric", timeZone: "UTC" }).format(moment);
}

function label(date: string, has: boolean, late: boolean): string {
  const what = late ? "late" : has ? "something to do" : "nothing to do";
  return `${dayWords(date)}, ${what}`;
}

/** Whole weeks from the Monday on or before the 1st to the Sunday on or after the last day. */
export function monthGrid(month: string, days: CalendarDay[], today: string): Cell[] {
  const { first, last } = monthBounds(month);
  const start = dayMoment(first);
  const end = dayMoment(last);
  if (start === null || end === null) return [];
  const byDate = new Map(days.map((d) => [d.date, d]));
  const back = (start.getUTCDay() + 6) % 7; // Monday 0 … Sunday 6
  const ahead = (7 - end.getUTCDay()) % 7;
  const cells: Cell[] = [];
  for (let t = start.getTime() - back * DAY_MS; t <= end.getTime() + ahead * DAY_MS; t += DAY_MS) {
    const date = isoDay(new Date(t));
    const inMonth = date >= first && date <= last;
    const day = inMonth ? byDate.get(date) : undefined;
    const has = day !== undefined && day.actions.length > 0;
    const late = has && day.late;
    cells.push({ date, inMonth, today: date === today, has, late, label: label(date, has, late) });
  }
  return cells;
}
