#!/usr/bin/env node
/**
 * mookquant · 股票池生成器（预赛用）
 *
 * 为什么需要它：预赛用「52 只大盘股」跑涨停类策略时，35/52 的标的三年零交易 ——
 * 大盘股几乎不涨停，策略根本没有触发机会。股票池必须与策略匹配：
 *   · 涨停/强势类策略 → 中小盘（流通市值 8~80 亿）
 *   · 多因子/稳健类策略 → 大盘（流通市值 > 200 亿）
 *
 * 数据源：东财 clist 批量接口（免费、无需 key）。字段：
 *   f12 代码 f14 名称 f2 现价 f3 涨幅 f6 成交额 f8 换手率 f21 流通市值 f62 主力净额
 *
 * 用法：
 *   node tools/build-universe.js --preset smallcap --limit 150 --out config/universe-smallcap.json
 *   node tools/build-universe.js --preset largecap --limit 100 --out config/universe-largecap.json
 *
 * 注意：这是**当前时点**的池子，用它回测历史会有幸存者偏差（今天的小盘股 = 活下来的小盘股）。
 * 预赛阶段接受这个偏差，但结论只能用于横向比较策略，不能当成真实收益预期。
 */
const fs = require("fs");

const UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120 Safari/537.36";
const CLIST = "https://push2.eastmoney.com/api/qt/clist/get";
/** 主板：沪市主板 + 深市主板（不含创业板/科创板/北交所） */
const FS_MAIN = "m:1+t:2,m:0+t:6";

const PRESETS = {
  smallcap: { minCap: 8e8, maxCap: 80e8, label: "中小盘（流通市值 8~80 亿）" },
  largecap: { minCap: 200e8, maxCap: Infinity, label: "大盘（流通市值 > 200 亿）" },
};

function parseArgs() {
  const argv = process.argv.slice(2);
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    const m = a.match(/^--([^=]+)(?:=(.*))?$/);
    if (!m) continue;
    // 支持 `--key=value` 与 `--key value` 两种写法
    if (m[2] !== undefined) {
      out[m[1]] = m[2];
    } else if (i + 1 < argv.length && !argv[i + 1].startsWith("--")) {
      out[m[1]] = argv[++i];
    } else {
      out[m[1]] = true;
    }
  }
  return out;
}

async function fetchPage(pn, pz) {
  const url = `${CLIST}?pn=${pn}&pz=${pz}&po=1&np=1&fltt=2&invt=2&fid=f6&fs=${encodeURIComponent(FS_MAIN)}` +
    `&fields=f12,f14,f2,f3,f6,f8,f21&_=${Date.now()}`;
  const res = await fetch(url, {
    headers: { "User-Agent": UA, Referer: "https://quote.eastmoney.com/" },
    signal: AbortSignal.timeout(15000),
  });
  const json = await res.json();
  return ((json && json.data && json.data.diff) || []);
}

function toSymbol(code) {
  // 6 开头归沪、其余归深（与项目 inferMarket 口径一致）
  return (String(code).startsWith("6") ? "sh" : "sz") + code;
}

(async () => {
  const args = parseArgs();
  const presetName = args.preset || "smallcap";
  const preset = PRESETS[presetName];
  if (!preset) {
    console.error("未知 preset:", presetName, "可用:", Object.keys(PRESETS).join(", "));
    process.exit(2);
  }
  const limit = Number(args.limit) || 100;
  const outFile = args.out || `config/universe-${presetName}.json`;

  // 按成交额降序翻页，够数就停
  const picked = [];
  for (let pn = 1; pn <= 30 && picked.length < limit; pn++) {
    const rows = await fetchPage(pn, 100);
    if (!rows.length) break;
    for (const r of rows) {
      const cap = Number(r.f21) || 0;
      const name = String(r.f14 || "");
      if (!cap || cap < preset.minCap || cap > preset.maxCap) continue;
      if (/ST|退/.test(name)) continue; // 排除 ST / 退市风险
      picked.push({ symbol: toSymbol(r.f12), name, price: r.f2, cap, turnover: r.f8, amount: r.f6 });
      if (picked.length >= limit) break;
    }
  }

  const out = {
    name: `预赛股票池 · ${presetName}`,
    note: `${preset.label}，主板，排除 ST；按成交额降序取前 ${limit} 只。` +
      `当前时点快照，回测历史存在幸存者偏差，仅用于策略横向比较。`,
    createdAt: new Date().toISOString().slice(0, 10),
    preset: presetName,
    symbols: picked.map((p) => p.symbol),
    detail: picked.map((p) => ({ symbol: p.symbol, name: p.name, capYi: +(p.cap / 1e8).toFixed(1), turnover: p.turnover })),
  };
  fs.writeFileSync(outFile, JSON.stringify(out, null, 2), "utf-8");
  console.log(`已生成 ${outFile}：${picked.length} 只（${preset.label}）`);
  console.log("前 5 只：" + picked.slice(0, 5).map((p) => `${p.symbol} ${p.name} ${(p.cap / 1e8).toFixed(0)}亿`).join(" | "));
})();
