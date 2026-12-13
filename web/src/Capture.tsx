import { useRef, useState, type ChangeEvent, type FormEvent } from "react";
import { canRecord, NOT_AVAILABLE, startRecording, type Recording } from "./recorder";

export type NewCapture = { text: string } | { file: Blob; mediaType: string };

export default function Capture({
  onCapture,
}: {
  onCapture: (c: NewCapture, locked: boolean) => Promise<void>;
}) {
  const [text, setText] = useState("");
  const [locked, setLocked] = useState(false); // off by default, off again after every capture
  const [recording, setRecording] = useState<Recording | null>(null);
  const [problem, setProblem] = useState("");
  const starting = useRef(false);

  const keep = async (c: NewCapture) => {
    const lock = locked;
    setLocked(false);
    setProblem("");
    await onCapture(c, lock);
  };

  const save = async (e: FormEvent) => {
    e.preventDefault();
    if (text.trim() === "") return;
    const t = text;
    setText("");
    await keep({ text: t });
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
        value={text}
        onChange={(e) => setText(e.target.value)}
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
          checked={locked}
          onChange={(e) => setLocked(e.target.checked)}
        />
        Lock
      </label>
      <button type="submit" className="primary">
        Save
      </button>
      {problem && <p role="alert">{problem}</p>}
    </form>
  );
}
