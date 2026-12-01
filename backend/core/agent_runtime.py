"""智能体运行时 - 完整 tool call 链路 + 独立/关联对话模式
流式输出用简易协议（SSE 风格的前缀行）：
  T:<text>                普通文本
  TS:<name>               tool_call 开始（名称首次确定，参数仍在流式中）→ 前端可流式显示"正在调用: xxx"
  C:<id>|<name>|<args>    tool_call 完整（id、名称、JSON参数）→ 参数收齐，结束流式状态
  R:<id>|<content>        tool_result（工具执行结果，截断后不含图片二进制）
  I:<id>|<refs_json>      图片引用（可选，紧接 R: 行；refs_json = [{type, src}, ...]）
                          type="data_url" src=data:image/...（完整 base64）
                          type="file"   src=本地图片绝对路径
  F:<final_text>          最终完整文本（方便前端完整展示）
  RESET                   清空本轮已流出的正文/思考（快通道检测到 <continue> 切换慢通道时）
  SPEAK:<agent_id>        切换发言者（画布气泡 / 流动连线跟随）
  A2A:<envelope json>     A2A 消息信封（前端插入信封卡片，新开流式消息）
  DONE                    结束

  行级发言方（并行并发归属）：T:/RN:/TS:/TD:/C:/R:/F:/E: 可带可选首段
  `<agent_id>|`，即 `<PREFIX>:<agent_id>|<payload>`；前端优先按行内 agent_id
  归属气泡，缺失时回落最近一条 SPEAK: 的发言者。旧格式（无首段整数）完全兼容。

  ⚠️ 行协议用 \n 做分隔符，因此 T:/RN: 等载荷文本中的 \n 必须在 yield 前用
     _esc 转义为 \\n，前端收到后用 _unesc 还原。
"""
import json, asyncio, os, time, re, logging, threading
from datetime import datetime
from pypinyin import lazy_pinyin
from typing import Any
from core.store import load, save, upsert, upsert_async, get_by, next_id
from core.model_interfaces import resolve_interface
import core.store as store  # 运行时访问 store.ROOT（可变，set_root() 会修改）
from core import run_registry  # 运行期共享会话对象（并发按智能体运行的落库一致性）
from core.llm import chat_with_failover as chat, ModelDegenerateError, ModelRepetitionError, _encode_tool_name
from core.commands import run_command, filter_tools, COMMAND_META, WORKDIR_CTX
from core.smart_search import SMART_SEARCH_CTX
from core.subagent import SUBAGENT_CTX
from core.a2a import (
    TURN_CTX, collect_relay_targets, collect_call_targets,
    build_handoff_envelope, build_call_envelope,
    render_envelope, mark_envelope_done, CALL_TOOL, A2A_HANDOFF_ENABLED,
    _resolve_target, _can_send_to, _agents_connected,
)
from plugins import PLUGIN_REGISTRY, run_plugin, set_stop_event, reset_stop_event
from core.workflows import (
    workflow_tools_for, workflow_preamble, stage_gate,
    run_workflow_tool, load_workflow, save_workflow, goal_assess,
)

logger = logging.getLogger("agent_runtime")

# 工具调用的「发起时刻」登记表：tc_id → monotonic 秒。
# 广播 C:（工具调用参数流完、前端已显示"正在调用"）那一刻写入；真正执行该工具时取出并
# 注入 TOOL_CALL_TS_CTX，让 cmd.bg_wait(seconds=N) 的 N 秒从「命令发起」起算，
# 从而扣除「参数流完 → 真正开始执行」之间模型收尾/调度排队那段看不见的耗时。
_TC_CALL_MONO: dict[str, float] = {}
_TC_CALL_MONO_MAX = 200


def _mark_tool_call(tc_id: str) -> None:
    """记录工具调用的发起时刻（C: 广播时调用），并按容量淘汰旧记录。"""
    if not tc_id:
        return
    _TC_CALL_MONO[tc_id] = time.monotonic()
    if len(_TC_CALL_MONO) > _TC_CALL_MONO_MAX:
        for _k in list(_TC_CALL_MONO)[: len(_TC_CALL_MONO) - _TC_CALL_MONO_MAX]:
            _TC_CALL_MONO.pop(_k, None)


def _esc(s: str) -> str:
    """转义行协议载荷中的换行符，避免 payload 内的 \\n 破坏行分隔。
    同时转义 \\ 为 \\\\，还原时可唯一反解。"""
    return s.replace('\\', '\\\\').replace('\n', '\\n').replace('\r', '\\r')


# 携带行级发言方的输出行前缀；SPEAK:/A2A:/DONE:/STOP:/RESET:/CX:/SUB:/I:/P:/心跳等
# 信封/控制/绑定类行不打标（发言方由信封字段或既有规则解析）。
_TAGGED_PREFIXES = ("RN:", "TS:", "TD:", "N:", "T:", "C:", "R:", "F:", "E:")


def _tag_stream_line(line: str, agent_id) -> str:
    """给输出行附加行级发言方：`<PREFIX>:<agent_id>|<payload>`。

    - 仅处理 _TAGGED_PREFIXES 列出的正文/思考/工具调用/结果/收尾/错误行；
      其余协议行原样透传。
    - 已带行级 id（新版本子级接力透传上来的行）不重复打标。
    - agent_id 为空、或首段不是整数时原样返回（兼容旧协议：前端回落当前发言者）。
    """
    if agent_id is None or not line:
        return line
    for p in _TAGGED_PREFIXES:
        if line.startswith(p):
            body = line[len(p):]
            sep = body.find("|")
            head = body[:sep] if sep >= 0 else body
            if re.fullmatch(r"-?\d+", head or ""):
                return line  # 已带行级标签，避免重复注入
            return f"{p}{agent_id}|{body}"
    return line


class _TDEmitter:
    """TD: 参数流式广播的节流 + 首尾窗口截断。

    大参数（如 file.write 写大文件，content 数十~数百 KB）时，上游每个 chunk
    都携带全量 accumulated——若逐条全量广播是 O(n²)：_esc 整串转义 × 上万次
    delta 同步占用事件循环（/api/health 超时 → 托盘误报后端 FAIL）、事件缓冲
    deque 滞留 GB 级行、前端每次全量替换重渲染。策略：两次广播至少间隔
    INTERVAL 秒；超过 HEAD_CHARS + TAIL_CHARS 时只广播「首窗 + 尾窗」。
    首窗必须保留：文件类工具的 path 通常紧跟 `{"` 出现在参数最前面，只发尾部
    会让前端始终解析不到文件名（要等 C: 行才显示）——首窗保证路径一出现就能
    在工具行里显示出来。工具执行不受影响：C: 行仍带完整参数。"""

    INTERVAL = 0.15   # 广播最小间隔（秒）≈ 6.7fps，流式预览足够流畅
    HEAD_CHARS = 400  # 首窗：覆盖 path/file/file_path/root 等开头的关键字段
    TAIL_CHARS = 1600 # 尾窗：保留"最新接收内容"的实时预览

    def __init__(self):
        self._last_t = 0.0

    def reset(self):
        """新工具调用开始（TS:）时重置，避免上一个调用的尾巴吃掉下一个开头的显示。"""
        self._last_t = 0.0

    def build(self, accumulated: str) -> str | None:
        """返回待 yield 的 TD: 行；节流窗口内返回 None（丢弃该次广播）。"""
        if not accumulated:
            return None
        now = time.monotonic()
        if now - self._last_t < self.INTERVAL:
            return None
        self._last_t = now
        if len(accumulated) > self.HEAD_CHARS + self.TAIL_CHARS:
            omitted = len(accumulated) - self.HEAD_CHARS - self.TAIL_CHARS
            body = (accumulated[:self.HEAD_CHARS]
                    + (f"\n...[参数已接收 {len(accumulated)} 字符，省略中间 "
                       f"{omitted} 字符，仅预览首尾]...\n")
                    + accumulated[-self.TAIL_CHARS:])
        else:
            body = accumulated
        return f"TD:{_esc(body)}\n"


# ===== <continue> 续跑标记：快通道动态注入到本轮用户消息（不进 system prompt） =====
# 机制：快通道把续跑提示**附加在发给模型的当前用户消息末尾**（仅存在于本次请求的
# 内存 messages 中，不落库、不进历史）；后端流式检测到 <continue> → 自动切换慢通道，
# 切换时把该提示从用户消息中动态剔除。标记与提示块本身任何情况下都不允许出现在
# 对话界面 / 落库内容 / LLM 上下文。
CONTINUE_TAG = "<continue>"
_CONTINUE_HINT = (
    "\n\n[系统追加 · 非用户输入 · 任务续跑标记] "
    "若任务尚未结束（仍有必要步骤未完成、结果不完整），在回复正文最末尾**单独一行**输出：<continue>；"
    "仅当任务已全部完成、无需任何后续操作时才不输出。"
    "⚠️ 以下情形一律【不输出】此标记——寒暄/问候（你好、早上好、嗨等）、感谢、"
    "纯知识问答、简单解释、确认/否认、闲聊：这类输入随你的回复即告完成，无需后续操作。"
    "仅当确实仍需调用工具或继续多步骤操作时才输出该标记。"
    "该标记仅供系统自动识别，不会展示给用户——不要向用户提及或解释它，"
    "输出时一行只有这一个标记，不附加任何其他文字。"
)
_CONTINUE_RE = re.compile(r"<\s*continue\s*>", re.I)
# 流式判定用：从 '<' 起、到缓冲末尾为止，是否仍可能是未写完的 <continue> 前缀
_CONTINUE_PARTIAL_RE = re.compile(
    r"^<\s*(?:c(?:o(?:n(?:t(?:i(?:n(?:u(?:e)?)?)?)?)?)?)?)?\s*$", re.I
)
# 模型内部 tokenizer 标记：<unk> / <|endoftext|> / <|im_start|> / <|user|> 等
# 这些 token 永远不应该出现在正常文本里，必须清洗掉防止污染上下文
_MODEL_TOKEN_RE = re.compile(
    r"<\s*[|]?\s*(?:unk(?:now)?|endoftext|startoftext|im_start|im_end|user|assistant|system|tool(?:_call(?:_result)?)?|tool_result|eos|bos)\s*[|]?\s*>",
    re.I,
)
# 连续 30+ 个相同字符/短序列的垃圾重复（模型崩溃时会疯狂重复某个 token，如 80 个 <unk>、50 个 : 等）
# 阈值 30 避免误杀 Markdown 分隔线（--- 只有 3 个）
_GARBAGE_REPEAT_RE = re.compile(r"(.{1,3})\1{30,}")


def strip_continue(text):
    """动态剔除：连同 <continue> 标记、续跑提示块、模型内部 token 一起移除。

    - 提示块：快通道只注入在本次请求的用户消息里，正常不落库；此处兜底，
      防止模型复述指令时把整块提示带回上下文/输出。
    - 标记：大小写/标签内空白不敏感。
    - 模型内部 token：<unk> / <|endoftext|> 等 tokenizer 标记，防止污染上下文。
    - 垃圾重复：模型崩溃时的连续相同字符（如 80 个 <unk>、大量 `(` 等），整体移除。
    """
    if not isinstance(text, str) or not text:
        return text
    if _CONTINUE_HINT in text:
        text = text.replace(_CONTINUE_HINT, "")
    text = _CONTINUE_RE.sub("", text)
    # 模型内部 token 全量清洗（<unk> 等）
    text = _MODEL_TOKEN_RE.sub("", text)
    # 连续 20+ 个相同字符/短序列 → 整体移除（模型 token 流崩溃标志）
    text = _GARBAGE_REPEAT_RE.sub("", text)
    return text


def strip_self_name_prefix(text, name: str | None):
    """剥掉模型「自报家门」的正文前缀：正文开头连续出现的 `[名字]` / `【名字】` / `（名字）`。

    背景：集群模式下历史回灌会给 assistant 消息标注发言者，模型把自己带前缀的历史当成
    输出格式，于是正文开头自带 `[悠悠]`，落库后又被回灌 → 越叠越多（`[悠悠] [悠悠] …`）。
    这里只剥「开头且与本智能体名字一致」的短标签（可连续多个），正文其余内容一律不动；
    名字不同的方括号（如 `[重要]`）不受影响。
    """
    if not isinstance(text, str) or not text or not name:
        return text
    n = str(name).strip()
    if not n:
        return text
    pat = re.compile(
        r"^\s*(?:[\[【（(]\s*" + re.escape(n) + r"\s*[\]】）)]\s*[：:,，\-—]?\s*)+"
    )
    out = pat.sub("", text, count=1)
    return out


class _ContinueScanner:
    """流式 <continue> 剥离器：标记可能被拆分到多个 chunk，需缓存尾部未判定字符。

    feed() 返回可安全下发的文本；close() 在流结束时吐出缓存（未写完的前缀原样保留）；
    found 表示流中是否出现过完整标记。
    """

    def __init__(self):
        self._buf = ""
        self.found = False

    def feed(self, text: str) -> str:
        if not text:
            return ""
        buf = self._buf + text
        out: list[str] = []
        i = 0
        n = len(buf)
        while i < n:
            if buf[i] == "<":
                m = _CONTINUE_RE.match(buf, i)
                if m:
                    self.found = True
                    i = m.end()
                    continue
                # 缓冲末尾可能是未写完的标记前缀（如 "<cont"）→ 暂存等下一个 chunk
                if _CONTINUE_PARTIAL_RE.match(buf, i):
                    break
            out.append(buf[i])
            i += 1
        self._buf = buf[i:]
        return "".join(out)

    def close(self) -> str:
        s, self._buf = self._buf, ""
        return s


class _NamePrefixScanner:
    """流式剥离正文开头「自报家门」的名字标签（`[悠悠]` / `【悠悠】` / `（悠悠）`，可叠多层）。

    只在**一段输出的开头**判定：
    - 首个非空白字符不是括号 → 立即全部放行（正常回复零延迟）；
    - 是括号 → 等闭括号出现（标签可能被 chunk 切断），内容等于本智能体名字就丢弃，
      否则原样放行（`[重要]`、`【提示】` 这类正常正文不受影响）。
    判完即 done，后续 chunk 直接透传。
    """

    _CLOSE = {"[": "]", "【": "】", "（": "）", "(": ")"}

    def __init__(self, name: str | None):
        self.name = (name or "").strip()
        self.buf = ""
        self.done = not bool(self.name)
        self.dropped = False               # 是否已经吃掉过名字标签（后续开口空白一并修掉）

    def feed(self, delta: str) -> str:
        if self.done:
            return delta
        self.buf += delta or ""
        while True:
            core = self.buf.strip()
            if not core:
                return ""                      # 只有空白：继续攒，别把开头换行提前吐出去
            ch = core[0]
            if ch not in self._CLOSE:
                return self._flush()
            idx = core.find(self._CLOSE[ch], 1)
            if idx < 0:
                # 尚未闭合：可能只是 chunk 被切断；明显过长则按正常正文放行
                return self._flush() if len(core) > len(self.name) + 40 else ""
            if core[1:idx].strip() != self.name:
                return self._flush()
            # 命中自己的名字 → 丢掉这一层，继续判是否还有第二层 [名字]
            rest = core[idx + 1:].lstrip(" \u3000:：,，-—")
            self.buf = rest
            self.dropped = True
            if not rest.strip():
                return ""

    def _flush(self) -> str:
        out = self.buf.lstrip(" \u3000") if self.dropped else self.buf
        self.buf, self.done = "", True
        return out

    def close(self) -> str:
        if self.done:
            return ""
        out = strip_self_name_prefix(self.buf, self.name)
        if self.dropped:
            out = out.lstrip(" \u3000")
        self.buf, self.done = "", True
        return out


# ===== 分层自适应循环参数 =====
MAX_VERIFY_RETRIES = 3    # 验证器不通过时，最多让模型修正几轮
FAST_PATH_NO_TOOLS = False # 快通道也允许使用工具（与慢通道一致注入 tools + tool_choice=auto）
# 工具级循环检测：同一工具+相同参数连续重复多少轮 → 软纠错 / 强制结束
TOOL_LOOP_SOFT_STREAK = 3
TOOL_LOOP_HARD_STREAK = 5

# ===== A2A 消息接力参数 =====
A2A_MAX_RELAY_DEPTH = 6   # 消息接力（cluster.send_message / 自动回复）允许的最大 relay 深度；
                          # 超过则不再处理发送，配合 MAX_CALL 预算双重防递归爆炸


DEFAULT_MAX_TOOL_ROUNDS = 500  # 避免 LLM 死循环的默认上限，可在 settings.max_tool_rounds 自定义


# ===== Token 预算控制 =====
# 工具/消息硬截断：防止 base64 截图、长 HTML 等把 messages 撑爆 context window
TOOL_RESULT_MAX_CHARS = 8000       # 单个 tool result 进 LLM 的上限（字符）
HISTORY_MSG_MAX_CHARS = 12000      # 单条历史消息进 LLM 的上限（兜底）
BASE64_KEEP_HEAD = 600             # base64 超长时保留的前缀字符（说明 + 前几百字节即可）

# ===== 图片识别 =====
# 识别 image/* 的 MIME —— 这些类型需要塞进多模态 content 而不是纯文本
_IMAGE_EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}
_IMAGE_MAGIC_BYTES = [
    b"\x89PNG",         # PNG
    b"\xff\xd8\xff",    # JPEG
    b"GIF87a", b"GIF89a",  # GIF
    b"RIFF",            # WebP (RIFF...WEBP)
]


def _looks_like_image(data: bytes | str) -> bool:
    """判断一段 bytes 是否是常见图片格式。"""
    if isinstance(data, str):
        try:
            data = data.encode("latin-1")
        except Exception:
            return False
    if not data or len(data) < 4:
        return False
    for magic in _IMAGE_MAGIC_BYTES:
        if data.startswith(magic):
            return True
    # WebP 额外检查 RIFF....WEBP
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    return False


def _mime_from_path(path: str) -> str | None:
    """从文件扩展名推断 MIME type（仅处理图片类型）。"""
    lower = str(path).lower()
    for ext, mime in _IMAGE_EXT_TO_MIME.items():
        if lower.endswith(ext):
            return mime
    return None


def _data_url_from_file(path: str) -> str | None:
    """读本地图片文件，返回 OpenAI 多模态可用的 data URL（data:image/png;base64,...）。
    文件不存在 / 不是图片 / 读取失败 返回 None。"""
    mime = _mime_from_path(path)
    if not mime:
        return None
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception:
        return None
    if not _looks_like_image(raw):
        return None
    import base64 as _b64
    b64 = _b64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


# —— 多模态图片的体积上限：超过则先降采样重编码再内联 ——
# 原图直接 base64 内联有两个问题：单次请求体会到几百 KB~几 MB（贵，且容易撞上游
# body 限制）；大字符串还会把上下文估算带偏。降采样后最长边 ≤ 768px，既够模型看清
# 截图内容，体积也回落到 100~300KB 量级。
_IMG_EMBED_MAX_BYTES = 512 * 1024   # 原图超过该字节数 → 降采样
_IMG_EMBED_MAX_DIM = 768            # 降采样后的最长边（像素）


def _shrink_image_to_data_url(path: str, max_dim: int = _IMG_EMBED_MAX_DIM) -> str | None:
    """把大图降采样 / 重编码成 data URL；Pillow 缺失或解码失败返回 None。

    带 alpha 的图保留 PNG（保住透明通道），其余转 JPEG(q=80) 换体积。
    返回 None 时调用方回退原图，不影响功能。
    """
    try:
        from PIL import Image  # 软依赖：解释器没装 Pillow 就跳过降采样
    except Exception:
        return None
    try:
        import base64
        import io
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
        with Image.open(path) as im:
            im.load()
            has_alpha = im.mode in ("RGBA", "LA", "PA") or (
                im.mode == "P" and "transparency" in im.info)
            if max(im.size) > max_dim:
                ratio = max_dim / float(max(im.size))
                im = im.resize((max(1, int(im.size[0] * ratio)),
                                max(1, int(im.size[1] * ratio))), resample)
            buf = io.BytesIO()
            if has_alpha:
                im.save(buf, format="PNG", optimize=True)
                mime = "image/png"
            else:
                im.convert("RGB").save(buf, format="JPEG", quality=80, optimize=True)
                mime = "image/jpeg"
        raw = buf.getvalue()
        if not raw:
            return None
        return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
    except Exception as e:
        logger.warning("[agent_runtime] 图片降采样失败（回退原图）: %s", e)
        return None


def _guess_image_mime_from_b64_prefix(b64_head: str) -> str | None:
    """从 base64 字符串前 16 字符推断图片 MIME type。

    兜底识别：当工具返回 data 是纯 base64 却漏了 content_type/mime 时用。
    覆盖桌面控制 screenshot（PNG）、浏览器截图（PNG）、WebP、JPEG、GIF 等常见格式。
    """
    if b64_head.startswith("iVBORw0KGgo"):   # PNG 魔数 \x89PNG
        return "image/png"
    if b64_head.startswith("/9j/"):           # JPEG 魔数 \xFF\xD8\xFF
        return "image/jpeg"
    if b64_head.startswith("R0lGOD"):         # GIF87a / GIF89a 魔数
        return "image/gif"
    if b64_head.startswith("UklGR"):          # WebP RIFF....WEBP
        return "image/webp"
    return None


def _extract_data_urls(result: Any) -> list[str]:
    """从 tool result 里提取所有可转为 data URL 的图片，返回 data URL 列表。

    识别来源（覆盖所有已知截图/生图工具 + 兜底）：
      1. result["image_data_url"] —— 已是完整 data URL（browser_control share 模式）
      2. result["data"] —— base64 且 content_type/mime 暗示图片，或已是 data URL
      3. result["data"] —— 纯 base64 长字符串，无 mime hint，通过 base64 前缀推断
         （兜底 desktop_control inspect 等工具可能漏写 content_type 的情况）
    """
    data_urls: list[str] = []
    if not isinstance(result, dict):
        return data_urls

    # —— 来源 1：result["image_data_url"] 已是 data URL ——
    idu = result.get("image_data_url")
    if isinstance(idu, str) and idu.startswith("data:image/"):
        data_urls.append(idu)

    # —— 来源 2 & 3：result["data"] 是 base64 图片 ——
    data_field = result.get("data")
    mime_hint = result.get("content_type") or result.get("mime") or ""
    if isinstance(data_field, str) and len(data_field) > 1000:
        if data_field.startswith("data:image/"):
            data_urls.append(data_field)
        elif "," not in data_field[:50]:
            # 纯 base64（不含 data: 前缀）
            guessed_mime: str | None = None
            if mime_hint and mime_hint.startswith("image/"):
                guessed_mime = mime_hint
            else:
                guessed_mime = _guess_image_mime_from_b64_prefix(data_field[:16])
            if guessed_mime:
                data_urls.append(f"data:{guessed_mime};base64,{data_field}")

    return data_urls


def _extract_image_refs(result: Any) -> list[dict]:
    """从 tool result 里提取图片引用（data URL 或本地文件路径），供前端缩略图渲染。

    返回标准格式列表，最多 8 张，防止撑爆流式行：
      {"type": "data_url", "src": "data:image/png;base64,..."}  —— 图片 <512KB 时直接嵌 data URL
      {"type": "file", "src": "F:/path/to/image.png"}          —— 大图片或非图片扩展名保留路径

    策略：优先转 data_url（前端零依赖直接显示），超过 512KB 的图片走 file 路径让
    前端用 /api/fs/image 按需加载，避免流式行爆炸。
    """
    MAX_EMBED_BYTES = 512 * 1024  # data URL 嵌入上限（512KB 原图 → ~683KB base64，流式行安全阈值）
    refs: list[dict] = []
    if not isinstance(result, dict):
        return refs

    seen: set[str] = set()  # 去重

    def _add(entry: dict) -> None:
        key = entry.get("src", "")
        if not key or key in seen:
            return
        seen.add(key)
        refs.append(entry)

    def _try_file_to_data_url(p: str) -> dict | None:
        """尝试把本地图片文件转成 data_url；文件不存在/非图片/过大 → 返回 None。"""
        try:
            if not os.path.isfile(p):
                return None
            mime = _mime_from_path(p)
            if not mime:
                return None
            if os.path.getsize(p) > MAX_EMBED_BYTES:
                return None  # 大文件保留路径
            with open(p, "rb") as f:
                raw = f.read()
            if not _looks_like_image(raw):
                return None
            import base64 as _b64
            b64 = _b64.b64encode(raw).decode("ascii")
            return {"type": "data_url", "src": f"data:{mime};base64,{b64}"}
        except Exception:
            return None

    # —— 本地文件路径（result["file"] + result["files"] 数组）——
    for p in [result.get("file") or "", *(result.get("files") or [])]:
        p = str(p).strip()
        if not p:
            continue
        url_entry = _try_file_to_data_url(p)
        if url_entry:
            _add(url_entry)
        else:
            # 转不成 data URL → 仅当扩展名匹配已知图片格式时，保留 file 路径
            # （前端走 /api/fs/image）。排除 .motion3.json / .pdf / .mp4 等非图片路径，
            # 避免桌宠控制等工具返回的非图片文件被误当作图片缩略图渲染。
            ext = os.path.splitext(p)[1].lower()
            if ext in _IMAGE_EXT_TO_MIME:
                _add({"type": "file", "src": p})

    # —— data URL ——
    for url in _extract_data_urls(result):
        if url:
            _add({"type": "data_url", "src": url})

    return refs[:8]


def _build_image_followup(result: Any) -> dict | None:
    """从 tool result 里提取图片，返回一条 user role 的多模态消息。

    用 _extract_data_urls 拿到所有 data URL（覆盖 image_data_url / data 两种字段），
    再加上 result["file"] 路径转成的 data URL，统一组装多模态 content。
    """
    if not isinstance(result, dict):
        return None

    data_urls: list[str] = []

    # —— 本地文件 → data URL ——
    file_path = result.get("file")
    if isinstance(file_path, str) and file_path:
        url = _data_url_from_file(file_path)
        if url:
            # 大图先降采样再内联：控请求体大小，也控上下文占用
            try:
                too_big = os.path.getsize(file_path) > _IMG_EMBED_MAX_BYTES
            except Exception:
                too_big = False
            if too_big:
                url = _shrink_image_to_data_url(file_path) or url
            data_urls.append(url)

    # —— 统一提取 data URL 字段 ——
    data_urls.extend(_extract_data_urls(result))

    if not data_urls:
        return None

    # 组装多模态 content
    content: list[dict] = [
        {"type": "text", "text": "这是工具返回的结果图片，请基于它回答。"},
    ]
    for url in data_urls[:4]:  # 最多 4 张，防止撑爆
        content.append({"type": "image_url", "image_url": {"url": url, "detail": "low"}})

    return {"role": "user", "content": content, "_img_followup": True}


def _mark_img_followups_sent(messages: list[dict]) -> None:
    """标记「本次请求将携带」的图片 followup：模型看过一次后，后续轮次改占位。

    与 _strip_prev_image_followups 配对使用：先标记（发送前），后替换（下一轮开局）。
    """
    for m in messages:
        if isinstance(m, dict) and m.get("_img_followup"):
            m["_img_sent"] = True


def _strip_prev_image_followups(messages: list) -> list:
    """把**已经发送过一次**的图片 followup 就地替换为简短占位文本。

    语义：图片只在「刚获取到、模型第一次看到」的那次请求里以多模态形式发送；
    请求发出前由 _mark_img_followups_sent 打上 `_img_sent` 标记，下一轮开始时就地
    换成占位文本——历史里的图片不再反复传给模型（既省带宽也省上下文）。

    ⚠️ 旧实现按 messages 下标（keep_from_idx）判断，且在首轮就把 `_img_followup`
    标记 pop 掉了：图片一旦在「保留」分支被复制，后续轮次再也认不出它，大 base64
    会一直留在 messages 里反复发送。这里改用「发送即标记」的显式状态，不依赖下标。
    """
    for m in messages:
        if not isinstance(m, dict) or not m.get("_img_followup") or not m.get("_img_sent"):
            continue
        old_content = m.get("content")
        img_count = 0
        if isinstance(old_content, list):
            for part in old_content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    img_count += 1
        m["content"] = (
            f"[此前工具返回的 {img_count} 张图片已省略（图片只在获取当轮提供给模型一次）。"
            f"如需重新查看，请重新调用工具。]"
        )
        m.pop("_img_followup", None)
        m.pop("_img_sent", None)
    return messages


_IMG_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")


def _extract_image_paths(result: Any) -> list[str]:
    """从工具结果中提取所有图片文件路径（用于 IMAGE: 流式行传输给前端）。"""
    if not isinstance(result, dict):
        return []
    paths: list[str] = []
    files = result.get("files")
    if isinstance(files, list):
        for f in files:
            if isinstance(f, str) and f.lower().endswith(_IMG_EXTS):
                paths.append(f)
    if not paths:
        f = result.get("file")
        if isinstance(f, str) and f.lower().endswith(_IMG_EXTS):
            paths.append(f)
    return paths


def _truncate_tool_result(result: Any, is_image: bool = False) -> str:
    """把工具执行结果序列化成 JSON，并对大字段做智能截断。

    Args:
        result: 工具原始返回值
        is_image: 调用方已确认这是图片型 result（`_build_image_followup` 能命中）。
                  True 时直接 pop 掉所有 base64/data URL 字段，tool role 消息里
                  只留极简 `[图片]`，完整图已通过多模态 user 消息发送。

    核心策略：
      - 图片型 result：所有 base64/data URL 字段一律 pop（data / image_data_url / _note），
        只留 data: "[图片]"。解释性文字模型自己从多模态消息里能拿到。
      - 非图片但疑似 base64：保留前 BASE64_KEEP_HEAD 字符 + 总长度说明。
      - data 字段（文本/HTML/JSON）：超过 TOOL_RESULT_MAX_CHARS 就截断。
      - 整体兜底：序列化后超过 TOOL_RESULT_MAX_CHARS 再全局截一次。
    """
    if isinstance(result, dict):
        if is_image:
            # —— 图片：pop 掉 base64 data 和 _note ——
            # image_data_url 如果是 data: 开头的大 base64 → pop（太大会撑爆 R: 行）
            # 如果是短 URL（如 /api/fs/image?path=...）→ 保留，前端直接用它渲染缩略图
            _iu = result.get("image_data_url")
            _pop_iu = isinstance(_iu, str) and _iu.startswith("data:")
            result = {
                k: v for k, v in result.items()
                if k not in ("data", "_note") and not (k == "image_data_url" and _pop_iu)
            }
            result["data"] = "[图片]"
        else:
            # —— 非图片：按原策略处理 ——
            data = result.get("data")
            if isinstance(data, str) and len(data) > 4000 and all(
                c in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=\n" for c in data[:200]
            ):
                # 疑似 base64（但不是图片）：只保留前缀 + 总长度说明
                truncated_data = data[:BASE64_KEEP_HEAD] + f"...[base64 截断，原始长度 {len(data)} 字符]"
                result = {**result, "data": truncated_data}
            elif isinstance(data, str) and len(data) > TOOL_RESULT_MAX_CHARS:
                result = {**result, "data": data[:TOOL_RESULT_MAX_CHARS] + f"...[截断，原始 {len(data)} 字符]"}
            # html 字段兜底
            html = result.get("html")
            if isinstance(html, str) and len(html) > TOOL_RESULT_MAX_CHARS:
                result = {**result, "html": html[:TOOL_RESULT_MAX_CHARS] + f"...[截断，原始 {len(html)} 字符]"}

    result_str = json.dumps(result, ensure_ascii=False)
    if len(result_str) > TOOL_RESULT_MAX_CHARS:
        result_str = result_str[:TOOL_RESULT_MAX_CHARS] + f"...[整体结果截断，原始 {len(result_str)} 字符]"
    return result_str


def _truncate_history_content(content: str | None, max_chars: int = HISTORY_MSG_MAX_CHARS) -> str:
    """单条历史消息内容兜底截断，防止数据库里已存的长消息重新爆掉 context。"""
    if not isinstance(content, str):
        return content  # type: ignore[return-value]
    if len(content) <= max_chars:
        return content
    return content[:max_chars] + f"...[历史消息截断，原始 {len(content)} 字符]"


def _sanitize_tool_arguments(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """清洗 LLM 生成的 tool 参数。

    LLM 常在字符串值里混进 markdown 符号、尾部中文、反引号等：
      - URL 被 `` ` `` 包裹 → Playwright page.goto() 会报 "invalid URL"
      - URL 后跟中文说明 → 整段粘进去
      - selector 里夹反引号

    统一清洗后，再交给 command/plugin 执行。对非字符串值原样保留。
    """
    import re as _re

    if not isinstance(args, dict):
        return args

    # 需要重点清洗的字段名（URL/selector 类）
    _URL_FIELDS = {"url", "link", "href", "target_url", "download_url"}
    _SELECTOR_FIELDS = {"selector", "selectors", "css", "xpath"}
    # 内容型字段：值是文件正文 / 代码 / 邮件正文的原始文本，首尾空白、缩进、
    # 代码围栏都是内容本身，绝不能 trim 或去反引号（否则会静默改写内容，
    # 例如 file.patch 的 new 缩进被裁掉后变成无改动，却仍返回成功）。
    _RAW_FIELDS = {
        "content", "old", "new", "code", "js", "text", "body", "html",
        "prompt", "script", "source", "markdown", "template",
    }

    def _clean_str(val: str, field: str) -> str:
        s = val.strip()
        # 1) 去掉首尾反引号 ` `  `` ` ``
        s = _re.sub(r'^`{1,3}|`{1,3}$', '', s).strip()
        if field in _URL_FIELDS:
            # 2) URL 专用：从字符串中抽出第一个合法 http(s) URL
            #    合法 URL 字符 = [A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]
            m = _re.search(r'(https?://[A-Za-z0-9\-._~:/?#\[\]@!$&\'()*+,;=%]+)', s)
            if m:
                s = m.group(1)
        elif field in _SELECTOR_FIELDS:
            # 3) selector 专用：去掉首尾可能混进来的中文说明
            s = _re.sub(r'[\u4e00-\u9fff].*$', '', s).strip()
        # 4) 通用：去掉首尾多余空白
        return s.strip()

    cleaned: dict[str, Any] = {}
    for k, v in args.items():
        key = k.lower()
        if isinstance(v, str) and v and key in _RAW_FIELDS:
            # 内容型字段原样透传，保留缩进/换行/首尾空白
            cleaned[k] = v
        elif isinstance(v, str) and v and key in (_URL_FIELDS | _SELECTOR_FIELDS | {"query"}):
            cleaned[k] = _clean_str(v, key)
        elif isinstance(v, str) and v:
            # 其他字符串也轻量清洗（去首尾反引号 + trim）
            cleaned[k] = _re.sub(r'^`{1,3}|`{1,3}$', '', v).strip()
        else:
            cleaned[k] = v
    return cleaned


def _history_llm_entry(m, mode: str, speaker_names: dict, self_agent_id=None) -> dict | None:
    """落库消息 → LLM 历史条目；返回 None 表示跳过（a2a 信封只供前端展示、损坏消息防御）。

    初始组装与运行中压缩重建共用同一转换，保证两条路径产出的 LLM 历史完全一致：
    - <continue> 标记剥离 + 超长内容截断
    - linked 集群模式给**其他**成员的 assistant 消息标注发言者（智能体分得清谁说了什么）
    - 保留 tool_calls / tool_call_id（工具配对历史完整回灌）

    self_agent_id：本智能体 id。自己的发言**不**加 `[名字]` 前缀——否则模型会把自己带前缀的
    历史当成输出格式，下一轮正文自带 `[悠悠]` 并越叠越多（独立对话无此问题）。"""
    if not isinstance(m, dict):
        return None
    if m.get("role") == "a2a":
        return None
    _m_role = m.get("role")
    if not _m_role or _m_role not in ("system", "user", "assistant", "tool"):
        return None
    content = strip_continue(_truncate_history_content(m.get("content", "")))
    if mode == "linked" and _m_role == "assistant" and m.get("agent_id") and content:
        name = speaker_names.get(m["agent_id"])
        if name:
            # 历史脏数据可能已经带着上一轮自报家门的 `[名字]`（甚至叠了两层）→ 先剥干净，
            # 否则回灌时会变成 `[悠悠] [悠悠] 正文`，继续教模型照抄。
            content = strip_self_name_prefix(content, name)
            try:
                is_self = self_agent_id is not None and int(m["agent_id"]) == int(self_agent_id)
            except (TypeError, ValueError):
                is_self = False
            if content and not is_self:
                content = f"[{name}] {content}"
    entry = {"role": _m_role, "content": content}
    # 思考内容随历史回灌：thinking 模式上游（GLM 等）要求把上一轮 assistant 的 reasoning
    # 原样带回，否则带 tool_calls 的历史会触发 HTTP 400。落库字段为内部 `reasoning`
    # （兼容旧数据的 `reasoning_content`）；发往上游前由 llm 层按协议映射成对应字段名并剥离内部键。
    if _m_role == "assistant":
        _reasoning = m.get("reasoning") or m.get("reasoning_content")
        if _reasoning and str(_reasoning).strip():
            entry["reasoning"] = _truncate_history_content(str(_reasoning))
    if m.get("tool_calls"): entry["tool_calls"] = m["tool_calls"]
    if m.get("tool_call_id"): entry["tool_call_id"] = m["tool_call_id"]
    return entry


def _build_history_entries(raw_msgs: list, mode: str, speaker_names: dict,
                           self_agent_id: int | None) -> list[dict]:
    """落库历史 → 可回灌 LLM 的 entry 列表（含双向配对防护）。

    - 正向：assistant.tool_calls 之后必须紧跟同 id 的 tool 结果；孤立 tool 结果丢弃。
    - 反向（悬空 tool_call）：assistant 带 tool_calls 但后续没有配对 tool 结果
      （运行中断 / 工具执行未落库）→ 剥掉其 tool_calls 降级为纯文本，避免把
      结构非法的 messages 发给上游触发 400/502。
    """
    entries: list[dict] = []
    pending: dict | None = None          # 等待 tool 结果配对的 assistant entry
    pending_ids: set[str] = set()

    def _flush_pending(drop_calls: bool) -> None:
        nonlocal pending, pending_ids
        if pending is None:
            return
        if drop_calls:
            pending.pop("tool_calls", None)
        entries.append(pending)
        pending = None
        pending_ids = set()

    for m in raw_msgs:
        entry = _history_llm_entry(m, mode, speaker_names, self_agent_id)
        if entry is None:
            continue
        role = entry.get("role")
        if role == "assistant" and entry.get("tool_calls"):
            # 上一条 assistant 若仍悬空，先按纯文本落掉
            _flush_pending(True)
            pending = entry
            pending_ids = {
                tc.get("id", "") for tc in (entry["tool_calls"])
                if isinstance(tc, dict) and tc.get("id")
            }
        elif role == "tool":
            tid = entry.get("tool_call_id") or ""
            if pending is not None and tid in pending_ids:
                pending_ids.discard(tid)
                if not pending_ids:
                    _flush_pending(False)  # 全部配对成功 → 保留原始 tool_calls
                entries.append(entry)
            # 孤立 tool 结果（前面没有对应 assistant.tool_calls）→ 丢弃
        else:
            # 中间插入 user/system 等消息 → 上一条 assistant 的 tool_call 失效，剥掉
            _flush_pending(True)
            entries.append(entry)
    _flush_pending(True)
    return entries


def _max_tool_rounds(agent: dict | None = None) -> int:
    """工具调用最大轮数：智能体自定义 > 全局 settings.max_tool_rounds > 默认 50（最小 1）。"""
    try:
        if agent and agent.get("max_tool_rounds"):
            return max(1, int(agent["max_tool_rounds"]))
        v = int((load("settings") or {}).get("max_tool_rounds", DEFAULT_MAX_TOOL_ROUNDS))
        return max(1, v)
    except Exception:
        return DEFAULT_MAX_TOOL_ROUNDS


# ===== 并行模式下的模型分配器 =====
# 同一家 API endpoint 下同一个 model name 视为一个"模型槽"。
# 并行模式下优先给每个 agent 分配一个空闲槽；当模型数不足（所有槽都被占用）时，
# 退化为"共用"——允许同一个模型并行被多个 agent 同时使用（不排队阻塞）。
# 串行模式全部 agent 直接走 default_model，不做任何分配。
_MODEL_KEY_LOCK = asyncio.Lock()                                 # 保护占用表的原子操作
# 占用表: (interface_url, model_name) → set[owner_tag]
# owner_tag 形式为 "<conversation_id>|<agent_id>|<asyncio_task_id>"，保证不同 task 互不干扰
_MODEL_OCCUPANCIES: dict[tuple[str, str], set[str]] = {}


async def _occupy_model(agent: dict, interface: dict | None, owner_tag: str,
                         canvas: dict | None) -> str:
    """模型选择：所有模式下均使用 agent 自己配置的模型。

    - agent 显式指定了 model → 用 agent.model
    - 否则用 interface.default_model
    - 兜底用 "gpt-4o-mini"

    不再做"并行时均分可用模型"的分配逻辑——每个 agent 始终使用自己的默认接口/模型。
    同一个 API endpoint 天然支持并发请求，无需前端侧做模型槽位抢占。"""
    exec_mode = (canvas or {}).get("execution_mode", "serial") if canvas else "serial"

    # 直接算好 default_model（尊重 agent.model 覆盖）
    model = (agent.get("model")
             or (interface or {}).get("default_model")
             or "gpt-4o-mini")

    if exec_mode != "parallel":
        # 串行：直接返回，不登记
        return model

    # 并行：也直接用自己的默认模型，不做均分分配
    # 仍做登记（占用表），便于将来如需限流时可扩展
    url = (interface or {}).get("url") or "_"
    async with _MODEL_KEY_LOCK:
        key = (url, model)
        holders = _MODEL_OCCUPANCIES.setdefault(key, set())
        holders.add(owner_tag)
        return model


def _release_all_for_owner(owner_tag: str) -> None:
    """finally 里释放 owner_tag 占用的所有模型槽（可能跨多个接口/模型）。"""
    for key, holders in list(_MODEL_OCCUPANCIES.items()):
        if owner_tag in holders:
            holders.discard(owner_tag)
            if not holders:
                _MODEL_OCCUPANCIES.pop(key, None)


# ===== 后台 receiver 任务登记（防"前端已结束、后台继续跑"的孤儿任务泄漏）=====
# 用 asyncio.create_task 启动的接收方回复是 fire-and-forget 的；
# 一旦客户端断连/点停止/生成器抛异常，局部引用丢失，这些任务会继续跑 LLM/工具/落库
# 甚至递归 spawn。把它们登记到 turn["_child_tasks"] 共享集合
# （child_turn = dict(turn) 是浅拷贝，集合对象全程共享），根 agent_reply 退出时统一取消。


def _register_child_task(turn: dict | None, task: asyncio.Task, run_session=None, agent_id: int | None = None) -> None:
    """把一个后台 receiver 任务登记到 turn 共享集合（便于根调用退出时统一取消），
    同时如果传入了 RunSession，也登记到 session.child_tasks + child_task_agents
    （task → 接收方 agent_id，run_registry.stop 按 agent 精确停止 child 时路由用）。

    done callback 里额外检查：session.task + 所有 child_tasks 是否都完成。
    用于精确停止后 pump 已退出但 child_tasks 还在跑的场景——
    所有任务都结束时触发 run_registry._on_session_children_done 补 DONE + 设 ended_at。"""
    if turn is None:
        return
    pool: set = turn.setdefault("_child_tasks", set())
    pool.add(task)
    if run_session is not None:
        run_session.child_tasks.add(task)
        if agent_id is not None:
            run_session.child_task_agents[task] = agent_id

    def _on_done(_t: asyncio.Task) -> None:
        pool.discard(_t)
        if run_session is not None:
            run_session.child_tasks.discard(_t)
            run_session.child_task_agents.pop(_t, None)
            # 精确停止后 pump 已退出，等所有 child_tasks 都 done 时才收尾
            try:
                run_registry._on_session_children_done(run_session)
            except Exception:
                pass
        # 捕获未处理的 task 异常——避免 "Task exception was never retrieved" 静默丢失
        try:
            exc = _t.exception()
            if exc is not None and not isinstance(exc, asyncio.CancelledError):
                import traceback, sys
                tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                print(f"[runtime] child task FAILED: {exc}\n{tb}", file=sys.stderr)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    task.add_done_callback(_on_done)


def _cancel_pending_child_tasks(turn: dict | None) -> None:
    """取消 turn 中所有尚未完成的后台 receiver 任务（根 agent_reply finally 调用）。

    task.cancel() 是同步操作，在生成器 finally（含 GeneratorExit 路径）里安全可用，
    无需 await。被取消的子任务其 CancelledError 会沿 await 链向上传，中断 httpx 流式
    LLM 调用与工具执行；子任务若再 spawn 过子子任务，同样登记在同一集合，一并取消。"""
    if not turn:
        return
    pool: set = turn.get("_child_tasks") or set()
    for t in list(pool):
        if not t.done():
            t.cancel()


def _agent_expanded_caps(agent: dict) -> tuple[list, list, list | None]:
    """把 agent 配置的「组合技（combos）」展开合并进命令/技能/插件能力列表。

    返回 (commands, plugins, skills)：
      - commands/plugins 直接合并 combo 成员
      - skills 保持原有语义：None=全部技能（旧数据兼容），[]=不注入，
        列表=合并 combo 里的技能；有 combo 技能时自动并入
    """
    commands = list(agent.get("commands") or [])
    plugins = list(agent.get("plugins") or [])
    skills = agent.get("skills")
    combos = agent.get("combos") or []
    if not combos:
        return commands, plugins, skills

    try:
        combo_map = store.load_combos()
    except Exception:
        return commands, plugins, skills

    combo_commands: list[str] = []
    combo_plugins: list[str] = []
    combo_skills: list[str] = []
    for name in combos:
        rec = (combo_map or {}).get(name) or {}
        for m in rec.get("members") or []:
            t, key = m.get("type"), m.get("key")
            if not key:
                continue
            if t == "commands" and key not in commands and key not in combo_commands:
                combo_commands.append(key)
            elif t == "plugins" and key not in plugins and key not in combo_plugins:
                combo_plugins.append(key)
            elif t == "skills" and key not in combo_skills and (skills is None or key not in skills):
                combo_skills.append(key)
    commands.extend(combo_commands)
    plugins.extend(combo_plugins)
    if skills is not None and combo_skills:
        # 技能索引合并：None=全部技能（combo 技能自然包含）；显式列表（含空）则并入 combo 技能
        skills = list(skills) + combo_skills
    return commands, plugins, skills


def _agent_tools(agent: dict) -> list:
    commands, plugins, skills = _agent_expanded_caps(agent)
    return filter_tools(commands, plugins, PLUGIN_REGISTRY,
                        skills, agent=agent)


def _name_to_pinyin_slug(name: str) -> str:
    """把中文/混合名字转为合法文件夹 slug：中文转拼音小写、去空格，保留字母数字，连字符分隔。

    示例："小明的助手" → "xiao-ming-de-zhu-shou"；"Data-Analyzer" → "data-analyzer"；
    空字符串或全非法字符 → "agent"。
    """
    if not name:
        return "agent"
    # 先用 pypinyin 把中文字符转成拼音
    try:
        raw = " ".join(lazy_pinyin(name))
    except Exception:
        raw = name
    # 小写化、把非字母数字替换成空格、压缩多余空格
    lower = raw.lower()
    cleaned = re.sub(r"[^a-z0-9]+", "-", lower).strip("-")
    return cleaned or "agent"


def _tool_capability_brief(tools: list) -> str:
    """把 tools 渲染成 system prompt 里的精简能力清单：工具名 + 一句话描述（不注入参数细节）。"""
    lines: list[str] = []
    for t in tools or []:
        fn = t.get("function") or {}
        name = fn.get("name") or ""
        desc = (fn.get("description") or "").strip().replace("\n", " ")
        # 只取第一句/截断作一句话描述
        for sep in ("。", "！", "？", "."):
            if sep in desc:
                cut = desc.split(sep, 1)[0]
                if len(cut) >= 8:
                    desc = cut
                    break
        if len(desc) > 80:
            desc = desc[:77] + "..."
        lines.append(f"- {_encode_tool_name(name)}：{desc or '（无描述）'}")
    return "\n".join(lines)


def _rules_for_agent(agent_id, canvas_id=None) -> list[str]:
    """取应注入该智能体的规章制度内容（按画布隔离）。
    - canvas_id 为 None → 不注入（独立对话无画布集群）
    - rule.canvas_id 必须等于当前画布
    - rule.agent_ids 为 None → 默认注入该画布所有；为列表 → 仅选中的智能体
    """
    if canvas_id is None:
        return []
    try:
        rules = load("rules")
    except Exception:
        return []
    out: list[str] = []
    for r in rules:
        if r.get("canvas_id") != canvas_id:
            continue
        if not r.get("enabled", True):
            continue
        content = (r.get("content") or "").strip()
        if not content:
            continue
        ids = r.get("agent_ids")
        if ids is None:
            out.append(content)
        elif agent_id is not None and agent_id in ids:
            out.append(content)
    return out


def canvas_has_agent(canvas: dict | None, agent_id) -> bool:
    """该智能体是否是画布的节点成员。

    画布挂载的信息（集群上下文 / peers / 规章制度 / 画布身份）只对该画布上的智能体生效：
    用户在画布 A 打开时选中了 A 之外的智能体开始对话，那个智能体不能看到 A 的任何信息。
    """
    if not canvas or agent_id is None:
        return False
    for n in (canvas.get("nodes") or []):
        if not isinstance(n, dict):
            continue
        try:
            if int(n.get("agent_id")) == int(agent_id):
                return True
        except (TypeError, ValueError):
            continue
    return False


def canvas_scope(canvas: dict | None, agent_id) -> dict | None:
    """该智能体视角的「有效画布」：成员 → 原画布；非成员 → 只保留会话级工作区与串并行设置，
    画布 id / nodes / edges 一律不带（提示词里就不会出现该画布的集群信息与规章制度）。
    `_scope="session"` 标记这份壳只带会话级工作区，提示词按「会话工作区」措辞。"""
    if not canvas:
        return None
    if canvas_has_agent(canvas, agent_id):
        return canvas
    shell = {k: canvas[k] for k in ("workdir", "execution_mode") if canvas.get(k)}
    if not shell:
        return None
    shell["_scope"] = "session"
    return shell


def _system_prompt(agent: dict, tools: list, cluster_context: str = "", canvas_id=None, canvas: dict | None = None, wd_probe=None) -> str:
    parts = [agent.get("system_prompt") or "你是一个智能体。"]
    agent_name = agent.get("name", "智能体")
    if agent_name: parts.append(f"\n你的名字: {agent_name}")
    agent_pinyin_slug = _name_to_pinyin_slug(agent_name) if agent_name else "agent"
    # 集群模式下历史消息会带 `[发言者名]` 标注（供你分辨谁说的），但那是**历史标注格式**，
    # 不是你的输出格式。不写死这条约束时，模型会照抄自己带前缀的历史，正文开头自带 `[名字]`。
    if canvas_id is not None:
        parts.append(
            "\n## 输出格式（硬性约束）\n"
            f"- 你的回复是**纯正文**：不要以 `[{agent_name}]`、`【{agent_name}】`、`{agent_name}：` 之类的名字标签开头；\n"
            "- 也不要在正文里重复自己的名字或自我介绍式开场；\n"
            "- 历史消息里的 `[某某]` 前缀只是系统标注的发言者，你回复时不要模仿它。"
        )

    # 工作区文件夹（画布级属性，independent / linked 模式都注入）
    if canvas and canvas.get("workdir"):
        wd = canvas["workdir"]
        dir_ok = os.path.isdir(wd)
        probe_note = ""
        if wd_probe:
            ok, note = wd_probe
            if ok:
                probe_note = "\n- ✅ 系统刚执行过写权限探测，**本进程可正常写入**该目录——无需怀疑权限，直接写。"
            else:
                probe_note = f"\n- ❌ 系统写权限探测失败：{note}\n  不要继续尝试写入了，请立刻告知用户工作区没有写权限。"
        parts.append(
            f"\n## 工作区文件夹（硬性约束，必须遵守）\n"
            f"{'当前会话绑定了工作区' if canvas.get('_scope') == 'session' else '当前画布绑定了工作区'}：`{wd}`\n"
            f"- 所有 file.read / file.write / file.structure / cmd.run 会以它为基准解析相对路径；\n"
            f"- 默认使用相对路径使文件落入工作区，例如 file.write(path='report.md', content='...') "
            f"会写入 `{wd}\\report.md`；如果工具要求使用绝对路径，则需要注意落盘位置正确。"
            + ("\n- 系统已自动创建此目录。" if not dir_ok else "")
            + probe_note
        )
    else:
        # 无 workdir 的兜底提示（独立对话模式）
        probe_note = ""
        if wd_probe:
            ok, note = wd_probe
            if ok:
                probe_note = "\n- ✅ 系统探测到一个默认工作区可用。"
            else:
                probe_note = f"\n- ❌ 默认工作区写权限探测失败：{note}"
        parts.append(
            "\n## 文件输出规则（硬性约束）\n"
            "- 禁止写入 backend/、frontend/、AppData/ 等系统目录——"
            "这些是项目源码和数据库，不能被产出物污染；\n"
            "- 若需要保存文件，请先用绝对路径指定一个清晰的用户目录，"
            "或等待画布绑定工作区后再使用相对路径。"
            + probe_note
        )
    # —— 临时文件管理规则（两种情况都注入，确保智能体知道自己的安全临时目录）——
    _agent_tmp_subdir = os.path.join(".agentcluster", agent_pinyin_slug)
    if canvas and canvas.get("workdir"):
        _agent_tmp_abs = os.path.join(canvas["workdir"], _agent_tmp_subdir)
        _tmp_path_hint = f"`{_agent_tmp_abs}`（工作区内相对路径：`{_agent_tmp_subdir.replace(os.sep, '/')}`）"
    else:
        _tmp_path_hint = f"工作区绑定后将为：`<工作区>/{_agent_tmp_subdir.replace(os.sep, '/')}`"
    parts.append(
        "\n## 临时文件管理（硬性约束，必须遵守）\n"
        "每次接收到**新任务**时，必须遵守以下规则以保持工作区整洁：\n\n"
        f"1. **独立项目文件夹**：为每次任务在工作区内创建一个独立的项目文件夹，"
        f"建议命名：`任务主题_日期`（如 `市场调研报告_20251124`）。所有最终产出物放在这个文件夹里。\n\n"
        f"2. **临时/中间文件**：所有临时文件（草稿、缓存、中间数据、测试输出、API 响应副本等）"
        f"一律存放在你的专属临时目录：\n"
        f"   {_tmp_path_hint}\n"
        f"   - 你的名字拼音 slug：`{agent_pinyin_slug}`（系统自动生成）\n"
        f"   - 这个目录专门用于存放本智能体的临时文件，**最终产出物不要放这里**。\n"
        f"   - 开始新任务前，先创建或清空这个临时目录；已有内容是上一轮任务遗留的，需要清理。\n\n"
        f"3. **完成后清理**：任务完成时，在给出最终回复之前，必须清空并删除临时目录下的所有文件，"
        f"但不要删除 `.agentcluster/{agent_pinyin_slug}/` 目录本身（方便下次任务复用）。"
        f"只清理临时文件，项目文件夹里的最终产出物保留。"
    )
    # 规章制度（画布顶部「📋 规章制度」维护；按当前画布隔离，默认全员，可限定智能体）
    rules = _rules_for_agent(agent.get("id"), canvas_id)
    if rules:
        numbered = "\n".join(f"{i}. {t}" for i, t in enumerate(rules, 1))
        parts.append(f"\n## 规章制度（集群工作流程与规则，必须遵守）\n{numbered}")
    # 技能 prompt 拼接（渐进式加载）
    # Level 1（发现）：只把 name + description 放进 system prompt，零 token 成本，让模型知道有哪些技能可用。
    # Level 2（激活）：SKILL.md 正文**不**自动拼入 system prompt；模型判断相关时必须用 skill.invoke
    #   显式调用，工具按正文大小返回：一般正文返回全文，较大正文（如 pptx）只返回目录 toc + 预览。
    # Level 3（执行）：大技能用 skill.read_section 按章节标题按需读取；
    #   需要 scripts/ / references/ / assets/ 时再用 file.read 读技能目录内文件。
    # 范围：agent 显式配置了 skills 就用配置的子集，否则回退到全部已注册技能
    # （skill.invoke 是常驻工具，不配置也应能按需调用任意技能）。
    try:
        from skills import SKILL_REGISTRY, load_skills
        load_skills()  # 热重载：用户在对话中新增/修改技能后立即可见
        # 范围：agent 显式配置了 skills 就用配置的子集；
        #   None（旧数据/从未保存过）→ 回退到全部已注册技能索引；
        #   []（用户明确不勾选）→ 不注入任何技能索引（skill.invoke 常驻工具仍可用）
        # 组合技（combos）里的技能也并入索引。
        _, _, expanded_skills = _agent_expanded_caps(agent)
        wanted = expanded_skills
        names = sorted(SKILL_REGISTRY.keys()) if wanted is None else [s for s in wanted if SKILL_REGISTRY.get(s)]
        skill_index = []
        for s in names:
            meta = SKILL_REGISTRY.get(s)
            if not meta:
                continue
            label = meta.get("label") or s
            desc = meta.get("description", "")
            skill_index.append(f"- {label}（skill_name={s}）：{desc}" if desc else f"- {label}（skill_name={s}）")
        if skill_index:
            parts.append(
                "\n## 可用技能（索引，不含正文）\n"
                "下列技能**不会**自动加载到你的上下文。任务与某个技能相关时，"
                "用 skill.invoke 并传入其 skill_name 获取技能指令，再按指令执行；"
                "一般大小技能会返回完整正文；较大技能（如 pptx）只返回目录 toc 与开头预览，"
                "需用 skill.read_section 按章节标题按需读取具体章节，不要从预览中猜测未给出的内容。"
                "不要凭猜测使用未加载的技能内容。\n"
                + "\n".join(skill_index)
            )
    except Exception as e:
        print(f"[agent_runtime] WARN 技能索引构建失败：{e}")
    # 工具能力：完整清单 + 主动调用规则（按任务自动选工具，不等用户点名）
    if tools:
        capability = _tool_capability_brief(tools)
        tool_names = [_encode_tool_name(t["function"]["name"]) for t in tools]
        parts.append(
            "\n## 可用工具（已注入为 function calling — 必须按需直接调用）\n"
            "你拥有下列工具。遇到需要它们才能更好完成的任务时，"
            "**直接发起 function calling**，不要先声明'我将调用…'、不要说'我可以…'、"
            "不要用自然语言描述你准备做什么——直接调用。\n"
            "优先顺序：拿到用户输入 → 判断是否需要某个工具 → 发起 function calling → "
            "拿到结果 → 继续；不要跳过工具先给结论、不要等用户点名工具。\n"
            f"可用工具：{', '.join(tool_names)}\n"
            f"能力清单：\n{capability}\n"
            "调用约定：用 function calling 调用（正文不要输出 JSON）；"
            "收到工具结果后基于结果继续；一轮可连续多轮调用。"
        )
    elif not tools:
        parts.append("\n## 能力\n你当前没有额外工具，直接基于角色知识与对话上下文回答即可。")
    # —— 功能拓展注入：已启用拓展声明的 system_prompt_file 自动追加 ——
    # （如可视化交互拓展启用时，所有智能体自动获得 viz 输出协议，用户无需手动指明）
    try:
        from api.extensions import collect_extension_system_prompts
        _ext_sp = collect_extension_system_prompts()
        for _e in _ext_sp:
            parts.append(f"\n## 功能拓展协议 · {_e['name']}（系统自动注入）\n{_e['content']}")
    except Exception as e:
        print(f"[agent_runtime] WARN 拓展 system prompt 注入失败：{e}")
    if cluster_context:
        parts.append(f"\n【集群上下文】{cluster_context}")
    prompt = "\n".join(parts)
    # —— 动态替换存储路径占位符 ——
    # agent.system_prompt 中可用 {skills_dir} / {plugins_dir} / {bg_dir} / {storage_root} / {capability_groups_path} / {spec_dir}，
    # 与 store.ROOT 保持同步（用户在设置里切换存储根后自动生效）。
    # {spec_dir} 指向项目内统一规范文档目录 doc/spec（技能/插件/拓展/背景规范，随项目走）。
    try:
        _root = str(store.ROOT)
        _spec_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), os.pardir, os.pardir, "doc", "spec")
        )
        prompt = prompt.replace("{spec_dir}", _spec_dir)
        prompt = prompt.replace("{skills_dir}", str(store.ROOT / "skills"))
        prompt = prompt.replace("{plugins_dir}", str(store.ROOT / "plugins"))
        prompt = prompt.replace("{bg_dir}", str(store.ROOT / "backgrounds"))
        prompt = prompt.replace("{capability_groups_path}", str(store.ROOT_CAPABILITY_GROUPS))
        prompt = prompt.replace("{storage_root}", _root)
    except Exception:
        pass
    # 面向模型的工具名统一替换为上游合法名（下划线），与注入的 tools schema 保持一致，
    # 避免模型从示例文本模仿点号名（file.read / cluster.send_message 等）导致上游网关 400。
    for _t in tools or []:
        _fn = _t.get("function") or {}
        _nm = _fn.get("name") or ""
        if _nm:
            _enc = _encode_tool_name(_nm)
            if _enc != _nm:
                prompt = prompt.replace(_nm, _enc)
    return prompt


_WF_NAME_PREFIXES = ("plan", "spec", "goal")


def _normalize_tool_name(name: str) -> str:
    """把上游编码名（下划线）还原为内部点号名；已是内部名则原样返回。

    上游网关要求 function.name 不含点号，发送前编码为下划线；个别路径（伪协议
    解析 / 历史脏数据）返回的名字没被还原，这里在分发前统一兜底。
    """
    if not name or "." in name:
        return name
    head, sep, rest = name.partition("_")
    if sep and head in _WF_NAME_PREFIXES:
        return f"{head}.{rest}"
    try:
        from core.commands import COMMAND_META
        for orig in COMMAND_META:
            if _encode_tool_name(orig) == name:
                return orig
    except Exception:
        pass
    return name


def _execute_tool(name: str, arguments: dict,
                  conv_id: int | None = None,
                  tool_call_id: str | None = None,
                  agent_id: int | None = None) -> dict:
    """根据 name 分发到 command 或 plugin。
    命令以 COMMAND_META 为准（file.* / cmd.run / cluster.*，随 AppData v2 扩展），
    不再用硬编码白名单，避免新增命令（如 cluster.*）被误发到插件系统。

    conv_id / tool_call_id / agent_id 可选：传入时在执行前注入 commands.BACKUP_CTX，
    让 file.* 写/删命令自动做快照备份。"""
    name = _normalize_tool_name(name)
    import re

    def _fix_bare_identifiers(raw: str) -> str:
        """把 JSON 里的裸标识符值修复成字符串。
        例：{"to_agent": 总经理, "x": 123} → {"to_agent": "总经理", "x": 123}
        策略：匹配 "key": 后面紧跟的、非引号非数字非 true/false/null 的标识符，加引号。
        """
        # 匹配模式：冒号 + 可选空格 + (非引号/非数字开头/非 null/true/false) + 逗号或 }
        pattern = r'''("(?:[^"\\]|\\.)*"\s*:\s*)(?!")(?![0-9{\[]|null|true|false\b)([\u4e00-\u9fff\w]+)'''
        return re.sub(pattern, r'\1"\2"', raw)

    # 注入备份上下文（如果三个都有）
    backup_token = None
    if conv_id is not None and tool_call_id and agent_id is not None:
        from core.commands import BACKUP_CTX
        backup_token = BACKUP_CTX.set({"conv_id": conv_id, "tool_call_id": tool_call_id, "agent_id": agent_id})

    try:
        # 剥掉 _raw 兜底键
        raw_args = arguments.pop("_raw", None) if isinstance(arguments, dict) else None
        if raw_args and not arguments:
            # JSON 解析失败 → 尝试三重解析
            arguments = None
            # 1) 直接 json.loads
            try:
                arguments = json.loads(raw_args)
            except Exception:
                pass
            # 2) 裸标识符修复后 json.loads
            if arguments is None:
                try:
                    fixed = _fix_bare_identifiers(raw_args)
                    arguments = json.loads(fixed)
                except Exception:
                    pass
            # 3) 还是解不了 → 友好错误
            if arguments is None:
                # 尝试再 fix 一次转义引号问题
                try:
                    fixed2 = _fix_bare_identifiers(raw_args).replace("\\", "\\\\")
                    arguments = json.loads(fixed2)
                except Exception:
                    return {"error": (
                        f"tool arguments 解析失败，原始参数：{raw_args[:300]}，"
                        f"请确保 JSON 格式合法（字符串值必须用双引号包裹，如 \"to_agent\": \"总经理\"）"
                    )}

        try:
            arguments = _sanitize_tool_arguments(name, arguments or {})
            # —— 工作流工具拦截：plan.*/spec.*/goal.* → 派发到 run_workflow_tool ——
            _wf_prefix = name.split(".", 1)[0].split("_", 1)[0]
            if _wf_prefix in ("plan", "spec", "goal"):
                return run_workflow_tool(name, arguments or {}, conv_id or 0, agent_id or 0)
            if name in COMMAND_META:
                return run_command(name, **(arguments or {}))
            # —— 外部工具（功能拓展注册，如 MCP 客户端） ——
            # 放在命令之后、插件之前：外部工具名带专属前缀（mcp__），不会与命令冲突。
            try:
                from core.external_tools import owner_of as _ext_owner, dispatch as _ext_dispatch
                if _ext_owner(name):
                    # 传入当前智能体（含 memory_mode 等拓展所需字段），
                    # 否则拓展 call_fn 收到 None，按"未启用"处理导致工具执行失败。
                    _ext_agent = None
                    if agent_id is not None:
                        try:
                            _ext_agent = get_by("agents", agent_id)
                        except Exception:
                            _ext_agent = None
                    return _ext_dispatch(name, arguments or {}, _ext_agent)
            except Exception as e:
                return {"error": f"外部工具分发失败：{type(e).__name__}: {e}"}
            # 插件执行：注入能力参数预设的固定参数（模型不可见、不可改，固定值优先覆盖）
            from core.param_presets import get_fixed_values
            fixed = get_fixed_values("plugin", name)
            if fixed:
                arguments = {**(arguments or {}), **fixed}
            return run_plugin(name, **(arguments or {}))
        except TypeError as e:
            return {"error": f"tool {name} 参数不匹配: {e}，已收到参数: {list((arguments or {}).keys())}，请修正后重试"}
        except Exception as e:
            return {"error": f"tool {name} 执行异常: {e}"}
    finally:
        if backup_token is not None:
            from core.commands import BACKUP_CTX
            BACKUP_CTX.reset(backup_token)


async def _exec_spawn_with_events(tc_id: str, args: dict, out: dict):
    """agent.spawn 专用执行路径（快/慢通道共用）。

    与普通 _execute_tool 的区别：子智能体运行事件（轮次开始 / 工具调用 / 工具完成 /
    收尾提示）经 queue 从 worker 线程实时传出，本协程消费后以 SUB: 行转发前端
    （工具详情「子智能体过程」框实时渲染）。用法：

        out: dict = {}
        async for line in _exec_spawn_with_events(tc_id, args, out):
            yield line
        result = out["result"]

    事件副本同时随 result["_sub_events"] 返回，调用方取出后放 tool 消息
    sub_process 字段落库（前端历史加载恢复）。SUBAGENT_CTX 经 asyncio.to_thread
    的上下文快照传递给 worker 线程，与 smart_search 同机制。
    """
    import queue as _queue

    q: _queue.Queue = _queue.Queue()
    _args = dict(args or {})

    def _worker():
        from core.subagent import run_subagent
        out["result"] = run_subagent(
            name=_args.get("name") or "",
            role=_args.get("role") or "",
            task=_args.get("task") or "",
            commands=_args.get("commands") or [],
            max_rounds=_args.get("max_rounds"),
            event_queue=q,
        )

    task = asyncio.create_task(asyncio.to_thread(_worker))
    # 轮询消费事件队列：事件量小（每工具 2-3 条），0.1s 轮询延迟无感；
    # 先 drain 再查 done，保证 worker 结束前 put 的最后一批事件不丢。
    while True:
        while True:
            try:
                ev = q.get_nowait()
            except _queue.Empty:
                break
            # ⚠️ JSON 行不做 _esc（与 R:/C: 同惯例）
            yield f"SUB:{tc_id}|{json.dumps(ev, ensure_ascii=False)}\n"
        if task.done():
            break
        await asyncio.sleep(0.1)
    # worker 内部的异常经 to_task 传递给 await（兜底返回错误 dict）
    try:
        await task
    except Exception as e:  # noqa: BLE001
        out["result"] = {"ok": False, "error": f"子智能体执行异常：{type(e).__name__}: {e}"}


async def _exec_tool_gated(tc_id: str, name: str, args: dict, out: dict, *,
                           conv_id: int | None = None,
                           agent_id: int | None = None,
                           call_ts: float | None = None) -> Any:
    """带权限闸门的工具执行（快/慢通道共用）：产出需要**先**发给前端的行，
    执行结果写入 out["result"]。

    与直接 asyncio.to_thread(_execute_tool, ...) 的区别只有权限这一层：
      - manual 模式且工具危险 → 先 yield `P:{json}` 确认请求行，阻塞等用户点
        允许 / 拒绝（见 core/permissions.py），拒绝则直接把错误当工具结果返回；
      - 其余模式零额外开销，行为与原路径完全一致。
    agent.spawn 走 _exec_spawn_with_events（子智能体事件 SUB: 行实时转发），
    但确认闸门同样覆盖 —— spawn 本身就是危险操作，子过程内部的危险工具则由
    subagent 自己的事件队列再问一次。

    call_ts：这条工具调用的「发起时刻」（monotonic 秒，广播 C: 事件那一刻记下）。
    注入到工具线程的 TOOL_CALL_TS_CTX / TOOL_CALL_AT_CTX，供 cmd.bg_wait 之类的
    定时工具把「参数流完 → 真正开始执行」这段模型收尾耗时扣除掉。
    """
    out["result"] = None
    from core import permissions
    _ts_tok = _at_tok = None
    if call_ts is not None:
        from core.commands import TOOL_CALL_TS_CTX, TOOL_CALL_AT_CTX
        _ts_tok = TOOL_CALL_TS_CTX.set(call_ts)
        _at_tok = TOOL_CALL_AT_CTX.set(
            datetime.fromtimestamp(time.time() - (time.monotonic() - call_ts)).isoformat())
    try:
        req = permissions.begin_request(name, args, conv_id=conv_id, agent_id=agent_id,
                                        tool_call_id=tc_id)
        if req is not None:
            # ⚠️ JSON 行不做 _esc（与 R:/C: 同惯例）
            yield f"P:{json.dumps(req, ensure_ascii=False)}\n"
            if not await permissions.wait(req["id"]):
                out["result"] = {
                    "error": f"用户拒绝执行：{name}（手动确认模式，本次调用未获授权，"
                             f"请先征得用户同意再重试，或改用其它方式）",
                }
                return
        if name == "agent.spawn":
            _spawn_out: dict = {}
            async for _sl in _exec_spawn_with_events(tc_id, args, _spawn_out):
                yield _sl
            out["result"] = _spawn_out.get("result") or {"ok": False, "error": "子智能体执行异常"}
            return
        out["result"] = await asyncio.to_thread(_execute_tool, name, args,
                                                conv_id=conv_id, tool_call_id=tc_id,
                                                agent_id=agent_id)
    finally:
        if _ts_tok is not None:
            TOOL_CALL_TS_CTX.reset(_ts_tok)
        if _at_tok is not None:
            TOOL_CALL_AT_CTX.reset(_at_tok)


def _extract_spawn_events(result: Any) -> list | None:
    """从 agent.spawn 的 result 中取出运行事件副本（_sub_events）并从 result 剔除。

    调用方把返回值放进 tool 消息的 sub_process 字段落库；返回 None 表示无事件。
    必须在 _truncate_tool_result 之前调用，避免事件进 R: 行 JSON 被截断。
    """
    if isinstance(result, dict) and "_sub_events" in result:
        events = result.pop("_sub_events")
        return events if isinstance(events, list) else None
    return None



def _agent_on_canvas_edges(canvas: dict, agent: dict) -> bool:
    """该智能体在画布上是否有连线（任一入边/出边）——有连线才具备 A2A 交接能力。"""
    node_ids = {n.get("id") for n in canvas.get("nodes", []) if n.get("agent_id") == agent.get("id")}
    if not node_ids:
        return False
    return any(e.get("from_node") in node_ids or e.get("to_node") in node_ids
               for e in canvas.get("edges", []))


def _call_neighbors(canvas: dict, agent: dict) -> tuple[list[dict], list[dict]]:
    """画布上与该智能体有连线（任一方向）且启用的邻居。
    返回 (can_send, can_receive)：call 双向连通 → 收发集合相同，但按方向边拆分展示。
    - can_send: 出边下游 ∪ 入边上游（_agents_connected 任一方向即可 call）
    - can_receive: 入边上游 ∪ 出边下游（同上，对称）"""
    aid = agent.get("id")
    my_nodes = {n.get("id") for n in canvas.get("nodes", []) if n.get("agent_id") == aid}
    if not my_nodes:
        return [], []
    all_agents = {a.get("id"): a for a in (load("agents") or [])}
    nmap = {n.get("id"): n for n in canvas.get("nodes", [])}

    out_ids: set = set()
    in_ids: set = set()
    for e in canvas.get("edges", []):
        if e.get("from_node") in my_nodes:
            tn = nmap.get(e.get("to_node"))
            if tn and tn.get("agent_id") and tn.get("agent_id") != aid:
                out_ids.add(tn.get("agent_id"))
        if e.get("to_node") in my_nodes:
            fn = nmap.get(e.get("from_node"))
            if fn and fn.get("agent_id") and fn.get("agent_id") != aid:
                in_ids.add(fn.get("agent_id"))

    def _peers(ids: set) -> list[dict]:
        peers = []
        for pid in sorted(ids):
            a = all_agents.get(pid)
            if a and a.get("enabled") is not False:
                peers.append(a)
        return peers

    # call 权限 = 任一方向连通（与 _agents_connected 一致）
    both = out_ids | in_ids
    return _peers(both), _peers(both)


def _format_member(a: dict, my_id=None) -> str:
    """精简的集群成员展示：名字（agent_id=X）+ 一行简述（description 或 system_prompt 首句 ≤ 50 字）。"""
    name = a.get("name", "?")
    aid = a.get("id")
    brief = ""
    desc = (a.get("description") or "").strip()
    sp = (a.get("system_prompt") or "").strip().split("\n")[0]
    src = desc or sp
    if src:
        brief = src[:50] + ("…" if len(src) > 50 else "")
    me = "（← 你自己）" if (my_id is not None and aid == my_id) else ""
    disabled = "【已停用，不参与沟通】" if a.get("enabled") is False else ""
    tail = f" — {brief}" if brief else ""
    return f"- {name}（agent_id={aid}）{me}{disabled}{tail}"


def _directed_neighbors(canvas: dict, agent: dict) -> dict:
    """按连线方向分类邻居：
    - mutual:   双向连线（两个方向 edge 都存在）
    - outgoing: 仅你出边指向的（只有 from_agent→对方 的 edge）
    - incoming: 仅对方出边指向你的（只有 对方→from_agent 的 edge）
    以上三类合并即可 call（任一方向连通即双向消息权）。
    """
    aid = agent.get("id")
    my_nodes = {n.get("id") for n in canvas.get("nodes", []) if n.get("agent_id") == aid}
    if not my_nodes:
        return {"mutual": [], "outgoing": [], "incoming": []}
    all_agents = {a.get("id"): a for a in (load("agents") or [])}
    nmap = {n.get("id"): n for n in canvas.get("nodes", [])}

    out_nodes = set()
    in_nodes = set()
    for e in canvas.get("edges", []):
        if e.get("from_node") in my_nodes:
            tn = nmap.get(e.get("to_node"))
            if tn and tn.get("agent_id") and tn.get("agent_id") != aid:
                out_nodes.add(tn.get("agent_id"))
        if e.get("to_node") in my_nodes:
            fn = nmap.get(e.get("from_node"))
            if fn and fn.get("agent_id") and fn.get("agent_id") != aid:
                in_nodes.add(fn.get("agent_id"))

    mutual_ids = out_nodes & in_nodes
    out_only = out_nodes - mutual_ids
    in_only = in_nodes - mutual_ids

    def _peers(ids: set) -> list[dict]:
        peers = []
        for pid in sorted(ids):
            a = all_agents.get(pid)
            if a and a.get("enabled") is not False:
                peers.append(a)
        return peers

    return {
        "mutual": _peers(mutual_ids),
        "outgoing": _peers(out_only),
        "incoming": _peers(in_only),
    }


def _build_cluster_context(canvas: dict, agent: dict) -> tuple[str, dict]:
    """集群对话上下文：按 perception_scope 决定感知范围，精简提示词，清晰区分沟通权限。
    返回 (context_text, {agent_id: name})，后者用于给历史消息加发言者前缀。"""
    all_agents = {a.get("id"): a for a in (load("agents") or [])}
    nodes = canvas.get("nodes", [])
    my_id = agent.get("id")
    perception = agent.get("perception_scope", "link")
    speaker_names: dict[int, str] = {}

    # —— 步骤 1：选感知到的成员 ——
    if perception == "global":
        # 全局感知：画布上所有启用成员
        visible = [all_agents[n.get("agent_id")] for n in nodes if n.get("agent_id") and all_agents.get(n.get("agent_id"))]
        visible = [a for a in visible if a.get("enabled") is not False]
        seen_ids = {a.get("id") for a in visible}
    else:
        # link 感知：仅连线邻居（任一方向）+ 自己
        nd = _directed_neighbors(canvas, agent)
        link_ids = {a.get("id") for a in nd["mutual"] + nd["outgoing"] + nd["incoming"]}
        seen_ids = link_ids | {my_id}
        visible = [a for a in all_agents.values() if a.get("id") in seen_ids]

    # 自己单独处理（始终感知自己）
    me = all_agents.get(my_id)
    if me and me not in visible:
        visible = [me] + visible

    # 去重 + 保持顺序（画布 nodes 顺序，self 在前）
    ordered = []
    added_ids = set()
    if me:
        ordered.append(me)
        added_ids.add(my_id)
    for n in nodes:
        aid = n.get("agent_id")
        if aid in seen_ids and aid not in added_ids:
            a = all_agents.get(aid)
            if a:
                ordered.append(a)
                added_ids.add(aid)
            elif aid not in added_ids:
                # 补一个占位 agent
                ordered.append({"id": aid, "name": f"?{aid}"})
                added_ids.add(aid)

    for a in ordered:
        speaker_names[a.get("id")] = a.get("name", "?")

    # —— 步骤 2：沟通权限（基于全部连线，不管感知范围）——
    nd = _directed_neighbors(canvas, agent)
    bidirectional = nd["mutual"]                    # 双向连线（A→B + B→A 都存在）
    outgoing = nd["outgoing"]                       # 仅我有出边指向对方（A→B 只有这一条）
    incoming = nd["incoming"]                       # 仅对方有出边指向我（B→A 只有这一条）
    # 我能主动发 call 的：双向 + 仅出边指向的
    can_initiate = bidirectional + outgoing
    link_ids = {a.get("id") for a in bidirectional + outgoing + incoming}
    # 画布上的全部 agent（含已停用）
    all_on_canvas = {all_agents[n.get("agent_id")].get("id"): all_agents[n.get("agent_id")]
                     for n in nodes if n.get("agent_id") and all_agents.get(n.get("agent_id"))}

    # 不可 call 但在画布上可见（global 模式）或完全不可见（link 模式）
    not_linked_visible = []  # global 模式：画布上可见但无连线 → 不能 call
    invisible = []           # link 模式：画布上存在但不可见（无连线）→ 只存在于画布上但你看不到
    if perception == "global":
        invisible = []
        not_linked_visible = [a for a in all_on_canvas.values()
                              if a.get("id") != my_id and a.get("enabled") is not False
                              and a.get("id") not in link_ids]
    else:
        invisible = [a for a in all_on_canvas.values()
                     if a.get("id") != my_id and a.get("enabled") is not False
                     and a.get("id") not in seen_ids]
        not_linked_visible = []

    # —— 步骤 3：组装精简提示词 ——
    scope_label = "仅连线邻居" if perception == "link" else "画布全体"
    member_lines = [_format_member(a, my_id) for a in ordered]

    bidir_names = [a.get("name") for a in bidirectional]
    out_names = [a.get("name") for a in outgoing]
    in_names = [a.get("name") for a in incoming]

    parts = [
        f"你正在画布「{canvas.get('name')}」中以集群模式工作，当前感知范围：{scope_label}。",
        f"画布共 {len(nodes)} 个智能体，你当前可感知 {len(ordered)} 个。",
        "【你可感知的成员】\n" + ("\n".join(member_lines) if member_lines else "- （画布暂无成员）"),
    ]

    # 沟通权限（核心：严格按连线方向区分）
    if link_ids:
        disc_lines = []
        if bidir_names:
            disc_lines.append(
                f"- 双向沟通（既有你→对方也有对方→你，发送消息权限双向，可互相发消息）："
                f"{', '.join(bidir_names)}"
            )
        if out_names:
            disc_lines.append(
                f"- 单向出边（仅你→对方，你可主动发 cluster.send_message 给对方，但对方不能主动发你，"
                f"对方只能等你发消息后回复）：{', '.join(out_names)}"
            )
        if in_names:
            disc_lines.append(
                f"- 单向入边（仅对方→你，你**不能**主动发 cluster.send_message 给对方，"
                f"只能等对方发消息过来后再回复）：{', '.join(in_names)}"
            )
        names_can_initiate = [a.get("name") for a in can_initiate]
        parts.append(
            "【cluster.send_message 权限（to_agent 只能填以下列出的名字或 agent_id）】\n"
            + "\n".join(disc_lines)
            + (f"\n→ 你可**主动发起** call 的成员：{', '.join(names_can_initiate) or '（无）'}")
        )
    else:
        parts.append("【cluster.send_message 权限】你在画布上没有任何连线，无法与其他成员消息。")

    # —— 协作沟通（仅 cluster.send_message 工具，不再暴露正文 @提及 快捷通道 ——
    #    原因：@提及 会被自动并入 cluster.send_message 队列，与显式调用混用导致 message 字段
    #    承载整段回复，破坏 "call=结构化咨询 / 正文=给用户的回复" 的语义边界）——
    if link_ids:
        parts.append(
            "【协作沟通（cluster.send_message）】与邻居协作/咨询/澄清 → 直接调用 cluster.send_message(to_agent, message)，"
            "message 字段只写要发给对方的核心问题/信息，不要把整段回复都塞进去。"
            "对方也可用 cluster.send_message 回复你，支持往返多轮。"
            "打招呼/寒暄/用户直接问你简单问题 → 直接输出文字回复，不要调用 cluster.send_message。"
        )
        exec_mode_for_prompt = (canvas or {}).get("execution_mode", "serial")
        if exec_mode_for_prompt != "parallel":
            parts.append(
                "【执行模式：串行】单线接力，一次只与一个成员沟通：\n"
                "- 你调用 cluster.send_message 给下游成员 → 消息立即发送成功，**你本轮随即停止运行**（发送即停），由对方接手处理；不会阻塞等待对方回信；\n"
                "- 对方若需继续转交其他成员（形成 A→B→C 传递链），由接力机制逐级推进；\n"
                "- 你若是被其他成员的消息唤起 → 直接处理其诉求；需要回复对方时同样用 cluster.send_message(to_agent=对方, message=...)；\n"
                "- 每轮只能给一个成员发消息；需要联系多人时，等对方回信唤起你后再发下一位。"
            )
        else:
            parts.append(
                "【执行模式：并行】多条消息并发发送，所有成员同时运行：\n"
                "- cluster.send_message 发送后立即返回发送状态，可在同一轮给多个成员发消息；\n"
                "- 接收方会并发启动运行，各自独立处理自己的分工区域；\n"
                "- 发送完消息后你可以自由选择：如果自己还有分工区域需要处理（如代码审查、运行测试、检查配置等），"
                "可以继续调用工具执行；如果你的部分已完成、只需等待接收方产出，也可以直接输出总结结束运行——"
                "接收方会在后台继续运行，你结束后系统会把他们的输出继续展示给用户；\n"
                "- 不建议你发送完消息后仅做汇报/规划/分工就结束——如果确实没有其他事可做，结束也完全可以。"
            )

    # 不可 call 的（global 模式可见但不能 call / link 模式不可见）
    if perception == "global" and not_linked_visible:
        names = ", ".join(a.get("name") for a in not_linked_visible)
        parts.append(
            f"【画布上存在但与你无连线（可看到但不能 call）】{names}"
        )
    elif perception == "link" and invisible:
        names = ", ".join(a.get("name") for a in invisible)
        parts.append(
            f"【画布上存在但你不可感知（无连线）】{names}"
        )

    # 对话历史里带 [名字] 前缀（程序自动添加，标识发言者）
    parts.append(
        "对话历史里带 [成员名] 前缀的发言来自对应成员——该前缀由系统自动添加，仅用于标识发言者身份。"
        "你回复时**禁止**在正文开头自行添加 [角色名] 之类的前缀（如 [游戏项目总经理]），"
        "直接输出回复正文即可，系统会自动标注你的身份。"
        "不要声称无法感知其他智能体。"
    )

    # —— A2A 协议说明 ——
    if _agent_on_canvas_edges(canvas, agent):
        if A2A_HANDOFF_ENABLED:
            parts.append(
                "【A2A 协议】你可用两类沟通工具：\n"
                "· cluster.send_message — 多轮沟通/咨询（kind=message）：向连线成员提问、澄清、共同推敲；"
                "对方可 call 回你往返。按需直接调用。\n"
                "· cluster.handoff — 成果移交（kind=handoff）：有明确成果需下游接力时使用；"
                "用户直接向你提问时不要调用。\n"
                "规则：打招呼/寒暄/用户直接问你简单问题 → 直接输出文字回复用户，不要调用沟通工具。"
            )
        else:
            parts.append(
                "【cluster.send_message 使用说明】成果移交协议已暂时停用，你拥有 cluster.send_message 工具：\n"
                "向连线成员提问、澄清、共同推敲任务时，直接调用 cluster.send_message(to_agent, message)；"
                "对方也可用它回复你，支持往返多轮。\n"
                "打招呼/寒暄/用户直接问你简单问题 → 直接输出文字回复用户，不要调用沟通工具。"
            )
    else:
        parts.append(
            "【沟通权限】你在当前画布上没有连线，无法使用 cluster.send_message。"
        )
    return "\n".join(p for p in parts if p), speaker_names




async def agent_reply(conversation_id: int, agent: dict, user_input: str, mode: str = "independent", canvas: dict | None = None, turn: dict | None = None, workdir: str | None = None, run_session=None):
    """让智能体回复，以 async generator 输出；最终结果会自动入库。
    链首调用创建本轮 A2A turn（visited/handoffs 等共享状态），递归接力时复用传入的 turn。
    workdir：会话级工作区（send 时刻的快照），优先于画布工作区。
    run_session：run_registry.RunSession（顶层 pump 传入），把 spawn 的子任务登记到 session.child_tasks，
    让 run_registry.stop 按 agent_id 精确接管停止。"""
    if workdir:
        # 浅拷贝覆盖：不污染 store 画布对象；下游递归会继续透传这份 canvas
        canvas = {**(canvas or {}), "workdir": workdir}
    is_relay = turn is not None
    if turn is None:
        turn = {
            "visited": set(), "handoffs": [], "calls": [], "call_count": 0,
            "skip_auto_ids": set(), "relayed": 0,
            "current_agent_id": agent.get("id"),
            "all_agents": {a.get("id"): a for a in (load("agents") or [])},
            "canvas": canvas,
            "reply_to_msg_id": None, "reply_to_from": None,
            "relay_depth": 0,   # 防递归爆炸：只有链首能触发 relay
            "_child_tasks": set(),  # 共享的后台 receiver 任务池（根退出时统一取消）
            "_locked_exec_mode": (canvas or {}).get("execution_mode", "serial"),  # 运行时锁定：会话开始后不可切换
            "_run_session": run_session,  # RunSession 引用：让所有 spawn 的子任务登记到 session.child_tasks
        }
    else:
        turn["relay_depth"] = turn.get("relay_depth", 0) + 1
        if turn["relay_depth"] > A2A_MAX_RELAY_DEPTH:
            # 超过最大接力深度直接退出递归，防止 A→B→A→B 无限往返
            return
    turn["current_agent_id"] = agent.get("id")
    token = TURN_CTX.set(turn)
    _stop_event = threading.Event()
    _stop_token = set_stop_event(_stop_event)

    # —— 注入 WORKDIR_CTX：画布有 workdir 则优先使用，否则让 commands.py 回落到 settings.default_workdir ——
    _workdir = (canvas or {}).get("workdir") if canvas else None
    _wd_probe = None  # (ok: bool, note: str)
    _wd_token = None
    if _workdir:
        try:
            os.makedirs(_workdir, exist_ok=True)
        except Exception as e:
            _wd_probe = (False, f"目录创建失败: {e}")
        if os.path.isdir(_workdir):
            # 宽容的写权限探测（Windows 文件锁容忍）：
            # - 即使 probe 文件因偶发 PermissionError 写失败，仍然设置 WORKDIR_CTX
            #   让智能体工具能正常解析路径——实际写文件时文件被锁定的概率很低；
            # - probe 失败只作为 system prompt 里的⚠️ 提示，不阻断整个会话。
            import uuid
            probe_ok = False
            probe_note = ""
            for _attempt in range(2):  # 最多重试 2 次不同文件名
                try:
                    probe_file = os.path.join(_workdir, f".write_probe_{uuid.uuid4().hex[:8]}.tmp")
                    with open(probe_file, "w", encoding="utf-8") as pf:
                        pf.write("ok")
                    os.remove(probe_file)
                    probe_ok = True
                    break
                except Exception as e:
                    probe_note = f"{type(e).__name__}: {e}"
                    time.sleep(0.02)  # 短暂退让再试一次
            _wd_token = WORKDIR_CTX.set(_workdir)
            if probe_ok:
                _wd_probe = (True, "")
            else:
                # 探测失败但仍然设置 CTX——让工具至少能解析路径
                _wd_probe = (False, f"写权限探测失败（可能 Windows 临时文件锁）：{probe_note}")
        else:
            _wd_token = None
    else:
        _wd_token = None

    # 把 probe 结果传递给 _system_prompt（通过 turn 共享上下文，不污染 canvas/store）
    turn["_wd_probe"] = _wd_probe

    # —— 并行模式下的模型分配：每个 agent 占用一个不同的模型槽 ——
    cur_task = asyncio.current_task()
    owner_tag = f"{conversation_id}|{agent.get('id')}|{id(cur_task)}"
    # 接口解析统一走 core.model_interfaces：未指定接口的智能体跟随设置页的默认接口
    interface = resolve_interface(agent.get("interface_id"))
    try:
        selected_model = await _occupy_model(agent, interface, owner_tag, canvas)
    except Exception:
        selected_model = agent.get("model") or interface.get("default_model") or "gpt-4o-mini"
    turn["_model"] = selected_model
    turn["_model_interface"] = interface

    # 注入智能搜索子智能体上下文：agent.smart_search 命令在 worker 线程执行时，
    # 会读到本智能体当前选定的接口/模型，从而复用同一模型进行搜索。
    _ss_token = SMART_SEARCH_CTX.set({"interface": interface, "model": selected_model})

    # 注入派生子智能体上下文：agent.spawn 命令读取当前接口/模型 + 本智能体命令/插件白名单
    # + 工具调用最大轮数（agent.max_tool_rounds > 全局 settings > 默认 50，作为子智能体
    # 未显式指定 max_rounds 时的默认轮次），用于限定子智能体可配置的能力范围与运行预算。
    _spawn_token = SUBAGENT_CTX.set({
        "interface": interface, "model": selected_model,
        "commands": agent.get("commands") or [],
        "plugins": agent.get("plugins") or [],
        "max_tool_rounds": _max_tool_rounds(agent),
        # 会话 id：子智能体里的权限确认请求挂到本会话，点「停止」时一并取消
        "conv_id": conversation_id,
    })

    try:
        try:
            async for line in _agent_reply_inner(conversation_id, agent, user_input, mode, canvas, turn, is_relay):
                yield _tag_stream_line(line, agent.get("id"))
        except Exception as e:
            # 兜底：_agent_reply_inner 里如果有漏网异常（非 chat 层，比如 upsert 失败），
            # 也要把错误传出去 + DONE，保证 SSE 流正常结束
            import traceback as _tb
            print(f"[agent_runtime] _agent_reply_inner 漏网异常: {e}\n{_tb.format_exc()}", flush=True)
            yield _tag_stream_line(f"E:❌ 运行时异常：{e}\n", agent.get("id"))
            yield "DONE\n"
    finally:
        _stop_event.set()
        reset_stop_event(_stop_token)
        TURN_CTX.reset(token)
        SMART_SEARCH_CTX.reset(_ss_token)
        SUBAGENT_CTX.reset(_spawn_token)
        if _wd_token is not None:
            WORKDIR_CTX.reset(_wd_token)
        # 释放本 agent 占用的所有模型槽
        _release_all_for_owner(owner_tag)
        # 根调用（非接力段）：客户端断连 / 点停止 / 异常退出时，统一取消本轮 spawn 的
        # 所有后台 receiver 任务，避免"前端已显示运行完毕、后台仍在跑 LLM/工具"的泄漏。
        # 正常完成时这些任务均已 done()，cancel 是 no-op；接力段的子任务与根共享同一
        # turn["_child_tasks"] 集合（dict 浅拷贝共享同一 set 对象），一并被取消。
        # 例外：串行"发送即停"下发送方主动结束运行、接收方需继续独立运行（keepalive），
        #       此时不取消——下游任务完成由 run_registry 统一收尾 / 画布停止按钮取消。
        if not is_relay and not turn.get("_keep_children_alive"):
            _cancel_pending_child_tasks(turn)


async def _agent_reply_inner(conversation_id: int, agent: dict, user_input: str, mode: str, canvas: dict | None, turn: dict, is_relay: bool = False):
    # 运行期共享对象：同会话并发运行读写同一份 dict，避免 get_by deepcopy 互相覆盖
    conv = run_registry.live_conv(conversation_id)
    # 记录初始消息数，用于 final upsert 时把内存中累积但未落库的 tool entries 合并进去
    _conv_initial_len = len(conv.get("messages", []))

    # 会话所绑画布只对该画布上的智能体生效：这次发言的智能体不是该画布节点 → 这一轮按独立
    # 对话跑，不注入该画布的集群上下文 / 规章制度（提示词里不出现别的画布的任何信息）。
    # 只保留工作区与串并行设置——工作区是会话级产出目录，与画布归属无关。
    # 放在工具构建之前：集群工具 / 接力 / 发言者前缀都随有效画布一起关掉。
    _orig_canvas = canvas
    if mode == "linked" and canvas and not canvas_has_agent(canvas, agent.get("id")):
        canvas = canvas_scope(canvas, agent.get("id"))
        mode = "independent"
        # 本轮 turn 里记的画布同步收窄，避免后续 a2a 辅助函数按原画布去找集群成员
        if not is_relay and isinstance(turn, dict) and "canvas" in turn:
            turn["canvas"] = canvas

    # 选定模型 + 接口：由 agent_reply 入口统一分配好存进 turn（并行模式下可能挑了
    # default_model 之外的槽；串行模式直接等于 agent.model 或 interface.default_model）
    interface = turn.get("_model_interface") or resolve_interface(agent.get("interface_id"))
    model = turn.get("_model") or agent.get("model") or interface.get("default_model") or "gpt-4o-mini"

    # 可用 tools（linked 集群模式下，仅画布上有连线的智能体注入 call 发送消息工具；
    # handoff 工具仅在 A2A 成果移交协议启用时注入）
    tools = _agent_tools(agent)
    has_edges = False
    if mode == "linked" and canvas:
        has_edges = _agent_on_canvas_edges(canvas, agent)
        if has_edges and not any(t["function"]["name"] == "cluster.send_message" for t in tools):
            tools.append(CALL_TOOL)
        if has_edges and A2A_HANDOFF_ENABLED and not any(t["function"]["name"] == "cluster.handoff" for t in tools):
            from core.a2a import HANDOFF_TOOL
            tools.append(HANDOFF_TOOL)

    # —— 工作流模式：plan/spec/goal 注入专属工具 + 加载状态 ——
    _wf_mode = agent.get("workflow_mode", "none")
    _wf = {}
    if _wf_mode in ("plan", "spec", "goal"):
        # 追加工作流工具 schema（不会与已有工具重名，plan.* / spec.* / goal.* 命名空间隔离）
        tools.extend(workflow_tools_for(_wf_mode))
        _wf = load_workflow(conversation_id, agent.get("id", 0), _wf_mode)

    # 构建历史
    messages = []
    cluster_context = ""
    speaker_names: dict[int, str] = {}
    if mode == "linked" and canvas:
        cluster_context, speaker_names = _build_cluster_context(canvas, agent)
    _wd_probe = turn.get("_wd_probe") if turn else None
    system_prompt_base = _system_prompt(agent, tools, cluster_context, canvas.get("id") if canvas else None, canvas, _wd_probe)
    # 保存不带工作流 preamble 的核心 prompt（每轮刷新 preamble 时复用）
    _system_prompt_core = system_prompt_base
    # —— 历史上下文压缩：达到压缩线（模型窗口×阈值）时，先把较早历史压成摘要再组装 ——
    # 压缩是智能体级的：不改写共享 conv.messages，只写 conv.agent_compactions[agent_id]
    # （{summary_msg, split}），该智能体视图 = [自己的摘要] + messages[split:]；
    # 任何异常都不阻断本轮对话
    from core.ctx_compress import maybe_compress, agent_view
    _init_cinfo = await maybe_compress(conv, agent, interface, model, system_prompt_base)
    if _init_cinfo:
        # 组装阶段已压缩：实时通知前端补写 conv.agent_compactions，让遮挡摘要卡片在流式
        # 一开始就显示（streaming 期间 refreshConv 提前返回，前端不会自动拉取到最新状态）
        yield (f"CX:{json.dumps({'agent_id': agent.get('id'),
                                 'entry': _init_cinfo['entry']}, ensure_ascii=False)}\n")
    if _wf_mode in ("plan", "spec", "goal") and _wf:
        system_prompt_base += workflow_preamble(_wf_mode, _wf)
    messages.append({"role": "system", "content": system_prompt_base})
    # 历史配对防护：只回灌「assistant.tool_calls 之后紧跟的 tool 结果」。
    # 旧会话可能留下没有 assistant.tool_calls 的孤立 tool 消息（快通道旧缺陷 / 手工删改），
    # 这类消息不能进入 LLM 上下文，否则模型会看到“工具已执行但自己没发过调用”的假历史。
    for entry in _build_history_entries(agent_view(conv, agent.get("id"), _orig_canvas),
                                        mode, speaker_names, agent.get("id")):
        messages.append(entry)
    messages.append({"role": "user", "content": user_input})
    # 本轮用户消息的引用：快通道在其末尾动态附加 <continue> 续跑提示（仅本次请求的
    # 内存 messages，不写入 conv）；进入慢通道时用它把提示动态剔除。
    user_msg_ref = messages[-1]

    # 用户消息由 send 端点落库（conversations.py：start 前 append + upsert，运行基底快照即含用户消息），
    # agent_reply 不再落链首用户消息，避免双份。
    # 例外：接力段的 A2A 输入是协议文本，send 端点不经手 → 仍需这里落库以保留历史。
    if is_relay:
        conv.setdefault("messages", []).append({
            "role": "user", "content": user_input, "ts": datetime.utcnow().isoformat(),
            "to_agent_id": agent.get("id"), "a2a_input": True,
        })
        await upsert_async("conversations", conv)

    final_text_parts = []
    tool_history = []  # 本轮执行的工具列表（用于入库 assistant message 的 tool_calls 字段）

    max_tool_rounds = _max_tool_rounds(agent)
    # 循环是否经"正常采纳/完成"退出（用于区分预算耗尽兜底退出，避免误发上限提醒）
    _stopped_normally = False

    def _emit_notice(text: str, kind: str) -> None:
        """登记一条对话区可见提醒（对应前端 N: 行），并写入 conv.messages 落库。

        区别于进推理区的 RN: 行、区别于报错 E: 行；刷新会话后提醒仍可见。
        kind: round_limit（轮次上限）/ retry_limit（修正次数上限）/ tool_loop（死循环中止）。
        """
        entry = {
            "role": "assistant",
            "content": text,
            "ts": datetime.utcnow().isoformat(),
            "agent_id": agent.get("id"),
            "notice": kind,
        }
        conv.setdefault("messages", []).append(entry)
        messages.append({"role": "assistant", "content": text, "notice": kind})
    assistant_reasoning = ""  # 让循环外可访问
    _last_assistant_text = ""  # 让循环外可访问

    # ===== 接收方独立运行桥接 =====
    # 接收方 asyncio task 边运行边把输出行直接 push 到父 session 的事件缓冲，
    # 前端实时看到接收方输出（即使父 pump 已结束也不丢失）。
    async def _push_agent_to_queue(cid, tgt, inp_text, m, c, child_turn):
        """接收方 agent_reply 包装：把接收方每一行直接 push 到父 session 事件缓冲。
        过滤嵌套 agent_reply 的 DONE 行——它是内部结束标记，前端 DONE 只由顶层流 yield 一次。
        被 run_registry.stop 按 agent 精确取消时补 STOP 行：前端据此闭合接收方
        流式消息（+[已停止] 标记），停止按钮立即恢复「发送」。"""
        parent_session = child_turn.get("_run_session") if child_turn else None
        try:
            async for line in agent_reply(cid, tgt, inp_text, m, c, child_turn):
                if line.strip() == "DONE":
                    continue
                if parent_session is not None:
                    parent_session.push(line)
        except asyncio.CancelledError:
            # 精确停止该接收方（POST /stop {agent_id}）→ 补 STOP 收尾（不 re-raise，
            # child task 以正常完成结算，_on_session_children_done 照常触发补 DONE）
            if parent_session is not None:
                parent_session.push("STOP\n")
        except Exception as e:
            err_line = _tag_stream_line(
                f"RN:（接收方 {tgt.get('name', '?')} 异常：{e}）\n", tgt.get("id"))
            if parent_session is not None:
                parent_session.push(err_line)
        finally:
            # 接收方运行结束（正常完成/异常/被精确停止）→ 通知前端立即摘掉该节点高亮。
            # 接收方的 DONE 行已被过滤（前端会话级 DONE 只由顶层流发一次），若不单独
            # 通知，已停止运行的接收方节点会一直保持 speaking 高亮直到整轮结束。
            if parent_session is not None and tgt.get("id") is not None:
                parent_session.push(f"SPK_DONE:{tgt.get('id')}\n")

    async def _drain_calls_now():
        """并行模式专用：立即消费本智能体排队的 cluster.send_message 并当场 spawn 接收方，
        不等本轮结束的接力阶段（否则 A 长时间跑工具时，空闲的 B 迟迟无法开始）。
        串行模式不调用本函数（保持"发送即停 → 本轮结束 spawn"语义）。
        复用 collect_call_targets 的预算/单对熔断，排队的消息消费后接力阶段不会再重复 spawn。"""
        for target, d in collect_call_targets(turn, agent):
            env = build_call_envelope(conversation_id, agent, target, d)
            fresh = run_registry.live_conv(conversation_id) or conv
            fresh.setdefault("messages", []).append({
                "role": "a2a", "envelope": env, "ts": datetime.utcnow().isoformat(),
            })
            await upsert_async("conversations", fresh)
            yield f"SPEAK:{target.get('id')}\n"
            yield f"A2A:{json.dumps(env, ensure_ascii=False)}\n"
            child_turn = dict(turn)
            child_turn["reply_to_msg_id"] = env.get("message_id")
            child_turn["reply_to_from"] = agent.get("id")
            task = asyncio.create_task(_push_agent_to_queue(
                conversation_id, target, render_envelope(env),
                "linked", canvas, child_turn,
            ))
            _register_child_task(turn, task, turn.get("_run_session"), target.get("id"))
            # 接收方独立运行，发送方不等待；标记 keepalive 避免根 finally 取消下游
            turn["_keep_children_alive"] = True

    # ===== 分层自适应路由：默认快通道 =====
    # 非 linked 模式一律从快通道开始（把 <continue> 续跑提示动态附加到当前用户消息）；
    # 输出检测到 <continue>、意外触发工具调用或上游错误时自动降级/切换慢通道。
    # linked 集群模式涉及 A2A 接力/移交，保持直接走慢通道。
    intent_route = "complex" if mode == "linked" else "simple"

    # —— 快通道：简单问答，单次推理直接返回 ——
    if intent_route == "simple":
        # 快通道：续跑提示动态附加到本轮用户消息末尾（不放进 system prompt；
        # 落库的用户消息保持原始输入，历史里永远看不到这段提示）
        user_msg_ref["content"] = user_input + _CONTINUE_HINT
        # 确认日志：在 backend.log 可直接核实提示已动态注入（慢通道/linked 模式无此行）
        print(f"[runtime] 快通道注入续跑标记到用户消息: user_len={len(user_input)}, "
              f"hint_attached={user_msg_ref['content'].endswith(_CONTINUE_HINT)}")
        # 快通道可以选择不注入 tools（模型就不会输出 tool_calls）
        fast_tools = None if FAST_PATH_NO_TOOLS else (tools or None)
        fast_tool_choice = "none" if FAST_PATH_NO_TOOLS else "auto"

        fast_content_parts = []
        fast_reasoning_parts = []
        fast_tool_calls = []
        fast_invalid_calls = []   # 快通道实时检测到的非法工具调用（降级到慢通道纠错）
        _fast_upstream_error = False
        fast_text_scan = _ContinueScanner()
        fast_reason_scan = _ContinueScanner()
        fast_name_scan = _NamePrefixScanner(agent.get("name"))
        _fast_td = _TDEmitter()   # TD: 参数广播节流器（大参数防 O(n²) 广播拖垮事件循环）

        try:
            async for kind, payload in chat(interface, model, messages, stream=True,
                                             tools=fast_tools, tool_choice=fast_tool_choice, reasoning_level=agent.get("reasoning_level", "off")):
                if kind == "text":
                    _delta = fast_name_scan.feed(fast_text_scan.feed(payload))
                    if _delta:
                        fast_content_parts.append(_delta)
                        yield f"T:{_esc(_delta)}\n"
                elif kind == "reasoning":
                    _delta = fast_reason_scan.feed(payload)
                    if _delta:
                        fast_reasoning_parts.append(_delta)
                        yield f"RN:{_esc(_delta)}\n"
                elif kind == "tool_call_start":
                    # 名称已确定，参数仍在流式 → 前端立刻显示"正在调用: xxx"
                    _fast_td.reset()
                    yield f"TS:{payload.get('name') or ''}\n"
                elif kind == "tool_args_delta":
                    # 参数增量实时广播 → 前端流式显示正在接收的参数内容（TD: 通道）
                    # 节流 + 尾部窗口：大参数（file.write 大文件）时防止全量 O(n²) 广播
                    _acc = payload.get("accumulated", "")
                    _td_line = _fast_td.build(_acc)
                    if _td_line:
                        yield _td_line
                elif kind == "tool_call":
                    # 快通道意外遇到 tool_call（模型忽略了 tool_choice=none）→ 降级到慢通道
                    fast_tool_calls.append(payload)
                    _mark_tool_call(payload["id"])   # 记发起时刻（供 cmd.bg_wait 精确计时）
                    yield f"C:{payload['id']}|{payload['name']}|{json.dumps(payload['arguments'], ensure_ascii=False)}\n"
                elif kind == "tool_call_invalid":
                    # 实时检测：工具调用格式错误 → 收集并标记降级到慢通道纠错
                    fast_invalid_calls.append(payload)
                    yield f"RN:⚠️ 实时检测：工具 {payload.get('name') or '?'} 参数非法 —— {payload.get('reason', '')[:200]}\n"
                elif kind == "error":
                    # 快通道上游 400 → 降级到慢通道重试（慢通道 payload 不同：传了 tools）
                    _err_body = payload.get("detail", "")[:200]
                    yield f"RN:⚠️ 快通道上游 HTTP {payload.get('status')}：{_err_body}，尝试降级到慢通道\n"
                    if payload.get("payload_diag"):
                        yield f"RN:【快通道诊断】{payload['payload_diag'][:800]}\n"
                    _fast_upstream_error = True
        except ModelRepetitionError as _rep:
            # 快通道检测到重复循环 → 降级到慢通道重试（慢通道有多轮循环 + 纠错机制）
            yield f"RN:⚠️ 快通道模型输出重复循环（连续重复 {_rep.repeat_count} 句），降级到慢通道重试\n"
            _fast_upstream_error = True
        except Exception as e:
            err_msg = f"❌ LLM 调用失败：{e}"
            yield f"E:{err_msg}\n"
            # 入库错误记录，给用户一个交代
            conv["messages"].append({"role": "assistant", "content": err_msg, "ts": datetime.utcnow().isoformat(),
                                      "agent_id": agent.get("id"), "error": True})
            await upsert_async("conversations", conv)
            yield "DONE\n"
            return

        fast_content_parts.append(fast_text_scan.close())
        fast_reasoning_parts.append(fast_reason_scan.close())
        _fast_tail = fast_name_scan.feed("") + fast_name_scan.close()
        if _fast_tail:
            fast_content_parts.append(_fast_tail)
            yield f"T:{_esc(_fast_tail)}\n"
        fast_text = strip_self_name_prefix(strip_continue("".join(fast_content_parts)), agent.get("name"))
        assistant_reasoning = strip_continue("".join(fast_reasoning_parts).strip())

        if fast_tool_calls:
            # 降级：把刚收到的 tool_call 当作慢通道第一轮的开始，执行后继续循环
            _last_assistant_text = fast_text
            # 快通道事件里的 tool_call 是 {id,name,arguments}，而入库/回灌必须用
            # OpenAI 的 {id,type,function:{name,arguments}}；不转换会导致下一轮
            # 历史校验丢弃 tool_calls，留下孤立 tool 结果。
            fast_tool_calls_stored: list[dict] = []
            for _fc_i, _fc in enumerate(fast_tool_calls):
                _fc_id = _fc.get("id") or f"call_fast_{_fc_i}"
                _fc["id"] = _fc_id
                _fc_args = _fc.get("arguments")
                if not isinstance(_fc_args, str):
                    try:
                        _fc_args = json.dumps(_fc_args if _fc_args is not None else {},
                                              ensure_ascii=False)
                    except Exception:
                        _fc_args = "{}"
                fast_tool_calls_stored.append({
                    "id": _fc_id,
                    "type": "function",
                    "function": {
                        "name": _fc.get("name") or "",
                        "arguments": _fc_args,
                    },
                })
            assistant_msg_fast: dict = {"role": "assistant", "content": fast_text,
                                         "tool_calls": fast_tool_calls_stored,
                                         "ts": datetime.utcnow().isoformat()}
            if assistant_reasoning:
                assistant_msg_fast["reasoning"] = assistant_reasoning
            messages.append(assistant_msg_fast)
            # 快通道降级执行工具时，assistant 也必须落库；否则下面的 tool 结果会变成
            # 「只有 tool_call_id、没有 assistant.tool_calls」的孤立记录，污染后续上下文。
            conv["messages"].append({**assistant_msg_fast, "agent_id": agent.get("id")})
            # 执行这些 tool_calls
            _fast_img_followups: list[dict] = []
            for tc in fast_tool_calls:
                try:
                    args = json.loads(tc.get("arguments", "{}")) if isinstance(tc.get("arguments"), str) else (tc.get("arguments") or {})
                except Exception:
                    args = {}
                # 权限闸门 + 执行（manual 模式先发 P: 确认行，spawn 走 SUB: 事件流）
                _gated_out: dict = {}
                try:
                    async for _gl in _exec_tool_gated(tc["id"], tc["name"], args, _gated_out,
                                                      conv_id=conversation_id,
                                                      agent_id=agent.get("id"),
                                                      call_ts=_TC_CALL_MONO.pop(tc["id"], None)):
                        yield _gl
                    result = _gated_out.get("result") or {"ok": False, "error": "工具执行异常"}
                except Exception as _te:
                    logger.exception("[agent_runtime][fast] 工具执行异常 tc=%s name=%s", tc.get("id"), tc["name"])
                    result = {"error": f"工具执行异常: {type(_te).__name__}: {_te}"}
                # 子智能体运行事件副本 → 落库字段（须在 truncate 前取出，避免进 R: JSON 被截断）
                _spawn_events = _extract_spawn_events(result)
                # 先判断是不是图片：一次调用同时给 truncate 和 followup 用，避免重复 I/O
                img_followup = _build_image_followup(result)
                result_str = _truncate_tool_result(result, is_image=(img_followup is not None))
                tool_msg = {"role": "tool", "tool_call_id": tc["id"], "content": result_str}
                messages.append(tool_msg)
                if img_followup:
                    _fast_img_followups.append(img_followup)
                # 提取图片引用（供前端缩略图渲染，不受 truncate 影响）
                img_refs = _extract_image_refs(result)
                tool_entry = {**tool_msg, "ts": datetime.utcnow().isoformat()}
                if img_refs:
                    tool_entry["images"] = img_refs
                if _spawn_events:
                    tool_entry["sub_process"] = _spawn_events
                conv["messages"].append(tool_entry)
                # ⚠️ JSON 行（R:/I:/C:/A2A:）都不做 _esc——json.dumps 自己转义引号/反斜杠/换行，
                #    直接嵌 f-string 即可；只有纯文本行（T:/RN:）才需要 _esc 防止破坏行分隔。
                yield f"R:{tc['id']}|{result_str}\n"
                if img_refs:
                    yield f"I:{tc['id']}|{json.dumps(img_refs, ensure_ascii=False)}\n"
                tool_history.append({"name": tc["name"], "args": args, "result": result})
            # 所有 tool 结果已追加完毕，再统一追加图片 followup，避免在 tool 结果之间插入 user 消息
            # 破坏 "assistant.tool_calls 后必须连续 tool 消息" 的契约（DeepSeek 等严格校验会 400）
            messages.extend(_fast_img_followups)
            # 并行模式：本轮快通道若发送了 cluster.send_message，立即 spawn 接收方（不等本轮结束）
            if turn.get("_locked_exec_mode", "serial") == "parallel" and turn.get("calls"):
                async for _line in _drain_calls_now():
                    yield _line
            # 进入慢通道循环
        else:
            if _fast_upstream_error:
                # 快通道上游 400 → 直接降级到慢通道循环（不存空 assistant 消息）
                # 慢通道会重新调用 LLM，且带上 tools —— payload 不同，有可能成功
                yield "RN:（快通道上游错误，降级到慢通道重试）\n"
            elif fast_invalid_calls:
                # 快通道检测到非法工具调用 → 降级到慢通道，注入纠错反馈让模型修正
                _last_assistant_text = fast_text
                _fast_assistant_msg: dict = {"role": "assistant", "content": fast_text,
                                             "ts": datetime.utcnow().isoformat()}
                if assistant_reasoning:
                    _fast_assistant_msg["reasoning"] = assistant_reasoning
                messages.append(_fast_assistant_msg)
                _invalid_lines = [
                    f"- 工具 {iv.get('name') or '?'}：{iv.get('reason', '参数非法')}"
                    for iv in fast_invalid_calls
                ]
                _invalid_block = "\n".join(_invalid_lines)
                _fast_correction = (
                    "[实时检测 · 工具调用格式错误]\n"
                    "你上一轮发起的工具调用被实时检测器判定为非法，**已中止执行**，未产生任何副作用。\n"
                    f"问题清单：\n{_invalid_block}\n"
                    "\n正确格式要求：\n"
                    "1. 必须通过 function calling 机制调用工具，**严禁**在正文里手写工具调用；\n"
                    "2. 工具名必须是可用工具列表中的真实名称；\n"
                    "3. 参数必须是合法 JSON 对象，字符串值必须用双引号包裹；\n"
                    "4. **必填参数不可遗漏**（如 action 参数必须明确指定为 enum 中的值）。\n"
                    "\n请立即用正确格式重新发起调用，不要重复相同的错误。"
                )
                messages.append({"role": "user", "content": _fast_correction})
                yield "RN:（快通道检测到非法工具调用，降级到慢通道修正）\n"
            elif fast_text_scan.found or fast_reason_scan.found:
                # 模型输出了 <continue> → 任务未结束：清掉前端已流出的快通道内容，
                # 不入库、不 return，直接落入下方慢通道循环继续处理
                yield "RESET\n"
                yield "RN:（检测到任务未完成标记，自动切换到慢通道继续处理）\n"
            else:
                # 快通道正常结束
                final_text_parts.append(fast_text)
                # 入库 assistant 消息（无 tool_calls）
                stored = {"role": "assistant", "content": fast_text, "ts": datetime.utcnow().isoformat(),
                          "agent_id": agent.get("id")}
                if assistant_reasoning:
                    stored["reasoning"] = assistant_reasoning

                conv["messages"].append(stored)
                yield f"F:{fast_text.strip()}\n"
                await upsert_async("conversations", conv)
                yield "DONE\n"
                # 直接返回，不走后续的接力流程（简单问答不需要接力）
                return

    # —— 慢通道：多轮 Tool Call Loop + 独立验证器 ——
    # 慢通道不携带续跑提示：把快通道附加到用户消息上的提示动态剔除
    # （linked 直连慢通道时 content 本就等于 user_input，剔除是幂等的）
    user_msg_ref["content"] = user_input
    verify_retry_count = 0  # 验证器未通过时的修正轮数
    _text_history: list[str] = []  # 记录每轮 assistant 纯文本签名，用于循环检测
    _tool_sig_prev: tuple | None = None  # 上一轮工具调用签名（规范化后）
    _tool_sig_streak = 0                  # 与上一轮签名相同的连续轮数
    _serial_sent = False  # 串行"发送即停"：本轮运行是否已把消息交给下游（下一轮只输出结束语）

    for round_idx in range(max_tool_rounds):
        is_last_round = (round_idx == max_tool_rounds - 1)
        tool_choice = "auto"
        _serial_round_sent = False  # 本轮是否刚发送（区分"发送轮"与"收尾轮"）
        if _serial_sent:
            # 串行"发送即停"：上一轮已移交对方 → 本轮只让模型输出一句结束语，禁止再调工具
            tool_choice = "none"

        # —— 工作流：每轮刷新 wf 状态 + 更新 system prompt preamble（让模型感知阶段变化）—
        # —— plan 阶段门控：stage_gate 只 yield 前端通知，不注入 messages ——
        if _wf_mode in ("plan", "spec", "goal"):
            _wf = load_workflow(conversation_id, agent.get("id", 0), _wf_mode)
            if _wf_mode == "plan":
                _gate_msg = stage_gate(_wf_mode, _wf, user_input, conversation_id, agent.get("id", 0))
                if _gate_msg:
                    yield f"RN:{_esc(_gate_msg)}\n"
            # 每轮重建 system prompt：核心 + 最新 preamble（stage 变化后 preamble 过期需刷新）
            messages[0] = {"role": "system", "content": _system_prompt_core + workflow_preamble(_wf_mode, _wf)}
        if is_last_round and tools:
            tool_choice = "none"  # 强制让模型输出文字（但验证器会兜底）

        # 调 LLM
        assistant_content_parts = []
        assistant_reasoning_parts_round = []
        assistant_tool_calls = []
        round_text_scan = _ContinueScanner()
        round_reason_scan = _ContinueScanner()
        # 本轮正文开头的「[名字]」自报家门前缀实时剥离（不吃正常正文，见类注释）
        round_name_scan = _NamePrefixScanner(agent.get("name"))
        # 实时检测：本轮中收集到的非法工具调用（用于流式结束后注入纠错反馈）
        _round_invalid_calls: list[dict] = []
        _upstream_error = False  # 上游返回非 200（如 400）时置位，跳过本轮后续处理
        _last_err_msg = ""       # 本轮最近一次上游错误的可读文案（落库可见区，避免只剩空泛兜底）
        _last_err_diag = ""      # 本轮最近一次错误的 payload 诊断摘要

        # —— 每轮 LLM 调用前：把**已经发给模型看过一次**的图片 followup 换成占位文本 ——
        # 图片只在获取当轮以多模态形式发送一次；发送前打 `_img_sent` 标记，下一轮开
        # 局即替换为占位，历史里的图片不再反复传给模型（省带宽、省上下文）。
        # ⚠️ 必须放在下面的"运行中压缩检查"之前：否则压缩线判定会把还没换掉的大图
        # data URL 一起算进去（历史上正是这个顺序导致压缩被提前误触发）。
        messages = _strip_prev_image_followups(messages)

        # —— 运行中压缩检查（不打断轨迹）：达到压缩线 → 压缩该智能体的历史视图 → 就地重建 LLM 上下文 → 继续本轮调用 ——
        # 长任务多轮工具循环中上下文会持续增长，仅在轮次开头（上一轮 assistant/tool 已落库后）
        # 检查：压缩只写 conv.agent_compactions[agent_id]（智能体级，不动共享 conv.messages），
        # 本地 messages 用该智能体视图 + 与初始组装完全相同的规则（_history_llm_entry）重建，
        # 模型在压缩后的历史上无缝继续当前任务。
        # 本地独有的瞬态消息（纠错反馈/图片 followup）随压缩一并沉入摘要，重复循环会再次
        # 触发纠错注入，不影响轨迹连续性。
        if round_idx > 0:
            try:
                from core.ctx_compress import (
                    compress_settings as _cs_fn, model_window as _mw_fn,
                    maybe_compress as _mc, agent_view as _av,
                    estimate_tokens as _et, estimate_message_tokens as _emt,
                )
                _cs = _cs_fn()
                if _cs["enabled"]:
                    _limit = int(_mw_fn(interface, model) * _cs["threshold"])
                    _total = _et(messages[0].get("content")) + sum(_emt(m) for m in messages[1:])
                    if _limit > 0 and _total > _limit:
                        # observed_total：把本轮真实上下文的估算交给 maybe_compress 做压缩线判定
                        # （含仅内存、未落库的纠错反馈；图片已按视觉固定开销折算），
                        # 不再用 force 短路复核——避免估算口径不一致时"无条件压缩"。
                        _cinfo = await _mc(conv, agent, interface, model, system_prompt_base,
                                           observed_total=_total)
                        if _cinfo:
                            _rebuilt = [messages[0]]
                            _rebuilt.extend(_build_history_entries(
                                _av(conv, agent.get("id")), mode, speaker_names, agent.get("id")))
                            messages[:] = _rebuilt
                            yield (f"RN:（上下文超长：已把 {_cinfo['dropped']} 条较早历史压缩为摘要，"
                                   f"估算 {_cinfo['tokens_before']} token / 压缩线 {_cinfo['limit']} token，继续当前任务）\n")
                            # CX: 携带该智能体压缩状态 → 前端即时补写 conv.agent_compactions，
                            # 让流式中的历史压缩遮挡摘要卡片立即显示（无需等 streaming 结束）
                            yield (f"CX:{json.dumps({'agent_id': agent.get('id'),
                                                     'entry': _cinfo['entry']}, ensure_ascii=False)}\n")
                            logger.info("[agent_runtime] 运行中压缩 round=%d conv=%s dropped=%s",
                                        round_idx, conversation_id, _cinfo['dropped'])
            except Exception as _ce:
                # 压缩任何异常都不打断本轮运行（保持原上下文继续）
                logger.warning("[agent_runtime] 运行中压缩失败（忽略，继续原上下文）: %s", _ce)

        # 本轮请求马上会把「尚未发送过」的图片 followup 发给模型：先打标记，
        # 下一轮开局 _strip_prev_image_followups 就会把这些图换成占位文本。
        _mark_img_followups_sent(messages)
        _gen = chat(interface, model, messages, stream=True, tools=tools or None, tool_choice=tool_choice, reasoning_level=agent.get("reasoning_level", "off"))
        _garbage_hits = 0        # 流式重复垃圾命中次数
        _garbage_buf = ""        # 滚动文本窗口（用于重复字符检测）
        _garbage_aborted = False # 是否因流式垃圾中止本轮
        _round_td = _TDEmitter() # TD: 参数广播节流器（大参数防 O(n²) 广播拖垮事件循环）
        try:
            async for kind, payload in _gen:

                if kind == "text":
                    _delta = round_name_scan.feed(round_text_scan.feed(payload))
                    if _delta:
                        assistant_content_parts.append(_delta)
                        _garbage_buf = (_garbage_buf + _delta)[-400:]
                        yield f"T:{_esc(_delta)}\n"
                        # 重复字符窗口检测：清洗后仍透传的 `::::`/`((((` 等累积到 30+ 重复串 → 判定退化
                        if _GARBAGE_REPEAT_RE.search(_garbage_buf):
                            _garbage_hits += 1
                            if _garbage_hits >= 3:
                                _garbage_aborted = True
                                break
                elif kind == "reasoning":
                    _delta = round_reason_scan.feed(payload)
                    if _delta:
                        assistant_reasoning_parts_round.append(_delta)
                        yield f"RN:{_esc(_delta)}\n"
                elif kind == "tool_call_start":
                    # 名称首次确定即广播（参数还在流）→ 画布气泡/聊天区立刻显示"正在调用: xxx"
                    _round_td.reset()
                    yield f"TS:{payload.get('name') or ''}\n"
                elif kind == "tool_args_delta":
                    # 参数增量实时广播 → 前端流式显示正在接收的参数内容（TD: 通道）
                    # 节流 + 尾部窗口：大参数（file.write 大文件）时防止全量 O(n²) 广播
                    _acc = payload.get("accumulated", "")
                    _td_line = _round_td.build(_acc)
                    if _td_line:
                        yield _td_line
                elif kind == "tool_call":
                    tc = {"id": payload["id"], "type": "function", "function": {"name": payload["name"], "arguments": json.dumps(payload["arguments"], ensure_ascii=False)}}
                    assistant_tool_calls.append(tc)
                    _tc_args_json = json.dumps(payload["arguments"], ensure_ascii=False)
                    _mark_tool_call(payload["id"])   # 记发起时刻（供 cmd.bg_wait 精确计时）
                    yield f"C:{payload['id']}|{payload['name']}|{_tc_args_json}\n"
                elif kind == "tool_call_invalid":
                    # 实时检测：工具调用格式非法 → 不执行，记录后注入纠错反馈让模型重试
                    _round_invalid_calls.append(payload)
                    yield f"RN:⚠️ 实时检测：工具 {payload.get('name') or '?'} 参数非法 —— {payload.get('reason', '')[:200]}\n"
                elif kind == "error":
                    # 上游 HTTP 错误（400 等）→ 记录诊断信息并终止本轮
                    _err_status = payload.get("status")
                    _err_body = payload.get("detail", "")[:300]
                    _diag = payload.get("payload_diag", "")
                    _err_msg = f"❌ 上游返回 HTTP {_err_status}：{_err_body[:200]}"
                    _last_err_msg = _err_msg
                    _last_err_diag = _diag
                    yield f"E:{_esc(_err_msg)}\n"
                    # 诊断摘要直接进可见错误消息（走 RN 会被收进折叠思考区，用户看不到）
                    if _diag:
                        yield f"E:{_esc('【诊断】' + str(_diag)[:1500])}\n"
                    _upstream_error = True
        except ModelRepetitionError as _rep:
            # 流式输出重复循环（模型复读同一/近似段落）→ 中止本轮，注入纠错反馈，进入下一轮
            try:
                await _gen.aclose()  # 关闭上游流
            except Exception:
                pass
            _name_tail = round_name_scan.feed(round_text_scan.close()) + round_name_scan.close()
            if _name_tail:
                assistant_content_parts.append(_name_tail)
                yield f"T:{_esc(_name_tail)}\n"
            assistant_text = strip_self_name_prefix(strip_continue("".join(assistant_content_parts)), agent.get("name"))
            assistant_msg = {"role": "assistant", "content": assistant_text, "ts": datetime.utcnow().isoformat()}
            stored = {**assistant_msg, "agent_id": agent.get("id")}
            conv["messages"].append(stored)
            messages.append(assistant_msg)
            # 注入纠错提示：告诉模型已检测到复读循环，立即停止输出
            rep_correction = (
                "[系统检测 · 流式输出重复循环]\n"
                "你本轮的流式输出中检测到连续重复/近似段落，已被系统中止。"
                "**立即行动**：停止复读输出，不要再输出相同或近似的内容。\n"
                "当前任务仍未完成，请直接进入下一阶段——执行我们需要你做的实际工作，不要继续规划或重复之前的表述。"
            )
            messages.append({"role": "user", "content": rep_correction})
            _text_history.append(assistant_text[:800].strip())
            yield f"RN:⚠️ 模型流式输出重复循环（连续重复 {_rep.repeat_count} 句），已中止本轮并注入纠错反馈。\n"
            logger.warning("[agent_runtime] ModelRepetitionError round=%d: %s | repeated=%r",
                           round_idx, _rep, _rep.repeated_text[:120])
            # 注入纠错后进入下一轮处理
            continue
        except ModelDegenerateError as _de:
            # 模型流式输出退化（连续纯内部 token）→ 中止本轮，保留已收到的有效内容，注入纠错
            yield f"RN:⚠️ 模型流式输出退化（{_de}），已主动中止本轮。\n"
            logger.warning("[agent_runtime] ModelDegenerateError round=%d: %s", round_idx, _de)
        except Exception as e:
            # LLM 调用失败（网关不通/超时等）— 输出错误 + 落库 + DONE，防止生成器中断导致前端卡死
            logger.exception("[agent_runtime] LLM 调用失败 round=%d model=%s", round_idx + 1, model)
            err_msg = f"❌ 第 {round_idx + 1} 轮 LLM 调用失败：{type(e).__name__}: {e}"
            yield f"E:{_esc(err_msg)}\n"
            # 入库错误 assistant 消息，保留已有的 tool_history
            conv["messages"].append({
                "role": "assistant", "content": err_msg, "ts": datetime.utcnow().isoformat(),
                "agent_id": agent.get("id"), "tool_history": tool_history, "error": True,
            })
            await upsert_async("conversations", conv)
            yield "DONE\n"
            return

        # 上游返回非 200（400 等）→ 同一 payload 重试仍会失败，直接终止循环避免空回复
        if _upstream_error:
            # 落库可见区必须带上真实错误原因与诊断：流式 E:/RN 只在内存，刷新后若不入库
            # 就只剩空泛兜底；诊断同样写入 content，避免被折叠进思考区看不到。
            _body = "".join(assistant_content_parts).strip()
            _err_parts = [p for p in (_body, _last_err_msg) if p and p.strip()]
            if _last_err_diag:
                _err_parts.append("【诊断】" + str(_last_err_diag)[:1500])
            _err_saved = "\n\n".join(_err_parts) or "❌ 上游 LLM 返回 HTTP 错误，无法完成本轮对话（未返回具体原因）。"
            conv["messages"].append({
                "role": "assistant", "content": _err_saved, "ts": datetime.utcnow().isoformat(),
                "agent_id": agent.get("id"), "error": True,
            })
            await upsert_async("conversations", conv)
            yield "DONE\n"
            return

        # 流式重复垃圾窗口检测触发 → 中止了本轮 LLM 流；保留已收到的有效内容，注入纠错后进入下一轮
        if _garbage_aborted:
            try:
                await _gen.aclose()  # break 后显式关闭上游流，释放 httpx 连接
            except Exception:
                pass
            _name_tail = round_name_scan.feed(round_text_scan.close()) + round_name_scan.close()
            if _name_tail:
                assistant_content_parts.append(_name_tail)
                yield f"T:{_esc(_name_tail)}\n"
            assistant_text = strip_self_name_prefix(strip_continue("".join(assistant_content_parts)), agent.get("name"))
            assistant_msg = {"role": "assistant", "content": assistant_text, "ts": datetime.utcnow().isoformat()}
            stored = {**assistant_msg, "agent_id": agent.get("id")}
            conv["messages"].append(stored)
            messages.append(assistant_msg)
            _garbage_correction = (
                "[系统检测 · 流式输出退化]\n"
                "你上一轮的流式输出中检测到大量重复/无意义字符（连续内部 token 或垃圾重复），已被系统中止。\n"
                "**立即行动**：请用工具执行实质操作——写代码（file.write）、运行脚本（cmd.run）。"
                "不要重复规划，不要输出相同内容，直接进入执行阶段。"
            )
            messages.append({"role": "user", "content": _garbage_correction})
            _text_history.append(assistant_text[:800].strip())
            yield f"RN:（检测到流式输出退化，已中止并注入纠错反馈）\n"
            continue

        _name_tail = round_name_scan.feed(round_text_scan.close()) + round_name_scan.close()
        if _name_tail:
            assistant_content_parts.append(_name_tail)
            yield f"T:{_esc(_name_tail)}\n"
        assistant_reasoning_parts_round.append(round_reason_scan.close())
        assistant_text = strip_self_name_prefix(strip_continue("".join(assistant_content_parts)), agent.get("name"))
        assistant_reasoning = strip_continue("".join(assistant_reasoning_parts_round).strip())
        _last_assistant_text = assistant_text

        # 把 assistant 消息入库（仅当有 tool_calls 时 —— 否则统一走循环外的 final 保存）
        assistant_msg: dict = {"role": "assistant", "content": assistant_text, "ts": datetime.utcnow().isoformat()}
        if assistant_reasoning:
            assistant_msg["reasoning"] = assistant_reasoning
        if assistant_tool_calls:
            assistant_msg["tool_calls"] = assistant_tool_calls
            stored = {**assistant_msg, "agent_id": agent.get("id")}

            conv["messages"].append(stored)
        messages.append(assistant_msg)

        # —— 输出循环检测：纯文本输出 + 与前 2 轮任意一轮高度相似 → 注入"立即执行"纠错反馈 ——
        if not assistant_tool_calls and assistant_text.strip() and round_idx >= 1:
            _curr_sig = assistant_text[:800].strip()
            # 和最近 2 轮签名逐一比较（防止模型在两种相似输出间交替）
            _loop_hit = False
            for _prev_sig in _text_history[-2:]:
                if not _prev_sig or not _curr_sig:
                    continue
                _min_len = min(len(_prev_sig), len(_curr_sig))
                _match = 0
                for i in range(_min_len):
                    if _prev_sig[i] == _curr_sig[i]:
                        _match += 1
                    else:
                        break
                _ratio = _match / max(len(_curr_sig), 1)
                if _ratio > 0.55 and len(_curr_sig) > 80:
                    _loop_hit = True
                    break
            if _loop_hit:
                _loop_correction = (
                    "[系统检测 · 输出循环]\n"
                    "你本轮的回复与之前轮次高度相似，看起来陷入了重复规划/思考的循环。\n"
                    "**立即行动**：不要再规划、不要重复相同的 Outline。请用工具执行实质操作——"
                    "写代码（file.write）、运行脚本（cmd.run）、或调用其他工具产出实际文件。\n"
                    "规划只输出一次就够了，现在直接进入执行阶段。"
                )
                messages.append({"role": "user", "content": _loop_correction})
                yield f"RN:（检测到输出循环，已注入纠错反馈）\n"
                logger.warning(
                    "[agent_runtime] 输出循环被触发 round=%d", round_idx,
                )
        # 记录本轮文本签名供后续轮次比较
        _text_history.append(assistant_text[:800].strip())

        # —— 工具级循环检测：同一工具 + 相同参数连续多轮重复 → 软纠错 / 强制结束 ——
        if assistant_tool_calls:
            def _canon_tool_call(tc: dict) -> tuple:
                _fn = tc["function"]
                try:
                    _a = json.loads(_fn["arguments"]) if isinstance(_fn["arguments"], str) else (_fn["arguments"] or {})
                except Exception:
                    _a = {}
                return (_fn["name"], json.dumps(_a, ensure_ascii=False, sort_keys=True))

            _curr_tool_sig = tuple(sorted(_canon_tool_call(_tc) for _tc in assistant_tool_calls))
            if _curr_tool_sig == _tool_sig_prev:
                _tool_sig_streak += 1
            else:
                _tool_sig_prev = _curr_tool_sig
                _tool_sig_streak = 1

            if _tool_sig_streak >= TOOL_LOOP_HARD_STREAK:
                _notice = (f"⚠️ 检测到同一工具连续重复调用 {_tool_sig_streak} 轮且无进展，"
                           "已强制结束本轮，避免空转；请检查任务推进情况。")
                _emit_notice(_notice, "tool_loop")
                yield f"N:{agent.get('id')}|{_esc(_notice)}\n"
                logger.warning("[agent_runtime] 工具级死循环被强制结束 round=%d sig=%s",
                               round_idx, _curr_tool_sig)
                final_text_parts.append(
                    assistant_text or "（运行因检测到工具调用死循环而中止，请检查任务推进情况。）")
                _stopped_normally = True
                break
            if _tool_sig_streak >= TOOL_LOOP_SOFT_STREAK:
                _tool_loop_correction = (
                    "[系统检测 · 工具调用循环]\n"
                    "你已连续多轮调用同一个工具且参数完全相同，没有取得新进展。\n"
                    "**立即行动**：不要再重复调用该工具。先阅读已返回的工具结果，"
                    "据此推进实际任务（写文件、跑命令、勾选验收项等）；只有状态确实发生变化时才需要再次查询。"
                )
                messages.append({"role": "user", "content": _tool_loop_correction})
                yield f"RN:（检测到工具调用重复 {_tool_sig_streak} 轮，已注入纠错反馈）\n"
                logger.warning("[agent_runtime] 工具调用重复 round=%d streak=%d", round_idx, _tool_sig_streak)

        # —— 实时检测纠错：本轮若发现非法工具调用，注入 system 反馈让模型修正 ——
        if _round_invalid_calls:
            _invalid_lines = []
            for iv in _round_invalid_calls:
                _invalid_lines.append(
                    f"- 工具 {iv.get('name') or '?'}：{iv.get('reason', '参数非法')}"
                )
            _invalid_block = "\n".join(_invalid_lines)
            _correction = (
                "[实时检测 · 工具调用格式错误]\n"
                "你上一轮发起的工具调用被实时检测器判定为非法，**已中止执行**，未产生任何副作用。\n"
                f"问题清单：\n{_invalid_block}\n"
                "\n正确格式要求：\n"
                "1. 必须通过 function calling 机制调用工具，**严禁**在正文里手写工具调用；\n"
                "2. 工具名必须是可用工具列表中的真实名称（如 cmd_run / file_write / file_read 等，可用 system prompt 列出的名字为准）；\n"
                "3. 参数必须是合法 JSON 对象，字符串值必须用双引号包裹，例如：\n"
                "   - 正确：cmd_run: {\"command\": \"dir assets\\\\models 2>nul\"}\n"
                "   - 正确：file_write: {\"path\": \"report.md\", \"content\": \"...\"}\n"
                "   - 错误：file.write<|channel|>commentary: {...}  ← 禁止夹带通道标签\n"
                "   - 错误：{\"to_agent\": 总经理}  ← 裸标识符未加引号\n"
                "\n请立即用正确格式重新发起调用，不要重复相同的错误。"
            )
            messages.append({"role": "user", "content": _correction})
            yield f"RN:（已注入实时检测纠错反馈，让模型下一轮修正）\n"

            # 如果本轮所有工具调用都非法（没有可执行的合法调用）→ 直接继续循环让模型重试
            if not assistant_tool_calls:
                yield f"RN:（本轮工具调用全部非法，跳过执行，进入下一轮修正）\n"
                continue

        # —— 有 tool_calls → 执行并回灌，继续循环 ——
        if assistant_tool_calls:
            _round_img_followups: list[dict] = []
            exec_mode = turn.get("_locked_exec_mode", "serial")
            _send_handled = False  # 串行：一轮只允许给一个目标发送（并行不限，可多目标）
            for tc in assistant_tool_calls:
                if _serial_sent and not _serial_round_sent:
                    # 收尾轮（上一轮已移交下游）：忽略任何工具调用，只输出结束语
                    break
                fn = tc["function"]
                try:
                    args = json.loads(fn["arguments"]) if isinstance(fn["arguments"], str) else fn["arguments"]
                except Exception:
                    args = {}

                # —— cluster.send_message（串/并行共用同一套发送逻辑）——
                # 串行：发送后"发送即停"——立即返回成功，下一轮收尾(tool_choice=none)输出结束语。
                # 并行：发送后不停止模型迭代（继续循环，可继续调工具/输出）。
                # 串/并行一致：接收方均在本轮结束后由接力阶段 spawn 独立运行。
                _is_send_msg = fn["name"] == "cluster.send_message"
                if _is_send_msg and mode == "linked" and canvas:
                    # 串行：一轮只允许给一个目标发送（发送即停）；并行：允许一轮多次 → 同时发给多个智能体
                    if exec_mode != "parallel" and _send_handled:
                        result = {"error": "串行模式下每轮只能给一个目标发送消息。"}
                    else:
                        _send_handled = True
                        # 复用 a2a 的目标解析与方向性校验
                        try:
                            target, err = _resolve_target(turn, args.get("to_agent"))
                        except Exception as _re:
                            target, err = None, f"目标解析异常: {type(_re).__name__}: {_re}"
                        if err:
                            result = {"error": err}
                        elif target.get("id") == agent.get("id"):
                            result = {"error": "不能与自己消息"}
                        elif not (args.get("message") or "").strip():
                            result = {"error": "请提供 message（要发给对方的内容）"}
                        elif not any(n.get("agent_id") == target.get("id") for n in canvas.get("nodes", [])):
                            # 目标不在当前画布上 → 拒绝（镜像 cmd_cluster_send_message 的画布检查）
                            result = {"error": f"「{target.get('name')}」不在当前画布上"}
                        else:
                            # 方向性校验 + 回复豁免（镜像 cmd_cluster_send_message）
                            from_id = agent.get("id")
                            to_id = target.get("id")
                            can_initiate = _can_send_to(canvas, from_id, to_id)
                            has_any_link = _agents_connected(canvas, from_id, to_id)
                            is_reply = (turn.get("reply_to_from") == to_id)
                            if not can_initiate and not (has_any_link and is_reply):
                                if has_any_link:
                                    result = {"error": (
                                        f"与「{target.get('name')}」的连线方向是对方→你，"
                                        f"你不能主动发起 call；但可以在对方先找你之后再回复"
                                    )}
                                else:
                                    result = {"error": (
                                        f"与「{target.get('name')}」尚未连线，无法消息；"
                                        f"请先在画布上从你的节点拖一条连线指向对方"
                                    )}
                            else:
                                # 排队：串/并行均由接力阶段 spawn 接收方独立运行
                                turn.setdefault("skip_auto_ids", set()).add(from_id)
                                turn.setdefault("calls", []).append({
                                    "from_id": from_id,
                                    "to_agent_id": to_id,
                                    "message": args.get("message", ""),
                                    "reply_to": turn.get("reply_to_msg_id"),
                                    "via": ("parallel_send" if exec_mode == "parallel" else "serial_send"),
                                })
                                if exec_mode == "parallel":
                                    # 并行：发送后不停止迭代（继续循环）→ 返回"可继续"文案；
                                    # 接收方在本轮工具执行完毕后立即启动（不等本轮结束）
                                    result = {
                                        "ok": True,
                                        "to": target.get("name"),
                                        "to_agent_id": to_id,
                                        "note": (
                                            f"消息发送成功：已发送给「{target.get('name')}」，"
                                            f"对方将立即开始独立运行，你可以继续当前任务。"
                                        ),
                                    }
                                else:
                                    # 串行"发送即停"：已移交下游 → 标记；下一轮 tool_choice=none
                                    # 让模型读工具结果后输出一句结束语，随后结束运行。
                                    _serial_sent = True
                                    _serial_round_sent = True
                                    result = {
                                        "ok": True,
                                        "to": target.get("name"),
                                        "to_agent_id": to_id,
                                        "note": (
                                            f"消息发送成功：已移交给「{target.get('name')}」，"
                                            f"你已停止运行，由对方接手处理。请勿重复发送。"
                                        ),
                                    }
                else:
                    # 非 send_message（串/并行一致）→ 走权限闸门 + 普通执行路径
                    _gated_out: dict = {}
                    try:
                        async for _gl in _exec_tool_gated(tc["id"], fn["name"], args, _gated_out,
                                                          conv_id=conversation_id,
                                                          agent_id=agent.get("id"),
                                                          call_ts=_TC_CALL_MONO.pop(tc["id"], None)):
                            yield _gl
                        result = _gated_out.get("result") or {"ok": False, "error": "工具执行异常"}
                    except Exception as _te:
                        # 工具执行抛异常也必须落一条错误结果回灌，避免悬空 tool_call 污染历史
                        logger.exception("[agent_runtime] 工具执行异常 tc=%s name=%s", tc.get("id"), fn["name"])
                        result = {"error": f"工具执行异常: {type(_te).__name__}: {_te}"}
                # 子智能体运行事件副本 → 落库字段（须在 truncate 前取出，避免进 R: JSON 被截断）
                _spawn_events = _extract_spawn_events(result)

                # 先判断是不是图片：一次调用同时给 truncate 和 followup 用，避免重复 I/O
                img_followup = _build_image_followup(result)
                result_str = _truncate_tool_result(result, is_image=(img_followup is not None))
                tool_msg = {"role": "tool", "tool_call_id": tc["id"], "content": result_str}
                messages.append(tool_msg)
                if img_followup:
                    _round_img_followups.append(img_followup)
                # 提取图片引用（供前端缩略图渲染，不受 truncate 影响）
                img_refs = _extract_image_refs(result)
                tool_entry = {**tool_msg, "ts": datetime.utcnow().isoformat()}

                if img_refs:
                    tool_entry["images"] = img_refs
                if _spawn_events:
                    tool_entry["sub_process"] = _spawn_events
                conv["messages"].append(tool_entry)
                # ⚠️ JSON 行不做 _esc（见快通道同名行注释）
                yield f"R:{tc['id']}|{result_str}\n"
                if img_refs:
                    yield f"I:{tc['id']}|{json.dumps(img_refs, ensure_ascii=False)}\n"
                tool_history.append({"name": fn["name"], "args": args, "result": result})


            # 所有 tool 结果已追加完毕，再统一追加图片 followup，避免在 tool 结果之间插入 user 消息
            # 破坏 "assistant.tool_calls 后必须连续 tool 消息" 的契约（DeepSeek 等严格校验会 400）
            messages.extend(_round_img_followups)

            # 执行了工具 = 任务取得实质进展 → 验证重试配额清零。
            # 否则模型每轮工具之间"过渡解说文字"都会触发一次验证器（上一条工具常有
            # 未消化的报错 → deterministic blocked），3 次配额会被无进展地耗光，
            # 导致"强制采纳"把整个运行提前掐死在任务中途。
            verify_retry_count = 0

            # 串/并行统一：本轮发送的消息由接力阶段 spawn 接收方独立运行。
            # 串行发送即停 → 进入收尾轮（tool_choice=none）输出结束语后结束本轮；
            # 并行发送后不停止迭代，继续 tool loop。
            # 并行模式增强：本轮工具已执行完 → 立即消费排队的 send_message 并当场 spawn
            # 接收方（空闲的 B 马上开始运行，不等 A 整轮结束的接力阶段）。
            if exec_mode == "parallel" and turn.get("calls"):
                async for _line in _drain_calls_now():
                    yield _line
            continue

        # —— 无 tool_calls → 模型声称完成，进入独立验证 ——
        # 情况 A：没调用过任何工具 → 纯知识回答，直接采纳（与快通道类似）
        if not tool_history:
            final_text_parts.append(assistant_text)
            _stopped_normally = True
            break

        # 情况 B：调用过工具但模型说"我做完了"
        # —— 工作流专属验证：spec 用 checklist 自动 DONE，goal 用 goal_assess 评分
        # —— plan / none 跳过，直接采纳
        workflow_mode = _wf_mode or agent.get("workflow_mode", "none")
        if workflow_mode not in ("spec", "goal"):
            # 非工作流模式：直接采纳模型的完成声明。
            # 即使已 spawn 了接收方任务，发送方也可以自由结束——
            # 接收方会在后台继续运行并经事件缓冲把输出展示给用户。
            final_text_parts.append(assistant_text)
            _stopped_normally = True
            break

        # 重新加载最新 wf（本轮工作流工具执行后 run_workflow_tool 已落盘）
        if workflow_mode in ("spec", "goal"):
            _wf = load_workflow(conversation_id, agent.get("id", 0), workflow_mode)

        # spec 模式：完全依赖 checklist 专属机制——DONE 则采纳，否则提示继续勾剩余验收项
        if workflow_mode == "spec":
            if _wf.get("stage") == "DONE":
                yield f"RN:✓ spec 验收清单全部通过，工作流完成\n"
                final_text_parts.append(assistant_text)
                _stopped_normally = True
                break
            # checklist 未全部通过 → 告知剩余项，让模型继续推进
            cl = _wf.get("checklist") or []
            cp = _wf.get("checklist_passed", {}) or {}
            remaining = [c for c in cl if not cp.get(c, False)]
            passed_count = sum(1 for c in cl if cp.get(c, False))
            verify_retry_count += 1
            if remaining:
                _remaining_brief = "\n".join(f"  - {c}" for c in remaining[:5])
                if len(remaining) > 5:
                    _remaining_brief += f"\n  ... 以及其他 {len(remaining) - 5} 项"
                yield f"RN:spec 验收尚未全部通过（{passed_count}/{len(cl)}），剩余 {len(remaining)} 项\n"
                messages.append({
                    "role": "user",
                    "content": (
                        f"[spec 验收未完成] 验收清单 {passed_count}/{len(cl)} 项已通过，"
                        f"剩余 {len(remaining)} 项未通过。\n剩余验收项：\n{_remaining_brief}\n"
                        "请继续调用 spec.checklist_check 逐项勾选，直到全部通过为止。"
                    ),
                })
            else:
                # checklist 为空（模型还没调 spec.generate 或全部勾成 passed 了但 stage 没更新）
                yield f"RN:spec 工作流未完成，提示模型继续推进...\n"
                messages.append({
                    "role": "user",
                    "content": "[spec 工作流] 当前阶段：" + _wf.get("stage", "?") +
                               "。请继续按 spec 工作流机制推进（生成规格→锁定→逐项执行→勾选验收清单）。",
                })
            if verify_retry_count >= MAX_VERIFY_RETRIES or is_last_round:
                _notice_kind = "round_limit" if is_last_round else "retry_limit"
                if _notice_kind == "round_limit":
                    _notice = (f"⚠️ 已达到工具调用轮次上限（共 {max_tool_rounds} 轮），本轮提前结束；"
                               "验收清单尚有未通过项，可发送「继续」接着勾选。")
                else:
                    _notice = (f"⚠️ 验收清单已达修正次数上限（{MAX_VERIFY_RETRIES} 轮未通过），"
                               "本轮按当前结果采纳。")
                _emit_notice(_notice, _notice_kind)
                yield f"N:{agent.get('id')}|{_esc(_notice)}\n"
                final_text_parts.append(assistant_text)
                _stopped_normally = True
                break
            continue

        # goal 模式：stage 已是 DONE → 直接采纳
        if workflow_mode == "goal" and _wf.get("stage") == "DONE":
            yield f"RN:✓ goal 达成度评分达标，工作流完成\n"
            final_text_parts.append(assistant_text)
            _stopped_normally = True
            break

        # goal 模式：调用专属 goal_assess（替代通用 verify_completion）
        if workflow_mode == "goal":
            yield f"RN:（进入 goal 专属达成度评估...）\n"
            goal_result = await goal_assess(interface, model, _wf, tool_history, assistant_text)
            save_workflow(conversation_id, agent.get("id", 0), _wf)
            if goal_result.get("adopt"):
                score = goal_result.get("score", 0.0)
                yield f"RN:✓ goal 评估通过（score={score:.2f}≥阈值），目标达成\n"
                final_text_parts.append(assistant_text)
                _stopped_normally = True
                break
            else:
                score = goal_result.get("score", 0.0)
                gaps = goal_result.get("gaps", "")
                next_step = goal_result.get("next_step", "")
                yield f"RN:✗ goal 评估未通过（score={score:.2f}）\n"
                if gaps:
                    yield f"RN:剩余缺口：{gaps[:200]}{'...' if len(gaps) > 200 else ''}\n"
                verify_retry_count += 1
                correction_parts = ["[goal 评估反馈] 本轮达成度未达标，请继续推进。"]
                if gaps:
                    correction_parts.append(f"剩余缺口：{gaps}")
                if next_step:
                    correction_parts.append(f"建议下一步：{next_step}")
                messages.append({
                    "role": "user",
                    "content": "\n".join(correction_parts) + "\n请继续推进直到达成度达标。",
                })
                if verify_retry_count >= MAX_VERIFY_RETRIES or is_last_round:
                    _notice_kind = "round_limit" if is_last_round else "retry_limit"
                    if _notice_kind == "round_limit":
                        _notice = (f"⚠️ 已达到工具调用轮次上限（共 {max_tool_rounds} 轮），本轮提前结束。"
                                   "目标尚未判定达成，剩余缺口仍在；可发送「继续」让其接着推进。")
                    else:
                        _notice = (f"⚠️ 目标已达修正次数上限（{MAX_VERIFY_RETRIES} 轮评估未通过），"
                                   "本轮按当前结果采纳。")
                    _emit_notice(_notice, _notice_kind)
                    yield f"N:{agent.get('id')}|{_esc(_notice)}\n"
                    final_text_parts.append(assistant_text)
                    _stopped_normally = True
                    break
                continue

        break  # 兜底：正常情况下上面已经 break/continue 了

    # 循环耗尽（未经显式采纳/完成退出）→ 轮次预算兜底结束，对话区给出可见提醒
    if not _stopped_normally and round_idx == max_tool_rounds - 1:
        _notice = (f"⚠️ 已达到工具调用轮次上限（共 {max_tool_rounds} 轮），本轮提前结束；"
                   "任务可能尚未完成，可发送「继续」接着推进。")
        _emit_notice(_notice, "round_limit")
        yield f"N:{agent.get('id')}|{_esc(_notice)}\n"

    # —— 先存最终 assistant 文字 + 发 F: 给前端 ——
    # 让前端立即知道发送方已完成自己的工作（去掉节点高亮），
    # 即使后端还有独立运行的接收方任务未结束。
    final_text = strip_self_name_prefix(strip_continue("".join(final_text_parts)), agent.get("name"))
    # 去掉首尾连续空行，保留中间换行
    final_text = final_text.strip("\n")
    final_entry = {
        "role": "assistant",
        "content": final_text,
        "ts": datetime.utcnow().isoformat(),
        "agent_id": agent.get("id"), "reasoning": assistant_reasoning or None, "tool_history": tool_history,
    }

    # 先把 final_entry 加到内存 conv，统一合并
    conv["messages"].append(final_entry)

    # reload → 合并 → upsert：接力阶段 spawn 的独立接收方可能已写入 store，
    # 需要以 store 为基底（含接收方消息），再把内存中累积但未落库的新消息（tool entries + final_entry）
    # 追加进去，避免覆盖接收方写入或丢失本轮产出
    # live_conv 下 conv 即共享对象（已含并发写入），无需再合并，避免自我追加重复
    fresh_conv = run_registry.live_conv(conversation_id) or conv
    if fresh_conv is not conv:
        for m in conv["messages"][_conv_initial_len:]:
            fresh_conv.setdefault("messages", []).append(m)

    yield f"F:{final_text}\n"
    # 接力前先落库当前智能体产出，避免下游脏写覆盖
    await upsert_async("conversations", fresh_conv)


    # ===== 消息接力：cluster.send_message 在任意 relay 层级都处理
    #     （受 MAX_CALL 预算 + A2A_MAX_RELAY_DEPTH 双重约束防爆炸）；
    #      成果接力（handoff）仅链首（relay_depth==0）触发防环 =====
    if mode == "linked" and canvas and turn.get("relay_depth", 0) <= A2A_MAX_RELAY_DEPTH:
        # 1) cluster.send_message 排队的消息（串/并行同一套处理）：
        #    本轮结束在此 spawn 接收方独立运行——发送方不等待，接收方输出经
        #    _push_agent_to_queue 直接写入 parent_session 事件缓冲（前端实时可见）。
        call_targets = collect_call_targets(turn, agent)
        if call_targets:
            for target, d in call_targets:
                env = build_call_envelope(conversation_id, agent, target, d)
                fresh = run_registry.live_conv(conversation_id) or conv
                fresh.setdefault("messages", []).append({
                    "role": "a2a", "envelope": env, "ts": datetime.utcnow().isoformat(),
                })
                await upsert_async("conversations", fresh)
                yield f"SPEAK:{target.get('id')}\n"
                yield f"A2A:{json.dumps(env, ensure_ascii=False)}\n"
                child_turn = dict(turn)
                child_turn["reply_to_msg_id"] = env.get("message_id")
                child_turn["reply_to_from"] = agent.get("id")
                task = asyncio.create_task(_push_agent_to_queue(
                    conversation_id, target, render_envelope(env),
                    "linked", canvas, child_turn,
                ))
                _register_child_task(turn, task, turn.get("_run_session"), target.get("id"))
                # 接收方独立运行，发送方不等待；标记 keepalive 避免根 finally 取消下游
                turn["_keep_children_alive"] = True

        # 2) 成果接力（A2A_HANDOFF_ENABLED=False 时 collect_relay_targets 返回空）
        for target, h in collect_relay_targets(turn, canvas, agent):
            env = build_handoff_envelope(conversation_id, agent, target, final_text, h)
            # 每目标重载会话再追加信封，避免覆盖下游已写入的消息
            fresh = run_registry.live_conv(conversation_id) or conv
            fresh.setdefault("messages", []).append({
                "role": "a2a", "envelope": env, "ts": datetime.utcnow().isoformat(),
            })
            await upsert_async("conversations", fresh)
            yield f"SPEAK:{target.get('id')}\n"
            yield f"A2A:{json.dumps(env, ensure_ascii=False)}\n"
            async for line in agent_reply(
                conversation_id, target, render_envelope(env),
                mode="linked", canvas=canvas, turn=turn,
            ):
                if line.strip() == "DONE":
                    continue
                yield line
            mark_envelope_done(conversation_id, env.get("message_id"))

    # 串行"发送即停"：若还有独立运行的子任务（B/C 接力链）未完成，不 yield DONE，
    # 由 run_registry 在子任务全部结束后统一补 DONE，避免前端提前收尾。
    _live_children = any(not t.done() for t in (turn.get("_child_tasks") or set()))
    if not _live_children:
        yield "DONE\n"
