// The Ask page's order of things (FR-6.1, FR-6.2, FR-6.7). Every text here is made up.
import { expect, test } from "vitest";
import type { components } from "./api/schema";
import { askLines, LOOKING, SUMMARY_LABEL } from "./ask-state";

type S = components["schemas"];

const ITEM: S["ItemOut"] = {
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
  title: "Made-up note",
};

const MATCH: S["SearchMatch"] = {
  item: ITEM,
  source: "original",
  reading_kind: null,
  derived: false,
  excerpt: "made-up water meter",
  highlights: [[8, 13]],
};
const LOCKED: S["SearchMatch"] = { ...MATCH, item: { ...ITEM, id: "locked-1", layer: "locked" } };
const SEARCH: S["SearchResults"] = { matches: [MATCH], locked_matches: [LOCKED], state: "ok", hidden: 0 };
const QUOTE: S["Quote"] = {
  item: ITEM,
  passage_id: 7,
  text: "made-up water meter reading",
  source: "original",
  reading_kind: null,
  derived: false,
  start: 0,
  end: 27,
};
const ANSWERED: S["AskOut"] = { outcome: "answered", reason: null, quotes: [QUOTE] };
const NOTHING: S["AskOut"] = { outcome: "nothing", reason: "Clear holds nothing that answers this.", quotes: [] };

const kinds = (v: ReturnType<typeof askLines>) => v.blocks.map((b) => b.kind);

test("askLines: word matches first, then quotes; nothing-held sentence only after the ask returns", () => {
  // Sent: nothing back yet.
  let v = askLines(null, null);
  expect(v.status).toBe(LOOKING);
  expect(v.blocks).toEqual([]);
  // Word matches come back first, and show at once.
  v = askLines(null, SEARCH);
  expect(v.status).toBe(LOOKING);
  expect(kinds(v)).toEqual(["words", "locked"]);
  expect(v.canSummarise).toBe(false);
  // The ask answers: quotes after the words, locked matches last.
  v = askLines(ANSWERED, SEARCH);
  expect(kinds(v)).toEqual(["words", "quotes", "locked"]);
  expect(v.canSummarise).toBe(true);
  // Holding nothing is said only once the ask has returned, and plainly.
  v = askLines(NOTHING, { ...SEARCH, matches: [], locked_matches: [] });
  expect(v.status).toBe("Clear holds nothing that answers this.");
  expect(v.blocks).toEqual([]);
  expect(v.canSummarise).toBe(false);
  // Unavailable: the plain reason, with word matches still shown.
  v = askLines({ outcome: "unavailable", reason: "Ask is paused: the monthly limit is reached", quotes: [] }, SEARCH);
  expect(v.status).toBe("Ask is paused: the monthly limit is reached");
  expect(kinds(v)).toEqual(["words", "locked"]);
  // A missing reason still gets a sentence.
  expect(askLines({ outcome: "catching_up", reason: null, quotes: [] }, null).status).toMatch(/catching up/);
  expect(askLines({ outcome: "unavailable", reason: null, quotes: [] }, null).status).not.toBe("");
});

test("askLines: summary above quotes, labelled AI; withheld reason shown instead", () => {
  let v = askLines(ANSWERED, SEARCH, { text: "Made-up short answer.", withheld_reason: null, written_by: "AI" });
  expect(kinds(v)).toEqual(["words", "summary", "quotes", "locked"]);
  expect(v.blocks[1]).toEqual({ kind: "summary", text: "Made-up short answer.", label: SUMMARY_LABEL });
  expect(SUMMARY_LABEL).toBe("Written by AI from the quotes below. Check them.");
  expect(v.canSummarise).toBe(false); // asked once already
  v = askLines(ANSWERED, SEARCH, {
    text: null,
    withheld_reason: "The summary was withheld because it contained something the quotes do not support.",
    written_by: "AI",
  });
  expect(kinds(v)).toEqual(["words", "withheld", "quotes", "locked"]);
  expect(v.blocks[1]).toEqual({
    kind: "withheld",
    text: "The summary was withheld because it contained something the quotes do not support.",
  });
  // An answer with a note keeps it, above the quotes.
  v = askLines({ ...ANSWERED, reason: "Made-up note about this answer." }, null);
  expect(v.blocks).toEqual([
    { kind: "sentence", text: "Made-up note about this answer." },
    { kind: "quotes", quotes: [QUOTE] },
  ]);
  // A summary is never offered without quotes.
  expect(askLines({ outcome: "answered", reason: null, quotes: [] }, null).canSummarise).toBe(false);
});
