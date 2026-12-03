#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
XAUUSD (伦敦金) V8.0 极简顺势引擎 (15m定势 + 5m回踩/突破双扳机 + ATR动态移动止盈)
- 运行时段：北京时间周一至周五 09:00 - 24:00（其余时段静默）
- 核心原则：彻底清除互相打架的扣分堆砌；15m+5m 唯一决策，1H 仅作参考不拦单
  1) 15m 趋势锁：多头需 现价 > 15m EMA20 且 15m HMA9 > HMA21 且 HMA9 斜率向上（空头对称）
  2) 5m 双扳机：A) 回踩 5m EMA20 企稳收阳站上 HMA9；或 B) 突破近10根5m高/低点且 ADX >= 20
  3) 动态风控：初始止损 2.0 * 5m ATR（不写死9美金上限）；1m逐根时序回放先判止损；
     到达 TP1 (1.5R) 后自动锁利 0.5R 并启用 1.8 * ATR 动态移动止损一路奔跑吃大波段！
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
def fetch_em_klines(klt: int, lmt: int = 240) -> list:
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
            bars = []
            for row in data["data"]["klines"]:
                p = row.split(",")
                bars.append({"time": p[0], "open": float(p[1]), "close": float(p[2]), "high": float(p[3]), "low": float(p[4])})
            if len(bars) >= 35:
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
    q = res["indicators"]["quote"][0]
    raw = []
    for t, o, h, l, c in zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"]):
        if None in (o, h, l, c):
            continue
        dt_str = datetime.fromtimestamp(t, tz=BJT).strftime("%Y-%m-%d %H:%M")
        raw.append({"time": dt_str, "open": float(o), "high": float(h), "low": float(l), "close": float(c)})
    basis = (spot_mid - raw[-1]["close"]) if (spot_mid and raw) else 0.0
    for b in raw:
        b["open"] = round(b["open"] + basis, 2)
        b["high"] = round(b["high"] + basis, 2)
        b["low"] = round(b["low"] + basis, 2)
        b["close"] = round(b["close"] + basis, 2)
    return raw


def fetch_all_timeframes() -> dict:
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            f_60 = ex.submit(fetch_em_klines, 60, 120)
            f_15 = ex.submit(fetch_em_klines, 15, 220)
            f_5 = ex.submit(fetch_em_klines, 5, 240)
            f_1 = ex.submit(fetch_em_klines, 1, 90)
            return {
                "source": "Spot XAUUSD (直连源)",
                "h1": calc_indicators(f_60.result()),
                "m15": calc_indicators(f_15.result()),
                "m5": calc_indicators(f_5.result()),
                "m1": f_1.result(),
            }
    except Exception:
        spot_mid = None
        try:
            spot_mid = fetch_swissquote_spot_mid()
        except Exception:
            pass
        m5_bars = calc_indicators(fetch_yahoo_calibrated_klines("5m", "5d", spot_mid))
        try:
            m1_bars = fetch_yahoo_calibrated_klines("1m", "1d", spot_mid)
        except Exception:
            m1_bars = m5_bars[-20:]
        return {
            "source": "Spot XAUUSD (国际源)",
            "h1": calc_indicators(fetch_yahoo_calibrated_klines("60m", "1mo", spot_mid)),
            "m15": calc_indicators(fetch_yahoo_calibrated_klines("15m", "10d", spot_mid)),
            "m5": m5_bars,
            "m1": m1_bars,
        }


# ==================== 精简核心指标 (EMA20 / EMA60 / HMA9 / HMA21 / ATR14 / ADX14) ====================
def calc_ema(vals: list, period: int) -> list:
    a = 2.0 / (period + 1.0)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(a * v + (1.0 - a) * out[-1])
    return out


def calc_rma(vals: list, period: int) -> list:
    a = 1.0 / period
    out = [vals[0]]
    for v in vals[1:]:
        out.append(a * v + (1.0 - a) * out[-1])
    return out


def calc_wma(vals: list, period: int) -> list:
    out = []
    denom = period * (period + 1) / 2.0
    for i in range(len(vals)):
        if i + 1 < period:
            w = i + 1
            out.append(sum(vals[j] * (j + 1) for j in range(w)) / (w * (w + 1) / 2.0))
        else:
            win = vals[i - period + 1:i + 1]
            out.append(sum(win[j] * (j + 1) for j in range(period)) / denom)
    return out


def calc_hma(vals: list, period: int) -> list:
    half = max(2, int(period / 2))
    sq = max(2, int(round(math.sqrt(period))))
    diff = [2.0 * a - b for a, b in zip(calc_wma(vals, half), calc_wma(vals, period))]
    return calc_wma(diff, sq)


def calc_indicators(bars: list) -> list:
    n = len(bars)
    closes = [b["close"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]

    hma9 = calc_hma(closes, 9)
    hma21 = calc_hma(closes, 21)
    ema20 = calc_ema(closes, 20)
    ema60 = calc_ema(closes, 60)

    trs = [highs[0] - lows[0]]
    for i in range(1, n):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    atr14 = calc_rma(trs, 14)

    up_m = [0.0] + [highs[i] - highs[i - 1] for i in range(1, n)]
    dn_m = [0.0] + [lows[i - 1] - lows[i] for i in range(1, n)]
    pdm = [up_m[i] if (up_m[i] > dn_m[i] and up_m[i] > 0) else 0.0 for i in range(n)]
    mdm = [dn_m[i] if (dn_m[i] > up_m[i] and dn_m[i] > 0) else 0.0 for i in range(n)]
    sp, sm = calc_rma(pdm, 14), calc_rma(mdm, 14)
    pdi = [(100.0 * sp[i] / atr14[i]) if atr14[i] > 0 else 0.0 for i in range(n)]
    mdi = [(100.0 * sm[i] / atr14[i]) if atr14[i] > 0 else 0.0 for i in range(n)]
    dx = [(100.0 * abs(pdi[i] - mdi[i]) / (pdi[i] + mdi[i])) if (pdi[i] + mdi[i]) > 0 else 0.0 for i in range(n)]
    adx14 = calc_rma(dx, 14)

    for i, b in enumerate(bars):
        b["hma9"] = round(hma9[i], 2)
        b["hma21"] = round(hma21[i], 2)
        b["ema20"] = round(ema20[i], 2)
        b["ema60"] = round(ema60[i], 2)
        b["atr14"] = round(atr14[i], 2)
        b["adx"] = round(adx14[i], 1)
    return bars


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


# ==================== 1. 空仓寻猎：V8.0 极简 15m+5m 顺势双扳机 ====================
def evaluate_new_entry(data: dict) -> dict:
    m1, m5, m15, h1 = data["m1"], data["m5"], data["m15"], data["h1"]
    now = m1[-1]["close"]
    cur_m1_time = m1[-1]["time"]
    c5, c5_cl = m5[-1], m5[-2]
    c15, c15_p = m15[-1], m15[-2]
    c60 = h1[-1]
    atr = c5["atr14"]

    # 1H 仅作卡片参考显示，绝不拦单
    h1_ref = "多头参考" if c60["ema20"] >= c60["ema60"] else "空头参考"

    # 15m 清晰方向锁（彻底防下跌中做多 / 上涨中做空）
    m15_bull = (now > c15["ema20"]) and (c15["hma9"] > c15["hma21"]) and (c15["hma9"] > c15_p["hma9"])
    m15_bear = (now < c15["ema20"]) and (c15["hma9"] < c15["hma21"]) and (c15["hma9"] < c15_p["hma9"])

    prev10_h = max(b["high"] for b in m5[-12:-2])
    prev10_l = min(b["low"] for b in m5[-12:-2])
    low3 = min(b["low"] for b in m5[-3:])
    high3 = max(b["high"] for b in m5[-3:])

    signal_dir = None
    trigger_reason = ""

    if m15_bull:
        pb_long = (c5_cl["close"] > c5_cl["open"]) and (now > c5["hma9"]) and (low3 <= c5["ema20"] + 0.5 * atr)
        brk_long = (c5_cl["close"] > prev10_h) and (c5["adx"] >= 20.0)
        if pb_long:
            signal_dir = "LONG"
            trigger_reason = f"15m多头上升 + 5m回踩EMA20({c5['ema20']})企稳收阳站上HMA9({c5['hma9']})"
        elif brk_long:
            signal_dir = "LONG"
            trigger_reason = f"15m多头上升 + 5m放量突破近10根前高({prev10_h:.2f})且ADX={c5['adx']}"
    elif m15_bear:
        pb_short = (c5_cl["close"] < c5_cl["open"]) and (now < c5["hma9"]) and (high3 >= c5["ema20"] - 0.5 * atr)
        brk_short = (c5_cl["close"] < prev10_l) and (c5["adx"] >= 20.0)
        if pb_short:
            signal_dir = "SHORT"
            trigger_reason = f"15m空头下行 + 5m反抽EMA20({c5['ema20']})受阻收阴跌破HMA9({c5['hma9']})"
        elif brk_short:
            signal_dir = "SHORT"
            trigger_reason = f"15m空头下行 + 5m放量跌破近10根前低({prev10_l:.2f})且ADX={c5['adx']}"

    new_order = None
    if signal_dir:
        risk = max(3.5, round(2.0 * atr, 2))
        if signal_dir == "LONG":
            sl = round(now - risk, 2)
            tp1 = round(now + 1.5 * risk, 2)
            tp2 = round(now + 2.8 * risk, 2)
            tp3 = round(now + 4.2 * risk, 2)
        else:
            sl = round(now + risk, 2)
            tp1 = round(now - 1.5 * risk, 2)
            tp2 = round(now - 2.8 * risk, 2)
            tp3 = round(now - 4.2 * risk, 2)

        new_order = {
            "direction": signal_dir,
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
            "max_favorable": 0.0,
        }

    return {
        "mode": "IDLE_SCAN",
        "now": now,
        "signal_dir": signal_dir,
        "trigger_reason": trigger_reason,
        "should_notify": signal_dir is not None,
        "new_order": new_order,
        "m15_state": "🟢 15m上升多头" if m15_bull else ("🔴 15m下行空头" if m15_bear else "🟡 15m横盘/拐头观望"),
        "h1_ref": h1_ref,
        "c5": c5,
        "c15": c15,
    }


# ==================== 2. 在场订单追踪：1m逐根时序 + ATR动态移动止盈 ====================
def track_active_order(order: dict, data: dict) -> dict:
    m1, m5, m15 = data["m1"], data["m5"], data["m15"]
    now = m1[-1]["close"]
    c5, c15 = m5[-1], m15[-1]
    atr = c5["atr14"]

    last_t = order.get("last_checked_bar_time", order.get("entry_bar_time", ""))
    since_bars = [b for b in m1 if b["time"] >= last_t] or [m1[-1]]
    order["last_checked_bar_time"] = m1[-1]["time"]

    sl_guard_t = order.get("sl_updated_bar_time", "")
    direction = order["direction"]
    stage = order.get("stage", 0)
    entry = order["entry_price"]
    cur_sl = order["current_sl"]
    tp1, tp2, tp3 = order["tp1_price"], order["tp2_price"], order["tp3_price"]
    risk = order["risk"]

    sl_hit_bar = None
    tp_hit = 0
    r_high, r_low = since_bars[0]["high"], since_bars[0]["low"]
    for b in since_bars:
        r_high = max(r_high, b["high"])
        r_low = min(r_low, b["low"])
        can_sl = (not sl_guard_t) or (b["time"] > sl_guard_t)
        if direction == "LONG":
            if can_sl and b["low"] <= cur_sl:
                sl_hit_bar = b
                break
            if b["high"] >= tp3:
                tp_hit = max(tp_hit, 3)
            elif stage <= 1 and b["high"] >= tp2:
                tp_hit = max(tp_hit, 2)
            elif stage == 0 and b["high"] >= tp1:
                tp_hit = max(tp_hit, 1)
        else:
            if can_sl and b["high"] >= cur_sl:
                sl_hit_bar = b
                break
            if b["low"] <= tp3:
                tp_hit = max(tp_hit, 3)
            elif stage <= 1 and b["low"] <= tp2:
                tp_hit = max(tp_hit, 2)
            elif stage == 0 and b["low"] <= tp1:
                tp_hit = max(tp_hit, 1)

    pnl_now = round((now - entry) if direction == "LONG" else (entry - now), 2)
    fav = (r_high - entry) if direction == "LONG" else (entry - r_low)
    max_fav = round(max(order.get("max_favorable", 0.0), fav), 2)
    order["max_favorable"] = max_fav

    event_type, event_msg = None, ""
    order_closed = False

    if direction == "LONG":
        if sl_hit_bar is not None or now <= cur_sl:
            order_closed = True
            ht = sl_hit_bar["time"][-5:] if sl_hit_bar else datetime.now(BJT).strftime("%H:%M")
            locked = round(cur_sl - entry, 2)
            event_type = "TRAILING_STOP_WIN" if stage >= 1 else "SL_CLOSE"
            event_msg = (
                f"🛡️ **动态移动止盈在 `{ht}` 触发 (`{cur_sl:.2f}`)**，锁定 **`{locked:+.2f}` 美金** 利润安全收官！"
                if stage >= 1
                else f"🛑 **初始止损在 `{ht}` 触发 (`{cur_sl:.2f}`)**，本单结束离场，恢复空仓等待下一轮机会。"
            )
        elif tp_hit >= 3:
            order_closed = True
            event_type = "TP3_FINAL_WIN"
            event_msg = f"👑 **终极目标 TP3 (`{tp3:.2f}`) 达成！单笔狂揽 `+{tp3-entry:.1f}` 美金 (`4.2R`)！** 建议全部止盈落袋（若留底仓可紧贴 `5m HMA9 {c5['hma9']}` 跟踪）。"
        elif stage <= 1 and tp_hit >= 2:
            order["stage"] = 2
            new_sl = round(max(order["current_sl"], tp1, now - 1.8 * atr), 2)
            order["current_sl"] = new_sl
            order["sl_updated_bar_time"] = m1[-1]["time"]
            event_type = "TP2_TRAIL"
            event_msg = f"🔥 **到达 TP2 (`{tp2:.2f}`)！** 趋势依然强劲，请把移动止损推高至 **`{new_sl:.2f}`**（已稳锁 `+{new_sl-entry:.1f}` 美金大肉），继续格局冲刺 TP3 (`{tp3:.2f}`)！"
        elif stage == 0 and tp_hit >= 1:
            order["stage"] = 1
            new_sl = round(max(order["current_sl"], entry + 0.5 * risk, now - 1.8 * atr), 2)
            order["current_sl"] = new_sl
            order["sl_updated_bar_time"] = m1[-1]["time"]
            event_type = "TP1_TRAIL"
            event_msg = f"🚀 **到达 TP1 (`{tp1:.2f}`)！** 别急着下车，立即将移动止损上移至 **`{new_sl:.2f}`**（保底稳赚 `+{new_sl-entry:.1f}` 美金），启用 `1.8×ATR` 追踪奔跑看 TP2 (`{tp2:.2f}`)！"
        elif stage >= 1:
            trail = round(now - 1.8 * atr, 2)
            if trail >= order["current_sl"] + 2.5:
                order["current_sl"] = trail
                order["sl_updated_bar_time"] = m1[-1]["time"]
                event_type = "TRAIL_SL_UP"
                event_msg = f"📈 **ATR 移动止盈上调**：请将保护止损进一步上移至 **`{trail:.2f}`**（已锁死 `+{trail-entry:.1f}` 美金利润），让利润继续奔跑！"
    else:
        if sl_hit_bar is not None or now >= cur_sl:
            order_closed = True
            ht = sl_hit_bar["time"][-5:] if sl_hit_bar else datetime.now(BJT).strftime("%H:%M")
            locked = round(entry - cur_sl, 2)
            event_type = "TRAILING_STOP_WIN" if stage >= 1 else "SL_CLOSE"
            event_msg = (
                f"🛡️ **动态移动止盈在 `{ht}` 触发 (`{cur_sl:.2f}`)**，锁定 **`{locked:+.2f}` 美金** 利润安全收官！"
                if stage >= 1
                else f"🛑 **初始止损在 `{ht}` 触发 (`{cur_sl:.2f}`)**，本单结束离场，恢复空仓。"
            )
        elif tp_hit >= 3:
            order_closed = True
            event_type = "TP3_FINAL_WIN"
            event_msg = f"👑 **终极目标 TP3 (`{tp3:.2f}`) 达成！单笔狂揽 `+{entry-tp3:.1f}` 美金 (`4.2R`)！** 建议全部止盈落袋！"
        elif stage <= 1 and tp_hit >= 2:
            order["stage"] = 2
            new_sl = round(min(order["current_sl"], tp1, now + 1.8 * atr), 2)
            order["current_sl"] = new_sl
            order["sl_updated_bar_time"] = m1[-1]["time"]
            event_type = "TP2_TRAIL"
            event_msg = f"🔥 **到达 TP2 (`{tp2:.2f}`)！** 请把移动止损下压至 **`{new_sl:.2f}`**（已稳锁 `+{entry-new_sl:.1f}` 美金大肉），继续冲刺 TP3 (`{tp3:.2f}`)！"
        elif stage == 0 and tp_hit >= 1:
            order["stage"] = 1
            new_sl = round(min(order["current_sl"], entry - 0.5 * risk, now + 1.8 * atr), 2)
            order["current_sl"] = new_sl
            order["sl_updated_bar_time"] = m1[-1]["time"]
            event_type = "TP1_TRAIL"
            event_msg = f"🚀 **到达 TP1 (`{tp1:.2f}`)！** 别急着下车，立即将移动止损下压至 **`{new_sl:.2f}`**（保底稳赚 `+{entry-new_sl:.1f}` 美金），启用 `1.8×ATR` 追踪奔跑看 TP2 (`{tp2:.2f}`)！"
        elif stage >= 1:
            trail = round(now + 1.8 * atr, 2)
            if trail <= order["current_sl"] - 2.5:
                order["current_sl"] = trail
                order["sl_updated_bar_time"] = m1[-1]["time"]
                event_type = "TRAIL_SL_UP"
                event_msg = f"📉 **ATR 移动止盈下调**：请将保护止损进一步下压至 **`{trail:.2f}`**（已锁死 `+{entry-trail:.1f}` 美金利润），继续奔跑！"

    return {
        "mode": "TRACKING",
        "now": now,
        "pnl_now": pnl_now,
        "max_fav": max_fav,
        "order": order,
        "order_closed": order_closed,
        "event_type": event_type,
        "event_msg": event_msg,
        "should_notify": event_type is not None,
        "c5": c5,
        "c15": c15,
    }


# ==================== 3. 飞书卡片推送 (V8.0) ====================
def send_feishu_card(webhook_url: str, res: dict):
    now_bjt = datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S")
    now = res["now"]
    c5, c15 = res["c5"], res["c15"]
    repo = os.environ.get("GITHUB_REPOSITORY", "sunnyluck-801/xauusd-sniper")
    reset_url = f"https://github.com/{repo}/actions/workflows/xauusd_monitor.yml"
    show_btn = False

    if res["mode"] == "TRACKING":
        o = res["order"]
        dl = "多单" if o["direction"] == "LONG" else "空单"
        ev = res["event_type"]
        show_btn = not res["order_closed"]
        color = "purple" if ev in ("TP1_TRAIL", "TP2_TRAIL") else ("green" if ev == "TP3_FINAL_WIN" else ("wathet" if ev in ("TRAIL_SL_UP", "TRAILING_STOP_WIN") else ("red" if ev == "SL_CLOSE" else "turquoise")))
        title = f"🔔 黄金(XAUUSD) V8.0 在场{dl}追踪 | 现价 {now:.2f}"
        lines = [
            f"<at id=\"all\"></at> **时间**：`{now_bjt}` ｜ **建仓**：`{o['opened_time_bjt']}` **{o['entry_price']:.2f} {dl}**",
            f"**现价**：**{now:.2f}** ｜ **浮盈**：`{res['pnl_now']:+.2f} 美金`（最高 `+{res['max_fav']:.2f}`）",
            f"**当前保护止损**：**`{o['current_sl']:.2f}`** ｜ **目标**：`{o['tp1_price']:.2f}` → `{o['tp2_price']:.2f}` → `{o['tp3_price']:.2f}`",
            f"\n**📌 动作指令**：\n{res['event_msg'] or '🟢 订单正常持有中，按保护止损拿稳。'}",
        ]
    else:
        if res["should_notify"]:
            o = res["new_order"]
            show_btn = True
            color = "green" if o["direction"] == "LONG" else "red"
            title = f"🟢 黄金(XAUUSD) V8.0 顺势{'做多' if o['direction']=='LONG' else '做空'}信号 | 现价 {now:.2f}"
            lines = [
                f"<at id=\"all\"></at> **时间**：`{now_bjt}` ｜ **{res['m15_state']}** ｜ *(1H参考: {res['h1_ref']})*",
                f"**触发扳机**：{res['trigger_reason']}",
                f"**5m ATR(14)**：`{c5['atr14']}` ｜ **EMA20**：`{c5['ema20']}` ｜ **HMA9/21**：`{c5['hma9']}/{c5['hma21']}`",
                f"\n**🎯 V8.0 顺势执行计划（只设初始止损，勿挂死TP1全平）**：\n"
                f"• **方向**：**{'做多 (LONG)' if o['direction']=='LONG' else '做空 (SHORT)'}**\n"
                f"• **进场价**：`{o['entry_price']:.2f}` 附近\n"
                f"• **动态止损 (2×ATR)**：`{o['initial_sl']:.2f}` (风险 `{o['risk']:.1f}` 美金，按风险调仓位)\n"
                f"• **阶梯目标**：TP1 `{o['tp1_price']:.2f}` (`1.5R`起移损奔跑) ➡️ TP2 `{o['tp2_price']:.2f}` ➡️ TP3 `{o['tp3_price']:.2f}`",
            ]
        else:
            color = "grey"
            title = f"📡 黄金(XAUUSD) V8.0 空仓诊断 | 现价 {now:.2f}"
            lines = [
                f"**时间**：`{now_bjt}` ｜ **{res['m15_state']}** ｜ *(1H参考: {res['h1_ref']})*",
                f"**15m HMA9/21/EMA20**：`{c15['hma9']} / {c15['hma21']} / {c15['ema20']}`",
                f"**5m HMA9/21/EMA20/ATR**：`{c5['hma9']} / {c5['hma21']} / {c5['ema20']} / {c5['atr14']}`",
                "\n**🛑 空仓观望**：当前未触发 15m 顺势 + 5m 回踩/突破扳机，静默等待。",
            ]

    elements = [{"tag": "markdown", "content": "\n".join(lines)}]
    if show_btn:
        elements.extend([
            {"tag": "hr"},
            {"tag": "action", "actions": [{"tag": "button", "text": {"tag": "plain_text", "content": "🔄 没做这单 / 已平仓（点此跳转重置）"}, "type": "default", "url": reset_url}]},
        ])

    payload = {"msg_type": "interactive", "card": {"config": {"wide_screen_mode": True}, "header": {"template": color, "title": {"tag": "plain_text", "content": title}}, "elements": elements}}
    req = urllib.request.Request(webhook_url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
    with urllib.request.urlopen(req, timeout=8) as resp:
        rd = json.loads(resp.read().decode("utf-8"))
    if rd.get("code") != 0:
        raise RuntimeError(f"Feishu error: {rd}")
    return rd


def build_manual_order(spec: str, data: dict) -> dict:
    parts = [p.strip().upper() for p in spec.split(",") if p.strip()]
    d = parts[0]
    entry = round(float(parts[1]), 2)
    m1, m5 = data["m1"], data["m5"]
    atr = m5[-1]["atr14"]
    if len(parts) >= 6:
        sl, tp1, tp2, tp3 = map(lambda x: round(float(x), 2), parts[2:6])
    else:
        r = max(3.5, round(2.0 * atr, 2))
        sl = round(entry - r, 2) if d == "LONG" else round(entry + r, 2)
        tp1 = round(entry + 1.5 * r, 2) if d == "LONG" else round(entry - 1.5 * r, 2)
        tp2 = round(entry + 2.8 * r, 2) if d == "LONG" else round(entry - 2.8 * r, 2)
        tp3 = round(entry + 4.2 * r, 2) if d == "LONG" else round(entry - 4.2 * r, 2)
    return {
        "direction": d, "stage": 0, "entry_price": entry, "initial_sl": sl, "current_sl": sl,
        "tp1_price": tp1, "tp2_price": tp2, "tp3_price": tp3, "risk": max(2.0, round(abs(entry - sl), 2)),
        "opened_ts": time.time(), "opened_time_bjt": datetime.now(BJT).strftime("%Y-%m-%d %H:%M"),
        "entry_bar_time": m1[-1]["time"], "last_checked_bar_time": m1[-1]["time"], "sl_updated_bar_time": m1[-1]["time"], "max_favorable": 0.0,
    }


def main():
    parser = argparse.ArgumentParser(description="XAUUSD V8.0 Pure Trend-Following Cloud Engine")
    parser.add_argument("--webhook", default=os.environ.get("FEISHU_WEBHOOK", ""))
    parser.add_argument("--force-test", action="store_true")
    parser.add_argument("--reset-order", action="store_true")
    parser.add_argument("--manual-entry", default="")
    parser.add_argument("--state-file", default=".xauusd_last_alert.json")
    args = parser.parse_args()

    now_bjt = datetime.now(BJT)
    hr, wd = now_bjt.hour, now_bjt.weekday()
    in_window = (wd != 6) and not (wd == 5 and hr >= 1) and ((hr >= 9) or (hr == 0 and now_bjt.minute <= 5))
    if not in_window and not args.force_test and not args.manual_entry:
        print(f"[{now_bjt.strftime('%H:%M:%S')} BJT] 非推送时段，静默退出。")
        return

    state = load_state(args.state_file)
    if args.reset_order:
        state["active_order"] = None

    data = fetch_all_timeframes()
    if args.manual_entry.strip():
        state["active_order"] = build_manual_order(args.manual_entry.strip(), data)
        save_state(args.state_file, state)

    if state.get("active_order"):
        res = track_active_order(state["active_order"], data)
        print(f"[{now_bjt.strftime('%H:%M:%S')} BJT] [V8.0持仓 stage={res['order'].get('stage',0)}] 现价:{res['now']:.2f} | 浮盈:{res['pnl_now']:+.2f} | 事件:{res['event_type']}")
        state["active_order"] = None if res["order_closed"] else res["order"]
        save_state(args.state_file, state)
        if args.force_test or res["should_notify"]:
            send_feishu_card(args.webhook, res)
            print("飞书V8.0持仓推送成功")
        return

    res = evaluate_new_entry(data)
    print(f"[{now_bjt.strftime('%H:%M:%S')} BJT] [V8.0空仓] 现价:{res['now']:.2f} | {res['m15_state']} | 信号:{res['signal_dir']}")
    if res["should_notify"] and res.get("new_order"):
        state["active_order"] = res["new_order"]
    save_state(args.state_file, state)

    if args.force_test or res["should_notify"]:
        send_feishu_card(args.webhook, res)
        print("飞书V8.0推送成功")


if __name__ == "__main__":
    main()
