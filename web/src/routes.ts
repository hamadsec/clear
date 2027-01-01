// The page's few routes, in the address after "#": no router library, nothing kept elsewhere.
export type Kind = "note" | "photo" | "voice" | "document" | "imported";
export const KINDS: readonly Kind[] = ["note", "photo", "voice", "document", "imported"];
/** People and places found by Clear (Phase 4 Task 5). */
export type EntityKind = "person" | "place";
export const ENTITY_KINDS: readonly EntityKind[] = ["person", "place"];

export type Route =
  | { page: "capture" }
  | { page: "items"; kind?: Kind; q?: string }
  | { page: "item"; id: string }
  | { page: "ask" }
  | { page: "people"; kind?: EntityKind; q?: string }
  | { page: "person"; id: number }
  // Phase 5: Today, the one-at-a-time work-through, the Calendar and the reminder settings.
  | { page: "today" }
  | { page: "work"; after?: string }
  | { page: "calendar"; month?: string }
  | { page: "reminders" };

/** A month as "2027-01". */
const MONTH = /^[0-9]{4}-(0[1-9]|1[0-2])$/;

function isKind(v: string | null): v is Kind {
  return v !== null && (KINDS as readonly string[]).includes(v);
}

function isEntityKind(v: string | null): v is EntityKind {
  return v !== null && (ENTITY_KINDS as readonly string[]).includes(v);
}

/** "#/items?kind=photo&q=lasku", "#/items/<id>", "#/ask", "#/people?kind=place&q=…",
 * "#/people/<id>", "#/today", "#/work?after=<id>", "#/calendar?month=2027-01", "#/reminders";
 * anything else is the capture page. */
export function parse(hash: string): Route {
  const raw = hash.startsWith("#") ? hash.slice(1) : hash;
  const at = raw.indexOf("?");
  const path = at < 0 ? raw : raw.slice(0, at);
  const query = new URLSearchParams(at < 0 ? "" : raw.slice(at + 1));
  if (path === "/ask") return { page: "ask" };
  if (path === "/today") return { page: "today" };
  if (path === "/reminders") return { page: "reminders" };
  if (path === "/work") {
    const after = query.get("after");
    return after ? { page: "work", after } : { page: "work" };
  }
  if (path === "/calendar") {
    const month = query.get("month");
    return month && MONTH.test(month) ? { page: "calendar", month } : { page: "calendar" };
  }
  if (path === "/items") {
    const r: Route = { page: "items" };
    const kind = query.get("kind");
    const q = query.get("q");
    if (isKind(kind)) r.kind = kind;
    if (q) r.q = q;
    return r;
  }
  if (path === "/people") {
    const r: Route = { page: "people" };
    const kind = query.get("kind");
    const q = query.get("q");
    if (isEntityKind(kind)) r.kind = kind;
    if (q) r.q = q;
    return r;
  }
  // At most 15 digits: every such id is a safe integer in JavaScript, never rounded.
  const person = /^\/people\/([1-9][0-9]{0,14})$/.exec(path);
  if (person) return { page: "person", id: Number(person[1]) };
  const item = /^\/items\/([^/]+)$/.exec(path);
  if (item) {
    try {
      return { page: "item", id: decodeURIComponent(item[1]) };
    } catch {
      return { page: "capture" };
    }
  }
  return { page: "capture" };
}

export function href(r: Route): string {
  switch (r.page) {
    case "capture":
      return "#/";
    case "ask":
      return "#/ask";
    case "item":
      return `#/items/${encodeURIComponent(r.id)}`;
    case "items":
    case "people": {
      const query = new URLSearchParams();
      if (r.kind) query.set("kind", r.kind);
      if (r.q) query.set("q", r.q);
      const s = query.toString();
      return s ? `#/${r.page}?${s}` : `#/${r.page}`;
    }
    case "person":
      return `#/people/${r.id}`;
    case "today":
      return "#/today";
    case "reminders":
      return "#/reminders";
    case "work":
      return r.after ? `#/work?${new URLSearchParams({ after: r.after })}` : "#/work";
    case "calendar":
      return r.month ? `#/calendar?month=${r.month}` : "#/calendar";
  }
}

/** Which page is shown: focus moves to its heading when this changes, never on a search or a
 * filter, so the search box keeps focus (Phase 4 review I4). */
export function focusKey(route: Route): string {
  if (route.page === "item") return `item:${route.id}`;
  if (route.page === "person") return `person:${route.id}`;
  // Each action in the work-through is a new page; a month change keeps focus on its button.
  if (route.page === "work") return `work:${route.after ?? ""}`;
  return route.page;
}
