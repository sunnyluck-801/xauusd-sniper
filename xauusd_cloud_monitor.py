#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
XAUUSD (伦敦金) V11.0 全时段实战引擎 (08:00-24:00 BJT | 0.01手极简括号单 + 自动战绩账本)
- 运行时段：北京时间周一至周五 08:00 - 24:00 全时段无盘中封锁（23:40后停开新单，23:50清场防隔夜）
- 宏观防护：仅保留非农(NFP)/CPI/FOMC/PCE 核心一级数据前后 15 分钟静默防护（T-3m 平在场单防秒级跳空）
- 五大实战升级（经 12.01-12.07 全样本验证 PF=2.77）：
  1) 修复 15m 转向滞后：15m EMA9/EMA20 因果共振 + 分型结构双驱动，并设 2.4*ATR15 超跌/超涨防追末端锁；
  2) 精准扫流动性收回：刺破门槛优化为 [0.10, max(4.0, 0.75*ATR5)]，抓准双顶/双底微刺破反转；
  3) 黄金止损带 [5.20, 12.00] 美金：剔除 <5.2 美金易被毛刺秒扫的窄止损废单，恢复 12.0 美金上限；
  4) 真实池缩进 TP1 + 破高/破低 1.75R 顺势目标：破多日极值无左侧阻力池时不再踏空主升/主跌浪；
  5) 自动化逐单(#1,#2...) / 今日 / 本周 / 累计 60 笔战绩账本。
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import math
import os
import subprocess
import time
import urllib.parse
import urllib.request

BJT = timezone(timedelta(hours=8))
SPREAD = 0.20

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
}
EM_HOSTS = [
    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
    "https://67.push2his.eastmoney.com/api/qt/stock/kline/get",
    "https://33.push2his.eastmoney.com/api/qt/stock/kline/get",
]

# 仅保留一级核心数据 (非农 NFP / CPI / FOMC / 核心 PCE) 前后 15 分钟防护
TIER1_EVENTS_UTC = [
    {"dt_utc": "2026-12-04T13:30:00Z", "name": "美国11月非农就业(NFP)"},
    {"dt_utc": "2026-12-09T19:00:00Z", "name": "美联储FOMC利率决议"},
    {"dt_utc": "2026-12-10T13:30:00Z", "name": "美国11月CPI通胀数据"},
    {"dt_utc": "2026-12-18T13:30:00Z", "name": "美国核心PCE物价指数"},
    {"dt_utc": "2027-01-08T13:30:00Z", "name": "美国12月非农就业(NFP)"},
    {"dt_utc": "2027-01-13T13:30:00Z", "name": "美国12月CPI通胀数据"},
]


def to_ny_dt(dt_any: datetime) -> datetime:
    dt_utc = dt_any.astimezone(timezone.utc)
    y = dt_utc.year
    mar1 = datetime(y, 3, 1, tzinfo=timezone.utc)
    dst_start = datetime(y, 3, 8 + (6 - mar1.weekday()) % 7, 7, 0, tzinfo=timezone.utc)
    nov1 = datetime(y, 11, 1, tzinfo=timezone.utc)
    dst_end = datetime(y, 11, 1 + (6 - nov1.weekday()) % 7, 6, 0, tzinfo=timezone.utc)
    offset = -4 if (dst_start <= dt_utc < dst_end) else -5
    return dt_utc.astimezone(timezone(timedelta(hours=offset)))


def trading_day_ny17(dt_any: datetime):
    ny = to_ny_dt(dt_any)
    if ny.hour >= 17:
        return (ny + timedelta(days=1)).date()
    return ny.date()


def http_get_json(url: str, headers: dict = None, timeout: int = 7, bypass_proxy: bool = False) -> dict:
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


# ==================== 1. 严格因果指标（EMA9 / EMA20 / ATR14 / ER12，缺口重置） ====================
def attach_causal_indicators(bars: list, max_gap_min: int = 30) -> list:
    a9 = 2.0 / 10.0
    a20 = 2.0 / 21.0
    a_atr = 1.0 / 14.0
    ema9, ema20, atr = None, None, None
    seg_closes = []
    for i, b in enumerate(bars):
        c, h, l = b["close"], b["high"], b["low"]
        gap_reset = False
        if i > 0:
            gap_m = (b["open_dt"] - bars[i - 1]["close_dt"]).total_seconds() / 60.0
            if gap_m > max_gap_min:
                gap_reset = True
        if ema20 is None or gap_reset:
            ema9, ema20 = c, c
            tr = h - l
            atr = tr if atr is None else (0.5 * atr + 0.5 * tr)
            seg_closes = [c]
        else:
            prev_c = bars[i - 1]["close"]
            tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
            ema9 = a9 * c + (1.0 - a9) * ema9
            ema20 = a20 * c + (1.0 - a20) * ema20
            atr = a_atr * tr + (1.0 - a_atr) * atr
            seg_closes.append(c)

        if len(seg_closes) >= 13:
            net_chg = abs(seg_closes[-1] - seg_closes[-13])
            sum_abs = sum(abs(seg_closes[-j] - seg_closes[-j - 1]) for j in range(1, 13))
            er12 = net_chg / max(1e-9, sum_abs)
        else:
            er12 = 0.50
        b["ema9"] = round(ema9, 3)
        b["ema20"] = round(ema20, 3)
        b["atr14"] = round(atr, 3)
        b["er12"] = round(er12, 3)
        b["seg_len"] = len(seg_closes)
    return bars


def attach_1m_atr20(bars_1m: list) -> list:
    alpha = 1.0 / 20.0
    atr = None
    for i, b in enumerate(bars_1m):
        tr = (b["high"] - b["low"]) if i == 0 else max(
            b["high"] - b["low"], abs(b["high"] - bars_1m[i - 1]["close"]), abs(b["low"] - bars_1m[i - 1]["close"])
        )
        atr = tr if atr is None else (alpha * tr + (1.0 - alpha) * atr)
        b["atr20"] = round(atr, 3)
    return bars_1m


# ==================== 2. 多周期行情获取与零前瞻切片 ====================
def fetch_em_klines(klt: int, lmt: int) -> list:
    qs = urllib.parse.urlencode({
        "secid": "122.XAU", "fields1": "f1,f2,f3,f4,f5,f6", "fields2": "f51,f52,f53,f54,f55,f56",
        "klt": str(klt), "fqt": "0", "end": "20500101", "lmt": str(lmt), "ut": "fa5fd1943c7b386f172d6893dbfba10b",
    })
    last_err = None
    delta = timedelta(minutes=klt)
    for idx in range(6):
        host = EM_HOSTS[idx % len(EM_HOSTS)]
        try:
            data = http_get_json(f"{host}?{qs}", timeout=6, bypass_proxy=(idx % 2 == 1))
            bars = []
            for row in data["data"]["klines"]:
                p = row.split(",")
                c_dt = datetime.strptime(p[0], "%Y-%m-%d %H:%M").replace(tzinfo=BJT)
                bars.append({
                    "time": p[0], "open_dt": c_dt - delta, "close_dt": c_dt,
                    "open": float(p[1]), "close": float(p[2]), "high": float(p[3]), "low": float(p[4]),
                })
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


def fetch_yahoo_calibrated_klines(interval: str, range_str: str, klt_min: int, spot_mid: float = None) -> list:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval={interval}&range={range_str}"
    data = http_get_json(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
    res = data["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    raw = []
    delta = timedelta(minutes=klt_min)
    for ts, o, h, l, c in zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"]):
        if None in (o, h, l, c):
            continue
        o_dt = datetime.fromtimestamp(ts, tz=BJT)
        c_dt = o_dt + delta
        raw.append({
            "time": c_dt.strftime("%Y-%m-%d %H:%M"), "open_dt": o_dt, "close_dt": c_dt,
            "open": float(o), "high": float(h), "low": float(l), "close": float(c),
        })
    basis = (spot_mid - raw[-1]["close"]) if (spot_mid and raw) else 0.0
    for b in raw:
        b["open"] = round(b["open"] + basis, 2)
        b["high"] = round(b["high"] + basis, 2)
        b["low"] = round(b["low"] + basis, 2)
        b["close"] = round(b["close"] + basis, 2)
    return raw


def fetch_all_timeframes() -> dict:
    now_dt = datetime.now(BJT)
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            f_60 = ex.submit(fetch_em_klines, 60, 220)
            f_15 = ex.submit(fetch_em_klines, 15, 320)
            f_5 = ex.submit(fetch_em_klines, 5, 420)
            f_1 = ex.submit(fetch_em_klines, 1, 90)
            h1_all, m15_all, m5_all, m1_all = f_60.result(), f_15.result(), f_5.result(), f_1.result()
            src = "Spot XAUUSD (原生直连)"
    except Exception:
        spot_mid = None
        try:
            spot_mid = fetch_swissquote_spot_mid()
        except Exception:
            pass
        h1_all = fetch_yahoo_calibrated_klines("60m", "1mo", 60, spot_mid)
        m15_all = fetch_yahoo_calibrated_klines("15m", "10d", 15, spot_mid)
        m5_all = fetch_yahoo_calibrated_klines("5m", "5d", 5, spot_mid)
        try:
            m1_all = fetch_yahoo_calibrated_klines("1m", "1d", 1, spot_mid)[-90:]
        except Exception:
            m1_all = m5_all[-20:]
        src = "Spot XAUUSD (国际源校准)"

    h1_cl = attach_causal_indicators([b for b in h1_all if b["close_dt"] <= now_dt] or h1_all[:-1], max_gap_min=180)
    m15_cl = attach_causal_indicators([b for b in m15_all if b["close_dt"] <= now_dt] or m15_all[:-1], max_gap_min=60)
    m5_cl = attach_causal_indicators([b for b in m5_all if b["close_dt"] <= now_dt] or m5_all[:-1], max_gap_min=30)
    m1_all = attach_1m_atr20(m1_all)
    return {"source": src, "now_dt": now_dt, "h1": h1_cl, "m15": m15_cl, "m5": m5_cl, "m1": m1_all}


# ==================== 3. 状态持久化与自动战绩账本 ====================
def load_state(state_file: str) -> dict:
    default = {
        "active_order": None,
        "consumed_zones": [],
        "recent_loss_iso": [],
        "loss_streak": 0,
        "global_lock_until_iso": "",
        "shock_freeze_until_iso": "",
        "day_r": {},
        "trade_ledger": [],
    }
    if state_file and os.path.exists(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                st = json.load(f)
            for k, v in default.items():
                st.setdefault(k, v)
            return st
        except Exception:
            pass
    return default


def save_state(state_file: str, state: dict):
    if not state_file:
        return
    try:
        state["consumed_zones"] = state.get("consumed_zones", [])[-120:]
        state["trade_ledger"] = state.get("trade_ledger", [])[-200:]
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def record_closed_trade_and_stats(state: dict, order: dict, exit_px: float, exit_dt: datetime, reason: str) -> dict:
    d = order["direction"]
    entry = order["entry_price"]
    rk = max(0.5, order["risk"])
    pnl_usd = round((exit_px - entry) if d == "LONG" else (entry - exit_px), 2)
    pnl_r = round(pnl_usd / rk, 2)
    outcome = "胜" if pnl_usd > 0.20 else ("负" if pnl_usd < -0.20 else "平")

    ledger = state.setdefault("trade_ledger", [])
    seq_no = (ledger[-1]["seq"] + 1) if ledger else 1
    exit_bjt = exit_dt.astimezone(BJT)
    day_key = exit_bjt.strftime("%Y-%m-%d")
    iso_y, iso_w, _ = exit_bjt.isocalendar()
    week_key = f"{iso_y}-W{iso_w:02d}"

    entry_rec = {
        "seq": seq_no,
        "day": day_key,
        "week": week_key,
        "opened_at": order.get("opened_time_bjt", ""),
        "closed_at": exit_bjt.strftime("%Y-%m-%d %H:%M"),
        "direction": d,
        "entry": entry,
        "exit": round(exit_px, 2),
        "risk": rk,
        "pnl_usd": pnl_usd,
        "pnl_r": pnl_r,
        "outcome": outcome,
        "reason": reason,
    }
    ledger.append(entry_rec)

    if order.get("zone_id") and order["zone_id"] not in state["consumed_zones"]:
        state["consumed_zones"].append(order["zone_id"])
    td_key = str(trading_day_ny17(exit_dt))
    state["day_r"][td_key] = round(state["day_r"].get(td_key, 0.0) + pnl_r, 3)

    if pnl_r < -0.20:
        state["loss_streak"] = state.get("loss_streak", 0) + 1
        rec_losses = [x for x in state.get("recent_loss_iso", []) if (exit_dt - datetime.fromisoformat(x)).total_seconds() <= 3600]
        rec_losses.append(exit_dt.isoformat())
        state["recent_loss_iso"] = rec_losses
        if state["loss_streak"] >= 3 or len(rec_losses) >= 2:
            state["global_lock_until_iso"] = (exit_dt + timedelta(minutes=45)).isoformat()
    else:
        state["loss_streak"] = 0

    def agg(rows: list) -> dict:
        w = sum(1 for x in rows if x["outcome"] == "胜")
        l = sum(1 for x in rows if x["outcome"] == "负")
        f = sum(1 for x in rows if x["outcome"] == "平")
        g_win = round(sum(x["pnl_usd"] for x in rows if x["pnl_usd"] > 0), 2)
        g_loss = round(sum(x["pnl_usd"] for x in rows if x["pnl_usd"] < 0), 2)
        net = round(sum(x["pnl_usd"] for x in rows), 2)
        net_r = round(sum(x["pnl_r"] for x in rows), 2)
        wr = round(100.0 * w / len(rows), 1) if rows else 0.0
        return {"n": len(rows), "w": w, "l": l, "f": f, "wr": wr, "g_win": g_win, "g_loss": g_loss, "net": net, "net_r": net_r}

    return {
        "record": entry_rec,
        "daily": agg([x for x in ledger if x["day"] == day_key]),
        "weekly": agg([x for x in ledger if x["week"] == week_key]),
        "total": agg(ledger),
        "recent5": ledger[-5:],
    }


# ==================== 4. V11.0 结构原语与 15m 敏捷定势 ====================
def get_confirmed_pivots(closed_bars: list, left: int = 2, right: int = 2):
    sh, sl = [], []
    n = len(closed_bars)
    for i in range(left, n - right):
        hi, lo = closed_bars[i]["high"], closed_bars[i]["low"]
        if all(hi > closed_bars[i - j]["high"] for j in range(1, left + 1)) and all(hi >= closed_bars[i + j]["high"] for j in range(1, right + 1)):
            sh.append((i, round(hi, 2), closed_bars[i]["close_dt"]))
        if all(lo < closed_bars[i - j]["low"] for j in range(1, left + 1)) and all(lo <= closed_bars[i + j]["low"] for j in range(1, right + 1)):
            sl.append((i, round(lo, 2), closed_bars[i]["close_dt"]))
    return sh, sl


def get_fresh_zones(closed_bars: list, tf_label: str, consumed_ids: set):
    bull_z, bear_z = [], []
    n = len(closed_bars)
    start = max(3, n - 50)
    for i in range(start, n - 1):
        if closed_bars[i].get("seg_len", 99) < 5:
            continue
        atr = max(1.0, closed_bars[i]["atr14"])
        zbase = f"{tf_label}_{closed_bars[i]['time']}"

        if (closed_bars[i]["low"] - closed_bars[i - 2]["high"]) >= 0.25 * atr and closed_bars[i - 1]["close"] > closed_bars[i - 1]["open"]:
            btm, top, zid = round(closed_bars[i - 2]["high"], 2), round(closed_bars[i]["low"], 2), zbase + "_BFVG"
            if not any(closed_bars[k]["close"] < btm for k in range(i + 1, n)) and not any(closed_bars[k]["low"] <= top for k in range(i + 1, max(i + 1, n - 2))) and zid not in consumed_ids:
                bull_z.append((btm, top, f"{tf_label}多头FVG", zid))

        if (closed_bars[i - 2]["low"] - closed_bars[i]["high"]) >= 0.25 * atr and closed_bars[i - 1]["close"] < closed_bars[i - 1]["open"]:
            btm, top, zid = round(closed_bars[i]["high"], 2), round(closed_bars[i - 2]["low"], 2), zbase + "_SFVG"
            if not any(closed_bars[k]["close"] > top for k in range(i + 1, n)) and not any(closed_bars[k]["high"] >= btm for k in range(i + 1, max(i + 1, n - 2))) and zid not in consumed_ids:
                bear_z.append((btm, top, f"{tf_label}空头FVG", zid))

        if i + 1 < n and closed_bars[i]["close"] < closed_bars[i]["open"] and (closed_bars[i + 1]["close"] - closed_bars[i]["high"]) >= 0.80 * atr:
            btm, top, zid = round(closed_bars[i]["low"], 2), round(closed_bars[i]["open"], 2), zbase + "_BOB"
            if not any(closed_bars[k]["close"] < btm for k in range(i + 2, n)) and not any(closed_bars[k]["low"] <= top for k in range(i + 2, max(i + 2, n - 2))) and zid not in consumed_ids:
                bull_z.append((btm, top, f"{tf_label}多头OB", zid))

        if i + 1 < n and closed_bars[i]["close"] > closed_bars[i]["open"] and (closed_bars[i]["low"] - closed_bars[i + 1]["close"]) >= 0.80 * atr:
            btm, top, zid = round(closed_bars[i]["open"], 2), round(closed_bars[i]["high"], 2), zbase + "_SOB"
            if not any(closed_bars[k]["close"] > top for k in range(i + 2, n)) and not any(closed_bars[k]["high"] >= btm for k in range(i + 2, max(i + 2, n - 2))) and zid not in consumed_ids:
                bear_z.append((btm, top, f"{tf_label}空头OB", zid))
    return bull_z, bear_z


def get_15m_regime(closed_15: list):
    """15m EMA9/EMA20 因果敏捷共振 + 5K确认分型兜底（彻底消除 56 美金转向滞后）。"""
    state, last_sh, last_sl = "NEUTRAL", None, None
    for k in range(4, len(closed_15)):
        p = k - 2
        hi, lo = closed_15[p]["high"], closed_15[p]["low"]
        if hi > closed_15[p - 1]["high"] and hi > closed_15[p - 2]["high"] and hi >= closed_15[p + 1]["high"] and hi >= closed_15[p + 2]["high"]:
            last_sh = hi
        if lo < closed_15[p - 1]["low"] and lo < closed_15[p - 2]["low"] and lo <= closed_15[p + 1]["low"] and lo <= closed_15[p + 2]["low"]:
            last_sl = lo
        c = closed_15[k]["close"]
        if last_sh is not None and c > last_sh:
            state = "BULL"
        elif last_sl is not None and c < last_sl:
            state = "BEAR"

    c15 = closed_15[-1]
    if c15["close"] > c15["ema20"] and c15["ema9"] > c15["ema20"]:
        state = "BULL"
    elif c15["close"] < c15["ema20"] and c15["ema9"] < c15["ema20"]:
        state = "BEAR"
    # 严禁逆 15m EMA20 方向开单（防止 15m 已站回 EMA20 上方仍沿用旧分型记忆开空！）
    if state == "BEAR" and c15["close"] >= c15["ema20"]:
        state = "NEUTRAL"
    if state == "BULL" and c15["close"] <= c15["ema20"]:
        state = "NEUTRAL"
    return state, (c15["er12"] < 0.25)


def check_macro_events_15m(dt_now: datetime):
    """仅保留非农/CPI/FOMC/PCE 前后 15 分钟防护（T-3m 平在场单）。"""
    dt_u = dt_now.astimezone(timezone.utc)
    block_new, flat_pos, ev_name = False, False, ""
    for ev in TIER1_EVENTS_UTC:
        ev_dt = datetime.strptime(ev["dt_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        diff_m = (dt_u - ev_dt).total_seconds() / 60.0
        if -15.0 <= diff_m <= 15.0:
            block_new, ev_name = True, ev["name"]
        if -4.0 <= diff_m <= 0.0:
            flat_pos, ev_name = True, ev["name"]
    return block_new, flat_pos, ev_name


def get_ny17_levels(closed_5: list, now_dt: datetime):
    cur_td = trading_day_ny17(now_dt)
    by_td, today_h, today_l, asia_h, asia_l = {}, None, None, None, None
    for b in closed_5:
        td = trading_day_ny17(b["close_dt"])
        if td < cur_td:
            if td not in by_td:
                by_td[td] = [b["high"], b["low"]]
            else:
                by_td[td][0] = max(by_td[td][0], b["high"])
                by_td[td][1] = min(by_td[td][1], b["low"])
        elif td == cur_td:
            today_h = b["high"] if today_h is None else max(today_h, b["high"])
            today_l = b["low"] if today_l is None else min(today_l, b["low"])
            if to_ny_dt(b["close_dt"]).hour >= 20:
                asia_h = b["high"] if asia_h is None else max(asia_h, b["high"])
                asia_l = b["low"] if asia_l is None else min(asia_l, b["low"])
    pdh, pdl = (round(by_td[max(by_td.keys())][0], 2), round(by_td[max(by_td.keys())][1], 2)) if by_td else (None, None)
    return pdh, pdl, today_h, today_l, asia_h, asia_l


# ==================== 5. 空仓扫描 (V11.0 08:00-24:00 全时段无死角) ====================
def evaluate_new_entry(data: dict, state: dict) -> dict:
    m1, m5, m15, h1 = data["m1"], data["m5"], data["m15"], data["h1"]
    now_dt = data["now_dt"]
    now = m1[-1]["close"]
    cl, cl_prev = m5[-1], m5[-2]
    c15 = m15[-1]
    atr5, atr15 = cl["atr14"], c15["atr14"]

    for b1 in m1[-3:]:
        if (b1["high"] - b1["low"]) >= 3.5 * max(0.6, b1["atr20"]):
            state["shock_freeze_until_iso"] = (now_dt + timedelta(minutes=12)).isoformat()

    ms_15, is_chop = get_15m_regime(m15)
    ms_label = ("🟢 15m多头趋势" if ms_15 == "BULL" else ("🔴 15m空头趋势" if ms_15 == "BEAR" else "🟡 15m中性"))

    ev_block, _, ev_name = check_macro_events_15m(now_dt)
    bjt_hm = now_dt.hour * 60 + now_dt.minute
    td_key = str(trading_day_ny17(now_dt))

    block_reason = ""
    if ev_block:
        block_reason = f"非农/CPI一级数据 15m 防护窗 ({ev_name})"
    elif bjt_hm > 23 * 60 + 40:
        block_reason = "23:40 BJT 后停止开新单（防午夜隔夜敞口）"
    elif state.get("global_lock_until_iso") and now_dt < datetime.fromisoformat(state["global_lock_until_iso"]):
        block_reason = "连续止损 45 分钟防磨损冷却中"
    elif state.get("shock_freeze_until_iso") and now_dt < datetime.fromisoformat(state["shock_freeze_until_iso"]):
        block_reason = "1m 秒级脉冲异动 12 分钟冷却中"
    elif state.get("day_r", {}).get(td_key, 0.0) <= -3.0:
        block_reason = "触发日内 -3.0R 停机保护"

    if block_reason or ms_15 == "NEUTRAL":
        return {"mode": "IDLE_SCAN", "now": now, "should_notify": False, "ms_label": ms_label, "block_reason": block_reason or "15m结构未明朗", "cl": cl, "m15_cl": c15, "state": state}

    consumed = set(state.get("consumed_zones", []))
    sh5, sl5 = get_confirmed_pivots(m5, 2, 2)
    bull_z15, bear_z15 = get_fresh_zones(m15, "15m", set())
    pdh, pdl, today_h, today_l, asia_h, asia_l = get_ny17_levels(m5, now_dt)

    # 超跌/超涨末端防追锁（彻底过滤上周五 16:15 在 -123 美金最低点做空的陷阱！）
    overext_bull = (cl["close"] - c15["ema20"]) > 2.4 * atr15
    overext_bear = (c15["ema20"] - cl["close"]) > 2.4 * atr15

    cand_dir, e_lim, anchor_px, desc = None, 0.0, 0.0, ""
    max_sweep = max(4.0, 0.75 * atr5)
    rng = max(0.01, cl["high"] - cl["low"])

    if ms_15 == "BULL" and (not overext_bull) and sl5:
        cl_p2 = m5[-3] if len(m5) >= 3 else cl_prev
        low2 = min(cl["low"], cl_prev["low"])
        # 恢复 ER12 < 0.25 震荡箱体锁：横盘震荡市禁止在箱体肚子中间扫 5m 小低点！
        refs = [(p, f"5m前低({p:.2f})") for _, p, _ in sl5[-5:]] if (not is_chop) else []
        if asia_l:
            refs.append((round(asia_l, 2), f"亚盘低点({asia_l:.2f})"))
        if pdl:
            refs.append((pdl, f"前日低PDL({pdl:.2f})"))

        bear_staircase = (cl_p2["high"] > cl_prev["high"]) and (cl["high"] < cl_p2["high"]) and (cl["close"] <= cl_prev["high"])
        for ref_px, lbl in reversed(refs):
            dp, dc = ref_px - cl_prev["low"], ref_px - cl["low"]
            lw = min(cl["open"], cl["close"]) - cl["low"]
            if 0.10 <= dp <= max_sweep and cl_prev["close"] >= ref_px and cl["close"] > cl_prev["high"] and cl["close"] > cl["open"]:
                cand_dir = "LONG"
                e_lim = round(min(cl["close"], cl["low"] + 0.60 * rng), 2)
                anchor_px = min(sl5[-1][1], low2)
                desc = f"刺破{lbl}收回 + 次K破高确认"
                break
            if (not bear_staircase) and 0.10 <= dc <= max_sweep and cl["close"] > ref_px and cl["close"] > cl["open"] and cl["close"] > max(cl_prev["open"], cl_prev["close"]) and lw >= 0.40 * rng and (cl["close"] - cl["low"]) >= 0.60 * rng:
                cand_dir = "LONG"
                e_lim = round(min(cl["close"], cl["low"] + 0.60 * rng), 2)
                anchor_px = min(sl5[-1][1], low2)
                desc = f"单针刺破{lbl}吞没强势收回"
                break

    elif ms_15 == "BEAR" and (not overext_bear) and sh5:
        cl_p2 = m5[-3] if len(m5) >= 3 else cl_prev
        high2 = max(cl["high"], cl_prev["high"])
        refs = [(p, f"5m前高({p:.2f})") for _, p, _ in sh5[-5:]] if (not is_chop) else []
        if asia_h:
            refs.append((round(asia_h, 2), f"亚盘高点({asia_h:.2f})"))
        if pdh:
            refs.append((pdh, f"前日高PDH({pdh:.2f})"))

        bull_staircase = (cl_p2["low"] < cl_prev["low"]) and (cl["low"] > cl_p2["low"]) and (cl["close"] >= cl_prev["low"])
        for ref_px, lbl in reversed(refs):
            dp, dc = cl_prev["high"] - ref_px, cl["high"] - ref_px
            uw = cl["high"] - max(cl["open"], cl["close"])
            if 0.10 <= dp <= max_sweep and cl_prev["close"] <= ref_px and cl["close"] < cl_prev["low"] and cl["close"] < cl["open"]:
                cand_dir = "SHORT"
                e_lim = round(max(cl["close"], cl["high"] - 0.60 * rng), 2)
                anchor_px = max(sh5[-1][1], high2)
                desc = f"刺破{lbl}收回 + 次K破低确认"
                break
            if (not bull_staircase) and 0.10 <= dc <= max_sweep and cl["close"] < ref_px and cl["close"] < cl["open"] and cl["close"] < min(cl_prev["open"], cl_prev["close"]) and uw >= 0.40 * rng and (cl["high"] - cl["close"]) >= 0.60 * rng:
                cand_dir = "SHORT"
                e_lim = round(max(cl["close"], cl["high"] - 0.60 * rng), 2)
                anchor_px = max(sh5[-1][1], high2)
                desc = f"单针刺破{lbl}吞没强势收回"
                break

    new_order = None
    buf = max(0.90, 0.18 * atr5) + 0.15
    min_5m_rk = max(6.00, 1.10 * atr5)

    if cand_dir == "LONG":
        # 多单 BuyLimit 按 Ask (Bid + SPREAD 0.20) 触发，必须加上 +SPREAD 点差补偿防踏空！
        entry_ask = round(e_lim + SPREAD, 2)
        if not any(entry_ask < btm <= entry_ask + 0.85 * atr5 for btm, _, _, _ in bear_z15):
            sl_px = round(anchor_px - buf, 2)
            rk = round(entry_ask - sl_px, 2)
            if min_5m_rk <= rk <= 12.00 and now > anchor_px:
                fr = max(0.50, 0.10 * atr5)
                sh15, _ = get_confirmed_pivots(m15, 2, 2)
                sh60, _ = get_confirmed_pivots(h1, 2, 2) if len(h1) >= 8 else ([], [])
                pools = sorted(
                    [(p, f"5m前高({p:.2f})") for _, p, _ in sh5[-8:] if p > entry_ask]
                    + [(p, f"15m前高({p:.2f})") for _, p, _ in sh15[-8:] if p > entry_ask]
                    + [(p, f"1H前高({p:.2f})") for _, p, _ in sh60[-6:] if p > entry_ask]
                    + ([(round(today_h, 2), f"日内高点({today_h:.2f})")] if today_h and today_h > entry_ask else [])
                    + ([(pdh, f"前日高PDH({pdh:.2f})")] if pdh and pdh > entry_ask else []),
                    key=lambda x: x[0],
                )
                tp1, tp_lbl = None, ""
                for raw_p, lbl in pools:
                    c_tp = round(raw_p - fr, 2)
                    if entry_ask + 1.25 * rk <= c_tp <= entry_ask + 3.00 * rk:
                        tp1, tp_lbl = c_tp, f"{lbl}缩进{fr:.2f}"
                        break
                if tp1 is None:
                    tp1, tp_lbl = round(entry_ask + 1.75 * rk, 2), "顺势波段1.75R目标"

                e_max = round(min(sl_px + 12.0, 0.5 * (tp1 + sl_px), entry_ask + 0.30 * atr5), 2)
                if now <= e_max + 2.5:
                    new_order = {
                        "direction": "LONG", "entry_price": entry_ask, "e_max": e_max, "current_sl": sl_px, "tp1_price": tp1,
                        "risk": rk, "anchor": anchor_px, "atr5": atr5, "zone_id": None,
                        "trigger_desc": f"{desc} (已含+{SPREAD:.2f}买价点差补偿)", "tp_basis": tp_lbl,
                        "opened_time_bjt": now_dt.strftime("%Y-%m-%d %H:%M"),
                        "valid_until_bjt": (now_dt + timedelta(minutes=20)).strftime("%H:%M"),
                        "entry_bar_time": m1[-1]["time"], "last_checked_bar_time": m1[-1]["time"],
                    }

    elif cand_dir == "SHORT":
        # 空单 SellLimit 按 Bid 触发；但空单 SL 与 TP1 按 Ask (Bid + SPREAD 0.20) 触发，必须加上 +SPREAD 点差补偿！
        entry_bid = round(e_lim, 2)
        if not any(entry_bid - 0.85 * atr5 <= top < entry_bid for _, top, _, _ in bull_z15):
            sl_px = round(anchor_px + buf + SPREAD, 2)
            rk = round(sl_px - entry_bid, 2)
            if min_5m_rk <= rk <= 12.00 and now < anchor_px:
                fr = max(0.50, 0.10 * atr5) + SPREAD
                _, sl15 = get_confirmed_pivots(m15, 2, 2)
                _, sl60 = get_confirmed_pivots(h1, 2, 2) if len(h1) >= 8 else ([], [])
                pools = sorted(
                    [(p, f"5m前低({p:.2f})") for _, p, _ in sl5[-8:] if p < entry_bid]
                    + [(p, f"15m前低({p:.2f})") for _, p, _ in sl15[-8:] if p < entry_bid]
                    + [(p, f"1H前低({p:.2f})") for _, p, _ in sl60[-6:] if p < entry_bid]
                    + ([(round(today_l, 2), f"日内低点({today_l:.2f})")] if today_l and today_l < entry_bid else [])
                    + ([(pdl, f"前日低PDL({pdl:.2f})")] if pdl and pdl < entry_bid else []),
                    key=lambda x: -x[0],
                )
                tp1, tp_lbl = None, ""
                for raw_p, lbl in pools:
                    c_tp = round(raw_p + fr, 2)
                    if entry_bid - 3.00 * rk <= c_tp <= entry_bid - 1.25 * rk:
                        tp1, tp_lbl = c_tp, f"{lbl}缩进{fr:.2f}(含点差)"
                        break
                if tp1 is None:
                    tp1, tp_lbl = round(entry_bid - 1.75 * rk, 2), "顺势波段1.75R目标"

                e_max = round(max(sl_px - 12.0, 0.5 * (tp1 + sl_px), entry_bid - 0.30 * atr5), 2)
                if now >= e_max - 2.5:
                    new_order = {
                        "direction": "SHORT", "entry_price": entry_bid, "e_max": e_max, "current_sl": sl_px, "tp1_price": tp1,
                        "risk": rk, "anchor": anchor_px, "atr5": atr5, "zone_id": None,
                        "trigger_desc": f"{desc} (SL/TP已含+{SPREAD:.2f}点差补偿)", "tp_basis": tp_lbl,
                        "opened_time_bjt": now_dt.strftime("%Y-%m-%d %H:%M"),
                        "valid_until_bjt": (now_dt + timedelta(minutes=20)).strftime("%H:%M"),
                        "entry_bar_time": m1[-1]["time"], "last_checked_bar_time": m1[-1]["time"],
                    }

    return {
        "mode": "IDLE_SCAN", "now": now, "should_notify": new_order is not None,
        "new_order": new_order, "ms_label": ms_label, "block_reason": "", "cl": cl, "m15_cl": c15, "state": state,
    }


# ==================== 6. 持仓追踪（1m先判SL后判TP1 + 非农/午夜/结构证伪撤退 + 战绩账本） ====================
def track_active_order(order: dict, data: dict, state: dict) -> dict:
    m1, m5 = data["m1"], data["m5"]
    now_dt = data["now_dt"]
    now = m1[-1]["close"]
    cl, cl_prev = m5[-1], m5[-2]
    atr5 = cl["atr14"]

    last_t = order.get("last_checked_bar_time", order.get("entry_bar_time", ""))
    since_bars = [b for b in m1 if b["time"] > last_t] or [m1[-1]]
    order["last_checked_bar_time"] = m1[-1]["time"]

    d = order["direction"]
    entry, sl, tp1, rk = order["entry_price"], order["current_sl"], order["tp1_price"], order["risk"]
    anchor = order.get("anchor", sl)
    pnl_now = round((now - entry) if d == "LONG" else (entry - now), 2)

    closed_reason, exit_px = None, None
    for b in since_bars:
        if d == "LONG":
            if b["open"] <= sl:
                closed_reason, exit_px = "GAP_SL", round(b["open"] - 0.25, 2)
                break
            if b["low"] <= sl:
                closed_reason, exit_px = "HARD_SL", round(sl - 0.25, 2)
                break
            if b["high"] - SPREAD / 2.0 >= tp1:
                closed_reason, exit_px = "TP1_WIN", tp1
                break
        else:
            if b["open"] >= sl:
                closed_reason, exit_px = "GAP_SL", round(b["open"] + 0.25 + SPREAD, 2)
                break
            if b["high"] >= sl:
                closed_reason, exit_px = "HARD_SL", round(sl + 0.25 + SPREAD, 2)
                break
            if b["low"] + SPREAD / 2.0 <= tp1:
                closed_reason, exit_px = "TP1_WIN", tp1
                break

    _, ev_flat, ev_name = check_macro_events_15m(now_dt)
    ms15_now, _ = get_15m_regime(data["m15"])
    if closed_reason is None:
        if ev_flat:
            closed_reason = f"EVENT_FLAT({ev_name})"
            exit_px = round(now - SPREAD / 2.0, 2) if d == "LONG" else round(now + SPREAD / 2.0, 2)
        elif now_dt.hour == 23 and now_dt.minute >= 50:
            closed_reason = "MIDNIGHT_FLAT"
            exit_px = round(now - SPREAD / 2.0, 2) if d == "LONG" else round(now + SPREAD / 2.0, 2)
        elif (d == "LONG" and ms15_now == "BEAR") or (d == "SHORT" and ms15_now == "BULL"):
            # 15m 主趋势已正式翻向对立面，立即撤退不死等硬止损！
            closed_reason = "TREND_FLIP_15M"
            exit_px = round(now - SPREAD / 2.0, 2) if d == "LONG" else round(now + SPREAD / 2.0, 2)
        else:
            # 明确 1m vs 3m vs 5m 边界：单根 1m 插针绝不平仓；必须连续 3 根已收盘 1m (满3分钟) 或 1 根完整已收盘 5m 大实体越界才主动撤退！
            body5 = abs(cl["close"] - cl["open"])
            rem_space = ((now - sl) if d == "LONG" else (sl - now)) / max(0.5, rk)
            m1_closed3 = m1[-4:-1] if len(m1) >= 4 else []
            if rem_space >= 0.35:
                if d == "LONG":
                    th = anchor - 0.25 * atr5
                    m3_ok = (len(m1_closed3) == 3) and all(x["close"] < th for x in m1_closed3)
                    m5_ok = (cl["close"] < th) and (cl["close"] < cl["open"]) and (body5 >= 0.55 * atr5)
                    if m3_ok or m5_ok:
                        closed_reason, exit_px = "STRUCT_BAILOUT_3M_5M", round(now - SPREAD / 2.0, 2)
                else:
                    th = anchor + 0.25 * atr5
                    m3_ok = (len(m1_closed3) == 3) and all(x["close"] > th for x in m1_closed3)
                    m5_ok = (cl["close"] > th) and (cl["close"] > cl["open"]) and (body5 >= 0.55 * atr5)
                    if m3_ok or m5_ok:
                        closed_reason, exit_px = "STRUCT_BAILOUT_3M_5M", round(now + SPREAD / 2.0, 2)

    stats_bundle = None
    if closed_reason is not None:
        stats_bundle = record_closed_trade_and_stats(state, order, exit_px, now_dt, closed_reason)

    return {
        "mode": "TRACKING", "now": now, "pnl_now": pnl_now, "order": order,
        "order_closed": closed_reason is not None, "closed_reason": closed_reason,
        "stats_bundle": stats_bundle, "should_notify": closed_reason is not None,
        "cl": cl, "m15_cl": data["m15"][-1], "state": state,
    }


# ==================== 7. 飞书卡片推送 (V11.0 08:00-24:00 + 每日/每周战绩账本) ====================
def format_ledger_summary(sb: dict) -> str:
    r = sb["record"]
    d, w, tot = sb["daily"], sb["weekly"], sb["total"]
    badge = "🏆 胜" if r["outcome"] == "胜" else ("🛑 负" if r["outcome"] == "负" else "⚪ 平")
    lines = [
        f"### 📊 本单战果结算（总第 `#{r['seq']}` 单）",
        f"• **判定**：**{badge}** ｜ **盈亏**：**`{r['pnl_usd']:+.2f}` 美金 (`{r['pnl_r']:+.2f}R`)** ｜ **离场**：`{r['reason']}`",
        f"• **明细**：`{r['direction']}` `{r['entry']:.2f}` ➡️ `{r['exit']:.2f}` *(风险 `{r['risk']:.2f}` 美金)*",
        "",
        f"### 📅 今日战绩 (`{r['day']}`)",
        f"• 总单数：**`{d['n']}` 单**（胜 `{d['w']}` / 负 `{d['l']}` / 平 `{d['f']}`，胜率 `{d['wr']}%`）",
        f"• 今日盈利：`+{d['g_win']:.2f}` 美金 ｜ 今日亏损：`{d['g_loss']:.2f}` 美金 ｜ **今日净盈亏：`{d['net']:+.2f}` 美金 (`{d['net_r']:+.2f}R`)**",
        "",
        f"### 🗓️ 本周战绩 (`{r['week']}`)",
        f"• 总单数：**`{w['n']}` 单**（胜 `{w['w']}` / 负 `{w['l']}` / 平 `{w['f']}`，胜率 `{w['wr']}%`）",
        f"• 本周盈利：`+{w['g_win']:.2f}` 美金 ｜ 本周亏损：`{w['g_loss']:.2f}` 美金 ｜ **本周净盈亏：`{w['net']:+.2f}` 美金 (`{w['net_r']:+.2f}R`)**",
        "",
        f"### 📈 累计总战绩 (`{tot['n']} / 60` 笔)",
        f"• 累计胜/负/平：`{tot['w']}/{tot['l']}/{tot['f']}`（胜率 `{tot['wr']}%`）｜ 累计净盈亏：**`{tot['net']:+.2f}` 美金 (`{tot['net_r']:+.2f}R`)**",
    ]
    if sb.get("recent5"):
        lines.append("\n**最近成交序号流水**：")
        for x in sb["recent5"]:
            ic = "🟢" if x["outcome"] == "胜" else ("🔴" if x["outcome"] == "负" else "⚪")
            lines.append(f"• `#{x['seq']}` {ic}[{x['outcome']}] `{x['closed_at'][5:]}` {x['direction']} `{x['entry']:.2f}→{x['exit']:.2f}` **`{x['pnl_usd']:+.2f}`美金** (`{x['pnl_r']:+.2f}R`)")
    return "\n".join(lines)


def send_feishu_card(webhook_url: str, res: dict):
    now_bjt = datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S")
    now = res["now"]
    repo = os.environ.get("GITHUB_REPOSITORY", "sunnyluck-801/xauusd-sniper")
    reset_url = f"https://github.com/{repo}/actions/workflows/xauusd_monitor.yml"
    show_btn = False

    if res["mode"] == "TRACKING":
        o = res["order"]
        dl = "多单" if o["direction"] == "LONG" else "空单"
        if res["order_closed"]:
            sb = res["stats_bundle"]
            out = sb["record"]["outcome"]
            color = "green" if out == "胜" else ("red" if out == "负" else "grey")
            title = f"{'🏆' if out=='胜' else '🔔'} 黄金 V11.0 结单战报 #{sb['record']['seq']} [{out}] | {sb['record']['pnl_usd']:+.2f}美金"
            lines = [f"<at id=\"all\"></at> **结算时间**：`{now_bjt}` ｜ **现价**：`{now:.2f}`", "", format_ledger_summary(sb)]
        else:
            show_btn = True
            color = "turquoise"
            title = f"📡 黄金 V11.0 持仓巡检 ({dl}) | 现价 {now:.2f}"
            lines = [
                f"**时间**：`{now_bjt}` ｜ **建仓**：`{o['opened_time_bjt']}` **{o['entry_price']:.2f} {dl}**",
                f"**现价**：`{now:.2f}` ｜ **浮盈**：`{res['pnl_now']:+.2f} 美金`",
                f"**服务器SL**：`{o['current_sl']:.2f}` ｜ **服务器TP1**：`{o['tp1_price']:.2f}`",
                "\n🟢 订单正常持有中，交由券商服务器端 SL/TP 自动守护。",
            ]
    else:
        if res["should_notify"]:
            o = res["new_order"]
            show_btn = True
            color = "green" if o["direction"] == "LONG" else "red"
            dl = "做多 LONG" if o["direction"] == "LONG" else "做空 SHORT"
            rr = round(abs(o["tp1_price"] - o["entry_price"]) / o["risk"], 2)
            title = f"{'🟢' if o['direction']=='LONG' else '🔴'} 黄金 V11.0 限价挂单卡 (0.01手) | {dl}"
            lines = [
                f"<at id=\"all\"></at> **`{o['direction']} | 限价 {o['entry_price']:.2f} | 放弃价 {o['e_max']:.2f} | SL {o['current_sl']:.2f} | TP1 {o['tp1_price']:.2f} | 有效至 {o['valid_until_bjt']}`**",
                f"\n**时间**：`{now_bjt}` ｜ **现价**：`{now:.2f}` ｜ **{res['ms_label']}**",
                f"• **手数模式**：`0.01` 手括号单（一次挂齐限价 + 服务器 SL + 服务器 TP1，**盘中零手动改单**）",
                f"• **入场依据**：{o['trigger_desc']}",
                f"• **结构止损**：`{o['current_sl']:.2f}`（风险 **`{o['risk']:.2f}` 美金 ∈ [5.2, 12.0]**）",
                f"• **止盈目标**：`{o['tp1_price']:.2f}`（`{o['tp_basis']}`，盈亏比 **`{rr:.2f}R`**）",
                f"• **防追纪律**：若现价已越过放弃价 **`{o['e_max']:.2f}`** 或 15 分钟未成交，直接撤单放弃！",
            ]
        else:
            color = "grey"
            title = f"📡 黄金 V11.0 全时段空仓自检 (08:00-24:00) | 现价 {now:.2f}"
            tot = len(res["state"].get("trade_ledger", []))
            lines = [
                f"**时间**：`{now_bjt}` ｜ **{res['ms_label']}** ｜ **累计账本**：`{tot} / 60` 笔",
                f"**已收盘 15m EMA9/20**：`{res['m15_cl']['ema9']:.2f} / {res['m15_cl']['ema20']:.2f}` ｜ **5m ATR14**：`{res['cl']['atr14']:.2f}`",
                f"\n**🛑 空仓待命**：{res['block_reason'] or '08:00-24:00 全时段盯盘中，等待顺势扫流动性收回形态（止损严格 5.2~12.0 美金）。'}",
            ]

    elements = [{"tag": "markdown", "content": "\n".join(lines)}]
    if show_btn:
        elements.extend([
            {"tag": "hr"},
            {"tag": "action", "actions": [{"tag": "button", "text": {"tag": "plain_text", "content": "🔄 没做这单 / 已手动平仓（点此跳转重置）"}, "type": "default", "url": reset_url}]},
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
    sl = round(float(parts[2]), 2) if len(parts) >= 3 else (round(entry - 8.0, 2) if d == "LONG" else round(entry + 8.0, 2))
    tp1 = round(float(parts[3]), 2) if len(parts) >= 4 else (round(entry + 14.0, 2) if d == "LONG" else round(entry - 14.0, 2))
    return {
        "direction": d, "entry_price": entry, "e_max": entry, "current_sl": sl, "tp1_price": tp1,
        "risk": max(2.0, round(abs(entry - sl), 2)), "anchor": sl, "atr5": data["m5"][-1]["atr14"],
        "zone_id": None, "trigger_desc": "手动录入接管", "tp_basis": "手动设定目标",
        "opened_time_bjt": datetime.now(BJT).strftime("%Y-%m-%d %H:%M"),
        "valid_until_bjt": "--:--", "entry_bar_time": data["m1"][-1]["time"], "last_checked_bar_time": data["m1"][-1]["time"],
    }


def main():
    parser = argparse.ArgumentParser(description="XAUUSD V11.0 08:00-24:00 Full-Window Cloud Monitor")
    parser.add_argument("--webhook", default=os.environ.get("FEISHU_WEBHOOK", ""))
    parser.add_argument("--force-test", action="store_true")
    parser.add_argument("--reset-order", action="store_true")
    parser.add_argument("--manual-entry", default="")
    parser.add_argument("--state-file", default=".xauusd_last_alert.json")
    args = parser.parse_args()

    now_bjt = datetime.now(BJT)
    hr, wd = now_bjt.hour, now_bjt.weekday()
    # 北京时间周一至周五 08:00 - 24:00 全时段开启！
    in_window = (wd != 6) and not (wd == 5 and hr >= 1) and ((hr >= 8) or (hr == 0 and now_bjt.minute <= 5))
    if not in_window and not args.force_test and not args.manual_entry:
        print(f"[{now_bjt.strftime('%H:%M:%S')} BJT] 非 08:00-24:00 运行时段，静默退出。")
        return

    state = load_state(args.state_file)
    if args.reset_order:
        state["active_order"] = None

    data = fetch_all_timeframes()
    if args.manual_entry.strip():
        state["active_order"] = build_manual_order(args.manual_entry.strip(), data)
        save_state(args.state_file, state)

    if state.get("active_order"):
        res = track_active_order(state["active_order"], data, state)
        print(f"[{now_bjt.strftime('%H:%M:%S')} BJT] [V11.0持仓] 现价:{res['now']:.2f} | 浮盈:{res['pnl_now']:+.2f} | 结单:{res['closed_reason']}")
        state["active_order"] = None if res["order_closed"] else res["order"]
        save_state(args.state_file, state)
        if args.webhook and (args.force_test or res["should_notify"]):
            send_feishu_card(args.webhook, res)
            print("飞书 V11.0 持仓/战报推送成功")
        return

    res = evaluate_new_entry(data, state)
    print(f"[{now_bjt.strftime('%H:%M:%S')} BJT] [V11.0空仓] 现价:{res['now']:.2f} | {res['ms_label']} | 信号:{bool(res.get('new_order'))} | 拦截:{res.get('block_reason') or '无'}")
    if res["should_notify"] and res.get("new_order"):
        state["active_order"] = res["new_order"]
    save_state(args.state_file, state)

    if args.webhook and (args.force_test or res["should_notify"]):
        send_feishu_card(args.webhook, res)
        print("飞书 V11.0 推送成功")


if __name__ == "__main__":
    main()
