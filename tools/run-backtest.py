# -*- coding: utf-8 -*-
"""mookquant * 回测运行器（命令行，供「预赛」批量筛选使用）

不依赖 Electron/QMT：数据走 `bridge/db.py` 的 SQLite 缓存
（先用 tools/import-daily-history.py 灌数据），回测引擎直接用 stdin JSON-RPC 驱动。

用法：
  python tools/run-backtest.py --symbols sz000001 --type ma_cross --params '{"fast":5,"slow":20}' \
      --start 2024-01-01 --end 2026-11-27
  python tools/run-backtest.py --symbols a,b,c --type momentum --params '{"lookback":10,"threshold":0.03}' --json

输出：默认打印一行摘要（收益/回撤/夏普/成交笔数），--json 输出完整 metrics。
"""

import argparse
import json
import os
import subprocess
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE = os.path.join(PROJECT_ROOT, "bridge", "backtest_engine.py")


def run_engine(params, engine_path=ENGINE, timeout=600):
    """驱动回测引擎（stdin 一行 JSON RPC，取最后一条含 result 的输出）"""
    req = {"id": 1, "method": "backtest.run", "params": params}
    proc = subprocess.run(
        [sys.executable, engine_path],
        input=json.dumps(req, ensure_ascii=False) + "\n",
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, cwd=PROJECT_ROOT,
    )
    result = None
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if msg.get("id") == 1:
            if msg.get("error"):
                raise RuntimeError(msg["error"])
            result = msg.get("result")
    if result is None:
        tail = "\n".join((proc.stdout or "").splitlines()[-5:])
        raise RuntimeError("引擎无有效返回。stderr:\n" + (proc.stderr or "")[-800:] + "\nstdout tail:\n" + tail)
    return result


def summarize(result):
    """把引擎的 metrics 压成一行（引擎返回的收益/回撤/胜率已经是百分数，不要再乘 100）"""
    m = result.get("metrics") or {}
    def g(k, suffix=""):
        v = m.get(k)
        return "-" if v is None else "{:.2f}{}".format(v, suffix)
    return "总收益 {}% | 买入持有 {}% | 超额 {}% | 年化 {}% | 回撤 {}% | 夏普 {} | 胜率 {}% | 交易 {} 笔".format(
        g("totalReturn"), g("benchmarkReturn"), g("excessReturn"), g("annualReturn"),
        g("maxDrawdown"), g("sharpeRatio"), g("winRate"), m.get("totalTrades", "-"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", required=True, help="逗号分隔，如 sz000001,sh600000")
    ap.add_argument("--type", default="ma_cross", help="策略类型，如 ma_cross/momentum/mean_reversion")
    ap.add_argument("--params", default="{}", help="策略参数 JSON")
    ap.add_argument("--start", default="2024-01-01")
    ap.add_argument("--end", default="")
    ap.add_argument("--dividend", choices=["front_ratio", "none", "back"], default="front_ratio")
    ap.add_argument("--capital", type=float, default=1000000)
    ap.add_argument("--commission", type=float, default=0.0003)
    ap.add_argument("--slippage", type=float, default=0.001)
    ap.add_argument("--json", action="store_true", help="输出完整 metrics")
    args = ap.parse_args()

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    try:
        strategy_params = json.loads(args.params)
    except Exception as e:
        print("--params 不是合法 JSON:", e)
        return 2

    params = {
        "strategy": {"type": args.type, "params": strategy_params},
        "symbols": symbols,
        "startDate": args.start,
        "endDate": args.end or __import__("datetime").date.today().isoformat(),
        "initialCapital": args.capital,
        "dividendType": args.dividend,
        "commission": args.commission,
        "slippage": args.slippage,
    }
    try:
        result = run_engine(params)
    except Exception as e:
        print("回测失败:", e)
        return 1

    label = "{} {} {}~{}".format(args.type, json.dumps(strategy_params, ensure_ascii=False),
                                 args.start, args.end or "最新")
    if args.json:
        print(json.dumps({"label": label, "symbols": symbols,
                          "metrics": result.get("metrics"), "backtestId": result.get("backtestId")},
                         ensure_ascii=False, indent=2))
    else:
        print("{}  [{}]  {}".format(label, ",".join(symbols), summarize(result)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
