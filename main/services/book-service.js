/**
 * mookquant · 逻辑分账（book）
 *
 * 为什么需要：策略是**提示词**、判断由模型给，系统只保留一条硬护栏——**资金不能越界**。
 * 而"越界"这件事必须先有账本才谈得上：一个模拟账户里跑两个策略，
 * 只有一个总资产是不够的，必须能回答「book-2 现在还能花多少钱」。
 *
 * 设计取舍（v1）：
 *  - 纯逻辑分账：券商侧仍是单一账户，book 台账只在本地记；
 *  - 每笔**由决策单产生的成交**才入账；历史遗留持仓记为 unassigned，不参与任何 book 的资金计算；
 *  - 资金口径用「成本法」：cash = 分配额度 − 买入成本 − 费用 + 卖出净收入。
 *    比"市值法"更严格（不会因为浮盈而放大可用额度）。
 *
 * 数据文件：
 *   data/books/books.json          —— 分账定义（额度、提示词路径）
 *   data/books/{book}/ledger.jsonl —— 成交台账（一行一笔，追加式）
 */
const fs = require("fs");
const path = require("path");

const DATA_DIR = path.join(__dirname, "..", "..", "data", "books");
const BOOKS_FILE = path.join(DATA_DIR, "books.json");

/** 佣金口径：与东财模拟盘实际扣费一致（最低 5 元），卖出另加印花税 */
const FEE = { minCommission: 5, commissionRate: 0.00025, stampTaxSell: 0.0005 };

function calcFee(side, amount) {
  const commission = Math.max(FEE.minCommission, amount * FEE.commissionRate);
  const stamp = side === "sell" ? amount * FEE.stampTaxSell : 0;
  return +(commission + stamp).toFixed(2);
}

function ensureDir() {
  if (!fs.existsSync(DATA_DIR)) fs.mkdirSync(DATA_DIR, { recursive: true });
}

function readJsonLoose(fp) {
  const raw = fs.readFileSync(fp, "utf-8");
  return JSON.parse(raw.charCodeAt(0) === 0xfeff ? raw.slice(1) : raw);
}

class BookService {
  /**
   * @param {object} [opts]
   * @param {string} [opts.dir] 数据目录（测试可注入）
   */
  constructor(opts = {}) {
    this.dir = opts.dir || DATA_DIR;
    this.booksFile = path.join(this.dir, "books.json");
  }

  // ---------- 定义 ----------

  list() {
    try {
      const j = readJsonLoose(this.booksFile);
      return Array.isArray(j.books) ? j.books : [];
    } catch {
      return [];
    }
  }

  get(bookId) {
    return this.list().find((b) => b.id === bookId) || null;
  }

  /** 初始化默认分账（已存在则不覆盖） */
  ensureDefault() {
    ensureDir();
    if (fs.existsSync(this.booksFile)) return this.list();
    const books = {
      createdAt: new Date().toISOString(),
      note: "逻辑分账：券商侧仍是单一模拟账户，台账只在本地记；资金口径为成本法。",
      books: [
        {
          id: "book-1",
          name: "强势股回踩",
          capital: 500000,
          prompt: "data/books/book-1/strategy.md",
          enabled: true,
        },
        {
          id: "book-2",
          name: "指数底仓 + 择时",
          capital: 500000,
          prompt: "data/books/book-2/strategy.md",
          enabled: true,
        },
      ],
    };
    fs.writeFileSync(this.booksFile, JSON.stringify(books, null, 2) + "\n", "utf-8");
    for (const b of books.books) this._ensurePrompt(b);
    return books.books;
  }

  _ensurePrompt(book) {
    const fp = path.join(this.dir, "..", "..", book.prompt);
    if (fs.existsSync(fp)) return;
    fs.mkdirSync(path.dirname(fp), { recursive: true });
    const text = [
      "# " + book.name + " 策略（提示词 v1）",
      "",
      "> 这份文件就是「策略本体」：用自然语言写判断依据，不写代码。",
      "> 模型每轮读它 + 上下文包，给出决策单；系统只校验资金不越界。",
      "",
      "你管理 " + Math.round(book.capital / 10000) + " 万元资金。",
      "",
      "## 看什么",
      "- 大盘：上证/深成/创业板/沪深300 的涨跌与趋势",
      "- 持仓：浮盈亏、仓位占比、可用资金",
      "- 最近决策与复盘（避免重复犯错）",
      "",
      "## 什么时候加仓",
      "- （待填写）",
      "",
      "## 什么时候减仓 / 清仓",
      "- （待填写）",
      "",
      "## 纪律",
      "- 不确定时不动，并写明理由",
      "- 不得动用其他 book 的资金（系统会拒单）",
      "",
    ].join("\n");
    fs.writeFileSync(fp, text, "utf-8");
  }

  // ---------- 台账 ----------

  _ledgerPath(bookId) {
    return path.join(this.dir, bookId, "ledger.jsonl");
  }

  readLedger(bookId) {
    const fp = this._ledgerPath(bookId);
    let text;
    try {
      text = fs.readFileSync(fp, "utf-8");
    } catch {
      return [];
    }
    // 容忍 BOM 与 CRLF：Windows 记事本/PowerShell 会写 BOM，
    // 而带 BOM 的行 JSON.parse 会抛错 —— 台账被静默丢弃过一次（book 显示 0 笔）
    if (text.charCodeAt(0) === 0xfeff) text = text.slice(1);
    return text
      .split(/\r?\n/)
      .map((s) => (s.charCodeAt(0) === 0xfeff ? s.slice(1) : s))
      .filter((s) => s.trim())
      .map((s) => {
        try {
          return JSON.parse(s);
        } catch {
          return null;
        }
      })
      .filter(Boolean);
  }

  appendLedger(bookId, record) {
    const fp = this._ledgerPath(bookId);
    fs.mkdirSync(path.dirname(fp), { recursive: true });
    fs.appendFileSync(fp, JSON.stringify(record) + "\n", "utf-8");
  }

  /**
   * book 当前状态（成本法）
   * @param {string} bookId
   * @param {{prices?:Object<string,number>, today?:string}} [opts] prices 用于展示市值/浮盈
   */
  getState(bookId, opts = {}) {
    const book = this.get(bookId);
    if (!book) return null;
    const ledger = this.readLedger(bookId).filter((r) => r.status === "filled");
    let cash = Number(book.capital) || 0;
    const positions = {}; // symbol -> {qty, cost, buys:[{date,qty}]}

    for (const r of ledger) {
      const qty = Number(r.qty) || 0;
      const price = Number(r.price) || 0;
      const amount = qty * price;
      const fee = Number.isFinite(Number(r.fee)) ? Number(r.fee) : calcFee(r.side, amount);
      const day = String(r.date || "").slice(0, 10);
      const p = positions[r.symbol] || (positions[r.symbol] = { qty: 0, cost: 0, buys: [] });
      if (r.side === "buy") {
        cash -= amount + fee;
        p.cost = (p.cost * p.qty + amount + fee) / (p.qty + qty || 1);
        p.qty += qty;
        p.buys.push({ date: day, qty });
      } else {
        cash += amount - fee;
        // 先进先出扣减买入批次，保证 T+1 可用量算得准
        let left = qty;
        while (left > 0 && p.buys.length) {
          const b = p.buys[0];
          const take = Math.min(left, b.qty);
          b.qty -= take;
          left -= take;
          if (b.qty <= 0) p.buys.shift();
        }
        p.qty -= qty;
        if (p.qty <= 0) {
          p.qty = 0;
          p.cost = 0;
        }
      }
    }

    const today = opts.today || new Date().toISOString().slice(0, 10);
    const prices = opts.prices || {};
    const list = Object.entries(positions)
      .filter(([, p]) => p.qty > 0)
      .map(([symbol, p]) => {
        const price = Number(prices[symbol]);
        const marketValue = Number.isFinite(price) ? price * p.qty : p.cost * p.qty;
        // T+1：当日买入的份额不可卖
        const todayBuyQty = p.buys.filter((b) => b.date === today).reduce((n, b) => n + b.qty, 0);
        return {
          symbol,
          qty: p.qty,
          cost: +p.cost.toFixed(4),
          price: Number.isFinite(price) ? price : null,
          marketValue: +marketValue.toFixed(2),
          pnlPct: Number.isFinite(price) && p.cost > 0 ? +(((price - p.cost) / p.cost) * 100).toFixed(2) : null,
          available: Math.max(0, Math.floor((p.qty - todayBuyQty) / 100) * 100),
        };
      });

    const costValue = list.reduce((s, p) => s + p.cost * p.qty, 0);
    const marketValue = list.reduce((s, p) => s + p.marketValue, 0);
    return {
      id: book.id,
      name: book.name,
      capital: Number(book.capital) || 0,
      cash: +cash.toFixed(2),
      available: +cash.toFixed(2),
      costValue: +costValue.toFixed(2),
      marketValue: +marketValue.toFixed(2),
      // 成本法占用：cash + costValue 必须 ≤ capital，这就是"不越界"的度量
      used: +(costValue).toFixed(2),
      positions: list,
      trades: ledger.length,
    };
  }

  // ---------- 资金护栏（唯一硬约束） ----------

  /**
   * 校验一批订单是否越界
   * @param {string} bookId
   * @param {Array<{symbol,side,qty,price}>} orders
   * @param {object} [opts] {prices, today}
   * @returns {{ok:boolean, errors:string[], checked:Array}}
   */
  checkOrders(bookId, orders, opts = {}) {
    const book = this.get(bookId);
    if (!book) return { ok: false, errors: ["book 不存在: " + bookId], checked: [] };
    if (book.enabled === false) return { ok: false, errors: ["book 已停用: " + bookId], checked: [] };

    const state = this.getState(bookId, opts);
    let cash = state.cash;
    const posMap = {};
    for (const p of state.positions) posMap[p.symbol] = { qty: p.qty, available: p.available };

    const errors = [];
    const checked = [];
    for (const o of orders || []) {
      const rawQty = Number(o.qty);
      const price = Number(o.price);
      if (!o.symbol) { errors.push("订单缺少 symbol"); continue; }
      // 交易所要求 100 股整数倍：明确拒绝，而不是偷偷向下取整（否则模型的笔误被掩盖）
      if (!Number.isFinite(rawQty) || rawQty <= 0 || rawQty % 100 !== 0) {
        errors.push(`${o.symbol}: 数量必须是 100 的正整数倍（收到 ${o.qty}）`);
        continue;
      }
      const qty = rawQty;
      if (!(price > 0)) { errors.push(`${o.symbol}: 缺少有效价格`); continue; }
      const amount = qty * price;
      const fee = calcFee(o.side, amount);

      if (o.side === "buy") {
        // 护栏 ①：本 book 现金够
        if (amount + fee > cash + 1e-6) {
          errors.push(
            `${o.symbol}: 买入越界（需 ${(amount + fee).toFixed(2)}，可用 ${cash.toFixed(2)}）`
          );
          continue;
        }
        // 护栏 ②：成本法占用不超分配额度
        const afterUsed = state.costValue + amount + fee;
        if (afterUsed > state.capital + 1e-6) {
          errors.push(
            `${o.symbol}: 超出 book 额度（占用 ${afterUsed.toFixed(2)} > 额度 ${state.capital.toFixed(2)}）`
          );
          continue;
        }
        cash -= amount + fee;
      } else {
        // 护栏 ③：卖出不超过本 book 可用持仓（跨 book 不许借）
        const p = posMap[o.symbol];
        if (!p || p.available < qty) {
          errors.push(
            `${o.symbol}: 可卖不足（本 book 可用 ${p ? p.available : 0}，试图卖 ${qty}）`
          );
          continue;
        }
        p.available -= qty;
        p.qty -= qty;
        cash += amount - fee;
      }
      checked.push({ ...o, qty, price, amount: +amount.toFixed(2), fee });
    }

    return { ok: errors.length === 0, errors, checked, state };
  }
}

module.exports = { BookService, calcFee, BOOKS_FILE, DATA_DIR };
