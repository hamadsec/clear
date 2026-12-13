-- clear: foreign-keys-off
CREATE TABLE import_batch (
  id TEXT PRIMARY KEY, name TEXT NOT NULL,
  layer TEXT NOT NULL CHECK (layer IN ('own','external')),
  status TEXT NOT NULL CHECK (status IN ('running','verifying','complete','reverting','reverted')),
  started_at TEXT NOT NULL, finished_at TEXT, beat_at TEXT NOT NULL, engine TEXT NOT NULL,
  found INTEGER NOT NULL DEFAULT 0, imported INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
  attention INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL DEFAULT 0,
  sample_size INTEGER, sample_mismatches INTEGER, sample_seed INTEGER,
  outcome TEXT,
  report TEXT
) STRICT;
CREATE TABLE item_new (
  id TEXT PRIMARY KEY,
  form TEXT NOT NULL CHECK (form IN ('text','image','audio','document','file')),
  layer TEXT NOT NULL CHECK (layer IN ('locked','own','external')),
  layer_basis TEXT NOT NULL,
  layer_confirmed INTEGER NOT NULL DEFAULT 0 CHECK (layer_confirmed IN (0,1)),
  origin TEXT NOT NULL,
  actor TEXT NOT NULL,
  captured_at TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  client_capture_id TEXT UNIQUE,
  import_batch_id TEXT REFERENCES import_batch(id)
) STRICT;
INSERT INTO item_new (id, form, layer, layer_basis, layer_confirmed, origin, actor,
  captured_at, recorded_at, client_capture_id, import_batch_id)
  SELECT id, form, layer, layer_basis, layer_confirmed, origin, actor,
  captured_at, recorded_at, client_capture_id, NULL FROM item;
DROP TABLE item;
ALTER TABLE item_new RENAME TO item;
CREATE INDEX item_by_batch ON item(import_batch_id);
CREATE TABLE import_entry (
  batch_id TEXT NOT NULL REFERENCES import_batch(id),
  rel_path TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK (outcome IN ('imported','skipped','failed')),
  reason TEXT,
  item_id TEXT REFERENCES item(id) ON DELETE SET NULL,
  same_as_item TEXT REFERENCES item(id) ON DELETE SET NULL,
  digest TEXT, byte_size INTEGER, mtime_ns INTEGER,
  when_basis TEXT CHECK (when_basis IN ('front matter','file modified time')),
  attention TEXT,
  PRIMARY KEY (batch_id, rel_path),
  CHECK ((outcome = 'imported') = (reason IS NULL))
) STRICT;
CREATE INDEX import_entry_by_digest ON import_entry(digest);
CREATE TABLE item_link (
  from_item TEXT NOT NULL REFERENCES item(id) ON DELETE CASCADE,
  to_item TEXT NOT NULL REFERENCES item(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('attachment','revision_of')),
  PRIMARY KEY (from_item, to_item, kind)
) STRICT;
