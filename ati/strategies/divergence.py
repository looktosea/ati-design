"""Confirm all divergence indicators at the same two price pivots."""
from statistics import median
from .inputs import timestamp

from .indicators import kdj, macd_histogram, obv, rsi


def pivot_lows(bars, left, right):
    lows = [bar["low"] for bar in bars]
    return [index for index in range(left, len(lows) - right)
            if lows[index] < min(lows[index-left:index] + lows[index+1:index+right+1])]


def divergence(bars, period, indicators, rules, *, price, atr):
    left, right = rules["left"], rules["right"]
    warmup = max(sum(indicators["macd"][1:]), indicators["rsi_divergence"], indicators["kdj"][0])
    result = {"status": "PROVISIONAL", "qualified": False, "indicators": {}, "obv": False}
    if len(bars) < warmup + left + right + 1 or any(bar["volume"] is None or bar["volume"] < 0 for bar in bars):
        return dict(result, status="INSUFFICIENT_DATA")
    pivots = [index for index in pivot_lows(bars, left, right) if index >= warmup - 1]
    if len(pivots) < 2:
        return result
    low1, low2 = pivots[-2:]
    first, second = bars[low1], bars[low2]
    confirmation_window = bars[low2-left:low2+right+1]
    if not rules["minimum_separation"] <= low2 - low1 <= rules["maximum_separation"][period]:
        return result
    closes = [bar["close"] for bar in bars]
    volume = obv(bars)
    series = {"MACD": macd_histogram(closes, *indicators["macd"]),
              "RSI": rsi(closes, indicators["rsi_divergence"]),
              "KDJ": [k for k, _, _ in kdj(bars, *indicators["kdj"])]}
    flags = {indicator: int(values[low2] > values[low1]) for indicator, values in series.items()}
    obv_rise = volume[low2] - volume[low1]
    baseline = median(bar["volume"] for bar in bars[low1:low2+1])
    result.update(indicators=flags, obv=obv_rise > 0, price_lower_low=second["low"] < first["low"],
                  obv_strength=obv_rise / baseline if baseline > 0 else 0,
                  pivot_times=[first["bar_end"], second["bar_end"]],
                  confirmation_time=max((row["received_at"] for row in confirmation_window), key=timestamp))
    if len(bars) - 1 - low2 > rules["maximum_age"][period]:
        return dict(result, status="EXPIRED")
    if min([price] + [bar["low"] for bar in bars[low2+1:]]) < second["low"] - rules["invalidation_buffer_atr"] * atr:
        return dict(result, status="INVALIDATED")
    if result["price_lower_low"] and result["obv"] and sum(flags.values()) >= rules["minimum_price_indicators"]:
        result.update(status="CONFIRMED", qualified=True)
    return result
