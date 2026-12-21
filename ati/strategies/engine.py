"""Point-in-time strategy selection with independent publication lists."""
from collections import Counter
from datetime import timedelta
from heapq import nsmallest
from zoneinfo import ZoneInfo

from .config import STRATEGY_IDS, load_config, parameter_hash, validate_config
from .inputs import (
    bars, fresh_quote, interval_return, market_return, number, observed,
    prepare_security, recent_contiguous, return_between, risk_checks, timestamp,
)
from .rules import RULES


def _mark(group, cutoff, policy):
    quote = group.get("quote") or {}
    if fresh_quote(quote, cutoff, policy["maximum_quote_age_seconds"]):
        value = number(quote.get("last_price", quote.get("close")))
        if value is not None and value > 0:
            return value
    completed = group["bars_5m"]
    return completed[-1]["close"] if completed else None


def _point_windows(group, cutoff, policy):
    tolerance = timedelta(seconds=policy["quote_point_tolerance_seconds"])
    maximum_age = timedelta(seconds=policy["maximum_quote_age_seconds"])
    cadence = timedelta(minutes=5)
    target = timedelta(minutes=15)
    points = {}
    for point in group.get("quote_points", ()):
        if not observed(point, cutoff):
            continue
        stamp = timestamp(point["event_time"]).astimezone(cutoff.tzinfo)
        price = number(point.get("last_price"))
        if stamp.date() != cutoff.date() or price is None or price <= 0:
            continue
        if point.get("scheduled_at"):
            slot = timestamp(point["scheduled_at"])
            if slot is None:
                continue
            slot = slot.astimezone(cutoff.tzinfo)
        else:
            minute = stamp.replace(second=0, microsecond=0) - timedelta(minutes=stamp.minute % 5)
            slot = minute + cadence if stamp - minute > cadence / 2 else minute
        if (slot.date() != cutoff.date() or slot > cutoff or slot.minute % 5 or slot.second or slot.microsecond
                or abs(stamp - slot) > tolerance):
            continue
        # A slot is only a pairing key. Returns and freshness use the observed timestamps.
        existing = points.get(slot)
        if existing is None or (abs(stamp - slot), -timestamp(point["received_at"]).timestamp()) < existing[:2]:
            points[slot] = (abs(stamp - slot), -timestamp(point["received_at"]).timestamp(), stamp, price)
    windows = {}
    for end, (_, _, end_time, end_price) in points.items():
        start = end - target
        if cutoff - end_time > maximum_age or start not in points:
            continue
        _, _, start_time, start_price = points[start]
        if abs(end_time - start_time - target) <= tolerance:
            windows[end] = (return_between(end_price, start_price), start_time, end_time)
    return windows


def _late_comparison(stock, market, cutoff, policy):
    stock_bars, market_bars = stock["bars_15m"], market["bars_15m"]
    if stock_bars and market_bars and timestamp(stock_bars[-1]["bar_end"]) == timestamp(market_bars[-1]["bar_end"]):
        stock_bar, market_bar = stock_bars[-1], market_bars[-1]
        return interval_return(stock_bars), interval_return(market_bars), {
            "source": "15m_bar",
            "stock": {"start": stock_bar["bar_start"], "end": stock_bar["bar_end"]},
            "market": {"start": market_bar["bar_start"], "end": market_bar["bar_end"]},
        }
    stock_windows = _point_windows(stock, cutoff, policy)
    tolerance = timedelta(seconds=policy["quote_point_tolerance_seconds"])
    for slot in sorted(stock_windows.keys() & market["point_windows"].keys(), reverse=True):
        stock_return, stock_start, stock_end = stock_windows[slot]
        market_return_value, market_start, market_end = market["point_windows"][slot]
        if abs(stock_start - market_start) <= tolerance and abs(stock_end - market_end) <= tolerance:
            return stock_return, market_return_value, {
                "source": "quote_points",
                "stock": {"start": stock_start.isoformat(), "end": stock_end.isoformat()},
                "market": {"start": market_start.isoformat(), "end": market_end.isoformat()},
            }
    return None, None, {}


def _benchmark(group, cutoff, policy):
    current = cutoff.date()
    prepared = dict(group, daily=bars(group.get("daily"), cutoff, prior=True),
                    bars_5m=recent_contiguous(bars(group.get("bars_5m"), cutoff, session_date=current), cutoff, 5),
                    bars_15m=recent_contiguous(bars(group.get("bars_15m"), cutoff, session_date=current), cutoff, 15))
    prepared["price"] = _mark(prepared, cutoff, policy)
    prepared["point_windows"] = _point_windows(prepared, cutoff, policy)
    return prepared


def _market_state(market, policy):
    conditions = policy["market"]
    breadth, change = number(market.get("breadth")), market_return(market, market["price"])
    if change is None:
        return "UNKNOWN"
    if change <= conditions["panic_return"] or breadth is not None and breadth <= conditions["panic_breadth"]:
        return "PANIC"
    history = market["daily"]
    window = policy["indicators"]["relative_window"]
    previous_regime = return_between(history[-1]["close"], history[-1-window]["close"]) if len(history) > window else None
    if (change >= conditions["recovery_return"] and previous_regime is not None
            and previous_regime <= -conditions["minimum_regime_return"]):
        return "RECOVERY"
    if (breadth is not None and breadth < conditions["bear_breadth"]
            or previous_regime is not None and previous_regime < -conditions["minimum_regime_return"] and change < 0):
        return "BEAR"
    if (breadth is not None and breadth >= conditions["bull_breadth"]
            or previous_regime is not None and previous_regime > conditions["minimum_regime_return"] and change >= 0):
        return "BULL"
    return "SIDEWAYS"


def market_router(snapshot, policy):
    cutoff = timestamp(snapshot.get("decision_cutoff"))
    if cutoff is None:
        return "UNKNOWN"
    cutoff = cutoff.astimezone(ZoneInfo(policy["timezone"]))
    return _market_state(_benchmark(snapshot.get("market") or {}, cutoff, policy), policy)


def _vwap_at_15(sec, cutoff):
    if not sec["bars_15m"]:
        return None
    end = timestamp(sec["bars_15m"][-1]["bar_end"])
    for point in sec.get("quote_points", ()):
        if not observed(point, cutoff) or timestamp(point["event_time"]) != end:
            continue
        vwap = number(point.get("vwap"))
        volume, turnover = number(point.get("volume_shares")), number(point.get("turnover_cny"))
        if vwap is not None and vwap > 0:
            return vwap
        if volume and turnover and volume > 0:
            return turnover / volume
    completed = sec["bars_15m"][-1]
    volume, turnover = completed["volume"], completed["turnover"]
    if volume and turnover and volume > 0 and turnover > 0:
        return turnover / volume
    return None


def _security(security, cutoff, policy, market):
    sec = prepare_security(security, cutoff, policy)
    sec["stock_return_15"], sec["market_return_15"], sec["late_return_evidence"] = _late_comparison(sec, market, cutoff, policy)
    industry = {"daily": sec["industry_daily"], "bars_5m": sec["industry_bars_5m"],
                "quote": sec.get("industry_quote")}
    sec["industry_return"] = market_return(industry, _mark(industry, cutoff, policy))
    change = market_return(market, market["price"])
    sec["industry_relative_return"] = sec["industry_return"] - change if None not in (sec["industry_return"], change) else None
    sec["vwap_15m"] = _vwap_at_15(sec, cutoff)
    return sec


def _calibration(rows, cutoff, policy, hash_value):
    index = {sid: {"scores": [], "returns": []} for sid in STRATEGY_IDS}
    for row in rows:
        sid = row.get("strategy_id")
        observed_at = timestamp(row.get("available_at"))
        earlier_cutoff = timestamp(row.get("decision_cutoff"))
        if (sid not in index or not observed_at or not earlier_cutoff or not earlier_cutoff <= observed_at < cutoff
                or row.get("parameter_hash") != hash_value):
            continue
        score = number(row.get("raw_score"))
        net = number(row.get("net_return"))
        if score is not None:
            index[sid]["scores"].append(score)
        if net is not None and row.get("out_of_sample") is True and row.get("horizon_days") == 3:
            index[sid]["returns"].append(net)
    return index


def _deduplicated(candidates, index, policy):
    joined = {}
    for sid, group in candidates.items():
        scores = index[sid]["scores"]
        returns = index[sid]["returns"]
        for candidate in group["candidates"]:
            raw = candidate["raw_score"]
            sample_count = len(scores)
            historical = ((sum((score < raw) + .5 * (score == raw) for score in scores)) / sample_count
                          if sample_count >= policy["minimum_calibration_samples"] else None)
            candidate["historical_percentile"] = historical
            candidate["calibration_sample_count"] = sample_count
            oos_count = len(returns)
            candidate["oos_sample_count"] = oos_count
            # A neutral value lets the display remain stable during calibration warm-up.
            strength = historical if historical is not None else 0.5
            oos = sum(returns) / oos_count if oos_count >= policy["minimum_oos_samples"] else 0
            adjustment = max(-1, min(1, oos / policy["oos_return_scale"])) * policy["oos_weight"]
            penalty = policy["risk_penalties"].get(candidate["risk_level"], 0)
            candidate["merge_priority"] = strength * candidate["route_multiplier"] + adjustment - penalty
            current = joined.setdefault(candidate["security_id"], {})
            current[sid] = candidate
    union = []
    for strategies in joined.values():
        best = min(strategies.values(), key=lambda row: (-row["merge_priority"], row["strategy_id"]))
        union.append(dict(best, strategy_labels=list(strategies), strategy_scores={
            sid: row["raw_score"] for sid, row in strategies.items()
        }))
    return sorted(union, key=lambda row: (-row["merge_priority"], row["security_id"]))


def run_strategies(snapshot, config=None, *, calibration=(), experiments=None):
    policy = config if config is not None else load_config()
    validate_config(policy)
    cutoff_text = snapshot.get("decision_cutoff")
    cutoff = timestamp(cutoff_text)
    quality = snapshot.get("quality") or {"status": "BLOCKED", "reasons": ["缺少数据质量报告"]}
    hash_value = parameter_hash(policy)
    state, market = "UNKNOWN", {}
    if cutoff is not None:
        cutoff = cutoff.astimezone(ZoneInfo(policy["timezone"]))
        market = _benchmark(snapshot.get("market") or {}, cutoff, policy)
        state = _market_state(market, policy)
    effective = timestamp(policy["effective_at"])
    live = (cutoff is not None and effective is not None and effective <= cutoff
            and cutoff.strftime("%H:%M") in policy["decision_times"] and cutoff.second == 0 and cutoff.microsecond == 0)
    available = live and state != "UNKNOWN" and quality.get("status") == "VALID"
    routes = policy["market"]["routes"].get(state, {})
    results = {sid: {"status": "BLOCKED", "route": routes.get(sid, ["BLOCKED"])[0],
                     "candidates": [], "candidate_count": 0, "reason": "缺少可用的决策时点或市场数据"}
               for sid in STRATEGY_IDS}
    summary = Counter()
    seen = set()
    if available:
        for security in snapshot.get("securities", ()):
            security_id = security.get("security_id")
            if not security_id or security_id in seen:
                continue
            seen.add(security_id)
            sec = _security(security, cutoff, policy, market)
            ready, hard_reason = risk_checks(sec, policy)
            if not ready:
                continue
            if hard_reason:
                summary["hard_risk"] += 1
                continue
            for sid, evaluate in RULES.items():
                definition = policy["strategies"][sid]
                route, multiplier = routes[sid]
                if not definition["enabled"] or route in {"PAUSED", "OBSERVE"}:
                    continue
                gates, components, reason, evidence = evaluate(sec, market, policy, route)
                if gates is None:
                    continue
                summary[sid] += 1
                if not all(gates.values()):
                    continue
                score = sum(components[key] * weight for key, weight in definition["weights"].items())
                row = {"security_id": security_id, "name": security.get("name") or security_id,
                       "industry": security.get("industry"), "reason": reason, "strategy_id": sid,
                       "strategy_version": definition["version"], "factor_version": policy["factor_version"],
                       "parameter_hash": hash_value, "data_snapshot_id": snapshot.get("data_snapshot_id"),
                       "decision_cutoff": cutoff_text, "eligible": True, "raw_score": score, "score": score,
                       "route_multiplier": multiplier, "risk_level": sec.get("risk_status") or "UNKNOWN",
                       "score_components": components, "gates": gates, "evidence": evidence,
                       "data_asof": sec["quote"]["event_time"], "horizons": policy["horizons"]}
                group = results[sid]
                group["candidate_count"] += 1
                group["candidates"] = nsmallest(policy["max_per_strategy"], [*group["candidates"], row],
                                                key=lambda candidate: (-candidate["raw_score"], candidate["security_id"]))
        for sid, group in results.items():
            route = group["route"]
            if not policy["strategies"][sid]["enabled"]:
                group.update(status="DISABLED", reason="策略已停用")
            elif route in {"PAUSED", "OBSERVE"}:
                group.update(status=route, reason="当前市场状态限制参与")
            elif group["candidates"]:
                group.update(status="VALID", reason="")
            elif summary[sid] or seen and len(seen) == summary["hard_risk"]:
                group.update(status="NO_CANDIDATE", reason="本轮没有通过资格与风险门槛的股票")
            else:
                group.update(status="BLOCKED", reason="缺少此策略所需的可用行情或核验数据")
    index = _calibration(calibration, cutoff, policy, hash_value) if available else {}
    candidates = _deduplicated(results, index, policy) if available else []
    statuses = {group["status"] for group in results.values()}
    if candidates:
        status = "VALID"
    elif available and ("NO_CANDIDATE" in statuses or "BLOCKED" not in statuses):
        status = "NO_CANDIDATE"
    else:
        status = "BLOCKED"
    return {"status": status, "policy_version": policy["policy_version"],
            "factor_version": policy["factor_version"], "parameter_hash": hash_value, "market_state": state,
            "quality": quality, "strategies": results, "candidates": candidates}
