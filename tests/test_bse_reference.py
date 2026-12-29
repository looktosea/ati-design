from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from ati.config import load_settings
from ati.data.asof import SHANGHAI
from ati.data.bse_reference import load_references, parse_reference, refresh_bse_reference
from ati.db.store import Store


def response(day, code="920087", **fields):
    row = {"xxzqdm": code, "xxjsrq": day.strftime("%Y%m%d"), "xxgxsj": "83000",
           "xxfcbj": "2", "xxhbzl": "00", "xxzqjb": "T", "xxzrlx": "B",
           "xxzqjc": "秋乐种业", "fxssrq": "20221207", "xxzrzt": "N", "xxtpbz": "F",
           "xxztjg": 16.8, "xxdtjg": 9.06, "xxjgdw": 0.01}
    return ("null(" + json.dumps([{**row, **fields}, {"isExistOldCode": True}]) + ")").encode()


class BseReferenceTest(TestCase):
    def setUp(self):
        self.receipt = datetime.fromisoformat("2026-12-29T10:01:03+08:00")
        self.day = self.receipt.date()

    def test_dated_limits_preserve_only_morning_trade_and_suspension_observations(self):
        record = parse_reference(response(self.day, xxtpbz="H"), "920087.BJ", self.day, self.receipt)
        self.assertEqual((record["limit_up"], record["limit_down"]), (16.8, 9.06))
        self.assertEqual(record["event_time"], "2026-12-29T00:30:00+00:00")
        self.assertEqual(record["received_at"], "2026-12-29T02:01:03+00:00")
        self.assertEqual((record["suspension_flag"], record["reference_status"]), ("H", "N"))
        self.assertNotIn("trade_status", record)

    def test_ambiguous_and_unrestricted_limits_remain_null(self):
        cases = [({"xxztjg": 99999.99}, "NO_BILATERAL_LIMIT"), ({"xxdtjg": 0}, "NO_BILATERAL_LIMIT"),
                 ({"xxzrzt": "Y"}, "NOT_APPLICABLE"), ({"fxssrq": "20261229"}, "NOT_APPLICABLE"),
                 ({"xxdtjg": 9.061}, "UNVERIFIED"), ({"xxzrlx": "M"}, "NOT_APPLICABLE")]
        for fields, expected in cases:
            with self.subTest(fields=fields):
                row = parse_reference(response(self.day, **fields), "920087.BJ", self.day, self.receipt)
                self.assertEqual((row["limit_up"], row["limit_down"]), (None, None))
                self.assertEqual(row["limit_status"], expected)

    def test_rejects_wrong_code_wrong_day_wrong_market_and_late_update(self):
        for fields in ({"code": "920002"}, {"xxjsrq": "20261228"}, {"xxhbzl": "02"},
                       {"xxfcbj": "1"}, {"xxzqjb": "C"}, {"xxgxsj": "100104"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                parse_reference(response(self.day, **fields), "920087.BJ", self.day, self.receipt)

    def test_refresh_archives_retries_only_missing_codes_and_enforces_cutoff(self):
        day = datetime.now(SHANGHAI).date()
        stamp = (datetime.now(SHANGHAI) - timedelta(seconds=2)).strftime("%H%M%S")
        if stamp == "000000" or datetime.now(SHANGHAI).hour == 0 and datetime.now(SHANGHAI).minute == 0:
            self.skipTest("current-day sample needs an elapsed update time")
        called = []

        def opener(request, timeout):
            self.assertEqual(request.get_header("User-agent"), "ATI/1.0 (public exchange reference research)")
            sid = parse_qs(urlsplit(request.full_url).query)["xxzqdm"][0]
            called.append(sid)
            if sid == "920088" and called.count(sid) == 1:
                raise HTTPError(request.full_url, 429, "rate limited", None, None)
            return BytesIO(response(day, code=sid, xxgxsj=stamp))

        with TemporaryDirectory() as directory:
            settings = load_settings({"ATI_RAW_DATA_DIR": f"{directory}/raw"})
            store = Store(f"sqlite:///{directory}/test.db")
            self.addCleanup(store.close)
            store.migrate()
            store.insert_calendar_rows([day.isoformat()], None)
            codes = ["920087.BJ", "920088.BJ", "920089.BJ"]
            first = refresh_bse_reference(settings, store, codes=codes, opener=opener, gap=0)
            self.assertEqual((first["status"], first["available"], first["deferred"]), ("PARTIAL", 1, 1))
            self.assertEqual(called, ["920087", "920088"])
            second = refresh_bse_reference(settings, store, codes=codes, opener=opener, gap=0)
            self.assertEqual((second["status"], second["available"], second["with_limits"]), ("SUCCESS", 3, 3))
            self.assertEqual(called, ["920087", "920088", "920088", "920089"])
            raw = store.conn.execute("SELECT raw_uri FROM source_batch ORDER BY received_at LIMIT 1").fetchone()[0]
            self.assertEqual(Path(raw).read_bytes(), response(day, xxgxsj=stamp))
            refs, sources = load_references(store.conn, datetime.now(timezone.utc))
            self.assertEqual(set(refs), set(codes))
            self.assertEqual(len(sources), 3)
            just_before = datetime.fromisoformat(refs["920087.BJ"]["received_at"]) - timedelta(microseconds=1)
            self.assertEqual(load_references(store.conn, just_before), ({}, set()))
