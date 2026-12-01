# -*- coding: utf-8 -*-
"""mookquant * 回测预赛（批量参数/策略筛选）

目的：在**不上实盘、不占交易额度**的前提下，用本地缓存的日线数据把一批
「策略 × 参数」组合先跑一轮，产出一张可以排序的表 —— 这就是"预赛"。

与 `run-backtest.py` 的区别：这个脚本把 N 个请求**灌进同一个引擎进程**（stdin 管道），
避免每个组合都重启一次 python（冷启动 + 反复读缓存），24 个组合从几分钟降到十几秒。

排序口径（重要）：按 **超额收益（相对买入持有）** 排序，而不是绝对收益。
绝对收益主要反映"这只票这段时间涨了多少"，跟策略好坏没关系；用超额才能看出
"择时到底有没有创造价值"。

用法：
  python tools/prescreen.py --symbols sz000001,sh600000,sh601288 --start 2024-01-01
  python tools/prescreen.py --symbols a,b --start 2023-01-01 --top 10
  python tools/prescreen.py --symbols a,b --grid ma_cross:fast=5,10;slow=20,30

前置：数据要先灌进缓存（tools/import-daily-history.py），否则会报"真实数据不可用"。
"""

import argparse
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE = os.path.join(PROJECT_ROOT, "bridge", "backtest_engine.py")

# 默认参数网格：三种内置策略，各取几组典型参数
DEFAULT_GRID = {
    "ma_cross": [{"fast": f, "slow": s} for f in (5, 10) for s in (20, 30)],
    "momentum": [{"lookback": lb, "threshold": th} for lb in (10, 20) for th in (0.03, 0.05)],
    "mean_reversion": [{"period": p, "deviation": d} for p in (20, 60) for d in (0.03, 0.05)],
}


def run_batch(requests, engine_path=ENGINE, timeout=1800):
    """一次进程内跑完多个回测请求，返回 {id: result 或 {'error': ...}}"""
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in requests)
    proc = subprocess.run(
        [sys.executable, engine_path],
        input=payload, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, cwd=PROJECT_ROOT,
    )
    out = {}
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if msg.get("id") in (None, "progress") or msg.get("method") == "backtest.progress":
            continue
        if "error" in msg:
            out[msg.get("id")] = {"error": msg["error"]}
        elif "result" in msg:
            out[msg.get("id")] = msg["result"]
    if not out:
        raise RuntimeError("引擎无有效返回。stderr 尾部：\n" + (proc.stderr or "")[-1000:])
    return out


def run_batch_parallel(requests, workers):
    """把请求分片，用多个引擎进程并行跑（单进程是纯 python 循环，多核能线性加速）"""
    workers = max(1, int(workers or 1))
    if workers == 1 or len(requests) < workers * 2:
        return run_batch(requests)
    # 交错分片，避免某个进程全是慢标的
    chunks = [[] for _ in range(workers)]
    for i, r in enumerate(requests):
        chunks[i % workers].append(r)
    chunks = [c for c in chunks if c]
    merged = {}
    with ThreadPoolExecutor(max_workers=len(chunks)) as ex:
        for part in ex.map(run_batch, chunks):
            merged.update(part)
    return merged


def parse_grid(spec):
    """解析 --grid "ma_cross:fast=5,10;slow=20" 这种简写；不传则用默认网格"""
    if not spec:
        return DEFAULT_GRID
    grid = {}
    for chunk in spec.split("|"):
        chunk = chunk.strip()
        if not chunk:
            continue
        name, _, rest = chunk.partition(":")
        axes = []
        for part in rest.split(";"):
            if not part.strip():
                continue
            k, _, vals = part.partition("=")
            parsed = []
            for v in vals.split(","):
                v = v.strip()
                try:
                    parsed.append(int(v))
                except ValueError:
                    try:
                        parsed.append(float(v))
                    except ValueError:
                        parsed.append(v)
            axes.append((k.strip(), parsed))
        combos = [{}]
        for k, vals in axes:
            combos = [dict(c, **{k: v}) for c in combos for v in vals]
        grid[name] = combos
    return grid


def median(vals):
    vals = sorted(v for v in vals if isinstance(v, (int, float)))
    if not vals:
        return None
    n = len(vals)
    mid = n // 2
    return vals[mid] if n % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def mean(vals):
    vals = [v for v in vals if isinstance(v, (int, float))]
    return sum(vals) / len(vals) if vals else None


def fmt(v, suffix=""):
    return "-" if v is None else "{:.2f}{}".format(v, suffix)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="", help="逗号分隔；与 --universe-file 二选一")
    ap.add_argument("--universe-file", default="", help="JSON 股票池文件，如 config/prescreen-universe.json")
    ap.add_argument("--start", default="2024-01-01")
    ap.add_argument("--end", default="")
    ap.add_argument("--grid", default="", help="如 'ma_cross:fast=5,10;slow=20,30|momentum:lookback=10'")
    ap.add_argument("--dividend", choices=["front_ratio", "none", "back"], default="front_ratio",
                    help="复权口径：东财数据用 front_ratio，本地通达信数据用 none")
    ap.add_argument("--capital", type=float, default=1000000)
    ap.add_argument("--commission", type=float, default=0.0003)
    ap.add_argument("--slippage", type=float, default=0.001)
    ap.add_argument("--top", type=int, default=0, help="只打印前 N 名（0=全部）")
    ap.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 1), help="并行引擎进程数")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    if not symbols and args.universe_file:
        with open(args.universe_file, "r", encoding="utf-8") as f:
            symbols = [str(s).strip() for s in (json.load(f).get("symbols") or []) if str(s).strip()]
    if not symbols:
        print("没有标的：用 --symbols 或 --universe-file")
        return 2
    grid = parse_grid(args.grid)
    end_date = args.end or __import__("datetime").date.today().isoformat()

    # 组装请求：每个 (策略, 参数组, 标的) 一个回测
    requests = []
    index = []  # (reqId, strategy, params, symbol)
    rid = 0
    for stype, combos in grid.items():
        for params in combos:
            for sym in symbols:
                rid += 1
                requests.append({
                    "id": rid, "method": "backtest.run",
                    "params": {
                        "strategy": {"type": stype, "params": params},
                        "symbols": [sym], "startDate": args.start, "endDate": end_date,
                        "initialCapital": args.capital,
                        "commission": args.commission, "slippage": args.slippage,
                        "noPersist": True,
                        "dividendType": args.dividend,
                    },
                })
                index.append((rid, stype, params, sym))

    print("预赛：{} 个组合（{} 策略 × {} 标的），区间 {}~{}".format(
        len(requests), len(grid), len(symbols), args.start, end_date))
    results = run_batch_parallel(requests, args.workers)

    # 按 (策略, 参数) 聚合跨标的的平均表现
    rows = {}
    failures = []
    for rid, stype, params, sym in index:
        r = results.get(rid) or {"error": "无返回"}
        key = (stype, json.dumps(params, sort_keys=True, ensure_ascii=False))
        row = rows.setdefault(key, {"type": stype, "params": params, "items": []})
        if "error" in r:
            failures.append((stype, params, sym, r["error"][:60]))
            continue
        m = r.get("metrics") or {}
        row["items"].append({
            "symbol": sym,
            "totalReturn": m.get("totalReturn"), "benchmarkReturn": m.get("benchmarkReturn"),
            "excessReturn": m.get("excessReturn"), "maxDrawdown": m.get("maxDrawdown"),
            "sharpeRatio": m.get("sharpeRatio"), "winRate": m.get("winRate"),
            "totalTrades": m.get("totalTrades"),
        })

    table = []
    for key, row in rows.items():
        its = row["items"]
        if not its:
            continue
        table.append({
            "strategy": row["type"],
            "params": row["params"],
            "symbols": len(its),
            "excess": mean([i["excessReturn"] for i in its]),
            "total": mean([i["totalReturn"] for i in its]),
            "benchmark": mean([i["benchmarkReturn"] for i in its]),
            "mdd": mean([i["maxDrawdown"] for i in its]),
            "sharpe": mean([i["sharpeRatio"] for i in its]),
            "winRate": mean([i["winRate"] for i in its]),
            "trades": mean([i["totalTrades"] for i in its]),
            # 正超额占比：比"平均超额"更能说明策略是否稳定（少数暴涨票会拉高均值）
            "beatRate": mean([100.0 if (i["excessReturn"] or 0) > 0 else 0.0 for i in its]),
            # 中位数：均值会被十倍股带偏（2019-2021 池内平均买入持有曾达 +918%），
            # 判断"策略有没有价值"必须看中位数与跑赢率
            "totalMedian": median([i["totalReturn"] for i in its]),
            "benchmarkMedian": median([i["benchmarkReturn"] for i in its]),
            "excessMedian": median([i["excessReturn"] for i in its]),
            "items": its,
        })
    table.sort(key=lambda r: (r["excessMedian"] if r["excessMedian"] is not None else -999), reverse=True)

    if args.json:
        print(json.dumps({"range": [args.start, end_date], "symbols": symbols,
                          "ranking": table, "failures": failures}, ensure_ascii=False, indent=2))
        return 0

    show = table[: args.top] if args.top else table
    print("\n排名  策略            参数                                   标的  中位超额  中位收益  中位持有  跑赢率  回撤    夏普   胜率    笔数")
    print("-" * 118)
    for i, r in enumerate(show, 1):
        print("{:<5} {:<15} {:<38} {:<5} {:>7} {:>8} {:>7} {:>6} {:>7} {:>6} {:>6} {:>5}".format(
            i, r["strategy"], json.dumps(r["params"], ensure_ascii=False)[:37], r["symbols"],
            fmt(r["excessMedian"]), fmt(r["totalMedian"]), fmt(r["benchmarkMedian"]), fmt(r["beatRate"]), fmt(r["mdd"]),
            fmt(r["sharpe"]), fmt(r["winRate"]), "-" if r["trades"] is None else "{:.0f}".format(r["trades"])))
    if failures:
        print("\n失败 {} 个：".format(len(failures)))
        for f in failures[:5]:
            print("  {} {} {} -> {}".format(f[0], f[1], f[2], f[3]))
    print("\n注：全部为中位数口径；中位超额 = 策略收益 − 同期同标的买入持有。均值不用来排名（少数十倍股会带偏）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
