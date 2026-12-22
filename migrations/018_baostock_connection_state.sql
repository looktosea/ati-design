CREATE TABLE baostock_connection_state (
    kind TEXT PRIMARY KEY CHECK (kind IN ('NETWORK', 'RESTRICTION')),
    pause_until TEXT NOT NULL,
    reason TEXT NOT NULL,
    occurrences INTEGER NOT NULL,
    restriction_year INTEGER
);

-- Preserve recorded restrictions. The old daily checkpoint had no exact
-- restriction start time, so use a conservative release if it may be active.
WITH latest AS (
    SELECT provider_day, pause_until, pause_reason
    FROM baostock_history_quota
    WHERE pause_reason LIKE '%_10001011'
    ORDER BY provider_day DESC LIMIT 1
), history AS (
    SELECT latest.*, (
        SELECT COUNT(*) FROM baostock_history_quota
        WHERE pause_reason LIKE '%_10001011'
          AND SUBSTR(provider_day,1,4) = SUBSTR(latest.provider_day,1,4)
    ) AS occurrences
    FROM latest
)
INSERT INTO baostock_connection_state
    (kind, pause_until, reason, occurrences, restriction_year)
SELECT 'RESTRICTION', CASE
        WHEN julianday(pause_until) > julianday('now', printf('-%d hours', 6 * occurrences))
        THEN strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now', printf('+%d hours', 6 * occurrences))
        ELSE pause_until
       END, pause_reason, occurrences, CAST(SUBSTR(provider_day,1,4) AS INTEGER)
FROM history WHERE pause_until IS NOT NULL;

CREATE TABLE baostock_plan_checkpoint (
    scope TEXT PRIMARY KEY,
    target_session TEXT NOT NULL
);
