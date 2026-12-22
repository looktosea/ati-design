from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from ati.adapters.fuyao import RawBatch, parse_response
from ati.config import load_settings
from ati.data.csi_history import refresh_csi_history
from ati.data.industry_refresh import refresh_industries
from ati.data.snapshot import _memberships
from ati.db.store import Store


class PickerContextTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = load_settings({"ATI_RAW_DATA_DIR": str(self.root / "raw")})
        self.store = Store(f"sqlite:///{self.root / 'picker.db'}")
        self.addCleanup(self.store.close)
        self.store.migrate()

    def test_csi_filters_chart_boundary_and_archives_market_observations(self):
        self.store.insert_calendar_rows(["2025-10-09", "2025-10-10"], None)
        bar = {"indexCode": "000985", "indexNameEnAll": "CSI All Share Index",
               "open": 10, "high": 12, "low": 8, "close": 11, "tradingValue": 156}
        data = [dict(bar, tradeDate=day) for day in ("20251001", "20251009", "20251010")]
        content = json.dumps({"code": "200", "data": data}).encode()

        def request(*args, **kwargs):
            return BytesIO(content)

        result = refresh_csi_history(self.settings, self.store, start="2025-10-01",
                                     end="2025-10-10", opener=request)
        self.assertEqual((result["status"], result["inserted"], result["ignored_non_sessions"]),
                         ("SUCCESS", 2, 1))
        rows = self.store.conn.execute("""
            SELECT security_id, trade_date, turnover_cny FROM picker_daily_observation ORDER BY trade_date
        """).fetchall()
        self.assertEqual([tuple(row) for row in rows],
                         [("000985.SH", "2025-10-09", None), ("000985.SH", "2025-10-10", None)])
        raw = self.store.conn.execute("SELECT raw_uri FROM source_batch").fetchone()[0]
        self.assertEqual(Path(raw).read_bytes(), content)
        self.assertEqual(refresh_csi_history(self.settings, self.store, start="2025-10-01",
                                             end="2025-10-10", opener=request)["inserted"], 0)

    def test_reverse_industry_uses_unique_match_and_respects_receipt(self):
        stock_ids = ["000001.SZ", "600000.SH", "920002.BJ"]
        today = datetime.now(timezone.utc)
        provider_rows = [
            {"thscode": stock_ids[0], "index_list": [{"thscode": "881155.TI", "type": "industry"}]},
            {"thscode": stock_ids[1], "index_list": [{"thscode": "881155.TI", "type": "industry"},
                                                     {"thscode": "884250.TI", "type": "industry"}]},
            {"thscode": stock_ids[2], "index_list": []},
        ]
        raw = {"code": 0, "data": {"item": provider_rows}}
        source = RawBatch("industry-test", "fuyao", "/industry", None, today, today,
                          "SUCCESS", "testhash", "/test", len(provider_rows), None)
        client = mock.Mock()
        client.indexes_for_securities.return_value = parse_response(raw, today), source
        result = refresh_industries(self.settings, self.store, codes=stock_ids, client=client)
        self.assertEqual(result["batches"][0]["unique"], 1)
        self.assertEqual(result["batches"][0]["ambiguous"], 1)
        self.assertEqual(result["batches"][0]["unmapped"], 1)
        client.indexes_for_securities.assert_called_once_with(stock_ids, kind="industry")
        self.assertEqual(_memberships(self.store.conn, today - timedelta(seconds=1)), ({}, set()))
        self.assertEqual(_memberships(self.store.conn, today), ({"000001.SZ": "881155.TI"}, {"industry-test"}))
        self.assertEqual(refresh_industries(self.settings, self.store, codes=stock_ids,
                                             client=client)["batches"][0]["status"], "SKIPPED")

    def test_current_constituents_close_removed_members_only_from_receipt(self):
        first = datetime.fromisoformat("2025-10-09T08:00+00:00")
        second = first + timedelta(days=1)
        batch_id = self.store.insert_source_batch(RawBatch("first-list", "fuyao", "/test", None,
                    first, first, "SUCCESS", "first-list", "/test", 2, first))
        next_id = self.store.insert_source_batch(RawBatch("second-list", "fuyao", "/test", None,
                    second, second, "SUCCESS", "second-list", "/test", 1, second))
        index_id = "881155.TI"
        self.store.insert_index_catalog([{"thscode": index_id}], batch_id,
                                        valid_from=first.isoformat(), kind="industry")
        self.store.replace_index_members(index_id, [{"thscode": "000001.SZ"}, {"thscode": "600000.SH"}],
                                         batch_id, first.isoformat())
        self.store.replace_index_members(index_id, [{"thscode": "000001.SZ"}], next_id, second.isoformat())
        self.assertEqual(_memberships(self.store.conn, first)[0],
                         {"000001.SZ": index_id, "600000.SH": index_id})
        self.assertEqual(_memberships(self.store.conn, second)[0], {"000001.SZ": index_id})
