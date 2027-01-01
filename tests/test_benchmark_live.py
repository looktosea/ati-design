from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from ati.config import load_settings
from ati.data.asof import timestamp
from ati.data.benchmark_live import BenchmarkQuoteError, SYMBOL, capture_benchmark, parse_quote, preflight
from ati.data.snapshot import _recent_points
from ati.db.store import Store

NOW = datetime.fromisoformat("2026-12-30T14:44:05+08:00")


def tick(moment=NOW - timedelta(seconds=2), **overrides):
    return {SYMBOL: {"time": int(moment.timestamp() * 1000), "lastPrice": 4820.88,
                     "lastClose": 4825.99, **overrides}}


def authorized_provider(data=None):
    provider = mock.Mock()
    provider.get_instrument_type.return_value = {"index": True, "stock": False}
    provider.get_instrument_detail.return_value = {
        "ExchangeID": "SH", "InstrumentID": "000985", "InstrumentName": "中证全指",
    }
    provider.get_full_tick.return_value = tick() if data is None else data
    return provider


class BenchmarkLiveTest(TestCase):
    def test_provider_qualification_rejects_a_stock_and_a_same_number_index(self):
        provider = authorized_provider()
        for change in ({"InstrumentName": "中证其他指数"}, {"ExchangeID": "SZ"}):
            with self.subTest(change=change):
                provider.get_instrument_detail.return_value.update(change)
                self.assertEqual(preflight(provider, clock=lambda: NOW)["reason"],
                                 "BENCHMARK_IDENTITY_UNVERIFIED")
                provider.get_full_tick.assert_not_called()
        stock = authorized_provider()
        stock.get_instrument_type.return_value = {"index": False, "stock": True}
        self.assertEqual(preflight(stock, clock=lambda: NOW)["reason"], "BENCHMARK_IDENTITY_UNVERIFIED")
        stock.get_full_tick.assert_not_called()

    def test_native_tick_times_are_required_and_not_replaced_with_receipt(self):
        cases = [
            (tick(time=141400), NOW, "BENCHMARK_EVENT_TIME_UNVERIFIED"),
            (tick(NOW + timedelta(milliseconds=10)), NOW, "BENCHMARK_TICK_FROM_FUTURE"),
            (tick(NOW - timedelta(minutes=2)), NOW, "BENCHMARK_TICK_STALE"),
            (tick(NOW - timedelta(days=1)), NOW, "BENCHMARK_TICK_STALE"),
            (tick(lastClose=0), NOW, "BENCHMARK_PRICE_UNVERIFIED"),
            (tick(NOW.replace(hour=15, minute=0, second=0)), NOW.replace(hour=15, minute=0),
             "OUTSIDE_MARKET_SESSION"),
        ]
        for data, receipt, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(BenchmarkQuoteError, reason):
                parse_quote(data, receipt)
        millisecond = NOW - timedelta(milliseconds=2112)
        observed = parse_quote(tick(millisecond), NOW)
        self.assertEqual(observed["event_time"], timestamp(millisecond).isoformat())
        self.assertEqual(observed["received_at"], NOW.isoformat())

    def test_preflight_hides_access_failure_and_touches_no_database(self):
        with mock.patch("ati.data.benchmark_live.connect_xtdata", side_effect=RuntimeError("private detail")), mock.patch(
            "ati.data.benchmark_live.Store"
        ) as store:
            result = preflight(clock=lambda: NOW)
        self.assertEqual(result["reason"], "XTQUANT_GATEWAY_OR_ENTITLEMENT_UNAVAILABLE")
        self.assertNotIn("private", str(result))
        store.assert_not_called()

    def test_capture_uses_actual_receipt_and_flows_into_cutoff_snapshot(self):
        with TemporaryDirectory() as directory:
            settings = load_settings({"ATI_RAW_DATA_DIR": f"{directory}/raw"})
            with closing(Store(f"sqlite:///{directory}/picker.db")) as store:
                store.migrate()
                store.insert_calendar_rows([NOW.date().isoformat()], None)
                provider = authorized_provider()
                received = NOW + timedelta(milliseconds=30)
                clock = iter((NOW, NOW, received))
                result = capture_benchmark(settings, store, provider, clock=lambda: next(clock))
                self.assertEqual(result["status"], "SUCCESS")
                self.assertEqual((result["security_id"], result["last_price"], result["prev_close"]),
                                 ("000985.SH", 4820.88, 4825.99))
                provider.get_full_tick.assert_called_once_with(["000985.SH"])
                self.assertEqual(result["received_at"], timestamp(received).isoformat())
                before, *_ = _recent_points(store.conn, timestamp(NOW))
                self.assertNotIn("000985.SH", before["INDEX"])
                after, *_ = _recent_points(store.conn, timestamp(received))
                self.assertEqual(after["INDEX"]["000985.SH"][result["event_time"]]["last_price"], 4820.88)
                raw = store.conn.execute("SELECT raw_uri FROM source_batch").fetchone()[0]
                self.assertIn('"lastClose":4825.99', Path(raw).read_text())
                duplicate = capture_benchmark(settings, store, provider, clock=lambda: NOW + timedelta(seconds=1))
                self.assertEqual(duplicate["status"], "UNCHANGED")
                self.assertEqual(duplicate["received_at"], result["received_at"])
                provider.get_full_tick.return_value = tick(lastPrice=4800)
                conflict = capture_benchmark(settings, store, provider, clock=lambda: NOW + timedelta(seconds=2))
                self.assertEqual(conflict["reason"], "BENCHMARK_CONFLICTING_NATIVE_TICK")
                self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM picker_quote").fetchone()[0], 1)

    def test_nontrading_absent_calendar_and_after_close_never_contact_provider(self):
        with TemporaryDirectory() as directory:
            settings = load_settings({})
            with closing(Store(f"sqlite:///{directory}/picker.db")) as store:
                store.migrate()
                provider = authorized_provider()
                result = capture_benchmark(settings, store, provider, clock=lambda: NOW)
                self.assertEqual(result["reason"], "TRADING_CALENDAR_UNVERIFIED")
                store.insert_calendar_rows([{"trade_date": NOW.date().isoformat(), "is_trading_day": False}], None)
                result = capture_benchmark(settings, store, provider, clock=lambda: NOW)
                self.assertEqual(result["reason"], "NON_TRADING_DAY")
                store.insert_calendar_rows([NOW.date().isoformat()], None)
                result = capture_benchmark(settings, store, provider, clock=lambda: NOW.replace(hour=16))
                self.assertEqual(result["reason"], "OUTSIDE_MARKET_SESSION")
                provider.get_full_tick.assert_not_called()
