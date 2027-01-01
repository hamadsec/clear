// A stand-in for screens 1, 4, 5, 7 and 14 (Architecture section 7), replaced whole in Phase 6.
// Capture first; Today, My items and Ask behind one line of links. Reminders from Today.
import { useCallback, useEffect, useRef, useState } from "react";
import { helpSeen, sendCapture, signedIn, timeZone, waitingHelp } from "./api/client";
import Capture from "./Capture";
import {
  checkHelpOnReturn,
  enqueue,
  firstScreen,
  noStatus,
  statusAfterDrain,
  statusAfterEnqueue,
  type Help,
  type NewCapture,
} from "./capture-state";
import HelpRoute from "./HelpRoute";
import Ask from "./Ask";
import Calendar from "./Calendar";
import Items from "./Items";
import ItemView from "./ItemView";
import Nav from "./Nav";
import People from "./People";
import Person from "./Person";
import Reminders from "./Reminders";
import { backoffSeconds, drain, indexedDbStore, type Pending } from "./queue";
import { focusKey, parse, type Route } from "./routes";
import SignIn from "./SignIn";
import Today from "./Today";
import WorkThrough from "./WorkThrough";
import { usableZone, ZoneContext } from "./zone";

const store = indexedDbStore();

export default function App() {
  const [session, setSession] = useState<"checking" | "in" | "out">("checking");
  const [status, setStatus] = useState(noStatus);
  const [refused, setRefused] = useState("");
  // FR-16.8: the route to help, shown before anything else until Continue.
  const [help, setHelp] = useState<Help | null>(null);
  const [route, setRoute] = useState<Route>(() => parse(location.hash));
  // M7: the zone from clear.toml, for every date shown; UTC until /v1/meta answers.
  const [zone, setZone] = useState<string | null>(null);
  const running = useRef(false);
  const again = useRef(false);
  const attempt = useRef(0);
  const timer = useRef<number | undefined>(undefined);

  // The session for listeners that outlive a render.
  const sessionNow = useRef(session);
  sessionNow.current = session;

  // Never clears a route a capture's answer has just opened.
  const showWaitingHelp = (h: Help | null) => {
    if (h) setHelp(h);
  };

  // Sends the queue. "Saved" only when the queue is empty and something was saved (FR-1.4).
  const run = useCallback(async (): Promise<void> => {
    if (running.current) {
      again.current = true;
      return;
    }
    running.current = true;
    window.clearTimeout(timer.current);
    let savedAny = false;
    const send = async (p: Pending) => {
      const result = await sendCapture(p);
      if (result === "saved" || (typeof result === "object" && "help" in result)) savedAny = true;
      return result;
    };
    try {
      for (;;) {
        again.current = false;
        const result = await drain(store, send, setRefused, setHelp);
        if (result === "waiting") {
          attempt.current += 1;
          setStatus((st) => statusAfterDrain(st, result, savedAny));
          timer.current = window.setTimeout(run, backoffSeconds(attempt.current) * 1000);
          return;
        }
        if (result === "sign-in") {
          setStatus((st) => statusAfterDrain(st, result, savedAny));
          setSession("out");
          return;
        }
        // A capture added while this run was sending: send it too before saying anything.
        if (again.current || (await store.all()).length > 0) continue;
        attempt.current = 0;
        setStatus((st) => statusAfterDrain(st, result, savedAny));
        return;
      }
    } catch {
      setStatus((st) => statusAfterDrain(st, "waiting", savedAny));
      attempt.current += 1;
      timer.current = window.setTimeout(run, backoffSeconds(attempt.current) * 1000);
    } finally {
      running.current = false;
    }
  }, []);

  const now = useCallback(() => {
    attempt.current = 0;
    void run();
  }, [run]);

  // Asked again whenever the page is in front of the owner and the zone is still unknown.
  const zoneKnown = zone !== null;
  useEffect(() => {
    if (zoneKnown) return;
    let live = true;
    void timeZone().then((z) => {
      const usable = usableZone(z);
      if (live && usable) setZone(usable);
    });
    return () => {
      live = false;
    };
  }, [zoneKnown, session]);

  useEffect(() => {
    void signedIn().then(async (answer) => {
      // A sign of risk found since the page was last open: the route first (FR-16.8).
      if (answer === true) showWaitingHelp(await waitingHelp());
      // Unreachable: let capture go on; the queue keeps it and asks for sign-in on a 401.
      setSession(answer === false ? "out" : "in");
      now();
    });
    window.addEventListener("online", now);
    return () => {
      window.removeEventListener("online", now);
      window.clearTimeout(timer.current);
    };
  }, [now]);

  useEffect(() => {
    const moved = () => setRoute(parse(location.hash));
    window.addEventListener("hashchange", moved);
    return () => window.removeEventListener("hashchange", moved);
  }, []);

  // A new page by keyboard or link: focus its heading, so a screen reader starts there. The
  // heading may come after a fetch (an item), so it is looked for over a few frames.
  const page = focusKey(route);
  const firstPage = useRef(true);
  useEffect(() => {
    if (firstPage.current) {
      firstPage.current = false;
      return;
    }
    let frame = 0;
    let tries = 0;
    const find = () => {
      const h = document.querySelector<HTMLElement>("h1");
      if (h) {
        h.tabIndex = -1;
        h.focus();
      } else if (++tries < 120) frame = requestAnimationFrame(find);
    };
    frame = requestAnimationFrame(find);
    return () => cancelAnimationFrame(frame);
  }, [page]);

  // A page found the session gone: sign in again, then carry on where it was.
  const signInAgain = useCallback(() => setSession("out"), []);

  // FR-16.8: a flag the worker raised while the page sat in the background shows when the
  // owner comes back to it ("the next time the app is in front of the owner").
  useEffect(() => {
    const back = () => {
      if (checkHelpOnReturn(document.visibilityState, sessionNow.current)) {
        void waitingHelp().then(showWaitingHelp);
      }
    };
    document.addEventListener("visibilitychange", back);
    window.addEventListener("focus", back);
    return () => {
      document.removeEventListener("visibilitychange", back);
      window.removeEventListener("focus", back);
    };
  }, []);

  // True when the capture is in the queue; only then may the form let go of it.
  const capture = async (c: NewCapture, locked: boolean): Promise<boolean> => {
    const kept = (await enqueue(store, c, locked)) !== null;
    setStatus(statusAfterEnqueue(kept));
    if (kept) {
      setRefused("");
      now();
    }
    return kept;
  };

  const screen = firstScreen(help, status);
  if ("help" in screen) {
    return (
      <HelpRoute
        help={screen.help}
        onContinue={() => {
          setHelp(null);
          void helpSeen();
        }}
      />
    );
  }

  return (
    <ZoneContext.Provider value={zone ?? "UTC"}>
      {session === "out" && (
        <SignIn
          onSignedIn={() => {
            void waitingHelp().then(showWaitingHelp);
            setSession("in");
            now();
          }}
        />
      )}
      {session === "in" && <Nav route={route} />}
      {session === "in" && route.page === "items" && (
        <Items kind={route.kind} q={route.q} onSignIn={signInAgain} />
      )}
      {session === "in" && route.page === "item" && <ItemView id={route.id} onSignIn={signInAgain} />}
      {session === "in" && route.page === "ask" && <Ask onSignIn={signInAgain} />}
      {session === "in" && route.page === "people" && (
        <People kind={route.kind} q={route.q} onSignIn={signInAgain} />
      )}
      {session === "in" && route.page === "person" && <Person id={route.id} onSignIn={signInAgain} />}
      {session === "in" && route.page === "today" && <Today onSignIn={signInAgain} />}
      {session === "in" && route.page === "work" && <WorkThrough after={route.after} onSignIn={signInAgain} />}
      {session === "in" && route.page === "calendar" && <Calendar month={route.month} onSignIn={signInAgain} />}
      {session === "in" && route.page === "reminders" && <Reminders onSignIn={signInAgain} />}
      {session === "in" && route.page === "capture" && <Capture onCapture={capture} />}
      {/* The capture queue's line; the other pages lead with their own (FR-20.10). */}
      {session !== "checking" && (route.page === "capture" || session === "out") && (
        <p className="status" role="status" aria-live="polite">
          {screen.status.text}
        </p>
      )}
      {refused && (
        <p className="refused" role="alert">
          {refused}
        </p>
      )}
    </ZoneContext.Provider>
  );
}
