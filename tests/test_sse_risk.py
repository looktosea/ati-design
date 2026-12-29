from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

from ati.adapters.fuyao import RawBatch
from ati.config import load_settings
from ati.data.asof import SHANGHAI
from ati.data.sse_risk import HALT_FEED, _flags, capture_sse_risk, load_exchange_risk, record_exchange_risk
from ati.data.snapshot import _risk_inputs, build_snapshot
from ati.db.store import Store
from ati.strategies.inputs import risk_checks

TRADE_DATE = "2026-12-29"
CUT = datetime.fromisoformat(f"{TRADE_DATE}T14:40:00+08:00")


class SSEEvidenceTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = load_settings({"ATI_RAW_DATA_DIR": folder.name})
        self.db = Store(f"sqlite:///{Path(folder.name) / 'data.db'}")
        self.addCleanup(self.db.close)
        self.db.migrate()

    def test_only_known_active_stock_suspensions(self):
        rows = [
            {"controlType": "TR", "productCode": "600001", "startStopDate": "20261229", "stopTime": "WH"},
            {"controlType": "TR", "productCode": "600002", "startStopDate": "20261229", "stopTime": "AM"},
            {"controlType": "TR", "productCode": "600003", "startStopDate": "20261222", "type": "LXTP"},
            {"controlType": "TR", "productCode": "600004", "startStopDate": "20261229", "stopTime": "?"},
            {"controlType": "CB", "productCode": "600005", "startStopDate": "20261229", "stopTime": "WH"},
            {"controlType": "TR", "productCode": "600006", "startStopDate": "20261230", "stopTime": "WH"},
        ]
        result = _flags(HALT_FEED, rows, CUT.date())
        self.assertEqual([row[0] for row in result], ["600001.SH", "600002.SH", "600003.SH"])
        self.assertEqual(datetime.fromisoformat(result[1][3]).astimezone(SHANGHAI).hour, 11)

    def test_http_archive_merges_asof_adverse_only_and_carries_sources(self):
        class Reply:
            def __init__(self, payload, at):
                self.payload = payload
                self.headers = {"Date": format_datetime(at)}
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, _):
                return json.dumps(self.payload).encode()

        def publisher(req, timeout):
            params = parse_qs(urlparse(req.full_url).query)
            sql_id = params["sqlId"][0]
            rows = []
            if params.get("domesticIndicator") == ["S"]:
                rows = [{"INSTRUMENT_ID": "600001", "INSTRUMENT_SHORT": "*ST示例"},
                        {"INSTRUMENT_ID": "900901", "INSTRUMENT_SHORT": "*ST B股"}]
            if params.get("type") == ["1"]:
                rows = [{"secCode": "688001", "secNameCn": "退市整理"}]
            if sql_id == "GW_PL_JYTS_TFPXX":
                rows = [{"controlType": "TR", "productCode": "600002", "startStopDate": "20261229", "stopTime": "PM"}]
            total = len(rows)
            return Reply({"sqlId": sql_id, "actionErrors": [], "fieldErrors": {}, "result": rows,
                          "pageHelp": {"total": total, "pageNo": 1, "pageCount": 1}}, CUT)

        result = capture_sse_risk(self.settings, self.db, opener=publisher, clock=lambda: CUT)
        self.assertEqual(result["status"], "SUCCESS")
        flags, batches = load_exchange_risk(self.db.conn, CUT - timedelta(seconds=1))
        self.assertEqual((flags, batches), ({}, set()))
        flags, batches = load_exchange_risk(self.db.conn, CUT)
        self.assertEqual(flags, {"600001.SH": {"is_st": True, "risk_status": "HIGH"},
                                 "600002.SH": {"trade_status": "SUSPENDED"},
                                 "688001.SH": {"risk_status": "DELISTING"}})
        self.assertTrue(batches.issubset(build_snapshot(self.db, CUT)["source_batch_ids"]))
        values = _risk_inputs({"valid_from": CUT.isoformat(), "is_st": False},
                              {"trade_status": "TRADING", "risk_status": "CLEAR"},
                              CUT.date(), flags["600001.SH"])
        self.assertEqual((values["risk_status"], values["is_st"], values["limit_up"]), ("HIGH", True, None))
        self.assertTrue(risk_checks({"price": None, **flags["688001.SH"]}, {})[0])
        self.assertEqual(load_exchange_risk(self.db.conn, CUT.replace(hour=15, minute=0))[0], {})
        self.assertEqual(load_exchange_risk(self.db.conn, CUT + timedelta(days=1))[0], {})

    def test_earlier_active_event_survives_later_page_and_retains_all_batches(self):
        received = CUT - timedelta(minutes=2)
        ids = ["one", "page-two", "latest", "original-warning", "latest-warning"]
        for part in ids:
            self.db.insert_source_batch(RawBatch(
                part, "exchange", "/notice", None, received, received, "SUCCESS",
                part + "-digest", "archive://" + part, 1, None,
            ))
        active = ("000001.SZ", "SUSPENDED", received - timedelta(minutes=3),
                  CUT + timedelta(minutes=3))
        old_warning = ("600001.SH", "ST", received - timedelta(minutes=3),
                       CUT + timedelta(minutes=3))
        record_exchange_risk(self.db, "szse_halts", received, CUT.date(), ids[:2], [active])
        record_exchange_risk(self.db, "szse_halts", CUT - timedelta(minutes=1), CUT.date(), [ids[2]], [])
        record_exchange_risk(self.db, "sse_main_warning", received, CUT.date(), [ids[3]], [old_warning])
        record_exchange_risk(self.db, "sse_main_warning", CUT - timedelta(minutes=1), CUT.date(), [ids[4]], [])
        flags, batches = load_exchange_risk(self.db.conn, CUT)
        self.assertEqual(flags, {"000001.SZ": {"trade_status": "SUSPENDED"}})
        self.assertEqual(batches, set(ids) - {"original-warning"})
        self.assertEqual(load_exchange_risk(self.db.conn, CUT + timedelta(minutes=3))[0], {})

    def test_access_restriction_stops_requests(self):
        calls = []

        def blocked(request, timeout):
            calls.append((request, timeout))
            raise HTTPError(request.full_url, 429, "limit", {}, None)

        result = capture_sse_risk(self.settings, self.db, opener=blocked, clock=lambda: CUT)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][0].get_header("User-agent").startswith("ATI/"))
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("HTTP_429", result["failures"].values())

    def test_daily_reference_supplies_bands_and_keeps_intraday_status_unknown(self):
        reference = {"limit_down": 7.25, "limit_up": 13.45, "suspension_flag": "F"}
        identity = {"valid_from": CUT.isoformat(), "is_st": False}
        quote = {"limit_down": 1, "limit_up": 99}
        observed = _risk_inputs(identity, quote, CUT.date(), reference=reference)
        self.assertEqual((observed["limit_down"], observed["limit_up"], observed["trade_status"]),
                         (7.25, 13.45, None))
        halted = _risk_inputs(identity, quote, CUT.date(), {"trade_status": "SUSPENDED"}, reference)
        self.assertEqual(halted["trade_status"], "SUSPENDED")

    def test_newer_paired_quote_can_supersede_reference_without_clearing_halt(self):
        issued = CUT - timedelta(hours=5)
        ref = {"limit_down": 7.25, "limit_up": 13.45, "event_time": issued.isoformat()}
        identity = {"valid_from": CUT.isoformat(), "is_st": False, "limit_down": 5}
        quote = {"limit_down": 7.11, "limit_up": 13.22, "event_time": CUT.isoformat(),
                 "received_at": CUT.isoformat(), "trade_status": "TRADING"}
        values = _risk_inputs(identity, quote, CUT.date(), {"trade_status": "SUSPENDED"}, ref)
        self.assertEqual((values["limit_down"], values["limit_up"], values["trade_status"]),
                         (7.11, 13.22, "SUSPENDED"))
        quote.pop("limit_down")
        values = _risk_inputs(identity, quote, CUT.date(), reference=ref)
        self.assertEqual((values["limit_down"], values["limit_up"]), (7.25, 13.45))
        values = _risk_inputs(identity, quote, CUT.date())
        self.assertEqual((values["limit_down"], values["limit_up"]), (None, None))

    def test_dated_bse_reference_is_in_snapshot_provenance_without_live_status(self):
        received = CUT - timedelta(minutes=30)
        event = CUT - timedelta(hours=5)
        batch = RawBatch("bse-static", "bse_static_reference", "/reference", None, event, received,
                         "SUCCESS", "bse-static-digest", "memory://archive", 1, event)
        self.db.insert_source_batch(batch)
        self.db.insert_security_rows([{"thscode": "920087.BJ", "name": "示例北交所股票"}],
                                     "bse-static", "test-v1", event.isoformat())
        self.db.conn.execute("""
            INSERT INTO picker_bse_reference
               (security_id,trade_date,event_time,received_at,source_batch_id,limit_up,limit_down,
                suspension_flag,reference_status,listed_date,limit_status)
            VALUES (?,?,?,?,?,?,?,'F','N','2022-12-07','VERIFIED')
        """, ("920087.BJ", CUT.date().isoformat(), event.astimezone(timezone.utc).isoformat(),
              received.astimezone(timezone.utc).isoformat(), "bse-static", 17, 9))
        snap = build_snapshot(self.db, CUT)
        row = next(iter(snap["securities"]))
        self.assertEqual(snap["quality"]["official_bse_limit_count"], 1)
        self.assertIn("bse-static", snap["source_batch_ids"])
        self.assertEqual((row["limit_down"], row["limit_up"], row["trade_status"]), (9, 17, "UNKNOWN"))

    def test_explicit_unrestricted_reference_blocks_stale_pair(self):
        event = CUT - timedelta(hours=5)
        reference = {"limit_down": None, "limit_up": None, "limit_status": "NO_BILATERAL_LIMIT",
                     "event_time": event.isoformat()}
        identity = {"valid_from": CUT.isoformat(), "limit_down": 5, "limit_up": 15}
        older = (event - timedelta(minutes=1)).isoformat()
        stale_quote = {"limit_down": 5.5, "limit_up": 16, "event_time": older, "received_at": older}
        values = _risk_inputs(identity, stale_quote, CUT.date(), reference=reference)
        self.assertEqual((values["limit_down"], values["limit_up"]), (None, None))
        newer = CUT.isoformat()
        current = {**stale_quote, "event_time": newer, "received_at": newer}
        values = _risk_inputs(identity, current, CUT.date(), reference=reference)
        self.assertEqual((values["limit_down"], values["limit_up"]), (5.5, 16))
        uncertain = {**reference, "limit_status": "UNVERIFIED"}
        values = _risk_inputs(identity, stale_quote, CUT.date(), reference=uncertain)
        self.assertEqual((values["limit_down"], values["limit_up"]), (5.5, 16))
