-- Phase 5. Part 1, Task 4: the reminder's two settings (NFR-8.6). Only these are settings; the
-- notice window and the kinds are fixed in code (SRS section 14). Part 2, Task 5, adds the
-- devices and what was sent to this file before the release.
INSERT OR IGNORE INTO setting (key, value) VALUES ('remind.on', 'false');     -- off until the owner turns it on
INSERT OR IGNORE INTO setting (key, value) VALUES ('remind.time', '"08:00"'); -- D2; local, HH:MM
