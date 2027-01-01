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
