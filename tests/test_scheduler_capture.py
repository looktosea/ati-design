from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ati.cli import main
from ati.config import load_settings
from ati.db.store import Store
from ati.scheduler import _capture_slot, run_due

SHANGHAI = ZoneInfo("Asia/Shanghai")


def local(hour, minute, second=0):
    return datetime(2026, 12, 28, hour, minute, second, tzinfo=SHANGHAI)


class Clock(datetime):
    moment = local(14, 49)

    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(cls.moment.timestamp(), tz)


class SchedulerCaptureTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.url = f"sqlite:///{Path(directory.name) / 'test.db'}"
        self.store = Store(self.url)
        self.addCleanup(self.store.close)
        self.store.migrate()
        self.store.insert_calendar_rows(["2026-12-28"], None)
        self.settings = load_settings({"ATI_DATABASE_URL": self.url})
        Clock.moment = local(14, 49)
        clock = patch("ati.scheduler.datetime", Clock)
        clock.start()
        self.addCleanup(clock.stop)

    def test_exact_request_minutes_match_capture_labels(self):
        actual = {minute: _capture_slot(local(14, minute, 59)) for minute in range(60)}
        self.assertEqual({minute: slot.minute for minute, slot in actual.items() if slot},
                         {0: 0, **{minute: minute + 1 for minute in range(4, 50, 5)}})

    @patch("ati.data.szse_bse_halt.refresh_szse_halts", return_value={"status": "SUCCESS"})
    @patch("ati.scheduler.run_picker")
    @patch("ati.scheduler.collect_intraday", return_value={"status": "SUCCESS"})
    def test_capture_only_is_idempotent_and_never_runs_picker(self, capture, picker, risk):
        result = run_due(self.settings, self.store, signals=False)
        self.assertEqual([row["status"] for row in result], ["SUCCESS", "SUCCESS"])
        self.assertEqual(result[0]["scheduled_at"], local(14, 50).astimezone(timezone.utc).isoformat())
        self.assertEqual(run_due(self.settings, self.store, signals=False), [])
        capture.assert_called_once_with(self.settings, self.store, local(14, 50))
        picker.assert_not_called()
        risk.assert_called_once()

    @patch("ati.scheduler.collect_intraday")
    def test_historical_or_cross_minute_invocation_never_fills_capture(self, capture):
        Clock.moment = local(14, 50)
        self.assertEqual(run_due(self.settings, self.store, local(14, 49, 59), signals=False), [])
        self.assertEqual(run_due(self.settings, self.store, signals=False), [])
        Clock.moment = local(14, 49) + timedelta(days=1)
        self.assertEqual(run_due(self.settings, self.store, signals=False), [])
        capture.assert_not_called()

    @patch("ati.scheduler.collect_intraday")
    def test_requests_delayed_by_sqlite_claim_never_fetch_in_later_minute(self, capture):
        with patch.object(Clock, "now", side_effect=[
            local(14, 49, 59), local(14, 49, 59), local(14, 49, 59), local(14, 50, 1),
        ]):
            result = run_due(self.settings, self.store, signals=False)
        self.assertEqual(result[0]["status"], "MISSED")
        capture.assert_not_called()

    @patch("ati.data.szse_bse_halt.refresh_szse_halts", return_value={"status": "SUCCESS"})
    @patch("ati.scheduler.collect_intraday", return_value={"status": "SUCCESS"})
    def test_capture_proceeds_while_prior_signal_is_still_running(self, capture, risk):
        for minute in (30, 35, 40):
            cutoff = local(14, minute).astimezone(timezone.utc).isoformat()
            job, _ = self.store.begin_job("scheduled_picker", f"picker-signal:{cutoff}")
            self.store.finish_job(job, "BLOCKED")
        active = Event()
        release = Event()
        results = []
        expected_cutoff = local(14, 45).astimezone(timezone.utc).isoformat()

        def slow_picker(store, cutoff, mode):
            active.set()
            if not release.wait(timeout=4):
                raise RuntimeError("test timed out waiting for capture")
            self.assertEqual((cutoff, mode), (expected_cutoff, "LIVE"))
            return {"status": "VALID", "publication_id": "test", "candidates": [], "quality": {}}

        def run_slow_signal():
            with closing(Store(self.url)) as connection:
                results.extend(run_due(self.settings, connection, local(14, 45, 10), capture=False))

        with patch("ati.scheduler.run_picker", side_effect=slow_picker):
            worker = Thread(target=run_slow_signal)
            worker.start()
            try:
                self.assertTrue(active.wait(timeout=4))
                self.assertEqual(run_due(self.settings, self.store, signals=False)[0]["status"], "SUCCESS")
            finally:
                release.set()
                worker.join(timeout=4)
            self.assertFalse(worker.is_alive())
        capture.assert_called_once_with(self.settings, self.store, local(14, 50))
        self.assertEqual([(row["status"], row["cutoff"]) for row in results], [("VALID", expected_cutoff)])

    def test_cli_modes_keep_combined_default(self):
        with patch("ati.cli.load_settings", return_value=self.settings), patch(
            "ati.scheduler.run_due", return_value=[]
        ) as runner, redirect_stdout(StringIO()):
            for args, expected in [
                ([], (True, True)),
                (["--capture-only"], (True, False)),
                (["--signal-only"], (False, True)),
            ]:
                self.assertEqual(main(["schedule", *args]), 0)
                self.assertEqual(runner.call_args.kwargs, dict(zip(("capture", "signals"), expected)))

    @patch("ati.scheduler.collect_intraday")
    @patch("ati.scheduler.run_picker", return_value={
        "status": "NO_CANDIDATE", "publication_id": "test", "candidates": [], "quality": {},
    })
    def test_signal_catchup_probe_only_publishes_configured_cutoffs(self, picker, capture):
        results = run_due(self.settings, self.store, local(14, 55, 10), capture=False)
        cutoffs = [local(14, minute).astimezone(timezone.utc).isoformat()
                   for minute in (30, 35, 40, 45, 50)]
        self.assertEqual([row["cutoff"] for row in results], cutoffs)
        self.assertEqual([call.args[1] for call in picker.call_args_list], cutoffs)
        self.assertEqual(run_due(self.settings, self.store, local(15, 0, 10), capture=False), [])
        capture.assert_not_called()

    @patch("ati.scheduler.capture_sse_risk", side_effect=TimeoutError)
    @patch("ati.scheduler.collect_intraday", return_value={"status": "SUCCESS"})
    def test_sse_risk_failure_leaves_quote_capture_successful_and_bounded(self, quotes, risk):
        Clock.moment = local(14, 24, 5)
        results = run_due(self.settings, self.store, signals=False)
        self.assertEqual([(row["job"], row["status"]) for row in results],
                         [("picker_capture", "SUCCESS"), ("picker_sse_risk", "FAILED")])
        self.assertEqual(run_due(self.settings, self.store, signals=False), [])
        quotes.assert_called_once()
        risk.assert_called_once()

    @patch("ati.data.szse_bse_halt.refresh_bse_halts", return_value={"status": "SUCCESS"})
    @patch("ati.data.szse_bse_halt.refresh_szse_halts", return_value={"status": "SUCCESS"})
    @patch("ati.scheduler.collect_intraday", return_value={"status": "SUCCESS"})
    def test_suspension_sources_are_staggered_after_quote_capture(self, quote, szse, bse):
        for minute, expected in ((29, "picker_szse_halts"), (9, "picker_bse_halts")):
            Clock.moment = local(14, minute, 5)
            result = run_due(self.settings, self.store, signals=False)
            self.assertEqual([row["job"] for row in result], ["picker_capture", expected])
        day = local(14, 4, 5).date()
        szse.assert_called_once_with(self.store, day, raw_dir=self.settings.raw_data_dir)
        bse.assert_called_once_with(self.store, day, raw_dir=self.settings.raw_data_dir)
        self.assertEqual(quote.call_count, 2)
