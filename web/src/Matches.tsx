// Word matches, shared by My items and Ask: an excerpt with the words found marked.
import type { components } from "./api/schema";
import { absoluteDate } from "./dates";
import { formWord, marked, rowTitle } from "./items-state";
import { href } from "./routes";
import { useZone } from "./zone";

type Match = components["schemas"]["SearchMatch"];

export function Marked({ text, spans }: { text: string; spans: readonly (readonly [number, number])[] }) {
  return (
    <>
      {marked(text, spans).map((p, i) => (p.mark ? <mark key={i}>{p.text}</mark> : <span key={i}>{p.text}</span>))}
    </>
  );
}

const SOURCE: Record<Match["source"], string | null> = {
  original: null,
  reading: "Found in what Clear read from it",
  fact: "Found in what Clear picked out",
};

export function MatchList({ matches, now }: { matches: Match[]; now: Date }) {
  const zone = useZone();
  return (
    <ul className="rows">
      {matches.map((m, i) => (
        <li key={`${m.item.id} ${i}`}>
          <a className="row-link" href={href({ page: "item", id: m.item.id })}>
            <span className="row-title" dir="auto">
              {rowTitle(m.item)}
            </span>
            <span className="excerpt" dir="auto">
              <Marked text={m.excerpt} spans={m.highlights} />
            </span>
            <span className="meta">
              {formWord(m.item)} · {absoluteDate(m.item.captured_at, now, zone)}
              {m.item.layer === "locked" && <span className="locked-mark"> · Locked</span>}
              {SOURCE[m.source] && <span className="derived"> · {SOURCE[m.source]}</span>}
            </span>
          </a>
        </li>
      ))}
    </ul>
  );
}
