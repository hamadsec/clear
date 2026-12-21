// The small state rules of the capture page, kept out of the components so they can be tested.
import type { Pending, QueueStore } from "./queue";

export type NewCapture = { text: string } | { file: Blob; mediaType: string };

export const SAVED = "Saved";
export const SAVING = "Saving…";
export const WAITING = "Not saved yet. Clear will keep trying.";
export const SIGN_IN_TO_SAVE = "Not saved yet. Sign in and Clear will send it.";
export const NOT_KEPT = "This browser could not keep the capture, so it was not saved. Try Save again.";

/** Puts a capture into the queue. null when the queue could not keep it. */
export async function enqueue(
  store: QueueStore,
  c: NewCapture,
  locked: boolean,
  id: string = crypto.randomUUID(),
  capturedAt: string = new Date().toISOString(),
): Promise<Pending | null> {
  const p: Pending = { id, ...c, locked, capturedAt };
  try {
    await store.put(p);
    return p;
  } catch {
    return null;
  }
}

// --- what the form holds ------------------------------------------------------------------

/** `held`: a photo or recording the queue could not keep, waiting for Save to try again. */
export type Draft = { text: string; held: NewCapture | null; locked: boolean };

export const emptyDraft: Draft = { text: "", held: null, locked: false };

/** What Save sends: a held photo or recording first, else the text. */
export function nextToSave(d: Draft): NewCapture | null {
  if (d.held) return d.held;
  return d.text.trim() === "" ? null : { text: d.text };
}

/**
 * The form after trying to keep `c`. Only a kept capture leaves the form, and only then does
 * the lock go back to off. One that was not kept stays: text in the box, a file held.
 */
export function afterKeep(d: Draft, c: NewCapture, kept: boolean): Draft {
  if (!kept) return "text" in c ? d : { ...d, held: c };
  return {
    text: "text" in c ? "" : d.text,
    held: d.held === c ? null : d.held,
    locked: false,
  };
}

// --- the status line ----------------------------------------------------------------------

/** `sticky`: a capture was not kept; no drain result replaces that until the user acts. */
export type Status = { text: string; sticky: boolean };

export const noStatus: Status = { text: "", sticky: false };

export function statusAfterEnqueue(kept: boolean): Status {
  return kept ? { text: SAVING, sticky: false } : { text: NOT_KEPT, sticky: true };
}

export function statusAfterDrain(
  s: Status,
  outcome: "empty" | "waiting" | "sign-in",
  savedAny: boolean,
): Status {
  if (s.sticky) return s;
  if (outcome === "waiting") return { text: WAITING, sticky: false };
  if (outcome === "sign-in") return { text: SIGN_IN_TO_SAVE, sticky: false };
  return { text: savedAny ? SAVED : "", sticky: false };
}

// --- the route to help (FR-16.8) ----------------------------------------------------------

export type HelpContact = { label: string; number: string };
/** What the help panel shows. `stale`: the contacts are past their review date. */
export type Help = { contacts: HelpContact[]; stale: boolean };
type RouteOut =
  | { contacts: HelpContact[]; reviewed_on?: string | null; stale?: boolean }
  | null
  | undefined;

// The words on screen. No other text, and no mention of what Clear found.
export const HELP_HEADING = "You don't have to deal with this alone.";
export const HELP_BODY =
  "If you are thinking about harming yourself or ending your life, talk to someone now.";
export const HELP_FALLBACK = "If you are in danger now, call your local emergency number.";
export const HELP_CONTINUE = "Continue";

const help = (route: RouteOut): Help => ({
  contacts: route?.contacts ?? [],
  stale: route?.stale ?? false,
});

/** The generic emergency line: instead of contacts when none are set, and under them when
 * they are past their review date, so a line that has closed still leaves a way to help. */
export function showsFallback(h: Help): boolean {
  return h.contacts.length === 0 || h.stale;
}

/** Coming back to the page: look again for a route waiting since it was last checked. */
export function checkHelpOnReturn(
  visibility: string,
  session: "checking" | "in" | "out",
): boolean {
  return visibility === "visible" && session === "in";
}

/** A capture's answer carries `help_route` when typed text matched the word list. */
export function helpOfCapture(body: { help_route?: RouteOut } | undefined): Help | null {
  return body?.help_route ? help(body.help_route) : null;
}

/** On start: GET /v1/help-route says whether a sign of risk is waiting. */
export function helpOnStart(answer: { show: boolean; route: RouteOut } | null): Help | null {
  return answer?.show ? help(answer.route) : null;
}

/** The help route comes before anything else, "Saved" included, until Continue. */
export function firstScreen(h: Help | null, status: Status): { help: Help } | { status: Status } {
  return h ? { help: h } : { status };
}

export function telHref(number: string): string {
  return `tel:${number.replace(/\s+/g, "")}`;
}
