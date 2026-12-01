#!/usr/bin/env node
/**
 * mookquant · 决策单 CLI（提示词策略的日常入口）
 *
 * 用法：
 *   node tools/decide.js init                       初始化分账（book-1 / book-2 各 50 万）
 *   node tools/decide.js context --book book-2      生成上下文包并打印（喂给模型）
 *   node tools/decide.js order   --book book-2      打印/创建决策单模板
 *   node tools/decide.js exec    --book book-2      校验资金并执行决策单
 *   node tools/decide.js exec    --book book-2 --dry-run   只校验，不下单
 *   node tools/decide.js status [--book book-2]     查看分账状态与对账
 *   node tools/decide.js prompt  --book book-2      打印该 book 的策略提示词
 *
 * 设计：**这里不做任何买卖判断**。判断由模型读「提示词 + 上下文」后写进决策单；
 * CLI 只负责生成上下文、校验资金不越界、执行与落账。
 */
const path = require("path");
const fs = require("fs");

const ROOT = path.join(__dirname, "..");

// .env
try {
  const envText = fs.readFileSync(path.join(ROOT, ".env"), "utf-8");
  for (const line of envText.split("\n")) {
    const s = line.trim();
    if (!s || s.startsWith("#")) continue;
    const i = s.indexOf("=");
    if (i === -1) continue;
    const k = s.slice(0, i).trim();
    const v = s.slice(i + 1).trim();
    if (!process.env[k]) process.env[k] = v;
  }
} catch {}

const { ConfigManager } = require(path.join(ROOT, "main/services/config-manager"));
const { BookService } = require(path.join(ROOT, "main/services/book-service"));
const { DecisionService } = require(path.join(ROOT, "main/services/decision-service"));
const { TradeService } = require(path.join(ROOT, "main/services/trade-service"));
const { QuoteService } = require(path.join(ROOT, "main/services/quote-service"));
const { createDataSource } = require(path.join(ROOT, "main/datasources"));
const { createTradeDataSource } = require(path.join(ROOT, "main/datasources/trade"));

function args() {
  const argv = process.argv.slice(3);
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const m = argv[i].match(/^--([^=]+)(?:=(.*))?$/);
    if (!m) continue;
    if (m[2] !== undefined) out[m[1]] = m[2];
    else if (i + 1 < argv.length && !argv[i + 1].startsWith("--")) out[m[1]] = argv[++i];
    else out[m[1]] = true;
  }
  return out;
}

const pad = (s, n) => String(s ?? "").padEnd(n);
const num = (v, d = 2) => (v == null ? "-" : Number(v).toFixed(d));

async function main() {
  const cmd = process.argv[2] || "help";
  const opt = args();
  const cfg = new ConfigManager();
  const books = new BookService();
  books.ensureDefault();

  if (cmd === "init") {
    const list = books.list();
    console.log("分账已就绪：");
    for (const b of list) console.log(`  ${pad(b.id, 8)} ${b.name}  额度 ${num(b.capital, 0)} 元  提示词 ${b.prompt}`);
    console.log("\n提示词文件已在 data/books/{book}/strategy.md，直接用笔编辑它（那就是策略本体）。");
    return 0;
  }

  const bookId = opt.book;
  if (cmd === "prompt") {
    if (!bookId) { console.error("需要 --book"); return 2; }
    const t = new DecisionService({ bookService: books }).readPrompt(bookId);
    console.log(t || "（提示词文件不存在，先跑 init）");
    return 0;
  }

  if (cmd === "status") {
    if (bookId) {
      const st = books.getState(bookId);
      printState(st);
      return 0;
    }
    for (const b of books.list()) printState(books.getState(b.id));
    return 0;
  }

  // 以下命令需要行情/交易通道
  let quoteService = null, tradeService = null;
  try {
    const qs = await createDataSource({ mode: cfg.dataSource, qmt: cfg.qmt });
    quoteService = new QuoteService({ source: qs, cacheTtlMs: 3000, configuredMode: cfg.dataSource });
  } catch (e) {
    console.warn("[decide] 行情源不可用：" + e.message + "（对外部价格将用决策单里的 price）");
  }
  try {
    const ts = await createTradeDataSource({
      mode: cfg.tradeSource, qmt: cfg.qmt, eastmoney: cfg.eastmoney,
    });
    tradeService = new TradeService({ source: ts, quota: cfg.autoTrade });
  } catch (e) {
    console.error("[decide] 交易通道不可用：" + e.message);
    return 1;
  }

  const svc = new DecisionService({
    tradeService, quoteService, bookService: books, autoTrade: cfg.autoTrade,
  });

  try {
    if (cmd === "context") {
      if (!bookId) { console.error("需要 --book"); return 2; }
      const r = await svc.writeContext(bookId, opt.key);
      console.log(JSON.stringify(r.context, null, 2));
      console.error("\n[已写入] " + r.file);
      return 0;
    }

    if (cmd === "order") {
      if (!bookId) { console.error("需要 --book"); return 2; }
      const key = opt.key || require(path.join(ROOT, "main/services/decision-service")).tsKey();
      const fp = svc.orderPath(bookId, key);
      if (!fs.existsSync(fp)) {
        svc.writeOrderFile(bookId, {
          asOf: new Date().toISOString(),
          orders: [],
          hold: [],
          note: "（待模型填写：orders 里放 {symbol, side, qty|amount, reason}；不动就留空数组）",
        }, key);
      }
      console.log("决策单：", fp);
      console.log(fs.readFileSync(fp, "utf-8"));
      return 0;
    }

    if (cmd === "exec") {
      if (!bookId) { console.error("需要 --book"); return 2; }
      const r = await svc.execute(bookId, { key: opt.key, dryRun: !!opt["dry-run"] });
      console.log(JSON.stringify(r, null, 2));
      return r.ok ? 0 : 1;
    }

    if (cmd === "reconcile") {
      console.log(JSON.stringify(await svc.reconcile(), null, 2));
      return 0;
    }
  } finally {
    try { if (quoteService) quoteService.dispose(); } catch {}
    try { if (tradeService) tradeService.dispose(); } catch {}
  }

  console.log(`用法：
  node tools/decide.js init
  node tools/decide.js context --book book-2
  node tools/decide.js order   --book book-2
  node tools/decide.js exec    --book book-2 [--dry-run]
  node tools/decide.js status  [--book book-2]
  node tools/decide.js reconcile`);
  return 0;
}

function printState(st) {
  if (!st) return;
  console.log(`\n=== ${st.id} ${st.name} ===`);
  console.log(`  额度 ${num(st.capital, 0)} | 现金 ${num(st.cash)} | 成本占用 ${num(st.costValue)} | 市值 ${num(st.marketValue)} | 成交 ${st.trades} 笔`);
  if (!st.positions.length) console.log("  持仓：空");
  for (const p of st.positions) {
    console.log(`  ${pad(p.symbol, 10)} ${pad(p.qty + "股", 8)} 成本 ${num(p.cost, 3)} 现价 ${num(p.price, 3)} 浮盈 ${num(p.pnlPct)}% 可用 ${p.available}`);
  }
}

main()
  .then((c) => {
    // 不要 process.exit()：强杀会与 undici 的异步句柄竞争，
    // Windows 上表现为 libuv "Assertion failed: !(handle->flags & UV_HANDLE_CLOSING)"
    process.exitCode = c;
  })
  .catch((e) => {
    console.error("失败：" + ((e && e.stack) || e));
    process.exitCode = 1;
  });
