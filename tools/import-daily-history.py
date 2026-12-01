# -*- coding: utf-8 -*-
"""mookquant * 日线历史导入器（回测预赛的数据准备）

为什么需要它：回测引擎 `datafeed.fetch_bars()` 的优先级是
「SQLite 缓存 → xtquant → 空」。没有 QMT 客户端时 xtquant 拿不到数据，
于是整条回测链路直接返回空 —— 但**只要缓存里有数据，回测就能跑**。
所以这里的目标不是新写数据源，而是把数据喂进引擎已有的缓存表。

数据来源（按优先级）：
  1. `eastmoney`（默认）：东财公开日线接口，免费、无需 key、数据到最近交易日
  2. `tdx`：本地通达信 vipdoc/{sh,sz}/lday/*.day（离线，但取决于最后下载日期）
     —— 本机 D:\\zd_pazq_hy 的数据截止 2026-06-18，比在线源旧约 5 个月

用法：
  python tools/import-daily-history.py --symbols sh601288,sz000001,sh600000
  python tools/import-daily-history.py --universe 50 --start 2023-01-01
  python tools/import-daily-history.py --symbols sz000001 --source tdx --tdx-root D:\\zd_pazq_hy
  python tools/import-daily-history.py --symbols sz000001 --dry-run     # 只取数不入库

写入口径与引擎一致：code=xtcode（600519.SH）、period=1d、dividend_type=front_ratio、
spec_version=datafeed.DATA_SPEC_VERSION（不一致会被引擎判为"缓存过期"而忽略）。
"""

import argparse
import json
import os
import struct
import sys
import time
import urllib.parse
import urllib.request

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE_DIR = os.path.join(PROJECT_ROOT, "bridge")
if BRIDGE_DIR not in sys.path:
    sys.path.insert(0, BRIDGE_DIR)

import db as db_cache  # noqa: E402  (bridge/db.py)
from data.datafeed import DATA_SPEC_VERSION  # noqa: E402

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120 Safari/537.36"
HISTORY_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
DIVIDEND_TYPE = "front_ratio"


# ---------------------------------------------------------------- 代码转换

def to_xtcode(symbol):
    """UI 码 → xtquant 码：sh600519 → 600519.SH"""
    s = str(symbol or "").strip().lower()
    if "." in s:
        code, mk = s.split(".", 1)
        return "{}.{}".format(code, mk.upper())
    if len(s) >= 8 and s[:2] in ("sh", "sz", "bj"):
        return "{}.{}".format(s[2:], s[:2].upper())
    return ""


def to_secid(symbol):
    """UI 码 → 东财 secid：sh600519 → 1.600519"""
    s = str(symbol or "").strip().lower()
    if s.startswith("sh"):
        return "1." + s[2:]
    if s.startswith("sz"):
        return "0." + s[2:]
    if s.startswith("bj"):
        return "0." + s[2:]
    if len(s) == 6 and s.isdigit():
        # 无前缀时按 6/9 开头归沪、其余归深（与项目 inferMarket 口径一致）
        return ("1." if s[0] in "69" else "0.") + s
    return ""


# ---------------------------------------------------------------- 数据源：东财

def fetch_eastmoney(symbol, limit=5000, timeout=15, retries=3, fqt=1):
    """拉取前复权日线（fqt=1），返回 bars（未按日期过滤）"""
    secid = to_secid(symbol)
    if not secid:
        return []
    query = urllib.parse.urlencode({
        "secid": secid, "klt": 101, "fqt": fqt,
        "beg": 0, "end": 20500101, "lmt": limit,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
        "_": int(time.time() * 1000),
    })
    last_err = None
    payload = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(HISTORY_URL + "?" + query, headers={
                "User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except Exception as e:
            last_err = e
            # 反爬常见表现是直接断连，退避后重试
            time.sleep(1.0 * (attempt + 1))
    if payload is None:
        raise RuntimeError("东财日线请求失败（重试 {} 次）: {}".format(retries, last_err))
    klines = ((payload or {}).get("data") or {}).get("klines") or []
    bars = []
    for line in klines:
        p = str(line).split(",")
        if len(p) < 7:
            continue
        try:
            bars.append({
                "date": p[0][:10],
                "open": float(p[1]),
                "high": float(p[3]),
                "low": float(p[4]),
                "close": float(p[2]),
                "volume": float(p[5]) * 100.0,   # 手 → 股
                "amount": float(p[6]),
            })
        except (TypeError, ValueError):
            continue
    # 接口在 beg=0 时可能忽略 lmt，截尾到 limit
    return bars[-limit:]


# ---------------------------------------------------------------- 数据源：本地通达信

def fetch_tdx(symbol, tdx_root, limit=5000):
    """解析本地通达信 .day（32 字节定长记录），返回 bars"""
    m = to_xtcode(symbol).split(".")[0]
    mk = to_xtcode(symbol).split(".")[1].lower()
    if not m or mk not in ("sh", "sz", "bj"):
        return []
    path = os.path.join(tdx_root, "vipdoc", mk, "lday", "{}{}.day".format(mk, m))
    if not os.path.exists(path):
        return []
    bars = []
    with open(path, "rb") as f:
        raw = f.read()
    for off in range(0, len(raw) - 31, 32):
        d, o, h, l, c, amount, vol, _ = struct.unpack("<IIIIIfII", raw[off:off + 32])
        if d < 19900101:
            continue
        bars.append({
            "date": "{}-{}-{}".format(str(d)[:4], str(d)[4:6], str(d)[6:8]),
            "open": o / 100.0, "high": h / 100.0, "low": l / 100.0, "close": c / 100.0,
            "volume": float(vol), "amount": float(amount),
        })
    return bars[-limit:]


# ---------------------------------------------------------------- 主流程

def pick_universe(n, start="2024-01-01"):
    """从本地股票列表里挑流动性较好的一批（按代码排序取前 n，仅用于预赛起步）"""
    cache_file = os.path.join(PROJECT_ROOT, "config", "stocks_cache.json")
    if not os.path.exists(cache_file):
        return []
    with open(cache_file, "r", encoding="utf-8") as f:
        arr = json.load(f)
    symbols = []
    for it in arr:
        code = str(it.get("code") or it.get("symbol") or "")
        code = code.strip().lower()
        if code.startswith(("sh6", "sz0", "sz3")):
            symbols.append(code)
    return symbols[:n]


def in_range(bars, start, end):
    out = []
    for b in bars:
        if start and b["date"] < start:
            continue
        if end and b["date"] > end:
            continue
        out.append(b)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="", help="逗号分隔，如 sh601288,sz000001")
    ap.add_argument("--universe", type=int, default=0, help="从本地列表取前 N 只")
    ap.add_argument("--universe-file", default="", help="JSON 股票池文件（如 config/prescreen-universe.json）")
    ap.add_argument("--source", choices=["eastmoney", "tdx"], default="eastmoney")
    ap.add_argument("--tdx-root", default=r"D:\zd_pazq_hy")
    ap.add_argument("--start", default="2023-01-01")
    ap.add_argument("--end", default="")
    ap.add_argument("--limit", type=int, default=5000, help="每只最多取多少根")
    ap.add_argument("--sleep", type=float, default=0.25, help="每次请求间隔（秒），防 112 频控")
    ap.add_argument("--dividend", choices=["front_ratio", "none", "back"], default="",
                    help="复权口径；缺省时东财用 front_ratio、TDX 用 none")
    ap.add_argument("--refresh", action="store_true", help="先删除该标的旧数据再写入（前复权会随分红变化，必须整体替换）")
    ap.add_argument("--dry-run", action="store_true", help="只取数打印，不写库")
    ap.add_argument("--skip-existing", action="store_true", help="缓存里已覆盖到目标区间的标的跳过")
    args = ap.parse_args()

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    if not symbols and args.universe_file:
        with open(args.universe_file, "r", encoding="utf-8") as f:
            symbols = [str(s).strip() for s in (json.load(f).get("symbols") or []) if str(s).strip()]
    if not symbols and args.universe:
        symbols = pick_universe(args.universe, args.start)
    if not symbols:
        print("没有标的：用 --symbols 或 --universe 指定")
        return 2

    print("来源={} 标的数={} 区间={}~{} spec_version={}".format(
        args.source, len(symbols), args.start, args.end or "最新", DATA_SPEC_VERSION))
    ok = fail = 0
    total_rows = 0
    for i, sym in enumerate(symbols, 1):
        try:
            if args.source == "tdx":
                bars = fetch_tdx(sym, args.tdx_root, args.limit)
            else:
                fqt = {"none": 0, "front_ratio": 1, "back": 2}.get(args.dividend, 1)
                bars = fetch_eastmoney(sym, args.limit, fqt=fqt)
                time.sleep(args.sleep)
            bars = in_range(bars, args.start, args.end)
            if not bars:
                print("[{}/{}] {} 无数据".format(i, len(symbols), sym))
                fail += 1
                continue
            code = to_xtcode(sym)
            div = args.dividend or ("none" if args.source == "tdx" else DIVIDEND_TYPE)
            if args.skip_existing and not args.dry_run:
                latest = db_cache.get_latest_date(code, "1d", DIVIDEND_TYPE)
                if latest and latest >= bars[-1]["date"] and bars[0]["date"] >= args.start:
                    print("[{}/{}] {} 已有数据（{}~{}），跳过".format(i, len(symbols), sym, bars[0]["date"], latest))
                    ok += 1
                    continue
            if args.dry_run:
                print("[{}/{}] {} 取到 {} 根 {}~{}".format(
                    i, len(symbols), sym, len(bars), bars[0]["date"], bars[-1]["date"]))
            else:
                if args.refresh:
                    db_cache.delete_bars(code, "1d", div)
                added = db_cache.save_bars(code, "1d", bars, dividend_type=div,
                                           spec_version=DATA_SPEC_VERSION)
                total_rows += added
                print("[{}/{}] {} 取到 {} 根({}~{}), 新入库 {} 根".format(
                    i, len(symbols), sym, len(bars), bars[0]["date"], bars[-1]["date"], added))
            ok += 1
        except Exception as e:
            fail += 1
            print("[{}/{}] {} 失败: {}".format(i, len(symbols), sym, e))
    print("完成：成功 {} 只，失败 {} 只，新增入库 {} 根".format(ok, fail, total_rows))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
