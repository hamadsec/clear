CREATE TABLE item (
  id TEXT PRIMARY KEY,
  form TEXT NOT NULL CHECK (form IN ('text','image','audio')),
  layer TEXT NOT NULL CHECK (layer IN ('locked','own','external')),
  layer_basis TEXT NOT NULL,
  layer_confirmed INTEGER NOT NULL DEFAULT 0 CHECK (layer_confirmed IN (0,1)),
  origin TEXT NOT NULL,
  actor TEXT NOT NULL,
  captured_at TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  client_capture_id TEXT UNIQUE
) STRICT;
CREATE TABLE original (
  item_id TEXT PRIMARY KEY REFERENCES item(id) ON DELETE CASCADE,
  text TEXT,
  artifact_digest TEXT,
  media_type TEXT NOT NULL,
  byte_size INTEGER NOT NULL,
  CHECK ((text IS NULL) <> (artifact_digest IS NULL))
) STRICT;
CREATE INDEX original_by_digest ON original(artifact_digest);
CREATE TRIGGER original_is_immutable BEFORE UPDATE ON original
BEGIN SELECT RAISE(ABORT, 'an original is never edited (DR-1)'); END;
CREATE TABLE change (
  id TEXT PRIMARY KEY,
  at TEXT NOT NULL,
  actor TEXT NOT NULL,
  op TEXT NOT NULL,
  item_id TEXT NOT NULL,
  mechanism TEXT NOT NULL CHECK (mechanism IN ('code','judgement')),
  proposal_id TEXT,
  digest TEXT
) STRICT;
CREATE INDEX change_by_item ON change(item_id);
