CREATE TABLE IF NOT EXISTS picker_exchange_risk_capture (
    feed TEXT NOT NULL,
    received_at TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    source_batch_id TEXT NOT NULL REFERENCES source_batch(batch_id),
    PRIMARY KEY(feed, received_at, source_batch_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_exchange_risk_capture_day
    ON picker_exchange_risk_capture(trade_date, feed, received_at);
CREATE TABLE IF NOT EXISTS picker_exchange_risk_flag (
    feed TEXT NOT NULL,
    received_at TEXT NOT NULL,
    source_batch_id TEXT NOT NULL,
    security_id TEXT NOT NULL,
    flag TEXT NOT NULL CHECK(flag IN ('RISK_ALERT','ST','DELISTING','SUSPENDED')),
    valid_from TEXT NOT NULL,
    valid_to TEXT NOT NULL,
    PRIMARY KEY(feed, received_at, source_batch_id, security_id, flag, valid_from, valid_to),
    FOREIGN KEY(feed, received_at, source_batch_id)
        REFERENCES picker_exchange_risk_capture(feed, received_at, source_batch_id)
) WITHOUT ROWID;
