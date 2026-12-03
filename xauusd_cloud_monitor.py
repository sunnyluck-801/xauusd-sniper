#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
XAUUSD (伦敦金) 15分钟云端智能狙击与 TP1-TP3 动态追踪系统 (V7.1 机构 SMC + 波动率多因子版)

融合 GitHub 主流开源黄金量化因子体系 (smart-money-concepts / pandas-ta / TTM Squeeze):
  1. SMC 市场结构: Fractal Swing High/Low, BOS (顺势结构突破), CHoCH (趋势特征反转)
  2. SMC 机构脚印: Unmitigated FVG (未回补公允价值缺口), Order Block (OB 机构订单块), Liquidity Sweep (前高低扫损反转)
  3. 零延迟趋势轨: HMA (Hull Moving Average 9/21 赫尔零延迟均线) + SuperTrend (10, 2.8 ATR 自适应趋势与移动止损轨)
  4. 体制与波动率滤波: Choppiness Index CHOP(14) 震荡指数 + TTM Squeeze (BB×KC 波动率挤压释放) + Wilder ADX(14)/DI+/DI-
  5. 日内公允价值锚: Session Anchored TWAP/VWAP 均值回归带 (±1σ / ±2σ Z-Score 溢价折价区) + 伦敦/纽约 Killzone 时段识别
"""

import argparse
import json
import math
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

BJT = timezone(timedelta(hours=8))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
}

EM_HOSTS = [
    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
    "https://67.push2his.eastmoney.com/api/qt/stock/kline/get",
    "https://33.push2his.eastmoney.com/api/qt/stock/kline/get",
]


def http_get_json(url: str, headers: dict = None, timeout: int = 6, bypass_proxy: bool = False) -> dict:
    hdrs = headers or HEADERS
    if os.name != "nt" and not bypass_proxy:
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            pass
    curl_bin = "curl.exe" if os.name == "nt" else "curl"
    cmd = [curl_bin, "-s", "--max-time", str(timeout), "-A", hdrs.get("User-Agent", "Mozilla/5.0")]
    if hdrs.get("Referer"):
        cmd.extend(["-e", hdrs["Referer"]])
    if bypass_proxy:
        cmd.extend(["--noproxy", "*"])
    cmd.append(url)
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    if res.returncode == 0 and res.stdout.strip():
        return json.loads(res.stdout)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ==================== 数据源获取 ====================
def fetch_em_klines(klt: int, lmt: int = 260) -> list:
    params = {
        "secid": "122.XAU",
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56",
        "klt": str(klt),
        "fqt": "0",
        "end": "20500101",
        "lmt": str(lmt),
        "ut": "fa5fd1943c7b386f172d6893dbfba10b",
    }
    qs = urllib.parse.urlencode(params)
    last_err = None
    for idx in range(6):
        host = EM_HOSTS[idx % len(EM_HOSTS)]
        try:
            data = http_get_json(f"{host}?{qs}", timeout=5, bypass_proxy=(idx % 2 == 1))
            klines = data["data"]["klines"]
            bars = []
            for row in klines:
                p = row.split(",")
                bars.append({
                    "time": p[0],
                    "open": float(p[1]),
                    "close": float(p[2]),
                    "high": float(p[3]),
                    "low": float(p[4]),
                    "vol": float(p[5]) if len(p) > 5 else 0.0,
                })
            if len(bars) >= 40:
                return bars
        except Exception as e:
            last_err = e
            time.sleep(0.25)
    raise RuntimeError(f"EastMoney klt={klt} failed: {last_err}")


def fetch_swissquote_spot_mid() -> float:
    url = "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD"
    data = http_get_json(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
    prices = data[0]["spreadProfilePrices"][0]
    return (float(prices["bid"]) + float(prices["ask"])) / 2.0


def fetch_yahoo_calibrated_klines(interval: str, range_str: str, spot_mid: float = None) -> list:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval={interval}&range={range_str}"
    data = http_get_json(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=7)
    res = data["chart"]["result"][0]
    ts_list = res["timestamp"]
    q = res["indicators"]["quote"][0]
    vols = q.get("volume", [0] * len(ts_list))
    raw_bars = []
    for t, o, h, l, c, v in zip(ts_list, q["open"], q["high"], q["low"], q["close"], vols):
        if None in (o, h, l, c):
            continue
        dt_str = datetime.fromtimestamp(t, tz=BJT).strftime("%Y-%m-%d %H:%M" if interval != "1d" else "%Y-%m-%d")
        raw_bars.append({"time": dt_str, "open": float(o), "high": float(h), "low": float(l), "close": float(c), "vol": float(v or 0)})
    if not raw_bars:
        raise RuntimeError("Yahoo returned empty bars")
    basis = (spot_mid - raw_bars[-1]["close"]) if spot_mid else 0.0
    for b in raw_bars:
        b["open"] = round(b["open"] + basis, 2)
        b["high"] = round(b["high"] + basis, 2)
        b["low"] = round(b["low"] + basis, 2)
        b["close"] = round(b["close"] + basis, 2)
    return raw_bars


def fetch_all_timeframes() -> dict:
    try:
        with ThreadPoolExecutor(max_workers=5) as ex:
            f_d = ex.submit(fetch_em_klines, 101, 80)
            f_60 = ex.submit(fetch_em_klines, 60, 220)
            f_15 = ex.submit(fetch_em_klines, 15, 260)
            f_5 = ex.submit(fetch_em_klines, 5, 260)
            f_1 = ex.submit(fetch_em_klines, 1, 120)
            return {
                "source": "Spot XAUUSD (直连源)",
                "d1": calc_quant_indicators(f_d.result()),
                "h1": calc_quant_indicators(f_60.result()),
                "m15": calc_quant_indicators(f_15.result()),
                "m5": calc_quant_indicators(f_5.result()),
                "m1": f_1.result(),
            }
    except Exception:
        spot_mid = None
        try:
            spot_mid = fetch_swissquote_spot_mid()
        except Exception:
            pass
        m5_bars = calc_quant_indicators(fetch_yahoo_calibrated_klines("5m", "5d", spot_mid))
        try:
            m1_bars = fetch_yahoo_calibrated_klines("1m", "1d", spot_mid)
        except Exception:
            m1_bars = m5_bars[-30:]
        return {
            "source": "Spot XAUUSD (国际源)",
            "d1": calc_quant_indicators(fetch_yahoo_calibrated_klines("1d", "3mo", spot_mid)),
            "h1": calc_quant_indicators(fetch_yahoo_calibrated_klines("60m", "1mo", spot_mid)),
            "m15": calc_quant_indicators(fetch_yahoo_calibrated_klines("15m", "10d", spot_mid)),
            "m5": m5_bars,
            "m1": m1_bars,
        }


# ==================== 基础与高阶量化数学算子 ====================
def calc_ema(values: list, period: int) -> list:
    alpha = 2.0 / (period + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(alpha * v + (1.0 - alpha) * out[-1])
    return out


def calc_rma(values: list, period: int) -> list:
    """Wilder's Smoothing (用于标准 ATR / ADX / RSI)"""
    alpha = 1.0 / period
    out = [values[0]]
    for v in values[1:]:
        out.append(alpha * v + (1.0 - alpha) * out[-1])
    return out


def calc_wma(values: list, period: int) -> list:
    out = []
    denom = period * (period + 1) / 2.0
    for i in range(len(values)):
        if i + 1 < period:
            w_len = i + 1
            d = w_len * (w_len + 1) / 2.0
            s = sum(values[j] * (j + 1) for j in range(w_len))
            out.append(s / d)
        else:
            window = values[i - period + 1:i + 1]
            s = sum(window[j] * (j + 1) for j in range(period))
            out.append(s / denom)
    return out


def calc_hma(values: list, period: int) -> list:
    """Hull Moving Average (赫尔零延迟均线): WMA(2*WMA(n/2) - WMA(n), sqrt(n))"""
    half = max(2, int(period / 2))
    sqrt_n = max(2, int(round(math.sqrt(period))))
    wma_half = calc_wma(values, half)
    wma_full = calc_wma(values, period)
    diff = [2.0 * a - b for a, b in zip(wma_half, wma_full)]
    return calc_wma(diff, sqrt_n)


def linreg_last(values: list) -> float:
    """计算窗口末尾的线性回归拟合值（用于 LazyBear TTM Squeeze Momentum）"""
    n = len(values)
    if n <= 1:
        return values[-1] if values else 0.0
    sx = n * (n - 1) / 2.0
    sy = sum(values)
    sxx = n * (n - 1) * (2 * n - 1) / 6.0
    sxy = sum(i * values[i] for i in range(n))
    denom = n * sxx - sx * sx
    if denom == 0:
        return sy / n
    slope = (n * sxy - sx * sy) / denom
    intercept = (sy - slope * sx) / n
    return intercept + slope * (n - 1)


# ==================== 六维现代量化指标合成计算 ====================
def calc_quant_indicators(bars: list) -> list:
    n = len(bars)
    closes = [b["close"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    hl2 = [(h + l) / 2.0 for h, l in zip(highs, lows)]
    hlc3 = [(h + l + c) / 3.0 for h, l, c in zip(highs, lows, closes)]

    # 1. 零延迟 HMA(9) / HMA(21) 与兼容 EMA20/60
    hma9 = calc_hma(closes, 9)
    hma21 = calc_hma(closes, 21)
    ema20 = calc_ema(closes, 20)
    ema60 = calc_ema(closes, 60)

    # 2. Wilder True Range & ATR(10), ATR(14), ATR(20)
    trs = [highs[0] - lows[0]]
    for i in range(1, n):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    atr10 = calc_rma(trs, 10)
    atr14 = calc_rma(trs, 14)

    # 3. SuperTrend (period=10, multiplier=2.8 — 机构黄金日内黄金参数)
    st_mult = 2.8
    st_upper, st_lower, st_val, st_dir = [0.0] * n, [0.0] * n, [0.0] * n, [1] * n
    for i in range(n):
        basic_ub = hl2[i] + st_mult * atr10[i]
        basic_lb = hl2[i] - st_mult * atr10[i]
        if i == 0:
            st_upper[i], st_lower[i] = basic_ub, basic_lb
            st_dir[i] = 1
            st_val[i] = st_lower[i]
        else:
            st_upper[i] = basic_ub if (basic_ub < st_upper[i - 1] or closes[i - 1] > st_upper[i - 1]) else st_upper[i - 1]
            st_lower[i] = basic_lb if (basic_lb > st_lower[i - 1] or closes[i - 1] < st_lower[i - 1]) else st_lower[i - 1]
            if st_dir[i - 1] == 1:
                st_dir[i] = -1 if closes[i] < st_lower[i] else 1
            else:
                st_dir[i] = 1 if closes[i] > st_upper[i] else -1
            st_val[i] = st_lower[i] if st_dir[i] == 1 else st_upper[i]

    # 4. Wilder ADX(14) + DI+ / DI-
    up_move = [0.0] + [highs[i] - highs[i - 1] for i in range(1, n)]
    down_move = [0.0] + [lows[i - 1] - lows[i] for i in range(1, n)]
    plus_dm = [up_move[i] if (up_move[i] > down_move[i] and up_move[i] > 0) else 0.0 for i in range(n)]
    minus_dm = [down_move[i] if (down_move[i] > up_move[i] and down_move[i] > 0) else 0.0 for i in range(n)]
    sm_pdm = calc_rma(plus_dm, 14)
    sm_mdm = calc_rma(minus_dm, 14)
    pdi = [(100.0 * sm_pdm[i] / atr14[i]) if atr14[i] > 0 else 0.0 for i in range(n)]
    mdi = [(100.0 * sm_mdm[i] / atr14[i]) if atr14[i] > 0 else 0.0 for i in range(n)]
    dx = [(100.0 * abs(pdi[i] - mdi[i]) / (pdi[i] + mdi[i])) if (pdi[i] + mdi[i]) > 0 else 0.0 for i in range(n)]
    adx14 = calc_rma(dx, 14)

    # 5. Choppiness Index CHOP(14): 100 * log10(sum(TR,14)/(HH14-LL14)) / log10(14)
    chop14 = [50.0] * n
    log14 = math.log10(14.0)
    for i in range(13, n):
        sum_tr = sum(trs[i - 13:i + 1])
        hh = max(highs[i - 13:i + 1])
        ll = min(lows[i - 13:i + 1])
        rng = hh - ll
        if rng > 0 and sum_tr > 0:
            chop14[i] = max(0.0, min(100.0, 100.0 * math.log10(sum_tr / rng) / log14))

    # 6. TTM Squeeze (Bollinger 20,2.0 vs Keltner 20,1.5) & LazyBear Squeeze Momentum
    sqz_on = [False] * n
    sqz_mom = [0.0] * n
    ema20_kc = calc_ema(closes, 20)
    atr20_kc = calc_rma(trs, 20)
    for i in range(19, n):
        win_c = closes[i - 19:i + 1]
        mean_c = sum(win_c) / 20.0
        std_c = math.sqrt(sum((x - mean_c) ** 2 for x in win_c) / 20.0)
        bb_ub, bb_lb = mean_c + 2.0 * std_c, mean_c - 2.0 * std_c
        kc_ub, kc_lb = ema20_kc[i] + 1.5 * atr20_kc[i], ema20_kc[i] - 1.5 * atr20_kc[i]
        sqz_on[i] = (bb_lb > kc_lb) and (bb_ub < kc_ub)

        # Momentum delta series over 20-bar window
        deltas = []
        for k in range(i - 19, i + 1):
            w_st = max(0, k - 19)
            hh20 = max(highs[w_st:k + 1])
            ll20 = min(lows[w_st:k + 1])
            sma20_k = sum(closes[w_st:k + 1]) / len(closes[w_st:k + 1])
            mid_anchor = ((hh20 + ll20) / 2.0 + sma20_k) / 2.0
            deltas.append(closes[k] - mid_anchor)
        sqz_mom[i] = linreg_last(deltas)

    # 7. Wilder RSI(14)
    gains = [0.0] + [max(0.0, closes[i] - closes[i - 1]) for i in range(1, n)]
    losses = [0.0] + [max(0.0, closes[i - 1] - closes[i]) for i in range(1, n)]
    avg_g = calc_rma(gains, 14)
    avg_l = calc_rma(losses, 14)
    rsi14 = [100.0 if avg_l[i] == 0 else (100.0 - 100.0 / (1.0 + avg_g[i] / avg_l[i])) for i in range(n)]

    # 8. 日内锚定公允价值带 Session VWAP / Activity-Weighted TWAP & Z-Score (±1σ, ±2σ)
    # 以每日日期分界重置锚点；现货外汇无交易所成交量时采用真实波幅(TR+0.2)作为机构活跃度权重
    vwap_val, vwap_z = [closes[0]] * n, [0.0] * n
    cur_day = ""
    cum_w, cum_wp, cum_wp2 = 0.0, 0.0, 0.0
    for i in range(n):
        day_key = bars[i]["time"][:10]
        if day_key != cur_day:
            cur_day = day_key
            cum_w, cum_wp, cum_wp2 = 0.0, 0.0, 0.0
        w = bars[i]["vol"] if bars[i].get("vol", 0) > 0 else (trs[i] + 0.2)
        tp_px = hlc3[i]
        cum_w += w
        cum_wp += w * tp_px
        cum_wp2 += w * (tp_px ** 2)
        mean_vwap = cum_wp / cum_w
        variance = max(0.0, (cum_wp2 / cum_w) - (mean_vwap ** 2))
        std_vwap = math.sqrt(variance)
        vwap_val[i] = mean_vwap
        vwap_z[i] = ((closes[i] - mean_vwap) / std_vwap) if std_vwap > 0.3 else 0.0

    for i, b in enumerate(bars):
        b["hma9"] = round(hma9[i], 2)
        b["hma21"] = round(hma21[i], 2)
        b["ema20"] = round(ema20[i], 2)
        b["ema60"] = round(ema60[i], 2)
        b["atr14"] = round(atr14[i], 2)
        b["st_dir"] = st_dir[i]          # +1 多头绿轨, -1 空头红轨
        b["st_val"] = round(st_val[i], 2)
        b["adx"] = round(adx14[i], 1)
        b["pdi"] = round(pdi[i], 1)
        b["mdi"] = round(mdi[i], 1)
        b["chop"] = round(chop14[i], 1)
        b["sqz_on"] = sqz_on[i]
        b["sqz_fired"] = (i >= 1 and sqz_on[i - 1] and not sqz_on[i])
        b["sqz_mom"] = round(sqz_mom[i], 2)
        b["rsi"] = round(rsi14[i], 1)
        b["vwap"] = round(vwap_val[i], 2)
        b["vwap_z"] = round(vwap_z[i], 2)
    return bars


# ==================== SMC (Smart Money Concepts) 机构微结构识别器 ====================
def analyze_smc_structure(bars: list, swing_len: int = 3) -> dict:
    """
    纯 Python 实现 joshyattridge/smart-money-concepts 核心四件套:
      1) Fractal Swing Highs & Swing Lows (分形波段高低点)
      2) BOS (顺势结构突破) & CHoCH (趋势性质反转)
      3) Unmitigated FVG (未回补三K线公允价值失衡缺口)
      4) Unmitigated Order Blocks (未失效机构订单块) & Liquidity Sweep (流动性猎杀扫损针)
    """
    # 仅在已收盘K线上确认分形拐点 (排除最后一根未走完的 bars[-1])
    closed = bars[:-1]
    m = len(closed)
    swing_highs = []  # (idx, price, time)
    swing_lows = []

    for i in range(swing_len, m - swing_len):
        h_i = closed[i]["high"]
        l_i = closed[i]["low"]
        if all(h_i >= closed[j]["high"] for j in range(i - swing_len, i + swing_len + 1) if j != i):
            if not swing_highs or i - swing_highs[-1][0] >= swing_len:
                swing_highs.append((i, h_i, closed[i]["time"]))
        if all(l_i <= closed[j]["low"] for j in range(i - swing_len, i + swing_len + 1) if j != i):
            if not swing_lows or i - swing_lows[-1][0] >= swing_len:
                swing_lows.append((i, l_i, closed[i]["time"]))

    # 1. BOS / CHoCH 结构追踪
    struct_trend = 0  # +1 多头结构, -1 空头结构
    last_event = None  # {"type": "BOS_BULL" / "CHOCH_BULL" / "BOS_BEAR" / "CHOCH_BEAR", "level": ..., "bar_idx": ..., "bars_ago": ...}
    sh_ptr, sl_ptr = 0, 0
    active_sh, active_sl = None, None
    broken_sh, broken_sl = set(), set()

    for i in range(m):
        while sh_ptr < len(swing_highs) and swing_highs[sh_ptr][0] + swing_len <= i:
            active_sh = swing_highs[sh_ptr]
            sh_ptr += 1
        while sl_ptr < len(swing_lows) and swing_lows[sl_ptr][0] + swing_len <= i:
            active_sl = swing_lows[sl_ptr]
            sl_ptr += 1

        c_px = closed[i]["close"]
        if active_sh and active_sh[0] not in broken_sh and c_px > active_sh[1]:
            broken_sh.add(active_sh[0])
            ev_type = "BOS_BULL" if struct_trend >= 0 else "CHOCH_BULL"
            struct_trend = 1
            last_event = {"type": ev_type, "level": round(active_sh[1], 2), "bar_idx": i, "bars_ago": m - 1 - i, "origin_idx": active_sh[0]}
        elif active_sl and active_sl[0] not in broken_sl and c_px < active_sl[1]:
            broken_sl.add(active_sl[0])
            ev_type = "BOS_BEAR" if struct_trend <= 0 else "CHOCH_BEAR"
            struct_trend = -1
            last_event = {"type": ev_type, "level": round(active_sl[1], 2), "bar_idx": i, "bars_ago": m - 1 - i, "origin_idx": active_sl[0]}

    # 额外检查当前最新进行中K线是否刚刚刺破/突破最近波段点
    last_sh = swing_highs[-1] if swing_highs else (m - 5, max(b["high"] for b in closed[-10:]), "")
    last_sl = swing_lows[-1] if swing_lows else (m - 5, min(b["low"] for b in closed[-10:]), "")

    # 2. 未回补 FVG (Fair Value Gaps — 扫描近 40 根K线)
    bull_fvgs = []
    bear_fvgs = []
    start_scan = max(2, len(bars) - 42)
    for i in range(start_scan, len(bars) - 1):
        # Bullish FVG: bar[i].low > bar[i-2].high 且中间K线为明显位移阳线
        gap_bull = bars[i]["low"] - bars[i - 2]["high"]
        if gap_bull >= 0.6 and bars[i - 1]["close"] > bars[i - 1]["open"]:
            btm, top = bars[i - 2]["high"], bars[i]["low"]
            # 检查后续K线是否完全跌穿回补 (mitigated when subsequent low <= btm)
            mitigated = any(bars[k]["low"] <= btm for k in range(i + 1, len(bars)))
            if not mitigated:
                bull_fvgs.append({"bottom": round(btm, 2), "top": round(top, 2), "time": bars[i - 1]["time"]})

        # Bearish FVG: bar[i].high < bar[i-2].low 且中间K线为明显位移阴线
        gap_bear = bars[i - 2]["low"] - bars[i]["high"]
        if gap_bear >= 0.6 and bars[i - 1]["close"] < bars[i - 1]["open"]:
            btm, top = bars[i]["high"], bars[i - 2]["low"]
            mitigated = any(bars[k]["high"] >= top for k in range(i + 1, len(bars)))
            if not mitigated:
                bear_fvgs.append({"bottom": round(btm, 2), "top": round(top, 2), "time": bars[i - 1]["time"]})

    # 3. 未失效 Order Blocks (OB: 引发强劲位移浪前的最后一根反向K线)
    bull_obs = []
    bear_obs = []
    for i in range(max(3, len(bars) - 45), len(bars) - 2):
        atr = bars[i]["atr14"]
        # 看涨位移: 随后1~2根阳线合力推进 > 1.2 * ATR
        if bars[i]["close"] < bars[i]["open"]:
            disp_up = max(bars[i + 1]["close"], bars[min(len(bars) - 1, i + 2)]["close"]) - bars[i]["high"]
            if disp_up >= 1.1 * atr:
                ob_btm, ob_top = bars[i]["low"], max(bars[i]["open"], bars[i]["high"])
                invalidated = any(bars[k]["close"] < ob_btm for k in range(i + 2, len(bars)))
                if not invalidated:
                    bull_obs.append({"bottom": round(ob_btm, 2), "top": round(ob_top, 2), "time": bars[i]["time"]})
        # 看跌位移
        if bars[i]["close"] > bars[i]["open"]:
            disp_dn = bars[i]["low"] - min(bars[i + 1]["close"], bars[min(len(bars) - 1, i + 2)]["close"])
            if disp_dn >= 1.1 * atr:
                ob_btm, ob_top = min(bars[i]["open"], bars[i]["low"]), bars[i]["high"]
                invalidated = any(bars[k]["close"] > ob_top for k in range(i + 2, len(bars)))
                if not invalidated:
                    bear_obs.append({"bottom": round(ob_btm, 2), "top": round(ob_top, 2), "time": bars[i]["time"]})

    # 4. Liquidity Sweep (最近3根K线是否出现刺穿前波段高低点后迅速收回的猎杀扫损信号)
    liq_sweep = None
    for b in bars[-3:]:
        if last_sl and b["low"] < last_sl[1] - 0.3 and b["close"] > last_sl[1] + 0.2:
            liq_sweep = {"type": "BULL_SWEEP", "swept_level": round(last_sl[1], 2), "wick_low": round(b["low"], 2)}
        if last_sh and b["high"] > last_sh[1] + 0.3 and b["close"] < last_sh[1] - 0.2:
            liq_sweep = {"type": "BEAR_SWEEP", "swept_level": round(last_sh[1], 2), "wick_high": round(b["high"], 2)}

    return {
        "struct_trend": struct_trend,
        "last_event": last_event,
        "last_swing_high": round(last_sh[1], 2),
        "last_swing_low": round(last_sl[1], 2),
        "bull_fvgs": bull_fvgs[-3:],
        "bear_fvgs": bear_fvgs[-3:],
        "bull_obs": bull_obs[-2:],
        "bear_obs": bear_obs[-2:],
        "liq_sweep": liq_sweep,
    }


def get_killzone_info(now_bjt: datetime) -> tuple:
    """识别伦敦金机构活跃时段 (ICT Killzones 换算北京时间)"""
    hm = now_bjt.hour * 60 + now_bjt.minute
    if 15 * 60 <= hm <= 18 * 60 + 30:
        return "🔥 伦敦开盘 Killzone (欧盘机构高流动性黄金期)", 5
    if 20 * 60 <= hm <= 23 * 60 + 30:
        return "🔥 纽约开盘 Killzone (欧美盘重叠最强爆发期)", 5
    if 9 * 60 <= hm < 15 * 60:
        return "🌏 亚盘流动性积聚时段 (偏箱体回踩与扫损)", 0
    return "🌙 欧盘午后/美盘尾段过渡期", 0


def avoid_round_number_trap(sl_price: float, direction: str) -> float:
    nearest_10 = round(sl_price / 10.0) * 10.0
    if direction == "LONG" and -1.3 <= (sl_price - nearest_10) <= 0.3:
        return round(nearest_10 - 1.8, 2)
    if direction == "SHORT" and -0.3 <= (sl_price - nearest_10) <= 1.3:
        return round(nearest_10 + 1.8, 2)
    return round(sl_price, 2)


# ==================== 状态持久化 ====================
def load_state(state_file: str) -> dict:
    if state_file and os.path.exists(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"active_order": None, "last_closed": None}


def save_state(state_file: str, state: dict):
    if not state_file:
        return
    try:
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ==================== V7.1 到位冲关二次会诊 (SMC + SuperTrend + CHOP + ADX + VWAP) ====================
def assess_continuation_momentum(direction: str, now: float, recent_ext: float, risk: float, data: dict, smc5: dict) -> tuple:
    """
    到达 TP1 / TP2 时，用现代六维量化因子裁决是【立即止盈落袋】还是【SuperTrend移动锁利继续格局拿大肉】
    """
    m5, m15, h1, d1 = data["m5"], data["m15"], data["h1"], data["d1"]
    c5, c5_closed = m5[-1], m5[-2]
    c15 = m15[-1]
    prev_day_high = d1[-2]["high"] if len(d1) >= 2 else 0.0
    prev_day_low = d1[-2]["low"] if len(d1) >= 2 else 0.0

    score = 100
    notes = []

    body = abs(c5_closed["close"] - c5_closed["open"])
    upper_wick = c5_closed["high"] - max(c5_closed["open"], c5_closed["close"])
    lower_wick = min(c5_closed["open"], c5_closed["close"]) - c5_closed["low"]
    cur_body = abs(c5["close"] - c5["open"])
    cur_uw = c5["high"] - max(c5["open"], c5["close"])
    cur_lw = min(c5["open"], c5["close"]) - c5["low"]

    if direction == "LONG":
        # 1) Liquidity Sweep 扫顶或反向 CHoCH 结构转空
        if smc5["liq_sweep"] and smc5["liq_sweep"]["type"] == "BEAR_SWEEP":
            score -= 40
            notes.append(f"SMC 警示：上方 {smc5['liq_sweep']['swept_level']} 出现机构扫损冲高回落针 (-40)")
        if smc5["last_event"] and smc5["last_event"]["type"] == "CHOCH_BEAR" and smc5["last_event"]["bars_ago"] <= 2 and now <= smc5["last_event"]["level"] + 2.0:
            score -= 45
            notes.append(f"SMC 结构反转：5m 刚发生看跌 CHoCH 跌破 {smc5['last_event']['level']} (-45)")

        # 2) 当根长上影/前一日大双顶强阻墙检查
        if cur_uw > 2.2 and cur_uw > cur_body:
            score -= 30
            notes.append(f"当根 5m 冲高留下 {cur_uw:.1f} 美金长上影抛压 (-30)")
        if prev_day_high > 0 and -1.0 <= (prev_day_high - recent_ext) <= 2.5:
            score -= 25
            notes.append(f"正撞上前一日最高点大双顶强阻墙({prev_day_high:.2f}) (-25)")

        # 2) 回吐与 SuperTrend / HMA(9) 零延迟线检查
        pullback = recent_ext - now
        if pullback > max(3.2, 0.45 * risk):
            score -= 35
            notes.append(f"已从极值 {recent_ext:.2f} 回吐 {pullback:.1f} 美金 (-35)")
        if c5["st_dir"] == -1:
            score -= 40
            notes.append(f"5m SuperTrend 已翻空为红轨({c5['st_val']}) (-40)")
        elif now < c5["hma9"] and c5["hma9"] < m5[-2]["hma9"]:
            score -= 20
            notes.append(f"零延迟 HMA9({c5['hma9']}) 向下拐头减速 (-20)")

        # 3) TTM Squeeze 动量柱与 ADX/CHOP 趋势纯度
        if c5["sqz_mom"] < m5[-2]["sqz_mom"] < m5[-3]["sqz_mom"]:
            score -= 18
            notes.append("Squeeze 线性回归动量柱连续两根衰减 (-18)")
        if c5["chop"] > 56.0 or c5["adx"] < 18.0:
            score -= 20
            notes.append(f"趋势强度偏弱 CHOP={c5['chop']} / ADX={c5['adx']}，易陷入震荡回吐 (-20)")

        # 4) VWAP Z-Score 极端超买溢价区与上方 Bearish OB 供给墙
        if c5["vwap_z"] >= 2.35 and c5["rsi"] >= 74:
            score -= 22
            notes.append(f"日内 VWAP 偏离达 +{c5['vwap_z']}σ 极端溢价超买区(RSI={c5['rsi']}) (-22)")
        near_bear_ob = [ob for ob in smc5["bear_obs"] if ob["bottom"] - 1.5 <= now <= ob["top"] + 0.5]
        if near_bear_ob and upper_wick > body:
            score -= 25
            notes.append(f"正撞入上方 5m 空头订单块 OB({near_bear_ob[-1]['bottom']}~{near_bear_ob[-1]['top']}) 受阻 (-25)")

        if not notes:
            notes.append(f"SuperTrend绿轨护航({c5['st_val']}) + HMA9上扬 + CHOP={c5['chop']}/ADX={c5['adx']} 单边趋势强劲")

    else:  # SHORT
        if smc5["liq_sweep"] and smc5["liq_sweep"]["type"] == "BULL_SWEEP":
            score -= 40
            notes.append(f"SMC 警示：下方 {smc5['liq_sweep']['swept_level']} 出现机构扫损探底抽回针 (-40)")
        if smc5["last_event"] and smc5["last_event"]["type"] == "CHOCH_BULL" and smc5["last_event"]["bars_ago"] <= 2 and now >= smc5["last_event"]["level"] - 2.0:
            score -= 45
            notes.append(f"SMC 结构反转：5m 刚发生看涨 CHoCH 突破 {smc5['last_event']['level']} (-45)")
        if cur_lw > 2.2 and cur_lw > cur_body:
            score -= 30
            notes.append(f"当根 5m 探底留下 {cur_lw:.1f} 美金长下影承接 (-30)")
        if prev_day_low > 0 and -1.0 <= (recent_ext - prev_day_low) <= 2.5:
            score -= 25
            notes.append(f"正踩上前一日最低点大双底强支撑({prev_day_low:.2f}) (-25)")

        bounce = now - recent_ext
        if bounce > max(3.2, 0.45 * risk):
            score -= 35
            notes.append(f"已从低点 {recent_ext:.2f} 反弹 {bounce:.1f} 美金 (-35)")
        if c5["st_dir"] == 1:
            score -= 40
            notes.append(f"5m SuperTrend 已翻多为绿轨({c5['st_val']}) (-40)")
        elif now > c5["hma9"] and c5["hma9"] > m5[-2]["hma9"]:
            score -= 20
            notes.append(f"零延迟 HMA9({c5['hma9']}) 向上拐头减速 (-20)")

        if c5["sqz_mom"] > m5[-2]["sqz_mom"] > m5[-3]["sqz_mom"]:
            score -= 18
            notes.append("Squeeze 空头动量柱连续收敛衰减 (-18)")
        if c5["chop"] > 56.0 or c5["adx"] < 18.0:
            score -= 20
            notes.append(f"趋势强度偏弱 CHOP={c5['chop']} / ADX={c5['adx']} (-20)")

        if c5["vwap_z"] <= -2.35 and c5["rsi"] <= 26:
            score -= 22
            notes.append(f"日内 VWAP 偏离达 {c5['vwap_z']}σ 极端折价超卖区(RSI={c5['rsi']}) (-22)")
        near_bull_ob = [ob for ob in smc5["bull_obs"] if ob["bottom"] - 0.5 <= now <= ob["top"] + 1.5]
        if near_bull_ob and lower_wick > body:
            score -= 25
            notes.append(f"正踩入下方 5m 多头订单块 OB({near_bull_ob[-1]['bottom']}~{near_bull_ob[-1]['top']}) 承接 (-25)")

        if not notes:
            notes.append(f"SuperTrend红轨压制({c5['st_val']}) + HMA9下压 + CHOP={c5['chop']}/ADX={c5['adx']} 单边下杀强劲")

    return max(0, score), notes


# ==================== 在场订单 V7.0 追踪引擎 (1分钟逐根时序回放，杜绝先损后盈误判) ====================
def track_active_order(order: dict, data: dict) -> dict:
    m5, m15 = data["m5"], data["m15"]
    m1 = data.get("m1") or m5[-30:]
    smc5 = analyze_smc_structure(m5, swing_len=3)
    smc15 = analyze_smc_structure(m15, swing_len=3)
    now = m1[-1]["close"]
    c5, c5_closed = m5[-1], m5[-2]
    c15 = m15[-1]

    last_bar_time = order.get("last_checked_bar_time", order.get("entry_bar_time", ""))
    since_bars = [b for b in m1 if b["time"] >= last_bar_time] or [m1[-1]]
    order["last_checked_bar_time"] = m1[-1]["time"]

    direction = order["direction"]
    stage = order.get("stage", 0)
    entry = order["entry_price"]
    cur_sl = order["current_sl"]
    tp1, tp2, tp3 = order["tp1_price"], order["tp2_price"], order["tp3_price"]
    risk = order["risk"]

    # 按时间先后逐根 1m K线回放，严格先判止损再判止盈；新上调的止损仅对上调时刻之后的K线生效（防同根K线幽灵扫损）
    sl_guard_time = order.get("sl_updated_bar_time", "")
    sl_hit_bar = None
    tp_hit_level = 0
    recent_high = since_bars[0]["high"]
    recent_low = since_bars[0]["low"]
    for b in since_bars:
        if b["high"] > recent_high:
            recent_high = b["high"]
        if b["low"] < recent_low:
            recent_low = b["low"]
        can_check_sl = (not sl_guard_time) or (b["time"] > sl_guard_time)
        if direction == "LONG":
            if can_check_sl and b["low"] <= cur_sl:
                sl_hit_bar = b
                break
            if b["high"] >= tp3:
                tp_hit_level = max(tp_hit_level, 3)
            elif stage <= 1 and b["high"] >= tp2:
                tp_hit_level = max(tp_hit_level, 2)
            elif stage == 0 and b["high"] >= tp1:
                tp_hit_level = max(tp_hit_level, 1)
        else:
            if can_check_sl and b["high"] >= cur_sl:
                sl_hit_bar = b
                break
            if b["low"] <= tp3:
                tp_hit_level = max(tp_hit_level, 3)
            elif stage <= 1 and b["low"] <= tp2:
                tp_hit_level = max(tp_hit_level, 2)
            elif stage == 0 and b["low"] <= tp1:
                tp_hit_level = max(tp_hit_level, 1)

    pnl_now = round((now - entry) if direction == "LONG" else (entry - now), 2)
    fav_win = (recent_high - entry) if direction == "LONG" else (entry - recent_low)
    max_fav = round(max(order.get("max_favorable", 0.0), fav_win), 2)
    order["max_favorable"] = max_fav

    event_type = None
    event_msg = ""
    cont_info = None
    order_closed = False
    age_hours = (time.time() - order.get("opened_ts", time.time())) / 3600.0

    if direction == "LONG":
        if sl_hit_bar is not None or now <= cur_sl:
            order_closed = True
            hit_t = sl_hit_bar["time"][-5:] if sl_hit_bar else datetime.now(BJT).strftime("%H:%M")
            locked_pnl = round(cur_sl - entry, 2)
            if stage >= 1 or order.get("be_moved"):
                event_type = "TRAILING_STOP_WIN"
                event_msg = f"🛡️ **移动锁利/保本止损已在 `{hit_t}` 触发 (`{cur_sl:.2f}`)**：多单回撤触及保护位，实盘锁定 **`{locked_pnl:+.2f}` 美金** 收官（最高浮盈 `+{max_fav:.1f}` 美金），恢复空仓寻猎！"
            else:
                event_type = "SL_CLOSE"
                event_msg = f"🛑 **防守止损已在 `{hit_t}` 触发 (`{cur_sl:.2f}`)**：多单结构破位离场，严禁扛单，恢复空仓等待下一轮右侧信号。"

        elif tp_hit_level >= 3:
            cont_score, notes = assess_continuation_momentum("LONG", now, recent_high, risk, data, smc5)
            cont_info = {"score": cont_score, "notes": notes}
            order_closed = True
            event_type = "TP3_FINAL_WIN"
            tip = f"疯牛动能仍强（会诊 `{cont_score}` 分），若留底仓可沿 `5m SuperTrend ({c5['st_val']})` 跟踪！" if cont_score >= 70 else "高位出现减速信号，建议全仓止盈落袋！"
            event_msg = f"👑 **终极 TP3 (`{tp3:.2f}`) 达成！单笔狂揽 `+{tp3-entry:.1f}` 美金 (`{((tp3-entry)/risk):.1f}R`)！**\n• **量化会诊**：{tip}"

        elif stage <= 1 and recent_high >= tp2:
            cont_score, notes = assess_continuation_momentum("LONG", now, recent_high, risk, data, smc5)
            cont_info = {"score": cont_score, "notes": notes}
            if cont_score >= 65 and now > tp1:
                order["stage"] = 2
                order["be_moved"] = True
                st_guard = c5["st_val"] if c5["st_dir"] == 1 else tp1
                new_sl = round(max(tp1, min(now - 2.0, st_guard)), 2)
                order["current_sl"] = max(order["current_sl"], new_sl)
                event_type = "TP2_HOLD_FOR_TP3"
                event_msg = (
                    f"🔥 **TP2 (`{tp2:.2f}`) 强势突破！六维续拿会诊 `{cont_score}/100 分` —— 继续格局冲刺终极 TP3 (`{tp3:.2f}`)！**\n"
                    f"• **会诊因子**：{'；'.join(notes)}\n"
                    f"• **SuperTrend 锁利上移**：请将止损大幅推高至 **`{order['current_sl']:.2f}`**（已锁死 `+{order['current_sl']-entry:.1f}` 美金大肉）！"
                )
            else:
                order_closed = True
                event_type = "TP2_TAKE_PROFIT"
                event_msg = f"🏆 **TP2 (`{tp2:.2f}`) 达成 + 冲关动能放缓（会诊 `{cont_score}/100`）—— 建议现价 `{now:.2f}` 全部止盈收官！**\n• **会诊因子**：{'；'.join(notes)}"

        elif stage == 0 and recent_high >= tp1:
            cont_score, notes = assess_continuation_momentum("LONG", now, recent_high, risk, data, smc5)
            cont_info = {"score": cont_score, "notes": notes}
            if cont_score >= 60 and now > entry + 2.0:
                order["stage"] = 1
                order["be_moved"] = True
                # 过TP1继续拿TP2时，至少锁住 TP1 利润的 65%，绝不把大肉吐回去
                lock_65 = entry + 0.65 * (tp1 - entry)
                st_guard = c5["st_val"] if (c5["st_dir"] == 1 and c5["st_val"] > lock_65) else lock_65
                new_sl = round(min(now - 1.8, max(lock_65, st_guard)), 2)
                order["current_sl"] = max(order["current_sl"], new_sl)
                order["sl_updated_bar_time"] = m1[-1]["time"]
                event_type = "TP1_HOLD_FOR_TP2"
                event_msg = (
                    f"🚀 **到达 TP1 (`{tp1:.2f}`)！六维冲关会诊 `{cont_score}/100 分` —— 趋势强劲别下车，继续拿向 TP2 (`{tp2:.2f}`)！**\n"
                    f"• **会诊因子**：{'；'.join(notes)}\n"
                    f"• **关键锁利动作**：无需平仓下车，**请立即将止损上移至 `{order['current_sl']:.2f}`**（保底稳赚 `+{order['current_sl']-entry:.1f}` 美金），向 TP2 进发！"
                )
            else:
                order_closed = True
                event_type = "TP1_TAKE_PROFIT"
                event_msg = f"💰 **到达 TP1 (`{tp1:.2f}`) 但微结构出现受阻信号（会诊 `{cont_score}/100`）—— 建议立即全部止盈落袋！**\n• **会诊因子**：{'；'.join(notes)}"

        elif stage >= 1:
            # 用 5m SuperTrend 绿轨自动上推移动止损
            if c5["st_dir"] == 1 and c5["st_val"] >= order["current_sl"] + 1.8 and c5["st_val"] < now - 1.2:
                order["current_sl"] = round(c5["st_val"], 2)
                event_type = "TRAIL_SL_UP"
                event_msg = f"📈 **SuperTrend 动态移动止损上调**：多单稳步推进中，请将保护止损跟移至 5m SuperTrend 轨 **`{order['current_sl']:.2f}`**（锁利 `+{order['current_sl']-entry:.1f}` 美金）！"

        else:
            # stage == 0: 检查 SMC CHoCH + SuperTrend 双重反转提前逃命，或首次推保本
            if c5["st_dir"] == -1 and c15["st_dir"] == -1 and smc5["struct_trend"] == -1 and now < entry - 1.5:
                order_closed = True
                event_type = "STRUCT_EXIT"
                event_msg = f"⚠️ **SMC 结构提前证伪预警**：5m 发生看跌 CHoCH 且 5m/15m SuperTrend 双双翻空，建议现价 `{now:.2f}` 提前离场规避止损！"
            elif (not order.get("be_moved")) and max_fav >= min(5.0, max(3.8, round(0.55 * risk, 2))) and now > entry + 1.5:
                order["be_moved"] = True
                order["current_sl"] = round(entry + 0.3, 2)
                event_type = "BE_MOVE"
                event_msg = f"🛡️ **推保本响铃：多单最高已达 `{recent_high:.2f}`（浮盈 `+{max_fav:.1f}` 美金）**！请将止损推至成本位 **`{order['current_sl']:.2f}`** 锁死零风险，等待 TP1 (`{tp1:.2f}`) 自动冲关会诊！"

    else:  # SHORT
        if sl_hit_bar is not None or now >= cur_sl:
            order_closed = True
            hit_t = sl_hit_bar["time"][-5:] if sl_hit_bar else datetime.now(BJT).strftime("%H:%M")
            locked_pnl = round(entry - cur_sl, 2)
            if stage >= 1 or order.get("be_moved"):
                event_type = "TRAILING_STOP_WIN"
                event_msg = f"🛡️ **移动锁利/保本止损已在 `{hit_t}` 触发 (`{cur_sl:.2f}`)**：空单反抽触及保护位，锁定 **`{locked_pnl:+.2f}` 美金** 收官，恢复空仓寻猎！"
            else:
                event_type = "SL_CLOSE"
                event_msg = f"🛑 **防守止损已在 `{hit_t}` 触发 (`{cur_sl:.2f}`)**：空单结构破位离场，恢复空仓等待下一轮机会。"

        elif tp_hit_level >= 3:
            cont_score, notes = assess_continuation_momentum("SHORT", now, recent_low, risk, data, smc5)
            cont_info = {"score": cont_score, "notes": notes}
            order_closed = True
            event_type = "TP3_FINAL_WIN"
            tip = f"瀑布动能仍强（会诊 `{cont_score}` 分），若留底仓可沿 `5m SuperTrend ({c5['st_val']})` 跟踪！" if cont_score >= 70 else "低位动能收敛，建议全部止盈落袋！"
            event_msg = f"👑 **终极 TP3 (`{tp3:.2f}`) 达成！单笔狂揽 `+{entry-tp3:.1f}` 美金 (`{((entry-tp3)/risk):.1f}R`)！**\n• **量化会诊**：{tip}"

        elif stage <= 1 and recent_low <= tp2:
            cont_score, notes = assess_continuation_momentum("SHORT", now, recent_low, risk, data, smc5)
            cont_info = {"score": cont_score, "notes": notes}
            if cont_score >= 65 and now < tp1:
                order["stage"] = 2
                order["be_moved"] = True
                st_guard = c5["st_val"] if c5["st_dir"] == -1 else tp1
                new_sl = round(min(tp1, max(now + 2.0, st_guard)), 2)
                order["current_sl"] = min(order["current_sl"], new_sl)
                event_type = "TP2_HOLD_FOR_TP3"
                event_msg = (
                    f"🔥 **TP2 (`{tp2:.2f}`) 强势击穿！六维续拿会诊 `{cont_score}/100 分` —— 继续格局冲刺终极 TP3 (`{tp3:.2f}`)！**\n"
                    f"• **会诊因子**：{'；'.join(notes)}\n"
                    f"• **SuperTrend 锁利下压**：请将止损大幅下调至 **`{order['current_sl']:.2f}`**（已锁死 `+{entry-order['current_sl']:.1f}` 美金大肉）！"
                )
            else:
                order_closed = True
                event_type = "TP2_TAKE_PROFIT"
                event_msg = f"🏆 **TP2 (`{tp2:.2f}`) 达成 + 下杀动能放缓（会诊 `{cont_score}/100`）—— 建议现价 `{now:.2f}` 全部止盈收官！**\n• **会诊因子**：{'；'.join(notes)}"

        elif stage == 0 and recent_low <= tp1:
            cont_score, notes = assess_continuation_momentum("SHORT", now, recent_low, risk, data, smc5)
            cont_info = {"score": cont_score, "notes": notes}
            if cont_score >= 60 and now < entry - 2.0:
                order["stage"] = 1
                order["be_moved"] = True
                lock_65 = entry - 0.65 * (entry - tp1)
                st_guard = c5["st_val"] if (c5["st_dir"] == -1 and c5["st_val"] < lock_65) else lock_65
                new_sl = round(max(now + 1.8, min(lock_65, st_guard)), 2)
                order["current_sl"] = min(order["current_sl"], new_sl)
                order["sl_updated_bar_time"] = m1[-1]["time"]
                event_type = "TP1_HOLD_FOR_TP2"
                event_msg = (
                    f"🚀 **到达 TP1 (`{tp1:.2f}`)！六维冲关会诊 `{cont_score}/100 分` —— 下杀强劲别下车，继续拿向 TP2 (`{tp2:.2f}`)！**\n"
                    f"• **会诊因子**：{'；'.join(notes)}\n"
                    f"• **关键锁利动作**：**请立即将止损下压至 `{order['current_sl']:.2f}`**（保底稳赚 `+{entry-order['current_sl']:.1f}` 美金），向 TP2 进发！"
                )
            else:
                order_closed = True
                event_type = "TP1_TAKE_PROFIT"
                event_msg = f"💰 **到达 TP1 (`{tp1:.2f}`) 但微结构出现承接信号（会诊 `{cont_score}/100`）—— 建议立即全部止盈落袋！**\n• **会诊因子**：{'；'.join(notes)}"

        elif stage >= 1:
            if c5["st_dir"] == -1 and c5["st_val"] <= order["current_sl"] - 1.8 and c5["st_val"] > now + 1.2:
                order["current_sl"] = round(c5["st_val"], 2)
                event_type = "TRAIL_SL_UP"
                event_msg = f"📉 **SuperTrend 动态移动止损下调**：空单稳步推进中，请将保护止损跟移至 5m SuperTrend 轨 **`{order['current_sl']:.2f}`**（锁利 `+{entry-order['current_sl']:.1f}` 美金）！"

        else:
            if c5["st_dir"] == 1 and c15["st_dir"] == 1 and smc5["struct_trend"] == 1 and now > entry + 1.5:
                order_closed = True
                event_type = "STRUCT_EXIT"
                event_msg = f"⚠️ **SMC 结构提前证伪预警**：5m 发生看涨 CHoCH 且 5m/15m SuperTrend 双双翻多，建议现价 `{now:.2f}` 提前离场！"
            elif (not order.get("be_moved")) and max_fav >= min(5.0, max(3.8, round(0.55 * risk, 2))) and now < entry - 1.5:
                order["be_moved"] = True
                order["current_sl"] = round(entry - 0.3, 2)
                event_type = "BE_MOVE"
                event_msg = f"🛡️ **推保本响铃：空单最低已探至 `{recent_low:.2f}`（浮盈 `+{max_fav:.1f}` 美金）**！请将止损移至成本位 **`{order['current_sl']:.2f}`** 锁死零风险！"

    if (not order_closed) and age_hours >= 6.0:
        order_closed = True
        event_type = "TIMEOUT_CLOSE"
        event_msg = f"⏰ **持仓超时解锁**：`{entry:.2f}` 订单已运行满 6 小时，当前现价 `{now:.2f}`（浮盈 `{pnl_now:+.1f}` 美金），系统重新开放新信号扫描。"

    stage_names = {0: f"第1阶段：冲击 TP1 ({tp1:.2f})", 1: f"第2阶段：已过TP1锁利，冲击 TP2 ({tp2:.2f})", 2: f"第3阶段：已过TP2锁大肉，冲击终极 TP3 ({tp3:.2f})"}
    stage_desc = stage_names.get(order.get("stage", 0), "")
    st_tag = f"5m SuperTrend {'🟢多头轨' if c5['st_dir']==1 else '🔴空头轨'}({c5['st_val']})"
    regime_tag = f"CHOP={c5['chop']}({'趋势顺畅' if c5['chop']<45 else ('温和波动' if c5['chop']<58 else '震荡蓄势')}) | ADX={c5['adx']} | VWAP={c5['vwap']}({c5['vwap_z']:+.1f}σ)"

    sl_txt = f"{order['current_sl']:.2f}"
    if direction == "LONG":
        fvg_sup = f"下方未回补FVG支撑 `{smc5['bull_fvgs'][-1]['bottom']}~{smc5['bull_fvgs'][-1]['top']}`" if smc5["bull_fvgs"] else "无近端缺口"
        advice = f"多头结构健康，严守保护位 `{sl_txt}` 安心拿向目标！" if c5["st_dir"] == 1 else f"短线动能回踩测试中，严守保护止损 `{sl_txt}` 不破即持有。"
        health = (
            f"{'🟢' if c5['st_dir']==1 else '🟡'} **{stage_desc}**\n"
            f"• **微结构诊断**：{st_tag} ｜ HMA9=`{c5['hma9']}` ｜ {fvg_sup}\n"
            f"• **波动率体制**：{regime_tag}\n"
            f"• **执行建议**：{advice}"
        )
    else:
        fvg_res = f"上方未回补FVG压制 `{smc5['bear_fvgs'][-1]['bottom']}~{smc5['bear_fvgs'][-1]['top']}`" if smc5["bear_fvgs"] else "无近端缺口"
        advice = f"空头结构健康，严守保护位 `{sl_txt}` 安心拿向目标！" if c5["st_dir"] == -1 else f"短线反抽测试中，严守保护止损 `{sl_txt}` 不破即持有。"
        health = (
            f"{'🟢' if c5['st_dir']==-1 else '🟡'} **{stage_desc}**\n"
            f"• **微结构诊断**：{st_tag} ｜ HMA9=`{c5['hma9']}` ｜ {fvg_res}\n"
            f"• **波动率体制**：{regime_tag}\n"
            f"• **执行建议**：{advice}"
        )

    return {
        "mode": "TRACKING",
        "now": now,
        "pnl_now": pnl_now,
        "max_fav": max_fav,
        "order": order,
        "order_closed": order_closed,
        "event_type": event_type,
        "event_msg": event_msg,
        "cont_info": cont_info,
        "should_notify": event_type is not None,
        "health": health,
        "c5": c5,
        "c15": c15,
        "smc5": smc5,
        "smc15": smc15,
    }


# ==================== 空仓寻猎态 V7.1 六维量化共振评估 ====================
def evaluate_new_entry(data: dict) -> dict:
    d1, h1, m15, m5 = data["d1"], data["h1"], data["m15"], data["m5"]
    smc5 = analyze_smc_structure(m5, swing_len=3)
    smc15 = analyze_smc_structure(m15, swing_len=3)

    today = d1[-1]
    m1 = data.get("m1") or m5[-10:]
    now = m1[-1]["close"]
    cur_m1_time = m1[-1]["time"]
    day_high, day_low = today["high"], today["low"]
    c5, c5_closed, c5_prev = m5[-1], m5[-2], m5[-3]
    c15 = m15[-1]
    c60 = h1[-1]
    kz_name, kz_bonus = get_killzone_info(datetime.now(BJT))

    # 1. 1H 大级别趋势铁律 + 多因子主导方向识别
    macro_bull = (c60["ema20"] > c60["ema60"] and now > c60["ema60"] and c60["st_dir"] == 1)
    macro_bear = (c60["ema20"] < c60["ema60"] and now < c60["ema60"] and c60["st_dir"] == -1)

    bull_votes = (1 if c15["st_dir"] == 1 else 0) + (1 if c5["st_dir"] == 1 else 0) + (1 if smc15["struct_trend"] >= 0 and smc5["struct_trend"] == 1 else 0) + (1 if c5["hma9"] > c5["hma21"] else 0)
    bear_votes = (1 if c15["st_dir"] == -1 else 0) + (1 if c5["st_dir"] == -1 else 0) + (1 if smc15["struct_trend"] <= 0 and smc5["struct_trend"] == -1 else 0) + (1 if c5["hma9"] < c5["hma21"] else 0)

    if bull_votes >= 3:
        bias = "LONG"
    elif bear_votes >= 3:
        bias = "SHORT"
    else:
        bias = "NEUTRAL"

    # 区分“底部/扫损首根起爆”与“高位末端脉冲高潮”
    move_3bar = max(b["high"] for b in m5[-3:]) - min(b["low"] for b in m5[-3:])
    move_10_up = now - min(b["low"] for b in m5[-10:])
    move_10_dn = max(b["high"] for b in m5[-10:]) - now
    c5_body = abs(c5_closed["close"] - c5_closed["open"])
    c5_uw = c5_closed["high"] - max(c5_closed["open"], c5_closed["close"])
    c5_lw = min(c5_closed["open"], c5_closed["close"]) - c5_closed["low"]
    is_climax_bull = (move_10_up > 16.0 and c5["vwap_z"] > 1.6) or (move_3bar > 15.0 and c5["vwap_z"] > 1.7)
    is_climax_bear = (move_10_dn > 16.0 and c5["vwap_z"] < -1.6) or (move_3bar > 15.0 and c5["vwap_z"] < -1.7)

    # 2. 检测机构级真突破（严格顺1H大势、非高位末端高潮）
    breakout_alert = None
    ev5 = smc5["last_event"]
    if ev5 and ev5["bars_ago"] <= 1 and c5_body >= max(2.2, 0.6 * c5_closed["atr14"]):
        if ev5["type"] in ("BOS_BULL", "CHOCH_BULL") and not macro_bear and not is_climax_bull and c5_uw < c5_body and now >= ev5["level"] and c5["chop"] < 58:
            sqz_txt = " + Squeeze挤压释放" if (c5["sqz_fired"] or m5[-2]["sqz_fired"]) else ""
            breakout_alert = f"⚡ SMC {ev5['type']} 向上位移真突破 `{ev5['level']}`（5m实体+{c5_body:.1f}美金{sqz_txt}）"
            bias = "LONG"
        elif ev5["type"] in ("BOS_BEAR", "CHOCH_BEAR") and not macro_bull and not is_climax_bear and c5_lw < c5_body and now <= ev5["level"] and c5["chop"] < 58:
            sqz_txt = " + Squeeze挤压释放" if (c5["sqz_fired"] or m5[-2]["sqz_fired"]) else ""
            breakout_alert = f"⚡ SMC {ev5['type']} 向下位移真破位 `{ev5['level']}`（5m实体-{c5_body:.1f}美金{sqz_txt}）"
            bias = "SHORT"

    score = 100 + kz_bonus
    factors = []
    if kz_bonus > 0:
        factors.append(f"✅ 时段加持 (+{kz_bonus}分)：{kz_name}")

    plan = None
    new_order = None

    if bias == "NEUTRAL" and not breakout_alert:
        score = 20
        factors.append(f"❌ 多空结构分歧 (-80分)：15m SuperTrend({'多' if c15['st_dir']==1 else '空'}) vs 5m SuperTrend({'多' if c5['st_dir']==1 else '空'})，SMC结构未形成共振")

    elif bias == "LONG":
        # 因子 A: Choppiness Index & ADX 猴市绞肉过滤
        if c5["chop"] >= 58.5 and not c5["sqz_fired"] and not breakout_alert:
            score -= 35
            factors.append(f"❌ 猴市震荡锁死 (-35分)：5m CHOP震荡指数高达 {c5['chop']} (>58.5为无序拉锯)")
        elif c5["adx"] < 17.0 and not breakout_alert:
            score -= 20
            factors.append(f"⚠️ 趋势动能偏弱 (-20分)：ADX(14)={c5['adx']} 低于启动阈值")

        # 因子 B: 零延迟 HMA9 与收盘K线右侧确认 (防阴线接飞刀)
        right_side_ok = (c5_closed["close"] > c5_closed["open"] and now >= c5["hma9"] and c5["sqz_mom"] >= m5[-2]["sqz_mom"] - 0.3)
        if not right_side_ok and not breakout_alert:
            score -= 45
            factors.append(f"❌ 右侧扳机未触发 (-45分)：5m 未收出站上零延迟 HMA9({c5['hma9']}) 的确认阳线或动量柱下行中")

        # 因子 C: Session VWAP Z-Score 溢价折价位置评估 (拒绝极端溢价追高)
        if c5["vwap_z"] > 2.1 and not breakout_alert:
            score -= 30
            factors.append(f"❌ 极端溢价禁追 (-30分)：现价偏离日内 VWAP({c5['vwap']}) 达 +{c5['vwap_z']}σ 超买区")

        # 因子 D: SMC FVG / OB / Liquidity Sweep 机构脚印加减分
        in_bull_zone = any(z["bottom"] - 1.0 <= c5_closed["low"] <= z["top"] + 1.5 for z in (smc5["bull_fvgs"] + smc5["bull_obs"]))
        if in_bull_zone:
            score += 8
            factors.append("✅ SMC 机构脚印加持 (+8分)：回踩精准获得未回补多头 FVG/OB 订单块承接")
        if smc5["liq_sweep"] and smc5["liq_sweep"]["type"] == "BULL_SWEEP":
            score += 8
            factors.append(f"✅ 流动性扫损反转 (+8分)：下方扫穿 {smc5['liq_sweep']['swept_level']} 后迅速收回")
        if smc5["liq_sweep"] and smc5["liq_sweep"]["type"] == "BEAR_SWEEP":
            score -= 35
            factors.append(f"❌ 上方扫损受阻 (-35分)：刚在 {smc5['liq_sweep']['swept_level']} 出现冲高扫损假突破针")

        # 因子 E: 上方阻力空间与 SMC / SuperTrend 精准结构止损
        res_candidates = [v for v in [c60["ema60"], smc15["last_swing_high"], day_high] if v > now + 0.8]
        for ob in smc15["bear_obs"]:
            if ob["bottom"] > now + 0.8:
                res_candidates.append(ob["bottom"])
        nearest_res = min(res_candidates) if res_candidates else now + 14.0
        if nearest_res - now < 4.0 and not breakout_alert:
            score -= 25
            factors.append(f"❌ 头顶供给区过近 (-25分)：上方强阻/订单块 {nearest_res:.2f} 距现价仅 {nearest_res-now:.1f} 美金")

        # 因子 F: 逆1H大势与高位脉冲高潮硬过滤
        if macro_bear:
            score -= 45
            breakout_alert = None
            factors.append("❌ 逆1H大空头禁多 (-45分)：1H处于空头趋势且价格在EMA60下方，不做逆势反弹多")
        if is_climax_bull:
            score -= 35
            breakout_alert = None
            factors.append(f"❌ 高位脉冲高潮禁追 (-35分)：近期已连续急涨 {move_10_up:.1f} 美金且偏离VWAP +{c5['vwap_z']}σ，严禁山顶追多")

        # 真实结构止损（最小给足 4.8美金 / 1.1*ATR 呼吸垫防毛刺秒扫，最大严控 <=9.0 美金）
        swing_l = min(b["low"] for b in m5[-4:])
        min_breath = max(4.8, round(1.1 * c5["atr14"], 2))
        raw_sl = min(swing_l - 1.2, now - min_breath)
        sl = avoid_round_number_trap(raw_sl, "LONG")
        risk = round(now - sl, 2)
        if risk > 9.0 or risk < 2.2:
            score -= 45
            breakout_alert = None
            factors.append(f"❌ 真实结构止损过大 (-45分)：距下方真实防守位 {sl:.2f} 需 {risk:.1f} 美金，严禁半空悬空追高")
        risk = max(risk, 3.0)
        tp1 = round(now + max(risk * 1.2, min(nearest_res - 0.4, risk * 1.35)) if nearest_res - now >= 4.2 else now + risk * 1.2, 2)
        tp2 = round(now + risk * 2.3, 2)
        tp3 = round(now + risk * 3.5, 2)

        plan = {
            "dir_cn": "做多 (SMC+SuperTrend 顺势多)",
            "entry": f"{now:.2f} 附近",
            "sl": f"{sl:.2f} (风险 {risk:.1f} 美金 | 结构+ATR呼吸防守)",
            "tp1": f"{tp1:.2f} (到位自动六维会诊)",
            "tp2": f"{tp2:.2f}",
            "tp3": f"{tp3:.2f}",
            "rr": f"{(tp1-now)/risk:.1f}R / {(tp2-now)/risk:.1f}R / {(tp3-now)/risk:.1f}R",
        }
        new_order = {
            "direction": "LONG",
            "stage": 0,
            "entry_price": round(now, 2),
            "initial_sl": sl,
            "current_sl": sl,
            "tp1_price": tp1,
            "tp2_price": tp2,
            "tp3_price": tp3,
            "risk": risk,
            "opened_ts": time.time(),
            "opened_time_bjt": datetime.now(BJT).strftime("%Y-%m-%d %H:%M"),
            "entry_bar_time": cur_m1_time,
            "last_checked_bar_time": cur_m1_time,
            "sl_updated_bar_time": cur_m1_time,
            "be_moved": False,
            "max_favorable": 0.0,
        }

    elif bias == "SHORT":
        if c5["chop"] >= 58.5 and not c5["sqz_fired"] and not breakout_alert:
            score -= 35
            factors.append(f"❌ 猴市震荡锁死 (-35分)：5m CHOP震荡指数高达 {c5['chop']} (>58.5为无序拉锯)")
        elif c5["adx"] < 17.0 and not breakout_alert:
            score -= 20
            factors.append(f"⚠️ 趋势动能偏弱 (-20分)：ADX(14)={c5['adx']} 低于启动阈值")

        right_side_ok = (c5_closed["close"] < c5_closed["open"] and now <= c5["hma9"] and c5["sqz_mom"] <= m5[-2]["sqz_mom"] + 0.3)
        if not right_side_ok and not breakout_alert:
            score -= 45
            factors.append(f"❌ 右侧扳机未触发 (-45分)：5m 未收出压制在零延迟 HMA9({c5['hma9']}) 下方的确认阴线")

        if c5["vwap_z"] < -2.1 and not breakout_alert:
            score -= 30
            factors.append(f"❌ 极端折价禁追空 (-30分)：现价偏离日内 VWAP({c5['vwap']}) 达 {c5['vwap_z']}σ 超卖区")

        in_bear_zone = any(z["bottom"] - 1.5 <= c5_closed["high"] <= z["top"] + 1.0 for z in (smc5["bear_fvgs"] + smc5["bear_obs"]))
        if in_bear_zone:
            score += 8
            factors.append("✅ SMC 机构脚印加持 (+8分)：反抽精准受阻于未回补空头 FVG/OB 供给区")
        if smc5["liq_sweep"] and smc5["liq_sweep"]["type"] == "BEAR_SWEEP":
            score += 8
            factors.append(f"✅ 流动性扫损反转 (+8分)：上方扫穿 {smc5['liq_sweep']['swept_level']} 后迅速收回")
        if smc5["liq_sweep"] and smc5["liq_sweep"]["type"] == "BULL_SWEEP":
            score -= 35
            factors.append(f"❌ 下方扫损承接 (-35分)：刚在 {smc5['liq_sweep']['swept_level']} 出现探底扫损长下影")

        sup_candidates = [v for v in [c60["ema60"], smc15["last_swing_low"], day_low] if v < now - 0.8]
        for ob in smc15["bull_obs"]:
            if ob["top"] < now - 0.8:
                sup_candidates.append(ob["top"])
        nearest_sup = max(sup_candidates) if sup_candidates else now - 14.0
        if now - nearest_sup < 4.0 and not breakout_alert:
            score -= 25
            factors.append(f"❌ 脚踩需求区过近 (-25分)：下方强支撑/订单块 {nearest_sup:.2f} 距现价仅 {now-nearest_sup:.1f} 美金")

        if macro_bull:
            score -= 45
            breakout_alert = None
            factors.append("❌ 逆1H大牛市禁空 (-45分)：1H处于多头主升且价格在EMA60上方，严禁在回调地板追空")
        if is_climax_bear:
            score -= 35
            breakout_alert = None
            factors.append(f"❌ 低位急跌高潮禁追空 (-35分)：近期已连续急跌 {move_10_dn:.1f} 美金且偏离VWAP {c5['vwap_z']}σ，严禁地板追空")

        swing_h = max(b["high"] for b in m5[-4:])
        min_breath = max(4.8, round(1.1 * c5["atr14"], 2))
        raw_sl = max(swing_h + 1.2, now + min_breath)
        sl = avoid_round_number_trap(raw_sl, "SHORT")
        risk = round(sl - now, 2)
        if risk > 9.0 or risk < 2.2:
            score -= 45
            breakout_alert = None
            factors.append(f"❌ 真实结构止损过大 (-45分)：距上方真实防守位 {sl:.2f} 需 {risk:.1f} 美金，严禁半空悬空追空")
        risk = max(risk, 3.0)
        tp1 = round(now - max(risk * 1.2, min(now - nearest_sup - 0.4, risk * 1.35)) if now - nearest_sup >= 4.2 else now - risk * 1.2, 2)
        tp2 = round(now - risk * 2.3, 2)
        tp3 = round(now - risk * 3.5, 2)

        plan = {
            "dir_cn": "做空 (SMC+SuperTrend 顺势空)",
            "entry": f"{now:.2f} 附近",
            "sl": f"{sl:.2f} (风险 {risk:.1f} 美金 | 结构+ATR呼吸防守)",
            "tp1": f"{tp1:.2f} (到位自动六维会诊)",
            "tp2": f"{tp2:.2f}",
            "tp3": f"{tp3:.2f}",
            "rr": f"{(now-tp1)/risk:.1f}R / {(now-tp2)/risk:.1f}R / {(now-tp3)/risk:.1f}R",
        }
        new_order = {
            "direction": "SHORT",
            "stage": 0,
            "entry_price": round(now, 2),
            "initial_sl": sl,
            "current_sl": sl,
            "tp1_price": tp1,
            "tp2_price": tp2,
            "tp3_price": tp3,
            "risk": risk,
            "opened_ts": time.time(),
            "opened_time_bjt": datetime.now(BJT).strftime("%Y-%m-%d %H:%M"),
            "entry_bar_time": cur_m1_time,
            "last_checked_bar_time": cur_m1_time,
            "sl_updated_bar_time": cur_m1_time,
            "be_moved": False,
            "max_favorable": 0.0,
        }

    # 任一硬性扣分(❌)存在时，时段/SMC加分不得把分数“救”到 80 分开仓线以上
    if any(f.startswith("❌") for f in factors) and not breakout_alert:
        score = min(score, 75)
    score = max(0, min(100, score))
    should_notify = (score >= 80) or (breakout_alert is not None)

    return {
        "mode": "IDLE_SCAN",
        "now": now,
        "day_high": day_high,
        "day_low": day_low,
        "kz_name": kz_name,
        "bias": bias,
        "score": score,
        "factors": factors,
        "breakout_alert": breakout_alert,
        "should_notify": should_notify,
        "plan": plan,
        "new_order": new_order if should_notify else None,
        "c5": c5,
        "c15": c15,
        "smc5": smc5,
        "smc15": smc15,
    }


# ==================== 飞书卡片推送 (V7.1 六维机构量化视图) ====================
def send_feishu_card(webhook_url: str, res: dict):
    now_bjt = datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S")
    now = res["now"]
    c5, c15 = res["c5"], res["c15"]
    repo = os.environ.get("GITHUB_REPOSITORY", "sunnyluck-801/xauusd-sniper")
    reset_url = f"https://github.com/{repo}/actions/workflows/xauusd_monitor.yml"
    show_reset_btn = False

    if res["mode"] == "TRACKING":
        order = res["order"]
        dir_label = "多单" if order["direction"] == "LONG" else "空单"
        ev = res["event_type"]
        show_reset_btn = not res.get("order_closed", False)

        if ev in ("TP1_HOLD_FOR_TP2", "TP2_HOLD_FOR_TP3"):
            header_color = "purple"
            title = f"🚀 黄金(XAUUSD) 止盈位六维会诊强劲·继续格局 | 现价 {now:.2f}"
        elif ev in ("TP1_TAKE_PROFIT", "TP2_TAKE_PROFIT", "TP3_FINAL_WIN"):
            header_color = "green"
            title = f"💰 黄金(XAUUSD) 止盈收官响铃 | 现价 {now:.2f}"
        elif ev in ("BE_MOVE", "TRAIL_SL_UP", "TRAILING_STOP_WIN"):
            header_color = "wathet"
            title = f"🛡️ 黄金(XAUUSD) SuperTrend/阶梯锁利提醒 | 现价 {now:.2f}"
        elif ev in ("SL_CLOSE", "STRUCT_EXIT"):
            header_color = "red"
            title = f"⚠️ 黄金(XAUUSD) SMC结构风控离场提醒 | 现价 {now:.2f}"
        else:
            header_color = "turquoise"
            title = f"📌 黄金(XAUUSD) 在场{dir_label} V7.1 六维护航 | 现价 {now:.2f}"

        body_lines = [
            f"<at id=\"all\"></at> **扫描时间**：`{now_bjt}`（北京时间）",
            f"**在场订单**：`{order['opened_time_bjt']}` 建仓 **{order['entry_price']:.2f} {dir_label}**",
            f"**实时现价**：**{now:.2f}** ｜ **当前浮盈**：`{res['pnl_now']:+.2f} 美金`（最高曾达 `+{res['max_fav']:.2f} 美金`）",
            f"**最新保护止损**：**`{order['current_sl']:.2f}`** ｜ **阶梯目标**：`{order['tp1_price']:.2f}` → `{order['tp2_price']:.2f}` → `{order['tp3_price']:.2f}`",
        ]
        if res["event_msg"]:
            body_lines.append(f"\n**🔔 核心操作指令**：\n{res['event_msg']}")
        else:
            body_lines.append(f"\n**📊 V7.1 量化持仓体检**：\n{res['health']}")
    else:
        score = res["score"]
        smc5 = res["smc5"]
        if res["breakout_alert"]:
            header_color = "red" if res["bias"] == "SHORT" else "green"
            title = f"🔔 黄金(XAUUSD) SMC关键结构真突破 | 现价 {now:.2f}"
        elif score >= 80:
            header_color = "green" if res["bias"] == "LONG" else "wathet"
            title = f"🟢 黄金(XAUUSD) V7.1 六维高分狙击 ({score}分) | 现价 {now:.2f}"
        else:
            header_color = "grey"
            title = f"📡 黄金(XAUUSD) V7.1 空仓量化诊断 ({score}分) | 现价 {now:.2f}"

        ev_txt = f"{smc5['last_event']['type']}@{smc5['last_event']['level']}" if smc5["last_event"] else "区间蓄势"
        sqz_txt = "🔴挤压蓄势中" if c5["sqz_on"] else ("🔥挤压刚释放!" if c5["sqz_fired"] else f"动量{c5['sqz_mom']:+.2f}")
        factors_md = "六维全绿灯共振达标！" if not res["factors"] else "\n".join(f"• {d}" for d in res["factors"])

        body_lines = [
            f"<at id=\"all\"></at> **扫描时间**：`{now_bjt}` ｜ `{res['kz_name']}`",
            f"**实时现价**：**{now:.2f}** ｜ 日内区间：`{res['day_low']:.2f} – {res['day_high']:.2f}` ｜ 日内VWAP：`{c5['vwap']}` (`{c5['vwap_z']:+.1f}σ`)",
            f"**零延迟趋势**：5m SuperTrend `{'🟢多' if c5['st_dir']==1 else '🔴空'}({c5['st_val']})` ｜ 15m `{'🟢多' if c15['st_dir']==1 else '🔴空'}({c15['st_val']})` ｜ HMA9/21 `{c5['hma9']}/{c5['hma21']}`",
            f"**SMC & 波动率**：结构 `{ev_txt}` ｜ 波段 `{smc5['last_swing_low']}–{smc5['last_swing_high']}` ｜ CHOP `{c5['chop']}` ｜ ADX `{c5['adx']}` ｜ `{sqz_txt}`",
            f"**V7.1 共振评分**：**{score} / 100 分**",
        ]
        if res["breakout_alert"]:
            body_lines.append(f"**位移突破**：**{res['breakout_alert']}**")
        body_lines.append(f"\n**🔬 六维因子核查**：\n{factors_md}")

        if (score >= 80 or res["breakout_alert"]) and res["plan"]:
            show_reset_btn = True
            p = res["plan"]
            body_lines.append(
                f"\n**🎯 V7.1 唯一执行计划（已自动开启 SuperTrend+SMC 动态止盈追踪）**：\n"
                f"• **顺势方向**：**{p['dir_cn']}**\n"
                f"• **进场参考**：`{p['entry']}`（只设初始止损，勿挂死TP1全平限价单）\n"
                f"• **机构防守止损**：`{p['sl']}`\n"
                f"• **阶梯目标**：TP1 `{p['tp1']}` ➡️ TP2 `{p['tp2']}` ➡️ TP3 `{p['tp3']}`（`{p['rr']}`）"
            )
        else:
            body_lines.append("\n**🛑 空仓指令**：当前六维共振未满80分且无SMC位移真突破，过滤噪音继续空仓等待。")

    elements = [{"tag": "markdown", "content": "\n".join(body_lines)}]
    if show_reset_btn:
        elements.extend([
            {"tag": "hr"},
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "🔄 没做这单 / 已平仓（点此跳转重置）"},
                        "type": "default",
                        "url": reset_url,
                    }
                ],
            },
        ])

    card_payload = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"template": header_color, "title": {"tag": "plain_text", "content": title}},
            "elements": elements,
        },
    }

    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(card_payload).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        resp_data = json.loads(resp.read().decode("utf-8"))
    if resp_data.get("code") != 0:
        raise RuntimeError(f"Feishu API error: {resp_data}")
    return resp_data


def build_manual_order(spec: str, data: dict) -> dict:
    parts = [p.strip().upper() for p in spec.split(",") if p.strip()]
    if len(parts) < 2 or parts[0] not in ("LONG", "SHORT"):
        raise ValueError("manual-entry 格式错误，示例: LONG,3608.42,3603.42,3614.42,3620.42,3626.42 或 LONG,3608.42")
    direction = parts[0]
    entry = round(float(parts[1]), 2)
    m5 = data["m5"]
    c5 = m5[-1]

    if len(parts) >= 6:
        sl, tp1, tp2, tp3 = round(float(parts[2]), 2), round(float(parts[3]), 2), round(float(parts[4]), 2), round(float(parts[5]), 2)
    else:
        if direction == "LONG":
            raw_sl = min(min(b["low"] for b in m5[-4:]) - 1.0, c5["st_val"] - 0.6 if c5["st_dir"] == 1 else entry - 5.0)
            sl = avoid_round_number_trap(min(raw_sl, entry - 3.5), "LONG")
            rt = max(3.5, round(entry - sl, 2))
            tp1, tp2, tp3 = round(entry + rt * 1.2, 2), round(entry + rt * 2.3, 2), round(entry + rt * 3.5, 2)
        else:
            raw_sl = max(max(b["high"] for b in m5[-4:]) + 1.0, c5["st_val"] + 0.6 if c5["st_dir"] == -1 else entry + 5.0)
            sl = avoid_round_number_trap(max(raw_sl, entry + 3.5), "SHORT")
            rt = max(3.5, round(sl - entry, 2))
            tp1, tp2, tp3 = round(entry - rt * 1.2, 2), round(entry - rt * 2.3, 2), round(entry - rt * 3.5, 2)

    risk = max(2.0, round(abs(entry - sl), 2))
    return {
        "direction": direction,
        "stage": 0,
        "entry_price": entry,
        "initial_sl": sl,
        "current_sl": sl,
        "tp1_price": tp1,
        "tp2_price": tp2,
        "tp3_price": tp3,
        "risk": risk,
        "opened_ts": time.time(),
        "opened_time_bjt": datetime.now(BJT).strftime("%Y-%m-%d %H:%M"),
        "entry_bar_time": m5[-2]["time"],
        "last_checked_bar_time": m5[-2]["time"],
        "be_moved": False,
        "max_favorable": 0.0,
    }


def main():
    parser = argparse.ArgumentParser(description="XAUUSD 15m V7.1 Institutional SMC & Volatility Cloud Sniper")
    parser.add_argument("--webhook", default=os.environ.get("FEISHU_WEBHOOK", ""), help="Feishu Bot Webhook URL")
    parser.add_argument("--force-test", action="store_true", help="Send Feishu status card immediately")
    parser.add_argument("--reset-order", action="store_true", help="Manually clear active order tracking state")
    parser.add_argument("--manual-entry", default="", help="Register manual trade")
    parser.add_argument("--state-file", default=".xauusd_last_alert.json", help="Persistent order lifecycle state file")
    args = parser.parse_args()

    now_bjt = datetime.now(BJT)
    hour = now_bjt.hour
    weekday = now_bjt.weekday()
    is_weekend_closed = (weekday == 6) or (weekday == 5 and hour >= 1)
    in_active_window = (not is_weekend_closed) and ((hour >= 9) or (hour == 0 and now_bjt.minute <= 5))

    if not in_active_window and not args.force_test and not args.manual_entry:
        print(f"[{now_bjt.strftime('%H:%M:%S')} BJT] 非推送时段(仅周一至周五 09:00-24:00 运行)，静默退出。")
        return

    state = load_state(args.state_file)
    if args.reset_order:
        state["active_order"] = None

    data = fetch_all_timeframes()

    if args.manual_entry.strip():
        state["active_order"] = build_manual_order(args.manual_entry.strip(), data)
        save_state(args.state_file, state)
        print("已成功手动建档在场订单:", state["active_order"])

    if state.get("active_order"):
        res = track_active_order(state["active_order"], data)
        print(
            f"[{now_bjt.strftime('%Y-%m-%d %H:%M:%S')} BJT] [V7.1持仓追踪 stage={res['order'].get('stage',0)}] "
            f"现价:{res['now']:.2f} | 浮盈:{res['pnl_now']:+.2f} | 事件:{res['event_type']} | 结单:{res['order_closed']}"
        )
        if res["order_closed"]:
            state["last_closed"] = {"ts": time.time(), "order": res["order"], "reason": res["event_type"]}
            state["active_order"] = None
        else:
            state["active_order"] = res["order"]
        save_state(args.state_file, state)

        if args.force_test or res["should_notify"]:
            if not args.webhook:
                print("错误: 未配置 FEISHU_WEBHOOK", file=sys.stderr)
                sys.exit(1)
            resp = send_feishu_card(args.webhook, res)
            print("飞书V7.1持仓推送成功:", resp)
        else:
            print("在场订单健康持有中，未触发新阶段节点，保持静默不打扰。")
        return

    res = evaluate_new_entry(data)
    print(
        f"[{now_bjt.strftime('%Y-%m-%d %H:%M:%S')} BJT] [V7.1空仓寻猎] 现价:{res['now']:.2f} | "
        f"倾向:{res['bias']} | 六维评分:{res['score']} | 破位:{res['breakout_alert']}"
    )

    if res["should_notify"] and res.get("new_order"):
        state["active_order"] = res["new_order"]
        save_state(args.state_file, state)

    if args.force_test or res["should_notify"]:
        if not args.webhook:
            print("错误: 未配置 FEISHU_WEBHOOK", file=sys.stderr)
            sys.exit(1)
        resp = send_feishu_card(args.webhook, res)
        print("飞书V7.1新信号推送成功:", resp)
    else:
        print("当前空仓且无高分/破位信号，保持静默不打扰。")


if __name__ == "__main__":
    main()
