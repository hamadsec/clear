-- Phase 5. Part 1, Task 4: the reminder's two settings (NFR-8.6). Only these are settings; the
-- notice window and the kinds are fixed in code (SRS section 14). Part 2, Task 5, below: the
-- devices and what was sent.
INSERT OR IGNORE INTO setting (key, value) VALUES ('remind.on', 'false');     -- off until the owner turns it on
INSERT OR IGNORE INTO setting (key, value) VALUES ('remind.time', '"08:00"'); -- D2; local, HH:MM
-- Part 2, Task 5: devices and what was sent. No item content; no endpoint in any log.
CREATE TABLE push_subscription (
  id TEXT PRIMARY KEY, endpoint TEXT NOT NULL UNIQUE, p256dh TEXT NOT NULL, auth TEXT NOT NULL,
  created_at TEXT NOT NULL, last_ok_at TEXT, last_status INTEGER, failures INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE TABLE notice (
  id TEXT PRIMARY KEY, at TEXT NOT NULL, local_day TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('daily','test')),
  outcome TEXT NOT NULL CHECK (outcome IN ('wanted','sent','nothing','off','skipped','failed')),
  reason TEXT, action_ids TEXT NOT NULL DEFAULT '[]',     -- JSON list of holdings ids, never text
  sent INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE UNIQUE INDEX one_daily_notice_a_day ON notice(local_day) WHERE kind = 'daily';   -- FR-7.3
