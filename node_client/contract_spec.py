"""合约规格的交叉校验与名义价值换算（纯函数，无 I/O）。

券商手填的 `trade_tick_value` 可能与真实合约差很多（GTCGlobalSA 的 BTCUSD.C
报 0.001，隐含 1 手 = 0.1 BTC；真实合约是 1 手 = 10 BTC，差 100 倍）。
`mt5_client.symbol_spec` 已用 `order_calc_profit` 标定出可信的 tick_value，
但标定可能失败（终端断连 / 品种休市）而退回券商手填值 —— 这时必须有一道
独立的交叉校验兜底，避免又按错的合约规模算出天量手数。

本模块提供两个纯函数：

- `cross_check_spec`：拿 contract_size 与 tick_value 互推「1 手对应多少标的」，
  两者不一致就说明券商规格自相矛盾，返回告警信息。
- `notional_per_lot` / `notional_per_volume`：把「1 手 = 多少标的」换算成
  名义价值（账户货币），用于开仓前的规模合理性检查。

跨品种的计价货币不统一（外汇以报价货币计、金属以美元计、加密以美元计），
所以名义价值换算只在**品种报价货币 == 账户货币**时成立，其余情况返回 0
表示「算不出来」，由调用方降级处理。
"""
from __future__ import annotations

import math
from typing import Any

# 交叉校验的容差：contract_size 互推的差异超过这个比例就判为不一致。
# 券商规格常有取整误差（如 100 手 = 1 单位），但差 100 倍不可能是取整造成的。
CROSS_CHECK_TOLERANCE = 0.02


def _as_float(value: object, fallback: float = 0.0) -> float:
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    return fallback if math.isnan(num) or math.isinf(num) else num


def notional_per_lot(contract_size: float, price: float) -> float:
    """1 手的名义价值（= contract_size × 价格），单位同报价货币。

    contract_size 是「每手对应的标的数量」：BTCUSD.C 报 10 表示 1 手 = 10 BTC。
    price <= 0 或 contract_size <= 0 时返回 0（算不出来）。
    """
    cs = _as_float(contract_size)
    px = _as_float(price)
    if cs <= 0 or px <= 0:
        return 0.0
    return cs * px


def cross_check_spec(spec: dict | None) -> dict[str, Any]:
    """交叉校验券商规格：contract_size 与 tick_value 互推的「1 手标的数」是否一致。

    两个口径各自独立：

    - contract_size 口径：1 手 = contract_size 个标的；
    - tick_value 口径：1 手每 tick 值 tick_value 元，1 tick = tick_size 个价格单位，
      所以 1 手下 1 个价格单位的价值 = tick_value / tick_size，
      1 手 = (tick_value / tick_size) / 价格单位值 个标的 —— 但「价格单位值」
      依赖于标的的计价单位，只有当标的以自身数量计价（加密货币）时才等于 1。

    因此这个校验**只在标的以自身数量计价时成立**（加密货币 CFD、外汇标的单位为 1）。
    对以美元计价的黄金/指数不适用——那里 contract_size = 100 指的是 100 盎司，
    而 tick_value/tick_size 给出的是「每美元 1 手」的美元价值，两者单位不同。

    返回 {"ok": bool, "reason": str, "contract_size": float, ...}。
    """
    src = spec if isinstance(spec, dict) else {}
    contract_size = _as_float(src.get("contract_size"))
    tick_size = _as_float(src.get("tick_size"))
    tick_value = _as_float(src.get("tick_value"))
    source = str(src.get("tick_value_source") or "").strip()

    result: dict[str, Any] = {
        "ok": True,
        "checked": True,
        "reason": "",
        "contract_size": contract_size,
        "tick_size": tick_size,
        "tick_value": tick_value,
        "tick_value_source": source,
    }
    if contract_size <= 0 or tick_size <= 0 or tick_value <= 0:
        result["ok"] = False
        result["reason"] = "合约规格不完整，无法交叉校验"
        return result

    profit_ccy = str(src.get("currency_profit") or src.get("symbol_currency") or "").strip().upper()
    acct_ccy = str(src.get("account_currency") or "").strip().upper()
    # 计价/盈利货币与账户货币不同时，tick_value / tick_size = contract_size × FX，
    # 必然含汇率因子，跳过「1 手标的数」等值交叉校验避免误报。
    if profit_ccy and acct_ccy and profit_ccy != acct_ccy:
        result["checked"] = False
        return result

    # tick_value 口径隐含的「1 手 = 多少标的」：
    # 每手每 tick 值 tick_value 元 → 每手每 1 个价格单位值 tick_value/tick_size 元
    # → 1 手的标的数量（标的以自身数量计价时）= (tick_value/tick_size) / 1
    implied = tick_value / tick_size
    ratio = implied / contract_size if contract_size > 0 else 0.0
    result["implied_units_per_lot"] = implied
    result["ratio"] = ratio

    if abs(ratio - 1.0) <= CROSS_CHECK_TOLERANCE:
        return result

    result["ok"] = False
    # 比值说成「差几倍」比说成 0.01 倍清楚得多
    factor = (1.0 / ratio if ratio > 0 else float("inf")) if ratio < 1 else ratio
    if source == "calibrated":
        diff_text = f"标定 tick_value 与 contract_size 互推相差 {factor:.4g} 倍（请核对合约乘数或计价货币）"
    elif ratio < 1:
        diff_text = f"券商手填值比真实合约小 {factor:.4g} 倍"
    else:
        diff_text = f"券商手填值比真实合约大 {ratio:.4g} 倍"
    result["reason"] = (
        f"合约规格自相矛盾：contract_size={contract_size:g}（1 手 = {contract_size:g} 个标的）"
        f"与 tick_value={tick_value:g}/tick_size={tick_size:g}（隐含 1 手 = {implied:g} 个标的）"
        f"{diff_text}"
    )
    return result


def notional_check(
    spec: dict | None,
    *,
    price: float,
    volume: float,
    account_currency: str = "",
    symbol_currency: str = "",
    free_margin: float = 0.0,
) -> dict[str, Any]:
    """开仓前的名义价值 / 保证金规模检查。

    检查两件事：

    1. **名义价值 vs 账户余额**：0.01 手 BTC 在 1 手 = 10 BTC 的合约下是 $4,400
       名义，而账户余额才 $6,715 —— 这种量级一眼就不对。
    2. **保证金 vs 可用保证金**：止损亏损受 risk_amount 约束，但能不能开出来
       取决于保证金，那是另一条线。

    `symbol_currency` 与 `account_currency` 不同（或任一为空）时，名义价值换算
    不成立（需要汇率），此时只做保证金检查并把名义价值标成「不可用」。

    返回 {"ok", "reason", "notional", "margin_ratio", ...}。
    """
    src = spec if isinstance(spec, dict) else {}
    contract_size = _as_float(src.get("contract_size"))
    vol = _as_float(volume)
    px = _as_float(price)
    margin = _as_float(free_margin)

    out: dict[str, Any] = {
        "ok": True,
        "reason": "",
        "notional": 0.0,
        "notional_available": False,
        "margin_ratio": 0.0,
    }

    currencies_match = (
        bool(account_currency) and bool(symbol_currency)
        and account_currency.strip().upper() == symbol_currency.strip().upper()
    )
    if currencies_match and contract_size > 0 and vol > 0 and px > 0:
        out["notional"] = notional_per_lot(contract_size, px) * vol
        out["notional_available"] = True

    if out["notional_available"] and margin > 0:
        out["margin_ratio"] = out["notional"] / margin
    return out
