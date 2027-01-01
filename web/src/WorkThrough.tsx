// The work-through: a stand-in for screen 3 (Architecture section 7), replaced whole in Phase 6.
// One action at a time (FR-7.8, FR-20.9) with its quote, why, and at most four buttons from
// decisionsFor. Also the card Today, the Calendar and an item show for one action.
import { useEffect, useState, type FormEvent } from "react";
import { decide, nextAction } from "./api/client";
import type { components } from "./api/schema";
import { rowTitle } from "./items-state";
import { href } from "./routes";
import {
  dateLine,
  dayWords,
  decisionsFor,
  isLaterDay,
  KIND_CHOICES,
  quoteLabel,
  tomorrowIn,
  type ActionKind,
  type Op,
} from "./today-state";
import { useZone } from "./zone";

type S = components["schemas"];
type ActionOut = S["ActionOut"];

/** The date line; a late one is said with the word "Late", never by colour alone (FR-20.33). */
export function DateLine({ action }: { action: ActionOut }) {
  const line = dateLine(action);
  if (line === null) return null;
  return action.late ? <strong className="late">{line}</strong> : <span>{line}</span>;
}

/** One action as a card: its title, its kind in words, its date, and whose step it is. */
export function ActionCard({ action }: { action: ActionOut }) {
  return (
    <div className="card">
      <a className="row-link" href={href({ page: "item", id: action.item.id })}>
        <span className="row-title" dir="auto">
          {action.title}
        </span>
        <span className="meta">
          {action.kind_words}
          {action.title_proposed && " · Proposed by Clear"}
        </span>
        <DateLine action={action} />
      </a>
    </div>
  );
}

type Panel = "replace" | "defer" | "drop" | "reject" | "kind" | null;

/** The ops that need words or a day first; the others are decided on the tap. */
const ASKS: Partial<Record<Op, Panel>> = {
  replace: "replace",
  defer: "defer",
  drop: "drop",
  reject: "reject",
  kind: "kind",
};

export default function WorkThrough({ after, onSignIn }: { after?: string; onSignIn: () => void }) {
  const [action, setAction] = useState<ActionOut | null | undefined>(undefined);
  const [problem, setProblem] = useState("");
  const [panel, setPanel] = useState<Panel>(null);
  const [busy, setBusy] = useState(false);
  const [again, setAgain] = useState(0);
  const zone = useZone();
  // The panels' fields.
  const [step, setStep] = useState("");
  const [when, setWhen] = useState("");
  const [until, setUntil] = useState("");
  const [reason, setReason] = useState("");
  const [kind, setKind] = useState<ActionKind>("must_do");

  useEffect(() => {
    let live = true;
    setAction(undefined);
    setProblem("");
    setPanel(null);
    void nextAction(after).then((a) => {
      if (!live) return;
      if ("signIn" in a) return onSignIn();
      if ("problem" in a) return setProblem(a.problem);
      setAction(a.data);
    });
    return () => {
      live = false;
    };
  }, [after, again]);

  const open = (p: Panel, a: ActionOut) => {
    setProblem("");
    setStep(a.next_action ?? a.title);
    setWhen(a.trigger ?? "");
    setUntil("");
    setReason("");
    setKind(a.kind);
    setPanel(p);
  };

  const send = async (a: ActionOut, body: Omit<S["DecisionIn"], "version">) => {
    setBusy(true);
    const got = await decide(a.id, { ...body, version: a.version });
    setBusy(false);
    if ("signIn" in got) return onSignIn();
    if ("problem" in got) return setProblem(got.problem);
    // On to the next one; the same address again reads the list again.
    const next = href({ page: "work", after: a.id });
    if (location.hash === next) setAgain((n) => n + 1);
    else location.hash = next;
  };

  const tap = (a: ActionOut, op: Op) => {
    const p = ASKS[op];
    if (p) open(p, a);
    else void send(a, { op });
  };

  const confirm = (e: FormEvent) => {
    e.preventDefault();
    if (!action) return;
    if (panel === "replace") {
      if (!step.trim()) return setProblem("Write the next step first.");
      void send(action, { op: "replace", next_action: step.trim(), trigger: when.trim() || null });
    } else if (panel === "defer") {
      if (!isLaterDay(until, new Date(), zone)) return setProblem("Pick a day after today.");
      void send(action, { op: "defer", until });
    } else if (panel === "drop") {
      if (!reason.trim()) return setProblem("Write why you are dropping it. Nothing is deleted.");
      void send(action, { op: "drop", reason: reason.trim() });
    } else if (panel === "reject") {
      void send(action, { op: "reject", reason: reason.trim() || null });
    } else if (panel === "kind") {
      void send(action, { op: "kind", kind });
    }
  };

  let status = "Loading…";
  if (action === null) status = "Nothing else to go through.";
  else if (action) status = "One at a time. Decide this one, or skip it for now.";

  return (
    <section aria-labelledby="work-heading">
      <h1 id="work-heading">One at a time</h1>
      <p className="status" role="status" aria-live="polite">
        {status}
      </p>
      {problem && (
        <p className="refused" role="alert">
          {problem}
        </p>
      )}
      {action === null && (
        <p>
          <a className="line-link" href={href({ page: "today" })}>
            Back to Today
          </a>
        </p>
      )}
      {action && (
        <article className="action" aria-labelledby="action-title">
          <p className="meta">
            {action.kind_words}
            {action.title_proposed && " · Proposed by Clear"}
          </p>
          <h2 id="action-title" dir="auto">
            {action.title}
          </h2>
          <p>
            <DateLine action={action} />
          </p>
          {action.quote && (
            <figure className="from">
              <blockquote dir="auto">{action.quote}</blockquote>
              <figcaption className={action.derived ? "derived" : "meta"}>{quoteLabel(action)}</figcaption>
            </figure>
          )}
          <dl className="about">
            {action.trigger && (
              <>
                <dt>When</dt>
                <dd dir="auto">{action.trigger}</dd>
              </>
            )}
            {action.trigger_on && (
              <>
                <dt>Start</dt>
                <dd>{dayWords(action.trigger_on)}</dd>
              </>
            )}
            {action.consequence && (
              <>
                <dt>If it is not done</dt>
                <dd dir="auto">{action.consequence}</dd>
              </>
            )}
            {action.other_party && (
              <>
                <dt>Waiting on</dt>
                <dd dir="auto">{action.other_party}</dd>
              </>
            )}
            {action.options.length > 0 && (
              <>
                <dt>Options</dt>
                <dd dir="auto">{action.options.join("; ")}</dd>
              </>
            )}
            <dt>Why</dt>
            <dd dir="auto">{action.why}</dd>
          </dl>
          <p>
            <a className="line-link" href={href({ page: "item", id: action.item.id })}>
              Open the item: <span dir="auto">{rowTitle(action.item)}</span>
            </a>
          </p>
          {panel === null && (
            <div className="decisions">
              {decisionsFor(action).map((d) => (
                <button key={d.op} type="button" onClick={() => tap(action, d.op)} disabled={busy}>
                  {d.label}
                </button>
              ))}
            </div>
          )}
          {panel !== null && (
            <form onSubmit={confirm} className="panel" noValidate>
              {panel === "replace" && (
                <>
                  <label htmlFor="step">The next step, in your words</label>
                  <input id="step" dir="auto" value={step} onChange={(e) => setStep(e.target.value)} maxLength={500} />
                  <label htmlFor="when">When to do it (you may leave this empty)</label>
                  <input id="when" dir="auto" value={when} onChange={(e) => setWhen(e.target.value)} maxLength={500} />
                </>
              )}
              {panel === "defer" && (
                <>
                  <label htmlFor="until">Bring it back on</label>
                  <input
                    id="until"
                    type="date"
                    min={tomorrowIn(new Date(), zone)}
                    value={until}
                    onChange={(e) => setUntil(e.target.value)}
                  />
                </>
              )}
              {(panel === "drop" || panel === "reject") && (
                <>
                  <label htmlFor="reason">
                    {panel === "drop" ? "Why are you dropping it?" : "Why is it not for you? (you may leave this empty)"}
                  </label>
                  <textarea id="reason" dir="auto" value={reason} onChange={(e) => setReason(e.target.value)} maxLength={1000} />
                </>
              )}
              {panel === "kind" && (
                <>
                  <label htmlFor="kind">Kind</label>
                  <select id="kind" value={kind} onChange={(e) => setKind(e.target.value as ActionKind)}>
                    {KIND_CHOICES.map((k) => (
                      <option key={k.kind} value={k.kind}>
                        {k.words}
                      </option>
                    ))}
                  </select>
                </>
              )}
              <div className="row">
                <button type="submit" disabled={busy}>
                  {PANEL_WORDS[panel]}
                </button>
                <button type="button" onClick={() => setPanel(null)} disabled={busy}>
                  Cancel
                </button>
              </div>
            </form>
          )}
          <p>
            <a className="line-link" href={href({ page: "work", after: action.id })}>
              Skip for now
            </a>
          </p>
        </article>
      )}
    </section>
  );
}

const PANEL_WORDS: Record<Exclude<Panel, null>, string> = {
  replace: "Save the change",
  defer: "Bring it back then",
  drop: "Drop it",
  reject: "Not for me",
  kind: "Save the kind",
};
