CREATE TABLE IF NOT EXISTS picker_industry_observation (
    security_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    source_batch_id TEXT NOT NULL REFERENCES source_batch(batch_id),
    index_id TEXT,
    status TEXT NOT NULL CHECK(status IN ('UNIQUE', 'UNMAPPED', 'AMBIGUOUS')),
    CHECK ((status='UNIQUE' AND index_id IS NOT NULL) OR
           (status!='UNIQUE' AND index_id IS NULL)),
    PRIMARY KEY(security_id, received_at)
) WITHOUT ROWID;
