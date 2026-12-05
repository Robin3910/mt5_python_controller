"""开仓前的保证金闸门（纯函数）。

以损定量算手数时约束的是**止损亏损**（risk_amount），但仓位能不能开出来取决于
**保证金**——那是完全独立的一条线。加密货币合约的乘数很大（BTCUSD.C 1 手
= 10 BTC ≈ $44,000 名义），按风险反推出的手数所需保证金可能远超账户余额。

GTCGlobalSA 的实例：risk_amount=5000、止损距离 7135，系统按券商错填的
tick_value 算出 3 手，实际一手要 $71,351 止损亏，3 手的保证金瞬间吃光 $6,715
的余额 → 3,531 次 `No money` 重试 → 强制平仓，亏掉 $6,201。

所以下单前必须过一道保证金闸门：**所需保证金超过可用保证金的一定比例就拒单**。

阈值的取法：默认要求本次开仓占用的保证金不超过**可用保证金的 40%**。
留 60% 是给浮动亏损留的——保证金占用到 100% 那一刻，强平已经在路上了。
"""
from __future__ import annotations

import math
from typing import Any, Optional

# 单次开仓允许占用的保证金占可用保证金的最大比例。
# 超过就拒单：保证金占用到接近 100% 时强平已经不可避免。
DEFAULT_MARGIN_RATIO = 0.40


def _as_float(value: object, fallback: float = 0.0) -> float:
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    return fallback if math.isnan(num) or math.isinf(num) else num


def margin_gate(
    required_margin: Optional[float],
    free_margin: Optional[float],
    *,
    ratio: float = DEFAULT_MARGIN_RATIO,
) -> dict[str, Any]:
    """判断这一笔开仓是否放得过保证金闸门。

    `required_margin` 来自 `mt5.order_calc_margin`，`free_margin` 来自账户快照。
    **任一读不到就放行**：读不到保证金是「算不出」，不是「保证金不够」，
    两种情况的处置不该一样（fail-closed 会让休市/断连时完全无法开仓）。

    返回 {"ok", "reason", "required_margin", "free_margin", "ratio", "limit"}。
    """
    out: dict[str, Any] = {
        "ok": True,
        "reason": "",
        "required_margin": None,
        "free_margin": None,
        "ratio": 0.0,
        "limit": 0.0,
    }
    if required_margin is None or free_margin is None:
        return out
    req = _as_float(required_margin, -1.0)
    free = _as_float(free_margin, -1.0)
    if req < 0 or free < 0:
        return out
    out["required_margin"] = req
    out["free_margin"] = free
    limit = free * ratio
    out["limit"] = limit
    if free <= 0:
        out["ok"] = False
        out["reason"] = f"可用保证金为 {free:.2f}，无法开仓"
        return out
    out["ratio"] = req / free
    if req > limit:
        out["ok"] = False
        out["reason"] = (
            f"开仓保证金 {req:.2f} 超过可用保证金 {free:.2f} 的 {ratio:.0%}"
            f"（上限 {limit:.2f}）；请降低风险金额或手数，"
            "否则仓位开不出来会被强制平仓"
        )
    return out


def scale_down_to_margin(
    lot: float,
    required_margin: Optional[float],
    free_margin: Optional[float],
    *,
    ratio: float = DEFAULT_MARGIN_RATIO,
    volume_step: float = 0.0,
    volume_min: float = 0.0,
) -> float:
    """按保证金上限缩手数，缩不动就返回 0。

    只在「按比例缩手数后仍满足最小手数」时才返回缩后的手数；否则返回 0
    （宁可不按这个数开，也不要开出一个算错的数）。

    `required_margin` 是**当前手数**对应的保证金，按比例线性缩。
    """
    lot = _as_float(lot)
    if lot <= 0 or required_margin is None or free_margin is None:
        return lot
    req = _as_float(required_margin, -1.0)
    free = _as_float(free_margin, -1.0)
    if req <= 0 or free <= 0:
        return lot
    limit = free * ratio
    if req <= limit:
        return lot
    scaled = lot * (limit / req)
    step = _as_float(volume_step)
    if step > 0:
        steps = math.floor((scaled + 1e-9) / step)
        scaled = steps * step
    else:
        scaled = round(scaled, 2)
    vmin = _as_float(volume_min)
    if scaled < vmin:
        return 0.0
    return round(scaled, 8)
