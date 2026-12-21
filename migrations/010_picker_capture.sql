CREATE TABLE IF NOT EXISTS picker_capture (
    capture_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('STOCK', 'INDEX')),
    scheduled_at TEXT NOT NULL,
    event_time TEXT,
    received_at TEXT NOT NULL,
    source_batch_id TEXT NOT NULL REFERENCES source_batch(batch_id),
    row_count INTEGER NOT NULL,
    expected_count INTEGER,
    PRIMARY KEY (capture_id, kind, source_batch_id)
);
CREATE INDEX IF NOT EXISTS ix_picker_capture_schedule ON picker_capture(scheduled_at, kind);
CREATE INDEX IF NOT EXISTS ix_picker_bar_timeframe_start ON picker_bar(timeframe, bar_start);
CREATE TABLE IF NOT EXISTS picker_quote (
    security_id TEXT NOT NULL,
    event_time TEXT NOT NULL,
    received_at TEXT NOT NULL,
    source TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY(security_id,event_time,received_at,source)
);
CREATE INDEX IF NOT EXISTS ix_picker_quote_event ON picker_quote(event_time);
