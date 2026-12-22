from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from ati.adapters.fuyao import FuyaoDailyLimitError, RawBatch
from ati.config import load_settings
from ati.data.daily_refresh import _store_batch, _universe, refresh_daily
from ati.data.snapshot import _bars, _identities
from ati.db.store import Store


class FakeFuyao:
    def __init__(self, received, sessions):
        self.received_at = received
        self.days = sessions
        self.requests = []
        self.drop = set()
        self.zero = set()
        self.limit = False
        self.names = {"000001.SZ": "平安银行", "600000.SH": "浦发银行", "920001.BJ": "北交所测试"}

    def current_a_shares_all(self):
        return [self._respond({"item": [
            {"thscode": sid, "name": name, "exchange": sid.rsplit(".", 1)[1], "list_date": "1999-01-01"}
            for sid, name in self.names.items()
        ], "total": len(self.names)})]

    def _respond(self, data):
        key = sha256(repr((data, self.received_at, len(self.requests))).encode()).hexdigest()
        batch = RawBatch(key, "fuyao", "/test", None, self.received_at, self.received_at,
                         "SUCCESS", key, "/test", len(data["item"]), None)
        return SimpleNamespace(data=data), batch

    def trading_days(self, start, end):
        self.requests.append(("CALENDAR", start, end))
        days = [day for day in self.days if start <= day.strftime("%Y%m%d") <= end]
        return self._respond({"item": [{"date": day.strftime("%Y%m%d")} for day in days]})

    def _history(self, codes, start, end, adjust):
        self.requests.append(("HISTORY", codes, start, end))
        if self.limit:
            raise FuyaoDailyLimitError("daily quota")
        items = [{"thscode": code, "item": [
            {"date": day.isoformat(), "open_price": 10, "high_price": 11, "low_price": 9,
             "close_price": 10, "volume": 0 if (code, day) in self.zero else 100,
             "turnover": 0 if (code, day) in self.zero else 1000}
            for day in self.days
            if start <= int(datetime.fromisoformat(f"{day}T00:00:00+08:00").timestamp()*1000) <= end
        ]} for code in codes if code not in self.drop]
        return self._respond({"interval": "1d", "adjust": adjust, "item": items})

    def daily_history_batch(self, codes, start, end, adjust):
        return self._history(codes, start, end, adjust)

    def request_and_save(self, endpoint, params):
        return self._history(params["thscodes"].split(","), params["start"], params["end"], None)


class DailyRefreshTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(f"sqlite:///{Path(folder.name) / 'ati.db'}")
        self.addCleanup(self.store.close)
        self.store.migrate()
        self.settings = load_settings({"FUYAO_REQUEST_GAP_SECONDS": "0"})
        self.latest = date(2026, 12, 21)
        self.days = sorted(self.latest - timedelta(days=n) for n in range(385)
                           if (self.latest - timedelta(days=n)).weekday() < 5)
        self.now = datetime.fromisoformat("2026-12-21T16:15:00+08:00")
        self.fuyao = FakeFuyao(self.now, self.days)

    def refresh(self, **options):
        defaults = {"codes": ["000001.SZ"], "index_ids": ["000985.SH"], "now": self.now, "client": self.fuyao}
        return refresh_daily(self.settings, self.store, **(defaults | options))

    def test_ready_d1_with_suspension_gap_append_and_past_asof(self):
        self.fuyao.zero.add(("000001.SZ", self.days[-4]))
        first = self.refresh()
        self.assertEqual(first["status"], "SUCCESS", first)
        self.assertEqual(first["inserted"], len(self.days) * 2 - 1)
        self.assertEqual(self.refresh()["requests"], 0)
        next_day = self.latest + timedelta(days=1)
        self.days.append(next_day)
        self.now += timedelta(days=1)
        self.fuyao.received_at = self.now
        next_result = self.refresh()
        self.assertEqual(next_result["inserted"], 2)
        self.assertEqual(next_result["requests"], 2)
        expected = int(datetime.fromisoformat("2026-12-22T00:00:00+08:00").timestamp() * 1000)
        self.assertEqual(self.fuyao.requests[-1][2], expected)
        prior_cutoff = datetime.fromisoformat("2026-12-22T14:45:00+08:00")
        prior_index = _bars(self.store.conn, "000985.SH", next_day, prior_cutoff, is_index=True)["daily"]
        self.assertEqual(len(prior_index), 250)
        self.assertEqual(prior_index[-1]["trade_date"], self.latest.isoformat())
        unavailable = _bars(self.store.conn, "000985.SH", self.latest, self.now - timedelta(days=2), is_index=True)
        self.assertEqual(unavailable["daily"], [])

    def test_envelope_success_with_omitted_or_halted_codes_reports_incomplete(self):
        self.fuyao.drop.add("000002.SZ")
        self.fuyao.zero.add(("000001.SZ", self.latest))
        result = self.refresh(codes=["000001.SZ", "000002.SZ"])
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(result["gap_examples"]["STOCK:000002.SZ"]["reason"], "SYMBOL_GROUP_MISSING")
        self.assertEqual(result["gap_examples"]["STOCK:000001.SZ"]["reason"], "LATEST_SESSION_MISSING")
        self.assertEqual(result["ready"], 1)

    def test_daily_quota_stops_remaining_batches(self):
        self.fuyao.limit = True
        result = self.refresh(codes=[f"{n:06d}.SZ" for n in range(1, 22)])
        self.assertEqual((result["status"], result["stop_reason"], result["requests"]),
                         ("FAILED", "FUYAO_DAILY_QUOTA", 1))

    def test_suspension_checkpoint_limits_following_refresh_to_new_sessions(self):
        sid = "000001.SZ"
        self.fuyao.zero.update((sid, day) for day in self.days[-100:])
        result = self.refresh(index_ids=[])
        self.assertEqual(result["status"], "PARTIAL")
        next_day = self.latest + timedelta(days=1)
        self.days.append(next_day)
        self.now += timedelta(days=1)
        self.fuyao.received_at = self.now
        self.fuyao.zero.add((sid, next_day))
        later = self.refresh(index_ids=[])
        expected_start = int(datetime.fromisoformat(f"{next_day}T00:00:00+08:00").timestamp()*1000)
        self.assertEqual(self.fuyao.requests[-1][2], expected_start)
        self.assertEqual((later["status"], later["inserted"]), ("PARTIAL", 0))
        self.assertEqual(self.refresh(index_ids=[])["requests"], 0)

    def test_universe_change_preserves_effective_receipt_and_unchanged_rows(self):
        _universe(self.fuyao, self.store)
        before = self.now
        self.fuyao.received_at += timedelta(days=1)
        _universe(self.fuyao, self.store)
        count = self.store.conn.execute("SELECT COUNT(*) FROM security_master_snapshot").fetchone()[0]
        self.assertEqual(count, 3)
        self.fuyao.names["000001.SZ"] = "ST 测试"
        self.fuyao.received_at += timedelta(days=1)
        _universe(self.fuyao, self.store)
        old = _identities(self.store.conn, before)["000001.SZ"]
        new = _identities(self.store.conn, self.fuyao.received_at)["000001.SZ"]
        self.assertEqual((old["name"], old["is_st"]), ("平安银行", 0))
        self.assertEqual((new["name"], new["is_st"]), ("ST 测试", 1))
        self.assertEqual(datetime.fromisoformat(new["received_at"]), self.fuyao.received_at)

    def test_earlier_receipt_is_retained_if_identical_later_response_committed_first(self):
        sid = "000001.SZ"
        start = int(datetime.fromisoformat(f"{self.latest}T00:00:00+08:00").timestamp() * 1000)
        earlier = self.fuyao.daily_history_batch([sid], start, start, "none")
        self.fuyao.received_at += timedelta(hours=1)
        later = self.fuyao.daily_history_batch([sid], start, start, "none")
        for envelope, batch in (later, earlier):
            _store_batch(self.store, "STOCK", [sid], envelope, batch, self.days, self.latest, self.latest)
        eligible_date = self.latest + timedelta(days=1)
        known = _bars(self.store.conn, sid, eligible_date, self.now + timedelta(minutes=1))["daily"]
        self.assertEqual(len(known), 1)
        self.assertEqual(datetime.fromisoformat(known[0]["received_at"]), self.now)
