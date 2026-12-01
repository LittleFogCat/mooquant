/**
 * 资金护栏测试（唯一的强制约束）
 *
 * 这一层如果算错，两个 book 就会互相挪用资金——"严禁越界使用资金"就成了空话。
 * 所以用纯函数测试，不联网、不依赖券商。
 */
const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { BookService, calcFee } = require("../../main/services/book-service");

const DAY = "2026-12-02";

function freshBooks() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "mq-books-"));
  const svc = new BookService({ dir });
  fs.mkdirSync(dir, { recursive: true });
  fs.writeFileSync(
    path.join(dir, "books.json"),
    JSON.stringify(
      {
        books: [
          { id: "book-1", name: "A", capital: 500000, enabled: true },
          { id: "book-2", name: "B", capital: 500000, enabled: true },
        ],
      },
      null,
      2
    ),
    "utf-8"
  );
  return { svc, dir };
}

function addTrade(svc, book, t) {
  svc.appendLedger(book, { date: DAY, status: "filled", ...t });
}

module.exports = {
  name: "资金护栏",
  cases: [
    {
      name: "费用口径：最低 5 元，卖出加印花税",
      fn() {
        assert.strictEqual(calcFee("buy", 10000), 5.0, "小额买入按最低佣金 5 元");
        const big = calcFee("buy", 1000000);
        assert.ok(Math.abs(big - 250) < 1e-6, "百万买入佣金 0.025% = 250，实际 " + big);
        const sell = calcFee("sell", 1000000);
        assert.ok(Math.abs(sell - 750) < 1e-6, "卖出 = 佣金 250 + 印花税 500 = 750，实际 " + sell);
      },
    },
    {
      name: "买入在额度内 → 放行",
      fn() {
        const { svc } = freshBooks();
        const r = svc.checkOrders("book-1", [{ symbol: "sh600000", side: "buy", qty: 1000, price: 10 }]);
        assert.strictEqual(r.ok, true, JSON.stringify(r.errors));
        assert.strictEqual(r.checked[0].qty, 1000);
      },
    },
    {
      name: "买入超出可用现金 → 拒绝",
      fn() {
        const { svc } = freshBooks();
        // 先花掉大部分
        addTrade(svc, "book-1", { side: "buy", symbol: "sh600000", qty: 49000, price: 10, fee: 5 });
        const r = svc.checkOrders("book-1", [{ symbol: "sh600000", side: "buy", qty: 2000, price: 10 }]);
        assert.strictEqual(r.ok, false);
        assert.ok(/越界/.test(r.errors[0]), r.errors[0]);
      },
    },
    {
      name: "买入后成本占用超过 book 额度 → 拒绝",
      fn() {
        const { svc } = freshBooks();
        // 先做一笔盈利卖出，让现金高于额度（现实里很常见：卖出后现金变多）
        addTrade(svc, "book-1", { side: "buy", symbol: "sh600000", qty: 1000, price: 10, fee: 5 });
        addTrade(svc, "book-1", { side: "sell", symbol: "sh600000", qty: 1000, price: 20, fee: 15 });
        const st0 = svc.getState("book-1");
        assert.ok(st0.cash > 500000, "卖出盈利后现金应高于额度，实际 " + st0.cash);
        // 现金够（505,000 < 509,980），但成本占用 505,126 > 额度 500,000 → 必须拒绝
        const r = svc.checkOrders("book-1", [{ symbol: "sh600000", side: "buy", qty: 50500, price: 10 }]);
        assert.strictEqual(r.ok, false);
        assert.ok(/超出 book 额度/.test(r.errors[0]), r.errors[0]);
      },
    },
    {
      name: "卖出超出本 book 可用持仓 → 拒绝（跨 book 不许借）",
      fn() {
        const { svc } = freshBooks();
        addTrade(svc, "book-2", { side: "buy", symbol: "sh510300", qty: 4000, price: 4.15, fee: 5 });
        // book-1 没持仓却想卖 book-2 的票
        const r1 = svc.checkOrders("book-1", [{ symbol: "sh510300", side: "sell", qty: 1000, price: 4.15 }]);
        assert.strictEqual(r1.ok, false);
        assert.ok(/可卖不足/.test(r1.errors[0]), r1.errors[0]);
        // book-2 自己卖 4000 可以
        const r2 = svc.checkOrders("book-2", [{ symbol: "sh510300", side: "sell", qty: 4000, price: 4.15 }]);
        assert.strictEqual(r2.ok, true, JSON.stringify(r2.errors));
      },
    },
    {
      name: "T+1：当日买入的份额当日不可卖",
      fn() {
        const { svc } = freshBooks();
        addTrade(svc, "book-1", { side: "buy", symbol: "sz000001", qty: 1000, price: 12, fee: 5 });
        const st = svc.getState("book-1", { today: DAY });
        assert.strictEqual(st.positions[0].qty, 1000);
        assert.strictEqual(st.positions[0].available, 0, "当日买入可用应为 0");
        const r = svc.checkOrders("book-1", [{ symbol: "sz000001", side: "sell", qty: 1000, price: 12 }], { today: DAY });
        assert.strictEqual(r.ok, false);
        // 次日可卖
        const next = svc.getState("book-1", { today: "2026-12-03" });
        assert.strictEqual(next.positions[0].available, 1000);
      },
    },
    {
      name: "部分卖出后可用量按 FIFO 扣减（不重复计算）",
      fn() {
        const { svc } = freshBooks();
        addTrade(svc, "book-1", { side: "buy", symbol: "sz000001", qty: 1000, price: 12, fee: 5 });
        addTrade(svc, "book-1", { side: "buy", symbol: "sz000001", qty: 1000, price: 13, fee: 5 });
        addTrade(svc, "book-1", { side: "sell", symbol: "sz000001", qty: 1500, price: 14, fee: 12 });
        const st = svc.getState("book-1", { today: "2026-12-03" });
        assert.strictEqual(st.positions[0].qty, 500);
        assert.strictEqual(st.positions[0].available, 500);
      },
    },
    {
      name: "数量不是 100 的整数倍 → 拒绝",
      fn() {
        const { svc } = freshBooks();
        const r = svc.checkOrders("book-1", [{ symbol: "sh600000", side: "buy", qty: 150, price: 10 }]);
        assert.strictEqual(r.ok, false);
        assert.strictEqual(r.checked.length, 0);
      },
    },
    {
      name: "停用的 book 一律拒绝",
      fn() {
        const { svc, dir } = freshBooks();
        const j = JSON.parse(fs.readFileSync(path.join(dir, "books.json"), "utf-8"));
        j.books[0].enabled = false;
        fs.writeFileSync(path.join(dir, "books.json"), JSON.stringify(j), "utf-8");
        const r = svc.checkOrders("book-1", [{ symbol: "sh600000", side: "buy", qty: 100, price: 10 }]);
        assert.strictEqual(r.ok, false);
        assert.ok(/停用/.test(r.errors[0]));
      },
    },
    {
      name: "台账是追加式的：重算状态与逐笔累计一致",
      fn() {
        const { svc } = freshBooks();
        addTrade(svc, "book-1", { side: "buy", symbol: "sh600000", qty: 1000, price: 10, fee: 5 });
        addTrade(svc, "book-1", { side: "buy", symbol: "sh600000", qty: 1000, price: 11, fee: 5 });
        const st = svc.getState("book-1");
        assert.strictEqual(st.positions[0].qty, 2000);
        assert.ok(Math.abs(st.positions[0].cost - (10005 + 11005) / 2000) < 1e-6, "成本含费用");
        assert.ok(Math.abs(st.cash - (500000 - 10005 - 11005)) < 1e-6, "现金 = 额度 − 成本 − 费用");
      },
    },
    {
      name: "台账带 BOM 也能读（Windows 编辑器会写 BOM）",
      fn() {
        const { svc, dir } = freshBooks();
        const line = JSON.stringify({
          date: DAY, side: "buy", symbol: "sh510300", qty: 1000, price: 4, fee: 5, status: "filled",
        });
        fs.mkdirSync(path.join(dir, "book-1"), { recursive: true });
        fs.writeFileSync(
          path.join(dir, "book-1", "ledger.jsonl"),
          Buffer.concat([Buffer.from([0xef, 0xbb, 0xbf]), Buffer.from(line + "\n", "utf-8")])
        );
        const st = svc.getState("book-1");
        assert.strictEqual(st.trades, 1, "带 BOM 的台账不能被静默丢弃");
        assert.strictEqual(st.positions[0].qty, 1000);
      },
    },
  ],
};
