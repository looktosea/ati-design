ALTER TABLE picker_bar RENAME TO picker_bar_v1;
CREATE TABLE picker_bar (
 security_id TEXT NOT NULL, timeframe TEXT NOT NULL, bar_start TEXT NOT NULL, bar_end TEXT,
 event_time TEXT NOT NULL, received_at TEXT NOT NULL, decision_cutoff TEXT NOT NULL,
 source TEXT NOT NULL, is_complete INTEGER NOT NULL, price_basis TEXT NOT NULL DEFAULT 'RAW', payload_json TEXT NOT NULL,
 PRIMARY KEY(security_id,timeframe,bar_start,source,price_basis,received_at)
);
INSERT INTO picker_bar SELECT * FROM picker_bar_v1;
DROP TABLE picker_bar_v1;
CREATE INDEX ix_picker_bar_asof ON picker_bar(security_id,timeframe,event_time,received_at);
CREATE INDEX ix_picker_bar_timeframe_start ON picker_bar(timeframe,bar_start);

ALTER TABLE picker_identity RENAME TO picker_identity_v1;
CREATE TABLE picker_identity (
 security_id TEXT NOT NULL, valid_from TEXT NOT NULL, valid_to TEXT, event_time TEXT NOT NULL,
 received_at TEXT NOT NULL, source TEXT NOT NULL, payload_json TEXT NOT NULL,
 PRIMARY KEY(security_id,valid_from,source,received_at)
);
INSERT INTO picker_identity SELECT * FROM picker_identity_v1;
DROP TABLE picker_identity_v1;

CREATE INDEX IF NOT EXISTS ix_picker_legacy_quote_batch ON quote_snapshot(source_batch_id);
CREATE INDEX IF NOT EXISTS ix_picker_legacy_index_quote_batch ON index_quote_snapshot(source_batch_id);
