-- The search index (Phase 4): derived from holdings, rebuildable, never backed up.
-- It holds no text: the words tables are contentless (tokens only) and a passage is offsets
-- into base text, cut from holdings.db at read time and checked against its base_version.
-- The meaning table passage_vec is made in code, as it needs the sqlite-vec extension.
CREATE TABLE passage (
  id INTEGER PRIMARY KEY,                 -- joins passage_words, passage_grams, passage_vec
  item_id TEXT NOT NULL,
  layer TEXT NOT NULL CHECK (layer IN ('own','external')),
  source TEXT NOT NULL CHECK (source IN ('original','reading')),
  reading_id TEXT,                         -- NULL for 'original'
  start INTEGER NOT NULL, end INTEGER NOT NULL CHECK (end > start),
  base_version TEXT NOT NULL,
  vector TEXT NOT NULL CHECK (vector IN ('none','held','wanted','done','skipped'))
) STRICT;
CREATE INDEX passage_by_item ON passage(item_id);
CREATE INDEX passage_by_vector ON passage(vector);
CREATE VIRTUAL TABLE passage_words USING fts5(text, content='', contentless_delete=1,
  tokenize='unicode61 remove_diacritics 0');
CREATE VIRTUAL TABLE passage_grams USING fts5(text, content='', contentless_delete=1, tokenize='trigram');
CREATE TABLE fact_entry (id INTEGER PRIMARY KEY, item_id TEXT NOT NULL, fact_id TEXT NOT NULL,
  layer TEXT NOT NULL, base_version TEXT NOT NULL) STRICT;
CREATE INDEX fact_entry_by_item ON fact_entry(item_id);
CREATE VIRTUAL TABLE fact_words USING fts5(text, content='', contentless_delete=1,
  tokenize='unicode61 remove_diacritics 0');
CREATE TABLE indexed_item (
  item_id TEXT PRIMARY KEY, layer TEXT NOT NULL, base_version TEXT NOT NULL,
  captured_at TEXT NOT NULL, live INTEGER NOT NULL CHECK (live IN (0,1)),   -- live: in the working set
  risk INTEGER NOT NULL CHECK (risk IN (0,1)), indexed_at TEXT NOT NULL
) STRICT;
CREATE TABLE index_mark (name TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT;  -- 'since', 'daily_check', 'working_set'
