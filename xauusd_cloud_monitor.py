#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
XAUUSD (伦敦金) 15分钟云端智能狙击与飞书响铃推送引擎 (V3.0 80分熔断锁 + 破位监控)
- 运行时段：北京时间 09:00 - 24:00（其余时段完全静默）
- 推送策略：平时静默；仅当【评分 >= 80分 且 5m右侧确认K线收定】或【关键箱体/均线放量真突破/破位】时推送飞书卡片并 @所有人 响铃提醒
- 数据源：东方财富现货黄金(122.XAU) 多节点直连 + Yahoo/Swissquote 海外云端自动校准兜底（国内与 GitHub Actions 美国节点 100% 兼容）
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
    # Calibrate COMEX futures basis to London Spot XAUUSD
    basis = (spot_mid - raw_bars[-1]["close"]) if spot_mid else 0.0
    for b in raw_bars:
        b["open"] = round(b["open"] + basis, 2)
        b["high"] = round(b["high"] + basis, 2)
        b["low"] = round(b["low"] + basis, 2)
        b["close"] = round(b["close"] + basis, 2)
    return raw_bars


def fetch_all_timeframes() -> dict:
    """优先使用东方财富伦敦金直连；若海外节点超时，自动无缝切换至 Swissquote+Yahoo 校准源"""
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


# ==================== 指标计算（严格对齐同花顺 EXPMA / MACD / KDJ / ATR） ====================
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
    """避开整十关口(如3600/3610)外侧 0~1.3 美金的流动性猎杀区"""
    nearest_10 = round(sl_price / 10.0) * 10.0
    if direction == "LONG" and -1.3 <= (sl_price - nearest_10) <= 0.3:
        return round(nearest_10 - 1.8, 2)
    if direction == "SHORT" and -0.3 <= (sl_price - nearest_10) <= 1.3:
        return round(nearest_10 + 1.8, 2)
    return round(sl_price, 2)


# ==================== 核心策略：V3.0 80分熔断锁 + 关键位突破识别 ====================
def evaluate_market(data: dict) -> dict:
    d1, h1, m15, m5 = data["d1"], data["h1"], data["m15"], data["m5"]
    today = d1[-1]
    now = m5[-1]["close"]
    day_high, day_low = today["high"], today["low"]
    day_range = day_high - day_low

    # 已收盘的最近一根 5m 与 15m K线（m5[-2] 确保已完整收线，结合 m5[-1] 最新价）
    c5_closed = m5[-2]
    c5_prev = m5[-3]
    c5_cur = m5[-1]
    c15_cur = m15[-1]
    c15_closed = m15[-2]
    c60_cur = h1[-1]

    # 近2小时（前8根已收盘15m K线）箱体关键高低点
    box_bars = m15[-10:-2]
    box_high = max(b["high"] for b in box_bars)
    box_low = min(b["low"] for b in box_bars)

    # 判定 15m / 5m 主导倾向
    bull_15m = (c15_cur["ma5"] > c15_cur["ma10"] > c15_cur["ma20"]) and (now > c15_cur["ma20"])
    bear_15m = (c15_cur["ma5"] < c15_cur["ma10"]) or (now < c15_cur["ma20"]) or (
        c15_cur["k"] < c15_cur["d"] and now < c15_cur["ma60"]
    )

    # 候选方向选择（价格结构优先于滞后均线）
    if now > c5_cur["ma20"] and c5_cur["ma5"] >= c5_cur["ma20"] and bull_15m:
        bias = "LONG"
    elif now < c5_cur["ma20"] and (c5_cur["ma5"] <= c5_cur["ma10"] or bear_15m):
        bias = "SHORT"
    else:
        bias = "NEUTRAL"

    score = 100
    deductions = []
    breakout_alert = None

    # ---------- 检测关键位放量真突破 / 真破位 ----------
    c5_body = abs(c5_closed["close"] - c5_closed["open"])
    c5_upper_wick = c5_closed["high"] - max(c5_closed["open"], c5_closed["close"])
    c5_lower_wick = min(c5_closed["open"], c5_closed["close"]) - c5_closed["low"]

    # 1) 向上突破2小时箱体前高 或 强势站穿 15m MA60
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

    # 2) 向下跌破2小时箱体前低 或 放量击穿 (5m MA60 + 15m MA20) 共振防线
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

    # ---------- 执行 V3.0 扣分熔断核查 ----------
    plan = None
    if bias == "NEUTRAL" and not breakout_alert:
        score = 25
        deductions.append(f"均线交织粘合震荡 (-75分)：5m MA5({c5_cur['ma5']}) / MA10({c5_cur['ma10']}) / MA20({c5_cur['ma20']}) 夹心拉锯")
    elif bias == "LONG":
        # 飞刀死锁检查
        confirm_bull = (c5_closed["close"] > c5_closed["open"] and now >= c5_cur["ma5"] and c5_cur["k"] >= c5_cur["d"] - 2)
        if not confirm_bull and not breakout_alert:
            score -= 50
            deductions.append(f"飞刀死锁 (-50分)：未收出站稳 5m MA5({c5_cur['ma5']}) 的确认阳线或KDJ死叉中({c5_cur['k']}/{c5_cur['d']})")
        # 空间衰竭检查
        if (now - day_low) > 38.0 and (day_high - now) > 10.0:
            score -= 30
            deductions.append(f"多头鱼尾衰竭 (-30分)：日内已涨{day_range:.1f}美金且从高点{day_high:.1f}回落{day_high-now:.1f}美金")
        # 15m 均线假排列或头顶强阻过近
        obstacles = [v for v in [c15_cur["ma60"], c60_cur["ma20"], c60_cur["ma60"], day_high] if v > now + 0.5]
        nearest_res = min(obstacles) if obstacles else now + 12.0
        if nearest_res - now < 4.0 and not breakout_alert:
            score -= 25
            deductions.append(f"头顶强阻过近 (-25分)：上方关键阻力 {nearest_res:.2f} 距现价仅 {nearest_res-now:.1f} 美金")
        if abs(now - c5_cur["ma10"]) > 6.5 and not breakout_alert:
            score -= 20
            deductions.append(f"偏离均线过远 (-20分)：现价高于 5m MA10({c5_cur['ma10']}) 达 {now-c5_cur['ma10']:.1f} 美金，不追高")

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

    score = max(0, score)
    should_notify = (score >= 80) or (breakout_alert is not None)

    return {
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
        "c5": c5_cur,
        "c15": c15_cur,
        "c60": c60_cur,
        "source": data["source"],
    }


# ==================== 飞书富文本卡片推送（带 @所有人 响铃提醒） ====================
def send_feishu_card(webhook_url: str, res: dict, is_test: bool = False):
    now_bjt = datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S")
    score = res["score"]
    now = res["now"]
    c5, c15 = res["c5"], res["c15"]

    if res["breakout_alert"]:
        header_color = "red" if res["bias"] == "SHORT" else "green"
        title = f"🔔 黄金(XAUUSD) 关键位破位响铃 | 现价 {now:.2f}"
    elif score >= 80:
        header_color = "green" if res["bias"] == "LONG" else "wathet"
        title = f"🟢 黄金(XAUUSD) 高分狙击信号 ({score}分) | 现价 {now:.2f}"
    else:
        header_color = "orange"
        title = f"📡 黄金(XAUUSD) 连通测试与实时诊断 ({score}分) | 现价 {now:.2f}"

    deduct_md = "无扣分（多维顺势共振达标！）" if not res["deductions"] else "\n".join(f"• {d}" for d in res["deductions"])

    body_lines = [
        f"<at id=\"all\"></at> **扫描时间**：`{now_bjt}`（北京时间）",
        f"**实时现价**：**{now:.2f}** ｜ 日内区间：`{res['day_low']:.2f} – {res['day_high']:.2f}` ｜ 2H箱体：`{res['box_low']:.2f} – {res['box_high']:.2f}`",
        f"**5m EXPMA**：`{c5['ma5']} / {c5['ma10']} / {c5['ma20']} / {c5['ma60']}` ｜ KDJ：`{c5['k']}/{c5['d']}/{c5['j']}`",
        f"**15m EXPMA**：`{c15['ma5']} / {c15['ma10']} / {c15['ma20']} / {c15['ma60']}` ｜ KDJ：`{c15['k']}/{c15['d']}/{c15['j']}`",
        f"**V3.0 熔断评分**：**{score} / 100 分**",
    ]
    if res["breakout_alert"]:
        body_lines.append(f"**破位触发**：**{res['breakout_alert']}**")

    body_lines.append(f"\n**📋 风险核查明细**：\n{deduct_md}")

    if (score >= 80 or res["breakout_alert"]) and res["plan"]:
        p = res["plan"]
        body_lines.append(
            f"\n**🎯 唯一顺势执行计划**：\n"
            f"• **顺势方向**：**{p['dir_cn']}**\n"
            f"• **进场参考**：`{p['entry']}`\n"
            f"• **最小止损**：`{p['sl']}`\n"
            f"• **止盈 TP1**：`{p['tp1']}`\n"
            f"• **止盈 TP2 / TP3**：`{p['tp2']}` ／ `{p['tp3']}`（盈亏比 `{p['rr']}`）\n"
            f"• **保命红线**：{p['invalidate']}；浮盈4~5美金先推保本！"
        )
    else:
        body_lines.append(
            f"\n**🛑 此时此刻指令**：**评分未满80分且未突破箱体（{res['box_low']:.2f}–{res['box_high']:.2f}），严禁抢跑开单！**\n"
            f"*(注：本次为首次连通实盘测试推送；正式运行期间此类低分震荡将自动静默不打扰，仅在≥80分或破位时响铃推送！)*"
        )

    card_payload = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": header_color,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": [
                {"tag": "markdown", "content": "\n".join(body_lines)},
            ],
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


def check_dedup_state(state_file: str, res: dict) -> bool:
    """防止30分钟内同一价位重复轰炸同一信号"""
    if not state_file or not os.path.exists(state_file):
        return True
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            st = json.load(f)
        elapsed = time.time() - st.get("ts", 0)
        if elapsed < 1700 and st.get("bias") == res["bias"] and abs(res["now"] - st.get("price", 0)) < 3.0:
            return False
    except Exception:
        pass
    return True


def save_dedup_state(state_file: str, res: dict):
    if not state_file:
        return
    try:
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "bias": res["bias"], "price": res["now"]}, f)
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser(description="XAUUSD 15m Cloud Sniper & Feishu Notifier")
    parser.add_argument("--webhook", default=os.environ.get("FEISHU_WEBHOOK", ""), help="Feishu Bot Webhook URL")
    parser.add_argument("--force-test", action="store_true", help="Send Feishu card immediately regardless of score/hours")
    parser.add_argument("--state-file", default=".xauusd_last_alert.json", help="Deduplication state file")
    args = parser.parse_args()

    now_bjt = datetime.now(BJT)
    hour = now_bjt.hour
    weekday = now_bjt.weekday()  # 0=Mon ... 4=Fri, 5=Sat, 6=Sun
    # 周六09:00后及周日全天伦敦金休市，静默跳过；周一至周五仅 09:00-24:00 运行
    is_weekend_closed = (weekday == 6) or (weekday == 5 and hour >= 1)
    in_active_window = (not is_weekend_closed) and ((hour >= 9) or (hour == 0 and now_bjt.minute <= 5))

    if not in_active_window and not args.force_test:
        print(f"[{now_bjt.strftime('%H:%M:%S')} BJT] 非推送时段(仅09:00-24:00运行)，静默退出。")
        return

    data = fetch_all_timeframes()
    res = evaluate_market(data)
    print(
        f"[{now_bjt.strftime('%Y-%m-%d %H:%M:%S')} BJT] 现价:{res['now']:.2f} | 倾向:{res['bias']} | "
        f"评分:{res['score']} | 破位:{res['breakout_alert']} | 触发推送:{res['should_notify']}"
    )

    if args.force_test or (res["should_notify"] and check_dedup_state(args.state_file, res)):
        if not args.webhook:
            print("错误: 未配置 FEISHU_WEBHOOK 环境变量或 --webhook 参数", file=sys.stderr)
            sys.exit(1)
        resp = send_feishu_card(args.webhook, res, is_test=args.force_test)
        print("飞书推送成功:", resp)
        if res["should_notify"]:
            save_dedup_state(args.state_file, res)
    else:
        print("当前为低分震荡或短时重复信号，按规则保持静默不打扰。")


if __name__ == "__main__":
    main()
