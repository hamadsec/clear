// One item: a stand-in for screen 5 (Architecture section 7), replaced whole in Phase 6.
// The original first, verbatim; then what Clear read and picked out, each named as Clear's.
import { useEffect, useState } from "react";
import { getInterpretation, getItem, originalUrl } from "./api/client";
import type { components } from "./api/schema";
import { absoluteDate } from "./dates";
import {
  confidenceLabel,
  factLabel,
  formWord,
  layerWords,
  originWords,
  readingLabel,
  rowTitle,
} from "./items-state";
import { Marked } from "./Matches";

type S = components["schemas"];

const LOCKED = "Locked: never sent to AI";

function Original({ item, span }: { item: S["ItemWithText"]; span: [number, number] | null }) {
  if (item.text !== null) {
    // Text, HTML and CSV alike: shown as plain text, never rendered.
    return (
      <pre className="verbatim" dir="auto">
        <Marked text={item.text} spans={span ? [span] : []} />
      </pre>
    );
  }
  const src = originalUrl(item.id);
  if (item.form === "image") return <img className="photo" src={src} alt="The photo as it was captured" />;
  if (item.form === "audio") {
    return (
      <audio controls preload="metadata" src={src}>
        <a href={src}>Open the voice note</a>
      </audio>
    );
  }
  return (
    <a className="button" href={src}>
      Open the file
    </a>
  );
}

export default function ItemView({ id, onSignIn }: { id: string; onSignIn: () => void }) {
  const [item, setItem] = useState<S["ItemWithText"] | null>(null);
  const [read, setRead] = useState<S["Interpretation"] | null>(null);
  const [problem, setProblem] = useState("");
  const [readProblem, setReadProblem] = useState("");
  const [chosen, setChosen] = useState<string | null>(null);
  const now = new Date();

  useEffect(() => {
    let live = true;
    setItem(null);
    setRead(null);
    setProblem("");
    setReadProblem("");
    setChosen(null);
    void getItem(id).then((a) => {
      if (!live) return;
      if ("signIn" in a) return onSignIn();
      if ("problem" in a) return setProblem(a.problem);
      setItem(a.data);
      if (a.data.layer === "locked") return; // never read by AI: nothing to fetch
      void getInterpretation(id).then((r) => {
        if (!live) return;
        if ("signIn" in r) return onSignIn();
        if ("problem" in r) return setReadProblem(r.problem);
        setRead(r.data);
      });
    });
    return () => {
      live = false;
    };
    // onSignIn is stable enough: a new id is what starts a new read.
  }, [id]);

  // The tapped fact's words, marked in the original or in its reading.
  const fact = read?.facts.find((f) => f.id === chosen) ?? null;
  const span: [number, number] | null = fact ? [fact.span_start, fact.span_end] : null;

  useEffect(() => {
    if (chosen) document.querySelector(".verbatim mark, .reading mark")?.scrollIntoView({ block: "nearest" });
  }, [chosen]);

  if (problem) {
    return (
      <p className="status" role="status">
        {problem}
      </p>
    );
  }
  if (!item) {
    return (
      <p className="status" role="status">
        Loading…
      </p>
    );
  }
  const locked = item.layer === "locked";
  return (
    <article aria-labelledby="item-heading">
      <p className="status" role="status">
        {locked
          ? `${LOCKED}. Captured ${absoluteDate(item.captured_at, now)}.`
          : `${formWord(item)} captured ${absoluteDate(item.captured_at, now)}.`}
      </p>
      <h1 id="item-heading" dir="auto">
        {rowTitle(item)}
      </h1>
      <section aria-label="The original">
        <Original item={item} span={fact && fact.reading_id === null ? span : null} />
      </section>
      {!locked && (
        <>
          <section aria-labelledby="read-heading">
            <h2 id="read-heading">What Clear read</h2>
            {readProblem && <p>{readProblem}</p>}
            {read && read.readings.length === 0 && <p>Nothing was read from this item.</p>}
            {read?.readings.map((r) => (
              <div key={r.id} className="reading">
                <p className="derived">{readingLabel(r.kind, r.model)}</p>
                <pre className="verbatim" dir="auto">
                  <Marked text={r.text} spans={fact && fact.reading_id === r.id && span ? [span] : []} />
                </pre>
              </div>
            ))}
          </section>
          <section aria-labelledby="facts-heading">
            <h2 id="facts-heading">What Clear picked out</h2>
            {read && read.facts.length === 0 && <p>Nothing was picked out of this item.</p>}
            {read && read.facts.length > 0 && (
              <ul className="facts">
                {read.facts.map((f) => {
                  const sure = confidenceLabel(f.confidence);
                  return (
                    <li key={f.id}>
                      <button
                        type="button"
                        className={`fact ${sure}`}
                        aria-pressed={chosen === f.id}
                        onClick={() => setChosen(chosen === f.id ? null : f.id)}
                      >
                        <span>{factLabel(f.type)}: </span>
                        <span dir="auto">{f.value}</span>
                        <span> ({sure})</span>
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
            {read && read.facts.length > 0 && <p className="hint">Tap one to see its words marked above.</p>}
          </section>
        </>
      )}
      <dl className="about">
        <dt>Where it came from</dt>
        <dd dir="auto">{originWords(item.origin)}</dd>
        {!locked && (
          <>
            <dt>Who wrote it</dt>
            <dd>{layerWords(item.layer)}</dd>
          </>
        )}
        <dt>Captured</dt>
        <dd>{absoluteDate(item.captured_at, now)}</dd>
        <dt>Recorded by Clear</dt>
        <dd>{absoluteDate(item.recorded_at, now)}</dd>
      </dl>
    </article>
  );
}
