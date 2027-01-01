// Made-up actions for the Today and Calendar tests (Phase 5 Task 6). Never imported by the page.
import type { components } from "./api/schema";

type ActionOut = components["schemas"]["ActionOut"];
type ItemOut = components["schemas"]["ItemOut"];

export function item(over: Partial<ItemOut> = {}): ItemOut {
  return {
    id: "0190a0b0-0000-7000-8000-000000000001",
    form: "text",
    layer: "own",
    layer_basis: "captured by the owner",
    layer_confirmed: false,
    origin: "capture",
    actor: "owner",
    captured_at: "2027-01-02T10:00:00.000000Z",
    recorded_at: "2027-01-02T10:00:01.000000Z",
    media_type: "text/plain; charset=utf-8",
    byte_size: 10,
    client_capture_id: null,
    title: "Made-up bill",
    ...over,
  };
}

export function action(over: Partial<ActionOut> = {}): ActionOut {
  return {
    id: "0190a0b0-0000-7000-8000-0000000000a1",
    item: item(),
    kind: "must_do",
    kind_words: "Must do",
    title: "pay made-up bill 1",
    title_proposed: false,
    next_action: null,
    trigger: null,
    trigger_on: null,
    due_on: "2027-01-07",
    ends_on: null,
    deferred_to: null,
    consequence: "a made-up fee",
    other_party: null,
    since: null,
    options: [],
    state: "open",
    late: false,
    under_way: false,
    quote: "Made-up bill 1, due 7.1.2027",
    quote_source: "original",
    derived: false,
    why: "Rule 'someone else set a date' on the words: 'due'",
    promoted: "by the date someone else set",
    reason: null,
    version: 1,
    ...over,
  };
}
