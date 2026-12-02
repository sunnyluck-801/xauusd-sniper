#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
XAUUSD (伦敦金) 15分钟云端智能狙击与 TP1/TP2/TP3 动态追踪止盈系统 (V5.0 利润奔跑版)
- 运行时段：北京时间周一至周五 09:00 - 24:00（其余时段完全静默）
- 全流程智能闭环：
  1) 【IDLE 空仓寻猎态】：平时低分震荡静默；仅当【评分 >= 80分 且 5m右侧确认K线收定】或【关键位放量真突破】时响铃开仓。
  2) 【OPEN 持仓阶梯追踪态（TP1 -> TP2 -> TP3 全程动态会诊）】：
     • 未到 TP1 浮盈达标（3.8~5.0美金）：响铃提醒【推保本锁死零风险】
     • 到达 TP1：现场评估 5m/15m 冲关动能 -> 动能衰竭则喊【全部落袋止盈】；动能强劲则喊【拒绝下车冲 TP2 + 上移锁利止损】！
     • 到达 TP2：二次评估主升浪动能 -> 动能放缓则喊【TP2 止盈收官】；加速狂飙则喊【止损推至 TP1 锁死大肉，放飞冲刺终极 TP3】！
     • 到达 TP3 / 触及阶梯锁利止损 / 触及初始止损或结构反转：精准响铃收官并解锁下一轮寻猎！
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


# ==================== 核心模块 1：到达 TP1 / TP2 时的实时冲关动能会诊 ====================
def assess_continuation_momentum(direction: str, now: float, recent_ext: float, risk: float, data: dict) -> tuple:
    """
    评估到达止盈位(TP1/TP2)后是【落袋止盈】还是【继续格局冲刺下一目标】
    返回: (cont_score: int, reasons: list[str])
    """
    m5, m15, h1 = data["m5"], data["m15"], data["h1"]
    c5_cur, c5_closed = m5[-1], m5[-2]
    c60_cur = h1[-1]

    score = 100
    notes = []

    body = abs(c5_closed["close"] - c5_closed["open"])
    upper_wick = c5_closed["high"] - max(c5_closed["open"], c5_closed["close"])
    lower_wick = min(c5_closed["open"], c5_closed["close"]) - c5_closed["low"]

    if direction == "LONG":
        # 1) 冲高回吐幅度检查
        pullback = recent_ext - now
        if pullback > max(3.2, 0.45 * risk):
            score -= 35
            notes.append(f"触及目标后已从高点 {recent_ext:.2f} 快速回吐 {pullback:.1f} 美金 (-35)")
        # 2) K线受阻形态（长上影墓碑线 / 实体阴线反包）
        if upper_wick > 1.8 and upper_wick > body:
            score -= 30
            notes.append(f"5m 收出 {upper_wick:.1f} 美金长上影抛压线 (-30)")
        elif c5_closed["close"] < c5_closed["open"] and body > 1.6:
            score -= 25
            notes.append(f"5m 收出 -{body:.1f} 美金实体阴线获利盘涌出 (-25)")
        # 3) 均线斜率与支撑保持度
        if now < c5_cur["ma10"]:
            score -= 30
            notes.append(f"现价跌破 5m MA10({c5_cur['ma10']}) 短期加速线 (-30)")
        elif now < c5_cur["ma5"]:
            score -= 15
            notes.append(f"现价暂回 5m MA5({c5_cur['ma5']}) 下方减速 (-15)")
        # 4) MACD 量能柱是否连续缩脚背离
        if m5[-1]["macd"] < m5[-2]["macd"] < m5[-3]["macd"]:
            score -= 20
            notes.append("5m MACD 红柱连续两根缩脚，多头动能衰减 (-20)")
        # 5) 头顶是否紧贴 1H MA60 大级别铁顶墙
        if 0 < (c60_cur["ma60"] - now) <= 2.8:
            score -= 25
            notes.append(f"头顶 {c60_cur['ma60']:.2f} 紧贴 1H MA60 大级别强阻力墙 (-25)")

        if not notes:
            notes.append("5m 多头均线发散向上、价格稳守 MA5/MA10 强势区且无长上影抛压")

    else:  # SHORT
        bounce = now - recent_ext
        if bounce > max(3.2, 0.45 * risk):
            score -= 35
            notes.append(f"触及目标后已从低点 {recent_ext:.2f} 快速反弹 {bounce:.1f} 美金 (-35)")
        if lower_wick > 1.8 and lower_wick > body:
            score -= 30
            notes.append(f"5m 收出 {lower_wick:.1f} 美金长下影抄底线 (-30)")
        elif c5_closed["close"] > c5_closed["open"] and body > 1.6:
            score -= 25
            notes.append(f"5m 收出 +{body:.1f} 美金实体阳线反抽 (-25)")
        if now > c5_cur["ma10"]:
            score -= 30
            notes.append(f"现价站上 5m MA10({c5_cur['ma10']}) 破坏下杀节奏 (-30)")
        elif now > c5_cur["ma5"]:
            score -= 15
            notes.append(f"现价回到 5m MA5({c5_cur['ma5']}) 上方减速 (-15)")
        if m5[-1]["macd"] > m5[-2]["macd"] > m5[-3]["macd"]:
            score -= 20
            notes.append("5m MACD 绿柱连续缩短，空头动能衰减 (-20)")
        if 0 < (now - c60_cur["ma60"]) <= 2.8:
            score -= 25
            notes.append(f"下方 {c60_cur['ma60']:.2f} 紧贴 1H MA60 大级别强支撑 (-25)")

        if not notes:
            notes.append("5m 空头均线向下发散、价格压制在 MA5/MA10 下方且无抄底长下影")

    return max(0, score), notes


# ==================== 核心模块 2：在场订单 TP1->TP2->TP3 全阶段追踪引擎 ====================
def track_active_order(order: dict, data: dict) -> dict:
    """
    stage 阶段定义：
      stage = 0: 初始持仓中，目标冲击 TP1
      stage = 1: 已突破 TP1 且动能会诊通过，锁利持有冲击 TP2
      stage = 2: 已突破 TP2 且动能会诊通过，止损推至 TP1+ 冲击终极 TP3
    """
    m5, m15 = data["m5"], data["m15"]
    now = m5[-1]["close"]
    c5_cur, c5_closed = m5[-1], m5[-2]
    c15_cur = m15[-1]

    # 仅扫描上一次状态更新之后的新K线极值，避免历史针尖误触发新阶段止损
    last_bar_time = order.get("last_checked_bar_time", order.get("entry_bar_time", ""))
    since_bars = [b for b in m5 if b["time"] >= last_bar_time]
    if not since_bars:
        since_bars = [m5[-1]]
    order["last_checked_bar_time"] = m5[-1]["time"]

    recent_high = max(b["high"] for b in since_bars)
    recent_low = min(b["low"] for b in since_bars)

    direction = order["direction"]
    stage = order.get("stage", 0)
    entry = order["entry_price"]
    cur_sl = order["current_sl"]
    tp1 = order["tp1_price"]
    tp2 = order["tp2_price"]
    tp3 = order["tp3_price"]
    risk = order["risk"]

    pnl_now = round((now - entry) if direction == "LONG" else (entry - now), 2)
    fav_this_window = (recent_high - entry) if direction == "LONG" else (entry - recent_low)
    max_fav = round(max(order.get("max_favorable", 0.0), fav_this_window), 2)
    order["max_favorable"] = max_fav

    event_type = None
    event_msg = ""
    cont_info = None
    order_closed = False

    age_hours = (time.time() - order.get("opened_ts", time.time())) / 3600.0

    if direction == "LONG":
        # A. 先检查当前防守/移动锁利止损是否被触及（若同一窗口先破止损则诚实按止损/锁利计）
        if now <= cur_sl or (recent_low <= cur_sl and recent_high < (tp1 if stage == 0 else (tp2 if stage == 1 else tp3))):
            order_closed = True
            locked_pnl = round(cur_sl - entry, 2)
            if stage >= 1 or order.get("be_moved"):
                event_type = "TRAILING_STOP_WIN"
                event_msg = (
                    f"🛡️ **移动锁利止损触发 (`{cur_sl:.2f}`)**：多单在冲击 TP{stage+1} 途中回撤触及保护位，"
                    f"保底锁定 **`{locked_pnl:+.2f}` 美金** 利润安全收官（最高曾达 `+{max_fav:.1f}` 美金），系统恢复空仓寻猎！"
                )
            else:
                event_type = "SL_CLOSE"
                event_msg = f"🛑 **触及初始结构止损 (`{cur_sl:.2f}`)**：多单防守破位结束离场，严禁扛单，系统恢复空仓等待下一轮右侧机会。"

        # B. 检查是否直达终极目标 TP3
        elif recent_high >= tp3:
            cont_score, notes = assess_continuation_momentum("LONG", now, recent_high, risk, data)
            cont_info = {"score": cont_score, "notes": notes}
            order_closed = True
            event_type = "TP3_FINAL_WIN"
            extra_tip = (
                f"当前极强疯牛动能仍存（续拿分 `{cont_score}` 分），若留底仓可紧贴 `5m MA5 ({c5_cur['ma5']})` 移动止盈吃鱼尾！"
                if cont_score >= 70
                else "当前高位动能开始放缓，建议全部止盈落袋！"
            )
            event_msg = (
                f"👑 **终极暴利达成！多单已打穿 TP3 (`{tp3:.2f}`)，单笔狂揽 `+{tp3-entry:.1f}` 美金 (`{((tp3-entry)/risk):.1f}R`)！**\n"
                f"• **到位动能诊断**：{extra_tip}\n• 系统已完成本轮全程追踪，解锁进入下一轮寻猎！"
            )

        # C. 检查是否到达 TP2（当处于 stage 0 或 stage 1 时）
        elif stage <= 1 and recent_high >= tp2:
            cont_score, notes = assess_continuation_momentum("LONG", now, recent_high, risk, data)
            cont_info = {"score": cont_score, "notes": notes}
            if cont_score >= 65 and now > tp1:
                order["stage"] = 2
                order["be_moved"] = True
                new_sl = round(max(tp1, min(now - 2.0, c5_cur["ma10"] - 1.0)), 2)
                order["current_sl"] = max(order["current_sl"], new_sl)
                event_type = "TP2_HOLD_FOR_TP3"
                event_msg = (
                    f"🔥 **TP2 (`{tp2:.2f}`) 强势突破！二次会诊得分 `{cont_score}/100` —— 拒绝下车，继续格局冲刺终极 TP3 (`{tp3:.2f}`)！**\n"
                    f"• **会诊依据**：{'；'.join(notes)}\n"
                    f"• **必做锁利动作**：请立即将保护止损大幅推高至 **`{order['current_sl']:.2f}`**（已稳锁 `+{order['current_sl']-entry:.1f}` 美金大肉垫底），零压力放飞博取 TP3！"
                )
            else:
                order_closed = True
                event_type = "TP2_TAKE_PROFIT"
                event_msg = (
                    f"🏆 **TP2 (`{tp2:.2f}`) 达成 + 动能放缓（续拿分 `{cont_score}/100`）—— 建议现价 `{now:.2f}` 全部止盈收官！**\n"
                    f"• **会诊依据**：{'；'.join(notes)}\n"
                    f"• **战果总结**：自 `{entry:.2f}` 顺势斩获约 `+{max(now, tp2)-entry:.1f}` 美金利润，完美落袋不坐过山车，系统恢复空仓寻猎！"
                )

        # D. 检查是否到达 TP1（当处于 stage 0 时 —— 核心解决“TP1跑不跑”痛点！）
        elif stage == 0 and recent_high >= tp1:
            cont_score, notes = assess_continuation_momentum("LONG", now, recent_high, risk, data)
            cont_info = {"score": cont_score, "notes": notes}
            if cont_score >= 60 and now > entry + 2.0:
                order["stage"] = 1
                order["be_moved"] = True
                # 将移动止损上移至“成本+利润垫”或 5m MA10 下方，确保绝不白坐过山车
                new_sl = round(max(entry + max(1.8, 0.35 * risk), min(now - 2.2, c5_cur["ma10"] - 1.2)), 2)
                order["current_sl"] = max(order["current_sl"], new_sl)
                event_type = "TP1_HOLD_FOR_TP2"
                event_msg = (
                    f"🚀 **到达 TP1 (`{tp1:.2f}`)！实时动能会诊 `{cont_score}/100 分` —— 动能强劲别急着全平，继续格局拿 TP2 (`{tp2:.2f}`)！**\n"
                    f"• **会诊依据**：{'；'.join(notes)}\n"
                    f"• **关键风控动作**：不用平仓下车（求稳最多减仓2~3成），但**必须立即将止损上移至锁利位 `{order['current_sl']:.2f}`**（保底已赚 `+{order['current_sl']-entry:.1f}` 美金），向 TP2 (`{tp2:.2f}`) 进发！"
                )
            else:
                order_closed = True
                event_type = "TP1_TAKE_PROFIT"
                event_msg = (
                    f"💰 **到达 TP1 (`{tp1:.2f}`) 但动能出现受阻信号（续拿分 `{cont_score}/100`）—— 建议立即全部止盈落袋！**\n"
                    f"• **会诊依据**：{'；'.join(notes)}\n"
                    f"• **决策逻辑**：冲关动能不足，此时格局极易回吐利润，直接把 `+{max(now-entry, tp1-entry):.1f}` 美金装进口袋，系统恢复空仓等待下次机会！"
                )

        # E. 持仓途中（stage 1 / stage 2）自动沿 5m 均线向上推高移动止损（只升不降）
        elif stage >= 1:
            trail_ref = (c5_cur["ma20"] - 1.0) if stage == 1 else (c5_cur["ma10"] - 1.0)
            proposed_sl = round(trail_ref, 2)
            if proposed_sl >= order["current_sl"] + 2.0 and proposed_sl < now - 1.5:
                order["current_sl"] = proposed_sl
                event_type = "TRAIL_SL_UP"
                event_msg = (
                    f"📈 **阶梯移动锁利上调**：多单正稳步向 TP{stage+1} 推进，请将移动止损进一步上调至 **`{order['current_sl']:.2f}`**"
                    f"（已锁死 `+{order['current_sl']-entry:.1f}` 美金利润），继续奔跑看 `{tp2 if stage==1 else tp3:.2f}`！"
                )

        # F. 未过 TP1（stage 0）：检查结构提前证伪 或 首次推保本
        else:
            if c5_closed["close"] < c15_cur["ma20"] - 0.8 and c5_cur["ma5"] < c5_cur["ma10"] < c5_cur["ma20"]:
                order_closed = True
                event_type = "STRUCT_EXIT"
                event_msg = f"⚠️ **持仓预警：5m 收盘实体跌破 15m MA20 (`{c15_cur['ma20']:.2f}`) 且短均线死叉转空**，多头结构提前转弱，建议现价 `{now:.2f}` 主动离场规避风险！"
            elif (not order.get("be_moved")) and max_fav >= min(5.0, max(3.8, round(0.55 * risk, 2))) and now > entry + 1.5:
                order["be_moved"] = True
                order["current_sl"] = round(entry + 0.3, 2)
                event_type = "BE_MOVE"
                event_msg = (
                    f"🛡️ **推保本响铃：多单最高已冲至 `{recent_high:.2f}`（浮盈 `+{max_fav:.1f}` 美金）**！"
                    f"请先将止损移至成本上方 **`{order['current_sl']:.2f}`** 锁死零风险，耐心等待触及 TP1 (`{tp1:.2f}`) 时系统自动做冲关会诊！"
                )

    else:  # SHORT 对称全阶段逻辑
        if now >= cur_sl or (recent_high >= cur_sl and recent_low > (tp1 if stage == 0 else (tp2 if stage == 1 else tp3))):
            order_closed = True
            locked_pnl = round(entry - cur_sl, 2)
            if stage >= 1 or order.get("be_moved"):
                event_type = "TRAILING_STOP_WIN"
                event_msg = (
                    f"🛡️ **移动锁利止损触发 (`{cur_sl:.2f}`)**：空单在冲击 TP{stage+1} 途中反抽触及保护位，"
                    f"保底锁定 **`{locked_pnl:+.2f}` 美金** 利润安全收官（最大曾赚 `+{max_fav:.1f}` 美金），系统恢复空仓寻猎！"
                )
            else:
                event_type = "SL_CLOSE"
                event_msg = f"🛑 **触及初始结构止损 (`{cur_sl:.2f}`)**：空单防守破位结束离场，恢复空仓等待下一轮机会。"

        elif recent_low <= tp3:
            cont_score, notes = assess_continuation_momentum("SHORT", now, recent_low, risk, data)
            cont_info = {"score": cont_score, "notes": notes}
            order_closed = True
            event_type = "TP3_FINAL_WIN"
            extra_tip = (
                f"当前瀑布动能极强（续拿分 `{cont_score}` 分），若留底仓可紧贴 `5m MA5 ({c5_cur['ma5']})` 移动止盈！"
                if cont_score >= 70
                else "当前低位下跌动能放缓，建议全部止盈落袋！"
            )
            event_msg = (
                f"👑 **终极暴利达成！空单已打穿 TP3 (`{tp3:.2f}`)，单笔狂揽 `+{entry-tp3:.1f}` 美金 (`{((entry-tp3)/risk):.1f}R`)！**\n"
                f"• **到位动能诊断**：{extra_tip}\n• 系统已完成本轮全程追踪，解锁进入下一轮寻猎！"
            )

        elif stage <= 1 and recent_low <= tp2:
            cont_score, notes = assess_continuation_momentum("SHORT", now, recent_low, risk, data)
            cont_info = {"score": cont_score, "notes": notes}
            if cont_score >= 65 and now < tp1:
                order["stage"] = 2
                order["be_moved"] = True
                new_sl = round(min(tp1, max(now + 2.0, c5_cur["ma10"] + 1.0)), 2)
                order["current_sl"] = min(order["current_sl"], new_sl)
                event_type = "TP2_HOLD_FOR_TP3"
                event_msg = (
                    f"🔥 **TP2 (`{tp2:.2f}`) 强势击穿！二次会诊得分 `{cont_score}/100` —— 拒绝下车，继续格局冲刺终极 TP3 (`{tp3:.2f}`)！**\n"
                    f"• **会诊依据**：{'；'.join(notes)}\n"
                    f"• **必做锁利动作**：请立即将保护止损下压至 **`{order['current_sl']:.2f}`**（已稳锁 `+{entry-order['current_sl']:.1f}` 美金大肉），零压力博取 TP3！"
                )
            else:
                order_closed = True
                event_type = "TP2_TAKE_PROFIT"
                event_msg = (
                    f"🏆 **TP2 (`{tp2:.2f}`) 达成 + 动能放缓（续拿分 `{cont_score}/100`）—— 建议现价 `{now:.2f}` 全部止盈收官！**\n"
                    f"• **会诊依据**：{'；'.join(notes)}\n"
                    f"• **战果总结**：自 `{entry:.2f}` 顺势斩获约 `+{entry-min(now, tp2):.1f}` 美金利润，完美落袋，恢复空仓寻猎！"
                )

        elif stage == 0 and recent_low <= tp1:
            cont_score, notes = assess_continuation_momentum("SHORT", now, recent_low, risk, data)
            cont_info = {"score": cont_score, "notes": notes}
            if cont_score >= 60 and now < entry - 2.0:
                order["stage"] = 1
                order["be_moved"] = True
                new_sl = round(min(entry - max(1.8, 0.35 * risk), max(now + 2.2, c5_cur["ma10"] + 1.2)), 2)
                order["current_sl"] = min(order["current_sl"], new_sl)
                event_type = "TP1_HOLD_FOR_TP2"
                event_msg = (
                    f"🚀 **到达 TP1 (`{tp1:.2f}`)！实时动能会诊 `{cont_score}/100 分` —— 下杀强劲别急着全平，继续格局拿 TP2 (`{tp2:.2f}`)！**\n"
                    f"• **会诊依据**：{'；'.join(notes)}\n"
                    f"• **关键风控动作**：不用全平下车，但**必须立即将止损下压至锁利位 `{order['current_sl']:.2f}`**（保底已赚 `+{entry-order['current_sl']:.1f}` 美金），向 TP2 (`{tp2:.2f}`) 进发！"
                )
            else:
                order_closed = True
                event_type = "TP1_TAKE_PROFIT"
                event_msg = (
                    f"💰 **到达 TP1 (`{tp1:.2f}`) 但下跌动能受阻（续拿分 `{cont_score}/100`）—— 建议立即全部止盈落袋！**\n"
                    f"• **会诊依据**：{'；'.join(notes)}\n"
                    f"• **决策逻辑**：下方承接增强，直接把 `+{max(entry-now, entry-tp1):.1f}` 美金利润装进口袋，系统恢复空仓等待下次机会！"
                )

        elif stage >= 1:
            trail_ref = (c5_cur["ma20"] + 1.0) if stage == 1 else (c5_cur["ma10"] + 1.0)
            proposed_sl = round(trail_ref, 2)
            if proposed_sl <= order["current_sl"] - 2.0 and proposed_sl > now + 1.5:
                order["current_sl"] = proposed_sl
                event_type = "TRAIL_SL_UP"
                event_msg = (
                    f"📉 **阶梯移动锁利下压**：空单正稳步向 TP{stage+1} 推进，请将移动止损进一步下调至 **`{order['current_sl']:.2f}`**"
                    f"（已锁死 `+{entry-order['current_sl']:.1f}` 美金利润），继续看 `{tp2 if stage==1 else tp3:.2f}`！"
                )

        else:
            if c5_closed["close"] > c15_cur["ma60"] + 0.8 and c5_cur["ma5"] > c5_cur["ma10"] > c5_cur["ma20"]:
                order_closed = True
                event_type = "STRUCT_EXIT"
                event_msg = f"⚠️ **持仓预警：5m 收盘实体收复 15m MA60 (`{c15_cur['ma60']:.2f}`) 且短均线金叉转多**，空头结构提前破坏，建议现价 `{now:.2f}` 主动离场！"
            elif (not order.get("be_moved")) and max_fav >= min(5.0, max(3.8, round(0.55 * risk, 2))) and now < entry - 1.5:
                order["be_moved"] = True
                order["current_sl"] = round(entry - 0.3, 2)
                event_type = "BE_MOVE"
                event_msg = (
                    f"🛡️ **推保本响铃：空单最低已探至 `{recent_low:.2f}`（浮盈 `+{max_fav:.1f}` 美金）**！"
                    f"请先将止损移至成本下方 **`{order['current_sl']:.2f}`** 锁死零风险，等待触及 TP1 (`{tp1:.2f}`) 时系统自动做冲关会诊！"
                )

    if (not order_closed) and age_hours >= 6.0:
        order_closed = True
        event_type = "TIMEOUT_CLOSE"
        event_msg = f"⏰ **持仓超时解锁**：`{entry:.2f}` 订单已运行满 6 小时，当前现价 `{now:.2f}`（浮盈 `{pnl_now:+.1f}` 美金），建议手动处理，系统重新开放新信号扫描。"

    stage_names = {0: f"第1阶段：冲击 TP1 ({tp1:.2f})", 1: f"第2阶段：已过TP1锁利，冲击 TP2 ({tp2:.2f})", 2: f"第3阶段：已过TP2锁大肉，冲击终极 TP3 ({tp3:.2f})"}
    stage_desc = stage_names.get(order.get("stage", 0), "")

    if direction == "LONG":
        health = f"🟢 {stage_desc} ｜ 5m稳守MA20上方，多头结构健康，按当前保护位 `{order['current_sl']:.2f}` 安心持有" if now >= c5_cur["ma20"] else f"🟡 {stage_desc} ｜ 短线回踩测试均线，严守保护位 `{order['current_sl']:.2f}`"
    else:
        health = f"🟢 {stage_desc} ｜ 5m压制在MA20下方，空头结构健康，按当前保护位 `{order['current_sl']:.2f}` 安心持有" if now <= c5_cur["ma20"] else f"🟡 {stage_desc} ｜ 短线反抽测试均线，严守保护位 `{order['current_sl']:.2f}`"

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
        "c5": c5_cur,
        "c15": c15_cur,
    }


# ==================== 核心模块 3：空仓寻猎态评估 (V3.0 80分熔断 + 真突破) ====================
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
        tp3 = round(now + risk * 3.4, 2)
        plan = {
            "dir_cn": "做多 (顺势多)",
            "entry": f"{now:.2f} 附近",
            "sl": f"{sl:.2f} (风险 {risk:.1f} 美金)",
            "tp1": f"{tp1:.2f} (到位自动会诊决定落袋或冲TP2)",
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
            "entry_bar_time": m5[-1]["time"],
            "last_checked_bar_time": m5[-1]["time"],
            "be_moved": False,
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
        tp3 = round(now - risk * 3.4, 2)
        plan = {
            "dir_cn": "做空 (顺势空)",
            "entry": f"{now:.2f} 附近",
            "sl": f"{sl:.2f} (风险 {risk:.1f} 美金)",
            "tp1": f"{tp1:.2f} (到位自动会诊决定落袋或冲TP2)",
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
            "entry_bar_time": m5[-1]["time"],
            "last_checked_bar_time": m5[-1]["time"],
            "be_moved": False,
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


# ==================== 飞书卡片推送 ====================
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
            title = f"🚀 黄金(XAUUSD) 止盈位动能强劲·继续格局冲刺 | 现价 {now:.2f}"
        elif ev in ("TP1_TAKE_PROFIT", "TP2_TAKE_PROFIT", "TP3_FINAL_WIN"):
            header_color = "green"
            title = f"💰 黄金(XAUUSD) 止盈收官响铃 | 现价 {now:.2f}"
        elif ev in ("BE_MOVE", "TRAIL_SL_UP", "TRAILING_STOP_WIN"):
            header_color = "wathet"
            title = f"🛡️ 黄金(XAUUSD) 阶梯移动锁利提醒 | 现价 {now:.2f}"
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
            f"**最新保护止损**：**`{order['current_sl']:.2f}`** ｜ **阶梯目标 TP1 / TP2 / TP3**：`{order['tp1_price']:.2f}` → `{order['tp2_price']:.2f}` → `{order['tp3_price']:.2f}`",
            f"**5m EXPMA**：`{c5['ma5']} / {c5['ma10']} / {c5['ma20']} / {c5['ma60']}` ｜ MACD：`{c5['macd']}`",
        ]
        if res["event_msg"]:
            body_lines.append(f"\n**🔔 核心操作指令**：\n{res['event_msg']}")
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
            show_reset_btn = True
            p = res["plan"]
            body_lines.append(
                f"\n**🎯 新单执行计划（已建档开启 TP1→TP2→TP3 全自动动态追踪）**：\n"
                f"• **顺势方向**：**{p['dir_cn']}**\n"
                f"• **进场参考**：`{p['entry']}`（下单时只设初始止损，**先别挂死TP1全平限价单**！）\n"
                f"• **初始止损**：`{p['sl']}`\n"
                f"• **阶梯目标**：TP1 `{p['tp1']}` ➡️ TP2 `{p['tp2']}` ➡️ TP3 `{p['tp3']}`（`{p['rr']}`）\n"
                f"• **动态追踪说明**：价格到达 TP1 / TP2 时系统将自动会诊当下动能——若动能衰竭喊你落袋，若动能强劲则给你上移锁利止损继续格局吃大肉！"
            )
        else:
            body_lines.append(f"\n**🛑 空仓指令**：当前无在场订单，且新开仓评分未满80分、未破箱体，继续空仓等待右侧机会。")

    elements = [{"tag": "markdown", "content": "\n".join(body_lines)}]
    if show_reset_btn:
        elements.extend([
            {"tag": "hr"},
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {
                            "tag": "plain_text",
                            "content": "🔄 没做这单 / 已平仓（点此跳转重置）",
                        },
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
            "header": {
                "template": header_color,
                "title": {"tag": "plain_text", "content": title},
            },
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


def main():
    parser = argparse.ArgumentParser(description="XAUUSD 15m V5.0 Dynamic TP1/TP2/TP3 Trailing Cloud Engine")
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

    if state.get("active_order"):
        res = track_active_order(state["active_order"], data)
        print(
            f"[{now_bjt.strftime('%Y-%m-%d %H:%M:%S')} BJT] [持仓追踪 stage={res['order'].get('stage',0)}] "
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
            print("飞书持仓追踪推送成功:", resp)
        else:
            print("在场订单健康持有中，未触发新阶段节点，保持静默不打扰。")
        return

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
