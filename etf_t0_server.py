#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
588170 科创半导体ETF华夏 · 服务端 / GitHub Actions 无人值守做T监控与手机推送脚本
核心算法与网页版保持 1:1 严格对齐（去冗余实战精选4步标准）：
1. 三源自动容灾防拦截：东方财富 -> 腾讯财经 -> 新浪财经 1分钟K线自动切换
2. 对称式双支柱引擎：
   - 极值蓄力：价格刺穿 VWAP ± ATR 通道且 RSI(6) 超买/超卖（逆势方向仅按 EMA30 斜率加严 +0.3x ATR）
   - 拐头确认：收盘站稳/跌破 EMA(12) 且 EMA(5) 明确拐头，配合非反向K线触发（低吸 14:35 截止，高抛 14:55 截止）
"""

import os
import sys
import time
import datetime
import requests
import numpy as np
import pandas as pd

# ==================== 核心配置区（优先读取环境变量 / GitHub Secrets） ====================
ETF_CODE = (os.getenv("ETF_CODE") or "588170").strip()
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL") or "15")

# 企业微信群机器人配置（填入完整 Webhook 地址或末尾的 key 参数）
PUSH_TOKEN = (os.getenv("PUSH_TOKEN") or "").strip()

# 通用对称策略参数（默认开启盘中波动率自适应，与网页版 🤖 智能自适应 1:1 对齐）
AUTO_ADAPTIVE = (os.getenv("AUTO_ADAPTIVE") or "true").strip().lower() not in ("0", "false", "no")
ATR_PERIOD = 14                  # ATR 周期
EMA_FAST_PERIOD = 5              # 短周期拐头均线 EMA(5)
EMA_CONFIRM_PERIOD = 12          # 结构确认均线 EMA(12)
EMA_TREND_PERIOD = 30            # 趋势斜率评估均线 EMA(30)
SIG_MULT = 2.2                   # 固定模式下的强信号通道倍数（AUTO_ADAPTIVE=True 时自动在 1.60~2.15 间动态调节）
COOLDOWN_MINS = 15               # 固定模式下的冷却时间（AUTO_ADAPTIVE=True 时自动在 7~15 分钟间动态调节）
RSI_LOW = 22                     # 固定模式下的超卖阈值（AUTO_ADAPTIVE=True 时自动在 31~22 间动态调节）
CONFIRM_WINDOW = 12              # 触及极值轨后等待 EMA(12) 确认的最大有效分钟数
MUTE_EDGE_SESSION = True         # 是否启用首尾盘风控（09:30~09:35 静默，低吸 14:35 截止，高抛 14:55 截止）
# ======================================================================================


def create_direct_session() -> requests.Session:
    """创建强制直连的 HTTP 会话，忽略系统代理环境变量以防 ProxyError"""
    sess = requests.Session()
    sess.trust_env = False
    sess.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://quote.eastmoney.com/",
    })
    return sess


HTTP = create_direct_session()


def get_secid(code: str) -> str:
    """自动识别沪深市场前缀（5/6/9开头为沪市1.，其余为深市0.）"""
    clean = code.strip()
    market = "1" if clean[0] in ("5", "6", "9") else "0"
    return f"{market}.{clean}"


def get_symbol_prefix(code: str) -> str:
    """返回 sh588170 / sz159915 格式代码"""
    clean = code.strip()
    prefix = "sh" if clean[0] in ("5", "6", "9") else "sz"
    return f"{prefix}{clean}"


def get_beijing_now() -> datetime.datetime:
    """强制获取北京时间（UTC+8）"""
    utc_now = datetime.datetime.now(datetime.timezone.utc)
    return utc_now + datetime.timedelta(hours=8)


def is_trading_time(now: datetime.datetime) -> bool:
    """判断当前是否处于 A 股交易时段（含前后2分钟缓冲）"""
    if now.weekday() >= 5:
        return False
    hm = now.strftime("%H:%M")
    morning = "09:28" <= hm <= "11:32"
    afternoon = "12:58" <= hm <= "15:02"
    return morning or afternoon


def is_pre_session_wait(now: datetime.datetime) -> bool:
    """判断是否处于早盘/午盘开盘前的提前唤醒等待窗口（防止cron提前触发导致脚本直接退出）"""
    if now.weekday() >= 5:
        return False
    hm = now.strftime("%H:%M")
    return ("08:00" <= hm < "09:28") or ("12:00" <= hm < "12:58")


def _normalize_amount(open_p: float, close_p: float, high_p: float, low_p: float, vol_hands: float, raw_amt: float) -> float:
    """校验成交额合理性，防止部分数据源返回 0 或单位异常导致 VWAP 归零"""
    typical_price = (open_p + close_p + high_p + low_p) / 4.0
    shares = vol_hands * 100.0
    if shares <= 0:
        return raw_amt if raw_amt > 0 else 0.0
    if raw_amt > 0:
        implied_price = raw_amt / shares
        if low_p * 0.8 <= implied_price <= high_p * 1.2:
            return raw_amt
    return shares * typical_price


def fetch_from_eastmoney(code: str) -> tuple[str, pd.DataFrame, float | None]:
    """数据源1：东方财富 1 分钟 K 线"""
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    params = {
        "secid": get_secid(code),
        "ut": "fa5fd1943c7b386f172d6893dbfba10b",
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57",
        "klt": "1",
        "fqt": "1",
        "end": "20500101",
        "lmt": "750",
    }
    resp = HTTP.get(url, params=params, timeout=(3, 5))
    data = resp.json()
    if not data or not data.get("data") or not data["data"].get("klines"):
        return code, pd.DataFrame(), None

    name = data["data"].get("name", code)
    raw_pre = data["data"].get("preKPrice") or data["data"].get("preClose")
    pre_close = float(raw_pre) if raw_pre and float(raw_pre) > 0 else None
    records = []
    for line in data["data"]["klines"]:
        parts = line.split(",")
        dt = parts[0]
        o, c, h, l = float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4])
        vol = float(parts[5])
        raw_amt = float(parts[6]) if len(parts) > 6 else 0.0
        amt = _normalize_amount(o, c, h, l, vol, raw_amt)
        records.append([dt, o, c, h, l, vol, amt])

    df = pd.DataFrame(records, columns=["dt", "open", "close", "high", "low", "vol", "amount"])
    return name, df, pre_close


def fetch_from_tencent(code: str) -> tuple[str, pd.DataFrame, float | None]:
    """数据源2：腾讯财经 1 分钟 K 线（海外机房抗封锁极强）"""
    sym = get_symbol_prefix(code)
    url = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
    params = {"param": f"{sym},m1,,750"}
    resp = HTTP.get(url, params=params, timeout=(3, 5))
    data = resp.json()
    node = data.get("data", {}).get(sym, {})
    klines = node.get("m1", [])
    if not klines:
        return code, pd.DataFrame(), None

    qt_list = node.get("qt", {}).get(sym) if isinstance(node.get("qt"), dict) else None
    name = qt_list[1] if isinstance(qt_list, list) and len(qt_list) > 1 else code
    pre_close = float(qt_list[4]) if isinstance(qt_list, list) and len(qt_list) > 4 and float(qt_list[4]) > 0 else None
    records = []
    for item in klines:
        raw_t = str(item[0])
        dt = f"{raw_t[:4]}-{raw_t[4:6]}-{raw_t[6:8]} {raw_t[8:10]}:{raw_t[10:12]}"
        o, c, h, l, vol = float(item[1]), float(item[2]), float(item[3]), float(item[4]), float(item[5])
        raw_amt = float(item[7]) if len(item) > 7 and item[7] else 0.0
        amt = _normalize_amount(o, c, h, l, vol, raw_amt)
        records.append([dt, o, c, h, l, vol, amt])

    df = pd.DataFrame(records, columns=["dt", "open", "close", "high", "low", "vol", "amount"])
    return name, df, pre_close


def fetch_from_sina(code: str) -> tuple[str, pd.DataFrame, float | None]:
    """数据源3：新浪财经 1 分钟 K 线（备用兜底）"""
    sym = get_symbol_prefix(code)
    url = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
    params = {"symbol": sym, "scale": "1", "ma": "no", "datalen": "750"}
    resp = HTTP.get(url, params=params, timeout=(3, 5))
    klines = resp.json()
    if not isinstance(klines, list) or not klines:
        return code, pd.DataFrame(), None

    records = []
    for item in klines:
        dt = item["day"][:16]
        o, c, h, l = float(item["open"]), float(item["close"]), float(item["high"]), float(item["low"])
        vol_hands = float(item["volume"]) / 100.0
        amt = _normalize_amount(o, c, h, l, vol_hands, 0.0)
        records.append([dt, o, c, h, l, vol_hands, amt])

    df = pd.DataFrame(records, columns=["dt", "open", "close", "high", "low", "vol", "amount"])
    return code, df, None


def _clean_kline_df(df: pd.DataFrame) -> pd.DataFrame:
    """过滤异常停牌或零值 K 线，防止脏数据污染 EMA / ATR 递推链"""
    if df.empty:
        return df
    valid = (
        (df["open"] > 0)
        & (df["close"] > 0)
        & (df["high"] > 0)
        & (df["low"] > 0)
        & np.isfinite(df["close"])
    )
    return df[valid].reset_index(drop=True)


def fetch_1m_kline(code: str) -> tuple[str, pd.DataFrame, str, float | None]:
    """三源容灾拉取 1 分钟 K 线"""
    sources = [
        ("东财", fetch_from_eastmoney),
        ("腾讯", fetch_from_tencent),
        ("新浪", fetch_from_sina),
    ]
    last_err = None
    for src_name, fetcher in sources:
        try:
            name, df, pre_close = fetcher(code)
            df = _clean_kline_df(df)
            if not df.empty:
                return name, df, src_name, pre_close
        except Exception as e:
            last_err = f"{src_name}异常({e})"
            continue
    raise RuntimeError(f"三个数据源均拉取失败，最后错误: {last_err}")


def _compute_wilder_rsi(closes: np.ndarray, period: int = 6) -> np.ndarray:
    """与前端 JS 端完全一致的 Wilder RSI(6) 递归算法"""
    n = len(closes)
    rsi = np.full(n, 50.0, dtype=float)
    avg_gain = 0.0
    avg_loss = 0.0

    for i in range(n):
        prev_c = closes[i - 1] if i > 0 else closes[i]
        change = closes[i] - prev_c
        gain = change if change > 0 else 0.0
        loss = -change if change < 0 else 0.0

        if i == 0:
            avg_gain = gain
            avg_loss = loss
        elif i <= period:
            avg_gain = (avg_gain * (i - 1) + gain) / i
            avg_loss = (avg_loss * (i - 1) + loss) / i
        else:
            avg_gain = (avg_gain * (period - 1) + gain) / period
            avg_loss = (avg_loss * (period - 1) + loss) / period

        if avg_loss == 0.0 and avg_gain > 0.0:
            rsi[i] = 100.0
        elif avg_gain == 0.0 and avg_loss > 0.0:
            rsi[i] = 0.0
        elif avg_loss > 0.0:
            rs = avg_gain / avg_loss
            rsi[i] = 100.0 - 100.0 / (1.0 + rs)
    return rsi


def fit_macd_and_detect_extrema(macd_hist: np.ndarray) -> tuple[np.ndarray, dict[int, dict]]:
    """局部加权二次多项式回归 (LOESS Degree-2) 实时拟合 MACD 动量柱并捕捉显著顶/底拐点"""
    n = len(macd_hist)
    fitted = np.zeros(n, dtype=float)
    half_win = 5

    for i in range(n):
        start = max(0, i - half_win)
        end = min(n - 1, i + half_win)
        s0 = s1 = s2 = s3 = s4 = 0.0
        sy0 = sy1 = sy2 = 0.0
        span = max(half_win, max(i - start, end - i)) + 0.5

        for j in range(start, end + 1):
            x = float(j - i)
            u = abs(x) / span
            w = (1.0 - u ** 3) ** 3
            x2 = x * x
            h_val = float(macd_hist[j])
            s0 += w
            s1 += w * x
            s2 += w * x2
            s3 += w * x2 * x
            s4 += w * x2 * x2
            sy0 += w * h_val
            sy1 += w * x * h_val
            sy2 += w * x2 * h_val

        det = (
            s0 * (s2 * s4 - s3 * s3)
            - s1 * (s1 * s4 - s2 * s3)
            + s2 * (s1 * s3 - s2 * s2)
        )
        if abs(det) > 1e-12:
            det0 = (
                sy0 * (s2 * s4 - s3 * s3)
                - s1 * (sy1 * s4 - sy2 * s3)
                + s2 * (sy1 * s3 - sy2 * s2)
            )
            fitted[i] = det0 / det
        else:
            fitted[i] = float(macd_hist[i])

    abs_hist = np.sort(np.abs(macd_hist))
    noise_floor = float(abs_hist[int(len(abs_hist) * 0.35)]) if len(abs_hist) > 0 else 0.0
    extrema_map: dict[int, dict] = {}
    last_ext_idx = -999

    for i in range(2, n - 1):
        if i - last_ext_idx < 5:
            continue
        prev_v, curr_v, next_v = fitted[i - 1], fitted[i], fitted[i + 1]
        if curr_v > prev_v and curr_v >= next_v and curr_v > noise_floor and macd_hist[i] > 0:
            extrema_map[i] = {"type": "top", "val": curr_v}
            last_ext_idx = i
        elif curr_v < prev_v and curr_v <= next_v and abs(curr_v) > noise_floor and macd_hist[i] < 0:
            extrema_map[i] = {"type": "bottom", "val": curr_v}
            last_ext_idx = i

    return fitted, extrema_map


def analyze_signals(df: pd.DataFrame, api_pre_close: float | None = None) -> pd.DataFrame:
    """通用型对称式日内做T指标与状态机计算（与网页端逻辑 1:1 严格对齐，含空间硬前置与MACD拟合先手）"""
    prev_close = df["close"].shift(1).fillna(df["open"])
    df["prev_close"] = prev_close
    is_new_day = df["dt"].str.slice(0, 10) != df["dt"].shift(1).str.slice(0, 10)
    raw_tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    tr = np.where(is_new_day, df["high"] - df["low"], raw_tr)

    df["atr"] = pd.Series(tr, index=df.index).ewm(span=ATR_PERIOD, adjust=False).mean()
    df["ema5"] = df["close"].ewm(span=EMA_FAST_PERIOD, adjust=False).mean()
    df["ema12"] = df["close"].ewm(span=EMA_CONFIRM_PERIOD, adjust=False).mean()
    df["ema26"] = df["close"].ewm(span=26, adjust=False).mean()
    df["dif"] = df["ema12"] - df["ema26"]
    df["dea"] = df["dif"].ewm(span=9, adjust=False).mean()
    df["macd_hist"] = (df["dif"] - df["dea"]) * 2.0
    df["ema30"] = df["close"].ewm(span=EMA_TREND_PERIOD, adjust=False).mean()
    df["rsi6"] = _compute_wilder_rsi(df["close"].to_numpy(dtype=float), period=6)

    latest_date = df["dt"].iloc[-1][:10]
    prior_df = df[~df["dt"].str.startswith(latest_date)]
    today_df = df[df["dt"].str.startswith(latest_date)].copy().reset_index(drop=True)

    # 基于历史交易日滚动分位数 (P20 ~ P85) 自动标定当前 ETF 的波动率量程
    atr_low, atr_high, range_low, range_high = 0.13, 0.24, 1.2, 2.8
    if len(prior_df) >= 25:
        valid_parts = []
        day_ranges = []
        for _, g in prior_df.groupby(prior_df["dt"].str.slice(0, 10)):
            sub = g.iloc[14:] if len(g) > 20 else g
            valid_parts.append((sub["atr"] / sub["close"].clip(lower=1e-6)) * 100.0)
            if len(g) >= 120:
                r_open = g["prev_close"].iloc[0] if g["prev_close"].iloc[0] > 0 else g["open"].iloc[0]
                day_ranges.append(((g["high"].max() - g["low"].min()) / max(1e-6, r_open)) * 100.0)
        atr_series = pd.concat(valid_parts, ignore_index=True).dropna()
        if len(atr_series) >= 20:
            atr_low = float(np.percentile(atr_series, 20))
            atr_high = max(atr_low + 0.04, float(np.percentile(atr_series, 85)))
            imp_r_low = atr_low * 8.5
            imp_r_high = atr_high * 11.5
            if len(day_ranges) >= 2:
                range_low = 0.5 * float(np.percentile(day_ranges, 20)) + 0.5 * imp_r_low
                range_high = 0.5 * float(np.percentile(day_ranges, 85)) + 0.5 * imp_r_high
            else:
                range_low, range_high = imp_r_low, imp_r_high
            range_high = max(range_low + 0.4, range_high)

    cum_vol_shares = (today_df["vol"] * 100).cumsum().replace(0, np.nan)
    cum_amount = today_df["amount"].cumsum()
    today_df["vwap"] = (cum_amount / cum_vol_shares).fillna(today_df["close"])
    today_df["vwap_dev_pct"] = (today_df["close"] - today_df["vwap"]) / today_df["vwap"] * 100

    if not prior_df.empty:
        ref_prev_close = float(prior_df["close"].iloc[-1])
    elif api_pre_close and api_pre_close > 0:
        ref_prev_close = float(api_pre_close)
    elif today_df["prev_close"].iloc[0] > 0:
        ref_prev_close = float(today_df["prev_close"].iloc[0])
    else:
        ref_prev_close = float(today_df["open"].iloc[0])

    today_df["day_chg_pct"] = (today_df["close"] - ref_prev_close) / ref_prev_close * 100

    buy_signals = []
    sell_signals = []
    buy_armed_list = []
    sell_armed_list = []
    buy_muted_list = []
    sell_muted_list = []
    upper_sigs = []
    lower_sigs = []
    eff_cooldowns = []
    eff_mults = []
    vol_scores = []

    last_buy_idx = -999
    last_buy_price = float("inf")
    last_sell_idx = -999
    last_sell_price = float("-inf")

    buy_unlocked = True
    sell_unlocked = True

    buy_arm_idx = -999
    buy_arm_low = float("inf")

    sell_arm_idx = -999
    sell_arm_high = float("-inf")

    running_high = float("-inf")
    running_low = float("inf")
    smoothed_vol_score = None
    vol_alpha = 2.0 / (10.0 + 1.0)

    for idx, row in today_df.iterrows():
        safe_atr = max(1e-6, row["atr"])
        prev_row = today_df.iloc[idx - 1] if idx > 0 else row

        running_high = max(running_high, row["high"])
        running_low = min(running_low, row["low"])
        atr_pct = (safe_atr / max(1e-6, row["close"])) * 100.0
        atr_score = max(0.0, min(1.0, (atr_pct - atr_low) / max(1e-4, atr_high - atr_low)))

        day_range_pct = ((running_high - running_low) / max(1e-6, ref_prev_close)) * 100.0
        time_scale = np.sqrt(min(240.0, max(15.0, float(idx + 1))) / 240.0)
        low_range = range_low * time_scale
        high_range = range_high * time_scale
        range_score = max(0.0, min(1.0, (day_range_pct - low_range) / max(1e-4, high_range - low_range)))

        raw_vol_score = 0.65 * atr_score + 0.35 * range_score
        smoothed_vol_score = (
            raw_vol_score
            if smoothed_vol_score is None
            else vol_alpha * raw_vol_score + (1.0 - vol_alpha) * smoothed_vol_score
        )
        vol_scores.append(smoothed_vol_score)

        if AUTO_ADAPTIVE:
            eff_sig_mult = round(1.60 + (2.15 - 1.60) * smoothed_vol_score, 2)
            eff_cooldown_mins = int(round(7 + (15 - 7) * smoothed_vol_score))
            eff_rsi_low = int(round(31 - (31 - 22) * smoothed_vol_score))
        else:
            eff_sig_mult = SIG_MULT
            eff_cooldown_mins = COOLDOWN_MINS
            eff_rsi_low = RSI_LOW

        eff_rsi_high = 100 - eff_rsi_low
        upper_sigs.append(row["vwap"] + eff_sig_mult * safe_atr)
        lower_sigs.append(row["vwap"] - eff_sig_mult * safe_atr)
        eff_cooldowns.append(eff_cooldown_mins)
        eff_mults.append(eff_sig_mult)

        slope30 = (
            (row["ema30"] - today_df.loc[max(0, idx - 10), "ema30"]) / safe_atr
            if idx >= 5
            else 0.0
        )

        if row["close"] >= row["vwap"] - 0.5 * safe_atr or row["close"] <= last_buy_price - 1.5 * safe_atr:
            buy_unlocked = True
        if row["close"] <= row["vwap"] + 0.5 * safe_atr or row["close"] >= last_sell_price + 1.5 * safe_atr:
            sell_unlocked = True

        hm = row["dt"][11:16]
        is_bar_closed = (idx < len(today_df) - 1) or (hm >= "15:00")
        is_open_muted = MUTE_EDGE_SESSION and ("09:30" <= hm <= "09:35")
        is_buy_muted = is_open_muted or (MUTE_EDGE_SESSION and hm >= "14:35")
        is_sell_muted = is_open_muted or (MUTE_EDGE_SESSION and hm >= "14:55")
        buy_muted_list.append(is_buy_muted)
        sell_muted_list.append(is_sell_muted)

        # 1. 极值蓄力检测
        counter_trend_buy = slope30 < -0.45
        req_buy_mult = eff_sig_mult + (0.3 if counter_trend_buy else 0.0)
        req_buy_rsi = max(8, eff_rsi_low - (4 if counter_trend_buy else 0))

        if idx > 0 and not is_buy_muted and row["low"] <= row["vwap"] - req_buy_mult * safe_atr and row["rsi6"] <= req_buy_rsi:
            if idx - buy_arm_idx > CONFIRM_WINDOW:
                buy_arm_low = row["low"]
            else:
                buy_arm_low = min(buy_arm_low, row["low"])
            buy_arm_idx = idx

        counter_trend_sell = slope30 > 0.45
        req_sell_mult = eff_sig_mult + (0.3 if counter_trend_sell else 0.0)
        req_sell_rsi = min(92, eff_rsi_high + (4 if counter_trend_sell else 0))

        if idx > 0 and not is_sell_muted and row["high"] >= row["vwap"] + req_sell_mult * safe_atr and row["rsi6"] >= req_sell_rsi:
            if idx - sell_arm_idx > CONFIRM_WINDOW:
                sell_arm_high = row["high"]
            else:
                sell_arm_high = max(sell_arm_high, row["high"])
            sell_arm_idx = idx

        buy_armed_now = 0 <= idx - buy_arm_idx <= CONFIRM_WINDOW
        sell_armed_now = 0 <= idx - sell_arm_idx <= CONFIRM_WINDOW
        buy_armed_list.append(buy_armed_now)
        sell_armed_list.append(sell_armed_now)

        # 2. 已收盘 K 线突破 EMA(12) 确认（消除未收盘毛刺与 EMA5 滞后）
        buy_confirmed = (
            is_bar_closed
            and buy_armed_now
            and (row["close"] > row["ema12"])
            and (row["close"] >= row["open"])
            and (row["close"] > buy_arm_low)
            and (row["close"] < row["vwap"] - 0.5 * safe_atr)
            and not is_buy_muted
        )

        if buy_confirmed and buy_unlocked and (idx - last_buy_idx >= eff_cooldown_mins):
            buy_signals.append(True)
            last_buy_idx = idx
            last_buy_price = row["close"]
            buy_unlocked = False
            buy_arm_idx = -999
        else:
            buy_signals.append(False)

        sell_confirmed = (
            is_bar_closed
            and sell_armed_now
            and (row["close"] < row["ema12"])
            and (row["close"] <= row["open"])
            and (row["close"] < sell_arm_high)
            and (row["close"] > row["vwap"] + 0.5 * safe_atr)
            and not is_sell_muted
        )

        if sell_confirmed and sell_unlocked and (idx - last_sell_idx >= eff_cooldown_mins):
            sell_signals.append(True)
            last_sell_idx = idx
            last_sell_price = row["close"]
            sell_unlocked = False
            sell_arm_idx = -999
        else:
            sell_signals.append(False)

    today_df["upper_sig"] = upper_sigs
    today_df["lower_sig"] = lower_sigs
    today_df["eff_cooldown"] = eff_cooldowns
    today_df["eff_mult"] = eff_mults
    today_df["vol_score"] = vol_scores
    today_df["buy_signal"] = buy_signals
    today_df["sell_signal"] = sell_signals

    # 3. 空间硬前置 + MACD 柱状图实时拟合先手信号（先吸/背吸、先抛/背抛）
    _, extrema_map = fit_macd_and_detect_extrema(today_df["macd_hist"].to_numpy(dtype=float))
    pre_buy_tags = [""] * len(today_df)
    pre_sell_tags = [""] * len(today_df)
    last_bottom_info = None
    last_top_info = None
    last_pre_buy_idx = -999
    last_pre_sell_idx = -999

    for idx, row in today_df.iterrows():
        if row["buy_signal"] or row["sell_signal"]:
            continue
        ext = extrema_map.get(idx)
        if not ext:
            continue

        if ext["type"] == "bottom":
            is_div = (
                last_bottom_info is not None
                and idx - last_bottom_info["idx"] <= 45
                and row["low"] <= last_bottom_info["price"] * 1.0005
                and ext["val"] > last_bottom_info["val"] * 0.85
            )
            last_bottom_info = {"idx": idx, "price": row["low"], "val": ext["val"]}
            if buy_armed_list[idx] and not buy_muted_list[idx] and idx - last_pre_buy_idx >= 8:
                last_pre_buy_idx = idx
                pre_buy_tags[idx] = "背吸" if is_div else "先吸"
        elif ext["type"] == "top":
            is_div = (
                last_top_info is not None
                and idx - last_top_info["idx"] <= 45
                and row["high"] >= last_top_info["price"] * 0.9995
                and ext["val"] < last_top_info["val"] * 0.85
            )
            last_top_info = {"idx": idx, "price": row["high"], "val": ext["val"]}
            if sell_armed_list[idx] and not sell_muted_list[idx] and idx - last_pre_sell_idx >= 8:
                last_pre_sell_idx = idx
                pre_sell_tags[idx] = "背抛" if is_div else "先抛"

    today_df["pre_buy_tag"] = pre_buy_tags
    today_df["pre_sell_tag"] = pre_sell_tags
    return today_df


def send_phone_push(title: str, content: str) -> bool:
    """向企业微信群机器人发送推送通知"""
    token = PUSH_TOKEN.strip()
    if not token or "填入" in token:
        print("[警告] 未配置有效 PUSH_TOKEN，跳过企业微信推送。")
        return False

    try:
        webhook_url = (
            token
            if token.startswith("http")
            else f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={token}"
        )
        payload = {
            "msgtype": "text",
            "text": {
                "content": f"{title}\n\n{content}",
            },
        }
        resp = HTTP.post(webhook_url, json=payload, timeout=(3, 6))
        res = resp.json()
        ok = res.get("errcode") == 0
        print(f"[推送结果-企业微信] {'成功' if ok else res}")
        return ok
    except Exception as e:
        print(f"[推送异常] {e}")
    return False


def run_server():
    token_status = f"已配置(长度:{len(PUSH_TOKEN)})" if (PUSH_TOKEN and "填入" not in PUSH_TOKEN) else "未配置"
    if "--test" in sys.argv:
        print(f"正在发送服务端测试推送... | PUSH_TOKEN: {token_status}")
        send_phone_push(
            f"▲ 低吸 | {ETF_CODE} (测试)",
            "涨跌幅: -1.25% | 触发价: 0.785",
        )
        return

    session_mode = "--session" in sys.argv
    start_bj = get_beijing_now()
    print(
        f"[{start_bj.strftime('%Y-%m-%d %H:%M:%S')} CST] 启动 {ETF_CODE} 通用双模做T监控 "
        f"(三源防拦截 | session_mode={session_mode} | PUSH_TOKEN:{token_status})..."
    )
    sent_alerts = set()
    last_pushed_buy_ts = 0.0
    last_pushed_sell_ts = 0.0
    last_pushed_pre_buy_ts = 0.0
    last_pushed_pre_sell_ts = 0.0

    while True:
        now = get_beijing_now()
        today_str = now.strftime("%Y-%m-%d")
        hm_now = now.strftime("%H:%M")

        if not is_trading_time(now):
            if session_mode and is_pre_session_wait(now):
                print(f"[{now.strftime('%H:%M:%S')} CST] 提前唤醒，等待开盘时段自动启动盯盘...")
                time.sleep(30)
                continue
            if session_mode:
                print(f"[{now.strftime('%H:%M:%S')} CST] 当前半场交易时段已结束，自动退出以节省 GitHub Actions 额度。")
                break
            time.sleep(30)
            continue

        try:
            name, raw_df, src_name, api_pre_close = fetch_1m_kline(ETF_CODE)
            if raw_df.empty:
                time.sleep(POLL_INTERVAL)
                continue

            latest_bar_date = raw_df["dt"].iloc[-1][:10]
            if latest_bar_date != today_str:
                if session_mode and hm_now >= "09:45":
                    print(f"[{now.strftime('%H:%M:%S')} CST] 今日({today_str})无实时行情数据（节假日休市），自动退出。")
                    break
                print(f"[{now.strftime('%H:%M:%S')}|{src_name}] 等待 {today_str} 集合竞价首根行情...")
                time.sleep(POLL_INTERVAL)
                continue

            today_df = analyze_signals(raw_df, api_pre_close=api_pre_close)
            check_rows = today_df.tail(3)

            for _, row in check_rows.iterrows():
                if not row["dt"].startswith(today_str):
                    continue

                now_ts = time.time()
                chg_pct = row["day_chg_pct"]

                # 1. 精选确认信号（最高优先级）
                sig_type = None
                if row["buy_signal"]:
                    sig_type = "BUY"
                elif row["sell_signal"]:
                    sig_type = "SELL"

                if sig_type:
                    alert_key = (row["dt"], sig_type)
                    is_buy = sig_type == "BUY"
                    last_ts = last_pushed_buy_ts if is_buy else last_pushed_sell_ts
                    cooldown_secs = float(row["eff_cooldown"]) * 60.0

                    if alert_key not in sent_alerts and (now_ts - last_ts >= cooldown_secs):
                        sent_alerts.add(alert_key)
                        if is_buy:
                            last_pushed_buy_ts = now_ts
                        else:
                            last_pushed_sell_ts = now_ts

                        title = f"{'▲ 精选低吸' if is_buy else '▼ 精选高抛'} | {ETF_CODE}"
                        body = f"涨跌幅: {chg_pct:+.2f}% | 触发价: {row['close']:.3f}"
                        print(f"\n[{now.strftime('%H:%M:%S')}] {title} | {body}\n")
                        send_phone_push(title, body)
                    continue

                # 2. 空间硬前置后的 MACD 先手信号（先吸/背吸、先抛/背抛）
                if row["pre_buy_tag"]:
                    tag = row["pre_buy_tag"]
                    alert_key = (row["dt"], f"PRE_BUY_{tag}")
                    if alert_key not in sent_alerts and (now_ts - last_pushed_pre_buy_ts >= 480.0):
                        sent_alerts.add(alert_key)
                        last_pushed_pre_buy_ts = now_ts
                        title = f"⚡ {tag}（刺穿下轨+MACD拐头） | {ETF_CODE}"
                        body = f"涨跌幅: {chg_pct:+.2f}% | 触发价: {row['close']:.3f}"
                        print(f"\n[{now.strftime('%H:%M:%S')}] {title} | {body}\n")
                        send_phone_push(title, body)
                elif row["pre_sell_tag"]:
                    tag = row["pre_sell_tag"]
                    alert_key = (row["dt"], f"PRE_SELL_{tag}")
                    if alert_key not in sent_alerts and (now_ts - last_pushed_pre_sell_ts >= 480.0):
                        sent_alerts.add(alert_key)
                        last_pushed_pre_sell_ts = now_ts
                        title = f"⚡ {tag}（刺穿上轨+MACD拐头） | {ETF_CODE}"
                        body = f"涨跌幅: {chg_pct:+.2f}% | 触发价: {row['close']:.3f}"
                        print(f"\n[{now.strftime('%H:%M:%S')}] {title} | {body}\n")
                        send_phone_push(title, body)

            latest = today_df.iloc[-1]
            v_score = latest["vol_score"]
            regime_str = "温和震荡" if v_score < 0.35 else ("剧烈波动" if v_score > 0.68 else "常规波动")
            mode_tag = (
                f"自适应:{regime_str}({int(round(v_score * 100))}%) ±{latest['eff_mult']:.2f}x"
                if AUTO_ADAPTIVE
                else f"固定 ±{latest['eff_mult']:.2f}x"
            )
            print(
                f"[{now.strftime('%H:%M:%S')}|{src_name}] {ETF_CODE} 现价:{latest['close']:.3f} | "
                f"VWAP:{latest['vwap']:.3f} ({latest['vwap_dev_pct']:+.2f}%) | "
                f"通道:[{latest['lower_sig']:.3f}~{latest['upper_sig']:.3f}] | RSI6:{latest['rsi6']:.1f} | {mode_tag}"
            )

        except Exception as e:
            print(f"[{now.strftime('%H:%M:%S')}] 监控循环异常: {e}")

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    run_server()
