-- Interpretation (Phase 3): readings, proposals, facts, flags and per-item state.
-- Every row cascades from item, so retract and import revert remove them with the item.
-- Readings and proposals are text rows, never files: no column here names an artifact.
CREATE TABLE reading (
  id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL REFERENCES item(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('pdf-text','docx-text','image-text','scan-text','transcript')),
  mechanism TEXT NOT NULL CHECK (mechanism IN ('code','judgement')),
  model TEXT, provider TEXT, confidence REAL CHECK (confidence BETWEEN 0 AND 1),
  language TEXT, pages INTEGER, text TEXT NOT NULL, created_at TEXT NOT NULL,
  superseded_at TEXT
) STRICT;
CREATE TABLE proposal (
  id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL REFERENCES item(id) ON DELETE CASCADE,
  vocabulary TEXT NOT NULL,                 -- 'derive/1'
  chunk INTEGER NOT NULL DEFAULT 0,         -- which piece of a long text
  reading_id TEXT REFERENCES reading(id) ON DELETE CASCADE,  -- NULL: the original text
  model TEXT NOT NULL, provider TEXT, created_at TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('applied','rejected','superseded','reverted')),
  reason TEXT,                              -- why rejected / reverted
  language TEXT,                            -- the item's (or chunk's) language as proposed
  body TEXT NOT NULL                        -- the proposal JSON as received (content)
) STRICT;
CREATE TABLE fact (
  id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL REFERENCES item(id) ON DELETE CASCADE,
  proposal_id TEXT NOT NULL REFERENCES proposal(id) ON DELETE CASCADE,
  reading_id TEXT REFERENCES reading(id) ON DELETE CASCADE,
  type TEXT NOT NULL CHECK (type IN ('date','amount','person','place','commitment')),
  value TEXT NOT NULL, iso_date TEXT, amount TEXT, currency TEXT,
  span_start INTEGER NOT NULL, span_end INTEGER NOT NULL CHECK (span_end > span_start),
  confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
  language TEXT, model TEXT NOT NULL, derived_at TEXT NOT NULL
) STRICT;
CREATE INDEX fact_by_item ON fact(item_id);
CREATE INDEX proposal_by_item ON proposal(item_id);
CREATE INDEX reading_by_item ON reading(item_id);
-- The keys a cascaded delete follows: without these, each deleted parent scans the child table.
CREATE INDEX proposal_by_reading ON proposal(reading_id);
CREATE INDEX fact_by_proposal ON fact(proposal_id);
CREATE INDEX fact_by_reading ON fact(reading_id);
CREATE TABLE item_flag (
  item_id TEXT NOT NULL REFERENCES item(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('instruction_attempt','risk')),
  source TEXT NOT NULL CHECK (source IN ('word_list','derive')),
  proposal_id TEXT REFERENCES proposal(id) ON DELETE CASCADE,
  at TEXT NOT NULL, seen_at TEXT,
  PRIMARY KEY (item_id, kind, source)
) STRICT;
CREATE INDEX item_flag_by_proposal ON item_flag(proposal_id);
CREATE TABLE interpret_state (
  item_id TEXT PRIMARY KEY REFERENCES item(id) ON DELETE CASCADE,
  status TEXT NOT NULL CHECK (status IN ('held','waiting','done','nothing_to_read','failed')),
  step TEXT,                 -- next step: 'read' | 'derive'
  attempts INTEGER NOT NULL DEFAULT 0, next_try_at TEXT,
  reason TEXT,               -- one plain sentence, no content
  updated_at TEXT NOT NULL
) STRICT;
-- Phase 2 carries: missing indexes
CREATE INDEX import_entry_by_item ON import_entry(item_id);
CREATE INDEX import_entry_by_same_as ON import_entry(same_as_item);
CREATE INDEX item_link_by_to ON item_link(to_item);
