import { useState, type FormEvent } from "react";
import { signIn } from "./api/client";

export default function SignIn({ onSignedIn }: { onSignedIn: () => void }) {
  const [passphrase, setPassphrase] = useState("");
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    const answer = await signIn(passphrase);
    setBusy(false);
    if (answer === null) {
      setPassphrase("");
      onSignedIn();
    } else {
      setProblem(answer);
    }
  };

  return (
    <form onSubmit={submit}>
      <label htmlFor="passphrase">Passphrase</label>
      <input
        id="passphrase"
        type="password"
        autoComplete="current-password"
        value={passphrase}
        onChange={(e) => setPassphrase(e.target.value)}
        required
      />
      <button type="submit" disabled={busy || passphrase === ""}>
        Sign in
      </button>
      {problem && <p role="alert">{problem}</p>}
    </form>
  );
}
