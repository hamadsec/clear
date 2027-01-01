// Parts of the item page (release 0.4.3), kept out of ItemView so they can be rendered in tests.
import { useState, type ReactNode } from "react";
import type { components } from "./api/schema";
import { factQuote, groupFacts } from "./format";
import { confidenceLabel } from "./items-state";
import { Marked } from "./Matches";
import { href } from "./routes";

type S = components["schemas"];

export const NOTHING_TO_NOTE = "Nothing to note here.";

/** "What Clear found": the facts grouped by kind, each with the words it was found in. Tapping
 * or focusing one marks those words in the text below. */
export function FactsFound({
  facts,
  text,
  readings,
  chosen,
  onChoose,
}: {
  facts: readonly S["FactView"][];
  text: string | null;
  readings: readonly { id: string; text: string }[];
  chosen: string | null;
  onChoose: (id: string) => void;
}) {
  const groups = groupFacts(facts);
  if (groups.length === 0) return <p className="calm">{NOTHING_TO_NOTE}</p>;
  return (
    <>
      {groups.map((g) => (
        <div key={g.type} className="fact-group">
          <h3>{g.label}</h3>
          <ul className="facts">
            {g.facts.map((f) => {
              const sure = confidenceLabel(f.confidence);
              const quote = factQuote(f, text, readings);
              return (
                <li key={f.id}>
                  <button
                    type="button"
                    className={`fact ${sure}`}
                    aria-pressed={chosen === f.id}
                    onClick={() => onChoose(f.id)}
                    onFocus={() => onChoose(f.id)}
                  >
                    <span className="fact-value" dir="auto">
                      {f.value}
                    </span>
                    {sure === "unsure" && <span className="fact-sure"> (unsure)</span>}
                    {quote !== null && quote.trim() !== f.value.trim() && (
                      <span className="fact-quote" dir="auto">
                        “{quote}”
                      </span>
                    )}
                  </button>
                  {f.entity_id != null && (f.type === "person" || f.type === "place") && (
                    <a className="fact-link" href={href({ page: "person", id: f.entity_id })}>
                      All items with this {f.type}
                    </a>
                  )}
                </li>
              );
            })}
          </ul>
        </div>
      ))}
      <p className="hint">Tap one to see its words marked below.</p>
    </>
  );
}

/** A span to mark in the verbatim text: in the item's text (readingId null) or in a reading.
 * In code points, as the engine counts. */
export type VerbatimMark = { readingId: string | null; span: [number, number] } | null;

/** "Show original exactly": the text exactly as stored, byte for byte, as before 0.4.3. */
export function OriginalExactly({
  text,
  readings,
  mark,
  startOpen = false,
  children,
}: {
  text: string | null;
  readings: readonly { id: string; text: string; label: string }[];
  mark: VerbatimMark;
  startOpen?: boolean;
  children?: ReactNode;
}) {
  const [open, setOpen] = useState(startOpen);
  return (
    <section className="exactly" aria-label="The original exactly">
      <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
        {open ? "Hide the original" : "Show original exactly"}
      </button>
      {open && (
        <>
          {text !== null && (
            <pre className="verbatim" dir="auto">
              <Marked text={text} spans={mark && mark.readingId === null ? [mark.span] : []} />
            </pre>
          )}
          {readings.map((r) => (
            <div key={r.id} className="reading">
              <p className="derived">{r.label}</p>
              <pre className="verbatim" dir="auto">
                <Marked text={r.text} spans={mark && mark.readingId === r.id ? [mark.span] : []} />
              </pre>
            </div>
          ))}
          {children}
        </>
      )}
    </section>
  );
}
