CREATE TABLE IF NOT EXISTS recommendation_run (
    publication_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK (mode IN ('LIVE', 'REPLAY')),
    decision_cutoff TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    published_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('VALID', 'NO_CANDIDATE', 'BLOCKED')),
    payload_json TEXT NOT NULL,
    UNIQUE (mode, decision_cutoff)
);

CREATE INDEX IF NOT EXISTS ix_recommendation_today
    ON recommendation_run (mode, trade_date, decision_cutoff DESC);

CREATE TABLE IF NOT EXISTS recommendation_pick (
    publication_id TEXT NOT NULL REFERENCES recommendation_run(publication_id),
    strategy_id TEXT NOT NULL CHECK (strategy_id IN ('TR', 'BR', 'OR', 'DV')),
    rank INTEGER NOT NULL CHECK (rank BETWEEN 1 AND 3),
    security_id TEXT NOT NULL,
    name TEXT,
    PRIMARY KEY (publication_id, strategy_id, security_id),
    UNIQUE (publication_id, strategy_id, rank)
);

CREATE INDEX IF NOT EXISTS ix_recommendation_security
    ON recommendation_pick (security_id, publication_id);
