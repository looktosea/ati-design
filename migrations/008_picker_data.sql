CREATE TABLE IF NOT EXISTS picker_data_snapshot (
 data_snapshot_id TEXT PRIMARY KEY, decision_cutoff TEXT NOT NULL, mode TEXT NOT NULL,
 scope_id TEXT, quality_status TEXT NOT NULL, quality_reasons TEXT NOT NULL DEFAULT '[]',
 source_batch_ids TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS picker_bar (
 security_id TEXT NOT NULL, timeframe TEXT NOT NULL, bar_start TEXT NOT NULL, bar_end TEXT,
 event_time TEXT NOT NULL, received_at TEXT NOT NULL, decision_cutoff TEXT NOT NULL,
 source TEXT NOT NULL, is_complete INTEGER NOT NULL, price_basis TEXT NOT NULL DEFAULT 'RAW', payload_json TEXT NOT NULL,
 PRIMARY KEY(security_id,timeframe,bar_start,source,price_basis)
);
CREATE TABLE IF NOT EXISTS picker_identity (
 security_id TEXT NOT NULL, valid_from TEXT NOT NULL, valid_to TEXT, event_time TEXT NOT NULL,
 received_at TEXT NOT NULL, source TEXT NOT NULL, payload_json TEXT NOT NULL,
 PRIMARY KEY(security_id,valid_from,source)
);
CREATE TABLE IF NOT EXISTS picker_corporate_action (
 security_id TEXT NOT NULL, ex_date TEXT NOT NULL, event_time TEXT NOT NULL, received_at TEXT NOT NULL,
 source TEXT NOT NULL, payload_json TEXT NOT NULL, PRIMARY KEY(security_id,ex_date,source)
);
CREATE TABLE IF NOT EXISTS picker_publication (
 publication_id TEXT PRIMARY KEY, data_snapshot_id TEXT NOT NULL, decision_cutoff TEXT NOT NULL,
 published_at TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_picker_bar_asof ON picker_bar(security_id,timeframe,event_time,received_at);
