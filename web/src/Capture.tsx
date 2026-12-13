import { useRef, useState, type ChangeEvent, type FormEvent } from "react";
import { afterKeep, emptyDraft, nextToSave, type NewCapture } from "./capture-state";
import { canRecord, NOT_AVAILABLE, startRecording, type Recording } from "./recorder";

export default function Capture({
  onCapture,
}: {
  onCapture: (c: NewCapture, locked: boolean) => Promise<boolean>;
}) {
  // The lock is off by default and off again after every kept capture.
  const [draft, setDraft] = useState(emptyDraft);
  const [recording, setRecording] = useState<Recording | null>(null);
  const [problem, setProblem] = useState("");
  const starting = useRef(false);
  const saving = useRef(false); // the text stays in the box until kept: no double Save

  // The form lets go of a capture only once the queue holds it.
  const keep = async (c: NewCapture) => {
    setProblem("");
    const kept = await onCapture(c, draft.locked);
    setDraft((d) => afterKeep(d, c, kept));
  };

  const save = async (e: FormEvent) => {
    e.preventDefault();
    const c = nextToSave(draft);
    if (!c || saving.current) return;
    saving.current = true;
    try {
      await keep(c);
    } finally {
      saving.current = false;
    }
  };

  const photo = async (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (file) await keep({ file, mediaType: file.type });
  };

  const record = async () => {
    if (recording) {
      setRecording(null);
      const blob = await recording.stop();
      await keep({ file: blob, mediaType: blob.type });
      return;
    }
    if (!canRecord()) {
      setProblem(NOT_AVAILABLE);
      return;
    }
    if (starting.current) return;
    starting.current = true;
    try {
      setRecording(await startRecording());
      setProblem("");
    } catch {
      setProblem("Clear could not use the microphone.");
    } finally {
      starting.current = false;
    }
  };

  return (
    <form onSubmit={save}>
      <label htmlFor="note">Note</label>
      <textarea
        id="note"
        dir="auto"
        rows={5}
        value={draft.text}
        onChange={(e) => {
          const text = e.target.value;
          setDraft((d) => ({ ...d, text }));
        }}
      />
      <div className="row">
        <label className="button">
          Photo
          <input
            className="visually-hidden"
            type="file"
            accept="image/*"
            capture="environment"
            onChange={photo}
          />
        </label>
        <button type="button" onClick={record} aria-pressed={recording !== null}>
          {recording ? "Stop recording" : "Record"}
        </button>
      </div>
      <label className="toggle">
        <input
          type="checkbox"
          role="switch"
          checked={draft.locked}
          onChange={(e) => {
            const locked = e.target.checked;
            setDraft((d) => ({ ...d, locked }));
          }}
        />
        Lock
      </label>
      <button type="submit" className="primary">
        Save
      </button>
      {draft.held && <p role="alert">A photo or recording was not kept yet. Press Save to try again.</p>}
      {problem && <p role="alert">{problem}</p>}
    </form>
  );
}
