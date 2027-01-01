// Today, the work-through and an item's actions: the small rules behind the stand-in pages
// (Phase 5 Task 6). FR-20: absolute dates, no counts, late said with the word "Late".
import type { components } from "./api/schema";
import { localDay } from "./dates";

type S = components["schemas"];
type ActionOut = S["ActionOut"];
export type Op = S["DecisionIn"]["op"];
export type ActionKind = ActionOut["kind"];

const DAY = /^([0-9]{4})-([0-9]{2})-([0-9]{2})$/;

/** A "2027-01-02" local day as a UTC midnight, or null when it is not a real day. */
export function dayMoment(day: string): Date | null {
  const m = DAY.exec(day);
  if (!m) return null;
  const moment = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
  return moment.toISOString().slice(0, 10) === day ? moment : null;
}

/** "2027-01-02" from a UTC midnight. */
export function isoDay(moment: Date): string {
  return moment.toISOString().slice(0, 10);
}

/** "Saturday 2 January 2027". The day is already local to the configured zone (the engine
 * works out local days), so it is read in UTC and never shifted. Anything else is shown as is. */
export function dayWords(day: string): string {
  const moment = dayMoment(day);
  if (moment === null) return day;
  const parts = new Intl.DateTimeFormat("en-GB", {
    weekday: "long",
    day: "numeric",
    month: "long",
    year: "numeric",
    timeZone: "UTC",
  }).formatToParts(moment);
  const get = (t: Intl.DateTimeFormatPartTypes) => parts.find((p) => p.type === t)?.value ?? "";
  return `${get("weekday")} ${get("day")} ${get("month")} ${get("year")}`;
}

/** Today's local day in the configured zone (clear.toml via /v1/meta), never the browser's. */
export function todayIn(moment: Date, zone: string): string {
  return localDay(moment.toISOString(), zone);
}

export function tomorrowIn(moment: Date, zone: string): string {
  const today = dayMoment(todayIn(moment, zone)) ?? moment;
  return isoDay(new Date(today.getTime() + 86_400_000));
}

/** Later takes a real day after today, in the configured zone (the engine refuses others too). */
export function isLaterDay(day: string, moment: Date, zone: string): boolean {
  return dayMoment(day) !== null && day > todayIn(moment, zone);
}

/** A card's one date line, absolute; null when the action has no date. */
export function dateLine(a: ActionOut): string | null {
  const end = a.ends_on ?? a.due_on;
  if (a.late && end) return `Late since ${dayWords(end)}`;
  if (a.deferred_to) return `Later: back on ${dayWords(a.deferred_to)}`;
  if (a.due_on && a.ends_on && a.ends_on !== a.due_on) {
    return `From ${dayWords(a.due_on)} to ${dayWords(a.ends_on)}`;
  }
  if (a.due_on) return `Due ${dayWords(a.due_on)}`;
  if (a.since) return `Waiting since ${dayWords(a.since)}`;
  return null;
}

/** Whose words the quote is: the owner's own, or what AI read (FR-20.4). */
export function quoteLabel(a: ActionOut): string {
  if (a.derived) {
    if (a.item.form === "image") return "Read by AI from the photo";
    if (a.item.form === "audio") return "Written down by AI from the recording";
    return "Read by Clear from the file";
  }
  return a.item.form === "text" ? "From your note" : "From the item";
}

const STATE_WORDS: Record<ActionOut["state"], string> = {
  proposed: "Proposed by Clear",
  open: "Open",
  waiting_gate: "Waiting for something to happen first",
  wish: "Kept as a wish",
  closed: "Closed",
  left: "Left: the words it came from were undone",
};

export function stateWords(a: ActionOut): string {
  const words = STATE_WORDS[a.state];
  return a.state === "closed" && a.reason ? `${words}. Your reason: ${a.reason}` : words;
}

/** Today's one line (FR-20.10): the engine's sentence; empty reads as success (FR-20.36). */
export function todayStatus(
  t: S["TodayOut"] | null,
  problem: string,
): { line: string; calm: boolean; offerWorkThrough: boolean } {
  if (problem) return { line: problem, calm: false, offerWorkThrough: false };
  if (t === null) return { line: "Loading…", calm: false, offerWorkThrough: false };
  const any = t.actions.length > 0;
  // Offered whenever something is shown: a proposal on Today is accepted there.
  return { line: t.line, calm: !any, offerWorkThrough: any || t.more };
}

export interface Decision {
  op: Op;
  label: string;
}

const PROPOSAL: Decision[] = [
  { op: "accept", label: "Accept" },
  { op: "replace", label: "Change" },
  { op: "defer", label: "Later" },
  { op: "reject", label: "Not for me" },
];

const OPEN: Decision[] = [
  { op: "done", label: "Done" },
  { op: "drop", label: "Drop" },
  { op: "defer", label: "Later" },
  { op: "kind", label: "Change kind" },
];

/** Which buttons one action shows: never more than four at once (FR-20.8). */
export function decisionsFor(a: ActionOut): Decision[] {
  if (a.state === "closed" || a.state === "left") return [];
  if (a.state === "waiting_gate") {
    return [
      { op: "start_now", label: "Start now" },
      { op: "reject", label: "Not for me" },
    ];
  }
  if (a.state === "proposed" || a.state === "wish" || a.title_proposed) return PROPOSAL;
  return OPEN;
}

/** The six kinds, in words, for Change kind (FR-20.18). */
export const KIND_CHOICES: { kind: ActionKind; words: string }[] = [
  { kind: "must_do", words: "Must do" },
  { kind: "good_for_me", words: "Good for me" },
  { kind: "decide", words: "Decide" },
  { kind: "errand", words: "Errand" },
  { kind: "waiting_on", words: "Waiting on" },
  { kind: "just_know", words: "Just know" },
];
