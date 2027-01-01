// Reminders: a stand-in for screen 13's reminder part, replaced whole in Phase 6. On or off,
// the time, and turning them on for this device: always from a tap, never when the page opens.
import { useEffect, useState, type FormEvent } from "react";
import { getReminder, pushKey, putReminder, savePushSubscription, sendTestPush } from "./api/client";
import { thisDevice, turnOnReminders, TURN_ON_WORDS, type TurnOn } from "./push";

export default function Reminders({ onSignIn }: { onSignIn: () => void }) {
  const [on, setOn] = useState(false);
  const [time, setTime] = useState("08:00");
  const [loaded, setLoaded] = useState(false);
  const [status, setStatus] = useState("Loading…");
  const [device, setDevice] = useState<TurnOn | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let live = true;
    // Read only: nothing is asked of the browser here.
    const state = thisDevice();
    if (state) setDevice(state);
    void getReminder().then((a) => {
      if (!live) return;
      if ("signIn" in a) return onSignIn();
      if ("problem" in a) return setStatus(a.problem);
      setOn(a.data.on);
      setTime(a.data.time);
      setLoaded(true);
      setStatus(a.data.on ? `Reminders are on, at ${a.data.time}.` : "Reminders are off.");
    });
    return () => {
      live = false;
    };
  }, []);

  const save = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    const a = await putReminder({ on, time });
    setBusy(false);
    if ("signIn" in a) return onSignIn();
    if ("problem" in a) return setStatus(a.problem);
    setStatus(a.data.on ? `Saved. Reminders are on, at ${a.data.time}.` : "Saved. Reminders are off.");
  };

  const turnOn = async () => {
    setBusy(true);
    setDevice(await turnOnReminders({ publicKey: pushKey, save: savePushSubscription }));
    setBusy(false);
  };

  const test = async () => {
    setBusy(true);
    const a = await sendTestPush();
    setBusy(false);
    if ("signIn" in a) return onSignIn();
    setStatus("problem" in a ? a.problem : "A test is on its way to every phone that turned reminders on.");
  };

  return (
    <section aria-labelledby="reminders-heading">
      <h1 id="reminders-heading">Reminders</h1>
      <p className="status" role="status" aria-live="polite">
        {status}
      </p>
      <p>
        At most one reminder a day, at the time you choose, and only when something is dated soon.
      </p>
      {loaded && (
        <form onSubmit={save}>
          <label className="toggle">
            <input type="checkbox" checked={on} onChange={(e) => setOn(e.target.checked)} />
            Send me a daily reminder
          </label>
          <label htmlFor="time">Time</label>
          <input id="time" type="time" required value={time} onChange={(e) => setTime(e.target.value)} />
          <div className="row">
            <button type="submit" disabled={busy}>
              Save
            </button>
          </div>
        </form>
      )}
      <h2>This device</h2>
      {device && (
        <p role="status" aria-live="polite">
          {TURN_ON_WORDS[device]}
        </p>
      )}
      <div className="decisions">
        <button type="button" onClick={turnOn} disabled={busy}>
          Turn on phone reminders on this device
        </button>
        <button type="button" onClick={test} disabled={busy}>
          Send a test
        </button>
      </div>
    </section>
  );
}
