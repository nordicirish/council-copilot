"""Deterministic Institutional Order Blocks & Volume-at-Price (VAP) S/R Engine.

Phase 1 (strictly read-only telemetry & chart visualization — zero trading-rule mutations):
- Detects volume-confirmed Bullish/Bearish Order Blocks on Daily (`1d`) and Intraday (`15m`)
  OHLCV bars using causal swing-structure breaks (BOS) + ATR displacement + volume filters.
- Tracks zone mitigation lifecycle (`FRESH` -> `TESTED` -> `BREAKER` or retired `MITIGATED`).
- Computes Bloomberg-style Volume-at-Price (`POC`, `VAH`, `VAL`) and Prior-Day (`PDH`, `PDL`,
  `PDC`) structural anchors from cached daily OHLCV history.
- Tags confluence with live VWAP, moving averages, GEX levels, and VAP/prior-day anchors.
- Uses an asynchronous TTL cache for intraday `15m` bars so live quote polling never stalls.
"""

from __future__ import annotations

import math
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

NY_TZ = ZoneInfo("America/New_York")

# Institutional filter parameters
OB_SWING_PIVOT_WING = 2          # Local pivot high/low needs >=2 bars each side (strictly causal)
OB_DISPLACEMENT_MAX_BARS = 3     # Displacement must complete within 1-3 bars after origin candle
OB_DISPLACEMENT_ATR_MULT = 1.5   # Impulse must travel >= 1.5x ATR beyond origin candle
OB_MIN_VOL_RATIO = 1.5           # Origin or displacement bar needs >= 1.5x 20-bar average volume
OB_MAX_BODY_WICK_ATR = 2.0       # Clamp oversized (>2x ATR) origin candle wicks to candle body
OB_DAILY_LOOKBACK = 90           # Scan last 90 trading sessions (~4.5 months) for macro OBs
OB_INTRADAY_LOOKBACK = 120       # Scan last 120 15m bars (~4.5 RTH sessions) for intraday OBs
OB_MAX_ACTIVE_PER_SIDE = 3       # Keep at most 3 nearest active support + 3 nearest resistance zones

VAP_LOOKBACK_DAYS = 20           # 20-session Volume-at-Price window
VAP_NUM_BINS = 24                # Price histogram resolution
VAP_VALUE_AREA_PCT = 0.70        # Standard 70% Market Profile Value Area

INTRADAY_15M_TTL_SEC = 300.0     # Refresh 15m RTH bars at most every 5 minutes
INTRADAY_15M_ERR_BACKOFF = 120.0 # Back off 2 minutes after failed fetch
_MAX_CONCURRENT_15M_FETCHES = 4

_cache_lock = threading.RLock()
_daily_memo: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
_intraday_15m_cache: Dict[str, Tuple[float, Optional[pd.DataFrame], bool]] = {}
_intraday_inflight: set[str] = set()
_fetch_sem = threading.Semaphore(_MAX_CONCURRENT_15M_FETCHES)


def _safe_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _normalize_ohlcv(df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    """Return a clean OHLCV DataFrame with standard columns, or None if unusable."""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return None
    work = df.copy()
    if isinstance(work.columns, pd.MultiIndex):
        work.columns = [c[0] if isinstance(c, tuple) else c for c in work.columns]
    required = ("Open", "High", "Low", "Close")
    if any(col not in work.columns for col in required):
        return None
    cols = list(required) + (["Volume"] if "Volume" in work.columns else [])
    work = work[cols].copy()
    for col in required:
        work[col] = pd.to_numeric(work[col], errors="coerce")
    if "Volume" in work.columns:
        work["Volume"] = pd.to_numeric(work["Volume"], errors="coerce").fillna(0.0).clip(lower=0.0)
    else:
        work["Volume"] = 0.0
    work = work.dropna(subset=list(required))
    if work.empty:
        return None
    return work


def _format_bar_time(idx_val: Any, tf: str) -> Tuple[str, Optional[int]]:
    """Return (ISO-like human timestamp, unix seconds) for a DataFrame index label."""
    try:
        ts = pd.Timestamp(idx_val)
        if ts.tzinfo is None:
            ts_utc = ts.tz_localize("UTC")
        else:
            ts_utc = ts.tz_convert("UTC")
        unix_sec = int(ts_utc.timestamp())
        if tf == "1d":
            return ts.strftime("%Y-%m-%d"), unix_sec
        return ts_utc.tz_convert(NY_TZ).strftime("%Y-%m-%d %H:%M ET"), unix_sec
    except Exception:
        return str(idx_val), None


def _compute_atr_array(highs: np.ndarray, lows: np.ndarray, closes: np.ndarray, period: int = 14) -> np.ndarray:
    n = len(closes)
    tr = np.empty(n, dtype=float)
    tr[0] = max(0.0, highs[0] - lows[0])
    for i in range(1, n):
        tr[i] = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
    atr = pd.Series(tr).rolling(window=period, min_periods=1).mean().to_numpy(dtype=float)
    return atr


def _compute_vol_ratio_array(vols: np.ndarray, period: int = 20) -> np.ndarray:
    if len(vols) == 0 or float(np.nanmax(vols)) <= 0.0:
        return np.ones(len(vols), dtype=float)
    avg = pd.Series(vols).rolling(window=period, min_periods=min(5, len(vols))).mean().to_numpy(dtype=float)
    ratios = np.ones(len(vols), dtype=float)
    for i in range(len(vols)):
        if math.isfinite(avg[i]) and avg[i] > 0.0:
            ratios[i] = float(vols[i]) / float(avg[i])
    return ratios


def detect_order_blocks(
    df: Optional[pd.DataFrame],
    *,
    tf: str = "1d",
    lookback: Optional[int] = None,
    displacement_atr_mult: float = OB_DISPLACEMENT_ATR_MULT,
    min_vol_ratio: float = OB_MIN_VOL_RATIO,
    swing_wing: int = OB_SWING_PIVOT_WING,
) -> List[Dict[str, Any]]:
    """Detect active (FRESH / TESTED / BREAKER) institutional Order Blocks from OHLCV bars.

    Strictly causal: swing structure uses only pivots confirmed at or before the origin bar.
    """
    work = _normalize_ohlcv(df)
    if work is None:
        return []
    max_bars = lookback if lookback is not None else (OB_DAILY_LOOKBACK if tf == "1d" else OB_INTRADAY_LOOKBACK)
    if len(work) > max_bars:
        work = work.iloc[-max_bars:]
    n = len(work)
    if n < max(10, swing_wing * 2 + 4):
        return []

    opens = work["Open"].to_numpy(dtype=float)
    highs = work["High"].to_numpy(dtype=float)
    lows = work["Low"].to_numpy(dtype=float)
    closes = work["Close"].to_numpy(dtype=float)
    vols = work["Volume"].to_numpy(dtype=float)
    idx_vals = list(work.index)

    atr = _compute_atr_array(highs, lows, closes, period=14)
    vol_ratios = _compute_vol_ratio_array(vols, period=20)
    has_volume = float(np.nanmax(vols)) > 0.0

    # Precompute causal pivot flags: pivot at index p is confirmed once bar (p + swing_wing) closes
    is_swing_high = np.zeros(n, dtype=bool)
    is_swing_low = np.zeros(n, dtype=bool)
    for p in range(swing_wing, n - swing_wing):
        win_h = highs[p - swing_wing : p + swing_wing + 1]
        win_l = lows[p - swing_wing : p + swing_wing + 1]
        if highs[p] >= float(np.max(win_h)) and highs[p] > float(np.min(win_h)):
            is_swing_high[p] = True
        if lows[p] <= float(np.min(win_l)) and lows[p] < float(np.max(win_l)):
            is_swing_low[p] = True

    raw_zones: List[Dict[str, Any]] = []
    min_start = swing_wing * 2 + 1
    i = min_start
    while i < n - 2:
        atr_i = float(atr[i])
        if atr_i <= 0.0 or not math.isfinite(atr_i):
            i += 1
            continue

        # Most recent confirmed swing high/low strictly prior to bar i
        last_sh: Optional[float] = None
        last_sl: Optional[float] = None
        for p in range(i - swing_wing, swing_wing - 1, -1):
            if last_sh is None and is_swing_high[p]:
                last_sh = float(highs[p])
            if last_sl is None and is_swing_low[p]:
                last_sl = float(lows[p])
            if last_sh is not None and last_sl is not None:
                break

        end_imp = min(n - 1, i + OB_DISPLACEMENT_MAX_BARS)
        created_zone: Optional[Dict[str, Any]] = None
        is_bearish_candle = closes[i] < opens[i]
        is_bullish_candle = closes[i] > opens[i]

        # Bullish OB: LAST bearish origin candle immediately before a 1-3 bar bullish BOS + >=1.5x ATR displacement
        if is_bearish_candle and last_sh is not None:
            bos_idx: Optional[int] = None
            for m in range(i + 1, end_imp + 1):
                if closes[m] < opens[m]:
                    break  # a later bearish candle will be the true last opposing origin candle
                if closes[m] > last_sh and (float(np.max(highs[i + 1 : m + 1])) - highs[i]) >= displacement_atr_mult * atr_i:
                    bos_idx = m
                    break
            if bos_idx is not None:
                imp_slice = slice(i + 1, bos_idx + 1)
                imp_high = float(np.max(highs[imp_slice]))
                peak_vol_ratio = float(max(vol_ratios[i], float(np.max(vol_ratios[imp_slice]))))
                if (not has_volume) or (peak_vol_ratio >= min_vol_ratio):
                    z_low = float(lows[i])
                    z_high = float(highs[i])
                    if (z_high - z_low) > OB_MAX_BODY_WICK_ATR * atr_i:
                        z_high = float(max(opens[i], closes[i]))
                    if z_high > z_low:
                        formed_str, formed_ts = _format_bar_time(idx_vals[i], tf)
                        created_zone = {
                            "kind": "BULLISH",
                            "tf": tf,
                            "low": round(z_low, 4),
                            "high": round(z_high, 4),
                            "origin_idx": i,
                            "impulse_end_idx": bos_idx,
                            "formed_at": formed_str,
                            "formed_ts": formed_ts,
                            "vol_ratio": round(peak_vol_ratio, 2),
                            "displacement_atr": round((imp_high - highs[i]) / atr_i, 2),
                            "status": "FRESH",
                            "touches": 0,
                        }

        # Bearish OB: LAST bullish origin candle immediately before a 1-3 bar bearish BOS + >=1.5x ATR displacement
        elif is_bullish_candle and last_sl is not None:
            bos_idx = None
            for m in range(i + 1, end_imp + 1):
                if closes[m] > opens[m]:
                    break  # a later bullish candle will be the true last opposing origin candle
                if closes[m] < last_sl and (lows[i] - float(np.min(lows[i + 1 : m + 1]))) >= displacement_atr_mult * atr_i:
                    bos_idx = m
                    break
            if bos_idx is not None:
                imp_slice = slice(i + 1, bos_idx + 1)
                imp_low = float(np.min(lows[imp_slice]))
                peak_vol_ratio = float(max(vol_ratios[i], float(np.max(vol_ratios[imp_slice]))))
                if (not has_volume) or (peak_vol_ratio >= min_vol_ratio):
                    z_low = float(lows[i])
                    z_high = float(highs[i])
                    if (z_high - z_low) > OB_MAX_BODY_WICK_ATR * atr_i:
                        z_low = float(min(opens[i], closes[i]))
                    if z_high > z_low:
                        formed_str, formed_ts = _format_bar_time(idx_vals[i], tf)
                        created_zone = {
                            "kind": "BEARISH",
                            "tf": tf,
                            "low": round(z_low, 4),
                            "high": round(z_high, 4),
                            "origin_idx": i,
                            "impulse_end_idx": bos_idx,
                            "formed_at": formed_str,
                            "formed_ts": formed_ts,
                            "vol_ratio": round(peak_vol_ratio, 2),
                            "displacement_atr": round((lows[i] - imp_low) / atr_i, 2),
                            "status": "FRESH",
                            "touches": 0,
                        }

        if created_zone is not None:
            raw_zones.append(created_zone)
            i = int(created_zone["impulse_end_idx"])  # advance past impulse end
        else:
            i += 1

    # Walk forward mitigation & breaker lifecycle for each candidate zone
    active_zones: List[Dict[str, Any]] = []
    for z in raw_zones:
        kind = z["kind"]
        status = "FRESH"
        touches = 0
        z_low = float(z["low"])
        z_high = float(z["high"])
        alive = True

        for k in range(int(z["impulse_end_idx"]) + 1, n):
            c_k = float(closes[k])
            h_k = float(highs[k])
            l_k = float(lows[k])
            vr_k = float(vol_ratios[k])

            if kind == "BULLISH":
                if c_k < z_low:
                    if status != "BREAKER" and ((not has_volume) or vr_k >= min_vol_ratio):
                        kind = "BEARISH"
                        status = "BREAKER"
                        touches = 0
                    else:
                        alive = False
                        break
                elif l_k <= z_high and h_k >= z_low:
                    touches += 1
                    if status == "FRESH":
                        status = "TESTED"
            else:
                if c_k > z_high:
                    if status != "BREAKER" and ((not has_volume) or vr_k >= min_vol_ratio):
                        kind = "BULLISH"
                        status = "BREAKER"
                        touches = 0
                    else:
                        alive = False
                        break
                elif h_k >= z_low and l_k <= z_high:
                    touches += 1
                    if status == "FRESH":
                        status = "TESTED"

        if alive:
            active_zones.append({
                "kind": kind,
                "tf": z["tf"],
                "low": round(z_low, 2),
                "high": round(z_high, 2),
                "status": status,
                "touches": touches,
                "vol_ratio": z["vol_ratio"],
                "displacement_atr": z["displacement_atr"],
                "formed_at": z["formed_at"],
                "formed_ts": z["formed_ts"],
            })

    # Deduplicate heavily overlapping same-kind zones (keep the newer / fresher one)
    deduped: List[Dict[str, Any]] = []
    for z in reversed(active_zones):
        z_mid = (z["low"] + z["high"]) / 2.0
        duplicate = False
        for kept in deduped:
            if kept["kind"] != z["kind"]:
                continue
            overlap = min(kept["high"], z["high"]) - max(kept["low"], z["low"])
            min_span = max(min(kept["high"] - kept["low"], z["high"] - z["low"]), 1e-6)
            if overlap > 0 and (overlap / min_span) >= 0.60:
                duplicate = True
                break
            if z_mid > 0 and abs(((kept["low"] + kept["high"]) / 2.0) - z_mid) / z_mid < 0.004:
                duplicate = True
                break
        if not duplicate:
            deduped.append(z)
    deduped.reverse()
    return deduped


def compute_vap_levels(
    daily_df: Optional[pd.DataFrame],
    *,
    lookback: int = VAP_LOOKBACK_DAYS,
    bins: int = VAP_NUM_BINS,
    ny_dt: Optional[datetime] = None,
) -> Dict[str, Optional[float]]:
    """Compute Bloomberg-style Volume-at-Price (POC, VAH, VAL) and Prior-Day (PDH, PDL, PDC)."""
    empty: Dict[str, Optional[float]] = {
        "pdh": None,
        "pdl": None,
        "pdc": None,
        "poc": None,
        "vah": None,
        "val": None,
    }
    work = _normalize_ohlcv(daily_df)
    if work is None or len(work) < 2:
        return empty

    # Exclude an incomplete current-session daily candle when computing Prior-Day High/Low/Close
    now_ny = ny_dt or datetime.now(NY_TZ)
    today_date = now_ny.date()
    completed = work
    try:
        last_ts = pd.Timestamp(work.index[-1])
        last_date = last_ts.tz_convert(NY_TZ).date() if last_ts.tzinfo is not None else last_ts.date()
        if last_date == today_date and len(work) >= 2:
            completed = work.iloc[:-1]
    except Exception:
        pass

    prev = completed.iloc[-1]
    pdh = _safe_float(prev["High"])
    pdl = _safe_float(prev["Low"])
    pdc = _safe_float(prev["Close"])

    window = completed.iloc[-lookback:] if len(completed) > lookback else completed
    lo_all = float(window["Low"].min())
    hi_all = float(window["High"].max())
    if not (math.isfinite(lo_all) and math.isfinite(hi_all) and hi_all > lo_all):
        return {
            "pdh": round(pdh, 2) if pdh else None,
            "pdl": round(pdl, 2) if pdl else None,
            "pdc": round(pdc, 2) if pdc else None,
            "poc": None,
            "vah": None,
            "val": None,
        }

    num_bins = max(8, int(bins))
    edges = np.linspace(lo_all, hi_all, num_bins + 1)
    bin_vol = np.zeros(num_bins, dtype=float)
    step = (hi_all - lo_all) / num_bins

    lows_arr = window["Low"].to_numpy(dtype=float)
    highs_arr = window["High"].to_numpy(dtype=float)
    vols_arr = window["Volume"].to_numpy(dtype=float)

    for b_lo, b_hi, b_vol in zip(lows_arr, highs_arr, vols_arr):
        if b_vol <= 0 or b_hi < b_lo:
            continue
        start_idx = max(0, min(num_bins - 1, int((b_lo - lo_all) / step)))
        end_idx = max(0, min(num_bins - 1, int((b_hi - lo_all) / step)))
        span = end_idx - start_idx + 1
        bin_vol[start_idx : end_idx + 1] += b_vol / span

    total_vol = float(np.sum(bin_vol))
    if total_vol <= 0.0:
        return {
            "pdh": round(pdh, 2) if pdh else None,
            "pdl": round(pdl, 2) if pdl else None,
            "pdc": round(pdc, 2) if pdc else None,
            "poc": None,
            "vah": None,
            "val": None,
        }

    poc_idx = int(np.argmax(bin_vol))
    poc = float((edges[poc_idx] + edges[poc_idx + 1]) / 2.0)

    # Expand Value Area outward from POC until 70% of volume is captured
    va_lo_idx = poc_idx
    va_hi_idx = poc_idx
    cum_vol = float(bin_vol[poc_idx])
    target_vol = total_vol * VAP_VALUE_AREA_PCT
    while cum_vol < target_vol and (va_lo_idx > 0 or va_hi_idx < num_bins - 1):
        vol_down = float(bin_vol[va_lo_idx - 1]) if va_lo_idx > 0 else -1.0
        vol_up = float(bin_vol[va_hi_idx + 1]) if va_hi_idx < num_bins - 1 else -1.0
        if vol_up >= vol_down and va_hi_idx < num_bins - 1:
            va_hi_idx += 1
            cum_vol += float(bin_vol[va_hi_idx])
        elif va_lo_idx > 0:
            va_lo_idx -= 1
            cum_vol += float(bin_vol[va_lo_idx])
        else:
            break

    val = float(edges[va_lo_idx])
    vah = float(edges[va_hi_idx + 1])
    return {
        "pdh": round(pdh, 2) if pdh else None,
        "pdl": round(pdl, 2) if pdl else None,
        "pdc": round(pdc, 2) if pdc else None,
        "poc": round(poc, 2),
        "vah": round(vah, 2),
        "val": round(val, 2),
    }


def _tag_zone_confluence(
    zone: Dict[str, Any],
    ref_levels: Dict[str, Optional[float]],
    atr_usd: float = 0.0,
) -> List[str]:
    z_low = float(zone["low"])
    z_high = float(zone["high"])
    z_mid = (z_low + z_high) / 2.0
    tol = max(z_mid * 0.005, 0.25 * max(0.0, atr_usd))
    tags: List[str] = []
    for label, lvl in ref_levels.items():
        v = _safe_float(lvl)
        if v is None or v <= 0:
            continue
        if (z_low - tol) <= v <= (z_high + tol):
            tags.append(label)
    return tags


def fetch_intraday_15m_bars(symbol: str, period: str = "10d") -> Optional[pd.DataFrame]:
    """Fetch RTH 15m OHLCV bars via yfinance. Returns None on any network/data error."""
    sym = str(symbol or "").strip().upper()
    if not sym or sym.startswith("^") or "=" in sym:
        return None
    try:
        import yfinance as yf  # local import keeps module lightweight and mockable
        df = yf.Ticker(sym).history(period=period, interval="15m", prepost=False, auto_adjust=False)
        return _normalize_ohlcv(df)
    except Exception:
        return None


def _background_refresh_15m(symbol: str) -> None:
    try:
        with _fetch_sem:
            df = fetch_intraday_15m_bars(symbol)
        now_ts = time.monotonic()
        with _cache_lock:
            _intraday_15m_cache[symbol] = (now_ts, df, df is not None)
    finally:
        with _cache_lock:
            _intraday_inflight.discard(symbol)


def get_cached_intraday_15m_bars(symbol: str, *, allow_async_fetch: bool = False) -> Optional[pd.DataFrame]:
    """Non-blocking TTL cache lookup for 15m RTH bars; optionally kicks off a background refresh."""
    sym = str(symbol or "").strip().upper()
    if not sym or sym.startswith("^") or "=" in sym:
        return None
    now_ts = time.monotonic()
    need_refresh = False
    cached_df: Optional[pd.DataFrame] = None
    with _cache_lock:
        entry = _intraday_15m_cache.get(sym)
        if entry is not None:
            ts_saved, cached_df, ok = entry
            ttl = INTRADAY_15M_TTL_SEC if ok else INTRADAY_15M_ERR_BACKOFF
            if (now_ts - ts_saved) >= ttl:
                need_refresh = True
        else:
            need_refresh = True

        if need_refresh and allow_async_fetch and sym not in _intraday_inflight:
            _intraday_inflight.add(sym)
            t = threading.Thread(target=_background_refresh_15m, args=(sym,), daemon=True, name=f"ob-15m-{sym}")
            t.start()
    return cached_df


def _daily_memo_eval(
    symbol: str,
    daily_df: Optional[pd.DataFrame],
    ny_dt: Optional[datetime] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Optional[float]]]:
    if daily_df is None or not isinstance(daily_df, pd.DataFrame) or daily_df.empty:
        return [], {"pdh": None, "pdl": None, "pdc": None, "poc": None, "vah": None, "val": None}
    now_ny = ny_dt or datetime.now(NY_TZ)
    try:
        last_close = round(float(daily_df["Close"].iloc[-1]), 4)
    except Exception:
        last_close = 0.0
    key = (str(symbol or "").upper(), len(daily_df), str(daily_df.index[-1]), last_close, now_ny.strftime("%Y-%m-%d"))
    with _cache_lock:
        hit = _daily_memo.get(key)
        if hit is not None:
            return [dict(z) for z in hit["zones"]], dict(hit["vap"])

    zones = detect_order_blocks(daily_df, tf="1d")
    vap = compute_vap_levels(daily_df, ny_dt=now_ny)
    with _cache_lock:
        if len(_daily_memo) > 512:
            _daily_memo.clear()
        _daily_memo[key] = {"zones": [dict(z) for z in zones], "vap": dict(vap)}
    return zones, vap


def compute_order_block_summary(
    symbol: str,
    current_price: float,
    daily_df: Optional[pd.DataFrame] = None,
    *,
    intraday_15m_df: Optional[pd.DataFrame] = None,
    allow_async_intraday: bool = False,
    vwap: Optional[float] = None,
    ma_20: Optional[float] = None,
    ma_50: Optional[float] = None,
    ma_200: Optional[float] = None,
    gamma_flip_price: Optional[float] = None,
    strike_oi_magnet: Optional[float] = None,
    atr: Optional[float] = None,
    ny_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a compact institutional Order Block + VAP S/R summary for Council telemetry & charts."""
    spot = _safe_float(current_price)
    if spot is None or spot <= 0:
        return {
            "status": "UNAVAILABLE",
            "in_zone": None,
            "nearest_support_ob": None,
            "nearest_resistance_ob": None,
            "vap_levels": {"pdh": None, "pdl": None, "pdc": None, "poc": None, "vah": None, "val": None},
            "zones": [],
        }

    daily_zones, vap = _daily_memo_eval(symbol, daily_df, ny_dt=ny_dt)

    bars_15m = intraday_15m_df
    if bars_15m is None and allow_async_intraday:
        bars_15m = get_cached_intraday_15m_bars(symbol, allow_async_fetch=True)
    intraday_zones = detect_order_blocks(bars_15m, tf="15m") if bars_15m is not None else []

    ref_levels: Dict[str, Optional[float]] = {
        "VWAP": vwap,
        "MA20": ma_20,
        "MA50": ma_50,
        "MA200": ma_200,
        "GEX_FLIP": gamma_flip_price,
        "GEX_MAGNET": strike_oi_magnet,
        "PDH": vap.get("pdh"),
        "PDL": vap.get("pdl"),
        "POC": vap.get("poc"),
        "VAH": vap.get("vah"),
        "VAL": vap.get("val"),
    }
    atr_usd = _safe_float(atr) or 0.0

    combined = daily_zones + intraday_zones
    support_zones: List[Dict[str, Any]] = []
    resistance_zones: List[Dict[str, Any]] = []
    in_zone_candidates: List[Tuple[int, str]] = []

    for z in combined:
        z_low = float(z["low"])
        z_high = float(z["high"])
        inside = z_low <= spot <= z_high
        if inside:
            dist_pct = 0.0
            role = "SUPPORT" if z["kind"] == "BULLISH" else "RESISTANCE"
            tag = (
                f"{z['kind']}_BREAKER"
                if z["status"] == "BREAKER"
                else f"{z['kind']}_OB"
            )
            # Prefer 15m or FRESH zone if spot sits inside multiple overlapping zones
            prio = (0 if z["status"] == "FRESH" else 1) + (0 if z["tf"] == "15m" else 1)
            in_zone_candidates.append((prio, tag))
        elif z_high < spot:
            role = "SUPPORT"
            dist_pct = round(((z_high - spot) / spot) * 100.0, 2)  # negative % below spot
        else:
            role = "RESISTANCE"
            dist_pct = round(((z_low - spot) / spot) * 100.0, 2)   # positive % above spot

        confluence = _tag_zone_confluence(z, ref_levels, atr_usd=atr_usd)
        enriched = {
            "kind": z["kind"],
            "role": role,
            "tf": z["tf"],
            "low": z["low"],
            "high": z["high"],
            "status": z["status"],
            "touches": z["touches"],
            "dist_pct": dist_pct,
            "vol_ratio": z["vol_ratio"],
            "formed_at": z["formed_at"],
            "formed_ts": z["formed_ts"],
            "confluence": confluence,
        }
        if role == "SUPPORT":
            support_zones.append(enriched)
        else:
            resistance_zones.append(enriched)

    # Sort nearest to spot first (tie-break: FRESH > TESTED > BREAKER, more confluence, higher vol_ratio)
    _status_rank = {"FRESH": 0, "TESTED": 1, "BREAKER": 2}
    support_zones.sort(
        key=lambda x: (abs(x["dist_pct"]), _status_rank.get(x["status"], 9), -len(x["confluence"]), -x["vol_ratio"])
    )
    resistance_zones.sort(
        key=lambda x: (abs(x["dist_pct"]), _status_rank.get(x["status"], 9), -len(x["confluence"]), -x["vol_ratio"])
    )

    top_support = support_zones[:OB_MAX_ACTIVE_PER_SIDE]
    top_resistance = resistance_zones[:OB_MAX_ACTIVE_PER_SIDE]

    in_zone: Optional[str] = None
    if in_zone_candidates:
        in_zone_candidates.sort(key=lambda x: x[0])
        in_zone = in_zone_candidates[0][1]

    def _compact_nearest(z: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not z:
            return None
        out = {
            "low": z["low"],
            "high": z["high"],
            "tf": z["tf"],
            "kind": z["kind"],
            "status": z["status"],
            "dist_pct": z["dist_pct"],
            "vol_ratio": z["vol_ratio"],
        }
        if z["confluence"]:
            out["confluence"] = z["confluence"]
        return out

    tfs_used = []
    if daily_df is not None and not daily_df.empty:
        tfs_used.append("1d")
    if bars_15m is not None and not bars_15m.empty:
        tfs_used.append("15m")

    return {
        "status": "OK" if (tfs_used or any(v is not None for v in vap.values())) else "UNAVAILABLE",
        "timeframes": tfs_used,
        "in_zone": in_zone,
        "nearest_support_ob": _compact_nearest(top_support[0] if top_support else None),
        "nearest_resistance_ob": _compact_nearest(top_resistance[0] if top_resistance else None),
        "vap_levels": vap,
        "zones": top_support + top_resistance,
    }


def compact_order_blocks_for_llm(ob: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Strip bulky chart-only `zones` array before injecting into the Council's DATA_PACKET."""
    if not isinstance(ob, dict) or ob.get("status") != "OK":
        return None
    vap = {k: v for k, v in (ob.get("vap_levels") or {}).items() if v is not None}
    out: Dict[str, Any] = {}
    if ob.get("in_zone"):
        out["in_zone"] = ob["in_zone"]
    if ob.get("nearest_support_ob"):
        out["nearest_support_ob"] = ob["nearest_support_ob"]
    if ob.get("nearest_resistance_ob"):
        out["nearest_resistance_ob"] = ob["nearest_resistance_ob"]
    if vap:
        out["vap_levels"] = vap
    if ob.get("timeframes"):
        out["timeframes"] = ob["timeframes"]
    return out or None
