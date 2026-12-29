CREATE TABLE IF NOT EXISTS picker_bse_reference (
    security_id TEXT NOT NULL CHECK (security_id GLOB '[0-9][0-9][0-9][0-9][0-9][0-9].BJ'),
    trade_date TEXT NOT NULL,
    event_time TEXT NOT NULL,
    received_at TEXT NOT NULL,
    source_batch_id TEXT NOT NULL REFERENCES source_batch(batch_id),
    limit_up REAL,
    limit_down REAL,
    limit_status TEXT NOT NULL CHECK (limit_status IN ('VERIFIED','NO_BILATERAL_LIMIT','NOT_APPLICABLE','UNVERIFIED')),
    suspension_flag TEXT NOT NULL CHECK (suspension_flag IN ('F','T','H')),
    reference_status TEXT NOT NULL CHECK (reference_status IN ('N','Y','D','I','F')),
    listed_date TEXT,
    CHECK ((limit_status != 'VERIFIED' AND limit_up IS NULL AND limit_down IS NULL)
        OR (limit_status = 'VERIFIED' AND limit_up IS NOT NULL AND limit_down IS NOT NULL
            AND 0 < limit_down AND limit_down < limit_up)),
    PRIMARY KEY(trade_date,security_id,received_at)
) WITHOUT ROWID;
