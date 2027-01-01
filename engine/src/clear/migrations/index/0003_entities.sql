-- People and places found by Clear (Phase 4 Task 5, FR-4.1 and FR-4.4): derived from the facts of
-- type person and place, rebuildable like the rest of index.db. Still no text: `key` is the
-- SHA-256 of the folded name (search/entities.py entity_key), and every name shown is read from
-- base at read time, as the most frequent spelling of the facts the group still holds.
-- AUTOINCREMENT: an id is never given to another person or place, so an old link cannot
-- open the wrong one.
CREATE TABLE entity (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL CHECK (kind IN ('person','place')),
  key TEXT NOT NULL,
  UNIQUE (kind, key)
) STRICT;
CREATE TABLE entity_item (
  entity_id INTEGER NOT NULL REFERENCES entity(id) ON DELETE CASCADE,
  item_id TEXT NOT NULL,
  fact_id TEXT NOT NULL,
  happened_at TEXT NOT NULL,            -- the item's captured_at: when it happened (DR-3)
  PRIMARY KEY (entity_id, fact_id)
) STRICT;
CREATE INDEX entity_item_by_item ON entity_item(item_id);
