CREATE TABLE IF NOT EXISTS picker_daily_checkpoint (
    kind TEXT NOT NULL CHECK(kind IN ('STOCK', 'INDEX')),
    security_id TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    source_batch_id TEXT NOT NULL REFERENCES source_batch(batch_id),
    PRIMARY KEY(kind, security_id)
) WITHOUT ROWID;
