-- Task 9 review I1: the owner's request is never overwritten by a pass already running.
-- `version` goes up by one on every write to an item's state (a counter, never a clock: the
-- Docker VM's clock can step back). The worker writes only if the row still holds the version
-- it last read or wrote, and stops the item if it does not.
ALTER TABLE interpret_state ADD COLUMN version INTEGER NOT NULL DEFAULT 0;
-- Task 9 review M2: 1 for a wait that saving the settings may end (a point switched off, a
-- model the account refuses); never for a provider's backoff.
ALTER TABLE interpret_state ADD COLUMN wait_for_settings INTEGER NOT NULL DEFAULT 0
  CHECK (wait_for_settings IN (0, 1));
