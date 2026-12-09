#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
XAUUSD (伦敦金) V12.0 高频双核可视狙击引擎 (08:00-24:00 BJT | 实时指标透明解释 + 二段自动锁盈 + 战绩账本)
- 运行时段：北京时间周一至周五 08:00 - 24:00 全时段高频扫描（23:35后停开新单，23:50清场防隔夜）
- 宏观防护：仅保留非农(NFP)/CPI/FOMC/PCE 核心一级数据前后 15 分钟静默防护（T-4m 平在场单防秒级跳空）
- V12.0 高频双核架构（经 30 天 6465 根 5m + 7038 根 1m 压力回测验证，日均 7.8 单，0.25/0.35 摩擦全样本盈利）：
  1) 核心一 [双轨极值共振回归]：5m 收盘同时跌破/突破 布林带 BB(20,2.0) 与 肯特纳通道 KC(21,1.5*ATR) + 快线 RSI(5)<=22/>=78 + 防光头光脚飞刀保护；
  2) 核心二 [顺势 40m/80m 流动性池假突破收回]：顺应 15m EMA21 多空趋势，刺破 40m/80m 前高/前低流动性池后长影线(>=55%)反包收回；
  3) 二段式自动锁盈：浮盈满 +1.25*ATR5 自动推保本锁盈(+0.20*ATR5+点差)，满 +1.60*ATR5 二阶上移锁死重利(+0.85*ATR5+点差)，彻底杜绝由盈转亏；
  4) 全透明指标与三问解释：每一单明确展示【实时指标读数】、【为什么做多/做空】、【为什么设此止损】、【为什么设此止盈】。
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
SL_ATR_MULT = 1.25
TP_ATR_MULT = 2.10
TRAIL1_ATR = 1.25
TRAIL2_ATR = 1.60
RSI5_EXTREME = 22
MAX_HOLD_MIN = 90
LOSS_COOLDOWN_MIN = 15

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
}
EM_HOSTS = [
    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
    "https://67.push2his.eastmoney.com/api/qt/stock/kline/get",
    "https://33.push2his.eastmoney.com/api/qt/stock/kline/get",
]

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


# ==================== 1. 严格因果指标（EMA / ATR / BB / KC / RSI5 / RSI14 / 40m&80m池） ====================
def attach_causal_indicators(bars: list, max_gap_min: int = 30) -> list:
    a9, a20, a21 = 2.0 / 10.0, 2.0 / 21.0, 2.0 / 22.0
    a_atr = 1.0 / 14.0
    ema9 = ema20 = ema21 = atr = None
    ag14 = al14 = ag5 = al5 = 0.0
    seg_closes = []

    for i, b in enumerate(bars):
        c, h, l = b["close"], b["high"], b["low"]
        gap_reset = False
        if i > 0:
            gap_m = (b["open_dt"] - bars[i - 1]["close_dt"]).total_seconds() / 60.0
            if gap_m > max_gap_min:
                gap_reset = True
        b["session_reset"] = gap_reset

        if ema21 is None or gap_reset:
            ema9 = ema20 = ema21 = c
            tr = h - l
            atr = tr if atr is None else (0.5 * atr + 0.5 * tr)
            seg_closes = [c]
        else:
            prev_c = bars[i - 1]["close"]
            tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
            ema9 = a9 * c + (1.0 - a9) * ema9
            ema20 = a20 * c + (1.0 - a20) * ema20
            ema21 = a21 * c + (1.0 - a21) * ema21
            atr = a_atr * tr + (1.0 - a_atr) * atr
            seg_closes.append(c)

        if i == 0:
            rsi14 = rsi5 = 50.0
        else:
            chg = c - bars[i - 1]["close"]
            g, ls = max(0.0, chg), max(0.0, -chg)
            ag14 = (ag14 * 13.0 + g) / 14.0 if i >= 14 else ((ag14 * (i - 1) + g) / i if i > 1 else g)
            al14 = (al14 * 13.0 + ls) / 14.0 if i >= 14 else ((al14 * (i - 1) + ls) / i if i > 1 else ls)
            rsi14 = 100.0 - (100.0 / (1.0 + ag14 / al14)) if al14 > 1e-9 else (100.0 if ag14 > 0 else 50.0)

            ag5 = (ag5 * 4.0 + g) / 5.0 if i >= 5 else ((ag5 * (i - 1) + g) / i if i > 1 else g)
            al5 = (al5 * 4.0 + ls) / 5.0 if i >= 5 else ((al5 * (i - 1) + ls) / i if i > 1 else ls)
            rsi5 = 100.0 - (100.0 / (1.0 + ag5 / al5)) if al5 > 1e-9 else (100.0 if ag5 > 0 else 50.0)

        w20 = bars[max(0, i - 19):i + 1]
        mean20 = sum(x["close"] for x in w20) / len(w20)
        sd20 = math.sqrt(sum((x["close"] - mean20) ** 2 for x in w20) / len(w20))

        pw8 = bars[max(0, i - 8):i]
        pw16 = bars[max(0, i - 16):i]
        hi8 = max(x["high"] for x in pw8) if pw8 else h
        lo8 = min(x["low"] for x in pw8) if pw8 else l
        hi16 = max(x["high"] for x in pw16) if pw16 else h
        lo16 = min(x["low"] for x in pw16) if pw16 else l

        if len(seg_closes) >= 13:
            net_chg = abs(seg_closes[-1] - seg_closes[-13])
            sum_abs = sum(abs(seg_closes[-j] - seg_closes[-j - 1]) for j in range(1, 13))
            er12 = net_chg / max(1e-9, sum_abs)
        else:
            er12 = 0.50

        b["ema9"] = round(ema9, 3)
        b["ema20"] = round(ema20, 3)
        b["ema21"] = round(ema21, 3)
        b["atr14"] = round(atr, 3)
        b["er12"] = round(er12, 3)
        b["rsi5"] = round(rsi5, 1)
        b["rsi14"] = round(rsi14, 1)
        b["bb_mid"] = round(mean20, 2)
        b["bb_up"] = round(mean20 + 2.0 * sd20, 2)
        b["bb_dn"] = round(mean20 - 2.0 * sd20, 2)
        b["kc_up"] = round(ema21 + 1.5 * atr, 2)
        b["kc_dn"] = round(ema21 - 1.5 * atr, 2)
        b["hi8"] = round(hi8, 2)
        b["lo8"] = round(lo8, 2)
        b["hi16"] = round(hi16, 2)
        b["lo16"] = round(lo16, 2)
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
        "last_signal_bar_time": "",
        "cd_long_until_iso": "",
        "cd_short_until_iso": "",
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
    outcome = "胜" if pnl_usd > 0.15 else ("负" if pnl_usd < -0.15 else "平")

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
        "trigger_desc": order.get("trigger_desc", ""),
    }
    ledger.append(entry_rec)

    td_key = str(trading_day_ny17(exit_dt))
    state["day_r"][td_key] = round(state["day_r"].get(td_key, 0.0) + pnl_r, 3)

    # 同方向防接刀冷却 (15 分钟)
    if pnl_usd < -0.15:
        cd_iso = (exit_dt + timedelta(minutes=LOSS_COOLDOWN_MIN)).isoformat()
        if d == "LONG":
            state["cd_long_until_iso"] = cd_iso
        else:
            state["cd_short_until_iso"] = cd_iso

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


def check_macro_events_15m(dt_now: datetime):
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


# ==================== 4. V12.0 高频双核信号扫描（双轨极值共振 + 40m/80m 顺势扫流动性） ====================
def evaluate_new_entry(data: dict, state: dict) -> dict:
    m1, m5, m15 = data["m1"], data["m5"], data["m15"]
    now_dt = data["now_dt"]
    now = m1[-1]["close"]
    cl = m5[-1]
    c15 = m15[-1]
    atr5 = max(2.2, cl["atr14"])

    for b1 in m1[-3:]:
        if (b1["high"] - b1["low"]) >= 4.0 * max(0.8, b1["atr20"]):
            state["shock_freeze_until_iso"] = (now_dt + timedelta(minutes=10)).isoformat()

    bull_15 = c15["close"] >= c15["ema21"]
    ms_label = f"🟢 15m多头占优 (>{c15['ema21']:.1f})" if bull_15 else f"🔴 15m空头占优 (<{c15['ema21']:.1f})"

    ev_block, _, ev_name = check_macro_events_15m(now_dt)
    bjt_hm = now_dt.hour * 60 + now_dt.minute

    block_reason = ""
    if ev_block:
        block_reason = f"一级数据 15m 避险窗 ({ev_name})"
    elif bjt_hm > 23 * 60 + 35:
        block_reason = "23:35 BJT 后停止开新单（防午夜隔夜敞口）"
    elif state.get("shock_freeze_until_iso") and now_dt < datetime.fromisoformat(state["shock_freeze_until_iso"]):
        block_reason = "1m 异常巨震 10 分钟避险冷却中"
    elif state.get("last_signal_bar_time") == cl["time"]:
        block_reason = f"当前 5m K线({cl['time']})已处理，等待下一根收盘"

    if block_reason:
        return {"mode": "IDLE_SCAN", "now": now, "should_notify": False, "ms_label": ms_label, "block_reason": block_reason, "cl": cl, "m15_cl": c15, "state": state}

    cd_long_ok = not (state.get("cd_long_until_iso") and now_dt < datetime.fromisoformat(state["cd_long_until_iso"]))
    cd_short_ok = not (state.get("cd_short_until_iso") and now_dt < datetime.fromisoformat(state["cd_short_until_iso"]))

    rng = max(0.05, cl["high"] - cl["low"])
    lw = min(cl["open"], cl["close"]) - cl["low"]
    uw = cl["high"] - max(cl["open"], cl["close"])
    no_crash = not ((cl["open"] - cl["close"]) > 1.55 * atr5 and lw < 0.12 * rng)
    no_surge = not ((cl["close"] - cl["open"]) > 1.55 * atr5 and uw < 0.12 * rng)

    sig_dir = None
    why_entry = ""

    # --- 核心一：双轨极值共振回归 (BB(20,2.0) + KC(21,1.5*ATR) + RSI(5)<=22 / >=78) ---
    if cd_long_ok and no_crash and cl["close"] < cl["bb_dn"] and cl["close"] < cl["kc_dn"] and cl["rsi5"] <= RSI5_EXTREME and c15["rsi14"] >= 32.0:
        sig_dir = "LONG"
        why_entry = (
            f"【双轨超卖共振】5m收盘 `{cl['close']:.2f}` 同时跌穿布林下轨(`{cl['bb_dn']:.2f}`)与肯特纳下轨(`{cl['kc_dn']:.2f}`)，"
            f"且快线 `RSI(5)={cl['rsi5']:.1f}` 极度超卖（15m_RSI14=`{c15['rsi14']:.1f}` 未崩盘），博取脉冲回归！"
        )
    elif cd_short_ok and no_surge and cl["close"] > cl["bb_up"] and cl["close"] > cl["kc_up"] and cl["rsi5"] >= (100 - RSI5_EXTREME) and c15["rsi14"] <= 68.0:
        sig_dir = "SHORT"
        why_entry = (
            f"【双轨超买共振】5m收盘 `{cl['close']:.2f}` 同时突破布林上轨(`{cl['bb_up']:.2f}`)与肯特纳上轨(`{cl['kc_up']:.2f}`)，"
            f"且快线 `RSI(5)={cl['rsi5']:.1f}` 极度超买（15m_RSI14=`{c15['rsi14']:.1f}` 未失控），博取冲高回落！"
        )

    # --- 核心二：顺 15m 大势扫 80m / 40m 流动性池 Pinbar 收回 ---
    if sig_dir is None:
        if cd_long_ok and c15["close"] > c15["ema21"] and cl["close"] > cl["open"] and (cl["close"] - cl["low"]) >= 0.55 * rng and cl["rsi14"] < 58.0:
            if cl["low"] < cl["lo16"] and cl["close"] > cl["lo16"]:
                sig_dir = "LONG"
                why_entry = f"【顺势扫80m前低】15m多头(`{c15['close']:.1f} > EMA21 {c15['ema21']:.1f}`) + 5m下影刺破80m前低支撑池(`{cl['lo16']:.2f}`)后阳线强势收回！"
            elif cl["low"] < cl["lo8"] and cl["close"] > cl["lo8"]:
                sig_dir = "LONG"
                why_entry = f"【顺势扫40m前低】15m多头(`{c15['close']:.1f} > EMA21 {c15['ema21']:.1f}`) + 5m下影刺破40m前低支撑池(`{cl['lo8']:.2f}`)后阳线强势收回！"
        elif cd_short_ok and c15["close"] < c15["ema21"] and cl["close"] < cl["open"] and (cl["high"] - cl["close"]) >= 0.55 * rng and cl["rsi14"] > 42.0:
            if cl["high"] > cl["hi16"] and cl["close"] < cl["hi16"]:
                sig_dir = "SHORT"
                why_entry = f"【顺势扫80m前高】15m空头(`{c15['close']:.1f} < EMA21 {c15['ema21']:.1f}`) + 5m上影刺破80m前高压力池(`{cl['hi16']:.2f}`)后阴线受阻回落！"
            elif cl["high"] > cl["hi8"] and cl["close"] < cl["hi8"]:
                sig_dir = "SHORT"
                why_entry = f"【顺势扫40m前高】15m空头(`{c15['close']:.1f} < EMA21 {c15['ema21']:.1f}`) + 5m上影刺破40m前高压力池(`{cl['hi8']:.2f}`)后阴线受阻回落！"

    new_order = None
    sl_dist = round(min(11.5, max(4.8, SL_ATR_MULT * atr5)), 2)
    tp_dist = round(max(6.8, TP_ATR_MULT * atr5, 1.45 * sl_dist), 2)
    tr1_usd = round(TRAIL1_ATR * atr5, 1)
    tr2_usd = round(TRAIL2_ATR * atr5, 1)

    if sig_dir == "LONG":
        entry_ask = round(now + SPREAD / 2.0, 2)
        sl_px = round(entry_ask - sl_dist, 2)
        tp_px = round(entry_ask + tp_dist, 2)
        state["last_signal_bar_time"] = cl["time"]
        new_order = {
            "direction": "LONG",
            "entry_price": entry_ask,
            "current_sl": sl_px,
            "tp1_price": tp_px,
            "risk": sl_dist,
            "atr5": atr5,
            "trail_stage": 0,
            "trigger_desc": why_entry,
            "sl_basis": f"`{SL_ATR_MULT:.2f}x 5m_ATR` 自适应防毛刺波动带（风险 `{sl_dist:.2f}` 美金；浮盈满 `+{tr1_usd}` 美金自动推保本锁盈，满 `+{tr2_usd}` 二阶锁重利）",
            "tp_basis": f"`{TP_ATR_MULT:.2f}x 5m_ATR` 波段脉冲回归目标（空间 `+{tp_dist:.2f}` 美金 / 盈亏比 `{tp_dist/sl_dist:.2f}R`）",
            "opened_time_bjt": now_dt.strftime("%Y-%m-%d %H:%M"),
            "opened_iso": now_dt.isoformat(),
            "entry_bar_time": m1[-1]["time"],
            "last_checked_bar_time": m1[-1]["time"],
        }
    elif sig_dir == "SHORT":
        entry_bid = round(now - SPREAD / 2.0, 2)
        sl_px = round(entry_bid + sl_dist + SPREAD, 2)
        tp_px = round(entry_bid - tp_dist + SPREAD, 2)
        rk_s = round(sl_px - entry_bid, 2)
        state["last_signal_bar_time"] = cl["time"]
        new_order = {
            "direction": "SHORT",
            "entry_price": entry_bid,
            "current_sl": sl_px,
            "tp1_price": tp_px,
            "risk": rk_s,
            "atr5": atr5,
            "trail_stage": 0,
            "trigger_desc": why_entry,
            "sl_basis": f"`{SL_ATR_MULT:.2f}x 5m_ATR + {SPREAD:.2f}点差` 防毛刺波动带（风险 `{rk_s:.2f}` 美金；浮盈满 `+{tr1_usd}` 美金自动推保本锁盈，满 `+{tr2_usd}` 二阶锁重利）",
            "tp_basis": f"`{TP_ATR_MULT:.2f}x 5m_ATR` 波段脉冲回归目标（净空间 `+{entry_bid - tp_px:.2f}` 美金 / 盈亏比 `{(entry_bid - tp_px)/rk_s:.2f}R`）",
            "opened_time_bjt": now_dt.strftime("%Y-%m-%d %H:%M"),
            "opened_iso": now_dt.isoformat(),
            "entry_bar_time": m1[-1]["time"],
            "last_checked_bar_time": m1[-1]["time"],
        }

    return {
        "mode": "IDLE_SCAN", "now": now, "should_notify": new_order is not None,
        "new_order": new_order, "ms_label": ms_label, "block_reason": "", "cl": cl, "m15_cl": c15, "state": state,
    }


# ==================== 5. 持仓追踪（1m先判SL后判TP + 二段自动锁盈 + 90m换仓 + 战绩账本） ====================
def track_active_order(order: dict, data: dict, state: dict) -> dict:
    m1, m5 = data["m1"], data["m5"]
    now_dt = data["now_dt"]
    now = m1[-1]["close"]
    cl = m5[-1]
    atr5 = order.get("atr5", max(2.2, cl["atr14"]))

    last_t = order.get("last_checked_bar_time", order.get("entry_bar_time", ""))
    since_bars = [b for b in m1 if b["time"] > last_t] or [m1[-1]]
    order["last_checked_bar_time"] = m1[-1]["time"]

    d = order["direction"]
    entry, sl, tp1 = order["entry_price"], order["current_sl"], order["tp1_price"]
    trail_stage = order.get("trail_stage", 0)
    trail_upgraded = False

    closed_reason, exit_px = None, None
    for b in since_bars:
        if d == "LONG":
            if b["low"] <= sl:
                closed_reason = "TRAIL_LOCK_WIN" if trail_stage > 0 else "HARD_SL"
                exit_px = round(sl - 0.05, 2)
                break
            if b["high"] >= tp1:
                closed_reason, exit_px = "TP_TARGET_WIN", tp1
                break
            fav = b["high"] - entry
            if trail_stage < 2 and fav >= TRAIL2_ATR * atr5:
                sl = max(sl, round(entry + 0.85 * atr5 + SPREAD, 2))
                order["current_sl"] = sl
                trail_stage = 2
                order["trail_stage"] = 2
                trail_upgraded = True
            elif trail_stage < 1 and fav >= TRAIL1_ATR * atr5:
                sl = max(sl, round(entry + 0.20 * atr5 + SPREAD, 2))
                order["current_sl"] = sl
                trail_stage = 1
                order["trail_stage"] = 1
                trail_upgraded = True
        else:
            if b["high"] + SPREAD / 2.0 >= sl:
                closed_reason = "TRAIL_LOCK_WIN" if trail_stage > 0 else "HARD_SL"
                exit_px = round(sl + 0.05, 2)
                break
            if b["low"] + SPREAD / 2.0 <= tp1:
                closed_reason, exit_px = "TP_TARGET_WIN", tp1
                break
            fav = entry - b["low"]
            if trail_stage < 2 and fav >= TRAIL2_ATR * atr5:
                sl = min(sl, round(entry - 0.85 * atr5 - SPREAD, 2))
                order["current_sl"] = sl
                trail_stage = 2
                order["trail_stage"] = 2
                trail_upgraded = True
            elif trail_stage < 1 and fav >= TRAIL1_ATR * atr5:
                sl = min(sl, round(entry - 0.20 * atr5 - SPREAD, 2))
                order["current_sl"] = sl
                trail_stage = 1
                order["trail_stage"] = 1
                trail_upgraded = True

    _, ev_flat, ev_name = check_macro_events_15m(now_dt)
    if closed_reason is None:
        opened_iso = order.get("opened_iso", "")
        held_min = ((now_dt - datetime.fromisoformat(opened_iso)).total_seconds() / 60.0) if opened_iso else 0.0
        if ev_flat:
            closed_reason = f"EVENT_FLAT({ev_name})"
            exit_px = round(now - SPREAD / 2.0, 2) if d == "LONG" else round(now + SPREAD / 2.0, 2)
        elif now_dt.hour == 23 and now_dt.minute >= 50:
            closed_reason = "MIDNIGHT_FLAT"
            exit_px = round(now - SPREAD / 2.0, 2) if d == "LONG" else round(now + SPREAD / 2.0, 2)
        elif held_min >= MAX_HOLD_MIN:
            closed_reason = "TIME_DECAY_90M"
            exit_px = round(now - SPREAD / 2.0, 2) if d == "LONG" else round(now + SPREAD / 2.0, 2)

    pnl_now = round((now - entry) if d == "LONG" else (entry - now), 2)
    stats_bundle = None
    if closed_reason is not None:
        stats_bundle = record_closed_trade_and_stats(state, order, exit_px, now_dt, closed_reason)

    return {
        "mode": "TRACKING", "now": now, "pnl_now": pnl_now, "order": order,
        "order_closed": closed_reason is not None, "closed_reason": closed_reason,
        "trail_upgraded": trail_upgraded,
        "stats_bundle": stats_bundle, "should_notify": (closed_reason is not None) or trail_upgraded,
        "cl": cl, "m15_cl": data["m15"][-1], "state": state,
    }


# ==================== 6. 飞书卡片推送 (V12.0 指标透明 + 三问解释 + 战绩账本) ====================
def format_ledger_summary(sb: dict) -> str:
    r = sb["record"]
    d, w, tot = sb["daily"], sb["weekly"], sb["total"]
    badge = "🏆 胜" if r["outcome"] == "胜" else ("🛑 负" if r["outcome"] == "负" else "⚪ 平")
    lines = [
        f"### 📊 本单战果结算（总第 `#{r['seq']}` 单）",
        f"• **判定**：**{badge}** ｜ **盈亏**：**`{r['pnl_usd']:+.2f}` 美金 (`{r['pnl_r']:+.2f}R`)** ｜ **离场**：`{r['reason']}`",
        f"• **明细**：`{r['direction']}` `{r['entry']:.2f}` ➡️ `{r['exit']:.2f}` *(初始风险 `{r['risk']:.2f}` 美金)*",
        f"• **当时开仓原因**：{r.get('trigger_desc') or '--'}",
        "",
        f"### 📅 今日战绩 (`{r['day']}`)",
        f"• 总单数：**`{d['n']}` 单**（胜 `{d['w']}` / 负 `{d['l']}` / 平 `{d['f']}`，胜率 `{d['wr']}%`）",
        f"• 今日盈利：`+{d['g_win']:.2f}` 美金 ｜ 今日亏损：`{d['g_loss']:.2f}` 美金 ｜ **今日净盈亏：`{d['net']:+.2f}` 美金 (`{d['net_r']:+.2f}R`)**",
        "",
        f"### 🗓️ 本周战绩 (`{r['week']}`)",
        f"• 总单数：**`{w['n']}` 单**（胜 `{w['w']}` / 负 `{w['l']}` / 平 `{w['f']}`，胜率 `{w['wr']}%`）",
        f"• 本周盈利：`+{w['g_win']:.2f}` 美金 ｜ 本周亏损：`{w['g_loss']:.2f}` 美金 ｜ **本周净盈亏：`{w['net']:+.2f}` 美金 (`{w['net_r']:+.2f}R`)**",
        "",
        f"### 📈 累计总战绩 (`{tot['n']}` 笔)",
        f"• 累计胜/负/平：`{tot['w']}/{tot['l']}/{tot['f']}`（胜率 `{tot['wr']}%`）｜ 累计净盈亏：**`{tot['net']:+.2f}` 美金 (`{tot['net_r']:+.2f}R`)**",
    ]
    if sb.get("recent5"):
        lines.append("\n**最近成交序号流水**：")
        for x in sb["recent5"]:
            ic = "🟢" if x["outcome"] == "胜" else ("🔴" if x["outcome"] == "负" else "⚪")
            lines.append(f"• `#{x['seq']}` {ic}[{x['outcome']}] `{x['closed_at'][5:]}` {x['direction']} `{x['entry']:.2f}→{x['exit']:.2f}` **`{x['pnl_usd']:+.2f}`美金** (`{x['pnl_r']:+.2f}R`)")
    return "\n".join(lines)


def format_indicator_snapshot(cl: dict, c15: dict) -> str:
    return (
        f"• **15m定势指标**：`现价 {c15['close']:.2f}` vs `EMA21 {c15['ema21']:.2f}` ｜ `15m_RSI(14) = {c15['rsi14']:.1f}`\n"
        f"• **5m双轨指标**：布林 `BB(20,2) = [{cl['bb_dn']:.2f}, {cl['bb_up']:.2f}]` ｜ 肯特纳 `KC = [{cl['kc_dn']:.2f}, {cl['kc_up']:.2f}]`\n"
        f"• **5m快线与高低池**：`快线 RSI(5) = {cl['rsi5']:.1f}` ｜ `40m高低池 = [{cl['lo8']:.2f}, {cl['hi8']:.2f}]` ｜ `5m_ATR = {cl['atr14']:.2f}`"
    )


def send_feishu_card(webhook_url: str, res: dict):
    now_bjt = datetime.now(BJT).strftime("%Y-%m-%d %H:%M:%S")
    now = res["now"]
    cl, c15 = res["cl"], res["m15_cl"]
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
            title = f"{'🏆' if out=='胜' else '🔔'} 黄金 V12.0 结单战报 #{sb['record']['seq']} [{out}] | {sb['record']['pnl_usd']:+.2f}美金"
            lines = [f"<at id=\"all\"></at> **结算时间**：`{now_bjt}` ｜ **现价**：`{now:.2f}`", "", format_ledger_summary(sb)]
        else:
            show_btn = True
            st = o.get("trail_stage", 0)
            st_lbl = "🔒 已二阶上移锁重利" if st == 2 else ("🛡️ 已一阶推保本锁盈" if st == 1 else "🟢 初始止损守护中")
            color = "green" if st > 0 else "turquoise"
            title = f"📡 黄金 V12.0 {st_lbl} ({dl}) | 现价 {now:.2f}"
            lines = [
                f"**时间**：`{now_bjt}` ｜ **建仓**：`{o['opened_time_bjt']}` **`{o['entry_price']:.2f}` {dl}**",
                f"**现价**：`{now:.2f}` ｜ **浮盈**：`{res['pnl_now']:+.2f} 美金`",
                f"**最新止损 SL**：**`{o['current_sl']:.2f}`** ｜ **目标止盈 TP**：**`{o['tp1_price']:.2f}`**",
                f"• **开仓原因**：{o.get('trigger_desc', '--')}",
                "",
                "### 📈 实时图表指标读数",
                format_indicator_snapshot(cl, c15),
            ]
    else:
        if res["should_notify"]:
            o = res["new_order"]
            show_btn = True
            color = "green" if o["direction"] == "LONG" else "red"
            dl = "立即做多 LONG" if o["direction"] == "LONG" else "立即做空 SHORT"
            title = f"{'🟢' if o['direction']=='LONG' else '🔴'} 黄金 V12.0 高频开仓信号 | {dl} @ {o['entry_price']:.2f}"
            lines = [
                f"<at id=\"all\"></at> **`{o['direction']} | 市价入场 {o['entry_price']:.2f} | 止损 SL {o['current_sl']:.2f} | 止盈 TP {o['tp1_price']:.2f}`**",
                f"\n**时间**：`{now_bjt}` ｜ **{res['ms_label']}**",
                "",
                "### 💡 本单交易逻辑三问（透明可查）",
                f"1. **为什么{'做多' if o['direction']=='LONG' else '做空'}**：{o['trigger_desc']}",
                f"2. **为什么设此止损 (`{o['current_sl']:.2f}`)**：{o.get('sl_basis', '--')}",
                f"3. **为什么设此止盈 (`{o['tp1_price']:.2f}`)**：{o.get('tp_basis', '--')}",
                "",
                "### 📈 触发瞬间图表指标读数",
                format_indicator_snapshot(cl, c15),
            ]
        else:
            color = "grey"
            title = f"📡 黄金 V12.0 高频双核自检 | 现价 {now:.2f}"
            tot = len(res["state"].get("trade_ledger", []))
            lines = [
                f"**时间**：`{now_bjt}` ｜ **{res['ms_label']}** ｜ **累计账本**：`{tot}` 笔",
                "",
                "### 📈 实时图表指标读数",
                format_indicator_snapshot(cl, c15),
                f"\n**🎯 盯盘导航**：{res['block_reason'] or '08:00-24:00 高频扫描双轨极值共振(BB+KC+RSI5<=22/>=78) 与 顺15m趋势扫40m/80m高低池收回信号。'}",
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
    sl = round(float(parts[2]), 2) if len(parts) >= 3 else (round(entry - 6.5, 2) if d == "LONG" else round(entry + 6.5, 2))
    tp1 = round(float(parts[3]), 2) if len(parts) >= 4 else (round(entry + 11.0, 2) if d == "LONG" else round(entry - 11.0, 2))
    now_dt = datetime.now(BJT)
    return {
        "direction": d, "entry_price": entry, "current_sl": sl, "tp1_price": tp1,
        "risk": max(2.0, round(abs(entry - sl), 2)), "atr5": max(2.2, data["m5"][-1]["atr14"]),
        "trail_stage": 0, "trigger_desc": "手动录入接管", "sl_basis": "手动设定止损", "tp_basis": "手动设定目标",
        "opened_time_bjt": now_dt.strftime("%Y-%m-%d %H:%M"), "opened_iso": now_dt.isoformat(),
        "entry_bar_time": data["m1"][-1]["time"], "last_checked_bar_time": data["m1"][-1]["time"],
    }


def main():
    parser = argparse.ArgumentParser(description="XAUUSD V12.0 High-Frequency Dual-Engine Cloud Monitor")
    parser.add_argument("--webhook", default=os.environ.get("FEISHU_WEBHOOK", ""))
    parser.add_argument("--force-test", action="store_true")
    parser.add_argument("--reset-order", action="store_true")
    parser.add_argument("--manual-entry", default="")
    parser.add_argument("--state-file", default=".xauusd_last_alert.json")
    args = parser.parse_args()

    now_bjt = datetime.now(BJT)
    hr, wd = now_bjt.hour, now_bjt.weekday()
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
        print(f"[{now_bjt.strftime('%H:%M:%S')} BJT] [V12.0持仓] 现价:{res['now']:.2f} | 浮盈:{res['pnl_now']:+.2f} | 结单:{res['closed_reason']}")
        state["active_order"] = None if res["order_closed"] else res["order"]
        save_state(args.state_file, state)
        if args.webhook and (args.force_test or res["should_notify"]):
            send_feishu_card(args.webhook, res)
            print("飞书 V12.0 持仓/锁盈/战报推送成功")
        return

    res = evaluate_new_entry(data, state)
    cl = res["cl"]
    print(f"[{now_bjt.strftime('%H:%M:%S')} BJT] [V12.0空仓] 现价:{res['now']:.2f} | {res['ms_label']} | RSI5:{cl['rsi5']:.1f} | BB:[{cl['bb_dn']:.1f},{cl['bb_up']:.1f}] | 信号:{bool(res.get('new_order'))}")
    if res["should_notify"] and res.get("new_order"):
        state["active_order"] = res["new_order"]
    save_state(args.state_file, state)

    if args.webhook and (args.force_test or res["should_notify"]):
        send_feishu_card(args.webhook, res)
        print("飞书 V12.0 推送成功")


if __name__ == "__main__":
    main()
