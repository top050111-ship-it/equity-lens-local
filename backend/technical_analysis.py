"""Code-based technical indicators from price history only.

Every value is computed from the supplied closes/volumes; nothing is
invented, forecast, or taken from model text. Signals are observations
about the supplied history, never buy/sell recommendations.

Thresholds (all explicit, all in the code below):
- RSI(14): >70 overbought, <30 oversold (Wilder smoothing).
- MACD(12, 26, 9): MACD line above/below its signal line; a sign change of
  the histogram between the last two sessions is a cross (observation).
- Moving averages 20/50/200: price above/below MA200; MA alignment
  bullish when MA20 > MA50 > MA200, bearish when reversed.
- Bollinger Bands(20, 2 sigma): %B > 1 above the upper band, %B < 0 below
  the lower band; bandwidth (upper-lower)/middle, with a narrowing signal
  when the current bandwidth is under 80% of the previous session's.
- Volume: 20-day average; volume ratio >= 1.5 is a volume surge
  (observation), <= 0.5 is subdued volume (observation).
- Support/resistance: lowest/highest close over the last 60 sessions
  (fewer when less history is supplied); within 1% of a level is "near".
  Wording always states the actual window length and that the levels
  are closing-price extremes, not intraday highs/lows.

Price basis: when a complete, aligned adjusted-close series is
supplied, indicators are computed from the adjusted closes (dividend/
split drops are not price moves) and the basis is recorded as such.
When adjusted closes are absent or incomplete, indicators fall back
to the supplied closes, the recorded basis says so, and a warning
names the possible ex-dividend/split distortion instead of silently
presenting it as momentum. A large raw-vs-adjusted return gap is
still named either way.
"""
from __future__ import annotations

import math
from datetime import date

# --- Thresholds -----------------------------------------------------------
RSI_PERIOD = 14
RSI_OVERBOUGHT = 70.0
RSI_OVERSOLD = 30.0
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9
MA_SHORT = 20
MA_MID = 50
MA_LONG = 200
BOLLINGER_PERIOD = 20
BOLLINGER_SIGMA = 2.0
VOLUME_PERIOD = 20
VOLUME_SURGE_RATIO = 1.5
VOLUME_SUBDUED_RATIO = 0.5
BANDWIDTH_NARROW_RATIO = 0.8
LEVEL_PROXIMITY = 0.01
SUPPORT_RESISTANCE_LOOKBACK = 60
# Raw-vs-adjusted daily return gap (fraction) above which dividend/
# split distortion is warned about: 1 percentage point in one session.
ADJUSTMENT_GAP_WARNING = 0.01
MIN_CLOSES = RSI_PERIOD + 1  # 15 closes: the shortest series that yields an RSI.

DISCLAIMER = "observed signals only, not a buy/sell recommendation"


def _round(value):
    return None if value is None else round(float(value), 4)


def _ema_series(values, period):
    """Exponential moving average series, seeded with the first SMA."""
    if len(values) < period:
        return []
    k = 2.0 / (period + 1)
    seed = sum(values[:period]) / period
    series = [seed]
    for value in values[period:]:
        series.append(value * k + series[-1] * (1 - k))
    return series


def _rsi(closes):
    """Wilder RSI(14); 100 when there are no down moves, 0 when none up."""
    if len(closes) < RSI_PERIOD + 1:
        return None
    changes = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(c, 0.0) for c in changes]
    losses = [max(-c, 0.0) for c in changes]
    avg_gain = sum(gains[:RSI_PERIOD]) / RSI_PERIOD
    avg_loss = sum(losses[:RSI_PERIOD]) / RSI_PERIOD
    for gain, loss in zip(gains[RSI_PERIOD:], losses[RSI_PERIOD:]):
        avg_gain = (avg_gain * (RSI_PERIOD - 1) + gain) / RSI_PERIOD
        avg_loss = (avg_loss * (RSI_PERIOD - 1) + loss) / RSI_PERIOD
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else None
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def _macd(closes):
    """Return (macd, signal, histogram, previous_histogram); Nones when short."""
    if len(closes) < MACD_SLOW:
        return None, None, None, None
    fast = _ema_series(closes, MACD_FAST)
    slow = _ema_series(closes, MACD_SLOW)
    # Align: fast[i] and slow[j] share the same session when i - j == SLOW - FAST.
    offset = MACD_SLOW - MACD_FAST
    macd_series = [fast[i + offset] - slow[i] for i in range(len(slow))]
    macd = macd_series[-1]
    prev_hist = None
    if len(macd_series) < MACD_SIGNAL:
        return macd, None, None, None
    signal_series = _ema_series(macd_series, MACD_SIGNAL)
    signal = signal_series[-1]
    histogram = macd - signal
    if len(signal_series) >= 2:
        prev_hist = macd_series[-2] - signal_series[-2]
    return macd, signal, histogram, prev_hist


def _sma(values, period):
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def _bollinger(closes):
    """Return (upper, middle, lower, bandwidth, pct_b, prev_bandwidth)."""
    if len(closes) < BOLLINGER_PERIOD:
        return None, None, None, None, None, None
    window = closes[-BOLLINGER_PERIOD:]
    middle = sum(window) / BOLLINGER_PERIOD
    variance = sum((v - middle) ** 2 for v in window) / BOLLINGER_PERIOD
    width = BOLLINGER_SIGMA * math.sqrt(variance)
    upper, lower = middle + width, middle - width
    bandwidth = (upper - lower) / middle if middle else None
    pct_b = (closes[-1] - lower) / (upper - lower) if upper != lower else None
    prev_bandwidth = None
    if len(closes) > BOLLINGER_PERIOD:
        prev = closes[-BOLLINGER_PERIOD - 1:-1]
        prev_mid = sum(prev) / BOLLINGER_PERIOD
        prev_var = sum((v - prev_mid) ** 2 for v in prev) / BOLLINGER_PERIOD
        prev_bandwidth = (2 * BOLLINGER_SIGMA * math.sqrt(prev_var)) / prev_mid if prev_mid else None
    return upper, middle, lower, bandwidth, pct_b, prev_bandwidth


def _support_resistance(closes):
    window = closes[-SUPPORT_RESISTANCE_LOOKBACK:]
    if len(window) < 2:
        return None, None
    return min(window), max(window)


def _validate(closes, volumes, dates):
    if not isinstance(closes, list) or not closes:
        return "종가 목록이 비어 있어 지표를 계산할 수 없습니다."
    if any(not isinstance(v, (int, float)) or isinstance(v, bool)
           or not math.isfinite(v) or v <= 0 for v in closes):
        raise ValueError("closes must be positive finite numbers")
    if volumes is not None:
        if not isinstance(volumes, list) or len(volumes) != len(closes):
            raise ValueError("volumes must be a list with the same length as closes")
        if any(not isinstance(v, (int, float)) or isinstance(v, bool)
               or not math.isfinite(v) or v < 0 for v in volumes):
            raise ValueError("volumes must be finite numbers >= 0")
    if dates is not None:
        if not isinstance(dates, list) or len(dates) != len(closes):
            raise ValueError("dates must be a list with the same length as closes")
        try:
            valid = all(date.fromisoformat(day).isoformat() == day for day in dates)
        except (TypeError, ValueError):
            valid = False
        if not valid or any(a >= b for a, b in zip(dates, dates[1:])):
            raise ValueError("거래일은 중복 없이 오래된 날짜부터 정렬되어야 합니다.")
    if len(closes) < MIN_CLOSES:
        return (f"자료 부족: RSI(14) 계산에 최소 {MIN_CLOSES}개의 종가가 필요하지만 "
                f"{len(closes)}개만 제공되었습니다.")
    return None


def _adjustment_gap(closes, adjusted_closes):
    """Largest |raw return - adjusted return| over aligned sessions."""
    if not isinstance(adjusted_closes, list) or len(adjusted_closes) != len(closes):
        return None
    gap = None
    for i in range(1, len(closes)):
        raw_prev, adj_prev, adj = closes[i - 1], adjusted_closes[i - 1], adjusted_closes[i]
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                   and math.isfinite(v) and v > 0 for v in (raw_prev, adj_prev, adj)):
            continue
        diff = abs((closes[i] / raw_prev - 1) - (adj / adj_prev - 1))
        gap = diff if gap is None else max(gap, diff)
    return gap


def _complete_adjusted(closes, adjusted_closes):
    """Adjusted series usable as the indicator basis, or None.

    Complete means aligned and every session a positive finite
    number; a partial series (missing sessions) must not be mixed
    with raw closes, which would splice two price bases together.
    """
    if not isinstance(adjusted_closes, list) or len(adjusted_closes) != len(closes):
        return None
    if any(not isinstance(v, (int, float)) or isinstance(v, bool)
           or not math.isfinite(v) or v <= 0 for v in adjusted_closes):
        return None
    return [float(v) for v in adjusted_closes]


def _empty_indicators():
    return {
        "rsi_14": None,
        "macd": {"macd": None, "signal": None, "histogram": None},
        "ma": {"ma20": None, "ma50": None, "ma200": None},
        "bollinger": {"upper": None, "middle": None, "lower": None, "bandwidth": None},
        "volume": {"avg_volume_20": None, "volume_ratio": None},
        "trend": {"ma_alignment": None, "price_vs_ma200": None, "trend_label": "unknown"},
        "support_resistance": {"support": None, "resistance": None,
                               "window_sessions": 0, "basis": "종가 극값"},
    }


def analyze_technical(symbol: str, closes: list[float], volumes: list[float] | None = None,
                      dates: list[str] | None = None, *, last_bar_partial: bool = False,
                      price_basis: str | None = None, currency: str | None = None,
                      adjusted_closes: list[float] | None = None) -> dict:
    """Compute technical indicators from price history.

    Returns {"symbol", "indicators", "signals", "as_of", "data_points",
    "warnings", "disclaimer"} plus "status" ("ok" or "insufficient_data")
    and, only for insufficient data, "reason". Indicators that cannot be
    computed from the supplied history are None, never invented.

    Collection normally excludes the still-open session's partial bar
    (see market_sessions). ``last_bar_partial`` is the defense for a
    caller that nevertheless supplies one: the volume ratio compares a
    partial day's volume with full-day averages and is structurally
    distorted, so volume indicators and signals are suppressed and a
    warning is attached instead of presenting them as observations.
    """
    reason = _validate(closes, volumes, dates)
    adjusted = _complete_adjusted(closes, adjusted_closes) if reason is None else None
    # Indicator series: adjusted closes when complete, else supplied.
    series = adjusted if adjusted is not None else closes
    basis_label = ("조정종가(배당·분할 조정)" if adjusted is not None
                   else price_basis or "종가(조정 여부 미확인)")
    base = {
        "symbol": symbol,
        "as_of": dates[-1] if dates else None,
        "data_points": len(closes) if isinstance(closes, list) else 0,
        "disclaimer": DISCLAIMER,
        # Recorded, never assumed: which closes these indicators used.
        "price_basis": basis_label,
        "currency": currency,
    }
    if reason is not None:
        return {**base, "status": "insufficient_data", "reason": reason,
                "indicators": _empty_indicators(), "signals": [],
                "warnings": [reason]}
    last = series[-1]
    warnings = []

    rsi = _rsi(series)
    macd, signal, histogram, prev_hist = _macd(series)
    ma20, ma50, ma200 = (_sma(series, p) for p in (MA_SHORT, MA_MID, MA_LONG))
    upper, middle, lower, bandwidth, pct_b, prev_bandwidth = _bollinger(series)
    support, resistance = _support_resistance(series)
    level_window = min(len(series), SUPPORT_RESISTANCE_LOOKBACK)
    gap = _adjustment_gap(closes, adjusted_closes)
    if adjusted is not None:
        if gap is not None and gap > ADJUSTMENT_GAP_WARNING:
            warnings.append(
                f"원시 종가와 배당·분할 조정 종가의 일간 수익률 차이가 최대 {gap * 100:.2f}%포인트입니다. "
                "배당락·분할 왜곡을 피하기 위해 지표를 조정종가 기준으로 계산했습니다.")
    elif adjusted_closes is not None:
        warnings.append(
            "조정종가가 일부 세션에서 누락·무효라 조정종가 기준으로 전환하지 못하고 "
            "공급된 종가로 지표를 계산했습니다. 배당락·분할에 의한 왜곡이 지표에 포함될 수 있습니다.")
    else:
        warnings.append(
            "조정종가가 없어 공급된 종가로 지표를 계산했습니다. "
            "배당락·분할에 의한 왜곡이 지표에 포함될 수 있습니다.")

    if last_bar_partial:
        warnings.append("마지막 봉이 장중 미완성 부분봉이라 종가가 아니며, "
                        "거래량 비율 등 거래량 지표와 신호는 왜곡을 막기 위해 계산하지 않았습니다.")
        avg_volume, volume_ratio = None, None
    elif volumes is not None and len(volumes) >= VOLUME_PERIOD:
        avg_volume = sum(volumes[-VOLUME_PERIOD:]) / VOLUME_PERIOD
        volume_ratio = volumes[-1] / avg_volume if avg_volume else None
    else:
        avg_volume, volume_ratio = None, None
    if volumes is None and not last_bar_partial:
        warnings.append("거래량 자료가 없어 거래량 지표를 계산할 수 없습니다.")

    if ma20 is not None and ma50 is not None and ma200 is not None:
        if ma20 > ma50 > ma200:
            alignment = "bullish"
        elif ma20 < ma50 < ma200:
            alignment = "bearish"
        else:
            alignment = "mixed"
    else:
        alignment = None
        warnings.append("이동평균 20/50/200 중 일부를 계산할 수 없어 추세 정렬을 판단할 수 없습니다.")
    if ma200 is not None:
        price_vs_ma200 = "at" if math.isclose(last, ma200) else "above" if last > ma200 else "below"
    else:
        price_vs_ma200 = None
    if alignment == "bullish" and price_vs_ma200 == "above":
        trend_label = "uptrend"
    elif alignment == "bearish" and price_vs_ma200 == "below":
        trend_label = "downtrend"
    elif alignment is None or price_vs_ma200 is None:
        trend_label = "unknown"
    else:
        trend_label = "mixed"

    indicators = {
        "rsi_14": _round(rsi),
        "macd": {"macd": _round(macd), "signal": _round(signal),
                 "histogram": _round(histogram)},
        "ma": {"ma20": _round(ma20), "ma50": _round(ma50), "ma200": _round(ma200)},
        "bollinger": {"upper": _round(upper), "middle": _round(middle),
                      "lower": _round(lower), "bandwidth": _round(bandwidth)},
        "volume": {"avg_volume_20": _round(avg_volume), "volume_ratio": _round(volume_ratio)},
        "trend": {"ma_alignment": alignment, "price_vs_ma200": price_vs_ma200,
                  "trend_label": trend_label},
        "support_resistance": {"support": _round(support), "resistance": _round(resistance),
                               "window_sessions": level_window, "basis": ("조정종가 극값" if adjusted is not None else "종가 극값")},
    }

    signals = []

    def add(indicator, observation, condition, confidence, timeframe):
        signals.append({"indicator": indicator, "observation": observation,
                        "condition": condition, "confidence": confidence,
                        "timeframe": timeframe})

    if rsi is not None:
        if rsi > RSI_OVERBOUGHT:
            add("rsi_14", f"RSI(14)가 {rsi:.1f}로 상단 임계(70)를 초과한 상태(관측)",
                "RSI(14) > 70", "medium", "14일")
        elif rsi < RSI_OVERSOLD:
            add("rsi_14", f"RSI(14)가 {rsi:.1f}로 하단 임계(30)를 하회한 상태(관측)",
                "RSI(14) < 30", "medium", "14일")
    if macd is not None and signal is not None and histogram is not None:
        if prev_hist is not None and prev_hist <= 0 < histogram:
            add("macd", "MACD 히스토그램이 음에서 양으로 전환되며 MACD가 시그널을 상향 교차함(관측)",
                "히스토그램 부호 음수에서 양수로 전환", "medium", "12/26/9")
        elif prev_hist is not None and prev_hist >= 0 > histogram:
            add("macd", "MACD 히스토그램이 양에서 음으로 전환되며 MACD가 시그널을 하향 교차함(관측)",
                "히스토그램 부호 양수에서 음수로 전환", "medium", "12/26/9")
        elif histogram > 0:
            add("macd", "MACD가 시그널 위에 있음(관측)", "MACD > 시그널", "medium", "12/26/9")
        elif histogram < 0:
            add("macd", "MACD가 시그널 아래에 있음(관측)", "MACD < 시그널", "medium", "12/26/9")
    if price_vs_ma200 in ("above", "below"):
        add("ma200", f"{'조정종가' if adjusted is not None else '종가'}가 200일 이동평균 {'위에' if price_vs_ma200 == 'above' else '아래에'} 있음(관측)",
            ("조정종가" if adjusted is not None else "종가") + (" > MA200" if price_vs_ma200 == "above" else " < MA200"),
            "medium", "200일")
    if pct_b is not None:
        if pct_b > 1:
            add("bollinger", ("조정종가" if adjusted is not None else "종가") + "가 볼린저 상단 위에 있음(관측)", "%B > 1", "medium", "20일")
        elif pct_b < 0:
            add("bollinger", ("조정종가" if adjusted is not None else "종가") + "가 볼린저 하단 아래에 있음(관측)", "%B < 0", "medium", "20일")
    if (bandwidth is not None and prev_bandwidth
            and bandwidth < BANDWIDTH_NARROW_RATIO * prev_bandwidth):
        add("bollinger", "볼린저 밴드폭이 전일 대비 축소됨(관측)",
            "당일 밴드폭 < 전일 밴드폭의 80%", "low", "20일")
    if volume_ratio is not None:
        if volume_ratio >= VOLUME_SURGE_RATIO:
            add("volume", f"당일 거래량이 20일 평균의 {volume_ratio:.2f}배로 급증함(관측)",
                "거래량 비율 >= 1.5", "medium", "20일")
        elif volume_ratio <= VOLUME_SUBDUED_RATIO:
            add("volume", f"당일 거래량이 20일 평균의 {volume_ratio:.2f}배로 위축됨(관측)",
                "거래량 비율 <= 0.5", "low", "20일")
    if trend_label in ("uptrend", "downtrend"):
        add("trend", f"이동평균 정렬과 MA200 대비 {'조정종가' if adjusted is not None else '종가'} 위치가 {'상승' if trend_label == 'uptrend' else '하락'} 추세와 일치함(관측)",
            "MA20 > MA50 > MA200이고 " + ("조정종가" if adjusted is not None else "종가") + " > MA200" if trend_label == "uptrend"
            else "MA20 < MA50 < MA200이고 " + ("조정종가" if adjusted is not None else "종가") + " < MA200",
            "medium", "20/50/200일")
    if support is not None and resistance is not None:
        if abs(last - support) / support <= LEVEL_PROXIMITY:
            add("support_resistance",
                f"{'조정종가' if adjusted is not None else '종가'}가 최근 {level_window}거래일 "
                f"{'조정종가' if adjusted is not None else '종가'} 최저(지지선)에 근접함(관측)",
                f"{'조정종가' if adjusted is not None else '종가'}와 지지선"
                f"({'조정종가' if adjusted is not None else '종가'} 극값) 차이 <= 1%",
                "low", f"{level_window}일")
        if abs(last - resistance) / resistance <= LEVEL_PROXIMITY:
            add("support_resistance",
                f"{'조정종가' if adjusted is not None else '종가'}가 최근 {level_window}거래일 "
                f"{'조정종가' if adjusted is not None else '종가'} 최고(저항선)에 근접함(관측)",
                f"{'조정종가' if adjusted is not None else '종가'}와 저항선"
                f"({'조정종가' if adjusted is not None else '종가'} 극값) 차이 <= 1%",
                "low", f"{level_window}일")

    return {**base, "status": "ok", "indicators": indicators,
            "signals": signals, "warnings": warnings}
