-- The reasoning effort Clear sends with each call to a model, from the account's model list
-- (0.3.1). NULL: the model takes no reasoning control, and none is sent. Filled at the next
-- catalog refresh, which runs at worker start.
ALTER TABLE model_catalog ADD COLUMN reasoning_effort TEXT
  CHECK (reasoning_effort IN ('minimal','low','medium','high','xhigh','max'));
