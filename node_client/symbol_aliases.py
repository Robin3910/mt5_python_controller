"""节点侧品种别名组。

中控台下发的别名组形如::

    {"groups": [{"canonical": "BTCUSD", "aliases": ["BTCUST"]}]}

节点据此在自己的券商代码里选出实际可用的代码。别名匹配不依赖中控台、
不读数据库；配置由 WebSocket 下发，解析结果通过账户快照回报。
"""
from __future__ import annotations

import copy
import re
from typing import Any, Optional


def normalize_symbol(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _validate(raw: Any) -> list[dict]:
    if raw is None:
        raw = []
    if isinstance(raw, dict) and "groups" in raw:
        raw = raw["groups"]
    if not isinstance(raw, list):
        raise ValueError("别名组配置必须是 groups 列表")
    groups: list[dict] = []
    owner: dict[str, str] = {}
    canonical_seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"别名组第 {index + 1} 项不是对象")
        canonical = normalize_symbol(item.get("canonical"))
        if not canonical:
            raise ValueError(f"别名组第 {index + 1} 项缺少 canonical")
        if canonical in canonical_seen:
            raise ValueError(f"别名组 {canonical} 重复")
        canonical_seen.add(canonical)
        aliases_raw = item.get("aliases") or []
        if not isinstance(aliases_raw, list):
            raise ValueError(f"别名组 {canonical} 的 aliases 必须是数组")
        aliases: list[str] = []
        members = [canonical]
        for alias in aliases_raw:
            normalized = normalize_symbol(alias)
            if not normalized or normalized in members:
                continue
            members.append(normalized)
            aliases.append(normalized)
        for member in members:
            previous = owner.get(member)
            if previous is not None and previous != canonical:
                raise ValueError(f"{member} 同时属于 {previous} 与 {canonical}")
            owner[member] = canonical
        groups.append({"canonical": canonical, "aliases": aliases})
    return groups


class SymbolAliases:
    """进程内的别名索引；可由 WebSocket 消息反复整体覆盖。"""

    def __init__(self, groups: Any = None) -> None:
        self._groups: list[dict] = []
        self._by_symbol: dict[str, str] = {}
        self._members: dict[str, tuple[str, ...]] = {}
        self.configure(groups or [])

    def configure(self, raw: Any) -> None:
        groups = _validate(raw)
        by_symbol: dict[str, str] = {}
        members: dict[str, tuple[str, ...]] = {}
        for group in groups:
            canonical = group["canonical"]
            all_members = tuple([canonical, *group["aliases"]])
            members[canonical] = all_members
            for symbol in all_members:
                by_symbol[symbol] = canonical
        self._groups = groups
        self._by_symbol = by_symbol
        self._members = members

    def export(self) -> dict:
        return {"groups": copy.deepcopy(self._groups)}

    def configured(self) -> bool:
        return bool(self._groups)

    def canonical(self, symbol: Any) -> str:
        normalized = normalize_symbol(symbol)
        return self._by_symbol.get(normalized, normalized)

    def group_for(self, symbol: Any) -> Optional[dict]:
        canonical = self._by_symbol.get(normalize_symbol(symbol))
        if canonical is None:
            return None
        for group in self._groups:
            if group["canonical"] == canonical:
                return copy.deepcopy(group)
        return None

    def members_for(self, symbol: Any) -> tuple[str, ...]:
        normalized = normalize_symbol(symbol)
        canonical = self._by_symbol.get(normalized)
        if canonical is None:
            return (normalized,) if normalized else ()
        return self._members.get(canonical, (normalized,))

    def same_symbol(self, a: Any, b: Any) -> bool:
        na, nb = normalize_symbol(a), normalize_symbol(b)
        if not na or not nb:
            return False
        if na == nb:
            return True
        ca, cb = self._by_symbol.get(na), self._by_symbol.get(nb)
        return bool(ca and cb and ca == cb)
