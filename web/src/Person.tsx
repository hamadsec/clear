// One person or place found by Clear, and its items in the order they happened, with their
// dates (Phase 4 Task 5, FR-4.4). A stand-in, replaced whole in Phase 6.
import { useEffect, useState } from "react";
import { getEntity } from "./api/client";
import type { components } from "./api/schema";
import { absoluteDate } from "./dates";
import { FOUND_BY_CLEAR, formWord, mentionsLine, rowTitle } from "./items-state";
import { href } from "./routes";
import { useZone } from "./zone";

type S = components["schemas"];

export default function Person({ id, onSignIn }: { id: number; onSignIn: () => void }) {
  const [view, setView] = useState<S["EntityView"] | null>(null);
  const [problem, setProblem] = useState("");
  const now = new Date();
  const zone = useZone();

  useEffect(() => {
    let live = true;
    setView(null);
    setProblem("");
    void getEntity(id).then((a) => {
      if (!live) return;
      if ("signIn" in a) return onSignIn();
      if ("problem" in a) return setProblem(a.problem);
      setView(a.data);
    });
    return () => {
      live = false;
    };
  }, [id]);

  if (problem || !view) {
    return (
      <section aria-labelledby="person-heading">
        <h1 id="person-heading">{problem ? "Not here" : "Loading…"}</h1>
        {problem && (
          <p className="status" role="status">
            {problem}{" "}
            <a className="fact-link" href={href({ page: "people" })}>
              All people and places
            </a>
          </p>
        )}
      </section>
    );
  }
  const { entity, history } = view;
  return (
    <section aria-labelledby="person-heading">
      <h1 id="person-heading" dir="auto">
        {entity.name}
      </h1>
      <p className="meta">{mentionsLine(entity)}</p>
      <p className="derived">{FOUND_BY_CLEAR}</p>
      <ol className="rows">
        {history.map((m) => (
          <li key={m.item.id}>
            <a className="row-link" href={href({ page: "item", id: m.item.id })}>
              <span className="row-title" dir="auto">
                {rowTitle(m.item)}
              </span>
              <span className="meta">
                {absoluteDate(m.happened_at, now, zone)} · {formWord(m.item)}
              </span>
            </a>
          </li>
        ))}
      </ol>
      <p>
        <a className="fact-link" href={href({ page: "people" })}>
          All people and places
        </a>
      </p>
    </section>
  );
}
