"""Validate point-in-time data at the strategy boundary."""
from datetime import timedelta
from math import isfinite
from statistics import median

from ..data.asof import eligible as observed, timestamp as _asof_timestamp
from .indicators import atr_series


def timestamp(value):
    try:
        return _asof_timestamp(value)
    except (TypeError, ValueError):
        return None


def number(value):
    try:
        parsed = float(value)
        return parsed if isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def bars(rows, cutoff, *, session_date=None, prior=False):
    selected = {}
    for row in rows or ():
        if not observed(row, cutoff) or row.get("is_complete") not in (True, 1):
            continue
        start, end = timestamp(row.get("bar_start")), timestamp(row.get("bar_end"))
        if not start or not end or not start < end <= timestamp(row["event_time"]):
            continue
        actual_date = end.astimezone(cutoff.tzinfo).date()
        if prior and actual_date >= cutoff.date():
            continue
        if session_date and actual_date != session_date:
            continue
        values = {key: number(row.get(key)) for key in ("open", "high", "low", "close")}
        volume = number(row.get("volume_shares", row.get("volume")))
        turnover = number(row.get("turnover_cny"))
        if any(value is None or value <= 0 for value in values.values()):
            continue
        if values["low"] > min(values["open"], values["close"]) or values["high"] < max(values["open"], values["close"]):
            continue
        receipt = timestamp(row["received_at"])
        if end in selected and selected[end][0] >= receipt:
            continue
        selected[end] = receipt, dict(row, **values, volume=volume, turnover=turnover)
    return [selected[end][1] for end in sorted(selected)]


def return_between(current, previous):
    return current / previous - 1 if current is not None and previous is not None and previous > 0 else None


def market_return(group, quote_price=None, window=1):
    daily = group["daily"]
    if len(daily) < window:
        return None
    intraday = group["bars_5m"]
    price = quote_price if quote_price is not None else intraday[-1]["close"] if intraday else None
    return return_between(price, daily[-window]["close"])


def interval_return(bars):
    return return_between(bars[-1]["close"], bars[-1]["open"]) if bars else None


def recent_contiguous(rows, cutoff, minutes):
    interval = timedelta(minutes=minutes)
    if not rows or cutoff - timestamp(rows[-1]["bar_end"]) > interval:
        return []
    suffix = []
    end = timestamp(rows[-1]["bar_end"])
    for row in reversed(rows):
        start = timestamp(row["bar_start"])
        if timestamp(row["bar_end"]) != end or end - start != interval:
            break
        suffix.append(row)
        end = start
    return suffix[::-1]


def fresh_quote(quote, cutoff, maximum_age_seconds):
    if not observed(quote, cutoff):
        return False
    event = timestamp(quote["event_time"]).astimezone(cutoff.tzinfo)
    return event.date() == cutoff.date() and (cutoff - event).total_seconds() <= maximum_age_seconds


def prepare_security(security, cutoff, policy):
    quote = security.get("quote") or {}
    current = cutoff.date()
    if not fresh_quote(quote, cutoff, policy["maximum_quote_age_seconds"]):
        quote = {}
    daily = bars(security.get("daily"), cutoff, prior=True)
    intraday = {minutes: recent_contiguous(
        bars(security.get(f"bars_{minutes}m"), cutoff, session_date=current), cutoff, minutes
    ) for minutes in (5, 15)}
    if daily and daily[-1].get("price_basis", security.get("daily_price_basis")) in {"FORWARD", "BACKWARD"}:
        previous = number(quote.get("prev_close"))
        # The current quote is raw. Its previous close identifies the price level
        # of the last completed session without consulting future adjustments.
        if previous is not None and previous > 0:
            ratio = previous / daily[-1]["close"]
            daily = [dict(bar, **{key: bar[key] * ratio for key in ("open", "high", "low", "close")})
                     for bar in daily]
        else:
            daily = []
    result = dict(security, quote=quote, daily=daily, bars_5m=intraday[5], bars_15m=intraday[15])
    result["bars_60m"] = bars(security.get("bars_60m"), cutoff)
    result["industry_daily"] = bars(security.get("industry_daily"), cutoff, prior=True)
    result["industry_bars_5m"] = bars(security.get("industry_bars_5m"), cutoff, session_date=current)
    result["industry_bars_15m"] = bars(security.get("industry_bars_15m"), cutoff, session_date=current)
    result["price"] = number(quote.get("last_price"))
    vwap = number(quote.get("vwap"))
    volume = number(quote.get("volume_shares"))
    turnover = number(quote.get("turnover_cny"))
    result["vwap"] = vwap if vwap is not None and vwap > 0 else turnover / volume if turnover and volume and volume > 0 else None
    result["atr"] = atr_series(daily, policy["indicators"]["atr"])
    return result


def risk_checks(sec, policy):
    """Return readiness and the first hard exclusion, if any."""
    limits = (number(sec.get("limit_down")), number(sec.get("limit_up")))
    price = sec["price"]
    if sec.get("is_st") in (True, 1) or sec.get("trade_status") == "SUSPENDED":
        return True, "风险证券或停牌"
    risk = sec.get("risk_status")
    if isinstance(risk, str) and risk in {
        "HIGH", "DELISTING", "FRAUD", "ILLEGAL", "DETERIORATION", "DELISTING_RISK", "BLOCKED",
    }:
        return True, "重大风险事件"
    if sec.get("is_st") not in (False, True) or sec.get("trade_status") in (None, "", "UNKNOWN"):
        return False, "缺少证券状态"
    if sec["trade_status"] != "TRADING":
        return True, "风险证券或停牌"
    if price is None or any(value is None for value in limits) or not 0 < limits[0] < limits[1]:
        return False, "缺少有效行情或涨跌停价"
    if price <= limits[0] or price >= limits[1]:
        return True, "价格触及涨跌停"
    conditions = policy["risk"]
    daily = sec["daily"]
    if len(daily) < max(conditions["minimum_trade_age"], conditions["turnover_window"]):
        return False, "有效日线不足"
    values = [bar["turnover"] for bar in daily[-conditions["turnover_window"]:]]
    if any(value is None or value < 0 for value in values):
        return False, "缺少历史成交额"
    if median(values) < conditions["minimum_median_turnover"]:
        return True, "历史成交额不足"
    if price / limits[0] - 1 <= conditions["near_limit_fraction"] or limits[1] / price - 1 <= conditions["near_limit_fraction"]:
        return True, "价格过于接近涨跌停"
    if all(bar.get("is_limit_down") in (True, 1) or
           (number(bar.get("limit_down")) is not None and bar["close"] <= number(bar["limit_down"]))
           for bar in daily[-conditions["consecutive_down_limits"]:]):
        return True, "连续跌停"
    quote = sec["quote"]
    gap = return_between(number(quote.get("open", quote.get("open_price"))), number(quote.get("prev_close")))
    if gap is not None and abs(gap) > conditions["max_open_gap"]:
        return True, "开盘跳空过大"
    return True, None
