// The route to help (FR-16.8). Shown before anything else; the exact words, nothing more.
import {
  HELP_BODY,
  HELP_CONTINUE,
  HELP_FALLBACK,
  HELP_HEADING,
  telHref,
  type Help,
} from "./capture-state";

export default function HelpRoute({ help, onContinue }: { help: Help; onContinue: () => void }) {
  return (
    <section className="help" aria-labelledby="help-heading">
      <h1 id="help-heading">{HELP_HEADING}</h1>
      <p>{HELP_BODY}</p>
      {help.contacts.length === 0 ? (
        <p>{HELP_FALLBACK}</p>
      ) : (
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
      <button type="button" className="primary" onClick={onContinue} autoFocus>
        {HELP_CONTINUE}
      </button>
    </section>
  );
}
