from contextlib import closing
from datetime import datetime, timedelta
import json
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ati.data.asof import SHANGHAI, eligible
from ati.data.baostock_backfill import run_worker
from ati.data.baostock_history import MinuteProviderError, SOURCE, baostock_session_lock
from ati.data.minute_refresh import BAOSTOCK_ROLLUP_SOURCE
from ati.db.store import Store

NOW = datetime.fromisoformat("2026-12-22T20:30:00+08:00")
CODES = ["000001.SZ", "600000.SH", "920163.BJ"]


class Archive:
    def __init__(self, receipt=NOW):
        self.receipt = receipt
        self.calls = []

    def historical_bars(self, symbol, minutes, start, end, timeout):
        self.calls.append((symbol, minutes, start, end))
        terminal = datetime.combine(start, datetime.min.time(), SHANGHAI)
        return [{"ts_code": symbol, "time": (terminal + timedelta(days=day, minutes=first + offset)).strftime("%Y-%m-%d %H:%M:%S"),
                 "open": 10, "close": 10, "high": 10.1, "low": 9.9, "vol": 1000, "amount": 10_000}
                for day in range((end-start).days + 1)
                for first in (570, 780) for offset in range(minutes, 121, minutes)], self.receipt


class BaoStockWorkerTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", {"ATI_BAOSTOCK_LOCK": f"{directory}/global.lock"}))
        self.store = self.enterContext(closing(Store(f"sqlite:///{directory}/specific.db")))
        self.store.migrate()
        self.store.insert_calendar_rows(["2026-12-04", "2026-12-21", "2026-12-22"], None)

    def run_test_worker(self, client, **kwargs):
        with patch("ati.data.baostock_backfill.sleep"):
            return run_worker(self.store, client, **({"symbols": CODES, "clock": lambda: NOW} | kwargs))

    def test_completed_after_close_task_resumes_and_rolls_up_genuine_five_minute_bars(self):
        archive = Archive()
        first = self.run_test_worker(archive, max_requests=1)
        self.assertEqual(first["target_session"], "2026-12-22")
        self.assertEqual(first["unsupported_bj"], 1)
        self.assertEqual(first["this_run"]["inserted"], 104)
        self.assertEqual(first["quota"]["reserved_requests"], 3)
        second = self.run_test_worker(archive, max_requests=7)
        self.assertEqual(second["status"], "SUCCESS")
        self.assertEqual(second["pending_tasks"], 0)
        self.assertEqual(len(archive.calls), 4)
        self.assertEqual([entry[1] for entry in archive.calls], [5, 5, 60, 60])
        self.assertEqual(second["latest_tail"]["SH"]["available_intervals"], 48)
        result = self.run_test_worker(archive)
        self.assertEqual(result["this_run"], {})
        self.assertEqual(len(archive.calls), 4)

        derived = self.store.conn.execute("""
            SELECT payload_json FROM picker_bar WHERE source=? ORDER BY bar_end LIMIT 1
        """, (BAOSTOCK_ROLLUP_SOURCE,)).fetchone()
        bar = json.loads(derived[0])
        self.assertEqual(bar["volume_shares"], 12_000)
        self.assertEqual(bar["turnover_cny"], 120_000)
        self.assertFalse(eligible(bar, NOW - timedelta(seconds=1)))
        self.assertTrue(eligible(bar, NOW))
        self.assertEqual(self.store.conn.execute(
            "SELECT COUNT(*) FROM picker_bar WHERE source=? AND timeframe='5m'", (SOURCE,)).fetchone()[0], 192)

    def test_after_close_without_current_bars_retries_and_before_release_uses_prior(self):
        current = Archive()
        current.historical_bars = lambda *args: ([], NOW)
        first = self.run_test_worker(current, symbols=CODES[:1], max_requests=1)
        self.assertEqual(first["latest_tail_session"], "2026-12-22")
        self.assertEqual(first["this_run"]["unavailable"], 1)
        row = self.store.conn.execute(
            "SELECT status,reason,next_attempt_at FROM baostock_history_task WHERE kind='TAIL' AND start_date = end_date"
        ).fetchone()
        self.assertEqual(tuple(row), ("RETRY", "CURRENT_SESSION_NOT_YET_COMPLETE", NOW.astimezone(SHANGHAI).replace(minute=45).isoformat()))
        before = NOW.replace(hour=19)
        previous = self.run_test_worker(Archive(before), symbols=CODES[1:2], max_requests=1,
                                        clock=lambda: before)
        self.assertEqual(previous["target_session"], "2026-12-21")

    def test_provider_restriction_stops_network_calls_for_today_and_quota_survives_restarts(self):
        archive = Archive()
        def restricted(*args):
            archive.calls.append("restricted")
            raise MinuteProviderError("BAOSTOCK_QUERY_10001011")
        archive.historical_bars = restricted
        first = self.run_test_worker(archive)
        self.assertEqual(first["reason"], "BAOSTOCK_QUERY_10001011")
        self.assertEqual(first["quota"]["reserved_requests"], 3)
        self.assertEqual(first["quota"]["pause_until"], "2026-12-22T16:00:00+00:00")
        second = self.run_test_worker(archive)
        self.assertEqual(second["reason"], "BAOSTOCK_QUERY_10001011")
        self.assertEqual(archive.calls, ["restricted"])
        self.assertEqual(second["quota"]["reserved_requests"], 3)

        tomorrow = NOW + timedelta(days=1)
        resumed = self.run_test_worker(Archive(tomorrow), clock=lambda: tomorrow, max_requests=1)
        self.assertEqual(resumed["quota"]["reserved_requests"], 3)
        self.assertEqual(resumed["quota"]["provider_day"], "2026-12-23")
        self.assertEqual(resumed["this_run"]["done"], 1)

    def test_market_hours_do_not_start_a_worker(self):
        archive = Archive()
        run = self.run_test_worker(archive, clock=lambda: NOW.replace(hour=14))
        self.assertEqual(run, {"status": "SKIPPED", "reason": "MARKET_HOURS"})
        self.assertEqual(archive.calls, [])


    def test_upgrades_initial_one_day_tasks_without_refetching_completed_dates(self):
        self.store.insert_calendar_rows(["2026-12-18"], None)
        with self.store.conn:
            self.store.conn.executemany("""
                INSERT INTO baostock_history_task (security_id,kind,start_date,end_date,status,expected_intervals)
                VALUES (?,'TAIL','2026-12-22','2026-12-22',?,48)
            """, [(CODES[0], "PENDING"), (CODES[1], "DONE")])
        client = Archive()
        results = self.run_test_worker(client, max_requests=2, gap=.25)
        date_ranges = [(code, minutes, first.isoformat(), last.isoformat())
                       for code, minutes, first, last in client.calls]
        self.assertEqual(date_ranges, [
            (CODES[0], 5, "2026-12-18", "2026-12-22"),
            (CODES[1], 5, "2026-12-18", "2026-12-21"),
        ])
        pending_old = self.store.conn.execute("""
            SELECT status,reason FROM baostock_history_task WHERE security_id=? AND start_date='2026-12-22'
        """, (CODES[0],)).fetchone()
        self.assertEqual(tuple(pending_old), ("EXPIRED", "SUPERSEDED_BY_WINDOW"))
        self.assertEqual(results["latest_tail"]["SZ"]["available_intervals"], 48)

    def test_lock_includes_provider_logout(self):
        archive = Archive()
        accessed_during_logout = []
        def close():
            with baostock_session_lock() as locked:
                accessed_during_logout.append(locked)
        archive.close = close
        with baostock_session_lock() as locked:
            self.assertTrue(locked)
            result = self.run_test_worker(archive)
            self.assertEqual(result, {"status": "SKIPPED", "reason": "BAOSTOCK_WORKER_ALREADY_RUNNING"})
            self.assertEqual(archive.calls, [])
        self.run_test_worker(archive, max_requests=1)
        self.assertEqual(accessed_during_logout, [False])
