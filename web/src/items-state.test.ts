// The "My items" page's small rules (Phase 4 Task 4). Every text here is made up.
/// <reference types="vite/client" />
import { expect, test } from "vitest";
import type { components } from "./api/schema";
import {
  confidenceLabel,
  factLabel,
  hiddenLine,
  layerWords,
  marked,
  originWords,
  readingLabel,
  rowTitle,
  NOTHING_YET,
  searchStatus,
  entitiesStatus,
  entityLine,
  ENTITY_KIND_LABELS,
  FOUND_BY_CLEAR,
  mentionsLine,
} from "./items-state";
import { focusKey, href, parse, type Route } from "./routes";

type ItemOut = components["schemas"]["ItemOut"];

function item(over: Partial<ItemOut>): ItemOut {
  return {
    id: "0190a0b0-0000-7000-8000-000000000001",
    form: "text",
    layer: "own",
    layer_basis: "captured by the owner",
    layer_confirmed: false,
    origin: "capture",
    actor: "owner",
    captured_at: "2026-12-31T14:05:00.000000Z",
    recorded_at: "2026-12-31T14:05:01.000000Z",
    media_type: "text/plain; charset=utf-8",
    byte_size: 10,
    client_capture_id: null,
    title: null,
    ...over,
  };
}

test("parse and href round-trip every route", () => {
  const routes: Route[] = [
    { page: "capture" },
    { page: "items" },
    { page: "items", kind: "photo" },
    { page: "items", q: "made-up lasku" },
    { page: "items", kind: "voice", q: "رسید & ?#=" },
    { page: "item", id: "0190a0b0-0000-7000-8000-000000000001" },
    { page: "ask" },
    { page: "people" },
    { page: "people", kind: "place" },
    { page: "people", kind: "person", q: "Made-up ٹیسٹ & ?#=" },
    { page: "person", id: 42 },
  ];
  for (const r of routes) expect(parse(href(r))).toEqual(r);
  expect(parse("#/items?kind=photo&q=lasku")).toEqual({ page: "items", kind: "photo", q: "lasku" });
  expect(parse("#/items/abc")).toEqual({ page: "item", id: "abc" });
  expect(parse("#/ask")).toEqual({ page: "ask" });
  for (const unknown of ["", "#", "#/", "#/nope", "#/items/", "#/items/a/b", "javascript:x"]) {
    expect(parse(unknown)).toEqual({ page: "capture" });
  }
  // An unknown kind or an empty query is dropped, not passed on.
  expect(parse("#/items?kind=bogus&q=")).toEqual({ page: "items" });
  expect(href({ page: "capture" })).toBe("#/");
});

test("hiddenLine says how many items the filter hides", () => {
  expect(hiddenLine("photo", 240)).toBe("Showing photos only. 240 other items are hidden.");
  expect(hiddenLine("voice", 1)).toBe("Showing voice notes only. 1 other item is hidden.");
  expect(hiddenLine("imported", 3)).toBe("Showing imported items only. 3 other items are hidden.");
  expect(hiddenLine(undefined, null)).toBeNull();
  expect(hiddenLine(undefined, 5)).toBeNull();
  expect(hiddenLine("note", null)).toBeNull();
  expect(hiddenLine("note", 0)).toBeNull(); // the filter hides nothing
});

test("confidence under 0.6 is unsure", () => {
  expect(confidenceLabel(0.59)).toBe("unsure");
  expect(confidenceLabel(0)).toBe("unsure");
  expect(confidenceLabel(0.6)).toBe("sure");
  expect(confidenceLabel(1)).toBe("sure");
});

test("a row names its item in words, never a blank", () => {
  expect(rowTitle(item({ title: "Made-up first line" }))).toBe("Made-up first line");
  expect(rowTitle(item({ form: "image" }))).toBe("Photo");
  expect(rowTitle(item({ form: "audio" }))).toBe("Voice note");
  expect(rowTitle(item({ form: "document" }))).toBe("File");
  expect(rowTitle(item({ form: "file" }))).toBe("File");
  expect(rowTitle(item({ form: "text" }))).toBe("Note");
});

test("readings, facts and layers are named in words", () => {
  expect(readingLabel("image-text", "made/model")).toBe("Read by AI from the photo (made/model)");
  expect(readingLabel("scan-text", null)).toBe("Read by AI from the photo");
  expect(readingLabel("transcript", "made/stt")).toBe("Written down by AI from the recording (made/stt)");
  expect(readingLabel("pdf-text", null)).toBe("Read from the PDF");
  expect(readingLabel("docx-text", null)).toBe("Read from the Word file");
  expect(factLabel("amount")).toBe("Amount");
  expect(factLabel("commitment")).toBe("Promise or task");
  expect(layerWords("locked")).toBe("Locked: never sent to AI");
  expect(layerWords("own")).toBe("Your own");
  expect(layerWords("external")).toBe("From someone else");
  expect(NOTHING_YET).toBe("Nothing here yet.");
  expect(originWords("capture")).toBe("Captured in Clear");
  expect(originWords("made-up-source")).toBe("made-up-source");
});

test("marked splits text into plain and marked parts, ignoring bad spans", () => {
  expect(marked("made up words", [[5, 7]])).toEqual([
    { text: "made ", mark: false },
    { text: "up", mark: true },
    { text: " words", mark: false },
  ]);
  expect(marked("abc", [])).toEqual([{ text: "abc", mark: false }]);
  expect(marked("abc", [[2, 9], [-1, 1], [1, 1]])).toEqual([{ text: "abc", mark: false }]);
  expect(marked("abcdef", [[3, 5], [0, 2]])).toEqual([
    { text: "ab", mark: true },
    { text: "c", mark: false },
    { text: "de", mark: true },
    { text: "f", mark: false },
  ]);
  // Offsets count code points, as the engine does: an emoji is one.
  expect(marked("\u{1F600}ab", [[1, 2]])).toEqual([
    { text: "\u{1F600}", mark: false },
    { text: "a", mark: true },
    { text: "b", mark: false },
  ]);
});

test("no dangerouslySetInnerHTML in web/src", () => {
  const files = import.meta.glob("./**/*.{ts,tsx}", { query: "?raw", import: "default", eager: true });
  const names = Object.keys(files);
  expect(names).toContain("./Items.tsx");
  expect(names).toContain("./Ask.tsx");
  const word = ["dangerously", "SetInnerHTML"].join("");
  for (const [name, text] of Object.entries(files)) {
    if (name.endsWith(".test.ts")) continue;
    expect(String(text).includes(word), name).toBe(false);
    expect(String(text).includes("innerHTML"), name).toBe(false);
  }
});

test("FR-20 one status line: catching up is folded in, and never 'no item' while catching up", () => {
  // Phase 4 review M8, FR-6.3.
  expect(searchStatus({ state: "ok", any: true })).toBe("Items with these words, best match first.");
  expect(searchStatus({ state: "ok", any: false })).toBe("No item has these words.");
  expect(searchStatus({ state: "catching_up", any: true })).toBe(
    "Items with these words, best match first. Search is still catching up, so the newest items may not be found yet.",
  );
  const none = searchStatus({ state: "catching_up", any: false });
  expect(none).toBe("Nothing found yet. Search is still catching up, so the newest items may not be found yet.");
  expect(none).not.toContain("No item");
});

test("focus moves on a page change, not on a search or a filter (Phase 4 review I4)", () => {
  expect(focusKey({ page: "items" })).toBe(focusKey({ page: "items", q: "lasku", kind: "photo" }));
  expect(focusKey({ page: "items" })).not.toBe(focusKey({ page: "ask" }));
  expect(focusKey({ page: "item", id: "a" })).not.toBe(focusKey({ page: "item", id: "b" }));
});

test("people and places: routes, a page change moves focus, a bad id or kind is dropped", () => {
  expect(href({ page: "people" })).toBe("#/people");
  expect(href({ page: "person", id: 7 })).toBe("#/people/7");
  expect(parse("#/people?kind=place&q=kotka")).toEqual({ page: "people", kind: "place", q: "kotka" });
  expect(parse("#/people?kind=thing&q=")).toEqual({ page: "people" });
  for (const bad of ["#/people/0", "#/people/-1", "#/people/abc", "#/people/1.5", "#/people/1/x", "#/people/99999999999999999999", "#/people/9007199254740993"]) {
    expect(parse(bad)).toEqual({ page: "capture" });
  }
  expect(focusKey({ page: "person", id: 1 })).not.toBe(focusKey({ page: "person", id: 2 }));
  expect(focusKey({ page: "people" })).toBe(focusKey({ page: "people", kind: "place", q: "x" }));
});

test("people and places are named as found by Clear, with plain counts", () => {
  expect(ENTITY_KIND_LABELS).toEqual({ person: "People", place: "Places" });
  expect(FOUND_BY_CLEAR).toBe(
    "Found by Clear in your items. Clear groups names by their spelling, so one person or place may show up twice.",
  );
  expect(entityLine({ kind: "person", items: 3 })).toBe("Person · in 3 items");
  expect(entityLine({ kind: "place", items: 1 })).toBe("Place · in 1 item");
  expect(mentionsLine({ kind: "person", items: 2 })).toBe("Person found by Clear, in 2 items. Oldest first.");
  expect(mentionsLine({ kind: "place", items: 1 })).toBe("Place found by Clear, in 1 item.");
});

test("the people list's status never says nobody while search catches up (FR-6.3)", () => {
  expect(entitiesStatus({ state: "ok", any: true, q: undefined })).toBe(
    "People and places in your items, the most mentioned first.",
  );
  expect(entitiesStatus({ state: "ok", any: false, q: undefined })).toBe("Clear has not found any people or places yet.");
  expect(entitiesStatus({ state: "ok", any: false, q: "x" })).toBe("No person or place has that name.");
  const behind = entitiesStatus({ state: "catching_up", any: false, q: undefined });
  expect(behind).toBe("None found yet. Search is still catching up, so the newest items may not be found yet.");
  expect(entitiesStatus({ state: "catching_up", any: true, q: undefined })).toBe(
    "People and places in your items, the most mentioned first. Search is still catching up, so the newest items may not be found yet.",
  );
});
