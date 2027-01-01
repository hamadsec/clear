// "My items": a stand-in for screen 4 (Architecture section 7), replaced whole in Phase 6.
// Newest first, 50 at a time; a word search replaces the list while it has words in it.
import { useEffect, useRef, useState, type FormEvent } from "react";
import { listItems, searchWords, type Got } from "./api/client";
import type { components } from "./api/schema";
import { absoluteDate } from "./dates";
import { formWord, hiddenLine, KIND_LABELS, NOTHING_YET, rowTitle, searchStatus } from "./items-state";
import { MatchList } from "./Matches";
import { href, KINDS, type Kind } from "./routes";
import { useZone } from "./zone";

type S = components["schemas"];

type Listing = { items: S["ItemOut"][]; next: string | null; hidden: number | null };

export default function Items({
  kind,
  q,
  onSignIn,
}: {
  kind?: Kind;
  q?: string;
  onSignIn: () => void;
}) {
  const [listing, setListing] = useState<Listing | null>(null);
  const [found, setFound] = useState<S["SearchResults"] | null>(null);
  const [problem, setProblem] = useState("");
  const [loadingMore, setLoadingMore] = useState(false);
  const [words, setWords] = useState(q ?? "");
  const now = new Date();
  const zone = useZone();
  // The latest request wins: an older answer arriving late is dropped.
  const asked = useRef(0);

  useEffect(() => setWords(q ?? ""), [q]);

  const take = <T,>(answer: Got<T>, ticket: number): T | null => {
    if (ticket !== asked.current) return null;
    if ("signIn" in answer) {
      onSignIn();
      return null;
    }
    if ("problem" in answer) {
      setProblem(answer.problem);
      return null;
    }
    setProblem("");
    return answer.data;
  };

  useEffect(() => {
    const ticket = ++asked.current;
    setListing(null);
    setFound(null);
    setProblem("");
    if (q) {
      void searchWords(q, kind).then((a) => {
        const data = take(a, ticket);
        if (data) setFound(data);
      });
    } else {
      void listItems(kind, null).then((a) => {
        const data = take(a, ticket);
        if (data) setListing({ items: data.items, next: data.next_before, hidden: data.hidden ?? null });
      });
    }
  }, [kind, q]);

  const older = async () => {
    if (!listing?.next || loadingMore) return;
    setLoadingMore(true);
    const ticket = asked.current;
    const data = take(await listItems(kind, listing.next), ticket);
    setLoadingMore(false);
    if (data) {
      setListing((l) => l && { items: [...l.items, ...data.items], next: data.next_before, hidden: l.hidden });
    }
  };

  const search = (e: FormEvent) => {
    e.preventDefault();
    location.hash = href({ page: "items", kind, q: words.trim() || undefined });
  };

  let status = "Loading…";
  if (problem) status = problem;
  else if (q && found) {
    const any = found.matches.length + found.locked_matches.length > 0;
    status = searchStatus({ state: found.state, any });
  } else if (!q && listing) {
    status = listing.items.length > 0 ? "Your items, newest first." : NOTHING_YET;
  }
  const hidden = hiddenLine(kind, q ? (found?.hidden ?? null) : (listing?.hidden ?? null));

  return (
    <section aria-labelledby="items-heading">
      <h1 id="items-heading" className="visually-hidden">
        My items
      </h1>
      <p className="status" role="status" aria-live="polite">
        {status}
      </p>
      {hidden && <p className="hidden-line">{hidden}</p>}
      <form role="search" onSubmit={search} className="search">
        <label htmlFor="words">Search your items</label>
        <div className="row">
          <input
            id="words"
            type="search"
            dir="auto"
            value={words}
            onChange={(e) => setWords(e.target.value)}
            maxLength={10_000}
          />
          <button type="submit">Search</button>
        </div>
      </form>
      <nav aria-label="Kinds of item">
      <ul className="filters">
        <li>
          <a href={href({ page: "items", q })} aria-current={kind === undefined ? "true" : undefined}>
            All
          </a>
        </li>
        {KINDS.map((k) => (
          <li key={k}>
            <a href={href({ page: "items", kind: k, q })} aria-current={kind === k ? "true" : undefined}>
              {KIND_LABELS[k]}
            </a>
          </li>
        ))}
        <li>
          <a href={href({ page: "people" })}>People and places</a>
        </li>
      </ul>
      </nav>
      {q && found && (
        <>
          {found.matches.length > 0 && <MatchList matches={found.matches} now={now} />}
          {found.locked_matches.length > 0 && (
            <>
              <h2>Locked items with these words</h2>
              <MatchList matches={found.locked_matches} now={now} />
            </>
          )}
        </>
      )}
      {!q && listing && listing.items.length > 0 && (
        <>
          <ul className="rows">
            {listing.items.map((item) => (
              <li key={item.id}>
                <a className="row-link" href={href({ page: "item", id: item.id })}>
                  <span className="row-title" dir="auto">
                    {rowTitle(item)}
                  </span>
                  {item.preview && (
                    <span className="row-preview" dir="auto">
                      {item.preview}
                    </span>
                  )}
                  <span className="meta">
                    {formWord(item)} · {absoluteDate(item.captured_at, now, zone)}
                    {item.layer === "locked" && <span className="locked-mark"> · Locked</span>}
                  </span>
                </a>
              </li>
            ))}
          </ul>
          {listing.next && (
            <button type="button" onClick={older} disabled={loadingMore}>
              {loadingMore ? "Loading…" : "Show older"}
            </button>
          )}
        </>
      )}
    </section>
  );
}
