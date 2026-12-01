# -*- coding: utf-8 -*-
"""mookquant * 强势股回踩 v2（加入趋势分层，减少牛市踏空）

v1 的问题（预赛实测）：牛市里中位超额 -11% ~ -28%，因为它一跌破 MA10 就清仓，
在普涨行情里被反复甩下车；而信号又太稀疏（2.9 年只有 6~11 笔），统计上不可信。

v2 的三处改动：

  1) **趋势分层出场**：用个股自身的 MA20/MA60 判断所处状态
       - 多头（close > MA60 且 MA20 > MA60）：只在跌破 MA20 时卖 → 拿得住
       - 非多头：仍按跌破 MA10 卖 → 熊市里快跑
     （用个股自身趋势作代理，因为策略上下文里拿不到指数 bars）

  2) **放宽入场**：新增 touchTol —— 收盘允许在 MA5 下方 x% 以内也算"回踩到位"，
     并放宽缩量比上限，目的把交易笔数从 6~11 提到 20~30，样本才够判断。

  3) **保留全部过滤**：60 日涨停次数上限（排老妖）、近 N 日涨停、回撤区间、缩量。
     这些是 v1 里唯一经得起推敲的部分，不动。

依然保持**无状态**（不使用 self._state），保证回测与实盘 model_server 重放一致。
"""

from strategies.base import StrategyBase, Signal


class StrongPullback2Strategy(StrategyBase):
    """强势股回踩 v2：趋势分层 + 放宽入场。"""

    name = "strong_pullback2"
    display_name = "强势股回踩 v2"
    description = "近 N 日涨停过的票，缩量回踩短均线买入；多头趋势跌破 MA20 才卖，否则跌破 MA10 卖"
    version = "2.0"
    trigger_mode = "bar"
    is_portfolio = False

    params_schema = [
        {"key": "limitUpLookback", "type": "int", "default": 15, "min": 3, "max": 60,
         "label": "涨停回看天数"},
        {"key": "maxLimitUps60", "type": "int", "default": 7, "min": 1, "max": 30,
         "label": "60日涨停次数上限"},
        {"key": "pullbackMin", "type": "float", "default": 0.05, "min": 0, "max": 0.5,
         "label": "最小回撤"},
        {"key": "pullbackMax", "type": "float", "default": 0.30, "min": 0.05, "max": 0.8,
         "label": "最大回撤"},
        {"key": "volShrink", "type": "float", "default": 0.9, "min": 0.2, "max": 1.5,
         "label": "回踩缩量比上限"},
        {"key": "touchTol", "type": "float", "default": 0.02, "min": 0, "max": 0.1,
         "label": "回踩容差", "description": "收盘低于 MA5 这个比例以内仍算踩到位"},
        {"key": "maShort", "type": "int", "default": 5, "min": 2, "max": 20, "label": "短均线"},
        {"key": "maExitBear", "type": "int", "default": 10, "min": 3, "max": 30,
         "label": "非多头出场均线"},
        {"key": "maExitBull", "type": "int", "default": 20, "min": 5, "max": 60,
         "label": "多头出场均线"},
        {"key": "maRegime", "type": "int", "default": 60, "min": 20, "max": 250,
         "label": "趋势判定均线"},
        {"key": "limitUpPct", "type": "float", "default": 0.098, "min": 0.05, "max": 0.21,
         "label": "涨停阈值"},
    ]

    def _is_limit_up(self, closes, i):
        if i < 1 or i >= len(closes):
            return False
        prev = closes[i - 1]
        if prev <= 0:
            return False
        return closes[i] >= prev * (1 + float(self.params.get("limitUpPct", 0.098))) - 1e-9

    def _ma(self, closes, n):
        if n <= 0 or len(closes) < n:
            return None
        return sum(closes[-n:]) / n

    def on_bar(self, bar, ctx):
        bars = ctx.bars
        n_regime = int(self.params.get("maRegime", 60) or 60)
        if len(bars) < max(n_regime + 1, 61):
            return None

        closes = [b["close"] for b in bars]
        highs = [b["high"] for b in bars]
        vols = [b.get("volume") or 0 for b in bars]
        last = closes[-1]
        if last <= 0:
            return None

        n_short = int(self.params.get("maShort", 5) or 5)
        n_bear = int(self.params.get("maExitBear", 10) or 10)
        n_bull = int(self.params.get("maExitBull", 20) or 20)
        ma_short = self._ma(closes, n_short)
        ma_bear = self._ma(closes, n_bear)
        ma_bull = self._ma(closes, n_bull)
        ma_regime = self._ma(closes, n_regime)
        if None in (ma_short, ma_bear, ma_bull, ma_regime):
            return None

        # 趋势分层：多头（价格在长期均线上方且中期均线上穿长期）
        is_bull = last > ma_regime and ma_bull > ma_regime

        # ---- 出场 ----
        exit_ma, exit_n = (ma_bull, n_bull) if is_bull else (ma_bear, n_bear)
        if last < exit_ma:
            return Signal(action="sell",
                          reason="跌破 {} 日线（{}）".format(exit_n, "多头" if is_bull else "非多头"),
                          indicators={"close": round(last, 3), "exitMa": round(exit_ma, 3)})

        # ---- 入场过滤 ----
        max_lu = int(self.params.get("maxLimitUps60", 7) or 7)
        lu60 = sum(1 for i in range(max(1, len(closes) - 60), len(closes)) if self._is_limit_up(closes, i))
        if lu60 > max_lu:
            return None

        lookback = int(self.params.get("limitUpLookback", 15) or 15)
        recent = [i for i in range(max(1, len(closes) - lookback), len(closes))
                  if self._is_limit_up(closes, i)]
        if not recent:
            return None
        lu_idx = recent[-1]

        hi60 = max(highs[-60:])
        if hi60 <= 0:
            return None
        pullback = 1.0 - last / hi60
        pmin = float(self.params.get("pullbackMin", 0.05) or 0.0)
        pmax = float(self.params.get("pullbackMax", 0.30) or 1.0)
        if pullback < pmin or pullback > pmax:
            return None

        post_vols = [v for v in vols[lu_idx + 1:] if v > 0]
        if post_vols and vols[lu_idx] > 0:
            shrink = float(self.params.get("volShrink", 0.9) or 0.9)
            if (sum(post_vols) / len(post_vols)) > vols[lu_idx] * shrink:
                return None

        # 回踩到位：收盘在 MA5 上方，或在其下方 touchTol 以内
        tol = float(self.params.get("touchTol", 0.02) or 0.0)
        if last < ma_short * (1 - tol):
            return None

        return Signal(
            action="buy",
            reason="强势回踩v2：近{}日涨停/回撤{:.1f}%/{}".format(
                lookback, pullback * 100, "多头" if is_bull else "非多头"),
            indicators={
                "limitUps60": lu60,
                "pullback": round(pullback, 4),
                "close": round(last, 3),
                "ma_short": round(ma_short, 3),
                "is_bull": is_bull,
            },
        )
