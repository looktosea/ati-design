from datetime import datetime, timedelta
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
