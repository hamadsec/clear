// "People and places": the names Clear found in the owner's items (Phase 4 Task 5, FR-4.1),
// part of My items. A stand-in, replaced whole in Phase 6. Found by Clear, never the owner's
// own grouping, and said so on the page.
import { useEffect, useRef, useState, type FormEvent } from "react";
import { listEntities, type Got } from "./api/client";
import type { components } from "./api/schema";
import { ENTITY_KIND_LABELS, entitiesStatus, entityLine, FOUND_BY_CLEAR } from "./items-state";
import { ENTITY_KINDS, href, type EntityKind } from "./routes";

type S = components["schemas"];

export default function People({
  kind,
  q,
  onSignIn,
}: {
  kind?: EntityKind;
  q?: string;
  onSignIn: () => void;
}) {
  const [list, setList] = useState<S["EntityList"] | null>(null);
  const [problem, setProblem] = useState("");
  const [words, setWords] = useState(q ?? "");
  // The latest request wins: an older answer arriving late is dropped.
  const asked = useRef(0);

  useEffect(() => setWords(q ?? ""), [q]);

  useEffect(() => {
    const ticket = ++asked.current;
    setList(null);
    setProblem("");
    void listEntities(kind, q).then((a: Got<S["EntityList"]>) => {
      if (ticket !== asked.current) return;
      if ("signIn" in a) return onSignIn();
      if ("problem" in a) return setProblem(a.problem);
      setList(a.data);
    });
  }, [kind, q]);

  const find = (e: FormEvent) => {
    e.preventDefault();
    location.hash = href({ page: "people", kind, q: words.trim() || undefined });
  };

  let status = "Loading…";
  if (problem) status = problem;
  else if (list) status = entitiesStatus({ state: list.state, any: list.entities.length > 0, q });

  return (
    <section aria-labelledby="people-heading">
      <h1 id="people-heading">People and places</h1>
      <p className="status" role="status" aria-live="polite">
        {status}
      </p>
      <p className="derived">{FOUND_BY_CLEAR}</p>
      <form role="search" onSubmit={find} className="search">
        <label htmlFor="name-words">Find a name</label>
        <div className="row">
          <input
            id="name-words"
            type="search"
            dir="auto"
            value={words}
            onChange={(e) => setWords(e.target.value)}
            maxLength={200}
          />
          <button type="submit">Find</button>
        </div>
      </form>
      <nav aria-label="People or places">
        <ul className="filters">
          <li>
            <a href={href({ page: "items" })}>All items</a>
          </li>
          <li>
            <a href={href({ page: "people", q })} aria-current={kind === undefined ? "true" : undefined}>
              People and places
            </a>
          </li>
          {ENTITY_KINDS.map((k) => (
            <li key={k}>
              <a href={href({ page: "people", kind: k, q })} aria-current={kind === k ? "true" : undefined}>
                {ENTITY_KIND_LABELS[k]}
              </a>
            </li>
          ))}
        </ul>
      </nav>
      {list && list.entities.length > 0 && (
        <ul className="rows">
          {list.entities.map((e) => (
            <li key={e.id}>
              <a className="row-link" href={href({ page: "person", id: e.id })}>
                <span className="row-title" dir="auto">
                  {e.name}
                </span>
                <span className="meta">{entityLine(e)}</span>
              </a>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
