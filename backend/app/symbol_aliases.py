"""跨券商品种别名组。

同一个交易标的在中控台里有一份“规范代码”，例如 BTCUSD；不同券商可能把它
叫成 BTCUST、BTCUSDT 或 BTCUSD.m。别名组把这类等价关系显式写出来，供：

- 中控台按品种匹配配置、持仓与任务；
- 节点按自己的券商品种清单解析实际代码；
- 后台展示“中控台代码 -> 券商代码”的绑定结果。

这里只做身份（哪些代码算同一标的）与配置存取，不负责节点上的解析与下单。
配置落在 system_setting，进程内缓存一份，配置变更时由 API 主动刷新。
"""
from __future__ import annotations

import copy
import json
import logging
import re
from typing import Any, Optional

from .db import SessionLocal
from .orm import SystemSetting

logger = logging.getLogger(__name__)

SETTING_KEY = "symbol_aliases"

_groups: list[dict] = []
_by_symbol: dict[str, str] = {}
_members: dict[str, tuple[str, ...]] = {}


def normalize_symbol(value: Any) -> str:
    """品种比较用的归一化：只保留大写字母数字（BTC/USD -> BTCUSD）。"""
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _validate(raw: Any) -> list[dict]:
    """校验并规范化别名组配置，返回干净的 groups 列表。

    一个代码只能属于一个组；规范代码本身也隐含在组内。重复的别名会被去重，
    但跨组重复（例如 BTCUSD 与 BTCUSDT 在两个组里各出现一次）直接报错，
    避免解析时出现无法判断的归属。
    """
    if raw is None:
        raw = []
    if isinstance(raw, dict) and "groups" in raw:
        raw = raw["groups"]
    if not isinstance(raw, list):
        raise ValueError("别名组配置必须是 groups 列表")

    groups: list[dict] = []
    canonical_seen: dict[str, int] = {}
    symbol_owner: dict[str, str] = {}
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"别名组第 {index + 1} 项不是对象")
        canonical = normalize_symbol(item.get("canonical"))
        if not canonical:
            raise ValueError(f"别名组第 {index + 1} 项缺少规范代码 canonical")
        if canonical in canonical_seen:
            raise ValueError(f"别名组规范代码 {canonical} 重复")
        canonical_seen[canonical] = index

        aliases_raw = item.get("aliases")
        if aliases_raw is None:
            aliases_raw = []
        if not isinstance(aliases_raw, list):
            raise ValueError(f"别名组 {canonical} 的 aliases 必须是数组")
        members: list[str] = [canonical]
        for alias in aliases_raw:
            normalized = normalize_symbol(alias)
            if not normalized or normalized in members:
                continue
            members.append(normalized)

        for member in members:
            owner = symbol_owner.get(member)
            if owner is not None:
                raise ValueError(
                    f"品种 {member} 同时出现在别名组 {owner} 和 {canonical} 中"
                )
            symbol_owner[member] = canonical
        groups.append({
            "canonical": canonical,
            "aliases": [m for m in members if m != canonical],
        })
    return groups


def configure(raw: Any) -> dict:
    """把校验后的别名组装载到进程内缓存，并返回可直接下发的配置。"""
    global _groups, _by_symbol, _members
    groups = _validate(raw)
    by_symbol: dict[str, str] = {}
    members: dict[str, tuple[str, ...]] = {}
    for group in groups:
        canonical = group["canonical"]
        all_members = tuple([canonical, *group["aliases"]])
        members[canonical] = all_members
        for symbol in all_members:
            by_symbol[symbol] = canonical
    _groups = groups
    _by_symbol = by_symbol
    _members = members
    return export()


def export() -> dict:
    """返回配置副本（避免调用方改到进程内缓存）。"""
    return {"groups": copy.deepcopy(_groups)}


def configured() -> bool:
    return bool(_groups)


def canonical_symbol(symbol: Any) -> str:
    """把任意别名归一到组内规范代码；不在任何组内时返回归一化后的原代码。"""
    normalized = normalize_symbol(symbol)
    return _by_symbol.get(normalized, normalized)


def members_for(symbol: Any) -> tuple[str, ...]:
    """返回该代码所在别名组的全部成员（含规范代码）；不在组内返回自身。"""
    normalized = normalize_symbol(symbol)
    canonical = _by_symbol.get(normalized)
    if canonical is None:
        return (normalized,) if normalized else ()
    return _members.get(canonical, (normalized,))


def group_for(symbol: Any) -> Optional[dict]:
    """返回该代码所属的别名组，不在任何组内时返回 None。"""
    canonical = _by_symbol.get(normalize_symbol(symbol))
    if canonical is None:
        return None
    for group in _groups:
        if group["canonical"] == canonical:
            return copy.deepcopy(group)
    return None


def same_symbol(a: Any, b: Any) -> bool:
    """两个代码是否同一标的：归一化后相等，或属于同一个别名组。"""
    na, nb = normalize_symbol(a), normalize_symbol(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ca, cb = _by_symbol.get(na), _by_symbol.get(nb)
    return bool(ca and cb and ca == cb)


async def load() -> dict:
    """启动时从 system_setting 装载别名组；缺失或损坏时按“未配置”处理。"""
    try:
        async with SessionLocal() as session:
            row = await session.get(SystemSetting, SETTING_KEY)
        if row and row.value:
            configure(json.loads(row.value))
        else:
            configure([])
    except Exception as exc:  # noqa: BLE001
        logger.warning("加载品种别名组失败，按未配置处理: %s", exc)
        configure([])
    return export()


async def save(raw: Any) -> dict:
    """校验并持久化别名组，成功后刷新进程内缓存并返回配置。"""
    groups = _validate(raw)
    payload = {"groups": groups}
    async with SessionLocal() as session:
        row = await session.get(SystemSetting, SETTING_KEY)
        if row is None:
            row = SystemSetting(
                key=SETTING_KEY,
                value=json.dumps(payload, ensure_ascii=False),
            )
            session.add(row)
        else:
            row.value = json.dumps(payload, ensure_ascii=False)
        await session.commit()
    return configure(payload)
