"""Independent strategy gates over the same point-in-time security record."""
from statistics import mean, median

from .divergence import divergence
from .indicators import bollinger_lower, ema, obv, rsi
from .inputs import interval_return, market_return, number, return_between


def unit(value):
    return min(1.0, max(0.0, value))


def result(gates, values, reason, **evidence):
    return gates, values, reason, evidence


def missing():
    return None, {}, "", {}


def activity(bars, indicators):
    lookback = indicators["activity_bars"]
    recent = bars[-lookback-1:]
    if len(recent) <= lookback or any(bar["turnover"] is None or bar["turnover"] < 0 for bar in recent):
        return None
    baseline = median(bar["turnover"] for bar in recent[:-1])
    return recent[-1]["turnover"] / baseline if baseline > 0 else None


def local_break(bars, indicators):
    count = indicators["local_high_bars"]
    return len(bars) > count and bars[-1]["close"] > max(bar["high"] for bar in bars[-count-1:-1])


def tr(sec, market, policy, route):
    c = policy["strategies"]["TR"]["conditions"]
    i = policy["indicators"]
    daily = sec["daily"]
    stock_late, market_late = sec["stock_return_15"], sec["market_return_15"]
    sector = sec["industry_return"]
    window = i["relative_window"]
    stock_rel = market_return(sec, sec["price"], window)
    market_rel = market_return(market, market["price"], window)
    if (len(daily) < max(i["ma_long"], i["ma_short"] + i["ma_slope_lag"], c["swing_window"])
            or not sec["atr"][-1] or None in (stock_late, market_late, stock_rel, market_rel, sector, sec["vwap"])):
        return missing()
    closes = [bar["close"] for bar in daily]
    short, long, lag = i["ma_short"], i["ma_long"], i["ma_slope_lag"]
    ma = mean(closes[-short:])
    depth = (max(bar["high"] for bar in daily[-c["swing_window"]:]) - sec["price"]) / sec["atr"][-1]
    relative = stock_rel - market_rel
    late = stock_late - market_late
    strict = route == "STRICT"
    gates = {"trend": ma > mean(closes[-long:]) and ma > mean(closes[-short-lag:-lag]),
             "relative_strength": relative > (c["strict_relative_strength"] if strict else 0),
             "pullback": c["depth"][0] <= depth <= c["depth"][1],
             "tail_recovery": sec["price"] > sec["vwap"] and stock_late > 0 and late > 0,
             "industry": sector >= c["strict_industry_floor" if strict else "industry_floor"]}
    width = max(c["ideal_depth"] - c["depth"][0], c["depth"][1] - c["ideal_depth"])
    values = {"relative_strength": unit(relative / c["relative_scale"]),
              "late_relative_strength": unit(late / c["late_relative_scale"]),
              "pullback_quality": unit(1 - abs(depth - c["ideal_depth"]) / width)}
    return result(gates, values, f"均线上行，回调 {depth:.2f} ATR，尾盘站回 VWAP 并跑赢大盘",
                  pullback_depth=depth, relative_strength=relative, late_relative_strength=late,
                  late_return_evidence=sec["late_return_evidence"])


def br(sec, market, policy, route):
    c = policy["strategies"]["BR"]["conditions"]
    i = policy["indicators"]
    daily, atr = sec["daily"], sec["atr"]
    window, reference = c["window"], c["reference_window"]
    activity_ratio = activity(sec["bars_5m"], i)
    industry_rel = sec["industry_relative_return"]
    if (len(daily) < max(window + reference, i["atr"] + reference, i["ma_long"])
            or None in (sec["vwap"], activity_ratio, industry_rel) or not atr[-1]):
        return missing()
    widths = []
    for end in range(len(daily) - reference, len(daily) + 1):
        recent = daily[end-window:end]
        widths.append((max(bar["high"] for bar in recent) - min(bar["low"] for bar in recent)) / atr[end-1])
    width = widths[-1]
    reference_rank = sum((value < width) + .5 * (value == width) for value in widths[:-1]) / reference
    high = max(bar["high"] for bar in daily[-window:])
    distance = (sec["price"] - high) / atr[-1]
    closes = [bar["close"] for bar in daily]
    drift = abs(closes[-1] - closes[-window]) / atr[-1]
    strict = route in {"STRICT", "SELECTIVE"}
    gates = {"trend": mean(closes[-i["ma_short"]:]) > mean(closes[-i["ma_long"]:]),
             "platform": reference_rank <= c["strict_width_percentile" if strict else "maximum_width_percentile"]
                         and drift <= c["maximum_platform_drift_atr"],
             "breakout": 0 < distance <= c["maximum_distance"],
             "vwap": sec["price"] > sec["vwap"],
             "activity": activity_ratio >= (c["strict_activity"] if strict else i["activity_improves"]),
             "industry": industry_rel > 0}
    lower, upper = c["ideal_distance"]
    offset = max(lower - distance, distance - upper, 0)
    values = {"compression": 1 - reference_rank, "breakout_quality": unit(1 - offset / c["maximum_distance"]),
              "trade_activity": unit(activity_ratio / c["activity_scale"]),
              "industry_strength": unit(industry_rel / c["industry_scale"])}
    return result(gates, values, f"平台宽度位于历史 {reference_rank:.0%} 分位，放量突破 {distance:.2f} ATR",
                  width_percentile=reference_rank, breakout_distance=distance, activity=activity_ratio)


def reversal(sec, i):
    bars = sec["bars_5m"]
    late = interval_return(sec["bars_15m"])
    ratio = activity(bars, i)
    if None in (late, ratio, sec["vwap"]) or len(bars) <= i["local_high_bars"]:
        return None
    return {"above_vwap": sec["price"] > sec["vwap"],
            "positive_15m": late > 0,
            "local_break": local_break(bars, i),
            "activity": ratio >= i["activity_improves"] and interval_return(bars) > 0,
            "renewed_selling": ratio >= i["selloff_activity"] and interval_return(bars) <= i["selloff_return"]}


def oversold(sec, market, policy, route):
    c = policy["strategies"]["OR"]["conditions"]
    i = policy["indicators"]
    daily = sec["daily"]
    price = sec["price"]
    confirm = reversal(sec, i)
    required = max(i["ma_short"], i["rsi_oversold"], i["bollinger"][0], c["obv_window"], policy["risk"]["turnover_window"])
    if (len(daily) < required or not sec["atr"][-1] or not confirm
            or sec.get("risk_status") not in {"LOW", "MEDIUM", "CLEAR"}
            or sec["industry_return"] is None):
        return missing()
    turnover = [bar["turnover"] for bar in daily[-policy["risk"]["turnover_window"]:]]
    recent = daily[-c["obv_window"]:]
    if any(bar["volume"] is None or bar["volume"] < 0 for bar in recent):
        return missing()
    closes = [bar["close"] for bar in daily]
    loss3, loss5 = (return_between(price, closes[-window]) for window in (3, 5))
    atr_loss = (closes[-5] - price) / sec["atr"][-1]
    bias = price / mean(closes[-i["ma_short"]:]) - 1
    rsi6 = rsi(closes + [price], i["rsi_oversold"])[-1]
    bollinger = bollinger_lower(closes, *i["bollinger"])
    baseline = median(turnover)
    declining = [bar["turnover"] for index, bar in enumerate(daily[-5:], len(daily)-5)
                 if bar["close"] < closes[index-1]]
    panic_turnover = baseline > 0 and any(value >= baseline * c["panic_turnover"] for value in declining)
    turnover_decay = panic_turnover and len(declining) > 1 and declining[-1] <= max(declining[:-1]) * c["volume_decay"]
    bars = sec["bars_5m"]
    low_bar = min(bars, key=lambda bar: bar["low"])
    width = low_bar["high"] - low_bar["low"]
    wick = width > 0 and (min(low_bar["close"], low_bar["open"]) - low_bar["low"]) / width >= c["wick_fraction"]
    volume_line = obv(recent)
    earlier_low = min(range(len(recent)-1), key=lambda index: recent[index]["low"])
    obv_holds = recent[-1]["low"] < recent[earlier_low]["low"] and volume_line[-1] > volume_line[earlier_low]
    exhaustion_count = sum((turnover_decay, wick, obv_holds))
    confirmation_count = sum(value for key, value in confirm.items() if key != "renewed_selling")
    severe = max(loss3 / c["loss_3d"], loss5 / c["loss_5d"], atr_loss / c["loss_atr"])
    accelerating = return_between(price, closes[-1]) <= c["acceleration_return"] and not confirm["local_break"]
    gates = {"selloff": severe >= 1, "bias": bias <= c["bias"],
             "exhaustion": exhaustion_count >= c["minimum_exhaustion_evidence"],
             "reversal": confirmation_count >= c["strict_confirmations" if route == "STRICT" else "minimum_confirmations"],
             "selling_risk": not (accelerating or confirm["renewed_selling"])}
    values = {"selloff": unit(severe / 2), "bias": unit(bias / c["deep_bias"]),
              "oversold": unit((c["rsi_ceiling"] - rsi6) / c["rsi_ceiling"]) / 2 + 0.5 * (price < bollinger),
              "exhaustion": exhaustion_count / 3, "late_reversal": confirmation_count / 4}
    day_open = number(sec["quote"].get("open", sec["quote"].get("open_price")))
    day_span = (max(bar["high"] for bar in bars) - min(bar["low"] for bar in bars)) / closes[-1]
    return result(gates, values, f"恐慌性超跌待核验，MA20 乖离 {bias:.1%}，尾盘反弹满足 {confirmation_count} 项",
                  loss_3d=loss3, loss_5d=loss5, bias20=bias, rsi6=rsi6, atr_loss=atr_loss,
                  bollinger_deviation=return_between(price, bollinger), price_drawdown=return_between(price, max(bar["high"] for bar in daily[-i["ma_short"]:])),
                  observed_intraday_range=day_span, opening_gap=return_between(day_open, closes[-1]),
                  panic_turnover=panic_turnover, industry_panic=sec["industry_return"] <= c["industry_panic_return"],
                  extreme_bias=bias <= c["extreme_bias"], exhaustion_count=exhaustion_count,
                  rebound=confirm, event_verification="待人工核验")


def dv(sec, market, policy, route):
    c = policy["strategies"]["DV"]["conditions"]
    i = policy["indicators"]
    confirm = reversal(sec, i)
    if not confirm or not sec["atr"] or not sec["atr"][-1] or len(sec["bars_15m"]) < c["momentum_ema"]:
        return missing()
    daily = divergence(sec["daily"], "daily", i, c, price=sec["price"], atr=sec["atr"][-1])
    hour = divergence(sec["bars_60m"], "60m", i, c, price=sec["price"], atr=sec["atr"][-1])
    if daily["status"] == hour["status"] == "INSUFFICIENT_DATA":
        return missing()
    qualified = [row for row in (daily, hour) if row["qualified"]]
    late_bars = sec["bars_15m"]
    short_closes = [bar["close"] for bar in late_bars]
    fast = ema(short_closes, c["momentum_ema"])
    momentum = confirm["positive_15m"] or fast[-1] > fast[-2]
    mark = late_bars[-1]
    vwap_15 = number(mark.get("session_vwap", mark.get("vwap")))
    if vwap_15 is None:
        vwap_15 = sec.get("vwap_15m")
    if vwap_15 is None or vwap_15 <= 0:
        return missing()
    closes = [bar["close"] for bar in sec["daily"]]
    short, long, lag = i["ma_short"], i["ma_long"], i["ma_slope_lag"]
    avg = mean(closes[-short:])
    bearish = avg < mean(closes[-long:]) and (avg - mean(closes[-short-lag:-lag])) / sec["atr"][-1] < c["bearish_ma_slope_atr"]
    gates = {"divergence": bool(qualified), "daily_risk": daily["qualified"] or not bearish,
             "momentum": momentum, "vwap": mark["close"] > vwap_15 and confirm["above_vwap"],
             "trigger_5m": confirm["local_break"], "selling_risk": not confirm["renewed_selling"],
             "strict": route != "STRICT" or len(qualified) == 2 and confirm["activity"]}
    values = {"price_divergence": max((sum(row["indicators"].values()) / 3 for row in qualified), default=0),
              "volume_divergence": unit(max((row["obv_strength"] for row in qualified), default=0) / c["obv_scale"]),
              "resonance": len(qualified) / 2,
              "late_reversal": sum((momentum, confirm["above_vwap"], confirm["local_break"], confirm["activity"])) / 4}
    periods = "日线和60分钟" if len(qualified) == 2 else "日线" if daily["qualified"] else "60分钟"
    return result(gates, values, f"{periods}动能与 OBV 底背离，尾盘突破短周期高点",
                  daily=daily, minute_60=hour, minute_15_confirmed=gates["momentum"] and gates["vwap"],
                  minute_5_triggered=gates["trigger_5m"], status="TRIGGERED" if all(gates.values()) else "CONFIRMED" if qualified else daily["status"])


RULES = {"TR": tr, "BR": br, "OR": oversold, "DV": dv}
