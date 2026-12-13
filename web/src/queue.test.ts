import { expect, test } from "vitest";
import { drain, type Pending, type QueueStore, type SendResult } from "./queue";

// An in-memory QueueStore: the IndexedDB one keeps the same order (oldest first).
function memoryStore(...items: Pending[]): QueueStore & { items: Pending[] } {
  const s = {
    items: [...items],
    async all() {
      return [...s.items].sort((a, b) => a.capturedAt.localeCompare(b.capturedAt));
    },
    async put(p: Pending) {
      s.items = [...s.items.filter((x) => x.id !== p.id), p];
    },
    async remove(id: string) {
      s.items = s.items.filter((x) => x.id !== id);
    },
  };
  return s;
}

function pending(id: string, minute: number): Pending {
  return {
    id,
    text: `made-up note ${id}`,
    locked: false,
    capturedAt: `2027-01-01T09:${String(minute).padStart(2, "0")}:00.000Z`,
  };
}

// A sender that answers from a script, recording every id it was handed.
function scripted(...answers: SendResult[]) {
  const sent: string[] = [];
  const send = async (p: Pending): Promise<SendResult> => {
    sent.push(p.id);
    const next = answers.shift();
    if (next === undefined) throw new Error("sent more often than the test expected");
    return next;
  };
  return { sent, send };
}

test("FR-1.4: saved only on 201 or 200", async () => {
  const store = memoryStore(pending("a", 1));
  const { sent, send } = scripted("saved");
  expect(await drain(store, send)).toBe("empty");
  expect(sent).toEqual(["a"]);
  expect(store.items).toEqual([]);
});

test("FR-21.12: kept and re-sent with the same id while the engine restarts", async () => {
  const store = memoryStore(pending("a", 1));
  const { sent, send } = scripted("retry", "retry", "saved");
  expect(await drain(store, send)).toBe("waiting");
  expect(store.items.map((p) => p.id)).toEqual(["a"]);
  expect(await drain(store, send)).toBe("waiting");
  expect(store.items.map((p) => p.id)).toEqual(["a"]);
  expect(await drain(store, send)).toBe("empty");
  expect(sent).toEqual(["a", "a", "a"]);
  expect(store.items).toEqual([]);
});

test("a refused capture is removed and reported once", async () => {
  const store = memoryStore(pending("a", 1));
  const { sent, send } = scripted({ rejected: "too large" });
  const refused: string[] = [];
  expect(await drain(store, send, (message) => refused.push(message))).toBe("empty");
  expect(refused).toEqual(["too large"]);
  expect(store.items).toEqual([]);
  expect(await drain(store, send, (message) => refused.push(message))).toBe("empty");
  expect(refused).toEqual(["too large"]);
  expect(sent).toEqual(["a"]);
});

test("session expiry keeps the capture", async () => {
  const store = memoryStore(pending("a", 1));
  const { send } = scripted("sign-in");
  expect(await drain(store, send)).toBe("sign-in");
  expect(store.items.map((p) => p.id)).toEqual(["a"]);
});

test("oldest first, and one failure does not skip ahead", async () => {
  // Put in out of order: the queue still sends by capture time.
  const store = memoryStore(pending("c", 3), pending("a", 1), pending("b", 2));
  const { sent, send } = scripted("saved", "retry", "saved", "saved");
  expect(await drain(store, send)).toBe("waiting");
  expect(sent).toEqual(["a", "b"]); // "c" was not tried while "b" waits
  expect(store.items.map((p) => p.id).sort()).toEqual(["b", "c"]);
  expect(await drain(store, send)).toBe("empty");
  expect(sent).toEqual(["a", "b", "b", "c"]);
});
