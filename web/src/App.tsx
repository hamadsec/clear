// A stand-in for screens 1 and 14 (Architecture section 7), replaced whole in Phase 6.
// No item list, no settings, no navigation.
import { useCallback, useEffect, useRef, useState } from "react";
import { sendCapture, signedIn } from "./api/client";
import Capture, { type NewCapture } from "./Capture";
import { backoffSeconds, drain, indexedDbStore, type Pending } from "./queue";
import SignIn from "./SignIn";

export const SAVED = "Saved";
export const WAITING = "Not saved yet. Clear will keep trying.";
const SAVING = "Saving…";
const SIGN_IN_TO_SAVE = "Not saved yet. Sign in and Clear will send it.";

const store = indexedDbStore();

export default function App() {
  const [session, setSession] = useState<"checking" | "in" | "out">("checking");
  const [status, setStatus] = useState("");
  const [refused, setRefused] = useState("");
  const running = useRef(false);
  const again = useRef(false);
  const attempt = useRef(0);
  const timer = useRef<number | undefined>(undefined);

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
      if (result === "saved") savedAny = true;
      return result;
    };
    try {
      for (;;) {
        again.current = false;
        const result = await drain(store, send, setRefused);
        if (result === "waiting") {
          attempt.current += 1;
          setStatus(WAITING);
          timer.current = window.setTimeout(run, backoffSeconds(attempt.current) * 1000);
          return;
        }
        if (result === "sign-in") {
          setStatus(SIGN_IN_TO_SAVE);
          setSession("out");
          return;
        }
        // A capture added while this run was sending: send it too before saying anything.
        if (again.current || (await store.all()).length > 0) continue;
        attempt.current = 0;
        setStatus(savedAny ? SAVED : "");
        return;
      }
    } catch {
      setStatus(WAITING);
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

  useEffect(() => {
    void signedIn().then((answer) => {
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

  const capture = async (c: NewCapture, locked: boolean): Promise<void> => {
    const p: Pending = {
      id: crypto.randomUUID(),
      ...c,
      locked,
      capturedAt: new Date().toISOString(),
    };
    try {
      await store.put(p); // in the queue before it is sent
    } catch {
      setStatus("This browser could not keep the capture, so it was not saved.");
      return;
    }
    setRefused("");
    setStatus(SAVING);
    now();
  };

  return (
    <>
      {session === "out" && (
        <SignIn
          onSignedIn={() => {
            setSession("in");
            now();
          }}
        />
      )}
      {session === "in" && <Capture onCapture={capture} />}
      {session !== "checking" && (
        <p className="status" role="status" aria-live="polite">
          {status}
        </p>
      )}
      {refused && (
        <p className="refused" role="alert">
          {refused}
        </p>
      )}
    </>
  );
}
