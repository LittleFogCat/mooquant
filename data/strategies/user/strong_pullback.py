# -*- coding: utf-8 -*-
"""mookquant * 强势股回踩（策略1 可执行版）

为什么不是"打板"：涨停时卖盘为零，我们既没有盘口数据判断封单，也无法在涨停价成交
（限价超过涨跌幅限制会废单）。所以保留"涨停 = 强度信号"的内核，把入场时机换成
**缩量回踩 5 日线**——全部判断只用日线，可回测、可复现。

规则（全部无状态，只依赖当前 bars，保证回测与实盘一致）：

  1) 过滤：60 日涨停次数 ≤ maxLimitUps60（排除老妖）；近 limitUpLookback 日内至少 1 次涨停
  2) 位置：距 60 日最高价回撤在 [pullbackMin, pullbackMax]（太低=强度没了，太高=还没回调）
  3) 缩量：涨停日之后的均量 < 涨停日量 × volShrink（回踩要缩量）
  4) 入场：收盘 ≥ MA(maLong) 且收盘 ≥ MA(maShort)  → buy
  5) 出场：收盘 < MA(maLong) → sell（趋势破坏）

注意：**不要用 self._state 做跨 bar 状态**。实盘信号走 model_server 的 `_compute_signal`，
它每次调用都会重放全部历史并重置 `_state`，用了就会与回测行为不一致。
"""

from strategies.base import StrategyBase, Signal


class StrongPullbackStrategy(StrategyBase):
    """涨停强度 + 缩量回踩（日线，无状态）。"""

    name = "strong_pullback"
    display_name = "强势股回踩"
    description = "近 N 日涨停过的票，缩量回踩 5 日线且不破 10 日线时买入；跌破 10 日线卖出"
    version = "1.0"
    trigger_mode = "bar"
    is_portfolio = False

    params_schema = [
        {"key": "limitUpLookback", "type": "int", "default": 10, "min": 3, "max": 60,
         "label": "涨停回看天数", "description": "近 N 日内至少出现过 1 次涨停"},
        {"key": "maxLimitUps60", "type": "int", "default": 7, "min": 1, "max": 30,
         "label": "60日涨停次数上限", "description": "超过则视为老妖，直接排除"},
        {"key": "pullbackMin", "type": "float", "default": 0.05, "min": 0, "max": 0.5,
         "label": "最小回撤", "description": "距 60 日高点至少回撤多少（默认 5%）"},
        {"key": "pullbackMax", "type": "float", "default": 0.25, "min": 0.05, "max": 0.8,
         "label": "最大回撤", "description": "回撤超过这个值视为强度消失（默认 25%）"},
        {"key": "volShrink", "type": "float", "default": 0.6, "min": 0.2, "max": 1.2,
         "label": "回踩缩量比", "description": "回踩期均量 / 涨停日量 的上限"},
        {"key": "maShort", "type": "int", "default": 5, "min": 2, "max": 20, "label": "短均线"},
        {"key": "maLong", "type": "int", "default": 10, "min": 3, "max": 60, "label": "长均线"},
        {"key": "limitUpPct", "type": "float", "default": 0.098, "min": 0.05, "max": 0.21,
         "label": "涨停阈值", "description": "主板 10% 口径用 0.098"},
    ]

    def _is_limit_up(self, closes, i):
        if i < 1 or i >= len(closes):
            return False
        prev = closes[i - 1]
        if prev <= 0:
            return False
        return closes[i] >= prev * (1 + float(self.params.get("limitUpPct", 0.098))) - 1e-9

    def on_bar(self, bar, ctx):
        bars = ctx.bars
        ma_long_n = int(self.params.get("maLong", 10) or 10)
        need = max(61, ma_long_n + 1)
        if len(bars) < need:
            return None

        closes = [b["close"] for b in bars]
        highs = [b["high"] for b in bars]
        vols = [b.get("volume") or 0 for b in bars]
        last = closes[-1]
        if last <= 0:
            return None

        ma_short_n = int(self.params.get("maShort", 5) or 5)
        ma_short = sum(closes[-ma_short_n:]) / ma_short_n
        ma_long = sum(closes[-ma_long_n:]) / ma_long_n

        # 出场优先：跌破长均线即离场（趋势破坏）
        if last < ma_long:
            return Signal(action="sell", reason="跌破 {} 日线".format(ma_long_n),
                          indicators={"close": round(last, 3), "ma_long": round(ma_long, 3)})

        # ---- 入场过滤 ----
        max_lu = int(self.params.get("maxLimitUps60", 7) or 7)
        lu60 = sum(1 for i in range(max(1, len(closes) - 60), len(closes)) if self._is_limit_up(closes, i))
        if lu60 > max_lu:
            return None

        lookback = int(self.params.get("limitUpLookback", 10) or 10)
        recent = [i for i in range(max(1, len(closes) - lookback), len(closes))
                  if self._is_limit_up(closes, i)]
        if not recent:
            return None
        lu_idx = recent[-1]

        # 位置：距 60 日高点回撤
        hi60 = max(highs[-60:])
        if hi60 <= 0:
            return None
        pullback = 1.0 - last / hi60
        pmin = float(self.params.get("pullbackMin", 0.05) or 0.0)
        pmax = float(self.params.get("pullbackMax", 0.25) or 1.0)
        if pullback < pmin or pullback > pmax:
            return None

        # 缩量：涨停日之后的均量相对涨停日
        post_vols = [v for v in vols[lu_idx + 1:] if v > 0]
        if post_vols and vols[lu_idx] > 0:
            shrink = float(self.params.get("volShrink", 0.6) or 0.6)
            if (sum(post_vols) / len(post_vols)) > vols[lu_idx] * shrink:
                return None

        # 站上短均线才买（避免下跌中继）
        if last < ma_short:
            return None

        return Signal(
            action="buy",
            reason="强势回踩：近{}日涨停/回撤{:.1f}%/缩量".format(lookback, pullback * 100),
            indicators={
                "limitUps60": lu60,
                "pullback": round(pullback, 4),
                "close": round(last, 3),
                "ma_short": round(ma_short, 3),
                "ma_long": round(ma_long, 3),
            },
        )
