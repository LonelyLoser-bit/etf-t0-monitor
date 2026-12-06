#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
588170 科创半导体ETF华夏 · 服务端 / GitHub Actions 无人值守做T监控与手机推送脚本
特性：
1. 三源自动容灾防拦截：东方财富 -> 腾讯财经 -> 新浪财经 1分钟K线自动切换，免疫海外机房 IP 限流
2. 完整复刻四重降噪引擎：精准日内 VWAP + ATR(14)通道 + RSI(6)共振 + 冷却回归重置锁 + 首尾盘静默
3. 支持 GitHub Secrets 环境变量注入与云端分时段自动退出（--session 模式），0 成本白嫖 GitHub Actions
"""

import os
import sys
import time
import urllib.parse
import datetime
import requests
import numpy as np
import pandas as pd

# ==================== 核心配置区（优先读取环境变量 / GitHub Secrets） ====================
ETF_CODE = (os.getenv("ETF_CODE") or "588170").strip()
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL") or "15")

# 手机推送配置（默认使用企业微信群机器人 wecom，也兼容 pushplus / serverchan / bark）
PUSH_PROVIDER = (os.getenv("PUSH_PROVIDER") or "wecom").strip()
PUSH_TOKEN = (os.getenv("PUSH_TOKEN") or "在这里填入企业微信机器人Webhook或key").strip()

# 四重降噪策略参数（默认：极简精选档，每天约 2~4 次高胜率信号）
ATR_PERIOD = 14                  # ATR 周期
SIG_MULT = 2.2                   # 强信号通道倍数（VWAP ± 2.2 * ATR）
RESET_MULT = 0.8                 # 回归重置带倍数（价格需回到 VWAP ± 0.8 * ATR 内才解锁下次同类信号）
COOLDOWN_MINS = 15               # 同向信号最小冷却时间（分钟）
RSI_LOW = 22                     # 超卖阈值（高抛超买阈值自动为 100 - RSI_LOW = 78）
MUTE_EDGE_SESSION = True         # 是否屏蔽 09:30~09:35 与 14:50~15:00 垃圾撮合时段
# ===============================================================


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
    """强制获取北京时间（UTC+8），确保在海外服务器或 GitHub Actions（UTC时区）时间准确"""
    utc_now = datetime.datetime.now(datetime.timezone.utc)
    return utc_now + datetime.timedelta(hours=8)


def is_trading_time(now: datetime.datetime) -> bool:
    """判断当前是否处于 A 股交易时段（含前后2分钟缓冲）"""
    if now.weekday() >= 5:  # 周六、周日休市
        return False
    hm = now.strftime("%H:%M")
    morning = "09:28" <= hm <= "11:32"
    afternoon = "12:58" <= hm <= "15:02"
    return morning or afternoon


def fetch_from_eastmoney(code: str) -> tuple[str, pd.DataFrame]:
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
        "lmt": "260",
    }
    resp = HTTP.get(url, params=params, timeout=5)
    data = resp.json()
    if not data or not data.get("data") or not data["data"].get("klines"):
        return code, pd.DataFrame()

    name = data["data"].get("name", code)
    rows = [line.split(",") for line in data["data"]["klines"]]
    df = pd.DataFrame(rows, columns=["dt", "open", "close", "high", "low", "vol", "amount"])
    for col in ["open", "close", "high", "low", "vol", "amount"]:
        df[col] = df[col].astype(float)
    return name, df


def fetch_from_tencent(code: str) -> tuple[str, pd.DataFrame]:
    """数据源2：腾讯财经 1 分钟 K 线（海外机房抗封锁极强）"""
    sym = get_symbol_prefix(code)
    url = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
    params = {"param": f"{sym},m1,,260"}
    resp = HTTP.get(url, params=params, timeout=5)
    data = resp.json()
    node = data.get("data", {}).get(sym, {})
    klines = node.get("m1", [])
    if not klines:
        return code, pd.DataFrame()

    name = node.get("qt", {}).get(sym, [code, code])[1] if isinstance(node.get("qt"), dict) else code
    records = []
    for item in klines:
        # 腾讯时间格式: 202612041459 -> 2026-12-04 14:59
        raw_t = str(item[0])
        dt = f"{raw_t[:4]}-{raw_t[4:6]}-{raw_t[6:8]} {raw_t[8:10]}:{raw_t[10:12]}"
        o, c, h, l, vol = float(item[1]), float(item[2]), float(item[3]), float(item[4]), float(item[5])
        amt = float(item[7]) if len(item) > 7 and item[7] else (vol * 100 * (o + c + h + l) / 4.0)
        records.append([dt, o, c, h, l, vol, amt])

    df = pd.DataFrame(records, columns=["dt", "open", "close", "high", "low", "vol", "amount"])
    return name, df


def fetch_from_sina(code: str) -> tuple[str, pd.DataFrame]:
    """数据源3：新浪财经 1 分钟 K 线（备用兜底）"""
    sym = get_symbol_prefix(code)
    url = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
    params = {"symbol": sym, "scale": "1", "ma": "no", "datalen": "260"}
    resp = HTTP.get(url, params=params, timeout=5)
    klines = resp.json()
    if not isinstance(klines, list) or len(klines) == 0:
        return code, pd.DataFrame()

    records = []
    for item in klines:
        dt = item["day"][:16]
        o, c, h, l = float(item["open"]), float(item["close"]), float(item["high"]), float(item["low"])
        # 新浪 volume 单位为“股”，统一换算为“手”（除以100）
        vol_hands = float(item["volume"]) / 100.0
        amt = float(item["volume"]) * ((o + c + h + l) / 4.0)
        records.append([dt, o, c, h, l, vol_hands, amt])

    df = pd.DataFrame(records, columns=["dt", "open", "close", "high", "low", "vol", "amount"])
    return code, df


def fetch_1m_kline(code: str) -> tuple[str, pd.DataFrame, str]:
    """三源容灾拉取 1 分钟 K 线，任一接口被海外 IP 拦截自动秒切下一个"""
    sources = [
        ("东财", fetch_from_eastmoney),
        ("腾讯", fetch_from_tencent),
        ("新浪", fetch_from_sina),
    ]
    last_err = None
    for src_name, fetcher in sources:
        try:
            name, df = fetcher(code)
            if not df.empty:
                return name, df, src_name
        except Exception as e:
            last_err = f"{src_name}异常({e})"
            continue
    raise RuntimeError(f"三个数据源均拉取失败，最后错误: {last_err}")


def analyze_signals(df: pd.DataFrame) -> pd.DataFrame:
    """计算精准日内 VWAP、ATR(14)、RSI(6) 并运行四重降噪信号状态机"""
    # 1. 跨日计算 ATR(14) 与 Wilder RSI(6)
    prev_close = df["close"].shift(1).fillna(df["open"])
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev_close).abs(),
        (df["low"] - prev_close).abs(),
    ], axis=1).max(axis=1)
    df["atr"] = tr.ewm(span=ATR_PERIOD, adjust=False).mean()

    delta = df["close"].diff().fillna(0.0)
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1 / 6, min_periods=1, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / 6, min_periods=1, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    df["rsi6"] = (100 - (100 / (1 + rs))).fillna(50.0)

    # 2. 严格截取最新交易日数据计算日内累计 VWAP
    latest_date = df["dt"].iloc[-1][:10]
    today_df = df[df["dt"].str.startswith(latest_date)].copy().reset_index(drop=True)

    cum_shares = (today_df["vol"] * 100).cumsum().replace(0, np.nan)
    cum_amount = today_df["amount"].cumsum()
    today_df["vwap"] = (cum_amount / cum_shares).fillna(today_df["close"])
    today_df["vwap_dev_pct"] = (today_df["close"] - today_df["vwap"]) / today_df["vwap"] * 100

    today_df["upper_sig"] = today_df["vwap"] + SIG_MULT * today_df["atr"]
    today_df["lower_sig"] = today_df["vwap"] - SIG_MULT * today_df["atr"]

    # 3. 逐根扫描状态机（加入冷却期与回归重置锁）
    buy_signals = []
    sell_signals = []
    last_buy_idx = -999
    last_sell_idx = -999
    buy_reset_ready = True
    sell_reset_ready = True
    rsi_high = 100 - RSI_LOW

    for idx, row in today_df.iterrows():
        # 检查是否回归到 VWAP ± RESET_MULT * ATR 缓冲带内
        if row["close"] >= row["vwap"] - RESET_MULT * row["atr"]:
            buy_reset_ready = True
        if row["close"] <= row["vwap"] + RESET_MULT * row["atr"]:
            sell_reset_ready = True

        hm = row["dt"][11:16]
        is_muted = MUTE_EDGE_SESSION and (("09:30" <= hm <= "09:35") or ("14:50" <= hm <= "15:00"))

        full_range = max(1e-6, row["high"] - row["low"])
        lower_shadow = (min(row["open"], row["close"]) - row["low"]) / full_range
        upper_shadow = (row["high"] - max(row["open"], row["close"])) / full_range
        bull_rev = (lower_shadow >= 0.35) or (row["close"] > row["open"])
        bear_rev = (upper_shadow >= 0.35) or (row["close"] < row["open"])

        raw_buy = (
            idx > 0
            and not is_muted
            and row["low"] <= row["lower_sig"]
            and row["rsi6"] <= RSI_LOW
            and bull_rev
        )
        if raw_buy and buy_reset_ready and (idx - last_buy_idx >= COOLDOWN_MINS):
            buy_signals.append(True)
            last_buy_idx = idx
            buy_reset_ready = False
        else:
            buy_signals.append(False)

        raw_sell = (
            idx > 0
            and not is_muted
            and row["high"] >= row["upper_sig"]
            and row["rsi6"] >= rsi_high
            and bear_rev
        )
        if raw_sell and sell_reset_ready and (idx - last_sell_idx >= COOLDOWN_MINS):
            sell_signals.append(True)
            last_sell_idx = idx
            sell_reset_ready = False
        else:
            sell_signals.append(False)

    today_df["buy_signal"] = buy_signals
    today_df["sell_signal"] = sell_signals
    return today_df


def send_phone_push(title: str, content: str) -> bool:
    """向手机发送推送通知（支持企业微信群机器人、PushPlus、Server酱、Bark）"""
    token = PUSH_TOKEN.strip()
    if not token or "填入" in token:
        print("[警告] 未配置有效 PUSH_TOKEN，跳过手机推送。")
        return False

    try:
        if PUSH_PROVIDER == "wecom":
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
            resp = HTTP.post(webhook_url, json=payload, timeout=8)
            res = resp.json()
            ok = res.get("errcode") == 0
            print(f"[推送结果-企业微信] {'成功' if ok else res}")
            return ok

        elif PUSH_PROVIDER == "pushplus":
            resp = HTTP.post(
                "https://www.pushplus.plus/send",
                json={"token": token, "title": title, "content": content, "template": "txt"},
                timeout=8,
            )
            res = resp.json()
            ok = res.get("code") == 200
            print(f"[推送结果-PushPlus] {'成功' if ok else res}")
            return ok

        elif PUSH_PROVIDER == "serverchan":
            resp = HTTP.post(
                f"https://sctapi.ftqq.com/{token}.send",
                data={"title": title, "desp": content},
                timeout=8,
            )
            res = resp.json()
            ok = res.get("code") == 0
            print(f"[推送结果-Server酱] {'成功' if ok else res}")
            return ok

        elif PUSH_PROVIDER == "bark":
            base = token.rstrip("/") if token.startswith("http") else f"https://api.day.app/{token}"
            url = f"{base}/{urllib.parse.quote(title)}/{urllib.parse.quote(content)}?sound=bell&group=ETF_T0"
            resp = HTTP.get(url, timeout=8)
            ok = resp.status_code == 200
            print(f"[推送结果-Bark] {'成功' if ok else resp.text}")
            return ok

        elif PUSH_PROVIDER == "custom":
            url = token.replace("{title}", urllib.parse.quote(title)).replace("{content}", urllib.parse.quote(content))
            resp = HTTP.get(url, timeout=8)
            print(f"[推送结果-自定义] HTTP {resp.status_code}")
            return resp.status_code == 200

    except Exception as e:
        print(f"[推送异常] {e}")
    return False


def run_server():
    # 支持命令行 --test 参数快速验证手机是否能收到推送
    if "--test" in sys.argv:
        print("正在发送服务端测试推送...")
        send_phone_push(
            f"【服务端就绪】{ETF_CODE} 24小时做T监控已连接",
            f"测试时间(北京时间): {get_beijing_now().strftime('%Y-%m-%d %H:%M:%S')}\n策略档位: ±{SIG_MULT}x ATR + RSI(6)≤{RSI_LOW} + {COOLDOWN_MINS}分钟冷却",
        )
        return

    # --session 模式专为 GitHub Actions 设计：当前半场交易结束自动退出释放免费额度
    session_mode = "--session" in sys.argv
    start_bj = get_beijing_now()
    print(f"[{start_bj.strftime('%Y-%m-%d %H:%M:%S')} CST] 启动 {ETF_CODE} 做T监控 (三源防拦截 | session_mode={session_mode})...")
    sent_alerts = set()  # 记录已推送的 (dt, signal_type) 防止重复发送

    while True:
        now = get_beijing_now()

        # 非交易时段处理
        if not is_trading_time(now):
            if session_mode:
                print(f"[{now.strftime('%H:%M:%S')} CST] 当前半场交易时段已结束，自动退出以节省 GitHub Actions 额度。")
                break
            time.sleep(30)
            continue

        try:
            name, raw_df, src_name = fetch_1m_kline(ETF_CODE)
            if raw_df.empty:
                time.sleep(POLL_INTERVAL)
                continue

            today_df = analyze_signals(raw_df)
            # 检查最新已收盘或正在跳动的最后两根 K 线，防止跨分钟边界漏掉信号
            check_rows = today_df.tail(2)

            for _, row in check_rows.iterrows():
                sig_type = None
                if row["buy_signal"]:
                    sig_type = "BUY"
                elif row["sell_signal"]:
                    sig_type = "SELL"

                if sig_type:
                    alert_key = (row["dt"], sig_type)
                    if alert_key not in sent_alerts:
                        sent_alerts.add(alert_key)
                        t_hm = row["dt"][11:16]
                        is_buy = sig_type == "BUY"
                        title = (
                            f"{'▲ 精选低吸买点' if is_buy else '▼ 精选高抛卖点'} | "
                            f"{ETF_CODE} {name} ({row['close']:.3f})"
                        )
                        body = (
                            f"触发时间: {t_hm} (数据源:{src_name})\n"
                            f"当前价格: {row['close']:.3f} (偏离VWAP {row['vwap_dev_pct']:+.2f}%)\n"
                            f"日内VWAP: {row['vwap']:.3f}\n"
                            f"ATR通道: [{row['lower_sig']:.3f} ~ {row['upper_sig']:.3f}]\n"
                            f"RSI(6): {row['rsi6']:.1f}\n"
                            f"操作参考: {'急跌触底共振，可考虑低吸，反弹至VWAP附近兑现' if is_buy else '脉冲冲高滞涨，可考虑高抛底仓，回落至VWAP附近接回'}"
                        )
                        print(f"\n[{now.strftime('%H:%M:%S')}] {title}\n{body}\n")
                        send_phone_push(title, body)

            latest = today_df.iloc[-1]
            print(
                f"[{now.strftime('%H:%M:%S')}|{src_name}] {ETF_CODE} 现价:{latest['close']:.3f} | "
                f"VWAP:{latest['vwap']:.3f} ({latest['vwap_dev_pct']:+.2f}%) | "
                f"通道:[{latest['lower_sig']:.3f}~{latest['upper_sig']:.3f}] | RSI6:{latest['rsi6']:.1f}"
            )

        except Exception as e:
            print(f"[{now.strftime('%H:%M:%S')}] 监控循环异常: {e}")

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    run_server()
