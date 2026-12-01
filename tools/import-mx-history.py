# -*- coding: utf-8 -*-
"""mookquant * 妙想历史日线导入器（走「金融数据」skill 的 REST）

为什么用它而不是东财 push2his：
  · 东财按源 IP 限流并会临时封禁，批量拉历史时 150 只里 117 只被断连；
  · 妙想是**带 apikey 的官方接口**，一次调用能返回 1188 行日线（4.8 年），
    145 只标的只需 145 次调用 —— 金融数据 skill 基础额度正好 150/天。

接口与口径（2026-12-01 实测确认）：
  POST {MX_API_URL}/api/claw/query
  body {"toolQuery": "贵州茅台600519 2022年1月4日至2026年12月1日 每个交易日的开盘价、最高价、最低价、收盘价、成交量"}
  → data.data.searchDataResultDTO.dataTableDTOList[0]
      .rawTable = {326269:[开盘], 326339:[最高], 326386:[最低], 325898:[收盘], 324785:[成交量]}
      .table.headName = ["2026-06-18(日)", ...]   # 降序
  列码是固定的；数值与本地通达信**逐值一致 → 妙想给的是不复权价**。
  不复权的好处是历史值永不改变，同一规则任何时候回测结果都一样（前复权会随分红漂移）。

额度提醒：金融数据 skill 基础档 150 次/天、Pro 档 500 次/天。一个标的 = 1 次调用。

用法：
  python tools/import-mx-history.py --symbols sh600519 --start 2022-01-01 --dry-run
  python tools/import-mx-history.py --universe-file config/universe-smallcap.json --start 2022-01-01 --limit 140
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE_DIR = os.path.join(PROJECT_ROOT, "bridge")
if BRIDGE_DIR not in sys.path:
    sys.path.insert(0, BRIDGE_DIR)

import db as db_cache  # noqa: E402
from data.datafeed import DATA_SPEC_VERSION  # noqa: E402

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120 Safari/537.36"
DIVIDEND_TYPE = "none"  # 妙想返回不复权价

# 妙想日线表的固定列码（与通达信逐值校验过）
COL_OPEN = "326269"
COL_HIGH = "326339"
COL_LOW = "326386"
COL_CLOSE = "325898"
COL_VOLUME = "324785"


def load_env():
    env_path = os.path.join(PROJECT_ROOT, ".env")
    if not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            os.environ.setdefault(k, v)


def to_xtcode(symbol):
    s = str(symbol or "").strip().lower()
    if s.startswith(("sh", "sz", "bj")) and len(s) >= 8:
        return "{}.{}".format(s[2:], s[:2].upper())
    if "." in s:
        code, mk = s.split(".", 1)
        return "{}.{}".format(code, mk.upper())
    return ""


def code6(symbol):
    return to_xtcode(symbol).split(".")[0]


def name_hint(symbol):
    """查询里带名称命中率更高；没有名称时只给代码也能查到"""
    return str(symbol)


def cn_date(iso):
    """"2022-01-01" -> "2022年1月1日"（接口对中文日期更稳）"""
    y, m, d = iso.split("-")
    return "{}年{}月{}日".format(y, int(m), int(d))


def build_query(symbol, name, start, end):
    code = code6(symbol)
    who = "{} {}".format(name or "", code).strip()
    return ("{} {}至{} 每个交易日的开盘价、最高价、最低价、收盘价、成交量"
            .format(who, cn_date(start), cn_date(end)))


def post_query(tool_query, retries=3, timeout=90):
    base = (os.environ.get("MX_API_URL") or "https://mkapi2.dfcfs.com/finskillshub").rstrip("/")
    key = (os.environ.get("MX_APIKEY") or "").strip()
    if not key:
        raise RuntimeError("缺少 MX_APIKEY（请写入 .env）")
    body = json.dumps({"toolQuery": tool_query}, ensure_ascii=False).encode("utf-8")
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                base + "/api/claw/query", data=body,
                headers={"Content-Type": "application/json", "apikey": key, "User-Agent": UA},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if str(payload.get("code")) not in ("0", "200") and not payload.get("success"):
                raise RuntimeError("妙想返回失败: {}".format(str(payload.get("message"))[:120]))
            return payload
        except Exception as e:
            last = e
            time.sleep(2.0 * (attempt + 1))
    raise RuntimeError("妙想查询失败（重试 {} 次）: {}".format(retries, last))


def parse_bars(payload):
    """把妙想的表解析成 bars（升序）"""
    dto = (((payload.get("data") or {}).get("data")) or {}).get("searchDataResultDTO") or {}
    tables = dto.get("dataTableDTOList") or []
    bars_by_date = {}
    for t in tables:
        raw = t.get("rawTable") or {}
        head = (t.get("table") or {}).get("headName") or []
        if not raw or not head:
            continue
        # 只取形如 2026-06-18 的日线表（跳过分钟/快照表）
        cols = {k: raw.get(k) or [] for k in (COL_OPEN, COL_HIGH, COL_LOW, COL_CLOSE, COL_VOLUME)}
        for i, h in enumerate(head):
            day = str(h)[:10]
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
                continue
            try:
                c = float(str(cols[COL_CLOSE][i]).replace(",", ""))
            except (IndexError, TypeError, ValueError):
                continue
            if c <= 0:
                continue

            def pick(col):
                try:
                    return float(str(cols[col][i]).replace(",", ""))
                except (IndexError, TypeError, ValueError):
                    return c

            o, hi, lo = pick(COL_OPEN), pick(COL_HIGH), pick(COL_LOW)
            # 缺失/异常时用收盘价兜底，保证 OHLC 不交叉
            o = o if o > 0 else c
            hi = max(hi if hi > 0 else c, o, c)
            lo = min(lo if lo > 0 else c, o, c)
            try:
                vol = float(str(cols[COL_VOLUME][i]).replace(",", ""))
            except (IndexError, TypeError, ValueError):
                vol = 0.0
            bars_by_date[day] = {
                "date": day, "open": o, "high": hi, "low": lo, "close": c,
                "volume": vol, "amount": 0.0,
            }
    return [bars_by_date[d] for d in sorted(bars_by_date)]


def main():
    load_env()
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="")
    ap.add_argument("--universe-file", default="")
    ap.add_argument("--start", default="2022-01-01")
    ap.add_argument("--end", default="")
    ap.add_argument("--sleep", type=float, default=0.8, help="每次调用间隔（秒）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 只（控制额度）")
    ap.add_argument("--refresh", action="store_true", help="写前先删该标的旧数据")
    ap.add_argument("--incremental", action="store_true",
                    help="增量模式：只拉本地已有数据的最后日期之后的部分（妙想是周级数据量配额，全量回溯会一次用光）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    names = {}
    if not symbols and args.universe_file:
        with open(args.universe_file, "r", encoding="utf-8") as f:
            u = json.load(f)
        symbols = [str(s).strip() for s in (u.get("symbols") or [])]
        for d in (u.get("detail") or []):
            names[d.get("symbol")] = d.get("name")
    if args.limit:
        symbols = symbols[: args.limit]
    if not symbols:
        print("没有标的：用 --symbols 或 --universe-file")
        return 2

    end = args.end or __import__("datetime").date.today().isoformat()
    print("妙想导入：{} 只，区间 {}~{}，口径 不复权，spec_version={}".format(
        len(symbols), args.start, end, DATA_SPEC_VERSION))
    if len(symbols) > 140:
        print("⚠ 本次 {} 次调用，金融数据 skill 基础额度 150/天，注意别把额度用尽".format(len(symbols)))

    ok = fail = rows = 0
    for i, sym in enumerate(symbols, 1):
        try:
            q_start = args.start
            code = to_xtcode(sym)
            if args.incremental and not args.refresh:
                # 只补本地缺口：妙想按"数据量"计配额，全量回溯 4.8 年一次就耗尽
                last = db_cache.get_latest_date(code, "1d", DIVIDEND_TYPE)
                if last and last >= end:
                    print("[{}/{}] {} 本地已到 {}，跳过".format(i, len(symbols), sym, last))
                    ok += 1
                    continue
                if last and last > q_start:
                    q_start = last
            q = build_query(sym, names.get(sym, ""), q_start, end)
            payload = post_query(q)
            bars = parse_bars(payload)
            if not bars:
                print("[{}/{}] {} 无日线（查询: {}）".format(i, len(symbols), sym, q[:60]))
                fail += 1
                continue
            code = to_xtcode(sym)
            if args.dry_run:
                print("[{}/{}] {} {} 根 {}~{}".format(i, len(symbols), sym, len(bars), bars[0]["date"], bars[-1]["date"]))
            else:
                if args.refresh:
                    db_cache.delete_bars(code, "1d", DIVIDEND_TYPE)
                added = db_cache.save_bars(code, "1d", bars, dividend_type=DIVIDEND_TYPE,
                                           spec_version=DATA_SPEC_VERSION)
                rows += added
                print("[{}/{}] {} {} 根 {}~{}，新入库 {}".format(
                    i, len(symbols), sym, len(bars), bars[0]["date"], bars[-1]["date"], added))
            ok += 1
            time.sleep(args.sleep)
        except Exception as e:
            fail += 1
            print("[{}/{}] {} 失败: {}".format(i, len(symbols), sym, e))
    print("完成：成功 {} 只，失败 {} 只，新增 {} 根".format(ok, fail, rows))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
