-- Task 8 adds more ops tables here.
CREATE TABLE run (
    id          TEXT PRIMARY KEY,
    service     TEXT NOT NULL,
    kind        TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    result      TEXT CHECK (result IN ('ok', 'failed', 'skipped', 'nothing')),
    detail      TEXT,
    cost_usd    REAL
) STRICT;

CREATE INDEX run_by_service_kind_started ON run (service, kind, started_at);

CREATE TABLE heartbeat (
    service          TEXT PRIMARY KEY,
    at               TEXT NOT NULL,
    interval_seconds INTEGER NOT NULL,
    version          TEXT NOT NULL
) STRICT;
