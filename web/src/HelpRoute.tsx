// The route to help (FR-16.8). Shown before anything else; the exact words, nothing more.
import { useEffect, useRef } from "react";
import {
  HELP_BODY,
  HELP_CONTINUE,
  HELP_FALLBACK,
  HELP_HEADING,
  showsFallback,
  telHref,
  type Help,
} from "./capture-state";

export default function HelpRoute({ help, onContinue }: { help: Help; onContinue: () => void }) {
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), []);
  return (
    <section className="help" aria-labelledby="help-heading">
      {/* Focus on the heading, not Continue: a stray Enter must not dismiss it unread. */}
      <h1 id="help-heading" tabIndex={-1} ref={heading}>
        {HELP_HEADING}
      </h1>
      <p>{HELP_BODY}</p>
      {help.contacts.length > 0 && (
        <ul className="contacts">
          {help.contacts.map((c) => (
            <li key={`${c.label} ${c.number}`}>
              <a className="call" href={telHref(c.number)}>
                {c.label} <span dir="ltr">{c.number}</span>
              </a>
            </li>
          ))}
        </ul>
      )}
      {showsFallback(help) && <p>{HELP_FALLBACK}</p>}
      <button type="button" className="primary" onClick={onContinue}>
        {HELP_CONTINUE}
      </button>
    </section>
  );
}
