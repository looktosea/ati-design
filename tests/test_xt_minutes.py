from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from ati.data.asof import eligible, timestamp
from ati.data.baostock_history import SOURCE as BAOSTOCK_SOURCE, MinuteProviderError
from ati.data.minute_refresh import _normalize, _store_batch, refresh_minutes
from ati.data.xt_minute_calibration import calibrate
from ati.data.xt_minutes import FIELDS, SOURCE, MarketContract, XtMinuteClient, load_contract, session_ends
from ati.db.store import Store

NOW = datetime.fromisoformat("2026-12-18T14:25:10+08:00")
SYMBOLS = ("600000.SH", "000001.SZ", "920163.BJ")
GATEWAY = {"host": "10.0.0.3", "port": 58612}
CONTRACT = MarketContract("end", "shares", "CNY", "logged authorized market comparison")


def native(price=10):
    return dict(open=price, high=price, low=price, close=price, volume=1000, amount=price * 1000)


class Values(dict):
    def to_dict(self):
        return self


class Gateway:
    def __init__(self, series):
        self.series = series
        self.calls = []

    def get_full_kline(self, **kwargs):
        self.calls.append(kwargs)
        return {field: SimpleNamespace(loc={
            sid: Values({index: int(label.timestamp() * 1000) if field == "time" else bar[field]
                         for index, (label, bar) in enumerate(rows.items())})
            for sid, rows in self.series.items()
        }) for field in FIELDS}


class XtMinuteTests(TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.enterContext(closing(Store(f"sqlite:///{self.directory}/minute.db")))
        self.store.migrate()
        self.store.insert_calendar_rows([NOW.date().isoformat()], None)

    def test_real_next_label_allows_only_closed_bar_and_preserves_receipt(self):
        previous_end = NOW.replace(second=0)
        latest_end = previous_end + timedelta(minutes=5)
        gateway = Gateway({
            sid: {previous_end: native(), latest_end: native(price=10.2)}
            for sid in SYMBOLS[:2]
        })
        gateway.series[SYMBOLS[1]][latest_end]["volume"] = float("nan")
        client = XtMinuteClient({"SH": CONTRACT, "SZ": CONTRACT}, GATEWAY,
                                connect=lambda **kw: gateway, clock=lambda: NOW)
        result = refresh_minutes(self.store, client, now=NOW, symbols=SYMBOLS)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(gateway.calls[0]["dividend_type"], "none")
        self.assertFalse(gateway.calls[0]["fill_data"])
        rows = self.store.conn.execute("SELECT payload_json FROM picker_bar").fetchall()
        self.assertEqual(len(rows), 1)
        bar = json.loads(rows[0][0])
        self.assertEqual(bar["security_id"], SYMBOLS[0])
        self.assertEqual(bar["source"], SOURCE)
        self.assertEqual(bar["source_contract"], CONTRACT.evidence)
        self.assertEqual(bar["bar_end"], timestamp(previous_end).isoformat())
        self.assertEqual(bar["received_at"], timestamp(NOW).isoformat())
        self.assertFalse(eligible(bar, previous_end))
        self.assertTrue(eligible(bar, NOW))
        self.assertEqual(bar["close"], 10)

    def test_morning_close_requires_real_afternoon_successor(self):
        post_lunch = NOW.replace(hour=13, minute=0)
        previous_end = post_lunch.replace(hour=11, minute=30, second=0)
        latest_end = post_lunch.replace(minute=5, second=0)
        gateway = Gateway({SYMBOLS[0]: {previous_end: native()}})
        client = XtMinuteClient({"SH": CONTRACT}, GATEWAY, connect=lambda **kw: gateway, clock=lambda: post_lunch)
        self.assertIn((5, previous_end), client.live_windows(post_lunch))
        self.assertEqual(client.closed_bars(SYMBOLS[:1], 5, 5)[0], [])
        gateway.series[SYMBOLS[0]][latest_end] = native()
        bars, _ = client.closed_bars(SYMBOLS[:1], 5, 5)
        self.assertEqual([bar["time"] for bar in bars], [str(previous_end.replace(tzinfo=None))])

    def test_contract_is_gateway_and_provider_bound(self):
        path = self.directory / "xt.json"
        path.write_text(json.dumps({"version": 1, "source": SOURCE, "gateway": GATEWAY,
                                    "markets": {"SH": vars(CONTRACT)}}), encoding="utf-8")
        self.assertEqual(load_contract(path, GATEWAY), {"SH": CONTRACT})
        with self.assertRaisesRegex(MinuteProviderError, "XT_MINUTE_CONTRACT_INVALID"):
            load_contract(path, GATEWAY | {"port": 59999})

    def test_calibrate_unique_native_baostock_and_full_beijing_daily_overlap(self):
        day = NOW.date()
        receipt = NOW.replace(hour=20)
        ends = session_ends(day)
        bars = []
        series = {}
        for sid in SYMBOLS:
            series[sid] = {end - timedelta(minutes=5): native(10 + index / 100)
                           for index, end in enumerate(ends)}
            if sid.endswith(".BJ"):
                continue
            for label, row in series[sid].items():
                end = label + timedelta(minutes=5)
                bars.append(_normalize(MarketContract("start", "shares", "CNY", "test").row(sid, label, row),
                                       5, end, receipt, BAOSTOCK_SOURCE))
        _store_batch(self.store.conn, bars)
        when = timestamp(receipt).isoformat()
        self.store.conn.execute("""
            INSERT INTO source_batch(batch_id,source_name,endpoint,requested_at,received_at,status,raw_uri,content_sha256)
            VALUES ('test-raw','fuyao','/api/a-share/prices/historical-batch',?,?,'SUCCESS','local','test')
        """, (when, when))
        self.store.conn.execute("""
            INSERT INTO picker_daily_observation(kind,security_id,trade_date,received_at,source_batch_id,
               open,high,low,close,volume_shares,turnover_cny)
            VALUES ('STOCK',?,?,?,'test-raw',10,10.47,10,10.47,48000,491280)
        """, (SYMBOLS[2], day.isoformat(), when))
        result = calibrate(self.store.conn, series, day, receipt, GATEWAY)
        self.assertEqual(result["status"], "SUCCESS", result)
        self.assertEqual(result["samples"][SYMBOLS[2]]["matched_intervals"], 48)
        self.assertEqual(result["contract"]["markets"]["BJ"]["timestamp_label"], "start")
        self.assertEqual(result["contract"]["markets"]["SH"]["volume_unit"], "shares")
        series[SYMBOLS[0]][ends[20] - timedelta(minutes=5)] = {}
        self.assertNotIn("SH", calibrate(self.store.conn, series, day, receipt, GATEWAY)["contract"]["markets"])
        self.store.conn.execute("UPDATE source_batch SET source_name='xtquant' WHERE batch_id='test-raw'")
        self.assertNotIn("BJ", calibrate(self.store.conn, series, day, receipt, GATEWAY)["contract"]["markets"])
        self.store.conn.execute("UPDATE source_batch SET source_name='fuyao' WHERE batch_id='test-raw'")
        del series[SYMBOLS[2]][ends[20] - timedelta(minutes=5)]
        self.assertNotIn("BJ", calibrate(self.store.conn, series, day, receipt, GATEWAY)["contract"]["markets"])
