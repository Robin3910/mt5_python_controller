"""AI 评分引擎（纯计算，无 I/O）：只用于看板展示，不参与开仓/过滤/风控。

设计要点（可扩展）：
- 因子注册制：每个因子是一个纯函数，输入各周期已收盘 K 线，输出 -100~+100 子分；
  新增因子只需写一个函数并登记到 FACTORS + 两个画像的权重表，聚合代码不动。
- 双画像：scalp（剥头皮，M5/M15/H1）与 swing（波段，M15/H1/H4/D1）共用同一套因子，
  只靠权重表区分；权重为 0 表示该画像不启用该因子。
- 方向分与置信度分离：置信度由数据完整度、周期一致性、因子分歧与新闻窗口共同决定。
- 只吃已收盘 K 线：调用方须保证最后一根是已收盘 K 线（引擎不做对齐猜测）。
"""
from __future__ import annotations

import math
from typing import Callable

from . import trend_indicators as ti

VERSION = "ai-score-v1"
DISCLAIMER = "仅供看板观察，不构成交易建议"

# 画像定义：周期集（由重到轻即权重顺序）与因子权重（未列出=0 不启用）
PROFILES: dict[str, dict] = {
    "scalp": {
        "label": "剥头皮（15–60 分钟）",
        "timeframes": ["H1", "M15", "M5"],
        "tf_weights": {"H1": 0.2, "M15": 0.35, "M5": 0.45},
        "weights": {
            "mtf_trend": 0.20, "ema_momentum": 0.22, "rsi_momentum": 0.10,
            "macd_momentum": 0.08, "structure": 0.10, "smc_position": 0.12,
            "volatility": 0.08, "exhaustion": 0.10,
        },
    },
    "swing": {
        "label": "波段（1–4 小时）",
        "timeframes": ["D1", "H4", "H1", "M15"],
        "tf_weights": {"D1": 0.35, "H4": 0.30, "H1": 0.20, "M15": 0.15},
        "weights": {
            "mtf_trend": 0.30, "ema_momentum": 0.10, "rsi_momentum": 0.06,
            "macd_momentum": 0.04, "structure": 0.20, "smc_position": 0.18,
            "volatility": 0.07, "exhaustion": 0.05,
        },
    },
}

FACTOR_CATEGORIES = {
    "mtf_trend": "多周期趋势", "ema_momentum": "动量", "rsi_momentum": "动量",
    "macd_momentum": "动量", "structure": "市场结构", "smc_position": "SMC位置",
    "volatility": "波动状态", "exhaustion": "衰竭风险",
}


def _clamp(v: float, lo: float = -100.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


def _closes(bars: list[dict]) -> list[float]:
    return ti.closes_of(bars)


def _valid(bars_by_tf: dict, tfs: list[str]) -> list[str]:
    out = []
    for tf in tfs:
        bars = bars_by_tf.get(tf) or []
        if len([b for b in bars if isinstance(b, dict) and float(b.get("close") or 0) > 0]) >= 55:
            out.append(tf)
    return out


def _tf_trend_score(bars: list[dict]) -> float | None:
    """单周期趋势子分：EMA50 偏离（60%）+ EMA20/50 斜率方向（40%）。"""
    closes = _closes(bars)
    if len(closes) < 55:
        return None
    ema50 = ti.ema_series(closes, 50)
    ema20 = ti.ema_series(closes, 20)
    if ema50[-1] is None or ema20[-1] is None or ema50[-1] <= 0:
        return None
    price = closes[-1]
    dev = (price - float(ema50[-1])) / float(ema50[-1]) * 100.0
    slope = (float(ema20[-1]) - float(ema50[-1])) / float(ema50[-1]) * 100.0
    return _clamp(dev / 0.6 * 60.0 + slope / 0.4 * 40.0) if False else _clamp(
        _clamp(dev / 0.6, -1, 1) * 60.0 + _clamp(slope / 0.4, -1, 1) * 40.0)


def _atr(bars: list[dict], period: int = 14) -> float | None:
    rows = [b for b in bars if isinstance(b, dict)]
    if len(rows) < period + 1:
        return None
    trs = []
    for i in range(1, len(rows)):
        h = float(rows[i].get("high") or 0); l = float(rows[i].get("low") or 0)
        pc = float(rows[i - 1].get("close") or 0)
        if h <= 0 or l <= 0 or pc <= 0:
            continue
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < period:
        return None
    return sum(trs[-period:]) / period


def _atr_percentile(bars: list[dict]) -> float | None:
    """当前 ATR 相对近 100 根 ATR 的分位（0~1），判断波动是否异常。"""
    rows = [b for b in bars if isinstance(b, dict)]
    if len(rows) < 60:
        return None
    vals = []
    for end in range(len(rows) - 100, len(rows)):
        if end < 15:
            continue
        v = _atr(rows[: end + 1])
        if v is not None:
            vals.append(v)
    if len(vals) < 20:
        return None
    cur = vals[-1]
    return sum(1 for v in vals if v <= cur) / len(vals)


# ---------------- 因子（纯函数：bars_by_tf + 画像周期权重 -> 子分） ----------------

def f_mtf_trend(ctx: dict) -> dict:
    scores, tfs = ctx["scores"], ctx["tfs"]
    if not scores:
        return {"score": None, "detail": "无可用周期"}
    total_w = sum(ctx["tf_weights"].get(t, 0) for t in scores) or 1.0
    s = sum(scores[t] * ctx["tf_weights"].get(t, 0) for t in scores) / total_w
    agree = "一致" if all(v > 5 for v in scores.values()) or all(v < -5 for v in scores.values()) else "分歧"
    return {"score": round(s, 2), "detail": f"{agree}：" + "、".join(f"{t} {scores[t]:+.0f}" for t in tfs if t in scores)}


def f_ema_momentum(ctx: dict) -> dict:
    vals = []
    for tf in ctx["tfs"]:
        bars = ctx["bars"].get(tf) or []
        closes = _closes(bars)
        if len(closes) < 55:
            continue
        e20, e50 = ti.ema_series(closes, 20), ti.ema_series(closes, 50)
        if e20[-1] and e50[-1]:
            vals.append(_clamp((float(e20[-1]) - float(e50[-1])) / float(e50[-1]) * 100 / 0.3 * 100))
    if not vals:
        return {"score": None, "detail": "EMA 数据不足"}
    return {"score": round(sum(vals) / len(vals), 2), "detail": f"EMA20/50 拉开 {sum(vals)/len(vals):+.0f}"}


def f_rsi_momentum(ctx: dict) -> dict:
    vals = []
    for tf in ctx["tfs"]:
        closes = _closes(ctx["bars"].get(tf) or [])
        r = ti.rsi_series(closes, 14)
        if r and r[-1] is not None:
            vals.append(ti.rsi_raw_score(float(r[-1]), 60.0, 40.0))
    if not vals:
        return {"score": None, "detail": "RSI 数据不足"}
    return {"score": round(sum(vals) / len(vals), 2), "detail": f"RSI 动量均值 {sum(vals)/len(vals):+.0f}"}


def f_macd_momentum(ctx: dict) -> dict:
    vals = []
    for tf in ctx["tfs"]:
        closes = _closes(ctx["bars"].get(tf) or [])
        if len(closes) < 60:
            continue
        e12, e26 = ti.ema_series(closes, 12), ti.ema_series(closes, 26)
        pairs = [(a, b) for a, b in zip(e12, e26) if a is not None and b is not None]
        if len(pairs) < 3:
            continue
        hist_now = float(pairs[-1][0]) - float(pairs[-1][1])
        hist_prev = float(pairs[-3][0]) - float(pairs[-3][1])
        scale = float(pairs[-1][1]) or 1.0
        vals.append(_clamp((hist_now - hist_prev) / abs(scale) * 100 * 200))
    if not vals:
        return {"score": None, "detail": "MACD 数据不足"}
    return {"score": round(sum(vals) / len(vals), 2), "detail": "MACD 柱扩张/收敛方向"}


def _swings(bars: list[dict], n: int = 5) -> tuple[list[int], list[int]]:
    highs, lows = [], []
    rows = [b for b in bars if isinstance(b, dict)]
    for i in range(n, len(rows) - n):
        h = float(rows[i].get("high") or 0); l = float(rows[i].get("low") or 0)
        if h <= 0 or l <= 0:
            continue
        if all(float(rows[j].get("high") or 0) < h for j in range(i - n, i + n + 1) if j != i):
            highs.append(i)
        if all(float(rows[j].get("low") or 0) > l for j in range(i - n, i + n + 1) if j != i):
            lows.append(i)
    return highs, lows


def f_structure(ctx: dict) -> dict:
    tf = ctx["tfs"][-2] if len(ctx["tfs"]) >= 2 else ctx["tfs"][0]  # 取中周期看结构
    bars = ctx["bars"].get(tf) or []
    rows = [b for b in bars if isinstance(b, dict)]
    if len(rows) < 60:
        return {"score": None, "detail": "结构数据不足"}
    highs, lows = _swings(rows)
    if len(highs) < 2 or len(lows) < 2:
        return {"score": None, "detail": "摆动点不足"}
    hh = float(rows[highs[-1]]["high"]) > float(rows[highs[-2]]["high"])
    hl = float(rows[lows[-1]]["low"]) > float(rows[lows[-2]]["low"])
    lh = not hh; ll = not hl
    if hh and hl:
        return {"score": 70.0, "detail": f"{tf} 高高点+高低点（看涨结构）"}
    if lh and ll:
        return {"score": -70.0, "detail": f"{tf} 低高点+低低点（看跌结构）"}
    if hh and ll:
        return {"score": 15.0, "detail": f"{tf} 区间扩张，方向未定"}
    return {"score": -15.0, "detail": f"{tf} 区间收敛，方向未定"}


def f_smc_position(ctx: dict) -> dict:
    tf = ctx["tfs"][-1]
    bars = [b for b in (ctx["bars"].get(tf) or []) if isinstance(b, dict)]
    if len(bars) < 55:
        return {"score": None, "detail": "SMC 数据不足"}
    highs = [float(b.get("high") or 0) for b in bars]
    lows = [float(b.get("low") or 0) for b in bars]
    px = float(bars[-1].get("close") or 0)
    top, bot = max(highs), min(lows)
    if top <= bot or px <= 0:
        return {"score": None, "detail": "区间无效"}
    pos = (px - bot) / (top - bot)  # 0=底部(Discount) 1=顶部(Premium)
    score = _clamp((0.5 - pos) * 120)  # 折扣区偏多、溢价区偏空
    fvg_note = ""
    for i in range(2, len(bars)):
        if float(bars[i].get("low") or 9e18) > float(bars[i - 2].get("high") or 0):
            score = _clamp(score + 10); fvg_note = "、近多头FVG"; break
        if float(bars[i].get("high") or 0) < float(bars[i - 2].get("low") or 9e18):
            score = _clamp(score - 10); fvg_note = "、近空头FVG"; break
    zone = "折扣区" if pos < 0.35 else "溢价区" if pos > 0.65 else "中间区"
    return {"score": round(score, 2), "detail": f"{tf} 处于{zone}（分位 {pos:.0%}）{fvg_note}"}


def f_volatility(ctx: dict) -> dict:
    tf = ctx["tfs"][-1]
    bars = ctx["bars"].get(tf) or []
    pct = _atr_percentile(bars)
    trend = ctx["scores"].get(tf)
    if pct is None or trend is None:
        return {"score": None, "detail": "波动数据不足"}
    # 波动放大且方向明确 -> 强化；波动极端 -> 衰减（高风险区不追）
    if pct > 0.95:
        return {"score": round(trend * 0.3, 2), "detail": f"{tf} ATR 分位 {pct:.0%} 极端，方向信号衰减"}
    strength = 0.5 + pct  # 0.5~1.5
    return {"score": round(_clamp(trend * strength), 2), "detail": f"{tf} ATR 分位 {pct:.0%}"}


def f_exhaustion(ctx: dict) -> dict:
    tf = ctx["tfs"][-1]
    bars = [b for b in (ctx["bars"].get(tf) or []) if isinstance(b, dict)]
    closes = _closes(bars)
    if len(closes) < 30:
        return {"score": None, "detail": "衰竭数据不足"}
    # 神奇九转（简化 TD Setup）：close vs close[-4] 连续计数
    buy = sell = 0
    for i in range(4, len(closes)):
        buy = buy + 1 if closes[i] < closes[i - 4] else 0
        sell = sell + 1 if closes[i] > closes[i - 4] else 0
        if buy >= 9: buy = 0
        if sell >= 9: sell = 0
    r = ti.rsi_series(closes, 14)
    rsi_dir = 0.0
    if r and r[-1] is not None:
        rsi_dir = ti.rsi_raw_score(float(r[-1]), 70.0, 30.0)  # 只在极端区表态
    trend = ctx["scores"].get(tf) or 0.0
    score = 0.0
    if buy >= 6:
        score += 35.0  # 连续下跌后看涨衰竭
    elif sell >= 6:
        score -= 35.0
    score += _clamp(-rsi_dir * 0.4) if rsi_dir else 0.0
    # 本因子只做逆趋势衰竭提示：与主方向同向时削弱其绝对值由权重自然实现，这里只报强度
    return {"score": round(_clamp(score), 2), "detail": f"{tf} 九转 买{buy}/卖{sell}" + (f"，RSI极端 {rsi_dir:+.0f}" if rsi_dir else "")}


FACTORS: dict[str, Callable[[dict], dict]] = {
    "mtf_trend": f_mtf_trend, "ema_momentum": f_ema_momentum, "rsi_momentum": f_rsi_momentum,
    "macd_momentum": f_macd_momentum, "structure": f_structure, "smc_position": f_smc_position,
    "volatility": f_volatility, "exhaustion": f_exhaustion,
}


def _label(score: float) -> str:
    if score > 20: return "bullish"
    if score < -20: return "bearish"
    return "neutral"


def evaluate(bars_by_tf: dict, env: dict | None = None) -> dict:
    """对各画像分别评分。env: {news_blocked: bool, news_reason: str|None}（仅影响置信度）。"""
    env = env or {}
    tf_scores: dict[str, float] = {}
    for tf, bars in (bars_by_tf or {}).items():
        s = _tf_trend_score(bars or [])
        if s is not None:
            tf_scores[tf] = round(s, 2)
    data_time = 0.0
    for bars in (bars_by_tf or {}).values():
        for b in bars or []:
            if isinstance(b, dict):
                data_time = max(data_time, float(b.get("time") or 0))

    profiles = {}
    for pid, prof in PROFILES.items():
        tfs = _valid(bars_by_tf or {}, prof["timeframes"])
        ctx = {"bars": bars_by_tf or {}, "tfs": tfs or prof["timeframes"],
               "tf_weights": prof["tf_weights"],
               "scores": {t: tf_scores[t] for t in tfs if t in tf_scores}}
        rows, weighted, wsum = [], 0.0, 0.0
        for fid, fn in FACTORS.items():
            w = float(prof["weights"].get(fid, 0.0))
            if w <= 0:
                continue
            try:
                res = fn(ctx)
            except Exception:  # noqa: BLE001 因子失败不拖垮整体（新因子亦然）
                res = {"score": None, "detail": "计算异常"}
            sc = res.get("score")
            contrib = round(float(sc) * w, 2) if sc is not None else 0.0
            if sc is not None:
                weighted += float(sc) * w; wsum += w
            rows.append({"id": fid, "label": fid, "category": FACTOR_CATEGORIES.get(fid, ""),
                         "score": None if sc is None else round(float(sc), 2),
                         "weight": w, "contribution": contrib, "detail": str(res.get("detail", ""))})
        score = round(weighted / wsum, 2) if wsum > 0 else 0.0
        # 置信度：覆盖度 × 一致性 × 分歧惩罚 × 新闻窗口
        cover = wsum / sum(prof["weights"].values()) if prof["weights"] else 0.0
        vals = [r["score"] for r in rows if r["score"] is not None]
        agree = 0.0
        if vals and score != 0:
            agree = sum(1 for v in vals if (v > 0) == (score > 0)) / len(vals)
        spread = 0.0
        if len(vals) >= 2:
            mean = sum(vals) / len(vals)
            spread = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals)) / 100.0
        conf = _clamp((cover * 55 + agree * 45) * (1 - min(spread, 0.6) * 0.5), 0, 100)
        if env.get("news_blocked"):
            conf *= 0.55
        conf = round(conf, 1)
        risk = "high" if (env.get("news_blocked") or conf < 35) else "medium" if conf < 60 else "low"
        rows.sort(key=lambda r: abs(r["contribution"]), reverse=True)
        profiles[pid] = {
            "score": score, "label": _label(score), "confidence": conf, "risk_level": risk,
            "timeframe_scores": {t: ctx["scores"][t] for t in prof["timeframes"] if t in ctx["scores"]},
            "factors": rows,
            "top_positive": [r["id"] for r in rows if r["contribution"] > 0][:3],
            "top_negative": [r["id"] for r in rows if r["contribution"] < 0][:3],
            "available_timeframes": tfs,
        }
    return {"ready": bool(tf_scores), "version": VERSION, "disclaimer": DISCLAIMER,
            "data_time": data_time, "timeframe_scores": tf_scores, "profiles": profiles}
