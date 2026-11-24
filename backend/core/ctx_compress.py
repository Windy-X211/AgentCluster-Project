"""历史上下文压缩 + token 估算。

机制：
- token 估算为本地规则（中日韩字符 ≈ 1 token/字符，ASCII ≈ 1 token/4 字符），零请求开销
- 压缩线 = 模型上下文窗口（接口配置 model_windows，缺省用全局默认）× 全局阈值百分比
- 压缩是**智能体级**的：conv.messages（集群共享历史）永不改写，每个智能体在
  conv.agent_compactions[agent_id] 维护自己的压缩状态 {summary_msg, split}，
  有效视图 = [自己的摘要] + messages[split:]。达到各自压缩线（按该智能体的
  接口/模型窗口计算）才压缩：用 LLM 把自己视图中较早历史总结成一条带
  compressed_summary 标记的 system 摘要，最近 N 条完整对话原样保留；
  摘要生成失败则放弃压缩（保持原视图，宁超不长错）。
"""
import json
import logging
import re
from datetime import datetime

from core.store import load, upsert, get_by
from core.model_interfaces import resolve_interface, resolve_model
from core.llm import chat_with_failover

_logger = logging.getLogger("ctx_compress")

_RENDERABLE_ROLES = ("system", "user", "assistant", "tool")

# 摘要请求的 transcript 字符预算 = 窗口 × 0.5（另一半留给输出与格式开销）
_TRANSCRIPT_BUDGET_RATIO = 0.5

_SUMMARY_SYS = (
    "你是对话历史压缩器。把用户提供的对话历史压缩成一份结构化摘要，"
    "作为后续对话的背景记忆使用。要求：\n"
    "1. 保留：用户的核心诉求与约束、关键事实与数据、已完成的任务与结论、"
    "涉及的重要文件路径与参数、未完成事项与待办；\n"
    "2. 忽略：寒暄、重复内容、失败尝试的过程细节（只保留失败原因的结论）；\n"
    "3. 用简洁的中文条目式输出，总长不超过 800 字；不要输出与摘要无关的内容。"
)


# ==============================================================
# token 估算
# ==============================================================
# 视觉内容（图片 data URL）的固定开销折算。
# 图片内联成 base64 后字符数可达几十万~几 MB，但真正的上下文开销由分辨率与
# detail 决定（detail=low 约 85~400 token，high 再多一倍多），与 base64 字符数
# 无关。若按 ASCII 4 字符/token 全量计算，一张 300KB 截图会被估成约 10 万 token，
# 直接把压缩线撑爆 → 压缩被提前误触发。
_IMAGE_TOKENS_LOW = 400
_IMAGE_TOKENS_HIGH = 1200
_DATA_URL_RE = re.compile(r"data:[^,\s]{0,80};base64,[A-Za-z0-9+/=\-]+")


def estimate_tokens(text) -> int:
    """本地估算 token：CJK/全角 ≈ 1 token/字符，ASCII ≈ 1 token/4 字符。

    内联 base64 data URL（截图 / 生图结果）不算文本 token，按视觉固定开销计，
    避免几十万字符的 base64 把估算值放大几十倍。
    """
    if not text:
        return 0
    if not isinstance(text, str):
        try:
            text = json.dumps(text, ensure_ascii=False)
        except Exception:
            text = str(text)
    images = 0
    if "base64," in text:
        images = len(_DATA_URL_RE.findall(text))
        if images:
            text = _DATA_URL_RE.sub("[image]", text)
    n = len(text)
    ascii_n = len(text.encode("ascii", "ignore"))
    return (n - ascii_n) + (ascii_n + 3) // 4 + images * _IMAGE_TOKENS_LOW


def _estimate_content_part(part) -> int:
    """多模态 content 里单个 part 的 token 估算（图片只记视觉固定开销）。"""
    if isinstance(part, dict):
        ptype = part.get("type")
        if ptype in ("image_url", "image", "input_image"):
            url = part.get("image_url")
            detail = url.get("detail") if isinstance(url, dict) else part.get("detail")
            return _IMAGE_TOKENS_HIGH if str(detail or "") == "high" else _IMAGE_TOKENS_LOW
        if ptype in ("data_url", "file"):
            return _IMAGE_TOKENS_LOW
        if ptype == "text":
            return estimate_tokens(part.get("text"))
        return estimate_tokens(part.get("url") or part)
    return estimate_tokens(part)


def estimate_message_tokens(m: dict) -> int:
    """单条落库消息的估算 token（content + tool_calls + tool_call_id 开销）。

    content 为多模态数组（图片 followup）时逐 part 估算：图片按分辨率档位折算，
    绝不把 base64 字符串当文本算。
    """
    if not isinstance(m, dict):
        return 0
    content = m.get("content")
    if isinstance(content, list):
        tokens = sum(_estimate_content_part(p) for p in content)
    else:
        tokens = estimate_tokens(content)
    tc = m.get("tool_calls")
    if tc:
        try:
            tokens += estimate_tokens(json.dumps(tc, ensure_ascii=False))
        except Exception:
            pass
    if m.get("tool_call_id"):
        tokens += 8
    return tokens + 4  # role 等固定开销


# ==============================================================
# 窗口 / 压缩线解析
# ==============================================================
def _parse_window_value(v) -> int | None:
    """窗口值容错解析：int/float 直取；字符串支持 128k / 1m / 2b 后缀。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v) if v > 0 else None
    if isinstance(v, str):
        s = v.strip().lower()
        mult = 1
        if s.endswith("k"):
            mult, s = 1_000, s[:-1]
        elif s.endswith("m"):
            mult, s = 1_000_000, s[:-1]
        elif s.endswith("b"):
            mult, s = 1_000_000_000, s[:-1]
        try:
            n = float(s)
            n = int(n * mult)
            return n if n > 0 else None
        except ValueError:
            return None
    return None


def model_window(interface: dict | None, model: str, settings: dict | None = None) -> int:
    """模型上下文窗口：接口 model_windows[model] → 全局默认。"""
    st = settings if settings is not None else (load("settings") or {})
    default = _parse_window_value(st.get("context_window_default")) or 128_000
    mw = (interface or {}).get("model_windows") or {}
    v = mw.get(model) if isinstance(mw, dict) else None
    return _parse_window_value(v) or default


def compress_settings(settings: dict | None = None) -> dict:
    st = settings if settings is not None else (load("settings") or {})
    try:
        threshold = float(st.get("context_compress_threshold") or 0.8)
    except (TypeError, ValueError):
        threshold = 0.8
    threshold = min(max(threshold, 0.1), 0.98)
    try:
        keep = int(st.get("context_keep_recent") or 20)
    except (TypeError, ValueError):
        keep = 20
    return {
        "enabled": st.get("context_compress_enabled", True) is not False,
        "threshold": threshold,
        "keep_recent": max(1, keep),
    }


# ==============================================================
# 智能体历史视图
# ==============================================================
def _compaction_entries(conv: dict | None, agent_id) -> list:
    """该智能体的压缩卡片列表（兼容旧版单个 dict 存储）。

    新版：agent_compactions[agent_id] = [ {summary_msg, split, ts}, ... ]（按时间升序，
    每次压缩追加一张新卡片；旧卡片保留，仅最新卡片参与 LLM 上下文）。
    旧版：单卡 dict {summary_msg, split, ts} → 包成单元素列表。
    """
    if not conv:
        return []
    state = (conv.get("agent_compactions") or {}).get(str(agent_id))
    if not state:
        return []
    if isinstance(state, list):
        return state
    return [state]


def _same_agent_id(v, agent_id) -> bool:
    """宽松比较消息归属字段与智能体 id（兼容 int / str 混存）。"""
    try:
        return v is not None and int(v) == int(agent_id)
    except (TypeError, ValueError):
        return False


def _agent_participated(conv: dict | None, agent_id) -> bool:
    """该智能体是否在本会话留下过发言 / 被点名 / A2A 往来记录。

    用于识别“旁观”智能体：下拉切到一个没参与过本会话的智能体时，它不应继承集群共享历史。
    """
    if not conv or agent_id is None:
        return False
    for m in conv.get("messages") or []:
        if not isinstance(m, dict):
            continue
        if _same_agent_id(m.get("agent_id"), agent_id):
            return True
        if _same_agent_id(m.get("to_agent_id"), agent_id):
            return True
        env = m.get("envelope")
        if isinstance(env, dict):
            for side in ("from", "to"):
                s = env.get(side)
                if isinstance(s, dict) and _same_agent_id(s.get("agent_id"), agent_id):
                    return True
    return False


def agent_view(conv: dict | None, agent_id, canvas: dict | None = None) -> list:
    """某智能体的有效历史视图：[最新压缩摘要] + 共享历史未压缩部分（旧卡片已折叠进最新摘要）。

    压缩是智能体级的：conv.messages（集群共享历史）永不改写，每个智能体在
    conv.agent_compactions[agent_id] 维护压缩卡片列表；仅最新一张卡片的
    split（该次压缩覆盖的共享历史终点下标）参与视图裁剪。

    canvas 传入会话所绑的原始画布时：绑了画布但不是画布成员、且本会话从未发言的旁观
    智能体，不继承集群共享历史——它的上下文只有自身 system prompt（长度指示器与运行时
    历史同一口径）。纯独立对话（无画布）不做此裁剪。
    """
    if not conv:
        return []
    msgs = conv.get("messages") or []
    entries = _compaction_entries(conv, agent_id)
    latest = entries[-1] if entries else None
    if conv.get("canvas_id") and canvas is not None:
        from core.agent_runtime import canvas_has_agent
        if not canvas_has_agent(canvas, agent_id) and not _agent_participated(conv, agent_id):
            return []
    if not latest:
        return list(msgs)
    try:
        split = int(latest.get("split", 0) or 0)
    except (TypeError, ValueError):
        split = 0
    split = max(0, min(split, len(msgs)))
    sm = latest.get("summary_msg")
    return ([sm] if sm else []) + list(msgs[split:])


# ==============================================================
# 上下文统计（对话区指示器数据源）
# ==============================================================
def assemble_context(conv: dict, agent: dict, canvas: dict | None):
    """与 runtime _agent_reply_inner 一致的上下文组装（不含本轮用户输入），用于 token 估算。

    关键：历史消息必须先走 _build_history_entries 过滤掉孤立 tool 结果、
    截断超长 content，再估算 token——否则指示器会系统性高估，压缩线提前触发。
    """
    from core.agent_runtime import (_system_prompt, _agent_tools, _build_cluster_context,
                                     _build_history_entries, canvas_has_agent, canvas_scope)

    interface = resolve_interface(agent.get("interface_id"))
    model = resolve_model(interface, agent.get("model"))
    mode = "linked" if (conv or {}).get("canvas_id") else "independent"
    _orig_canvas = canvas
    # 与 runtime 同规则：该智能体不在会话所绑画布的节点中 → 按独立对话估算，
    # 不计入该画布的集群上下文 / 规章制度（否则指示器会高估、压缩线提前触发）
    if mode == "linked" and canvas and not canvas_has_agent(canvas, agent.get("id")):
        canvas = canvas_scope(canvas, agent.get("id"))
        mode = "independent"
    tools = _agent_tools(agent)
    cluster_context = ""
    speaker_names: dict[int, str] = {}
    if mode == "linked" and canvas:
        cluster_context, speaker_names = _build_cluster_context(canvas, agent)
    system_prompt = _system_prompt(agent, tools, cluster_context,
                                   canvas.get("id") if canvas else None, canvas)
    tokens = estimate_tokens(system_prompt)
    # 走与 runtime 完全相同的历史处理链：孤立 tool 结果过滤 + 超长截断 + 发言者标注
    for entry in _build_history_entries(agent_view(conv, agent.get("id"), _orig_canvas),
                                        mode, speaker_names, agent.get("id")):
        tokens += estimate_message_tokens(entry)
    return {"interface": interface, "model": model, "system_prompt": system_prompt, "tokens": tokens}


def context_stats(conv: dict, agent: dict, canvas: dict | None) -> dict:
    """GET /conversations/{cid}/context 的载荷：估算 token + 压缩线进度。"""
    asb = assemble_context(conv, agent, canvas)
    cs = compress_settings()
    window = model_window(asb["interface"], asb["model"])
    limit = int(window * cs["threshold"])
    tokens = asb["tokens"]
    entries = _compaction_entries(conv, agent.get("id"))
    latest = entries[-1] if entries else None
    sm = latest.get("summary_msg") if latest else None
    return {
        "tokens": tokens,
        "window": window,
        "threshold": cs["threshold"],
        "limit": limit,
        "progress": round(tokens / limit, 4) if limit > 0 else 0,
        "enabled": cs["enabled"],
        "keep_recent": cs["keep_recent"],
        "model": asb["model"],
        # 该智能体自身的压缩状态（最新卡片；无则为 None）
        "compacted": ({"count": sm.get("compressed_count"), "ts": latest.get("ts")} if sm else None),
    }


# ==============================================================
# 压缩执行
# ==============================================================
def _renderable(m) -> bool:
    return isinstance(m, dict) and m.get("role") in _RENDERABLE_ROLES


async def maybe_compress(conv: dict, agent: dict, interface: dict, model: str, system_prompt: str,
                         force: bool = False, observed_total: int | None = None) -> dict | None:
    """组装 LLM 上下文前调用：达到压缩线则压缩该智能体的历史视图并落库，返回压缩信息。

    force=True（手动点击指示器）跳过压缩线判定，只要存在可压缩区间就压缩。
    observed_total：调用方（运行时轮次开局）已经按「本轮真正发给 LLM 的上下文」
    精确估算出的 token（含仅内存、尚未落库的瞬态消息）。传入时用它做压缩线判定
    —— 既不必用 force 短路复核，也不会因为「落库视图比本地 messages 小」而误判。
    压缩语义（智能体级）：conv.messages（集群共享历史）不改写，压缩状态写入
    conv.agent_compactions[agent_id] = {summary_msg, split}：
    - 该智能体视图中被压缩的旧消息（含旧摘要）→ 一条新摘要消息（role=system +
      compressed_summary 标记），只对该智能体生效
    - 最近 keep_recent 条完整对话原样保留（保留段起点对齐到 user 消息边界，
      保证 assistant.tool_calls 与 tool 结果的配对不被拦腰截断）
    - 摘要生成失败 → 返回 None，本轮不压缩（保持原视图）
    """
    try:
        cs = compress_settings()
        if not cs["enabled"]:
            return None
        window = model_window(interface, model)
        limit = int(window * cs["threshold"])
        if limit <= 0:
            return None
        msgs = conv.get("messages") or []
        agent_id = agent.get("id")
        # 本会话从未发言的旁观智能体：没有自己的历史可压缩，直接跳过
        # （否则会把集群共享历史误压成它的摘要卡片）。
        if not _agent_participated(conv, agent_id):
            return None
        states = conv.setdefault("agent_compactions", {})
        # 卡片列表（兼容旧版单卡 dict）：每次压缩「上一张最新卡片的摘要 + 其 split 之后的新上下文」
        # 一起压缩成新摘要，并追加为新卡片；旧卡片保留（前端仍可见），仅最新卡片进入 LLM 视图
        entries = _compaction_entries(conv, agent_id)
        latest = entries[-1] if entries else None
        old_split = min(int(latest.get("split", 0) or 0), len(msgs)) if latest else 0
        old_summary = latest.get("summary_msg") if latest else None
        offset = 1 if old_summary else 0
        view = ([old_summary] if old_summary else []) + list(msgs[old_split:])
        if not view:
            return None
        # 压缩线判定的 token 估算：走与 runtime 完全相同的历史处理链
        # （_build_history_entries 会过滤孤立 tool 结果、截断超长 content）
        from core.agent_runtime import _build_history_entries, _build_cluster_context, canvas_has_agent, canvas_scope
        _canvas = get_by("canvases", conv.get("canvas_id")) if conv.get("canvas_id") else None
        _mode = "linked" if _canvas else "independent"
        if _mode == "linked" and _canvas and not canvas_has_agent(_canvas, agent_id):
            _canvas = canvas_scope(_canvas, agent_id)
            _mode = "independent"
        _speaker_names: dict[int, str] = {}
        if _mode == "linked" and _canvas:
            _, _speaker_names = _build_cluster_context(_canvas, agent)
        filtered_view_entries = _build_history_entries(view, _mode, _speaker_names, agent_id)
        computed_total = estimate_tokens(system_prompt) + sum(estimate_message_tokens(m) for m in filtered_view_entries)
        # 压缩线判定口径：优先用调用方给的「本轮真实上下文」估算（含瞬态消息），
        # 否则用过滤后落库视图重算。两种口径的估算函数完全一致，图片均按视觉开销折算。
        if observed_total is not None and int(observed_total) > 0:
            total = int(observed_total)
        else:
            total = computed_total
        if total <= limit and not force:
            return None

        keep = cs["keep_recent"]
        rend = [i for i, m in enumerate(view) if _renderable(m)]
        # 消息条数不足保留量（历史短但单条超长的小窗口场景）→ 收缩保留量，保证仍有可压缩区间
        if len(rend) <= keep:
            keep = max(4, len(rend) // 2)
        if len(rend) <= keep:
            return None  # 历史太短，没有可压缩的区间
        split = rend[-keep]
        # 保留段起点向前对齐到 user/assistant 边界：避免保留段以 tool 开头（工具结果失去配对）。
        # 单条 user 之后跟大量 assistant/tool 回合时，若只对齐到 user 会一路回退到 offset，
        # 误判「无可压缩区间」；assistant 边界同样能保证 tool_calls 与 tool 结果不被拦腰截断。
        j = split
        while j > offset and view[j].get("role") not in ("user", "assistant"):
            j -= 1
        if j > offset and view[j].get("role") in ("user", "assistant"):
            split = j
        if split <= offset:
            return None  # 除旧摘要外已无可压缩的历史

        dropped = view[:split]
        summary = await _generate_summary(interface, model, dropped, window)
        if not summary:
            return None

        summary_msg = {
            "role": "system",
            "content": "[历史上下文摘要（较早的对话已压缩，供背景参考）]\n" + summary,
            "compressed_summary": True,
            "compressed_count": len(dropped),
            "ts": datetime.utcnow().isoformat(),
        }
        # view 下标 p（p>=offset）对应共享历史下标 old_split + (p - offset)
        entry = {
            "summary_msg": summary_msg,
            "split": old_split + split - offset,
            "ts": datetime.utcnow().isoformat(),
        }
        # 追加为新卡片（旧卡片保留）；旧版单卡 dict 在此升级为列表
        # 同区间重复压缩（重入 / 重复调用）→ 不重复追加，沿用最后一张卡片
        if entries and int(entries[-1].get("split", -1)) == entry["split"]:
            entry = entries[-1]
            _logger.info("conv=%s agent=%s 同区间压缩重复触发，跳过追加（split=%s）",
                         conv.get("id"), agent_id, entry["split"])
        else:
            entries.append(entry)
        states[str(agent_id)] = entries
        upsert("conversations", conv)
        _logger.info("conv=%s agent=%s 智能体上下文压缩：%d 条历史 → 摘要（压缩前估算 %d token，窗口 %d，压缩线 %d，累计 %d 张卡片）",
                     conv.get("id"), agent_id, len(dropped), total, window, limit, len(entries))
        return {"dropped": len(dropped), "tokens_before": total, "window": window,
                "limit": limit, "agent_id": agent_id, "entry": entry, "entries": entries,
                "split": entry["split"], "summary_msg": entry["summary_msg"]}
    except Exception as e:  # 压缩任何异常都不阻断本轮对话
        _logger.warning("上下文压缩失败（忽略，继续用原历史）：%s", e)
        return None


async def _generate_summary(interface: dict, model: str, dropped: list, window: int) -> str | None:
    """用 LLM 把被压缩历史总结成摘要；失败返回 None。"""
    budget_chars = max(4000, int(window * _TRANSCRIPT_BUDGET_RATIO))
    lines = []
    for m in dropped:
        if not _renderable(m):
            continue  # a2a 信封等不进摘要
        content = m.get("content")
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False) if content else ""
        if m.get("compressed_summary"):
            lines.append("[此前历史摘要] " + content)
            continue
        role = m.get("role")
        if role == "assistant":
            who = f"（智能体#{m.get('agent_id')}）" if m.get("agent_id") else ""
            extra = " [本轮调用过工具]" if m.get("tool_calls") else ""
            lines.append(f"[assistant{who}]{extra} " + content[:2000])
        elif role == "tool":
            lines.append("[工具结果] " + content[:800])
        else:
            lines.append(f"[{role}] " + content[:2000])
    transcript = "\n".join(lines)
    if not transcript.strip():
        return None
    # 超预算：保头 25%（旧摘要在最前，避免丢失已压缩记忆）+ 尾 75%（较新的上下文更相关）
    if len(transcript) > budget_chars:
        head = transcript[: int(budget_chars * 0.25)]
        tail = transcript[-int(budget_chars * 0.75):]
        transcript = head + "\n…（中间历史过长，已略）…\n" + tail

    req_msgs = [
        {"role": "system", "content": _SUMMARY_SYS},
        {"role": "user", "content": transcript},
    ]
    try:
        async for kind, data in chat_with_failover(interface, model, req_msgs, stream=False, tool_choice="none"):
            if kind == "message":
                c = (data or {}).get("content")
                if isinstance(c, str) and c.strip():
                    return c.strip()
            elif kind == "error":
                _logger.warning("上下文摘要生成失败：%s", data)
                return None
    except Exception as e:
        _logger.warning("上下文摘要生成异常：%s", e)
        return None
    return None