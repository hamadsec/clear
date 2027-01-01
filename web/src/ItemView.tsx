// One item: a stand-in for screen 5 (Architecture section 7), replaced whole in Phase 6.
// Release 0.4.3: the title and one meta line; what Clear found, each fact with its words; the
// item tidied (a note formatted, external data plain); and the original exactly, on request.
import { useEffect, useState } from "react";
import { getInterpretation, getItem, itemActions, originalUrl } from "./api/client";
import type { components } from "./api/schema";
import { absoluteDate } from "./dates";
import { cpToUnit, parseReading } from "./format";
import { Content, Formatted, type Mark } from "./Formatted";
import { FactsFound, OriginalExactly } from "./ItemParts";
import { formWord, layerWords, originWords, readingLabel, rowTitle } from "./items-state";
import { href } from "./routes";
import { stateWords } from "./today-state";
import { DateLine } from "./WorkThrough";
import { useZone } from "./zone";

type S = components["schemas"];

/** FR-18.11: the item's actions, each with its state and why; closed ones too. */
function ItemActions({ actions }: { actions: S["ActionOut"][] }) {
  if (actions.length === 0) return <p className="calm">Nothing to do about this item.</p>;
  return (
    <ul className="cards">
      {actions.map((a) => (
        <li key={a.id} className="card">
          <p className="row-title" dir="auto">
            {a.title}
          </p>
          <p className="meta">
            {a.kind_words} · {stateWords(a)}
          </p>
          <p>
            <DateLine action={a} />
          </p>
          <p className="meta" dir="auto">
            Why: {a.why}
          </p>
        </li>
      ))}
    </ul>
  );
}

/** A photo, a voice note or another file, as it was captured. Text has no media part. */
function Media({ item }: { item: S["ItemWithText"] }) {
  if (item.text !== null) return null;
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
  const [acts, setActs] = useState<S["ActionOut"][] | null>(null);
  const [actsProblem, setActsProblem] = useState("");
  const now = new Date();
  const zone = useZone();

  useEffect(() => {
    let live = true;
    setItem(null);
    setRead(null);
    setProblem("");
    setReadProblem("");
    setChosen(null);
    setActs(null);
    setActsProblem("");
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
      void itemActions(id).then((r) => {
        if (!live) return;
        if ("signIn" in r) return onSignIn();
        if ("problem" in r) return setActsProblem(r.problem);
        setActs(r.data.actions);
      });
    });
    return () => {
      live = false;
    };
    // onSignIn is stable enough: a new id is what starts a new read.
  }, [id]);

  // The tapped fact's words, marked in the original or in its reading.
  const fact = read?.facts.find((f) => f.id === chosen) ?? null;

  useEffect(() => {
    if (chosen) document.querySelector(".content mark")?.scrollIntoView({ block: "nearest" });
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
  const readings = read?.readings ?? [];
  const pictures = new Map((item.pictures ?? []).map((p) => [p.name.toLowerCase(), p.item_id]));
  const pictureUrl = (file: string) => {
    const id = pictures.get(file.toLowerCase());
    return id ? originalUrl(id) : null;
  };
  // The chosen fact's words: in UTF-16 units for the formatted view, code points for verbatim.
  const markIn = (source: string, readingId: string | null): Mark =>
    fact && fact.reading_id === readingId
      ? [cpToUnit(source, fact.span_start), cpToUnit(source, fact.span_end)]
      : null;
  return (
    <article aria-labelledby="item-heading" className="item">
      <h1 id="item-heading" dir="auto">
        {rowTitle(item)}
      </h1>
      <p className="meta">
        {formWord(item)} · {absoluteDate(item.captured_at, now, zone)} · {originWords(item.origin)} ·{" "}
        {layerWords(item.layer)}
      </p>
      <section aria-labelledby="found-heading" className="found">
        <h2 id="found-heading">What Clear found</h2>
        {locked && <p className="calm">Clear never reads a locked item, so there is nothing to note here.</p>}
        {!locked && readProblem && <p>{readProblem}</p>}
        {!locked && !read && !readProblem && <p className="calm">Loading…</p>}
        {!locked && read && (
          <FactsFound
            facts={read.facts}
            text={item.text}
            readings={read.readings}
            chosen={chosen}
            onChoose={setChosen}
          />
        )}
      </section>
      {!locked && (
        <section aria-labelledby="todo-heading" className="found">
          <h2 id="todo-heading">What to do about it</h2>
          {actsProblem && <p>{actsProblem}</p>}
          {!acts && !actsProblem && <p className="calm">Loading…</p>}
          {acts && <ItemActions actions={acts} />}
          {acts && acts.some((a) => a.state !== "closed" && a.state !== "left") && (
            <p>
              <a className="line-link" href={href({ page: "work" })}>
                Go through them one at a time
              </a>
            </p>
          )}
        </section>
      )}
      <section aria-label="The item" className="content">
        <Media item={item} />
        {item.text !== null && (
          <Content
            text={item.text}
            mediaType={item.media_type}
            mark={markIn(item.text, null)}
            pictureUrl={pictureUrl}
          />
        )}
        {readings.map((r) => (
          <div key={r.id} className="reading">
            <p className="derived">{readingLabel(r.kind, r.model)}</p>
            <Formatted blocks={parseReading(r.text, r.kind)} mark={markIn(r.text, r.id)} />
          </div>
        ))}
      </section>
      {(item.text !== null || readings.length > 0) && (
        <OriginalExactly
          text={item.text}
          readings={readings.map((r) => ({ id: r.id, text: r.text, label: readingLabel(r.kind, r.model) }))}
          mark={fact ? { readingId: fact.reading_id, span: [fact.span_start, fact.span_end] } : null}
        >
          <p className="meta">Recorded by Clear {absoluteDate(item.recorded_at, now, zone)}.</p>
        </OriginalExactly>
      )}
    </article>
  );
}
