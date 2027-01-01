// Today: a stand-in for screen 2 (Architecture section 7), replaced whole in Phase 6.
// One line, at most four cards, and the way to go through them one at a time (FR-20.8, 20.10).
// No counts, badges or streaks; dates absolute; empty reads as success (FR-20.34, 20.36).
import { useEffect, useState } from "react";
import { getToday } from "./api/client";
import type { components } from "./api/schema";
import { href } from "./routes";
import { ActionCard } from "./WorkThrough";
import { todayStatus } from "./today-state";

type S = components["schemas"];

export default function Today({ onSignIn }: { onSignIn: () => void }) {
  const [today, setToday] = useState<S["TodayOut"] | null>(null);
  const [problem, setProblem] = useState("");

  useEffect(() => {
    let live = true;
    void getToday().then((a) => {
      if (!live) return;
      if ("signIn" in a) return onSignIn();
      if ("problem" in a) return setProblem(a.problem);
      setToday(a.data);
    });
    return () => {
      live = false;
    };
    // onSignIn is stable: Today is read once each time the page opens.
  }, []);

  const status = todayStatus(today, problem);
  return (
    <section aria-labelledby="today-heading">
      <h1 id="today-heading">Today</h1>
      <p className={status.calm ? "status calm-line" : "status"} role="status" aria-live="polite" dir="auto">
        {status.line}
      </p>
      {today && today.actions.length > 0 && (
        <ul className="cards">
          {today.actions.map((a) => (
            <li key={a.id}>
              <ActionCard action={a} />
            </li>
          ))}
        </ul>
      )}
      {status.offerWorkThrough && (
        <p>
          <a className="button primary-link" href={href({ page: "work" })}>
            Go through them one at a time
          </a>
        </p>
      )}
      <ul className="filters">
        <li>
          <a href={href({ page: "calendar" })}>Calendar</a>
        </li>
        <li>
          <a href={href({ page: "reminders" })}>Reminders</a>
        </li>
      </ul>
    </section>
  );
}
