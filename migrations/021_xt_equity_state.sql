CREATE TABLE IF NOT EXISTS picker_xt_equity_state (
    trade_date TEXT NOT NULL,
    security_id TEXT NOT NULL,
    event_time TEXT NOT NULL,
    received_at TEXT NOT NULL,
    phase INTEGER NOT NULL,
    trade_status TEXT NOT NULL CHECK (trade_status IN ('TRADING','SUSPENDED','NOT_CONTINUOUS')),
    source_batch_id TEXT NOT NULL REFERENCES source_batch(batch_id),
    PRIMARY KEY(trade_date, event_time, security_id, received_at)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS picker_xt_equity_limit (
    trade_date TEXT NOT NULL,
    security_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    limit_up REAL NOT NULL,
    limit_down REAL NOT NULL,
    source_batch_id TEXT NOT NULL REFERENCES source_batch(batch_id),
    CHECK (0 < limit_down AND limit_down < limit_up),
    PRIMARY KEY(trade_date, security_id, received_at)
) WITHOUT ROWID;
