// The Calendar: a stand-in, replaced whole in Phase 6. A Monday-to-Sunday month; days with
// something to do highlighted, never counted; a late day says "Late"; today ringed. Tapping a
// day lists its actions below. Undated actions are named as a place, not counted (FR-20.12).
import { useEffect, useState } from "react";
import { getCalendar } from "./api/client";
import type { components } from "./api/schema";
import { monthBounds, monthGrid, monthOf, monthWords, shiftMonth } from "./calendar-state";
import { href } from "./routes";
import { dayWords, todayIn } from "./today-state";
import { ActionCard } from "./WorkThrough";
import { useZone } from "./zone";

type S = components["schemas"];

const WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

export default function Calendar({ month, onSignIn }: { month?: string; onSignIn: () => void }) {
  const zone = useZone();
  // The month shown: the address's, else today's in the configured zone.
  const shown = month ?? monthOf(todayIn(new Date(), zone));
  const [cal, setCal] = useState<S["CalendarOut"] | null>(null);
  const [problem, setProblem] = useState("");
  const [chosen, setChosen] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    setCal(null);
    setProblem("");
    setChosen(null);
    const { first, last } = monthBounds(shown);
    void getCalendar(first, last).then((a) => {
      if (!live) return;
      if ("signIn" in a) return onSignIn();
      if ("problem" in a) return setProblem(a.problem);
      setCal(a.data);
    });
    return () => {
      live = false;
    };
  }, [shown]);

  const today = cal?.today ?? todayIn(new Date(), zone);
  const cells = monthGrid(shown, cal?.days ?? [], today);
  const weeks: (typeof cells)[] = [];
  for (let i = 0; i < cells.length; i += 7) weeks.push(cells.slice(i, i + 7));
  const day = chosen ? cal?.days.find((d) => d.date === chosen) : undefined;

  let status = "Loading…";
  if (problem) status = problem;
  else if (cal) status = "Days with something to do are marked. Choose a day to see what is on it.";

  return (
    <section aria-labelledby="calendar-heading">
      <h1 id="calendar-heading">Calendar</h1>
      <p className="status" role="status" aria-live="polite">
        {status}
      </p>
      <div className="month-bar">
        <a className="button" href={href({ page: "calendar", month: shiftMonth(shown, -1) })}>
          Previous month
        </a>
        <h2 id="month-heading">{monthWords(shown)}</h2>
        <a className="button" href={href({ page: "calendar", month: shiftMonth(shown, 1) })}>
          Next month
        </a>
      </div>
      <table className="month" aria-labelledby="month-heading">
        <thead>
          <tr>
            {WEEKDAYS.map((w) => (
              <th key={w} scope="col" abbr={w}>
                {w.slice(0, 2)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {weeks.map((week) => (
            <tr key={week[0].date}>
              {week.map((c) =>
                c.inMonth ? (
                  <td key={c.date}>
                    <button
                      type="button"
                      className={["day", c.has ? "has" : "", c.late ? "is-late" : "", c.today ? "today" : ""].join(" ").trim()}
                      aria-label={c.label}
                      aria-current={c.today ? "date" : undefined}
                      aria-pressed={chosen === c.date}
                      onClick={() => setChosen(c.date)}
                    >
                      <span aria-hidden="true">{Number(c.date.slice(8))}</span>
                      {c.late && (
                        <span className="late-word" aria-hidden="true">
                          Late
                        </span>
                      )}
                    </button>
                  </td>
                ) : (
                  <td key={c.date} aria-hidden="true" />
                ),
              )}
            </tr>
          ))}
        </tbody>
      </table>
      {cal?.undated && <p className="meta">{cal.undated}</p>}
      {chosen && (
        <section aria-live="polite" aria-labelledby="day-heading" className="day-list">
          <h2 id="day-heading">{dayWords(chosen)}</h2>
          {day && day.actions.length > 0 ? (
            <ul className="cards">
              {day.actions.map((a) => (
                <li key={a.id}>
                  <ActionCard action={a} />
                </li>
              ))}
            </ul>
          ) : (
            <p className="calm">Nothing on this day</p>
          )}
        </section>
      )}
    </section>
  );
}
