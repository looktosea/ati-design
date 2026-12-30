from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from ati.data.asof import SHANGHAI, eligible, timestamp
from ati.data.baostock_backfill import _prune_after_backfill, run_worker
from ati.data.baostock_history import MinuteProviderError, SOURCE, baostock_session_lock
from ati.data.minute_refresh import BAOSTOCK_ROLLUP_SOURCE
from ati.data.snapshot import _bars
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
        self.assertEqual(tuple(row), ("RETRY", "CURRENT_SESSION_NOT_YET_COMPLETE", timestamp(NOW.replace(minute=45)).isoformat()))
        before = NOW.replace(hour=19)
        previous = self.run_test_worker(Archive(before), symbols=CODES[1:2], max_requests=1,
                                        clock=lambda: before)
        self.assertEqual(previous["target_session"], "2026-12-21")

    def test_restriction_survives_midnight_and_repeat_extends_next_attempt(self):
        archive = Archive()
        def restricted(*args):
            archive.calls.append("restricted")
            raise MinuteProviderError("BAOSTOCK_QUERY_10001011")
        archive.historical_bars = restricted
        first = self.run_test_worker(archive)
        self.assertEqual(first["reason"], "BAOSTOCK_QUERY_10001011")
        self.assertEqual(first["quota"]["reserved_requests"], 3)
        self.assertEqual(first["connection"]["RESTRICTION"]["pause_until"],
                         timestamp(NOW + timedelta(hours=6)).isoformat())

        midnight = NOW + timedelta(hours=4)
        second = self.run_test_worker(archive, clock=lambda: midnight)
        self.assertEqual(second["reason"], "BAOSTOCK_QUERY_10001011")
        self.assertEqual(archive.calls, ["restricted"])
        self.assertEqual(second["quota"]["reserved_requests"], 0)

        after = NOW + timedelta(hours=6, minutes=1)
        repeated = self.run_test_worker(archive, clock=lambda: after)
        self.assertEqual(repeated["connection"]["RESTRICTION"]["pause_until"],
                         timestamp(after + timedelta(hours=12)).isoformat())
        self.assertEqual(repeated["connection"]["RESTRICTION"]["occurrences"], 2)
        later = after + timedelta(hours=12, minutes=1)
        paused = self.run_test_worker(archive, clock=lambda: later - timedelta(minutes=2), allow_market_hours=True)
        self.assertEqual(paused["reason"], "BAOSTOCK_QUERY_10001011")
        self.assertEqual(archive.calls, ["restricted", "restricted"])
        resumed = self.run_test_worker(Archive(later), clock=lambda: later, allow_market_hours=True, max_requests=1)
        self.assertEqual(resumed["this_run"]["done"], 1)
        self.assertEqual(resumed["connection"]["RESTRICTION"]["occurrences"], 2)

    def test_transient_network_backoff_progression_and_success_reset(self):
        archive = Archive()
        def disconnected(*args):
            archive.calls.append("network")
            raise MinuteProviderError("BAOSTOCK_QUERY_10002007")
        archive.historical_bars = disconnected
        now = NOW
        for number, seconds in enumerate((30, 120, 300, 900, 3600, 3600), 1):
            failed = self.run_test_worker(archive, clock=lambda: now)
            state = failed["connection"]["NETWORK"]
            self.assertEqual(state["occurrences"], number)
            self.assertEqual(state["pause_until"], timestamp(now + timedelta(seconds=seconds)).isoformat())
            held = self.run_test_worker(archive, clock=lambda: now + timedelta(seconds=seconds-1))
            self.assertEqual(held["reason"], "BAOSTOCK_QUERY_10002007")
            self.assertEqual(len(archive.calls), number)
            now += timedelta(seconds=seconds)
        successful = self.run_test_worker(Archive(now), clock=lambda: now, max_requests=1)
        self.assertNotIn("NETWORK", successful["connection"])
        again = self.run_test_worker(archive, clock=lambda: now)
        self.assertEqual(again["connection"]["NETWORK"]["pause_until"],
                         timestamp(now + timedelta(seconds=30)).isoformat())

    def test_local_daily_cap_skips_network_until_new_provider_day(self):
        with self.store.conn:
            self.store.conn.execute("""
                INSERT INTO baostock_history_quota(provider_day,reserved_requests)
                VALUES ('2026-12-22',9)
            """)
        archive = Archive()
        result = self.run_test_worker(archive, daily_limit=10)
        self.assertEqual(result["reason"], "LOCAL_DAILY_LIMIT")
        self.assertEqual(result["quota"]["reserved_requests"], 9)
        self.assertEqual(archive.calls, [])
        tomorrow = NOW + timedelta(days=1)
        resumed = self.run_test_worker(Archive(tomorrow), daily_limit=10,
                                       clock=lambda: tomorrow, max_requests=1)
        self.assertEqual(resumed["this_run"]["done"], 1)
        self.assertEqual(resumed["quota"]["provider_day"], "2026-12-23")
        self.assertEqual(resumed["quota"]["reserved_requests"], 3)

    def test_completed_automatic_plan_skips_roster_reload(self):
        archive = Archive()
        with patch("ati.data.baostock_backfill._equity_symbols", return_value=CODES[:1]) as read_roster:
            completed = self.run_test_worker(archive, symbols=None)
            idle = self.run_test_worker(archive, symbols=None)
        self.assertEqual(completed["status"], "SUCCESS")
        self.assertEqual(idle, {"status": "SKIPPED", "reason": "NO_DUE_HISTORY_TASKS", "target_session": "2026-12-22"})
        self.assertEqual(read_roster.call_count, 1)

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


    def test_pruning_keeps_pace_with_more_than_one_batch_of_inserts(self):
        expired = "2026-12-01T01:30:00+00:00"
        retained = "2026-12-21T01:30:00+00:00"
        with self.store.conn:
            self.store.conn.executemany("""
                INSERT INTO picker_bar (security_id,timeframe,bar_start,bar_end,source,price_basis,
                    received_at,event_time,decision_cutoff,is_complete,payload_json)
                VALUES (?,'5m',?,?,?,'RAW',?,?,?,1,'{}')
            """, [(f"{index:06d}.SH", expired, expired, SOURCE, expired, expired, expired)
                  for index in range(5005)]
                 + [("600000.SH", retained, retained, SOURCE, retained, retained, retained)])
        self.assertEqual(_prune_after_backfill(self.store, 6000, now=NOW)["5m"], 5005)
        remaining = self.store.conn.execute("SELECT bar_start FROM picker_bar").fetchall()
        self.assertEqual([row[0] for row in remaining], [retained])

    def test_new_day_after_017_upgrade_only_pulls_increment_and_never_backdates_availability(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        legacy = directory / "migrations"
        legacy.mkdir()
        for source in Path("migrations").glob("*.sql"):
            if source.name[:3] <= "017":
                copy2(source, legacy / source.name)
        store = self.enterContext(closing(Store(f"sqlite:///{directory}/legacy.db")))
        store.migrate(legacy)
        store.insert_calendar_rows(["2026-12-04", "2026-12-21", "2026-12-22", "2026-12-23"], None)
        with store.conn:
            store.conn.executemany("""
                INSERT INTO baostock_history_task
                    (security_id,kind,start_date,end_date,status,expected_intervals,available_intervals)
                VALUES (?,?,?,?,'DONE',?,?)
            """, [(CODES[0], "TAIL", "2026-12-21", "2026-12-22", 96, 96),
                  (CODES[0], "HOURLY_WARMUP", "2026-12-04", "2026-12-04", 4, 4)])
        store.migrate()
        receipt = NOW + timedelta(days=1)
        feed = Archive(receipt)
        result = run_worker(store, feed, symbols=CODES[:1], clock=lambda: receipt)
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(feed.calls, [(CODES[0], 5, receipt.date(), receipt.date())])

        before = _bars(store.conn, CODES[0], receipt.date(), receipt.replace(hour=14, minute=50))
        self.assertEqual([len(before[f"bars_{frame}"]) for frame in ("5m", "15m", "60m")], [0, 0, 0])
        after = _bars(store.conn, CODES[0], receipt.date(), receipt)
        self.assertEqual([len(after[f"bars_{frame}"]) for frame in ("5m", "15m", "60m")], [48, 16, 4])


    def test_low_space_prunes_only_expired_collector_bars_and_keeps_wal_margin(self):
        expired = "2026-12-01T01:30:00+00:00"
        recent = "2026-12-21T01:30:00+00:00"
        with self.store.conn:
            self.store.conn.executemany("""
                INSERT INTO picker_bar (security_id,timeframe,bar_start,bar_end,source,price_basis,
                    received_at,event_time,decision_cutoff,is_complete,payload_json)
                VALUES ('600000.SH','5m',?,?,?,'RAW',?,?,?,1,'{}')
            """, [(when, when, source, when, when, when)
                  for when, source in [(expired, SOURCE), (expired, "astock"), (recent, SOURCE)]])
        mib = 1024 * 1024
        with patch.dict("os.environ", {"ATI_MINUTE_MIN_FREE_MIB": "3072"}):
            with patch("ati.data.minute_refresh.shutil.disk_usage", return_value=SimpleNamespace(free=255*mib)):
                self.assertEqual(_prune_after_backfill(self.store, 0, now=NOW, low_space=True), {})
            with patch("ati.data.minute_refresh.shutil.disk_usage", return_value=SimpleNamespace(free=1024*mib)):
                feed = Archive()
                self.assertEqual(self.run_test_worker(feed)["reason"], "MINUTE_STORAGE_LOW")
                self.assertEqual(feed.calls, [])
                self.assertEqual(_prune_after_backfill(self.store, 0, now=NOW, low_space=True)["5m"], 1)
        remaining = self.store.conn.execute("SELECT bar_start,source FROM picker_bar").fetchall()
        self.assertEqual({tuple(row) for row in remaining}, {(expired, "astock"), (recent, SOURCE)})


class BaoStockRepairTests(TestCase):
    def setUp(self):
        from ati.data.baostock_repair import run_repair
        self.run_repair = run_repair
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", {"ATI_BAOSTOCK_LOCK": f"{directory}/repair.lock"}))
        self.enterContext(patch("ati.data.baostock_backfill.sleep"))
        self.store = self.enterContext(closing(Store(f"sqlite:///{directory}/repair.db")))
        self.store.migrate()
        self.day = NOW.date()
        self.clock = NOW + timedelta(days=1)
        self.store.insert_calendar_rows([self.day.isoformat()], None)
        self.sid = CODES[0]
        self.archive = Archive(self.clock - timedelta(seconds=1))

    def seed(self, *, daily_volume=1000, missing_label="14:35:00"):
        from ati.data.ingest import _bar, _common
        from ati.data.minute_refresh import _bar_end, _normalize, _store_batch

        rows, _ = Archive().historical_bars(self.sid, 5, self.day, self.day, 5)
        bars = [_normalize(row, 5, _bar_end(row), NOW, SOURCE) for row in rows
                if not row["time"].endswith(missing_label)]
        close = NOW.replace(hour=15, minute=0)
        bars.append(_bar(_common({
            "security_id": self.sid, "source": "test-daily", "timeframe": "1d", "is_complete": True,
            "bar_start": close.replace(hour=9, minute=30).isoformat(), "bar_end": close.isoformat(),
            "event_time": close.isoformat(), "received_at": NOW.isoformat(),
            "open": 10, "high": 10.1, "low": 9.9, "close": 10,
            "volume_shares": daily_volume, "turnover_cny": daily_volume * 10,
        }, NOW)))
        _store_batch(self.store.conn, bars)

    def repair(self, **options):
        return self.run_repair(self.store, self.archive, day=self.day, symbols=[self.sid],
                               clock=lambda: self.clock, **options)

    def test_repairs_only_missing_native_windows_with_real_receipt_and_idempotently(self):
        self.seed()
        result = self.repair()
        self.assertEqual(result["this_run"]["inserted"], 2)
        self.assertEqual(result["quota"]["reserved_requests"], 4)
        self.assertEqual([call[1] for call in self.archive.calls], [15, 60])
        bars = list(self.store.conn.execute("""
            SELECT timeframe, bar_end, received_at, source FROM picker_bar
            WHERE timeframe IN ('15m', '60m') ORDER BY timeframe
        """))
        self.assertEqual([tuple(row) for row in bars], [
            ("15m", timestamp(NOW.replace(hour=14, minute=45)).isoformat(), timestamp(self.archive.receipt).isoformat(), SOURCE),
            ("60m", timestamp(NOW.replace(hour=15, minute=0)).isoformat(), timestamp(self.archive.receipt).isoformat(), SOURCE),
        ])
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM picker_bar WHERE timeframe='5m'").fetchone()[0], 47)
        self.assertEqual(self.repair()["this_run"], {})
        self.assertEqual(len(self.archive.calls), 2)

    def test_skips_zero_daily_trade_and_quarantines_inconsistent_native_response(self):
        self.seed(daily_volume=0)
        self.assertEqual(self.repair()["this_run"], {})
        self.assertEqual(self.archive.calls, [])
        self.store.conn.execute("DELETE FROM picker_bar")
        self.store.conn.commit()
        self.seed()

        original = self.archive.historical_bars
        def query(*args):
            rows, receipt = original(*args)
            if args[1] == 15:
                for row in rows:
                    row["amount"] = 5000
            return rows, receipt

        self.archive.historical_bars = query
        first = self.repair(max_requests=1)
        self.assertEqual(first["reason"], "INVOCATION_REQUEST_LIMIT")
        self.assertEqual(first["this_run"]["unfilled_windows"], 1)
        self.assertEqual(first["last_completed"], self.sid + ":15")
        second = self.repair(start_after=first["last_completed"])
        self.assertEqual(second["this_run"]["inserted"], 1)
        self.assertEqual([call[1] for call in self.archive.calls], [15, 60])

    def test_uses_shared_restriction_cooldown(self):
        self.seed()
        def restricted(*args):
            raise MinuteProviderError("BAOSTOCK_QUERY_10001011")
        self.archive.historical_bars = restricted
        first = self.repair()
        self.assertEqual(first["reason"], "BAOSTOCK_QUERY_10001011")
        self.assertIsNone(first["last_completed"])
        self.clock += timedelta(hours=4)
        self.archive = Archive()
        second = self.repair()
        self.assertEqual(second["reason"], first["reason"])
        self.assertEqual(self.archive.calls, [])
