// Ask: a stand-in for screen 7 (Architecture section 7), replaced whole in Phase 6. Word
// matches first, then quotes from the owner's own items; a summary only on request. Nothing is
// kept between visits: the question lives in this component's state alone.
import { useRef, useState, type FormEvent } from "react";
import { ask, searchWords, summarise, type Got } from "./api/client";
import type { components } from "./api/schema";
import { ASK_FIRST, askLines, type AskOut, type SearchResults, type SummaryOut } from "./ask-state";
import { absoluteDate } from "./dates";
import { rowTitle } from "./items-state";
import { MatchList } from "./Matches";
import { href } from "./routes";
import { useZone } from "./zone";

type S = components["schemas"];

function Quotes({ quotes, now }: { quotes: S["Quote"][]; now: Date }) {
  const zone = useZone();
  return (
    <ul className="quotes">
      {quotes.map((q) => (
        <li key={q.passage_id}>
          <blockquote dir="auto">{q.text}</blockquote>
          <p className="meta">
            {q.derived && <span className="derived">What Clear read from it, not your own words. </span>}
            From{" "}
            <a href={href({ page: "item", id: q.item.id })} dir="auto">
              {rowTitle(q.item)}
            </a>
            , {absoluteDate(q.item.captured_at, now, zone)}
          </p>
        </li>
      ))}
    </ul>
  );
}

export default function Ask({ onSignIn }: { onSignIn: () => void }) {
  const [question, setQuestion] = useState("");
  const [asked, setAsked] = useState<string | null>(null);
  const [out, setOut] = useState<AskOut | null>(null);
  const [found, setFound] = useState<SearchResults | null>(null);
  const [summary, setSummary] = useState<SummaryOut | null>(null);
  const [summarising, setSummarising] = useState(false);
  const [problem, setProblem] = useState("");
  const ticket = useRef(0);
  const now = new Date();

  // Only the newest question's answers are shown.
  const take = <T,>(a: Got<T>, mine: number): T | null => {
    if (mine !== ticket.current) return null;
    if ("signIn" in a) {
      onSignIn();
      return null;
    }
    if ("problem" in a) return null;
    return a.data;
  };

  const send = (e: FormEvent) => {
    e.preventDefault();
    const q = question.trim();
    if (!q) return;
    const mine = ++ticket.current;
    setAsked(q);
    setOut(null);
    setFound(null);
    setSummary(null);
    setProblem("");
    // Words come back at once; the quotes when the worker has chosen them.
    void searchWords(q).then((a) => {
      const data = take(a, mine);
      if (data) setFound(data);
    });
    void ask(q).then((a) => {
      if (mine !== ticket.current) return;
      if ("problem" in a) return setOut({ outcome: "unavailable", reason: a.problem, quotes: [] });
      const data = take(a, mine);
      if (data) setOut(data);
    });
  };

  const requestSummary = async () => {
    if (!asked || !out || summarising) return;
    const mine = ticket.current;
    setSummarising(true);
    const a = await summarise(
      asked,
      out.quotes.map((q) => q.passage_id),
    );
    setSummarising(false);
    if (mine !== ticket.current) return;
    if ("problem" in a) return setProblem(a.problem);
    const data = take(a, mine);
    if (data) setSummary(data);
  };

  const view = asked === null ? null : askLines(out, found, summary);

  return (
    <section aria-labelledby="ask-heading">
      <h1 id="ask-heading" className="visually-hidden">
        Ask
      </h1>
      <p className="status" role="status" aria-live="polite">
        {view ? view.status : ASK_FIRST}
      </p>
      <form onSubmit={send}>
        <label htmlFor="question">Your question</label>
        <textarea
          id="question"
          dir="auto"
          rows={3}
          maxLength={2000}
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
        />
        <button type="submit">Ask</button>
      </form>
      {view?.canSummarise && (
        // Busy, not disabled: its label carries progress and keeps full contrast (review M9).
        <button type="button" onClick={requestSummary} aria-busy={summarising}>
          {summarising ? "Writing a summary…" : "Summarise"}
        </button>
      )}
      {problem && <p role="alert">{problem}</p>}
      {view?.blocks.map((b) => {
        switch (b.kind) {
          case "words":
            return (
              <section key="words" aria-labelledby="words-heading">
                <h2 id="words-heading">Items with these words</h2>
                <MatchList matches={b.matches} now={now} />
              </section>
            );
          case "sentence":
            return <p key="sentence">{b.text}</p>;
          case "summary":
            return (
              <section key="summary" className="summary" aria-labelledby="summary-heading">
                <h2 id="summary-heading">Summary</h2>
                <p className="derived">{b.label}</p>
                <p dir="auto">{b.text}</p>
              </section>
            );
          case "withheld":
            return (
              <p key="withheld" className="derived">
                {b.text}
              </p>
            );
          case "quotes":
            return (
              <section key="quotes" aria-labelledby="quotes-heading">
                <h2 id="quotes-heading">Quotes</h2>
                <Quotes quotes={b.quotes} now={now} />
              </section>
            );
          case "locked":
            return (
              <section key="locked" aria-labelledby="locked-heading">
                <h2 id="locked-heading">Locked items with these words</h2>
                <MatchList matches={b.matches} now={now} />
              </section>
            );
        }
      })}
    </section>
  );
}
