import { expect, test } from "vitest";
import {
  afterKeep,
  emptyDraft,
  enqueue,
  nextToSave,
  NOT_KEPT,
  noStatus,
  SAVED,
  statusAfterDrain,
  statusAfterEnqueue,
  type Draft,
} from "./capture-state";
import { drain, type Pending, type QueueStore } from "./queue";

// A queue that keeps captures in memory, or refuses to (quota, private mode, IndexedDB blocked).
function store(refuse: () => boolean): QueueStore & { items: Pending[] } {
  const s = {
    items: [] as Pending[],
    async all() {
      return [...s.items];
    },
    async put(p: Pending) {
      if (refuse()) throw new DOMException("made-up quota", "QuotaExceededError");
      s.items.push(p);
    },
    async remove(id: string) {
      s.items = s.items.filter((x) => x.id !== id);
    },
  };
  return s;
}

const T = "2027-01-01T09:00:00.000Z";

test("a note the queue could not keep stays in the box, lock unchanged", async () => {
  const q = store(() => true);
  const draft: Draft = { text: "made-up note", held: null, locked: true };
  const c = nextToSave(draft)!;
  const kept = await enqueue(q, c, draft.locked, "a", T);
  expect(kept).toBeNull();
  expect(afterKeep(draft, c, false)).toEqual(draft);
  expect(q.items).toEqual([]);
});

test("a recording the queue could not keep is held, and Save tries it again", async () => {
  let refuse = true;
  const q = store(() => refuse);
  const recording = { file: new Blob(["made-up voice"], { type: "audio/webm" }), mediaType: "audio/webm" };
  let draft: Draft = { text: "", held: null, locked: false };
  draft = afterKeep(draft, recording, (await enqueue(q, recording, false, "a", T)) !== null);
  expect(draft.held).toBe(recording);

  refuse = false;
  const again = nextToSave(draft)!;
  expect(again).toBe(recording);
  draft = afterKeep(draft, again, (await enqueue(q, again, false, "b", T)) !== null);
  expect(draft).toEqual(emptyDraft);
  expect(q.items.map((p) => p.mediaType)).toEqual(["audio/webm"]);
});

test("a kept capture clears the box and turns the lock off", () => {
  const draft: Draft = { text: "made-up note", held: null, locked: true };
  expect(afterKeep(draft, { text: "made-up note" }, true)).toEqual(emptyDraft);
});

test("FR-1.4: 'Saved' is not shown after a failed put while another capture drains", async () => {
  let refuse = false;
  const q = store(() => refuse);
  let status = noStatus;
  // Capture 1 enters the queue and starts sending; capture 2 cannot be kept meanwhile.
  status = statusAfterEnqueue((await enqueue(q, { text: "made-up one" }, false, "a", T)) !== null);
  const running = drain(q, async () => {
    refuse = true;
    status = statusAfterEnqueue((await enqueue(q, { text: "made-up two" }, false, "b", T)) !== null);
    return "saved";
  });
  const outcome = await running;
  expect(outcome).toBe("empty");
  status = statusAfterDrain(status, outcome, true);
  expect(status.text).toBe(NOT_KEPT);
  expect(status.text).not.toBe(SAVED);
});

test("after the user's next kept capture, 'Saved' may be shown again", () => {
  let status = statusAfterEnqueue(false);
  status = statusAfterEnqueue(true);
  expect(statusAfterDrain(status, "empty", true).text).toBe(SAVED);
});
