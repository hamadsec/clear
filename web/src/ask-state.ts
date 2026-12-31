// What the Ask page shows, and in which order (FR-6.1, FR-6.2, FR-6.7). A stand-in for screen 7
// (Architecture section 7), replaced whole in Phase 6. Nothing here is kept between visits.
import type { components } from "./api/schema";

type S = components["schemas"];
export type AskOut = S["AskOut"];
export type SearchResults = S["SearchResults"];
export type SummaryOut = S["SummaryOut"];

export const LOOKING = "Looking through your items…";
export const ANSWERED = "Quotes from your items that may answer this.";
export const SUMMARY_LABEL = "Written by AI from the quotes below. Check them.";
export const ASK_FIRST = "Ask a question. Clear answers with quotes from your own items.";

const FALLBACK: Record<AskOut["outcome"], string> = {
  answered: ANSWERED,
  nothing: "Clear holds nothing that answers this.",
  catching_up: "Search is still catching up; try again in a few minutes.",
  unavailable: "Ask is unavailable right now; word search still works.",
};

export type AskBlock =
  | { kind: "words"; matches: S["SearchMatch"][] }
  | { kind: "sentence"; text: string }
  | { kind: "summary"; text: string; label: string }
  | { kind: "withheld"; text: string }
  | { kind: "quotes"; quotes: S["Quote"][] }
  | { kind: "locked"; matches: S["SearchMatch"][] };

/** `status`: the one line at the top. `blocks`: the rest, in order. */
export type AskView = { status: string; blocks: AskBlock[]; canSummarise: boolean };

/**
 * Word matches first (they come back at once), then the summary if asked for, the quotes, and
 * locked matches in their own group last. That Clear holds nothing is said only once the ask
 * has returned.
 */
export function askLines(
  out: AskOut | null,
  search: SearchResults | null,
  summary: SummaryOut | null = null,
): AskView {
  const blocks: AskBlock[] = [];
  if (search && search.matches.length > 0) blocks.push({ kind: "words", matches: search.matches });
  let status = LOOKING;
  let canSummarise = false;
  if (out) {
    if (out.outcome === "answered" && out.quotes.length > 0) {
      status = ANSWERED;
      if (out.reason) blocks.push({ kind: "sentence", text: out.reason });
      if (summary) {
        if (summary.text) blocks.push({ kind: "summary", text: summary.text, label: SUMMARY_LABEL });
        else blocks.push({ kind: "withheld", text: summary.withheld_reason ?? "No summary was written." });
      }
      blocks.push({ kind: "quotes", quotes: out.quotes });
      canSummarise = summary === null;
    } else {
      // An answer without quotes says nothing is held; any other outcome gives its reason.
      const outcome = out.outcome === "answered" ? "nothing" : out.outcome;
      status = out.reason || FALLBACK[outcome];
    }
  }
  if (search && search.locked_matches.length > 0) {
    blocks.push({ kind: "locked", matches: search.locked_matches });
  }
  return { status, blocks, canSummarise };
}
