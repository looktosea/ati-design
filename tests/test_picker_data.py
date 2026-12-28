from datetime import datetime, time, timedelta, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ati.adapters.fuyao import RawBatch, parse_response
from ati.config import load_settings
from ati.data.asof import SHANGHAI, timestamp
from ati.data.ingest import import_jsonl
from ati.data.intraday_collector import collect_intraday
from ati.data.snapshot import SecurityInputs, build_snapshot
from ati.db.store import Store
from ati.picker import _source_manifest, get_publication, run_picker
from ati.scheduler import run_due
from ati.web import read_dashboard

from test_strategies import CUTOFF, snapshot, tr_fixture

SID = "000001.SZ"
BENCHMARK = "000985.SH"
SECTOR = "881108.TI"


class PickerDataTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(f"sqlite:///{self.root / 'picker.db'}")
        self.addCleanup(self.store.close)
        self.store.migrate()

    def load(self, rows):
        path = self.root / "market.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return import_jsonl(self.store, path)

    def research_fixture(self):
        original = snapshot(tr_fixture())
        sec = original["securities"][0]
        dates = sorted(CUTOFF.date() - timedelta(days=n) for n in range(1, 400)
                       if (CUTOFF.date() - timedelta(days=n)).weekday() < 5)[-250:]
        self.store.insert_calendar_rows([*(day.isoformat() for day in dates), CUTOFF.date().isoformat()], None)
        identity = {"record_type": "identity", "security_id": SID, "name": sec["name"], "is_st": False,
                    "industry": "测试行业", "industry_index_id": SECTOR, "scope_id": "test-research",
                    "trade_status": "TRADING", "risk_status": "LOW", "limit_up": sec["limit_up"],
                    "limit_down": sec["limit_down"], "source": "test", "listed_date": "2000-01-01",
                    "valid_from": "2026-12-18T09:00:00+08:00", "event_time": "2026-12-18T09:00:00+08:00",
                    "received_at": "2026-12-18T09:00:00+08:00"}
        records = [identity]
        for sid, history, m5, m15, mark in (
            (SID, sec["daily"], sec["bars_5m"], sec["bars_15m"], sec["quote"]),
            (SECTOR, sec["industry_daily"], [], [], sec["industry_quote"]),
            (BENCHMARK, original["market"]["daily"], [], original["market"]["bars_15m"],
             original["market"]["quote"]),
        ):
            for day, bar in zip(dates, history):
                start = datetime.combine(day, time(9, 30), SHANGHAI).isoformat()
                end = datetime.combine(day, time(15), SHANGHAI).isoformat()
                records.append(dict(bar, security_id=sid, timeframe="1d", bar_start=start,
                                    bar_end=end, event_time=end, received_at=end))
            records.extend(dict(bar, security_id=sid, timeframe=frame) for frame, rows in (("5m", m5), ("15m", m15))
                           for bar in rows)
            records.append(dict(mark, record_type="quote", security_id=sid,
                                kind="STOCK" if sid == SID else "INDEX", volume_shares=10_000_000,
                                turnover_cny=10_000_000 * mark["vwap"]))
        for sid in ("000002.SZ", "000003.SZ"):
            prior = next(row for row in reversed(records) if row.get("security_id") == SID and row.get("timeframe") == "1d")
            records.extend((dict(identity, security_id=sid, listed_date=dates[-1].isoformat(), is_st=True),
                            dict(prior, security_id=sid),
                            dict(sec["quote"], record_type="quote", security_id=sid,
                                 last_price=10.2, prev_close=10, volume_shares=1_000,
                                 turnover_cny=10_100)))
        return records

    def test_verified_market_file_to_published_replay(self):
        rows = self.research_fixture()
        self.assertEqual(self.load(rows), {"inserted": len(rows), "unchanged": 0})
        self.assertEqual(self.load(rows), {"inserted": 0, "unchanged": len(rows)})
        snap = build_snapshot(self.store, CUTOFF, scope_id="test-research")
        self.assertIsInstance(snap["securities"], SecurityInputs)
        self.assertEqual(snap["quality"]["status"], "VALID")
        sec = next(row for row in snap["securities"] if row["security_id"] == SID)
        self.assertEqual((sec["industry"], len(sec["daily"])), ("测试行业", 250))
        result = run_picker(self.store, CUTOFF, scope_id="test-research")
        self.assertEqual(result["status"], "VALID")
        self.assertEqual(result["strategies"]["TR"]["candidates"][0]["security_id"], SID)
        self.assertEqual(get_publication(self.store, result["publication_id"]), result)
        self.assertEqual(run_picker(self.store, CUTOFF, scope_id="test-research"), result)
        self.assertRaises(ValueError, run_picker, self.store, CUTOFF, scope_id="other")
        payload = json.loads(self.store.conn.execute("SELECT payload_json FROM picker_data_snapshot").fetchone()[0])
        self.assertNotIn("securities", payload)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM strategy_run").fetchone()[0], 0)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM factor_value").fetchone()[0], 0)

    def test_verified_full_market_live_publication_reaches_today_and_watchlist(self):
        rows = self.research_fixture()
        instruments = {SID: "SZ", "600000.SH": "SH", "920002.BJ": "BJ"}
        mapping = {"000002.SZ": "600000.SH", "000003.SZ": "920002.BJ"}
        for row in rows:
            row["security_id"] = mapping.get(row["security_id"], row["security_id"])
            if row.get("record_type") == "identity":
                row.update(scope_id="ALL_A_SHARES", exchange=instruments[row["security_id"]])
        self.load(rows)

        event = CUTOFF - timedelta(seconds=2)
        archived = [
            {**row, "thscode": row["security_id"]}
            for row in rows if row.get("record_type") == "quote" and row["security_id"] in instruments
        ]
        raw = {"code": 0, "data": {"timestamp": int(event.timestamp() * 1000),
                                  "total": len(archived), "item": archived}}
        content = json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode()
        path = self.root / "synthetic-full-market.json"
        path.write_bytes(content)
        batch = RawBatch("synthetic-full-market", "test", "/synthetic", None, event, CUTOFF,
                         "SUCCESS", hashlib.sha256(content).hexdigest(), str(path),
                         len(archived), event)
        envelope = parse_response(raw, CUTOFF)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(CUTOFF.timestamp(), tz)

        with patch("ati.data.intraday_collector.datetime", Clock), patch(
            "ati.data.intraday_collector.FuyaoClient"
        ) as client:
            client.return_value.market_snapshot_all.return_value = [(envelope, batch)]
            capture = collect_intraday(load_settings({}), self.store, CUTOFF, index_ids=[])
        self.assertEqual(capture["status"], "SUCCESS")
        self.assertEqual(capture["equities"], 3)

        with patch("ati.picker.datetime", Clock), patch("ati.watchlist.datetime", Clock):
            publication = run_picker(self.store, Clock.fromisoformat(CUTOFF.isoformat()), mode="LIVE")
            board = read_dashboard(f"sqlite:///{self.root / 'picker.db'}")
        self.assertEqual(publication["quality"]["expected_equities"], 3)
        self.assertEqual(publication["quality"]["trade_status_count"], 3)
        self.assertEqual(publication["quality"]["limit_prices_count"], 3)
        self.assertEqual(publication["quality"]["benchmark_quote_count"], 1)
        self.assertEqual(publication["quality"]["industry_membership_count"], 3)
        self.assertEqual(publication["quality"]["context_reasons"], [])
        self.assertEqual(publication["status"], "VALID")
        self.assertEqual(board["cutoff"], publication["decision_cutoff"])
        self.assertEqual(set(board["strategies"]), {"TR", "BR", "OR", "DV"})
        self.assertEqual(board["strategies"]["TR"]["candidates"][0]["security_id"], SID)
        self.assertEqual(len(board["watchlist"]), 1)
        self.assertEqual(board["watchlist"][0]["security_id"], SID)
        self.assertIn("TR", board["watchlist"][0]["strategy_ids"])
        self.assertEqual(board["watchlist"][0]["first_seen"], CUTOFF.date().isoformat())
        for table in ("signal_snapshot", "strategy_run", "factor_value", "signal_rejection"):
            self.assertEqual(self.store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_atomic_and_excludes_late_revisions_and_incomplete_bars(self):
        rows = self.research_fixture()
        duplicate = dict(rows[0], name="conflicting name")
        with self.assertRaisesRegex(ValueError, "conflicting observation"):
            self.load([*rows, duplicate])
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM picker_bar").fetchone()[0], 0)
        self.load(rows)
        final = next(row for row in reversed(rows) if row.get("security_id") == SID and row.get("timeframe") == "5m")
        self.load([dict(final, received_at=(CUTOFF + timedelta(seconds=1)).isoformat(), close=final["open"]),
                   dict(final, timeframe="1m", bar_start=(CUTOFF - timedelta(minutes=1)).isoformat(),
                        is_complete=False, event_time=(CUTOFF - timedelta(seconds=10)).isoformat(),
                        received_at=(CUTOFF - timedelta(seconds=9)).isoformat()),
                   dict(rows[0], name="later identity", received_at=(CUTOFF + timedelta(seconds=1)).isoformat())])
        sec = next(row for row in build_snapshot(self.store, CUTOFF, scope_id="test-research")["securities"]
                   if row["security_id"] == SID)
        self.assertEqual(sec["name"], rows[0]["name"])
        self.assertEqual(sec["bars_5m"][-1]["close"], final["close"])
        self.assertEqual(sec["bars_5m"][-1]["bar_end"], timestamp(CUTOFF).isoformat())

    def test_identity_trade_status_and_price_limits_expire_at_session_end(self):
        rows = self.research_fixture()
        earlier = "2026-12-17T14:00:00+08:00"
        rows[0].update(valid_from=earlier, event_time=earlier, received_at=earlier)
        self.load(rows)
        sec = next(row for row in build_snapshot(self.store, CUTOFF, scope_id="test-research")["securities"]
                   if row["security_id"] == SID)
        self.assertEqual(sec["trade_status"], "UNKNOWN")
        self.assertNotIn("limit_down", sec)
        self.assertNotIn("limit_up", sec)

    def test_full_market_rejects_unverified_scope_and_scheduler_never_calls_l1(self):
        self.load(self.research_fixture())
        full = build_snapshot(self.store, CUTOFF)
        self.assertIn("FULL_MARKET_SCOPE_UNVERIFIED", full["quality"]["reasons"])
        for cutoff in ("14:30:00", "14:35:00", "14:40:00", "14:45:00"):
            key = f"picker-signal:2026-12-18T{cutoff.replace('14:', '06:')}+00:00"
            job, _ = self.store.begin_job("scheduled_picker", key)
            self.store.finish_job(job, "BLOCKED")
        results = run_due(load_settings({}), self.store, CUTOFF)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "BLOCKED")
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM signal_snapshot").fetchone()[0], 0)
        self.assertEqual(run_due(load_settings({}), self.store, CUTOFF), [])

    def test_capture_archives_cumulative_marks_without_creating_bars(self):
        now = datetime.now(timezone.utc)
        event = now - timedelta(seconds=3)
        raw = {"code": 0, "data": {"timestamp": int(event.timestamp() * 1000), "total": 1, "item": [
            {"thscode": SID, "last_price": 10.2, "prev_price": 10.1, "volume": 10_000, "turnover": 101_000}
        ]}}
        content = json.dumps(raw, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        path = self.root / "raw.json"
        path.write_bytes(content)
        response = parse_response(raw, now)
        batch = RawBatch("test-fuyao", "fuyao", "/api/a-share/prices/snapshot", None,
                         event, now, "SUCCESS", hashlib.sha256(content).hexdigest(), str(path), 1,
                         response.source_timestamp)
        with patch("ati.data.intraday_collector.FuyaoClient") as mock:
            mock.return_value.market_snapshot_all.return_value = [(response, batch)]
            result = collect_intraday(load_settings({}), self.store, now, index_ids=[])
        self.assertEqual(result["status"], "SUCCESS")
        row = self.store.conn.execute("SELECT * FROM picker_capture").fetchone()
        self.assertEqual(row["event_time"], response.source_timestamp.isoformat())
        self.assertEqual(row["received_at"], now.isoformat())
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM quote_snapshot").fetchone()[0], 0)
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM picker_bar").fetchone()[0], 0)

    def test_publish_does_not_upgrade_a_wal_read_snapshot(self):
        self.store.conn.execute("PRAGMA journal_mode=WAL").fetchone()
        writer = Store(f"sqlite:///{self.root / 'picker.db'}", timeout=0)
        self.addCleanup(writer.close)

        def concurrently_commit(*args, **kwargs):
            writer.write(lambda: writer.conn.execute("INSERT INTO trading_calendar VALUES ('2030-01-01',1,NULL,NULL)"))
            return {"status": "BLOCKED"}

        with patch("ati.picker.run_strategies", side_effect=concurrently_commit):
            publication = run_picker(self.store, CUTOFF, scope_id="test-research")
        self.assertEqual(publication["status"], "BLOCKED")
        self.assertEqual(get_publication(self.store, publication["publication_id"]), publication)

    def test_live_manifest_matches_indexed_replay_with_mixed_timeframes_and_receipts(self):
        cutoff = timestamp(CUTOFF)
        eligible = cutoff - timedelta(days=1)
        later = cutoff + timedelta(seconds=1)

        def bar(sid, frame, start, *, source="minute", received=eligible,
                event=eligible, recorded_cutoff=eligible):
            times = [value.isoformat() for value in (start, event, event, received, recorded_cutoff)]
            return (sid, frame, *times, source, 1, "RAW", "{}")

        self.store.conn.executemany("INSERT INTO picker_bar VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            bar("000001.SZ", "5m", eligible),
            bar("000002.SZ", "60m", eligible, received=cutoff),
            bar("000001.SZ", "1d", cutoff - timedelta(days=80), source="日线"),
            bar("000001.SZ", "5m", cutoff - timedelta(days=80)),
            bar("000001.SZ", "1d", cutoff - timedelta(days=600), source="日线"),
            bar("000001.SZ", "15m", eligible, received=later),
            bar("000001.SZ", "1m", eligible, event=later),
            bar("000003.SZ", "5m", eligible, recorded_cutoff=later),
            bar("000004.SZ", "5m", later),
        ])
        snap = {"decision_cutoff": cutoff.isoformat(), "scope_id": "ALL_A_SHARES",
                "quality": {"status": "BLOCKED"}, "source_batch_ids": ["stocks", "market"]}
        replay = _source_manifest(self.store.conn, dict(snap, mode="REPLAY"))
        live = _source_manifest(self.store.conn, dict(snap, mode="LIVE"))
        self.assertEqual(live, replay)
        self.assertEqual(live["external_input_counts"]["picker_bar"], [
            ["minute", 2, cutoff.isoformat()], ["日线", 1, eligible.isoformat()],
        ])
