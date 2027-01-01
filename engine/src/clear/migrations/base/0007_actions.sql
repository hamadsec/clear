-- Actions (Phase 5). Part 1, Task 2: the next actions a derive/2 proposal proposes. Like facts,
-- each row belongs to one proposal and one item, anchored to a span code found in the source;
-- read only through clear.interpret.apply.current_action_proposals. In both holdings and
-- locked (one schema), filled only in holdings: the worker never reads the locked store.
CREATE TABLE proposed_action (
  id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL REFERENCES item(id) ON DELETE CASCADE,
  proposal_id TEXT NOT NULL REFERENCES proposal(id) ON DELETE CASCADE,
  reading_id TEXT REFERENCES reading(id) ON DELETE CASCADE,
  span_start INTEGER NOT NULL, span_end INTEGER NOT NULL CHECK (span_end > span_start),
  action TEXT,                         -- the next physical step, as proposed; NULL: nothing for the owner to do
  trigger TEXT,                        -- when or where it starts, as proposed
  trigger_on TEXT,                     -- YYYY-MM-DD or NULL
  due_on TEXT, ends_on TEXT,           -- YYYY-MM-DD or NULL; ends_on only with due_on (a period)
  consequence TEXT,                    -- what happens if it is not done, as the item says
  owed_by TEXT NOT NULL CHECK (owed_by IN ('me','other')),
  other_party TEXT,                    -- who owes it, when owed_by = 'other'
  set_by_other INTEGER NOT NULL CHECK (set_by_other IN (0,1)),   -- a date someone else set
  gated INTEGER NOT NULL CHECK (gated IN (0,1)),                 -- next step not available today
  options TEXT,                        -- JSON list of 2 to 5 short strings, or NULL
  confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
  language TEXT, model TEXT NOT NULL, derived_at TEXT NOT NULL,
  CHECK (ends_on IS NULL OR (due_on IS NOT NULL AND ends_on >= due_on))
) STRICT;
CREATE INDEX proposed_action_by_item ON proposed_action(item_id);
CREATE INDEX proposed_action_by_proposal ON proposed_action(proposal_id);
-- The key a cascaded delete of a reading follows (as fact_by_reading).
CREATE INDEX proposed_action_by_reading ON proposed_action(reading_id);
-- Part 2, Task 3: the action space (FR-18). The gate writes only its own columns (the proposal
-- it rests on, the kind by rule, the rule and its words, the dates) and the state while the
-- owner has not decided; the owner's columns are written only by the api (Review Focus 2).
CREATE TABLE action (
  id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL REFERENCES item(id) ON DELETE CASCADE,
  key TEXT NOT NULL UNIQUE,            -- sha256 of item id and the folded quote: survives re-derivation
  proposed_action_id TEXT,             -- the current proposal it rests on; NULL once that is gone
  kind TEXT NOT NULL CHECK (kind IN ('must_do','good_for_me','decide','errand','waiting_on','just_know')),
  rule TEXT NOT NULL, rule_words TEXT NOT NULL,      -- FR-18.20 / FR-20.6: rule id, JSON list of words
  source_version TEXT NOT NULL,        -- the proposal id the kind was derived from (FR-18.17, stored only)
  state TEXT NOT NULL CHECK (state IN ('proposed','open','waiting_gate','wish','closed','withheld','left')),
  promoted_by TEXT CHECK (promoted_by IN ('external_rule','owner')),
  due_on TEXT, ends_on TEXT, trigger_on TEXT,       -- local days, copied from the proposal by the gate
  -- the owner's, written only by the api:
  kind_override TEXT CHECK (kind_override IN ('must_do','good_for_me','decide','errand','waiting_on','just_know')),
  next_action TEXT, trigger TEXT, owner_trigger_on TEXT,   -- replaced or accepted; NULL: as proposed
  next_state TEXT NOT NULL CHECK (next_state IN ('proposed','accepted','replaced')),
  deferred_to TEXT,                    -- YYYY-MM-DD: returns that day (FR-7.6, FR-20.15)
  outcome TEXT CHECK (outcome IN ('done','dropped','rejected')), reason TEXT, closed_at TEXT,
  notified_on TEXT,                    -- local day it was named in a daily message (NFR-8.4)
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX action_by_item ON action(item_id);
CREATE INDEX action_by_state_due ON action(state, due_on);
CREATE TABLE action_source (           -- FR-18.4: the same obligation found in another item
  action_id TEXT NOT NULL REFERENCES action(id) ON DELETE CASCADE,
  item_id TEXT NOT NULL REFERENCES item(id) ON DELETE CASCADE,
  PRIMARY KEY (action_id, item_id)) STRICT;
-- The key a cascaded delete of an item follows (every cascading key is indexed).
CREATE INDEX action_source_by_item ON action_source(item_id);
