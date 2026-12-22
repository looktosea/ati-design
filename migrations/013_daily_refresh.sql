CREATE TABLE IF NOT EXISTS picker_daily_observation (
    kind TEXT NOT NULL CHECK(kind IN ('STOCK', 'INDEX')),
    security_id TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    received_at TEXT NOT NULL,
    source_batch_id TEXT NOT NULL REFERENCES source_batch(batch_id),
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    prev_close REAL,
    volume_shares REAL,
    turnover_cny REAL,
    PRIMARY KEY(kind, security_id, trade_date, received_at, source_batch_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_picker_daily_observation_date
    ON picker_daily_observation(kind, trade_date, security_id);
