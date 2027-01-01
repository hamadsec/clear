// The small rules of the "My items" and item pages, kept out of the components to be tested.
// Stand-ins for screens 4 and 5 (Architecture section 7), replaced whole in Phase 6.
import type { components } from "./api/schema";
import type { EntityKind, Kind } from "./routes";

type S = components["schemas"];
export type ItemOut = S["ItemOut"];

export const NOTHING_YET = "Nothing here yet.";
export const PAGE_SIZE = 50;

/** The filter buttons, in order; "All" comes first and is no filter. */
export const KIND_LABELS: Record<Kind, string> = {
  note: "Notes",
  photo: "Photos",
  voice: "Voice notes",
  document: "Documents",
  imported: "Imported",
};

const KIND_PLURAL: Record<Kind, string> = {
  note: "notes",
  photo: "photos",
  voice: "voice notes",
  document: "documents",
  imported: "imported items",
};

export const CATCHING_UP = "Search is still catching up, so the newest items may not be found yet.";

/** FR-20's one status line for a word search, the catching-up note folded in (review M8). While
 * search catches up it never says no item has the words (FR-6.3). */
export function searchStatus({ state, any }: { state: "ok" | "catching_up"; any: boolean }): string {
  if (any) {
    const found = "Items with these words, best match first.";
    return state === "catching_up" ? `${found} ${CATCHING_UP}` : found;
  }
  return state === "catching_up" ? `Nothing found yet. ${CATCHING_UP}` : "No item has these words.";
}

/** FR-20.13: where a filter hides anything, how many, outside any fold. null when it hides none. */
export function hiddenLine(kind: Kind | undefined, hidden: number | null): string | null {
  if (kind === undefined || hidden === null || hidden <= 0) return null;
  const others = hidden === 1 ? "1 other item is hidden." : `${hidden} other items are hidden.`;
  return `Showing ${KIND_PLURAL[kind]} only. ${others}`;
}

/** FR-3.3: a fact below 0.6 is shown as unsure. */
export function confidenceLabel(c: number): "sure" | "unsure" {
  return c < 0.6 ? "unsure" : "sure";
}

const FORM_WORDS: Record<ItemOut["form"], string> = {
  text: "Note",
  image: "Photo",
  audio: "Voice note",
  document: "File",
  file: "File",
};

/** The item's kind in words. */
export function formWord(item: Pick<ItemOut, "form">): string {
  return FORM_WORDS[item.form] ?? "File";
}

/** A row's name: its title, or its kind in words, never a blank. */
export function rowTitle(item: Pick<ItemOut, "form" | "title">): string {
  const t = item.title?.trim();
  return t ? t : formWord(item);
}

const READING_WORDS: Record<S["ReadingView"]["kind"], string> = {
  "image-text": "Read by AI from the photo",
  "scan-text": "Read by AI from the photo",
  transcript: "Written down by AI from the recording",
  "pdf-text": "Read from the PDF",
  "docx-text": "Read from the Word file",
};

export function readingLabel(kind: S["ReadingView"]["kind"], model: string | null): string {
  const words = READING_WORDS[kind] ?? "Read by Clear";
  return model ? `${words} (${model})` : words;
}

const FACT_WORDS: Record<S["FactView"]["type"], string> = {
  date: "Date",
  amount: "Amount",
  person: "Person",
  place: "Place",
  commitment: "Promise or task",
};

export function factLabel(type: S["FactView"]["type"]): string {
  return FACT_WORDS[type] ?? type;
}

const LAYER_WORDS: Record<ItemOut["layer"], string> = {
  locked: "Locked: never sent to AI",
  own: "Your own",
  external: "From someone else",
};

export function layerWords(layer: ItemOut["layer"]): string {
  return LAYER_WORDS[layer] ?? layer;
}

export type Part = { text: string; mark: boolean };

/**
 * `text` cut into plain and marked parts. Spans are [start, end) in code points, as the engine
 * counts them (Python), not in UTF-16 units. A span out of range or empty is ignored.
 */
export function marked(text: string, spans: readonly (readonly [number, number])[]): Part[] {
  const chars = Array.from(text);
  const ok = spans
    .filter(([a, b]) => Number.isInteger(a) && Number.isInteger(b) && a >= 0 && b > a && b <= chars.length)
    .map(([a, b]) => [a, b] as const)
    .sort((x, y) => x[0] - y[0]);
  const out: Part[] = [];
  let at = 0;
  for (const [a, b] of ok) {
    if (a < at) continue; // overlapping: the first one wins
    if (a > at) out.push({ text: chars.slice(at, a).join(""), mark: false });
    out.push({ text: chars.slice(a, b).join(""), mark: true });
    at = b;
  }
  if (at < chars.length || out.length === 0) out.push({ text: chars.slice(at).join(""), mark: false });
  return out;
}

const ORIGIN_WORDS: Record<string, string> = {
  capture: "Captured in Clear",
  import: "Imported from files",
};

/** An origin Clear does not know is shown as it is (FR-20.3). */
export function originWords(origin: string): string {
  return ORIGIN_WORDS[origin] ?? origin;
}

// --- people and places found by Clear (Phase 4 Task 5) ---------------------------------------

export const ENTITY_KIND_LABELS: Record<EntityKind, string> = { person: "People", place: "Places" };

const ENTITY_WORD: Record<EntityKind, string> = { person: "Person", place: "Place" };

/** Said wherever the groups are shown: Clear made them, not the owner, and they can be wrong. */
export const FOUND_BY_CLEAR =
  "Found by Clear in your items. Clear groups names by their spelling, so one person or place may show up twice.";

const inItems = (n: number) => (n === 1 ? "in 1 item" : `in ${n} items`);

/** A row of the list: "Person · in 3 items". */
export function entityLine(e: { kind: EntityKind; items: number }): string {
  return `${ENTITY_WORD[e.kind]} · ${inItems(e.items)}`;
}

/** Under a person's or place's name: what it is, and the order of its items (FR-4.4). */
export function mentionsLine(e: { kind: EntityKind; items: number }): string {
  const line = `${ENTITY_WORD[e.kind]} found by Clear, ${inItems(e.items)}.`;
  return e.items > 1 ? `${line} Oldest first.` : line;
}

/** The people list's one status line. While search catches up it never says Clear found
 * nobody (FR-6.3). */
export function entitiesStatus({
  state,
  any,
  q,
}: {
  state: "ok" | "catching_up";
  any: boolean;
  q: string | undefined;
}): string {
  if (any) {
    const found = "People and places in your items, the most mentioned first.";
    return state === "catching_up" ? `${found} ${CATCHING_UP}` : found;
  }
  if (state === "catching_up") return `None found yet. ${CATCHING_UP}`;
  return q ? "No person or place has that name." : "Clear has not found any people or places yet.";
}
