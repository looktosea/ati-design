"""Indicators over chronological, completed bars."""
from __future__ import annotations

from statistics import mean, pstdev


def ema(values, period):
    if not values:
        return []
    result = [values[0]]
    alpha = 2 / (period + 1)
    for value in values[1:]:
        result.append(result[-1] + alpha * (value - result[-1]))
    return result


def atr_series(bars, period):
    if not bars:
        return []
    ranges = [bars[0]["high"] - bars[0]["low"]]
    for previous, current in zip(bars, bars[1:]):
        high, low, close = current["high"], current["low"], previous["close"]
        ranges.append(max(high - low, abs(high - close), abs(low - close)))
    return [None] * min(len(ranges), period - 1) + [
        mean(ranges[index - period + 1:index + 1]) for index in range(period - 1, len(ranges))
    ]


def rsi(values, period):
    if len(values) <= period:
        return [None] * len(values)
    changes = [current - previous for previous, current in zip(values, values[1:])]
    gains = [max(change, 0) for change in changes]
    losses = [max(-change, 0) for change in changes]
    average_gain, average_loss = mean(gains[:period]), mean(losses[:period])
    result = [None] * period
    for index in range(period - 1, len(changes)):
        if index >= period:
            average_gain += (gains[index] - average_gain) / period
            average_loss += (losses[index] - average_loss) / period
        denominator = average_gain + average_loss
        result.append(100 * average_gain / denominator if denominator else 50.0)
    return result


def macd_histogram(values, fast, slow, signal):
    spread = [a - b for a, b in zip(ema(values, fast), ema(values, slow))]
    return [a - b for a, b in zip(spread, ema(spread, signal))]


def kdj(bars, window, smooth_k, smooth_d):
    k, d = 50.0, 50.0
    result = [(None, None, None)] * min(len(bars), window - 1)
    for index in range(window - 1, len(bars)):
        recent = bars[index - window + 1:index + 1]
        high, low = max(bar["high"] for bar in recent), min(bar["low"] for bar in recent)
        raw = 100 * (bars[index]["close"] - low) / (high - low) if high > low else 50.0
        k += (raw - k) / smooth_k
        d += (k - d) / smooth_d
        result.append((k, d, 3 * k - 2 * d))
    return result


def obv(bars):
    if not bars:
        return []
    result = [0.0]
    for previous, current in zip(bars, bars[1:]):
        direction = (current["close"] > previous["close"]) - (current["close"] < previous["close"])
        result.append(result[-1] + direction * current["volume"])
    return result


def bollinger_lower(values, window, deviations):
    if len(values) < window:
        return None
    recent = values[-window:]
    return mean(recent) - deviations * pstdev(recent)
