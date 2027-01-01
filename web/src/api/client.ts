// The only file that calls the network. Every call goes through the published contract
// (schema.d.ts is generated from engine/openapi.json; CI fails if it is stale).
import createClient from "openapi-fetch";
import { helpOfCapture, helpOnStart, type Help } from "../capture-state";
import type { Pending, SendResult } from "../queue";
import type { EntityKind, Kind } from "../routes";
import type { components, paths } from "./schema";

// Same origin: the session cookie is the api's (HttpOnly); the page never touches it.
const api = createClient<paths>({ baseUrl: location.origin, credentials: "same-origin" });

type ErrorBody = { error?: { message?: string } };

function messageOf(body: unknown, fallback: string): string {
  const message = (body as ErrorBody | undefined)?.error?.message;
  return typeof message === "string" && message ? message : fallback;
}

export async function signedIn(): Promise<boolean | "unreachable"> {
  try {
    const { response } = await api.GET("/v1/session");
    if (response.status === 200) return true;
    if (response.status === 401) return false;
    return "unreachable";
  } catch {
    return "unreachable";
  }
}

/** null when signed in, otherwise a sentence to show. */
export async function signIn(passphrase: string): Promise<string | null> {
  try {
    const { response, error } = await api.POST("/v1/session", { body: { passphrase } });
    if (response.status === 204) return null;
    return messageOf(error, "Clear could not sign you in. Try again in a moment.");
  } catch {
    return "Clear cannot be reached. Check the connection and try again.";
  }
}

const REFUSED: Record<number, string> = {
  413: "Clear refused this capture: it is too large.",
  415: "Clear refused this capture: it keeps photos and voice notes only.",
  422: "Clear refused this capture.",
};

export async function sendCapture(p: Pending): Promise<SendResult> {
  const fields = {
    client_capture_id: p.id,
    captured_at: p.capturedAt,
    locked: p.locked,
  };
  // The engine reads the other fields before the file, so the file goes last.
  const form = new FormData();
  form.append("client_capture_id", fields.client_capture_id);
  form.append("captured_at", fields.captured_at);
  form.append("locked", String(fields.locked));
  if (p.file) {
    form.append("file", new Blob([p.file], { type: p.mediaType ?? p.file.type }), "capture");
  } else {
    form.append("text", p.text ?? "");
  }
  let status: number;
  let error: unknown;
  let help: Help | null = null;
  try {
    const answer = await api.POST("/v1/captures", { body: fields, bodySerializer: () => form });
    status = answer.response.status;
    error = answer.error;
    help = helpOfCapture(answer.data);
  } catch {
    return "retry"; // the network, or the engine is not answering
  }
  if (status === 201 || status === 200) return help ? { help } : "saved";
  if (status === 401) return "sign-in";
  if (status in REFUSED) return { rejected: messageOf(error, REFUSED[status]) };
  // 5xx, and anything the contract does not promise: keep it rather than lose it.
  return "retry";
}

/** On start: the route to help, if a sign of risk is waiting (FR-16.8). null otherwise. */
export async function waitingHelp(): Promise<Help | null> {
  try {
    const { data } = await api.GET("/v1/help-route");
    return helpOnStart(data ?? null);
  } catch {
    return null;
  }
}

/** The time zone every date is shown in (clear.toml, via /v1/meta); null when unknown. */
export async function timeZone(): Promise<string | null> {
  try {
    const { data } = await api.GET("/v1/meta");
    return data?.timezone ?? null;
  } catch {
    return null;
  }
}

/** Continue was pressed: the route has been shown. If this fails it shows again next time. */
export async function helpSeen(): Promise<void> {
  try {
    await api.POST("/v1/help-route/seen");
  } catch {
    // shown again on the next start, which is the safe side
  }
}

// --- My items and Ask (Phase 4 Task 4) ------------------------------------------------------

type S = components["schemas"];

/** What a read gives the page: the data, a sign-in, or a sentence to show. */
export type Got<T> = { data: T } | { signIn: true } | { problem: string };

const UNREACHABLE = "Clear cannot be reached. Check the connection and try again.";

type Answer<T> = { data?: T; error?: unknown; response: Response };

function got<T>(answer: Answer<T>, fallback: string): Got<T> {
  if (answer.response.status === 401) return { signIn: true };
  if (answer.data !== undefined && answer.response.ok) return { data: answer.data };
  return { problem: messageOf(answer.error, fallback) };
}

async function attempt<T>(call: () => Promise<Got<T>>): Promise<Got<T>> {
  try {
    return await call();
  } catch {
    return { problem: UNREACHABLE };
  }
}

export function listItems(kind: Kind | undefined, before: string | null): Promise<Got<S["ItemPage"]>> {
  return attempt(async () =>
    got(
      await api.GET("/v1/items", { params: { query: { kind, before: before ?? undefined, limit: 50 } } }),
      "Clear could not list your items. Try again in a moment.",
    ),
  );
}

export function getItem(id: string): Promise<Got<S["ItemWithText"]>> {
  return attempt(async () =>
    got(
      await api.GET("/v1/items/{item_id}", { params: { path: { item_id: id } } }),
      "This item is not here. It may have been removed.",
    ),
  );
}

export function getInterpretation(id: string): Promise<Got<S["Interpretation"]>> {
  return attempt(async () =>
    got(
      await api.GET("/v1/items/{item_id}/interpretation", { params: { path: { item_id: id } } }),
      "What Clear read from this item could not be loaded.",
    ),
  );
}

export function searchWords(q: string, kind?: Kind): Promise<Got<S["SearchResults"]>> {
  return attempt(async () =>
    got(
      // openapi-fetch widens [start, end] pairs to number[]; the contract says pairs.
      (await api.GET("/v1/search", { params: { query: { q, kind } } })) as Answer<S["SearchResults"]>,
      "Word search did not work this time. Try again in a moment.",
    ),
  );
}

export function ask(question: string): Promise<Got<S["AskOut"]>> {
  return attempt(async () =>
    got(await api.POST("/v1/ask", { body: { question } }), "Ask did not work this time. Try again in a moment."),
  );
}

export function summarise(question: string, passageIds: number[]): Promise<Got<S["SummaryOut"]>> {
  return attempt(async () =>
    got(
      await api.POST("/v1/ask/summary", { body: { question, passage_ids: passageIds } }),
      "The summary could not be written this time.",
    ),
  );
}

export function listEntities(kind?: EntityKind, q?: string): Promise<Got<S["EntityList"]>> {
  return attempt(async () =>
    got(
      await api.GET("/v1/entities", { params: { query: { kind, q: q || undefined } } }),
      "Clear could not list the people and places. Try again in a moment.",
    ),
  );
}

export function getEntity(id: number): Promise<Got<S["EntityView"]>> {
  return attempt(async () =>
    got(
      await api.GET("/v1/entities/{entity_id}", { params: { path: { entity_id: id } } }),
      "This person or place is not here any more. Its items may have changed.",
    ),
  );
}

/** Where the page shows an item's original bytes (photo, voice note, file). */
export function originalUrl(id: string): string {
  return `/v1/items/${encodeURIComponent(id)}/original`;
}

// --- Today, the work-through, the Calendar and reminders (Phase 5 Task 6) --------------------

export function getToday(): Promise<Got<S["TodayOut"]>> {
  return attempt(async () =>
    got(await api.GET("/v1/today"), "Clear could not show Today. Try again in a moment."),
  );
}

/** The next action to go through after `after`; null when nothing else is left (204). */
export function nextAction(after: string | undefined): Promise<Got<S["ActionOut"] | null>> {
  return attempt(async (): Promise<Got<S["ActionOut"] | null>> => {
    const answer = await api.GET("/v1/actions/next", { params: { query: { after } } });
    if (answer.response.status === 204) return { data: null };
    return got(answer, "Clear could not find the next one. Try again in a moment.");
  });
}

export function itemActions(id: string): Promise<Got<S["ItemActions"]>> {
  return attempt(async () =>
    got(
      await api.GET("/v1/items/{item_id}/actions", { params: { path: { item_id: id } } }),
      "What Clear proposes to do about this item could not be loaded.",
    ),
  );
}

/** One decision; a stale one comes back as a problem: "Nothing was changed: look at it again." */
export function decide(id: string, body: S["DecisionIn"]): Promise<Got<S["ActionOut"]>> {
  return attempt(async () =>
    got(
      await api.POST("/v1/actions/{action_id}/decision", { params: { path: { action_id: id } }, body }),
      "Nothing was changed. Try again in a moment.",
    ),
  );
}

export function getCalendar(first: string, last: string): Promise<Got<S["CalendarOut"]>> {
  return attempt(async () =>
    got(
      await api.GET("/v1/calendar", { params: { query: { from: first, to: last } } }),
      "Clear could not show the calendar. Try again in a moment.",
    ),
  );
}

export function getReminder(): Promise<Got<S["ReminderSettings"]>> {
  return attempt(async () =>
    got(await api.GET("/v1/settings/reminder"), "Clear could not read the reminder settings."),
  );
}

export function putReminder(body: S["ReminderSettings"]): Promise<Got<S["ReminderSettings"]>> {
  return attempt(async () =>
    got(await api.PUT("/v1/settings/reminder", { body }), "The reminder settings were not saved. Try again."),
  );
}

/** The worker's public push key, or null when it has none. Throws when Clear cannot be reached. */
export async function pushKey(): Promise<string | null> {
  const { data, response } = await api.GET("/v1/push/key");
  if (!response.ok || data === undefined) throw new Error("no answer");
  return data.public_key;
}

/** A phone's subscription, as PushSubscription.toJSON() gives it. */
export async function savePushSubscription(s: unknown): Promise<boolean> {
  const sub = s as { endpoint?: unknown; keys?: { p256dh?: unknown; auth?: unknown } };
  const { endpoint, keys } = sub ?? {};
  if (typeof endpoint !== "string" || typeof keys?.p256dh !== "string" || typeof keys?.auth !== "string") {
    return false;
  }
  try {
    const { response } = await api.POST("/v1/push/subscriptions", {
      body: { endpoint, keys: { p256dh: keys.p256dh, auth: keys.auth } },
    });
    return response.ok;
  } catch {
    return false;
  }
}

/** Asks the worker for a test message to every phone that turned reminders on. */
export async function sendTestPush(): Promise<Got<true>> {
  return attempt(async (): Promise<Got<true>> => {
    const { response, error } = await api.POST("/v1/push/test");
    if (response.status === 401) return { signIn: true };
    if (response.status === 202) return { data: true };
    return { problem: messageOf(error, "The test was not sent. Try again in a moment.") };
  });
}
