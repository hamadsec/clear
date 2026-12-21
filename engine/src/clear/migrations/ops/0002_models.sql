-- Model calls, the catalog of models each key's account allows, and each key's state.
-- Identifiers, model names, costs and outcomes only: never content.
CREATE TABLE model_call (
  id TEXT PRIMARY KEY, at TEXT NOT NULL,
  point TEXT NOT NULL CHECK (point IN ('derive','choose','read','transcribe','embed')),
  key_slot TEXT NOT NULL, model TEXT NOT NULL, provider TEXT, item_id TEXT,
  outcome TEXT NOT NULL CHECK (outcome IN ('ok','failed','refused','not_sent')),
  error_class TEXT, cost_usd REAL NOT NULL,
  cost_basis TEXT NOT NULL CHECK (cost_basis IN ('reported','estimated','none')),
  seconds REAL NOT NULL, prompt_tokens INTEGER, completion_tokens INTEGER
) STRICT;
CREATE INDEX model_call_by_at ON model_call(at);
CREATE TABLE model_catalog (
  key_slot TEXT NOT NULL, model TEXT NOT NULL,
  prompt_usd REAL, completion_usd REAL,      -- per token, as listed for this key's account
  input_modalities TEXT NOT NULL,            -- JSON list
  structured_outputs INTEGER NOT NULL CHECK (structured_outputs IN (0,1)),
  fetched_at TEXT NOT NULL, PRIMARY KEY (key_slot, model)
) STRICT;
CREATE TABLE key_status (
  key_slot TEXT PRIMARY KEY,
  state TEXT NOT NULL CHECK (state IN ('absent','ok','invalid','out_of_credit','unreachable')),
  checked_at TEXT NOT NULL
) STRICT;
-- Items recorded before this moment are held until the owner queues them (D4). Written once,
-- in the six-digit form item.recorded_at uses, so string comparison is exact.
INSERT OR IGNORE INTO setting (key, value)
  VALUES ('interpret.from', json_quote(strftime('%Y-%m-%dT%H:%M:%f000Z', 'now')));
