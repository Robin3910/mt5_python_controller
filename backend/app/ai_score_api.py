"""AI 评分 API（只读展示）：聚合各周期 K 线后交给 ai_score 引擎计算。

仅供看板观察，不参与开仓、过滤与风控。单周期取数失败不拖垮整体（引擎按可用周期降级）；
全部周期都失败才返回 409。结果短缓存 60 秒，避免多名用户同时打开看板重复惊动节点终端。
"""
from __future__ import annotations

import asyncio
import re
import time

from fastapi import APIRouter, Depends, HTTPException, Query

from . import ai_score, market_probe, news_guard
from .deps import any_node_or_404, get_principal, get_store
from .permissions import Principal
from .redis_store import RedisStore

router = APIRouter(prefix="/api/nodes", tags=["ai-score"])

_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9._#/-]{0,31}$")

# 各周期取数根数（只为让 EMA50/RSI 收敛与结构识别有足够历史，高周期受节点侧上限约束）
TIMEFRAME_BARS: dict[str, int] = {"M5": 200, "M15": 200, "H1": 200, "H4": 200, "D1": 150}

CACHE_TTL_SECONDS = 60.0
_cache: dict[tuple[str, str], tuple[float, dict]] = {}


def _reset_cache() -> None:
    _cache.clear()


async def _fetch_tf(node_id: str, sym: str, tf: str, count: int) -> list[dict]:
    market = await market_probe.fetch(node_id, sym, tf, count)
    bars = [b for b in (market.get("bars") or []) if isinstance(b, dict)]
    # 末根多为未收盘 K 线，评分只吃已收盘 K 线，直接丢弃
    return bars[:-1] if len(bars) > 1 else bars


@router.get("/{node_id}/ai-score")
async def node_ai_score(
    node_id: str,
    symbol: str = Query(..., description="品种代码，如 XAUUSD"),
    store: RedisStore = Depends(get_store),
    p: Principal = Depends(get_principal),
):
    """双画像（剥头皮/波段）AI 评分快照。登录即可看，任意节点可作行情源。"""
    await any_node_or_404(store, node_id)
    sym = (symbol or "").strip().upper()
    if not _SYMBOL_RE.match(sym):
        raise HTTPException(status_code=400, detail="品种代码无效")

    key = (node_id, sym)
    hit = _cache.get(key)
    now = time.time()
    if hit and hit[0] > now:
        return {**hit[1], "cached": True}

    results = await asyncio.gather(
        *(_fetch_tf(node_id, sym, tf, count) for tf, count in TIMEFRAME_BARS.items()),
        return_exceptions=True,
    )
    bars_by_tf: dict[str, list[dict]] = {}
    errors: list[str] = []
    for tf, res in zip(TIMEFRAME_BARS, results):
        if isinstance(res, BaseException):
            errors.append(f"{tf}: {res}")
        elif res:
            bars_by_tf[tf] = res
    if not bars_by_tf:
        raise HTTPException(status_code=409, detail="行情读取失败：" + "；".join(errors[:3]))

    env: dict = {"news_blocked": False, "news_reason": None}
    try:
        status = await news_guard.current_status(p.user_id, sym)
        env = {"news_blocked": bool(status.get("blocked")), "news_reason": status.get("reason")}
    except Exception:  # noqa: BLE001 新闻状态读不到不阻断评分，置信度按无事件计算
        pass

    result = ai_score.evaluate(bars_by_tf, env)
    payload = {
        "node_id": node_id,
        "symbol": sym,
        "updated_at": now,
        "cached": False,
        "errors": errors,
        "news_blocked": env["news_blocked"],
        "news_reason": env.get("news_reason"),
        **result,
    }
    _cache[key] = (now + CACHE_TTL_SECONDS, payload)
    if len(_cache) > 64:
        for k in list(_cache)[: len(_cache) - 64]:
            _cache.pop(k, None)
    return payload
