from contextlib import closing
from datetime import datetime, timedelta
from io import BytesIO
import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from urllib.error import HTTPError

from ati.data.asof import eligible, timestamp
from ati.data.baostock_history import BaoStockHistoryClient, FIELDS as BAO_FIELDS
from ati.data.minute_refresh import (
    FIELDS, HISTORICAL_SOURCE, MinuteProviderError, TushareMinuteClient,
    backfill_minutes, probe_minutes, prune_minutes, refresh_minutes,
)
from ati.db.store import Store

LIVE = datetime.fromisoformat("2026-12-18T14:26:00+08:00")
SYMBOLS = ["000001.SZ", "600000.SH", "920163.BJ"]


def detail(symbol, when="2026-12-18 14:25:00", amount=10_000):
    return {"ts_code": symbol, "time": when, "open": 10, "high": 10.1, "low": 9.9,
            "close": 10, "vol": 1000, "amount": amount}


class Feed:
    historical_source = HISTORICAL_SOURCE

    def __init__(self):
        self.calls = []
        self.receipt = LIVE

    def closed_bars(self, symbols, minutes, timeout):
        self.calls.append(tuple(symbols))
        rows = [detail(sid) for sid in symbols]
        return rows + [detail(symbols[0], "2026-12-18 14:30:00")], self.receipt

    def historical_bars(self, symbol, minutes, start, end, timeout):
        self.calls.append(symbol)
        return [detail(symbol, f"2026-12-17 {clock}") for clock in
                ("10:30:00", "11:30:00", "12:00:00", "14:00:00", "15:00:00")], self.receipt


class MinuteTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = self.enterContext(closing(Store(f"sqlite:///{directory}/minute.db")))
        self.store.migrate()
        self.store.insert_calendar_rows(["2026-12-17", "2026-12-18"], None)

    def records(self):
        return [json.loads(row[0]) for row in self.store.conn.execute("SELECT payload_json FROM picker_bar")]

    def test_live_bounds_resume_and_reject_future_provider_rows(self):
        feed = Feed()
        first = refresh_minutes(self.store, feed, now=LIVE, symbols=SYMBOLS, batch_size=1, max_requests=1)
        self.assertEqual(first["status"], "PARTIAL")
        self.assertEqual(first["windows"][0]["rejected_rows"], 1)
        second = refresh_minutes(self.store, feed, now=LIVE, symbols=SYMBOLS, batch_size=2)
        self.assertEqual(second["status"], "SUCCESS")
        self.assertEqual(feed.calls, [("600000.SH",), ("000001.SZ",), ("920163.BJ",)])
        result = refresh_minutes(self.store, feed, now=LIVE, symbols=SYMBOLS)
        self.assertEqual(result["requests"], 0)
        self.assertEqual(len(self.records()), 3)
        row = self.records()[0]
        self.assertEqual(row["volume_shares"], 1000)
        self.assertEqual(row["turnover_cny"], 10_000)
        self.assertEqual(timestamp(row["bar_end"]), LIVE - timedelta(minutes=1))
        self.assertFalse(eligible(row, LIVE - timedelta(seconds=1)))
        self.assertTrue(eligible(row, LIVE))

    def test_probe_checks_each_market_strict_cutoff_and_units_without_writes(self):
        end = LIVE - timedelta(minutes=1)
        feed = Feed()
        feed.closed_bars = lambda *args: ([
            detail(SYMBOLS[0]), detail(SYMBOLS[1], "2026-12-18 14:20:00"),
            detail(SYMBOLS[2], amount=99),
        ], LIVE)
        result = probe_minutes(feed, symbols=SYMBOLS, minutes=5, end=end, cutoff=LIVE, now=LIVE)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["latency_seconds"], 60)
        self.assertEqual(result["coverage"]["SZ"], {"requested": 1, "valid": 1, "on_time": 1})
        self.assertEqual(result["coverage"]["BJ"], {"requested": 1, "valid": 0, "on_time": 0})
        self.assertTrue(result["observations"][SYMBOLS[0]]["on_time"])
        self.assertFalse(result["observations"][SYMBOLS[1]]["expected_bar_valid"])
        self.assertFalse(result["observations"][SYMBOLS[2]]["expected_bar_valid"])
        late = probe_minutes(feed, symbols=SYMBOLS, minutes=5, end=end,
                             cutoff=LIVE - timedelta(seconds=1), now=LIVE)
        self.assertEqual(late["status"], "BLOCKED")
        self.assertTrue(late["observations"][SYMBOLS[0]]["expected_bar_valid"])
        self.assertFalse(late["observations"][SYMBOLS[0]]["on_time"])
        self.assertEqual(self.records(), [])

    def test_probe_accepts_real_decision_at_next_bar_boundary(self):
        feed = Feed()
        end = LIVE.replace(minute=25)
        cutoff = LIVE.replace(minute=30)
        feed.receipt = cutoff
        result = probe_minutes(feed, symbols=SYMBOLS, minutes=5, end=end, cutoff=cutoff, now=cutoff)
        self.assertEqual(result["status"], "SUCCESS")

        feed.closed_bars = lambda symbols, *_: (
            [detail(sid, "2026-12-18 14:15:00") for sid in symbols], cutoff
        )
        result = probe_minutes(feed, symbols=SYMBOLS, minutes=15, end=end.replace(minute=15),
                               cutoff=cutoff, now=cutoff)
        self.assertEqual(result["status"], "SUCCESS")
        with self.assertRaises(ValueError):
            probe_minutes(feed, symbols=SYMBOLS, minutes=15, end=end.replace(hour=11, minute=30),
                          cutoff=end.replace(hour=11, minute=31), now=cutoff)

    def test_live_requests_observe_300_symbol_provider_limit(self):
        feed = Feed()
        symbols = [f"{code:06d}.SZ" for code in range(301)]
        result = refresh_minutes(self.store, feed, now=LIVE, symbols=symbols)
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual([len(call) for call in feed.calls], [300, 1])
        with self.assertRaisesRegex(ValueError, "300 symbols"):
            TushareMinuteClient("secret").closed_bars(symbols, 5, 1)

    def test_rate_limit_stops_live_batches_for_all_frames(self):
        def transport(request, timeout):
            raise HTTPError(request.full_url, 429, "private text", {}, BytesIO())
        result = refresh_minutes(self.store, TushareMinuteClient("secret", transport), now=LIVE.replace(minute=30),
                                 symbols=SYMBOLS, batch_size=1)
        self.assertEqual(result["requests"], 1)
        self.assertEqual(result["errors"], {"MINUTE_PROVIDER_RATE_LIMITED": 1})
        self.assertEqual(len(result["windows"]), 2)

    def test_invalid_turnover_units_and_false_sessions_cannot_create_bars(self):
        feed = Feed()
        feed.closed_bars = lambda symbols, *args: ([detail(symbols[0], amount=99)], LIVE)
        result = refresh_minutes(self.store, feed, now=LIVE, symbols=SYMBOLS[:1])
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["windows"][0]["rejected_rows"], 1)
        skipped = refresh_minutes(self.store, feed, now=LIVE.replace(hour=12), symbols=SYMBOLS)
        self.assertEqual(skipped["status"], "SKIPPED")
        self.assertEqual(self.records(), [])

    def test_historical_cursor_preserves_receipt_and_prunes_only_collector_data(self):
        feed = Feed()
        day = LIVE.date() - timedelta(days=1)
        result = backfill_minutes(self.store, feed, start=day, end=day, now=LIVE, minutes=60,
                                  symbols=SYMBOLS, max_requests=1)
        self.assertEqual(result["resume_after"], SYMBOLS[0])
        self.assertEqual(result["not_attempted_or_retryable"], 2)
        result = backfill_minutes(self.store, feed, start=day, end=day, now=LIVE, minutes=60,
                                  symbols=SYMBOLS, start_after=result["resume_after"])
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["inserted"], 8)
        self.assertEqual(len(self.records()), 12)
        self.assertFalse(eligible(self.records()[0], LIVE - timedelta(days=1)))
        self.assertTrue(eligible(self.records()[0], LIVE))
        self.assertEqual(prune_minutes(self.store, now=LIVE)["removed"]["60m"], 0)
        with self.store.conn:
            self.store.conn.execute("UPDATE picker_bar SET source = 'other-authorized' WHERE security_id=?",
                                    (SYMBOLS[0],))
        result = prune_minutes(self.store, now=LIVE + timedelta(days=65), limit=1)
        self.assertEqual(result["removed"]["60m"], 1)
        self.assertEqual(len(self.records()), 11)
        prune_minutes(self.store, now=LIVE + timedelta(days=65))
        self.assertEqual(self.store.conn.execute("SELECT source FROM picker_bar").fetchone()[0], "other-authorized")

    def test_tushare_uses_official_https_contract_and_redacts_provider_message(self):
        requests = []
        real_time = detail("600000.SH")
        history = {**real_time, "trade_time": real_time["time"]}
        def transport(request, *, timeout):
            requests.append((request, timeout))
            body = json.loads(request.data)
            if body["api_name"] == "rt_min":
                rows, keys = [real_time], FIELDS
            else:
                rows, keys = [history], ("ts_code", "trade_time", *FIELDS[2:])
            return BytesIO(json.dumps({"code": 0, "data": {"fields": keys,
                "items": [[row[key] for key in keys] for row in rows]}}).encode())

        client = TushareMinuteClient("example-token", transport)
        self.assertEqual(client.closed_bars(["600000.SH"], 5, 2)[0], [real_time])
        day = LIVE.date() - timedelta(days=1)
        self.assertEqual(client.historical_bars("600000.SH", 60, day, day, 2)[0][0]["time"], real_time["time"])
        self.assertEqual(requests[0][0].full_url, "https://api.tushare.pro")
        self.assertEqual(json.loads(requests[0][0].data)["params"]["freq"], "5MIN")
        self.assertEqual(json.loads(requests[1][0].data)["params"]["freq"], "60min")
        client = TushareMinuteClient("example-token", lambda *args, **kwargs: BytesIO(
            b'{"code":2002,"msg":"example-token"}'))
        with self.assertRaisesRegex(MinuteProviderError, "^MINUTE_PROVIDER_UNAUTHORIZED$"):
            client.closed_bars(["600000.SH"], 5, 2)

    def test_baostock_raw_completed_history_with_unsupported_bj_visible(self):
        close = ["2026-12-17","20261217140000000","sh.600000","10","10.1","9.9","10","1000","10000","3"]
        rows = iter([close])
        def next_row():
            response.current = next(rows, None)
            return response.current is not None
        response = SimpleNamespace(error_code="0", fields=BAO_FIELDS, next=next_row,
                                   get_row_data=lambda: response.current)
        requests = []
        sdk = SimpleNamespace(login=lambda: SimpleNamespace(error_code="0"), logout=lambda: None,
                              query_history_k_data_plus=lambda *args, **kwargs: requests.append((args, kwargs)) or response)
        with closing(BaoStockHistoryClient(sdk)) as feed:
            previous = LIVE.date() - timedelta(days=1)
            result = backfill_minutes(self.store, feed, start=previous, end=previous, now=LIVE,
                                      symbols=SYMBOLS[1:], minutes=60)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["failures"], {"600000.SH": "MISSING_HISTORICAL_INTERVALS",
                                              "920163.BJ": "BAOSTOCK_EXCHANGE_UNVERIFIED"})
        self.assertEqual(result["coverage"]["SH"], {"requested": 1, "available": 1,
                                                     "available_intervals": 1, "expected_intervals": 4})
        self.assertEqual(requests[0][1]["adjustflag"], "3")
        self.assertEqual(self.records()[0]["bar_end"], "2026-12-17T06:00:00+00:00")
