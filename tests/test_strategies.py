from copy import deepcopy
from datetime import datetime, timedelta
from random import Random
from unittest import TestCase

from ati.strategies import load_config, run_strategies
from ati.strategies.divergence import divergence, pivot_lows
from ati.strategies.inputs import bars, timestamp


CUTOFF = datetime.fromisoformat("2026-12-18T14:50:00+08:00")


def bar(end, close, *, opening=None, width=.1, turnover=35_000_000, volume=300_000, minutes=5):
    opening = close if opening is None else opening
    return {"open": opening, "close": close, "low": min(opening, close) - width,
            "high": max(opening, close) + width, "volume_shares": volume, "turnover_cny": turnover,
            "bar_start": (end - timedelta(minutes=minutes)).isoformat(), "bar_end": end.isoformat(),
            "event_time": end.isoformat(), "received_at": end.isoformat(), "source": "test", "is_complete": True}


def daily(closes, width=.1):
    day = CUTOFF.replace(hour=15, minute=0)
    return [bar(day - timedelta(days=len(closes)-i), close, width=width, minutes=330)
            for i, close in enumerate(closes)]


def intraday(values, step=5, *, width=.01):
    end = CUTOFF if step == 5 else CUTOFF.replace(minute=45)
    return [bar(end - timedelta(minutes=step*(len(values)-i-1)), close, opening=opening,
                width=width, turnover=turnover, volume=turnover/close, minutes=step)
            for i, (opening, close, turnover) in enumerate(values)]


def quote(price, prior):
    return {"last_price": price, "prev_close": prior, "vwap": price-.05, "open": prior,
            "event_time": CUTOFF.isoformat(), "received_at": CUTOFF.isoformat(), "source": "test"}


def security(history, price, security_id="000001.SZ"):
    prior = history[-1]["close"]
    m5 = intraday([(price-.3, price-.25, 10_000_000)] * 4 + [(price-.2, price, 16_000_000)])
    m15 = intraday([(price-.4, price-.3, 30_000_000), (price-.3, price-.2, 30_000_000),
                    (price-.2, price-.02, 36_000_000)], 15)
    m15[-1]["session_vwap"] = price-.10
    return {"security_id": security_id, "name": "测试股份", "industry": "行业",
            "trade_status": "TRADING", "is_st": False, "risk_status": "LOW",
            "limit_down": prior*.85, "limit_up": prior*1.15, "quote": quote(price, prior),
            "daily": history, "bars_5m": m5, "bars_15m": m15,
            "industry_daily": daily([100]*250), "industry_quote": quote(102, 100)}


def snapshot(*securities):
    return {"decision_cutoff": CUTOFF.isoformat(), "data_snapshot_id": "test-id",
            "quality": {"status": "VALID"}, "securities": securities,
            "market": {"daily": daily([100]*250), "quote": quote(100.2, 100),
                       "bars_15m": intraday([(100, 100.03, 100_000_000)], 15), "breadth": .60}}


def tr_fixture():
    prices = [10+i*.02 for i in range(250)]
    return security(daily(prices), prices[-1]-.17)


def br_fixture():
    prices = [10+i*.035 for i in range(230)] + [18.05 + (i % 2)*.04 for i in range(20)]
    return security(daily(prices), 18.26)


def or_fixture():
    closes = [20 + i*.01 for i in range(245)] + [22, 21, 20.5, 20, 19.8]
    sec = security(daily(closes), 19.15)
    sec["daily"][-5]["turnover_cny"] = 80_000_000
    sec["daily"][-4]["turnover_cny"] = 79_000_000
    sec["daily"][-1]["turnover_cny"] = 25_000_000
    return sec


def dv_fixture():
    # Two actual lower lows. High-volume gains between the lows raise OBV.
    rng = Random(104)
    series = [20+i*.01 for i in range(205)]
    series += [21.5, 21, 20, 19.5, 18.2, 16, 14, 16, 19, 20, 20.2, 19.9, 20.1]
    series += [20.1 - i*.125 + rng.uniform(-.05, .05) for i in range(28)]
    series += [15.1, 14.9, 14.6, 14.4, 14.2, 14.05, 13.98, 14.2, 14.8, 15.0, 15.3]
    history = daily(series)
    for index, row in enumerate(history[1:], 1):
        row["volume_shares"] = 6_000_000 if row["close"] > history[index-1]["close"] else 300_000
    return security(history, 15.35)


class TestStrategies(TestCase):
    def test_each_strategy_has_independent_positive_path(self):
        for sid, fixture in (("TR", tr_fixture), ("BR", br_fixture), ("OR", or_fixture), ("DV", dv_fixture)):
            with self.subTest(strategy=sid):
                row = run_strategies(snapshot(fixture()))["strategies"][sid]
                self.assertEqual(row["status"], "VALID")
                self.assertEqual(len(row["candidates"]), 1)
                self.assertTrue(row["candidates"][0]["reason"])

    def test_market_and_missing_data_gate_only_affected_strategy(self):
        sec = tr_fixture()
        sec["bars_5m"] = []
        result = run_strategies(snapshot(sec))
        self.assertEqual(result["strategies"]["TR"]["status"], "VALID")
        self.assertEqual(result["strategies"]["BR"]["status"], "BLOCKED")
        panic = snapshot(tr_fixture())
        panic["market"]["quote"] = quote(95, 100)
        self.assertEqual(run_strategies(panic)["strategies"]["TR"]["status"], "PAUSED")

    def test_missing_history_limits_st_and_tradability_fail_closed(self):
        for key, value in (("daily", []), ("limit_up", None), ("is_st", None), ("trade_status", None),
                           ("trade_status", "SUSPENDED"), ("is_st", True), ("risk_status", "FRAUD")):
            with self.subTest(key=key, value=value):
                sec = tr_fixture()
                sec[key] = value
                self.assertEqual(run_strategies(snapshot(sec))["candidates"], [])

    def test_reject_future_or_unfinished_5m_and_provider_divergence_flag(self):
        sec = dv_fixture()
        sec["bars_5m"][-1]["received_at"] = (CUTOFF + timedelta(seconds=1)).isoformat()
        sec["bars_5m"][-2]["is_complete"] = False
        sec["divergence"] = {"triggered": True, "price_divergence_count": 3, "obv_bullish": True}
        self.assertEqual(run_strategies(snapshot(sec))["strategies"]["DV"]["candidates"], [])

    def test_pivot_availability_and_obv_are_independently_required(self):
        sec = dv_fixture()
        config = load_config()
        rule = config["strategies"]["DV"]["conditions"]
        complete = bars(sec["daily"], CUTOFF)
        pivot = pivot_lows(complete, rule["left"], rule["right"])[-1]
        self.assertNotIn(pivot, pivot_lows(complete[:pivot+rule["right"]], rule["left"], rule["right"]))
        detail = divergence(complete, "daily", config["indicators"], rule, price=15.35, atr=1)
        self.assertTrue(detail["qualified"])
        self.assertGreater(timestamp(detail["confirmation_time"]), timestamp(detail["pivot_times"][-1]))
        for index, row in enumerate(sec["daily"][1:], 1):
            row["volume_shares"] = 6_000_000 if row["close"] < sec["daily"][index-1]["close"] else 1
        self.assertEqual(run_strategies(snapshot(sec))["strategies"]["DV"]["candidates"], [])

    def test_top_three_cap_per_strategy_and_unique_union(self):
        fixtures = (tr_fixture, br_fixture, or_fixture, dv_fixture)
        names = [fixture() for fixture in fixtures for _ in range(5)]
        for index, sec in enumerate(names):
            sec["security_id"] = f"{index:06d}.SZ"
        selected = run_strategies(snapshot(*names, deepcopy(names[0])))
        for strategy in selected["strategies"].values():
            self.assertEqual(len(strategy["candidates"]), 3)
        ids = [candidate["security_id"] for candidate in selected["candidates"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertLessEqual(len(ids), 12)

    def test_stale_quote_and_late_5m_receipt_are_unavailable(self):
        sec = tr_fixture()
        stale_time = (CUTOFF - timedelta(seconds=301)).isoformat()
        sec["quote"].update(event_time=stale_time, received_at=stale_time)
        result = run_strategies(snapshot(sec))
        self.assertEqual(result["strategies"]["TR"]["status"], "BLOCKED")

        sec = br_fixture()
        self.assertEqual(run_strategies(snapshot(sec))["strategies"]["BR"]["status"], "VALID")
        sec["bars_5m"][-1]["received_at"] = (CUTOFF + timedelta(seconds=1)).isoformat()
        self.assertEqual(run_strategies(snapshot(sec))["strategies"]["BR"]["status"], "BLOCKED")

    def test_calibration_uses_only_matching_available_historical_evidence(self):
        policy = load_config()
        policy["minimum_calibration_samples"] = 2
        policy["minimum_oos_samples"] = 2
        baseline = run_strategies(snapshot(tr_fixture()), policy)
        reference = baseline["strategies"]["TR"]["candidates"][0]
        self.assertIsNone(reference["historical_percentile"])
        historical = {
            "strategy_id": "TR", "parameter_hash": baseline["parameter_hash"], "raw_score": 0,
            "net_return": 0.02, "horizon_days": 3, "out_of_sample": True,
            "decision_cutoff": (CUTOFF - timedelta(days=7)).isoformat(),
            "available_at": (CUTOFF - timedelta(days=1)).isoformat(),
        }
        calibration = [
            historical, dict(historical, raw_score=1, out_of_sample=False),
            dict(historical, parameter_hash="different-version"),
            dict(historical, available_at=CUTOFF.isoformat()),
            dict(historical, available_at=(CUTOFF + timedelta(seconds=1)).isoformat()),
            dict(historical, strategy_id="BR"),
        ]
        result = run_strategies(snapshot(tr_fixture()), policy, calibration=calibration)
        candidate = result["strategies"]["TR"]["candidates"][0]
        self.assertEqual(candidate["calibration_sample_count"], 2)
        self.assertEqual(candidate["historical_percentile"], 0.5)
        self.assertEqual(candidate["oos_sample_count"], 1)
        self.assertEqual(candidate["raw_score"], reference["raw_score"])

    def test_oversold_requires_verified_risk_and_price_confirmation(self):
        sec = or_fixture()
        sec["risk_status"] = "UNKNOWN"
        self.assertEqual(run_strategies(snapshot(sec))["strategies"]["OR"]["status"], "BLOCKED")
        sec["risk_status"] = "LOW"
        price = sec["quote"]["last_price"]
        sec["quote"]["vwap"] = price + 0.1
        sec["bars_15m"] = intraday([(price + 0.1, price, 30_000_000)] * 3, 15)
        sec["bars_5m"] = intraday([(price + 0.1, price, 10_000_000)] * 5)
        selected = run_strategies(snapshot(sec))["strategies"]["OR"]
        self.assertEqual(selected["status"], "NO_CANDIDATE")
        self.assertEqual(selected["candidates"], [])

    def test_tr_pairs_verified_jittered_points_using_actual_observations(self):
        def point(price, slot, actual):
            return {"last_price": price, "scheduled_at": CUTOFF.replace(minute=slot).isoformat(),
                    "event_time": actual.isoformat(), "received_at": (actual + timedelta(seconds=10)).isoformat(),
                    "source": "archived-quote"}

        def quote_snapshot(start, end, first_slot=35, last_slot=50):
            sec = tr_fixture()
            sec["bars_15m"] = []
            snap = snapshot(sec)
            snap["market"]["bars_15m"] = []
            sec["quote_points"] = [point(14.50, first_slot, start), point(14.81, last_slot, end)]
            snap["market"]["quote_points"] = [point(100, first_slot, start), point(100.06, last_slot, end)]
            return snap, sec

        start, end = CUTOFF.replace(minute=34), CUTOFF.replace(minute=49)
        snap, sec = quote_snapshot(start, end)
        valid = run_strategies(snap)["strategies"]["TR"]
        self.assertEqual(valid["status"], "VALID")
        evidence = valid["candidates"][0]["evidence"]["late_return_evidence"]
        self.assertEqual(evidence["source"], "quote_points")
        self.assertEqual(timestamp(evidence["stock"]["start"]), start)
        self.assertEqual(timestamp(evidence["stock"]["end"]), end)

        sec["quote_points"][-1]["received_at"] = (CUTOFF + timedelta(seconds=1)).isoformat()
        self.assertEqual(run_strategies(snap)["strategies"]["TR"]["status"], "BLOCKED")
        jittered, _ = quote_snapshot(CUTOFF.replace(minute=36), end)
        self.assertEqual(run_strategies(jittered)["strategies"]["TR"]["status"], "BLOCKED")
        stale, _ = quote_snapshot(CUTOFF.replace(minute=29), CUTOFF.replace(minute=44), 30, 45)
        self.assertEqual(run_strategies(stale)["strategies"]["TR"]["status"], "BLOCKED")
