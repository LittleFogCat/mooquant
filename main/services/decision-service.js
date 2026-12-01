/**
 * mookquant · 决策执行（提示词策略的执行端）
 *
 * 这一层的职责刻意很窄：**不做任何买卖判断**。判断由模型读完「提示词 + 上下文包」后给出，
 * 系统只负责三件事：
 *   ① 组装上下文包（账本、持仓、行情、最近决策）
 *   ② 校验资金不越界（唯一硬约束，见 book-service.checkOrders）
 *   ③ 执行下单、回查成交、写台账
 *
 * 契约（全是文件，可版本化、可审计）：
 *   data/books/{book}/strategy.md            策略提示词（策略本体）
 *   data/books/{book}/context/{ts}.json      上下文包（系统生成，喂给模型）
 *   data/books/{book}/orders/{ts}.json       决策单（模型给出）
 *   data/books/{book}/ledger.jsonl           成交台账（执行后落账）
 */
const fs = require("fs");
const path = require("path");
const { BookService } = require("./book-service");

const DATA_DIR = path.join(__dirname, "..", "..", "data", "books");

function tsKey(d = new Date()) {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}`;
}

class DecisionService {
  /**
   * @param {object} deps
   * @param {import('./trade-service').TradeService} deps.tradeService
   * @param {import('./quote-service').QuoteService} [deps.quoteService]
   * @param {BookService} [deps.bookService]
   * @param {object} [deps.autoTrade]
   */
  constructor({ tradeService, quoteService, bookService, autoTrade, dir } = {}) {
    this.tradeService = tradeService;
    this.quoteService = quoteService;
    this.books = bookService || new BookService({ dir: dir || undefined });
    this.dir = dir || DATA_DIR;
    this._autoTrade = autoTrade || {};
  }

  // ---------- 路径 ----------

  _bookDir(bookId) {
    return path.join(this.dir, bookId);
  }
  promptPath(bookId) {
    return path.join(this._bookDir(bookId), "strategy.md");
  }
  contextPath(bookId, key) {
    return path.join(this._bookDir(bookId), "context", key + ".json");
  }
  orderPath(bookId, key) {
    return path.join(this._bookDir(bookId), "orders", key + ".json");
  }

  readPrompt(bookId) {
    try {
      return fs.readFileSync(this.promptPath(bookId), "utf-8");
    } catch {
      return null;
    }
  }

  // ---------- 上下文包 ----------

  /**
   * 组装上下文包（喂给模型）
   * 只读、不产生委托。
   */
  async buildContext(bookId) {
    const book = this.books.get(bookId);
    if (!book) throw new Error("book 不存在: " + bookId);

    // 1) 行情：大盘指数 + 本 book 持仓标的
    const positions = this.books.getState(bookId).positions;
    const symbols = ["sh000001", "sz399001", "sz399006", "sh000300", ...positions.map((p) => p.symbol)];
    const market = {};
    if (this.quoteService) {
      for (const s of Array.from(new Set(symbols))) {
        try {
          const r = await this.quoteService.query(s);
          if (r.ok && r.data) {
            market[s] = {
              name: r.data.name,
              price: r.data.price,
              changePercent: r.data.changePercent,
              prevClose: r.data.prevClose,
            };
          }
        } catch {
          /* 单只失败不影响整体 */
        }
      }
    }

    // 2) 账户（券商侧总额，用于判断整体是否对得上）
    let account = null;
    try {
      const a = await this.tradeService.getAccount();
      if (a.ok) account = { totalAssets: a.data.totalAssets, available: a.data.available, marketValue: a.data.marketValue };
    } catch {}

    // 3) 本 book 状态（含实时价）
    const prices = {};
    for (const [s, q] of Object.entries(market)) if (q && q.price > 0) prices[s] = q.price;
    const state = this.books.getState(bookId, { prices });

    // 4) 最近成交与决策
    const ledger = this.books.readLedger(bookId).slice(-20);
    const recent = ledger.map((r) => ({
      date: r.date, side: r.side, symbol: r.symbol, qty: r.qty, price: r.price,
      reason: r.reason || "", status: r.status,
    }));

    // 5) 提示词版本（用文件内容哈希，便于追溯"当时看的是哪版策略"）
    const promptText = this.readPrompt(bookId) || "";
    const crypto = require("crypto");
    const promptVersion = promptText
      ? crypto.createHash("sha1").update(promptText).digest("hex").slice(0, 8)
      : null;

    const ctx = {
      asOf: new Date().toISOString(),
      book: { id: book.id, name: book.name, capital: book.capital, promptVersion },
      account,
      bookState: state,
      market,
      recentDecisions: recent,
      constraint: {
        rule: "唯一的强制约束：不得越界使用资金",
        checks: [
          "买入金额 + 费用 ≤ 本 book 可用现金",
          "买入后成本占用 ≤ 本 book 分配额度",
          "卖出数量 ≤ 本 book 该标的可用持仓（T+1）",
          "不得动用其他 book 的资金",
        ],
        exchange: ["100 股整数倍", "T+1 当日买入不可卖", "仅 9:30-11:30 / 13:00-15:00 可成交"],
      },
    };
    return ctx;
  }

  /** 生成并落盘上下文包，返回 {key, file, context} */
  async writeContext(bookId, key = tsKey()) {
    const ctx = await this.buildContext(bookId);
    const fp = this.contextPath(bookId, key);
    fs.mkdirSync(path.dirname(fp), { recursive: true });
    fs.writeFileSync(fp, JSON.stringify({ key, ...ctx }, null, 2), "utf-8");
    return { key, file: fp, context: ctx };
  }

  // ---------- 决策单 ----------

  /**
   * 读取并校验决策单
   * @returns {{book:string, orders:Array, note?:string, hold?:string[]}}
   */
  readOrderFile(bookId, key = tsKey()) {
    const fp = this.orderPath(bookId, key);
    if (!fs.existsSync(fp)) return { ok: false, error: "没有决策单: " + fp };
    try {
      const raw = fs.readFileSync(fp, "utf-8");
      const j = JSON.parse(raw.charCodeAt(0) === 0xfeff ? raw.slice(1) : raw);
      if (j.book && j.book !== bookId) {
        return { ok: false, error: `决策单属于 ${j.book}，不能在 ${bookId} 执行` };
      }
      const orders = Array.isArray(j.orders) ? j.orders : [];
      for (const o of orders) {
        if (!["buy", "sell"].includes(o.side)) return { ok: false, error: "非法 side: " + o.side };
        if (!o.symbol) return { ok: false, error: "订单缺少 symbol" };
      }
      return { ok: true, data: { ...j, orders } };
    } catch (e) {
      return { ok: false, error: "决策单解析失败: " + e.message };
    }
  }

  /** 写决策单（供模型/人使用；系统侧不生成判断） */
  writeOrderFile(bookId, order, key = tsKey()) {
    const fp = this.orderPath(bookId, key);
    fs.mkdirSync(path.dirname(fp), { recursive: true });
    fs.writeFileSync(fp, JSON.stringify({ key, book: bookId, ...order }, null, 2), "utf-8");
    return fp;
  }

  // ---------- 执行 ----------

  /**
   * 执行决策单：校验资金 → 下单 → 回查 → 落账
   * @param {string} bookId
   * @param {object} [opts]
   * @param {string} [opts.key] 决策单时间戳
   * @param {boolean} [opts.dryRun] 只校验不下单
   */
  async execute(bookId, opts = {}) {
    const key = opts.key || tsKey();
    const parsed = this.readOrderFile(bookId, key);
    if (!parsed.ok) return { ok: false, error: parsed.error };
    const decision = parsed.data;

    if (!decision.orders.length) {
      return { ok: true, data: { book: bookId, key, executed: 0, note: "决策单为空（不动）", hold: decision.hold || [] } };
    }

    // 价格：决策单可给 price；不给就用最新价
    const priced = [];
    for (const o of decision.orders) {
      let price = Number(o.price);
      if (!(price > 0) && this.quoteService) {
        try {
          const r = await this.quoteService.query(o.symbol);
          if (r.ok && r.data) price = r.data.price;
        } catch {}
      }
      // amount → qty 换算（模型更愿意给金额）
      let qty = Number(o.qty);
      if (!(qty > 0) && Number(o.amount) > 0 && price > 0) {
        qty = Math.floor(Number(o.amount) / price / 100) * 100;
      }
      priced.push({ ...o, price, qty });
    }

    // 唯一的硬约束：资金不越界
    const check = this.books.checkOrders(bookId, priced, {
      prices: Object.fromEntries(priced.filter((p) => p.price > 0).map((p) => [p.symbol, p.price])),
    });
    if (!check.ok) {
      return { ok: false, error: "资金护栏拒绝：" + check.errors.join("；"), data: { check } };
    }

    if (opts.dryRun) {
      return { ok: true, data: { book: bookId, key, dryRun: true, wouldExecute: check.checked, state: check.state } };
    }

    // 下单 + 回查
    const results = [];
    for (const o of check.checked) {
      const today = new Date().toISOString().slice(0, 10);
      try {
        const r = await this.tradeService.placeOrder({
          symbol: o.symbol,
          side: o.side,
          quantity: o.qty,
          orderType: "market",
          strategyId: bookId,
        });
        if (!r.ok) {
          results.push({ ...o, status: "rejected", error: r.error });
          this.books.appendLedger(bookId, {
            date: today, side: o.side, symbol: o.symbol, qty: o.qty, price: o.price,
            fee: o.fee, status: "rejected", reason: decision.note || o.reason || "", error: r.error,
          });
          continue;
        }
        // 回查终态
        let filled = r.data.status;
        let filledPrice = o.price;
        for (let i = 0; i < 3; i++) {
          await new Promise((res) => setTimeout(res, 1500));
          const ord = await this.tradeService.getOrders();
          const hit = ord.ok ? (ord.data || []).find((x) => x.orderId === r.data.orderId) : null;
          if (hit) {
            filled = hit.status;
            if (hit.filledPrice > 0) filledPrice = hit.filledPrice;
            if (["filled", "cancelled", "rejected"].includes(hit.status)) break;
          }
        }
        results.push({ ...o, orderId: r.data.orderId, status: filled, filledPrice });
        this.books.appendLedger(bookId, {
          date: today, side: o.side, symbol: o.symbol, qty: o.qty,
          price: filled === "filled" ? filledPrice : o.price,
          fee: o.fee, status: filled, orderId: r.data.orderId,
          reason: decision.note || o.reason || "",
        });
      } catch (e) {
        results.push({ ...o, status: "error", error: e.message });
      }
    }

    return {
      ok: results.some((r) => r.status === "filled" || r.status === "pending"),
      data: { book: bookId, key, executed: results.length, results, state: this.books.getState(bookId) },
    };
  }

  // ---------- 对账 ----------

  /**
   * book 台账 vs 券商账户的对账视图
   * 注意：券商侧是单一账户，book 是逻辑分账，两者不会逐笔相等；
   * 这里只回答「各 book 的台账合计 + 未分配部分 = 账户」。
   */
  async reconcile() {
    const books = this.books.list();
    const rows = [];
    let bookCost = 0, bookCash = 0;
    for (const b of books) {
      const st = this.books.getState(b.id);
      bookCost += st.costValue;
      bookCash += st.cash;
      rows.push({ book: b.id, capital: st.capital, cash: st.cash, costValue: st.costValue, positions: st.positions.length });
    }
    let account = null;
    try {
      const a = await this.tradeService.getAccount();
      if (a.ok) account = { totalAssets: a.data.totalAssets, available: a.data.available, marketValue: a.data.marketValue };
    } catch {}
    return {
      books: rows,
      bookTotalCapital: books.reduce((s, b) => s + Number(b.capital || 0), 0),
      bookCostValue: +bookCost.toFixed(2),
      bookCash: +bookCash.toFixed(2),
      account,
      note: "券商为单账户，book 为逻辑分账；账户里可能有未分配的历史持仓（如早期验证单）",
    };
  }
}

module.exports = { DecisionService, tsKey, DATA_DIR };
