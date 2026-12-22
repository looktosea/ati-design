ALTER TABLE baostock_history_task ADD COLUMN last_session_intervals INTEGER NOT NULL DEFAULT 0;
ALTER TABLE baostock_history_task ADD COLUMN last_session_first_bar_end TEXT;
ALTER TABLE baostock_history_task ADD COLUMN last_session_last_bar_end TEXT;
UPDATE baostock_history_task
SET last_session_intervals = available_intervals,
    last_session_first_bar_end = first_bar_end,
    last_session_last_bar_end = last_bar_end
WHERE kind = 'TAIL' AND start_date = end_date AND available_intervals > 0;
