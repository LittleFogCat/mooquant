# -*- coding: utf-8 -*-
"""mookquant * 预赛结果汇总（跨市场阶段）

读取 `tools/prescreen.py --json` 产出的多份结果（不同时间窗 = 不同市场状态），
把一个「策略×参数」组合在各阶段的表现并排看。

排序口径：**最差阶段的超额收益（minimax）**。
平均超额会被某一阶段的暴利带偏（比如牛市 +30%、熊市 -20%、震荡 +5%，均值好看但不可用）；
一个能在三种环境下都为正的组合，才有资格进入下一轮。

用法：
  python tools/prescreen_summary.py data/prescreen/A_2019_2021.json data/prescreen/B_2022_2023.json data/prescreen/C_2024_2026.json
  python tools/prescreen_summary.py data/prescreen/*.json --json
"""

import argparse
import glob
import json
import os
import sys


def _read_json_tolerant(fp):
    """读 JSON，容忍 PowerShell 重定向写出的 UTF-16（`>` 在 PS 5.1 下默认是 Unicode）
    以及带 BOM 的 UTF-8。"""
    with open(fp, "rb") as f:
        raw = f.read()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        text = raw.decode("utf-8")
    # PowerShell 重定向会把前面的提示行一起写进文件，跳过非 JSON 前缀
    idx = text.find("{")
    if idx < 0:
        raise ValueError("{} 里没有 JSON 内容".format(fp))
    return json.loads(text[idx:])


def load(files):
    stages = []
    for fp in files:
        data = _read_json_tolerant(fp)
        name = os.path.basename(fp).replace(".json", "")
        stages.append({
            "name": name,
            "range": data.get("range") or [],
            "symbols": len(data.get("symbols") or []),
            "ranking": data.get("ranking") or [],
        })
    return stages


def pick(row, median_key, mean_key):
    """优先用中位数（均值会被十倍股带偏），没有中位数才回落到均值"""
    if not row:
        return None
    v = row.get(median_key)
    return v if v is not None else row.get(mean_key)


def key_of(row):
    return (row["strategy"], json.dumps(row["params"], sort_keys=True, ensure_ascii=False))


def build_table(stages):
    keys = {}
    for st in stages:
        for row in st["ranking"]:
            k = key_of(row)
            keys.setdefault(k, {"strategy": row["strategy"], "params": row["params"], "by": {}})
            keys[k]["by"][st["name"]] = row

    table = []
    for k, item in keys.items():
        stages_present = [s["name"] for s in stages if s["name"] in item["by"]]
        excess = [pick(item["by"][s], "excessMedian", "excess") for s in stages_present if pick(item["by"][s], "excessMedian", "excess") is not None]
        beat = [item["by"][s]["beatRate"] for s in stages_present if item["by"][s].get("beatRate") is not None]
        table.append({
            "strategy": item["strategy"],
            "params": item["params"],
            "by": {s: item["by"][s] for s in stages_present},
            "minExcess": min(excess) if excess else None,
            "meanExcess": sum(excess) / len(excess) if excess else None,
            "posStages": sum(1 for e in excess if e > 0),
            "stages": len(excess),
            "meanBeat": sum(beat) / len(beat) if beat else None,
        })
    # 先按"正超额阶段数"降序，再按最差阶段超额降序（minimax）；同分看平均
    table.sort(key=lambda r: (r["posStages"], r["minExcess"] if r["minExcess"] is not None else -999,
                              r["meanExcess"] if r["meanExcess"] is not None else -999), reverse=True)
    return table


def fmt(v, suffix=""):
    return "-" if v is None else "{:+.2f}{}".format(v, suffix)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    files = []
    for pattern in args.files:
        files.extend(sorted(glob.glob(pattern)) if any(c in pattern for c in "*?") else [pattern])
    files = [f for f in files if f.endswith(".json") and os.path.exists(f)]
    if not files:
        print("没有可读的结果文件")
        return 2

    stages = load(files)
    table = build_table(stages)
    stage_names = [s["name"] for s in stages]

    if args.json:
        print(json.dumps({"stages": [{"name": s["name"], "range": s["range"], "symbols": s["symbols"]} for s in stages],
                          "table": table}, ensure_ascii=False, indent=2))
        return 0

    print("阶段：" + "  ".join("{}({}~{} {}只)".format(s["name"], (s["range"] + ["", ""])[0],
                                                     (s["range"] + ["", ""])[1], s["symbols"]) for s in stages))
    header = "{:<4} {:<15} {:<38}".format("#", "策略", "参数")
    for s in stage_names:
        header += " {:>9}".format(s[:9])
    header += " {:>9} {:>9} {:>6}".format("最差超额", "平均超额", "全正?")
    print(header)
    print("-" * (len(header) + 6))

    for i, r in enumerate(table, 1):
        line = "{:<4} {:<15} {:<38}".format(i, r["strategy"], json.dumps(r["params"], ensure_ascii=False)[:37])
        for s in stage_names:
            row = r["by"].get(s)
            line += " {:>9}".format(fmt(pick(row, "excessMedian", "excess")))
        line += " {:>9} {:>9} {:>6}".format(
            fmt(r["minExcess"]), fmt(r["meanExcess"]),
            "{}/{}".format(r["posStages"], r["stages"]))
        print(line)

    allpos = [r for r in table if r["posStages"] == r["stages"] and r["stages"] > 0]
    print("\n三种市场状态下都跑赢买入持有的组合：{} 个".format(len(allpos)))
    for r in allpos:
        print("  {} {} 最差超额 {}".format(r["strategy"], json.dumps(r["params"], ensure_ascii=False), fmt(r["minExcess"])))
    print("\n注：单元格=该阶段的**中位数**超额收益（相对同标的买入持有，%）；'全正?'=正超额阶段数/总阶段数。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
