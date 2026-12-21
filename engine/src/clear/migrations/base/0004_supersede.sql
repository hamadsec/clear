-- A reinterpretation keeps what it replaces (Task 6 review I3, CON-5.13): superseded proposals
-- keep their facts and superseded readings stay, each marked with the proposal that replaced
-- it, so reverting that proposal brings them back. Read paths show only current rows
-- (clear.interpret.apply current_facts / current_readings), as _VISIBLE hides pending items.
ALTER TABLE proposal ADD COLUMN superseded_by TEXT;  -- the proposal that replaced this one
ALTER TABLE reading ADD COLUMN superseded_by TEXT;   -- likewise; NULL with superseded_at set: let go
CREATE INDEX proposal_by_superseder ON proposal(superseded_by);
CREATE INDEX reading_by_superseder ON reading(superseded_by);
