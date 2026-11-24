"""模型接口（LLM API）的统一解析。

唯一真相：设置页「设为默认」写入 ``settings.default_model_interface``。
凡是「没有显式指定接口」的调用方（智能体运行、上下文统计、子智能体派生、
智能搜索、后台 call_llm……）都必须走本模块解析，而不是各自取
``model_interfaces`` 列表的第 0 个——否则用户在设置里改了默认接口，
老智能体仍在用旧接口（列表第 0 个恰恰是「最早建的接口」）。

解析优先级：
  1. 显式传入的 interface_id（该记录仍然存在）
  2. settings.default_model_interface（设置页「设为默认」）
  3. 列表里第一个配置了 default_model 的接口
  4. 列表第一个接口
  5. 完全没有接口 → {}

默认接口变更 / 默认接口被删除时，把原本指向它的智能体重置为「跟随默认」
（interface_id=None），这样它们不会再被钉在旧接口上。
"""
from __future__ import annotations

import logging

from core.store import load, get_by, upsert

_logger = logging.getLogger(__name__)

INTERFACES_DOMAIN = "model_interfaces"
SETTINGS_DOMAIN = "settings"
AGENTS_DOMAIN = "agents"


def coerce_id(value) -> int | None:
    """接口 id 归一化：JSON 里可能是 int / 数字字符串，其它一律视为无效。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s.isdigit():
            return int(s)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def all_interfaces() -> list[dict]:
    """全部接口记录（按 id 升序）。"""
    items = load(INTERFACES_DOMAIN) or []
    return [it for it in items if isinstance(it, dict)]


def default_interface_id() -> int | None:
    """设置页登记的默认接口 id。

    未设置、或该接口已被删除（记录不存在）→ None，由调用方继续走列表回退。
    """
    sid = coerce_id((load(SETTINGS_DOMAIN) or {}).get("default_model_interface"))
    if sid is None:
        return None
    for it in all_interfaces():
        if coerce_id(it.get("id")) == sid:
            return sid
    return None


def default_interface() -> dict:
    """当前默认接口记录（完全没配置接口时返回 {}）。"""
    sid = default_interface_id()
    if sid is not None:
        itf = get_by(INTERFACES_DOMAIN, sid)
        if isinstance(itf, dict) and itf:
            return itf

    items = all_interfaces()
    for it in items:
        if it.get("default_model"):
            return it
    return items[0] if items else {}


def resolve_interface(interface_id=None) -> dict:
    """按「显式指定 → 设置里的默认 → 列表回退」解析出实际要用的接口记录。"""
    iid = coerce_id(interface_id)
    if iid is not None:
        itf = get_by(INTERFACES_DOMAIN, iid)
        if isinstance(itf, dict) and itf:
            return itf
    return default_interface()


def resolve_model(interface: dict | None, agent_model: str | None = None) -> str:
    """接口下实际使用的模型名：智能体自定义 > 接口默认 > 兜底。"""
    return ((agent_model or "").strip()
            or (interface or {}).get("default_model")
            or "gpt-4o-mini")


# ==============================================================
# 默认接口切换 / 删除后的智能体数据整理
# ==============================================================
def reassign_agents(interface_ids, new_interface: dict | None = None) -> int:
    """把 interface_id 命中 interface_ids 的智能体重置为「跟随默认接口」。

    - interface_id → None（之后设置里再改默认，它们也会自动跟着走）
    - model：若新默认接口明确列了可用模型、而这个模型不在其中（或它只是旧接口的
      default_model），清空 → 回退新接口的默认模型；接口没填可用模型时无法判断，
      保守保留原模型。

    返回被改动的智能体数量。
    """
    targets = {coerce_id(x) for x in (interface_ids or [])}
    targets.discard(None)
    if not targets:
        return 0

    new_interface = new_interface or default_interface()
    new_models = [m for m in (new_interface.get("models") or []) if isinstance(m, str)]
    new_default = new_interface.get("default_model") or ""

    moved = 0
    for agent in load(AGENTS_DOMAIN) or []:
        if not isinstance(agent, dict):
            continue
        if coerce_id(agent.get("interface_id")) not in targets:
            continue
        agent["interface_id"] = None
        model = (agent.get("model") or "").strip()
        if model and (
            (new_models and model not in new_models and model != new_default)
            or (new_default and model == new_default)
        ):
            agent["model"] = ""
        upsert(AGENTS_DOMAIN, agent)
        moved += 1
        _logger.info("智能体「%s」(id=%s) 已重置为跟随默认接口",
                     agent.get("name") or "", agent.get("id"))
    return moved


def on_default_changed(old_id, new_id=None) -> int:
    """默认接口变更后的整理：指向旧默认的智能体改回「跟随默认」。"""
    old = coerce_id(old_id)
    new = coerce_id(new_id)
    if old is None or old == new:
        return 0
    # 新接口按 id 直接取（此刻 settings 可能已保存、也可能还没保存，两种顺序都成立）
    new_interface = resolve_interface(new) if new is not None else default_interface()
    return reassign_agents({old}, new_interface)
