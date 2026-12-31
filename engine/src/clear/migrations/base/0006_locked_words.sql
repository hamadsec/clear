-- Word search over locked text (Phase 4, FR-11.4): filled only in locked.db, by the api, in the
-- same transaction as the capture or the retract. In holdings both tables stay empty. Tokens
-- only (contentless): the text itself stays in `original`.
CREATE VIRTUAL TABLE locked_words USING fts5(text, content='', contentless_delete=1,
  tokenize='unicode61 remove_diacritics 0');
CREATE TABLE locked_words_item (rowid INTEGER PRIMARY KEY, item_id TEXT NOT NULL UNIQUE
  REFERENCES item(id) ON DELETE CASCADE) STRICT;
