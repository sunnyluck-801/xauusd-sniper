#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
XAUUSD (伦敦金) 15分钟云端智能狙击与持仓全生命周期护航系统 (V4.0 有记忆状态机版)
- 运行时段：北京时间周一至周五 09:00 - 24:00（其余时段完全静默）
- 双状态机架构：
  1) 【IDLE 空仓寻猎态】：平时低分震荡完全静默；仅当【评分 >= 80分 且 5m右侧确认K线收定】或【关键位放量真突破】时响铃开仓，并自动建档进入持仓跟踪态！
  2) 【OPEN 持仓护航态】：订单未完结前，绝不用“空仓新追高扣分”误导持仓！仅在以下 4 个关键动作节点响铃推送：
     ① 浮盈达标（>=4.2美金或0.65R）提醒推保本锁死零风险
     ② 触及 TP1 提醒平半仓落袋
     ③ 触及 TP2 波段目标 / 回撤触及保本损结单
     ④ 触及初始止损 或 5m/15m结构提前反转证伪预警
"""

import argparse
import json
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


def http_get_json(url: str, headers: dict = None, timeout: int = 6) -> dict:
    hdrs = headers or HEADERS
    if os.name != "nt":
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            pass
    curl_bin = "curl.exe" if os.name == "nt" else "curl"
    cmd = [curl_bin, "-s", "--max-time", str(timeout), "-A", hdrs.get("User-Agent", "Mozilla/5.0"), url]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    if res.returncode == 0 and res.stdout.strip():
        return json.loads(res.stdout)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ==================== 数据源 1：东方财富现货伦敦金 (122.XAU) ====================
def fetch_em_klines(klt: int, lmt: int = 250) -> list:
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
    for idx in range(5):
        host = EM_HOSTS[idx % len(EM_HOSTS)]
        try:
            data = http_get_json(f"{host}?{qs}", timeout=5)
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
                })
            if len(bars) >= 30:
                return bars
        except Exception as e:
            last_err = e
            time.sleep(0.25)
    raise RuntimeError(f"EastMoney klt={klt} failed: {last_err}")


# ==================== 数据源 2：海外云端兜底 (Yahoo GC=F + Swissquote 现货校准) ====================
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
    raw_bars = []
    for t, o, h, l, c in zip(ts_list, q["open"], q["high"], q["low"], q["close"]):
        if None in (o, h, l, c):
            continue
        dt_str = datetime.fromtimestamp(t, tz=BJT).strftime("%Y-%m-%d %H:%M" if interval != "1d" else "%Y-%m-%d")
        raw_bars.append({"time": dt_str, "open": float(o), "high": float(h), "low": float(l), "close": float(c)})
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
        with ThreadPoolExecutor(max_workers=4) as ex:
            f_d = ex.submit(fetch_em_klines, 101, 80)
            f_60 = ex.submit(fetch_em_klines, 60, 200)
            f_15 = ex.submit(fetch_em_klines, 15, 250)
            f_5 = ex.submit(fetch_em_klines, 5, 250)
            return {
                "source": "Spot XAUUSD (直连源)",
                "d1": calc_indicators(f_d.result()),
                "h1": calc_indicators(f_60.result()),
                "m15": calc_indicators(f_15.result()),
                "m5": calc_indicators(f_5.result()),
            }
    except Exception:
        spot_mid = None
        try:
            spot_mid = fetch_swissquote_spot_mid()
        except Exception:
            pass
        return {
            "source": "Spot XAUUSD (国际源)",
            "d1": calc_indicators(fetch_yahoo_calibrated_klines("1d", "3mo", spot_mid)),
            "h1": calc_indicators(fetch_yahoo_calibrated_klines("60m", "1mo", spot_mid)),
            "m15": calc_indicators(fetch_yahoo_calibrated_klines("15m", "10d", spot_mid)),
            "m5": calc_indicators(fetch_yahoo_calibrated_klines("5m", "5d", spot_mid)),
        }


# ==================== 指标计算 ====================
def calc_ema_series(values: list, period: int) -> list:
    alpha = 2.0 / (period + 1.0)
    ema = [values[0]]
    for v in values[1:]:
        ema.append(alpha * v + (1.0 - alpha) * ema[-1])
    return ema


def calc_indicators(bars: list) -> list:
    closes = [b["close"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]

    ema5 = calc_ema_series(closes, 5)
    ema10 = calc_ema_series(closes, 10)
    ema20 = calc_ema_series(closes, 20)
    ema60 = calc_ema_series(closes, 60)

    ema12 = calc_ema_series(closes, 12)
    ema26 = calc_ema_series(closes, 26)
    dif = [a - b for a, b in zip(ema12, ema26)]
    dea = calc_ema_series(dif, 9)
    macd_hist = [2.0 * (a - b) for a, b in zip(dif, dea)]

    k_vals, d_vals, j_vals = [], [], []
    k_prev, d_prev = 50.0, 50.0
    for i in range(len(bars)):
        start = max(0, i - 8)
        hhv = max(highs[start:i + 1])
        llv = min(lows[start:i + 1])
        rsv = 50.0 if hhv == llv else (closes[i] - llv) / (hhv - llv) * 100.0
        k_cur = (2.0 / 3.0) * k_prev + (1.0 / 3.0) * rsv
        d_cur = (2.0 / 3.0) * d_prev + (1.0 / 3.0) * k_cur
        j_cur = 3.0 * k_cur - 2.0 * d_cur
        k_vals.append(k_cur)
        d_vals.append(d_cur)
        j_vals.append(j_cur)
        k_prev, d_prev = k_cur, d_cur

    trs = [highs[0] - lows[0]]
    for i in range(1, len(bars)):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    atr14 = [sum(trs[max(0, i - 13):i + 1]) / len(trs[max(0, i - 13):i + 1]) for i in range(len(trs))]

    for i, b in enumerate(bars):
        b["ma5"] = round(ema5[i], 2)
        b["ma10"] = round(ema10[i], 2)
        b["ma20"] = round(ema20[i], 2)
        b["ma60"] = round(ema60[i], 2)
        b["dif"] = round(dif[i], 2)
        b["dea"] = round(dea[i], 2)
        b["macd"] = round(macd_hist[i], 2)
        b["k"] = round(k_vals[i], 1)
        b["d"] = round(d_vals[i], 1)
        b["j"] = round(j_vals[i], 1)
        b["atr14"] = round(atr14[i], 2)
    return bars


def avoid_round_number_trap(sl_price: float, direction: str) -> float:
    nearest_10 = round(sl_price / 10.0) * 10.0
    if direction == "LONG" and -1.3 <= (sl_price - nearest_10) <= 0.3:
        return round(nearest_10 - 1.8, 2)
    if direction == "SHORT" and -0.3 <= (sl_price - nearest_10) <= 1.3:
        return round(nearest_10 + 1.8, 2)
    return round(sl_price, 2)


# ==================== 状态读取与持久化 ====================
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


# ==================== 核心模块 1：在场订单生命周期护航评估 ====================
def track_active_order(order: dict, data: dict) -> dict:
    """
    当已有未结订单在场时，绝不用新开仓追高分吓唬用户！
    精确扫描开仓时间之后所有 5m K线的极值，判断：推保本 / TP1减半仓 / TP2止盈 / 止损或结构破位
    """
    m5, m15 = data["m5"], data["m15"]
    now = m5[-1]["close"]
    c5_cur, c5_closed = m5[-1], m5[-2]
    c15_cur = m15[-1]

    entry_bar_time = order.get("entry_bar_time", "")
    since_bars = [b for b in m5 if b["time"] > entry_bar_time]
    if not since_bars:
        since_bars = [m5[-1]]

    recent_high = max(b["high"] for b in since_bars)
    recent_low = min(b["low"] for b in since_bars)

    direction = order["direction"]
    entry = order["entry_price"]
    cur_sl = order["current_sl"]
    init_sl = order["initial_sl"]
    tp1 = order["tp1_price"]
    tp2 = order["tp2_price"]
    tp3 = order["tp3_price"]
    risk = order["risk"]

    pnl_now = round((now - entry) if direction == "LONG" else (entry - now), 2)
    max_fav = round(max(order.get("max_favorable", 0.0), (recent_high - entry) if direction == "LONG" else (entry - recent_low)), 2)
    order["max_favorable"] = max_fav

    event_type = None   # None = 正常持有静默, "BE_MOVE", "TP1_HIT", "TP2_CLOSE", "BE_STOP_CLOSE", "SL_CLOSE", "STRUCT_EXIT"
    event_msg = ""
    order_closed = False

    # 超时保护：短线单持仓超过 6 小时仍未完结则自动释放跟踪锁
    age_hours = (time.time() - order.get("opened_ts", time.time())) / 3600.0

    if direction == "LONG":
        # 1) 先检查止损 / 保本损触发
        if recent_low <= cur_sl:
            order_closed = True
            if order.get("tp1_hit") or order.get("be_moved"):
                event_type = "BE_STOP_CLOSE"
                event_msg = f"🛡️ **多单余仓触及保本防守位 `{cur_sl:.2f}` 平稳落袋**（前期最高浮盈 `+{max_fav:.1f}` 美金），本单零亏损/锁利收官，系统恢复空仓寻猎！"
            else:
                event_type = "SL_CLOSE"
                event_msg = f"🛑 **多单触及防守止损位 `{cur_sl:.2f}`**，本单结束离场，严禁扛单，系统恢复空仓观察等待下一轮右侧机会。"
        # 2) 检查 TP2 波段大目标达成
        elif recent_high >= tp2:
            order_closed = True
            event_type = "TP2_CLOSE"
            event_msg = f"🏆 **大捷！多单已强势触及 TP2 目标位 `{tp2:.2f}`**（自 `{entry:.2f}` 斩获 `+{tp2-entry:.1f}` 美金 / `{((tp2-entry)/risk):.1f}R`）！建议主力仓位止盈收官（仅留极小底仓移损 `{tp1:.2f}` 看 `{tp3:.2f}`），系统解锁进入下一轮寻猎！"
        # 3) 检查首次达成 TP1（平半仓 + 推保本）
        elif (not order.get("tp1_hit")) and recent_high >= tp1:
            order["tp1_hit"] = True
            order["be_moved"] = True
            order["current_sl"] = round(entry + 0.3, 2)
            event_type = "TP1_HIT"
            event_msg = f"💰 **多单已精准触及 TP1 目标 `{tp1:.2f}`**（浮盈 `+{tp1-entry:.1f}` 美金）！请立即**平仓 50% 锁定利润**，并将剩余半仓止损推至成本价 **`{order['current_sl']:.2f}`**，零风险博弈 TP2 (`{tp2:.2f}`)！"
        # 4) 检查结构是否提前彻底反杀破位（5m收盘实体跌破 15m MA20 且 5m短期均线死叉）
        elif c5_closed["close"] < c15_cur["ma20"] - 0.8 and c5_cur["ma5"] < c5_cur["ma10"] < c5_cur["ma20"]:
            order_closed = True
            event_type = "STRUCT_EXIT"
            event_msg = f"⚠️ **持仓预警：5m 收盘实体跌破 15m MA20 (`{c15_cur['ma20']:.2f}`) 且短均线死叉转空**，多头结构提前转弱，建议现价 `{now:.2f}` 附近主动离场规避止损，恢复空仓观望！"
        # 5) 检查首次浮盈达标（3.8~5.0美金 或 0.55R）触发提前推保本
        elif (not order.get("be_moved")) and max_fav >= min(5.0, max(3.8, round(0.55 * risk, 2))) and now > entry + 1.5:
            order["be_moved"] = True
            order["current_sl"] = round(entry + 0.2, 2)
            event_type = "BE_MOVE"
            event_msg = f"🛡️ **推保本响铃：多单最高已冲至 `{recent_high:.2f}`（最大浮盈 `+{max_fav:.1f}` 美金）**！请立即把止损上移至成本位 **`{order['current_sl']:.2f}`**，确保本单立于不败之地，继续持有看 TP1 (`{tp1:.2f}`)！"

    else:  # SHORT
        if recent_high >= cur_sl:
            order_closed = True
            if order.get("tp1_hit") or order.get("be_moved"):
                event_type = "BE_STOP_CLOSE"
                event_msg = f"🛡️ **空单余仓回抽触及保本防守位 `{cur_sl:.2f}` 平稳落袋**（前期最大浮盈 `+{max_fav:.1f}` 美金），本单收官，恢复空仓寻猎！"
            else:
                event_type = "SL_CLOSE"
                event_msg = f"🛑 **空单触及防守止损位 `{cur_sl:.2f}`**，本单结束离场，恢复空仓等待下一轮结构。"
        elif recent_low <= tp2:
            order_closed = True
            event_type = "TP2_CLOSE"
            event_msg = f"🏆 **大捷！空单已强势触及 TP2 目标位 `{tp2:.2f}`**（自 `{entry:.2f}` 斩获 `+{entry-tp2:.1f}` 美金 / `{((entry-tp2)/risk):.1f}R`）！本单圆满收官，系统解锁进入下一轮寻猎！"
        elif (not order.get("tp1_hit")) and recent_low <= tp1:
            order["tp1_hit"] = True
            order["be_moved"] = True
            order["current_sl"] = round(entry - 0.3, 2)
            event_type = "TP1_HIT"
            event_msg = f"💰 **空单已精准触及 TP1 目标 `{tp1:.2f}`**（浮盈 `+{entry-tp1:.1f}` 美金）！请立即**平仓 50% 落袋**，并将剩余半仓止损下移至成本价 **`{order['current_sl']:.2f}`**，零风险博弈 TP2 (`{tp2:.2f}`)！"
        elif c5_closed["close"] > c15_cur["ma60"] + 0.8 and c5_cur["ma5"] > c5_cur["ma10"] > c5_cur["ma20"]:
            order_closed = True
            event_type = "STRUCT_EXIT"
            event_msg = f"⚠️ **持仓预警：5m 收盘实体收复 15m MA60 (`{c15_cur['ma60']:.2f}`) 且短均线金叉转多**，空头结构提前破坏，建议现价 `{now:.2f}` 主动离场，恢复空仓！"
        elif (not order.get("be_moved")) and max_fav >= min(5.0, max(3.8, round(0.55 * risk, 2))) and now < entry - 1.5:
            order["be_moved"] = True
            order["current_sl"] = round(entry - 0.2, 2)
            event_type = "BE_MOVE"
            event_msg = f"🛡️ **推保本响铃：空单最低已探至 `{recent_low:.2f}`（最大浮盈 `+{max_fav:.1f}` 美金）**！请立即把止损下移至成本位 **`{order['current_sl']:.2f}`**，锁死零风险继续看 TP1 (`{tp1:.2f}`)！"

    if (not order_closed) and age_hours >= 6.0:
        order_closed = True
        event_type = "TIMEOUT_CLOSE"
        event_msg = f"⏰ **持仓超时解锁**：`{entry:.2f}` 订单已横盘运行满 6 小时，当前现价 `{now:.2f}`（浮盈 `{pnl_now:+.1f}` 美金），建议择机手动处理，系统重新开放新信号扫描。"

    # 生成持仓健康度诊断（供手动 --force-test 查岗时清晰展示，绝不显示“新开仓追高扣分”！）
    if direction == "LONG":
        health = "🟢 趋势健康（5m收盘稳守MA20上方，多头结构完好，安心按防守位持有）" if now >= c5_cur["ma20"] else f"🟡 短线小幅回踩中（关注防守位 {order['current_sl']:.2f} 支撑）"
    else:
        health = "🟢 趋势健康（5m压制在MA20下方，空头结构完好，安心按防守位持有）" if now <= c5_cur["ma20"] else f"🟡 短线小幅反抽中（关注防守位 {order['current_sl']:.2f} 压制）"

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
        "health": health,
        "c5": c5_cur,
        "c15": c15_cur,
    }


# ==================== 核心模块 2：空仓寻猎态评估 (V3.0 80分熔断 + 真突破) ====================
def evaluate_new_entry(data: dict) -> dict:
    d1, h1, m15, m5 = data["d1"], data["h1"], data["m15"], data["m5"]
    today = d1[-1]
    now = m5[-1]["close"]
    day_high, day_low = today["high"], today["low"]
    day_range = day_high - day_low

    c5_closed = m5[-2]
    c5_prev = m5[-3]
    c5_cur = m5[-1]
    c15_cur = m15[-1]
    c60_cur = h1[-1]

    box_bars = m15[-10:-2]
    box_high = max(b["high"] for b in box_bars)
    box_low = min(b["low"] for b in box_bars)

    bull_15m = (c15_cur["ma5"] > c15_cur["ma10"] > c15_cur["ma20"]) and (now > c15_cur["ma20"])
    bear_15m = (c15_cur["ma5"] < c15_cur["ma10"]) or (now < c15_cur["ma20"]) or (
        c15_cur["k"] < c15_cur["d"] and now < c15_cur["ma60"]
    )

    if now > c5_cur["ma20"] and c5_cur["ma5"] >= c5_cur["ma20"] and bull_15m:
        bias = "LONG"
    elif now < c5_cur["ma20"] and (c5_cur["ma5"] <= c5_cur["ma10"] or bear_15m):
        bias = "SHORT"
    else:
        bias = "NEUTRAL"

    score = 100
    deductions = []
    breakout_alert = None

    c5_body = abs(c5_closed["close"] - c5_closed["open"])
    c5_upper_wick = c5_closed["high"] - max(c5_closed["open"], c5_closed["close"])
    c5_lower_wick = min(c5_closed["open"], c5_closed["close"]) - c5_closed["low"]

    if (
        c5_closed["close"] > c5_closed["open"]
        and c5_body >= max(2.0, 0.55 * c5_closed["atr14"])
        and c5_upper_wick < c5_body
        and (
            (c5_prev["close"] <= box_high < c5_closed["close"] and now >= box_high)
            or (c5_prev["close"] <= c15_cur["ma60"] < c5_closed["close"] and now > c15_cur["ma60"] + 0.8)
        )
    ):
        lvl = box_high if c5_closed["close"] > box_high else c15_cur["ma60"]
        breakout_alert = f"⚡ 向上放量突破关键压制位 {lvl:.2f}（5m实体+{c5_body:.1f}美金收稳）"
        bias = "LONG"

    dual_floor = min(c5_cur["ma60"], c15_cur["ma20"])
    if (
        c5_closed["close"] < c5_closed["open"]
        and c5_body >= max(2.0, 0.55 * c5_closed["atr14"])
        and c5_lower_wick < c5_body
        and (
            (c5_prev["close"] >= box_low > c5_closed["close"] and now <= box_low)
            or (c5_prev["close"] >= dual_floor > c5_closed["close"] and now < dual_floor - 0.6)
        )
    ):
        lvl = box_low if c5_closed["close"] < box_low else dual_floor
        breakout_alert = f"⚡ 向下放量击穿关键支撑位 {lvl:.2f}（5m实体-{c5_body:.1f}美金破位）"
        bias = "SHORT"

    plan = None
    new_order = None

    if bias == "NEUTRAL" and not breakout_alert:
        score = 25
        deductions.append(f"均线交织粘合震荡 (-75分)：5m MA5({c5_cur['ma5']}) / MA10({c5_cur['ma10']}) / MA20({c5_cur['ma20']}) 夹心拉锯")
    elif bias == "LONG":
        confirm_bull = (c5_closed["close"] > c5_closed["open"] and now >= c5_cur["ma5"] and c5_cur["k"] >= c5_cur["d"] - 2)
        if not confirm_bull and not breakout_alert:
            score -= 50
            deductions.append(f"飞刀死锁 (-50分)：未收出站稳 5m MA5({c5_cur['ma5']}) 的确认阳线或KDJ死叉中({c5_cur['k']}/{c5_cur['d']})")
        if (now - day_low) > 38.0 and (day_high - now) > 10.0:
            score -= 30
            deductions.append(f"多头鱼尾衰竭 (-30分)：日内已涨{day_range:.1f}美金且从高点{day_high:.1f}回落{day_high-now:.1f}美金")
        obstacles = [v for v in [c15_cur["ma60"], c60_cur["ma20"], c60_cur["ma60"], day_high] if v > now + 0.5]
        nearest_res = min(obstacles) if obstacles else now + 12.0
        if nearest_res - now < 4.0 and not breakout_alert:
            score -= 25
            deductions.append(f"头顶强阻过近 (-25分)：上方关键阻力 {nearest_res:.2f} 距现价仅 {nearest_res-now:.1f} 美金")
        if abs(now - c5_cur["ma10"]) > 6.5 and not breakout_alert:
            score -= 20
            deductions.append(f"偏离均线过远 (-20分)：现价高于 5m MA10({c5_cur['ma10']}) 达 {now-c5_cur['ma10']:.1f} 美金，空仓不追高")

        recent_swing_low = min(b["low"] for b in m5[-4:])
        raw_sl = min(recent_swing_low - 1.2, c5_cur["ma20"] - 1.5)
        sl = avoid_round_number_trap(raw_sl, "LONG")
        risk = round(now - sl, 2)
        if risk > 9.5 or risk < 2.0:
            score -= 25
            deductions.append(f"止损性价比不佳 (-25分)：结构止损需 {risk:.1f} 美金")
        risk = max(risk, 3.0)
        tp1 = round(now + max(risk * 1.15, min(nearest_res - 0.5, risk * 1.3)) if nearest_res - now >= 4.0 else now + risk * 1.15, 2)
        tp2 = round(now + risk * 2.2, 2)
        tp3 = round(now + risk * 3.3, 2)
        plan = {
            "dir_cn": "做多 (顺势多)",
            "entry": f"{now:.2f} 附近",
            "sl": f"{sl:.2f} (风险 {risk:.1f} 美金)",
            "tp1": f"{tp1:.2f} (平半仓推保本)",
            "tp2": f"{tp2:.2f}",
            "tp3": f"{tp3:.2f}",
            "rr": f"{(tp1-now)/risk:.1f}R / {(tp2-now)/risk:.1f}R",
            "invalidate": f"5m 实体跌破 {c5_cur['ma20']:.2f} 或触及止损 {sl:.2f} 立即离场",
        }
        new_order = {
            "direction": "LONG",
            "entry_price": round(now, 2),
            "initial_sl": sl,
            "current_sl": sl,
            "tp1_price": tp1,
            "tp2_price": tp2,
            "tp3_price": tp3,
            "risk": risk,
            "opened_ts": time.time(),
            "opened_time_bjt": datetime.now(BJT).strftime("%Y-%m-%d %H:%M"),
            "entry_bar_time": m5[-1]["time"],
            "be_moved": False,
            "tp1_hit": False,
            "max_favorable": 0.0,
        }

    elif bias == "SHORT":
        confirm_bear = (c5_closed["close"] < c5_closed["open"] and now <= c5_cur["ma5"] and c5_cur["k"] <= c5_cur["d"] + 2)
        if not confirm_bear and not breakout_alert:
            score -= 50
            deductions.append(f"反抽未完死锁 (-50分)：未收出压制在 5m MA5({c5_cur['ma5']}) 下方的确认阴线或KDJ金叉中")
        if (day_high - now) > 38.0 and (now - day_low) > 10.0:
            score -= 30
            deductions.append(f"空头鱼尾衰竭 (-30分)：已从高点回落{day_high-now:.1f}美金且低位反弹{now-day_low:.1f}美金")
        supports = [v for v in [c5_cur["ma60"], c15_cur["ma20"], c15_cur["ma60"], box_low, day_low] if v < now - 0.5]
        nearest_sup = max(supports) if supports else now - 12.0
        if now - nearest_sup < 4.0 and not breakout_alert:
            score -= 25
            deductions.append(f"脚踩强支撑过近 (-25分)：下方均线/结构支撑 {nearest_sup:.2f} 距现价仅 {now-nearest_sup:.1f} 美金，不追地板")
        if abs(c5_cur["ma10"] - now) > 6.5 and not breakout_alert:
            score -= 20
            deductions.append(f"偏离均线过远 (-20分)：现价低于 5m MA10({c5_cur['ma10']}) 达 {c5_cur['ma10']-now:.1f} 美金")

        recent_swing_high = max(b["high"] for b in m5[-4:])
        raw_sl = max(recent_swing_high + 1.2, c5_cur["ma20"] + 1.5)
        sl = avoid_round_number_trap(raw_sl, "SHORT")
        risk = round(sl - now, 2)
        if risk > 9.5 or risk < 2.0:
            score -= 25
            deductions.append(f"止损性价比不佳 (-25分)：结构止损需 {risk:.1f} 美金")
        risk = max(risk, 3.0)
        tp1 = round(now - max(risk * 1.15, min(now - nearest_sup - 0.5, risk * 1.3)) if now - nearest_sup >= 4.0 else now - risk * 1.15, 2)
        tp2 = round(now - risk * 2.2, 2)
        tp3 = round(now - risk * 3.3, 2)
        plan = {
            "dir_cn": "做空 (顺势空)",
            "entry": f"{now:.2f} 附近",
            "sl": f"{sl:.2f} (风险 {risk:.1f} 美金)",
            "tp1": f"{tp1:.2f} (平半仓推保本)",
            "tp2": f"{tp2:.2f}",
            "tp3": f"{tp3:.2f}",
            "rr": f"{(now-tp1)/risk:.1f}R / {(now-tp2)/risk:.1f}R",
            "invalidate": f"5m 实体站回 {max(c5_cur['ma20'], c15_cur['ma60']):.2f} 上方或触及 {sl:.2f} 立即离场",
        }
        new_order = {
            "direction": "SHORT",
            "entry_price": round(now, 2),
            "initial_sl": sl,
            "current_sl": sl,
            "tp1_price": tp1,
            "tp2_price": tp2,
            "tp3_price": tp3,
            "risk": risk,
            "opened_ts": time.time(),
            "opened_time_bjt": datetime.now(BJT).strftime("%Y-%m-%d %H:%M"),
            "entry_bar_time": m5[-1]["time"],
            "be_moved": False,
            "tp1_hit": False,
            "max_favorable": 0.0,
        }

    score = max(0, score)
    should_notify = (score >= 80) or (breakout_alert is not None)

    return {
        "mode": "IDLE_SCAN",
        "now": now,
        "day_high": day_high,
        "day_low": day_low,
        "box_high": box_high,
        "box_low": box_low,
        "bias": bias,
        "score": score,
        "deductions": deductions,
        "breakout_alert": breakout_alert,
        "should_notify": should_notify,
        "plan": plan,
        "new_order": new_order if should_notify else None,
        "c5": c5_cur,
        "c15": c15_cur,
    }


# ==================== 飞书卡片推送（区分【新开仓狙击】与【在场持仓护航】） ====================
def send_feishu_card(webhook_url: str, res: dict):
    now_bjt = datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S")
    now = res["now"]
    c5, c15 = res["c5"], res["c15"]

    if res["mode"] == "TRACKING":
        order = res["order"]
        dir_label = "多单" if order["direction"] == "LONG" else "空单"
        ev = res["event_type"]
        if ev in ("TP2_CLOSE", "TP1_HIT"):
            header_color = "green"
            title = f"💰 黄金(XAUUSD) 持仓止盈响铃 | 现价 {now:.2f}"
        elif ev in ("BE_MOVE", "BE_STOP_CLOSE"):
            header_color = "wathet"
            title = f"🛡️ 黄金(XAUUSD) 推保本/锁利提醒 | 现价 {now:.2f}"
        elif ev in ("SL_CLOSE", "STRUCT_EXIT"):
            header_color = "red"
            title = f"⚠️ 黄金(XAUUSD) 持仓风控离场提醒 | 现价 {now:.2f}"
        else:
            header_color = "turquoise"
            title = f"📌 黄金(XAUUSD) 在场{dir_label}护航诊断 | 现价 {now:.2f}"

        body_lines = [
            f"<at id=\"all\"></at> **扫描时间**：`{now_bjt}`（北京时间）",
            f"**在场订单**：`{order['opened_time_bjt']}` 建仓 **{order['entry_price']:.2f} {dir_label}**",
            f"**实时现价**：**{now:.2f}** ｜ **当前浮盈**：`{res['pnl_now']:+.2f} 美金`（最高曾达 `+{res['max_fav']:.2f} 美金`）",
            f"**当前防守位**：`{order['current_sl']:.2f}` {'(已推保本零风险)' if order.get('be_moved') else '(初始结构止损)'} ｜ **目标 TP1 / TP2**：`{order['tp1_price']:.2f}` ／ `{order['tp2_price']:.2f}`",
            f"**5m EXPMA**：`{c5['ma5']} / {c5['ma10']} / {c5['ma20']} / {c5['ma60']}`",
        ]
        if res["event_msg"]:
            body_lines.append(f"\n**🔔 动作指令**：\n{res['event_msg']}")
        else:
            body_lines.append(f"\n**📊 持仓健康度**：\n{res['health']}")
    else:
        score = res["score"]
        if res["breakout_alert"]:
            header_color = "red" if res["bias"] == "SHORT" else "green"
            title = f"🔔 黄金(XAUUSD) 关键位破位新信号 | 现价 {now:.2f}"
        elif score >= 80:
            header_color = "green" if res["bias"] == "LONG" else "wathet"
            title = f"🟢 黄金(XAUUSD) 高分新开仓信号 ({score}分) | 现价 {now:.2f}"
        else:
            header_color = "grey"
            title = f"📡 黄金(XAUUSD) 空仓观望诊断 (新开仓评分 {score}分) | 现价 {now:.2f}"

        deduct_md = "无扣分（多维顺势共振达标！）" if not res["deductions"] else "\n".join(f"• {d}" for d in res["deductions"])
        body_lines = [
            f"<at id=\"all\"></at> **扫描时间**：`{now_bjt}`（北京时间）｜ **当前状态**：`空仓寻猎中`",
            f"**实时现价**：**{now:.2f}** ｜ 日内区间：`{res['day_low']:.2f} – {res['day_high']:.2f}` ｜ 2H箱体：`{res['box_low']:.2f} – {res['box_high']:.2f}`",
            f"**5m EXPMA**：`{c5['ma5']} / {c5['ma10']} / {c5['ma20']} / {c5['ma60']}` ｜ KDJ：`{c5['k']}/{c5['d']}/{c5['j']}`",
            f"**15m EXPMA**：`{c15['ma5']} / {c15['ma10']} / {c15['ma20']} / {c15['ma60']}` ｜ KDJ：`{c15['k']}/{c15['d']}/{c15['j']}`",
            f"**新开仓熔断评分**：**{score} / 100 分**",
        ]
        if res["breakout_alert"]:
            body_lines.append(f"**破位触发**：**{res['breakout_alert']}**")
        body_lines.append(f"\n**📋 新开仓核查明细**：\n{deduct_md}")

        if (score >= 80 or res["breakout_alert"]) and res["plan"]:
            p = res["plan"]
            body_lines.append(
                f"\n**🎯 新单顺势执行计划（已自动建档进入持仓跟踪）**：\n"
                f"• **顺势方向**：**{p['dir_cn']}**\n"
                f"• **进场参考**：`{p['entry']}`\n"
                f"• **最小止损**：`{p['sl']}`\n"
                f"• **止盈 TP1**：`{p['tp1']}`\n"
                f"• **止盈 TP2 / TP3**：`{p['tp2']}` ／ `{p['tp3']}`（盈亏比 `{p['rr']}`）\n"
                f"• **后续护航**：本单完结前系统将自动盯盘提醒【推保本 / TP1减仓 / 止盈止损】，不再乱报新追高扣分！"
            )
        else:
            body_lines.append(f"\n**🛑 空仓指令**：当前无在场订单，且新开仓评分未满80分、未破箱体，继续空仓等待右侧机会。")

    card_payload = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": header_color,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": [{"tag": "markdown", "content": "\n".join(body_lines)}],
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


def main():
    parser = argparse.ArgumentParser(description="XAUUSD 15m Stateful Cloud Sniper & Feishu Notifier")
    parser.add_argument("--webhook", default=os.environ.get("FEISHU_WEBHOOK", ""), help="Feishu Bot Webhook URL")
    parser.add_argument("--force-test", action="store_true", help="Send Feishu status card immediately")
    parser.add_argument("--reset-order", action="store_true", help="Manually clear active order tracking state")
    parser.add_argument("--state-file", default=".xauusd_last_alert.json", help="Persistent order lifecycle state file")
    args = parser.parse_args()

    now_bjt = datetime.now(BJT)
    hour = now_bjt.hour
    weekday = now_bjt.weekday()
    is_weekend_closed = (weekday == 6) or (weekday == 5 and hour >= 1)
    in_active_window = (not is_weekend_closed) and ((hour >= 9) or (hour == 0 and now_bjt.minute <= 5))

    if not in_active_window and not args.force_test:
        print(f"[{now_bjt.strftime('%H:%M:%S')} BJT] 非推送时段(仅周一至周五 09:00-24:00 运行)，静默退出。")
        return

    state = load_state(args.state_file)
    if args.reset_order:
        state["active_order"] = None

    data = fetch_all_timeframes()

    # 分支 1：当前有未完结订单在场 -> 执行【持仓护航跟踪】
    if state.get("active_order"):
        res = track_active_order(state["active_order"], data)
        print(
            f"[{now_bjt.strftime('%Y-%m-%d %H:%M:%S')} BJT] [持仓护航中] 现价:{res['now']:.2f} | "
            f"浮盈:{res['pnl_now']:+.2f} | 事件:{res['event_type']} | 结单:{res['order_closed']}"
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
            print("飞书持仓护航推送成功:", resp)
        else:
            print("在场订单健康持有中，未触发新动作节点，保持静默不打扰。")
        return

    # 分支 2：当前空仓 -> 执行【新开仓寻猎评估】
    res = evaluate_new_entry(data)
    print(
        f"[{now_bjt.strftime('%Y-%m-%d %H:%M:%S')} BJT] [空仓寻猎中] 现价:{res['now']:.2f} | "
        f"倾向:{res['bias']} | 新开仓评分:{res['score']} | 破位:{res['breakout_alert']}"
    )

    if res["should_notify"] and res.get("new_order"):
        state["active_order"] = res["new_order"]
        save_state(args.state_file, state)

    if args.force_test or res["should_notify"]:
        if not args.webhook:
            print("错误: 未配置 FEISHU_WEBHOOK", file=sys.stderr)
            sys.exit(1)
        resp = send_feishu_card(args.webhook, res)
        print("飞书新信号推送成功:", resp)
    else:
        print("当前空仓且无高分/破位信号，保持静默不打扰。")


if __name__ == "__main__":
    main()
