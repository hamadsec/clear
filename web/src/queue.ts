// The capture queue. Every capture is put here before it is sent, and leaves only when the
// engine has answered 201 or 200 (FR-1.4) or has refused it for good (413, 415, 422).
import type { Help } from "./capture-state";

export type Pending = {
  id: string;
  text?: string;
  file?: Blob;
  mediaType?: string;
  locked: boolean;
  capturedAt: string;
};

export interface QueueStore {
  all(): Promise<Pending[]>; // oldest first
  put(p: Pending): Promise<void>;
  remove(id: string): Promise<void>;
}

/** `{ help }`: saved, and the answer carries the route to help (FR-16.8). */
export type SendResult = "saved" | "retry" | "sign-in" | { rejected: string } | { help: Help };

/** Send the queue oldest first. Stops at the first capture that must wait. */
export async function drain(
  store: QueueStore,
  send: (p: Pending) => Promise<SendResult>,
  onRejected: (message: string) => void = () => {},
  onHelp: (help: Help) => void = () => {},
): Promise<"empty" | "waiting" | "sign-in"> {
  for (const p of await store.all()) {
    const result = await send(p);
    if (result === "retry") return "waiting";
    if (result === "sign-in") return "sign-in";
    await store.remove(p.id);
    if (result === "saved") continue;
    if ("help" in result) onHelp(result.help);
    else onRejected(result.rejected);
  }
  return "empty";
}

/** Seconds to wait before retry number `attempt` (1, 2, 3 ...): 2, 4, 8 ... up to 60. */
export function backoffSeconds(attempt: number): number {
  return Math.min(60, 2 ** Math.max(1, attempt));
}

// --- IndexedDB, no library: the queue survives closing the page ---------------------------

const DB_NAME = "clear-capture-queue";
const STORE = "pending";

function request<T>(r: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    r.onsuccess = () => resolve(r.result);
    r.onerror = () => reject(r.error);
  });
}

function open(): Promise<IDBDatabase> {
  const r = indexedDB.open(DB_NAME, 1);
  r.onupgradeneeded = () => {
    r.result.createObjectStore(STORE, { keyPath: "id" });
  };
  return request(r);
}

function done(tx: IDBTransaction): Promise<void> {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}

export function indexedDbStore(): QueueStore {
  const db = open();
  return {
    async all() {
      const tx = (await db).transaction(STORE, "readonly");
      const items = await request(tx.objectStore(STORE).getAll() as IDBRequest<Pending[]>);
      return items.sort((a, b) => a.capturedAt.localeCompare(b.capturedAt));
    },
    async put(p) {
      const tx = (await db).transaction(STORE, "readwrite");
      tx.objectStore(STORE).put(p);
      await done(tx); // committed before the capture is sent
    },
    async remove(id) {
      const tx = (await db).transaction(STORE, "readwrite");
      tx.objectStore(STORE).delete(id);
      await done(tx);
    },
  };
}
