CREATE TABLE IF NOT EXISTS strategy_policy (
 policy_id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
 factor_version TEXT, parameter_hash TEXT, config_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
 effective_at TEXT, approved_by TEXT, approved_at TEXT, approval_note TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS strategy_run (
 run_id TEXT PRIMARY KEY, policy_id TEXT, mode TEXT NOT NULL, data_snapshot_id TEXT,
 decision_cutoff TEXT NOT NULL, market_state TEXT, quality TEXT, status TEXT NOT NULL,
 result_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS candidate_gate_result (
 run_id TEXT NOT NULL, security_id TEXT NOT NULL, strategy_id TEXT NOT NULL,
 eligible INTEGER NOT NULL, failure_reasons_json TEXT NOT NULL DEFAULT '[]', evidence_json TEXT NOT NULL DEFAULT '{}',
 PRIMARY KEY(run_id,security_id,strategy_id)
);
CREATE TABLE IF NOT EXISTS candidate_score_component (
 run_id TEXT NOT NULL, security_id TEXT NOT NULL, strategy_id TEXT NOT NULL,
 component TEXT NOT NULL, raw_value REAL, normalized_value REAL, weight REAL, contribution REAL,
 PRIMARY KEY(run_id,security_id,strategy_id,component)
);
CREATE TABLE IF NOT EXISTS strategy_signal (
 signal_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, security_id TEXT NOT NULL, strategy_id TEXT NOT NULL,
 strategy_version TEXT, factor_version TEXT, parameter_hash TEXT, decision_cutoff TEXT NOT NULL,
 status TEXT NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS manual_review (
 review_id TEXT PRIMARY KEY, publication_id TEXT, security_id TEXT, reviewer TEXT NOT NULL,
 decision TEXT NOT NULL, note TEXT, reason_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS factor_experiment (
 experiment_id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, config_json TEXT NOT NULL,
 data_snapshot_id TEXT, train_start TEXT, train_end TEXT, test_start TEXT, test_end TEXT,
 metrics_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'CREATED', created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_strategy_run_cutoff ON strategy_run(decision_cutoff);
CREATE INDEX IF NOT EXISTS ix_manual_review_pub ON manual_review(publication_id);
