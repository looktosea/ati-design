from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import json
import sys

from ati.adapters.fuyao import RawBatch
from ati.data.snapshot import _recent_points, _risk_inputs, build_snapshot
from ati.data.xt_equity import collect, load_equity_evidence, parse_limits, parse_state
from ati.data.xt_market import XtGatewayError, connect_xtdata
from ati.db.store import Store


NOW = datetime(2026, 12, 31, 6, 29, 50, tzinfo=timezone.utc)
ALPHA = "600000.SH"
BETA = "000001.SZ"
GAMMA = "920002.BJ"
IDS = ALPHA, BETA, GAMMA


def tick(phase, age=1, field="openInt"):
    return {"time": int((NOW - timedelta(seconds=age)).timestamp() * 1000), field: phase}



class XtEquityTests(TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        tmp_path = self.tmp_path = Path(temporary)
        db = Store("sqlite:///" + str(tmp_path / "ati.db"))
        db.migrate(Path(__file__).resolve().parents[1] / "migrations")
        earlier = NOW - timedelta(hours=8)
        batch = RawBatch("master", "test", "securities", None, earlier, earlier, "SUCCESS",
                         "masterdigest", "none", len(IDS), earlier)
        db.insert_source_batch(batch)
        db.insert_security_rows([dict(security_id=code, exchange=code[-2:], name="公司", list_date="2001-01-01")
                                 for code in IDS], "master", "test", earlier.isoformat())
        db.conn.execute("INSERT INTO trading_calendar VALUES ('2026-12-31',1,NULL,NULL)")
        db.conn.commit()
        self.store = db
        self.addCleanup(db.close)

    def test_sdk_reconnect_targets_configured_tailscale(self):
        api = SimpleNamespace(reconnect=Mock(return_value=SimpleNamespace(is_connected=lambda: True)))
        self.enterContext(patch.dict(sys.modules, {"xtquant": SimpleNamespace(xtdata=api)}))
        self.enterContext(patch.dict("os.environ", {"ATI_XTQUANT_HOST": "100.64.212.31", "ATI_XTQUANT_PORT": "58610"}))
        assert connect_xtdata() is api
        assert api.enable_hello is False
        api.reconnect.assert_called_once_with(ip="100.64.212.31", port=58610, remember_if_success=True)
        for forbidden in ("0.0.0.0", "239.1.1.1", "8.8.8.8", "localhost"):
            with self.assertRaisesRegex(XtGatewayError, "CONFIG_INVALID"):
                connect_xtdata(host=forbidden)
        api.reconnect.return_value.is_connected = lambda: False
        with self.assertRaisesRegex(XtGatewayError, "CONNECTION_FAILED"):
            connect_xtdata()


    def test_explicit_phase_and_current_day_pair(self):
        for field in ("openInt", "openInterest"):
            assert parse_state(tick(13, field=field), NOW)[2] == "TRADING"
        for row in (tick(13, age=91), tick(13, age=-1), tick(13, field="stockStatus"),
                    {**tick(13), "stockStatus": 1}, {**tick(13), "openInterest": 17},
                    tick(10), tick(True), tick(31)):
            assert parse_state(row, NOW) is None
        assert parse_state(tick(18), NOW)[2] == "NOT_CONTINUOUS"
        assert parse_state(tick(17), NOW)[2] == "SUSPENDED"
        detail = {"TradingDay": 20261231, "ExchangeID": "SH", "InstrumentID": "600000",
                  "UpStopPrice": 11.0, "DownStopPrice": 9.0}
        assert parse_limits(ALPHA, detail, NOW) == (11.0, 9.0)
        for change in ({"TradingDay": "20261230"}, {"ExchangeID": "BJ"}, {"DownStopPrice": 0},
                       {"UpStopPrice": 1.7976931348623157e308}, {"UpStopPrice": None}):
            assert parse_limits(ALPHA, {**detail, **change}, NOW) is None


    def test_capture_to_pit_snapshot_with_independent_state(self):
        store, tmp_path = self.store, self.tmp_path
        api = Mock()
        api.get_stock_list_in_sector.return_value = [ALPHA, BETA, "000985.SH"]
        api.get_full_tick.return_value = {ALPHA: tick(13), BETA: tick(17), GAMMA: tick(13),
                                          "000985.SH": tick(13)}
        probe = collect(store.conn, api, probe=True, clock=lambda: NOW)
        assert probe["status"] == "PARTIAL" and probe["by_exchange"]["BJ"]["usable"] == 0
        assert store.conn.execute("SELECT count(*) FROM picker_xt_equity_state").fetchone()[0] == 0
        assert not (tmp_path / "xtquant_equity").exists()
        assert collect(store.conn, api, store=store, raw_dir=tmp_path, clock=lambda: NOW)["status"] == "PARTIAL"
        states, _, ids = load_equity_evidence(store.conn, NOW)
        assert set(states) == {ALPHA, BETA} and len(ids) == 1
        assert load_equity_evidence(store.conn, NOW - timedelta(milliseconds=1))[0] == {}
        assert load_equity_evidence(store.conn, NOW + timedelta(seconds=90))[0] == {}
        built = build_snapshot(store, NOW)
        inputs = {row["security_id"]: row for row in built["securities"]}
        assert inputs[ALPHA]["trade_status"] == "TRADING"
        assert inputs[BETA]["trade_status"] == "SUSPENDED"
        assert inputs[GAMMA]["trade_status"] == "UNKNOWN"
        assert inputs[ALPHA]["risk_status"] == "UNKNOWN"
        assert ids.issubset(built["source_batch_ids"])
        quote = {"event_time": NOW.isoformat(), "received_at": NOW.isoformat(), "last_price": 10}
        assert _risk_inputs(inputs[ALPHA], quote, NOW.date(), xt_state=states[ALPHA])["trade_status"] == "TRADING"
        assert _risk_inputs(inputs[ALPHA], quote, NOW.date(), {"trade_status": "SUSPENDED"},
                            xt_state=states[ALPHA])["trade_status"] == "SUSPENDED"


    def test_daily_limits_resume_per_symbol_and_only_after_receipt(self):
        store = self.store
        api = Mock()
        api.get_stock_list_in_sector.return_value = list(IDS)
        api.get_instrument_detail.side_effect = [
            {"TradingDay": 20261231, "ExchangeID": "SZ", "InstrumentID": "000001",
             "UpStopPrice": 11, "DownStopPrice": 9},
            RuntimeError("request interrupted"),
        ]
        first = collect(store.conn, api, limits=True, store=store, raw_dir=self.tmp_path, clock=lambda: NOW)
        assert first["status"] == "PARTIAL" and first["reason"] == "XT_DETAIL_REQUEST_FAILED"
        assert load_equity_evidence(store.conn, NOW - timedelta(microseconds=1))[1] == {}
        _, bands, _ = load_equity_evidence(store.conn, NOW)
        assert set(bands) == {BETA}
        assert load_equity_evidence(store.conn, NOW + timedelta(days=1))[1] == {}

        def detail(code, *, iscomplete):
            assert iscomplete and code != BETA
            return {"TradingDay": "20261231", "ExchangeID": code[-2:],
                    "InstrumentID": code[:-3], "UpStopPrice": 11, "DownStopPrice": 9}
        api.get_instrument_detail.side_effect = detail
        retry = collect(store.conn, api, limits=True, store=store, raw_dir=self.tmp_path,
                        clock=lambda: NOW + timedelta(minutes=1))
        assert retry["status"] == "SUCCESS"
        built = build_snapshot(store, NOW + timedelta(minutes=1))
        for row in built["securities"]:
            assert (row["limit_down"], row["limit_up"]) == (9, 11)

    def test_pit_snapshot_external_benchmark_batch(self):
        store = self.store
        symbol = "000985.SH"
        event = NOW - timedelta(seconds=1)
        for source, status in (("s1", "SUCCESS"), ("s2", "FAILED")):
            batch = RawBatch(source, source, "xt", None, event, NOW, status, source, "none", 1, event)
            store.insert_source_batch(batch)
        for sid, source, batch in ((symbol, "s1", "s1"), ("000001.SH", "s2", "s2"), ("000300.SH", "extern", None)):
            payload = {"kind": "INDEX", "source_batch_id": batch,
                       "event_time": event.isoformat(), "received_at": NOW.isoformat(), "last_price": 123.0}
            store.conn.execute("INSERT INTO picker_quote VALUES (?,?,?,?,?)",
                               (sid, event.isoformat(), NOW.isoformat(), source, json.dumps(payload)))
        points, sources, *_ = _recent_points(store.conn, NOW)
        assert sources == {"s1"}
        assert set(points["INDEX"]) == {symbol, "000300.SH"}
        assert _recent_points(store.conn, event)[1] == set()
