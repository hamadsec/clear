-- Phase 4 Task 3: what each question touched, never the question (FR-11.7, FR-13.7, NFR-9.4).
-- Counts, the tier, the layers, the cost and the outcome only: no question, no passage text, no
-- summary. `reason` is a fixed sentence of Clear's own.
CREATE TABLE ask_record (
  id TEXT PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('ask','summary')),
  outcome TEXT NOT NULL CHECK (outcome IN ('answered','nothing','unavailable','withheld','catching_up')),
  reason TEXT, tier TEXT CHECK (tier IN ('working','all')), layers TEXT NOT NULL,   -- JSON list
  candidates INTEGER NOT NULL, sent INTEGER NOT NULL, chosen INTEGER NOT NULL,
  cost_usd REAL NOT NULL, seconds REAL NOT NULL
) STRICT;
