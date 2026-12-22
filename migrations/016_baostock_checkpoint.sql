CREATE TABLE baostock_history_task (
    security_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('TAIL', 'HOURLY_WARMUP')),
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'RETRY', 'DONE', 'PARTIAL', 'UNAVAILABLE', 'FAILED', 'EXPIRED')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    updated_at TEXT,
    first_bar_end TEXT,
    last_bar_end TEXT,
    available_intervals INTEGER NOT NULL DEFAULT 0,
    expected_intervals INTEGER NOT NULL,
    reason TEXT,
    PRIMARY KEY (security_id, kind, start_date, end_date)
);
CREATE INDEX ix_baostock_history_due
    ON baostock_history_task (kind DESC, end_date DESC, security_id)
    WHERE status IN ('PENDING', 'RETRY');

CREATE TABLE baostock_history_quota (
    provider_day TEXT PRIMARY KEY,
    reserved_requests INTEGER NOT NULL DEFAULT 0,
    pause_until TEXT,
    pause_reason TEXT,
    consecutive_errors INTEGER NOT NULL DEFAULT 0
);
