// A stand-in for screens 1 and 14 (Architecture section 7), replaced whole in Phase 6.
// No item list, no settings, no navigation.
import { useCallback, useEffect, useRef, useState } from "react";
import { sendCapture, signedIn } from "./api/client";
import Capture from "./Capture";
import {
  enqueue,
  noStatus,
  statusAfterDrain,
  statusAfterEnqueue,
  type NewCapture,
} from "./capture-state";
import { backoffSeconds, drain, indexedDbStore, type Pending } from "./queue";
import SignIn from "./SignIn";

const store = indexedDbStore();

export default function App() {
  const [session, setSession] = useState<"checking" | "in" | "out">("checking");
  const [status, setStatus] = useState(noStatus);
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
          {status.text}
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
