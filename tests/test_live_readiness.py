from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from ati.adapters.fuyao import RawBatch
from ati.data.asof import timestamp
from ati.data.live_readiness import read_readiness
from ati.data.xt_equity import SOURCE
from ati.db.store import Store
from ati.watchlist import save_run

CUTOFF = timestamp("2026-12-30T14:50:00+08:00")
PAST = CUTOFF - timedelta(minutes=5)
NOW = CUTOFF + timedelta(minutes=1)
CODES = ("600000.SH", "000001.SZ", "920087.BJ")
DATE = "2026-12-30"


class LiveReadinessTest(TestCase):
    def test_cutoff_and_db_absence_refuse_without_creation(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "no.db"
            uri = f"sqlite:///{path}"
            with self.assertRaisesRegex(ValueError, "has not passed"):
                read_readiness(uri, CUTOFF, now=PAST)
            with self.assertRaisesRegex(ValueError, "UTC|offset"):
                read_readiness(uri, "2026-12-30T14:50:00", now=NOW)
            with self.assertRaisesRegex(ValueError, "does not exist"):
                read_readiness(uri, CUTOFF, now=NOW)
            self.assertFalse(path.exists())

    def test_reads_only_deduplicated_cutoff_visible_evidence_and_formal_live_result(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "readiness.db"
            uri = f"sqlite:///{path}"
            with closing(Store(uri)) as store:
                store.migrate()
                store.insert_calendar_rows([DATE], None)
                conn = store.conn
                for sid in CODES:
                    identity = dict(security_id=sid, valid_from=PAST.isoformat(), event_time=PAST.isoformat(),
                                    received_at=PAST.isoformat(), source="test")
                    conn.execute("""INSERT INTO picker_identity
                        (security_id,valid_from,event_time,received_at,source,payload_json)
                        VALUES (?,?,?,?,?,?)""", (sid, *[PAST.isoformat()] * 3, "test", json.dumps(identity)))
                for sid, source, receipt in [(CODES[0], "a", PAST), (CODES[0], "b", PAST),
                                             (CODES[1], "a", PAST), (CODES[2], "a", NOW)]:
                    start, end = (PAST-timedelta(minutes=5)).isoformat(), PAST.isoformat()
                    received = receipt.isoformat()
                    bar = dict(bar_start=start, bar_end=end, event_time=end, received_at=received,
                               decision_cutoff=received, is_complete=True, open=10, low=9, high=11, close=10)
                    conn.execute("""INSERT INTO picker_bar
                        (security_id,timeframe,bar_start,bar_end,event_time,received_at,decision_cutoff,
                         source,is_complete,price_basis,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                                 (sid, "5m", start, end, end, received, received, source, 1, "RAW", json.dumps(bar)))
                received = CUTOFF - timedelta(seconds=15)
                earlier = CUTOFF - timedelta(seconds=20)
                batch = store.insert_source_batch(RawBatch("test", SOURCE, "get_full_tick", None,
                    earlier, received, "PARTIAL", "test", "/test", 1, earlier))
                for sid, event, receipt in [(CODES[0], earlier, received), (CODES[1], PAST, received),
                                            (CODES[2], earlier, NOW)]:
                    conn.execute("INSERT INTO picker_xt_equity_state VALUES (?,?,?,?,?,?,?)",
                                 (DATE, sid, event.isoformat(), receipt.isoformat(), 13, "TRADING", batch))
                native = dict(security_id="000985.SH", kind="INDEX", last_price=4810.0, prev_close=4805.0,
                              event_time=earlier.isoformat(), received_at=received.isoformat())
                conn.execute("INSERT INTO picker_quote VALUES (?,?,?,?,?)",
                             (native["security_id"], earlier.isoformat(), received.isoformat(),
                              "verified-source", json.dumps(native)))
                conn.commit()
                self.assertEqual(read_readiness(uri, CUTOFF, now=NOW)["formal_live_publication"]["status"],
                                 "NO_FORMAL_PUBLICATION")
                save_run(conn, {"quality": {"status": "BLOCKED", "benchmark_quote_count": 1,
                           "trade_status_count": 1}, "market_state": "UNKNOWN", "scope_id": "ALL_A_SHARES"},
                         decision_cutoff=CUTOFF, published_at=NOW, mode="LIVE")
            before = path.read_bytes()
            report = read_readiness(uri, CUTOFF, now=NOW)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(report["known_a_share_identities"], {"SH": 1, "SZ": 1, "BJ": 1})
            self.assertEqual(report["benchmark_picker_quote"]["count"], 1)
            self.assertEqual(report["native_5m_windows"][1]["observed"], {"SH": 1, "SZ": 1, "BJ": 0})
            self.assertEqual(report["native_5m_windows"][2]["observed"], {"SH": 0, "SZ": 0, "BJ": 0})
            self.assertEqual(report["equity_state_evidence"]["observed"], {"SH": 1, "SZ": 0, "BJ": 0})
            self.assertEqual(report["formal_live_publication"]["status"], "BLOCKED")
            self.assertEqual(report["formal_live_publication"]["quality"]["trade_status_count"], 1)
