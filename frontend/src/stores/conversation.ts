import { defineStore } from 'pinia'
import { api } from '@/api'
import { useCanvasStore } from './canvas'
import { useAgentStore } from './agent'
import { useSettingsStore } from './settings'
import { usePermissionStore } from './permission'
import { playSuccess, playError } from '@/utils/sound'
import { API_BASE } from '@/utils/env'
import { cronMatch } from '@/utils/schedule'

/**
 * 行协议转义还原：后端 yield T:/RN: 等行前，会把 payload 中的
 * \ → \\、\n → \\n、\r → \\r 转义，避免载荷内换行破坏行分隔。
 * 前端解析行后调用此函数还原。
 * @see backend/core/agent_runtime.py `_esc`
 */
function _unesc(s: string): string {
  return s.replace(/\\r/g, '\r').replace(/\\n/g, '\n').replace(/\\\\/g, '\\')
}

/** 携带行级发言方的输出行前缀（顺序敏感：RN:/TS:/TD: 须在 T:/R: 之前匹配） */
const _TAGGED_PREFIXES = ['RN:', 'TS:', 'TD:', 'N:', 'T:', 'C:', 'R:', 'F:', 'E:']

/**
 * 解析行级发言方：新协议 `<PREFIX>:<agent_id>|<payload>`，首段为整数时取该行 agent_id；
 * 首段非整数 / 无竖线 → 视为旧协议（aid=null），归属回落当前 curAgent。
 * body 已去掉前缀（保留尾部换行）。
 */
function _splitTagged(line: string): { prefix: string; aid: number | null; body: string } {
  for (const p of _TAGGED_PREFIXES) {
    if (line.startsWith(p)) {
      let body = line.slice(p.length)
      const nl = body.endsWith('\n') ? '\n' : ''
      if (nl) body = body.slice(0, -1)
      const sep = body.indexOf('|')
      if (sep >= 0 && /^-?\d+$/.test(body.slice(0, sep))) {
        return { prefix: p, aid: Number(body.slice(0, sep)), body: body.slice(sep + 1) + nl }
      }
      return { prefix: p, aid: null, body: line.slice(p.length) }
    }
  }
  return { prefix: '', aid: null, body: line }
}

/** 判断字符串是否为「工具调用 ID」形态（被误填进工具名位时的兜底识别）。
 *  上游标准 / 伪协议调用 id 均以 `call_` 开头；后端自生成的结果 id
 *  （file_patch_32_… / cmd_run_16_…）不以 call_ 开头，不算畸形名。 */
function _looksLikeToolCallId(name: string | undefined, tcId?: string): boolean {
  if (!name) return false
  if (tcId && name === tcId) return true
  return /^call_[A-Za-z0-9]/.test(name)
}

/** 工具进入执行阶段后，超过该时长仍未收到 R: 结果 → 前端视为挂死兜底（不再计入运行中/执行中） */
const TOOL_PENDING_TIMEOUT = 180_000

/**
 * 剥离 <continue> 续跑标记（大小写/标签内空白不敏感）。
 * 快通道 system prompt 会让模型在任务未结束时输出该标记，后端据此切换慢通道；
 * 标记本身任何情况下都不允许出现在对话界面或持久化内容里。
 * @see backend/core/agent_runtime.py `strip_continue`
 */
export function stripContinueTag(s: string | null | undefined): string {
  return (s || '').replace(/<\s*continue\s*>/gi, '')
}

// 结束流式 assistant 的空占位逻辑已统一收敛到 _finishRun 兜底清理（串并穿插输出下，
// 一刀切关末尾会关错发言者；改由 SPEAK:/A2A: 按 agent 定位关闭 + 运行收尾统一清理）。

/** 从末尾往前找指定 agent **仍在流式**的 assistant 索引（越过工具行/信封/其它 agent 的消息，止于 user 边界）。
 *  串并穿插输出下按 agent 归属定位；发言者切走（SPEAK:/A2A:/F:）即闭合泡泡，
 *  故只有"同一段连续输出"内的行能命中，该 agent 再次被唤起时会新开泡泡。 */
function _lastStreamingAssistantIdx(msgs: RichMsg[], agentId: number | null | undefined): number {
  if (agentId == null) return -1
  for (let i = msgs.length - 1; i >= 0; i--) {
    const m = msgs[i] as any
    if (m.role === 'user') break
    if (m.role === 'assistant' && m.streaming && (m.agent_id ?? null) === agentId) return i
  }
  return -1
}

/** 找本轮内可续写的流式 assistant（T:/RN:/E: 等文本行的归属目标）：
 *  1) 该 agent 存在 streaming 消息（_lastStreamingAssistantIdx 定位）；
 *  2) 且它之后（本轮内）没有该 agent 自己的工具行——工具调用是段落边界，
 *     工具后的正文/思考应新开一条（对齐历史版本"工具前解说 / 工具后总结分段、不混一条"）。
 *  同一 agent 的一段连续输出内（发言者未切走）分批送达的内容仍汇成一段；
 *  发言者一旦切走/本轮定稿，泡泡已闭合不再命中 → 新发言新开一段，工具前后也不拼接。 */
function _resumableAssistantOf(msgs: RichMsg[], agentId: number | null | undefined): RichMsg | null {
  const i = _lastStreamingAssistantIdx(msgs, agentId)
  if (i < 0) return null
  for (let j = i + 1; j < msgs.length; j++) {
    const r = (msgs[j] as any).role
    if (r === 'user') break
    if ((r === 'tool_call' || r === 'tool_result') && ((msgs[j] as any).agent_id ?? null) === agentId) return null
  }
  return msgs[i]
}

// 集群编排命令结果 → 需要刷新的画布/智能体（保持画布不残留旧内容）
const CLUSTER_REFETCH = new Set([
  'cluster.create_agent', 'cluster.update_agent', 'cluster.delete_agent',
  'cluster.create_canvas', 'cluster.delete_canvas',
  'cluster.add_node', 'cluster.remove_node', 'cluster.connect', 'cluster.disconnect',
])

// 消息类型扩展：除了 role/user/assistant，还能有 tool_call_card / tool_result_card / a2a 信封
export interface RichMsg {
  role: 'user' | 'assistant' | 'tool_call' | 'tool_result' | 'a2a'
  content?: string
  reasoning?: string    // 深度思考模型的思考过程（<thinking>）
  streaming?: boolean
  tool_call_id?: string
  name?: string        // tool_call 的工具名
  args?: any           // tool_call 的参数
  result?: any         // tool_result 的执行结果
  envelope?: any       // a2a 消息信封（a2a-lite/0.1）
  ts?: string
  startedAt?: number    // 流式开始毫秒时间戳（前端思考计时用，不依赖后端 ts）
  endedAt?: number      // 流式结束毫秒时间戳（用于计算最终用时，避免重挂载后 Date.now() 漂移）
  relay?: boolean      // 已弃用（仅历史数据兼容）；显示不再依赖它，归属只按 agent_id / a2a 信封解析
  agent_id?: number
  notice?: string        // 上限/中止提醒标记：round_limit / retry_limit / tool_loop；独立可见气泡
  from_agent_id?: number  // a2a 信封额外字段：发送方 agent_id
  to_agent_id?: number    // 用户消息接收方：发送时下拉框选中的智能体（对话区按它过滤"接收的消息"）
  // purpose=share 的截图：data URL 直接落在 tool_result 上，前端渲染缩略图并落库到 AppData 对话记录
  image_data_url?: string
  image_content_type?: string
  purpose?: string
  // 历史兼容：上游 IMAGE: 流式行留下的本地文件路径数组，fetch 时映射到 image_refs
  images?: string[]
  /** 统一的图片引用列表（后端 I: 行 / 持久化 images 字段）。
   *  type="data_url" → src 是 data:image/...base64 直接渲染
   *  type="file" → src 是本地绝对路径，前端通过 /api/fs/image 加载 */
  image_refs?: Array<{ type: 'data_url' | 'file'; src: string }>
  /** agent.spawn 的子智能体运行事件（运行中由 SUB: 行实时追加；
   *  历史会话由 tool 消息 sub_process 字段经 hydrateHistoryMsgs 恢复），
   *  事件格式：{t:'round',n,of} | {t:'call',name,args_preview} | {t:'done',name,ok,preview} | {t:'note',text} */
  sub_process?: any[]
}

// —— cron 匹配统一收敛到 utils/schedule.ts（UI 与运行时同一套能力，避免"界面能选、运行时不匹配"）
export { cronMatch } from '@/utils/schedule'

const SCHED_FIRED_KEY = 'agent-cluster.scheduler.fired'
const SCHED_LAST_KEY = 'agent-cluster.scheduler.last-run'

/** 最后活动时间：最后一条消息 ts → created_at → epoch(id)，用于上新下旧排序 */
export function convLastTs(c: any): string {
  // ⚠️ 精简列表优化：后端 GET /api/conversations 返回的精简版本已带 last_ts 摘要字段，
  // 优先用它避免扫整个 messages 数组（精简列表没有 messages，扫了也白扫）。
  // 完整会话（点击加载后）回退到 messages 扫描以保持兼容。
  if (c?.last_ts) return c.last_ts
  const msgs = c?.messages || []
  let last = ''
  for (const m of msgs) {
    if (m.ts && m.ts > last) last = m.ts
  }
  return last || c?.created_at || String(c?.id ?? 0).padStart(20, '0')
}

/** 把后端 ISO（可能无时区）转为 Date，无时区按 UTC 解释 */
export function parseTs(s: string): Date | null {
  if (!s) return null
  const iso = /Z$|[+-]\d{2}:\d{2}$/.test(s) ? s : s + 'Z'
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? null : d
}

/** 会话底部时间：今天 HH:MM / 今年 MM-DD HH:MM / 否则 YYYY-MM-DD HH:MM */
export function convTimeLabel(c: any): string {
  const d = parseTs(convLastTs(c))
  if (!d) return ''
  const pad = (n: number) => String(n).padStart(2, '0')
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`
  const now = new Date()
  if (d.toDateString() === now.toDateString()) return hm
  if (d.getFullYear() === now.getFullYear()) return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`
}

/** 按最后消息时间降序（上新下旧），兜底 id 降序 */
export function sortConvsByActivity(list: any[]): any[] {
  return [...list].sort((a: any, b: any) => {
    const la = convLastTs(a), lb = convLastTs(b)
    if (la !== lb) return la < lb ? 1 : -1
    return (b.id || 0) - (a.id || 0)
  })
}

/** 判断消息是否适合做会话标签预览（跳过协议/工具噪音，与后端 _is_preview_worthy 对齐） */
function _isPreviewWorthy(m: any): boolean {
  if (!m || typeof m !== 'object') return false
  const role = m.role
  if (role === 'a2a' || role === 'tool') return false
  const content: any = m.content
  if (typeof content !== 'string') return false
  const stripped = content.trim()
  if (!stripped) return false
  // A2A 协议转发消息（集群内 agent-to-agent 信封）
  if (stripped.startsWith('【A2A 协议消息】')) return false
  // 纯 JSON/数组内容（工具返回值）
  if (stripped.startsWith('{') || stripped.startsWith('[')) return false
  return role === 'user' || role === 'assistant'
}

/** 会话展示名：优先用后端返回的 last_preview 摘要字段（精简列表没有 messages），
 *  其次扫 messages 里最新有内容的 user/assistant 自然语言消息，单行截 20 字；无消息回退 c.name。 */
export function convDisplayName(c: any): string {
  // 精简列表已带 last_preview（后端已过滤 A2A/tool/协议转发），直接用
  if (c?.last_preview) {
    const t = c.last_preview.replace(/\s+/g, ' ').trim()
    if (t) return t.length > 20 ? t.slice(0, 20) + '…' : t
  }
  // 回退：扫 messages，跳过 a2a/tool/协议转发/JSON 工具结果
  const msgs = c?.messages || []
  for (let i = msgs.length - 1; i >= 0; i--) {
    const m = msgs[i]
    if (!_isPreviewWorthy(m)) continue
    const t = (m.content as string).replace(/\s+/g, ' ').trim()
    if (!t) continue
    return t.length > 20 ? t.slice(0, 20) + '…' : t
  }
  return c?.name || '新对话'
}

/** 解析 cluster.send_message 的 to_agent（id → 名称精确 → 名称包含），镜像后端 _resolve_target */
function resolveAgentId(to: any): number | null {
  if (to == null || String(to).trim() === '') return null
  const list = useAgentStore().list
  const n = Number(to)
  if (!Number.isNaN(n)) {
    const byId = list.find((a: any) => a.id === n)
    if (byId) return byId.id
  }
  const s = String(to)
  const exact = list.find((a: any) => a.name === s)
  if (exact) return exact.id
  const part = list.find((a: any) => (a.name || '').includes(s))
  return part ? part.id : null
}

// 特殊工具（不走后端 commandsMeta，如 handoff 由 A2A 协议特殊注入，仅界面展示用）
const SPECIAL_TOOL_LABELS: Record<string, string> = {
  'cluster.handoff': '🤝 A2A 移交',
}

// 前端 emoji 兜底：当后端 meta 没有 label（新插件/技能未配置 zh_Hans label）时，
// 按工具名关键词推断 emoji，保证工具行始终有视觉辨识度。
// 后端 COMMAND_CN_LABELS 已带精准 emoji，这里仅覆盖 plugins/skills 等缺 label 的场景。
const _EMOJI_FALLBACK: Array<[RegExp, string]> = [
  // 文件类
  [/^file\.read/, '📖'],
  [/^file\.write/, '✍️'],
  [/^file\.delete/, '🗑'],
  [/^file\.replace/, '🔄'],
  [/^file\.patch/, '🩹'],
  [/^file\.structure/, '📁'],
  [/^file\.search/, '🔍'],
  [/^file\.find/, '🔎'],
  [/^file\./, '📄'],
  // 命令类
  [/^cmd\.run/, '🚀'],
  [/^cmd\.bg_list/, '📋'],
  [/^cmd\.bg_stop/, '🛑'],
  [/^cmd\.bg_log/, '📜'],
  [/^cmd\./, '⚙️'],
  // cluster 类（按具体动作细分）
  [/^cluster\.list_agents/, '👥'],
  [/^cluster\.create_agent/, '🤖'],
  [/^cluster\.update_agent/, '✏️'],
  [/^cluster\.delete_agent/, '🗑'],
  [/^cluster\.list_canvases/, '🎨'],
  [/^cluster\.create_canvas/, '🌟'],
  [/^cluster\.delete_canvas/, '🗑'],
  [/^cluster\.get_canvas/, '👁'],
  [/^cluster\.add_node/, '📌'],
  [/^cluster\.remove_node/, '❌'],
  [/^cluster\.connect/, '🔗'],
  [/^cluster\.disconnect/, '✂️'],
  [/^cluster\.list_rules/, '📜'],
  [/^cluster\.create_rule/, '📋'],
  [/^cluster\.update_rule/, '✏️'],
  [/^cluster\.delete_rule/, '🗑'],
  [/^cluster\.send_message/, '📨'],
  [/^cluster\.handoff/, '🤝'],
  [/^cluster\./, '🎯'],
  // 工作区类
  [/^workspace\.search/, '🌐'],
  [/^workspace\./, '🌍'],
  // 通用关键词（plugins / skills）
  [/browser|navigate|web|page/i, '🌐'],
  [/screenshot|capture|photo/i, '📸'],
  [/http|request|fetch|api|url/i, '🌐'],
  [/search|find|grep|query/i, '🔍'],
  [/write|create|generate|make|build/i, '✍️'],
  [/delete|remove|erase/i, '🗑'],
  [/run|exec|cmd|shell|bash/i, '🚀'],
  [/read|view|get|fetch/i, '📖'],
  [/code|edit|patch|fix/i, '🛠'],
  [/image|img|picture|photo/i, '🖼'],
  [/video|media|movie/i, '🎬'],
  [/audio|voice|speech/i, '🎙'],
  [/math|calc|compute|number/i, '🧮'],
  [/data|json|csv|table|sql/i, '📊'],
  [/email|mail|message/i, '📨'],
  [/file|path|dir|folder/i, '📁'],
  [/skill/i, '🧠'],
  [/plugin/i, '🔌'],
  [/agent/i, '🤖'],
  [/canvas|board|node/i, '🎨'],
]
function _inferEmoji(name: string): string {
  for (const [re, e] of _EMOJI_FALLBACK) {
    if (re.test(name)) return e + ' '
  }
  return '🔧 '
}

// —— 清洗正则：无论 settings meta 是否已加载，始终生效 ——
const _PSEUDO_TAG_RE = /<\|[^|]*\|>/g
const _COMMENTARY_TAIL_RE = /commentary\s*:?/g
const _GARBAGE_PREFIX_RE = /^(functions?)\./i
const _TRAILING_JUNK_RE = /[^a-zA-Z0-9._-]+$/

/** 从脏工具名字符串中提取真正的工具名（两阶段策略，与后端 _clean_tool_name 同源）：
 *  阶段 1（始终生效）：正则剥掉已知垃圾模式——不依赖 settings 加载。
 *  阶段 2（settings 已加载时）：在清洗后字符串里查 known names 子串，精确捞回工具名。 */
function _sanitizeToolName(name: string | undefined): string {
  if (!name) return ''
  // —— 阶段 1：纯正则清洗（始终生效）——
  let s = name.replace(_PSEUDO_TAG_RE, '')
  s = s.replace(_GARBAGE_PREFIX_RE, '')
  s = s.replace(_COMMENTARY_TAIL_RE, '')
  s = s.replace(_TRAILING_JUNK_RE, '').trim().replace(/[:\-_]+$/g, '')

  // —— 阶段 2：有 known names → 规范化 + 子串匹配兜底 ——
  // 后端 meta key 用点号（file.read / cmd.run），但 LLM function name 因 API 限制只能是
  // 下划线（file_read / cmd_run）。这里把下划线/连字符变体映射回点号规范名，才能命中
  // 中文 label（COMMAND_CN_LABELS）与特殊工具判断（skill.invoke / agent.spawn 等）。
  const knownMap = new Map<string, string>()
  try {
    const st = useSettingsStore()
    for (const meta of [st.commandsMeta, st.pluginsMeta, st.skillsMeta]) {
      if (!meta) continue
      for (const k of Object.keys(meta)) {
        knownMap.set(k, k)
        knownMap.set(k.replace(/\./g, '_'), k)
        knownMap.set(k.replace(/\./g, '-'), k)
        knownMap.set(k.replace(/_/g, '-'), k)
        knownMap.set(k.replace(/_/g, '.'), k)
      }
    }
  } catch { /* store 还没初始化 → 跳过阶段 2 */ }

  if (knownMap.size) {
    if (knownMap.has(s)) return knownMap.get(s)!
    // 子串兜底：按变体长度降序匹配（长变体优先，避免短名误吃长名片段）
    for (const [variant, orig] of [...knownMap.entries()].sort((a, b) => b[0].length - a[0].length)) {
      if (variant && s.includes(variant)) return orig
    }
  }
  return s || name
}

// 工具名 → 能力元数据（按清洗后的名字查；别名兼容已在 _sanitizeToolName 里处理。
// 兜底再做下划线↔点号变体查询，防止个别场景仍拿到下划线形式）
function _resolveToolMeta(name: string): any {
  const s = useSettingsStore()
  const variants = [name]
  if (name.includes('_')) variants.push(name.replace(/_/g, '.'))
  if (name.includes('.')) variants.push(name.replace(/\./g, '_'))
  for (const n of variants) {
    const m = s.commandsMeta?.[n] || s.pluginsMeta?.[n] || s.skillsMeta?.[n]
    if (m) return m
  }
  return undefined
}
/** 从原始（可能不完整的）JSON 字符串片段里正则提取 skill_name 值。 */
const _RAW_SKILL_NAME_RE = /"skill_name"\s*:\s*"((?:[^"\\]|\\.)*)"?/
function _extractSkillName(rawArgs: any): string {
  if (!rawArgs) return ''
  // 完整 args 对象
  if (typeof rawArgs === 'object') {
    const sn = rawArgs.skill_name
    if (typeof sn === 'string' && sn.trim()) return sn.trim()
    // 兜底 _raw 字段
    if (typeof rawArgs._raw === 'string' && rawArgs._raw) {
      const m = _RAW_SKILL_NAME_RE.exec(rawArgs._raw)
      if (m?.[1]) return m[1].trim()
    }
    return ''
  }
  // 纯字符串（流式 args 片段）
  if (typeof rawArgs === 'string') {
    const m = _RAW_SKILL_NAME_RE.exec(rawArgs)
    if (m?.[1]) return m[1].trim()
  }
  return ''
}

/** 工具名 → 中文能力标签（画布气泡 / 聊天工具行 / 列表卡片共用）
 *  优先用后端 meta.label（已带 emoji），没有时按工具名关键词推断 emoji + 原名。
 *  当 name 是 skill.invoke 且传了 args 时，显示具体被调用的技能名称。 */
export function toolLabel(name: string | undefined, args?: any): string {
  if (!name) return ''
  // 工具名位误为调用 ID（call_…）→ 不把 ID 渲染成工具名，回退通用标签
  if (_looksLikeToolCallId(name)) return '🔧 工具调用'
  const clean = _sanitizeToolName(name)

  // skill.invoke → 显示具体技能名
  if (clean === 'skill.invoke') {
    const sn = _extractSkillName(args)
    if (sn) {
      try {
        const s = useSettingsStore()
        const sm = s.skillsMeta?.[sn]
        if (!sm) {
          // 尝试别名
          const alt = sn.includes('_') ? sn.replace(/_/g, '-') : sn.replace(/-/g, '_')
          if (alt && s.skillsMeta?.[alt]) return '🔧 ' + s.skillsMeta[alt].label
        }
        if (sm?.label) return '🔧 ' + sm.label
      } catch { /* store 未就绪 → 跳过 */ }
      // 没 meta → 直接显示 skill_name
      return '🔧 ' + sn
    }
    // 还没拿到 skill_name（如参数还在流式中）→ 先显示通用标签
    return '🔧 调用技能'
  }

  // agent.spawn → 显示派生的子智能体名称（类似 skill.invoke 显示具体技能名）
  if (clean === 'agent.spawn') {
    const sn = args && typeof args === 'object' ? String(args.name || '').trim() : ''
    if (sn) return '🐣 子智能体 · ' + sn
    return '🐣 派生子智能体'
  }

  if (SPECIAL_TOOL_LABELS[clean]) return SPECIAL_TOOL_LABELS[clean]
  const meta = _resolveToolMeta(clean)
  if (meta?.label) {
    // 后端 label 已经带 emoji → 直接用
    if (/[\p{Emoji_Presentation}\p{Emoji}]/u.test(meta.label)) return meta.label
    // 后端 label 没带 emoji → 前端补一个
    return _inferEmoji(clean) + meta.label
  }
  // 完全没 meta → emoji + 原名（去前缀）
  const bare = clean.replace(/^(file|cmd|cluster|browser|http|tool|plugin|skill)\./i, '')
  return _inferEmoji(clean) + (bare || clean)
}

/** 工具名是否属于"文件操作"类工具（有 path 参数，需在工具行显示文件名） */
const FILE_TOOL_NAMES = new Set([
  'file.write', 'file.read', 'file.patch', 'file.replace', 'file.delete',
  'file.structure', 'file.search', 'file.move', 'file.copy',
])

/** 真正会改动磁盘文件的工具：执行完成后广播事件，让打开的工作区面板立即刷新 */
const MUTATING_FILE_TOOLS = new Set([
  'file.write', 'file.patch', 'file.replace', 'file.delete', 'file.move', 'file.copy',
])

/** 从原始（可能不完整的）JSON 字符串片段里正则提取文件路径值。
 *  用于参数流式阶段：JSON 还没闭合（如 '{"path": "/foo/ba'），
 *  正则允许引号未闭合，能拿到已流出的部分路径，让工具名旁立即显示文件名。
 *  捕获到的内容用 JSON.parse 解码（补闭合引号），正确处理 `\\` 等转义（Windows 路径 C:\Users）。 */
const _RAW_PATH_RE = /"(path|file_path|file|root)"\s*:\s*"((?:[^"\\]|\\.)*)"?/g
function _extractPathFromRaw(rawArgs: string, keys?: string[]): string {
  if (!rawArgs) return ''
  for (const m of rawArgs.matchAll(_RAW_PATH_RE)) {
    if (keys && !keys.includes(m[1])) continue
    const val = m[2]
    if (!val) continue
    try { return JSON.parse('"' + val + '"').trim() }
    catch { return val.trim() }
  }
  return ''
}

/** 从工具参数中提取文件相关路径，用于在工具行名后显示"（文件名）"
 *  - file.* 类：取 path / file_path / file / root 参数
 *  - 其他工具：取 path / file / file_path 参数（如 browser_control screenshot 也有 file 字段）
 *  - 流式未完成阶段：从 args._raw（原始 JSON 片段）正则提取已流出的路径
 *  - args.fileName：调用方已记住的路径（流式窗口截断后仍可用）优先返回
 */
export function extractToolFileName(toolName: string | undefined, args: any): string {
  if (!toolName) return ''
  const clean = _sanitizeToolName(toolName)
  if (!clean) return ''
  if (args && typeof args === 'object') {
    // 调用方已解析/记住的路径（工具行在流式阶段滚动更新时用它保持文件名不闪断）
    const fn = args.fileName
    if (typeof fn === 'string' && fn.trim()) return fn.trim()
    // 文件操作类工具 → 优先 path / 目录类工具取 root
    if (FILE_TOOL_NAMES.has(clean)) {
      const p = args.path || args.file_path || args.file || args.root
      if (typeof p === 'string' && p.trim()) return p.trim()
    }
    // 通用兜底：很多工具返回 file 字段（如 screenshot），或者有 path 参数
    const f = args.file || args.file_path || args.path
    if (typeof f === 'string' && f.trim()) return f.trim()
    // 流式未完成阶段：JSON 还没闭合，从原始片段正则提取已流出的路径
    if (typeof args._raw === 'string' && args._raw) {
      const p = _extractPathFromRaw(args._raw, FILE_TOOL_NAMES.has(clean)
        ? ['path', 'file_path', 'file', 'root'] : ['path', 'file_path', 'file'])
      if (p) return p
    }
  }
  return ''
}

/** 工具行的文件名：优先用流式阶段记住的 fileName（TD 首尾窗口滚动后仍保留），
 *  否则从参数（含未闭合的 _raw 片段）现算。工具行各个渲染点统一走这里。 */
export function toolFileNameOf(t: any): string {
  if (!t) return ''
  const sticky = typeof t.fileName === 'string' ? t.fileName.trim() : ''
  if (sticky) return sticky
  return extractToolFileName(t.name, t.args && typeof t.args === 'object' ? t.args : {})
}

/** 循环窗口：按固定窗口大小 W 把长字符串切成"一行一行覆盖"的效果。
 *  - len ≤ W → 完整显示（第一行正在填）
 *  - len % W === 0 → 刚好填满一行，显示最近完整一行 slice(-W)
 *  - 其他 → 显示当前这轮（从刚清空后的位置继续填）
 *  应用场景：深度思考流式单行显示，填满即清空、重新从头填。 */
export function cyclicWindow(text: string, W = 70): string {
  const s = (text || '').replace(/\s+/g, ' ').trim()
  if (!s) return ''
  const len = s.length
  if (len <= W) return s
  const mod = len % W
  if (mod === 0) return s.slice(-W)          // 刚好整除 → 显示最后完整一行
  const completeRows = Math.floor(len / W)
  return s.slice(completeRows * W)             // 显示当前这轮（正在填）
}

/** 消息 → 工具归属分组：assistant 索引 → 其后连续的工具卡片（同 agent_id）。
 *  分几轮调用工具时，轮与轮之间只起"锚点/占位"作用的空 assistant 视为透明，
 *  跨过它把前后的工具并成一组 → 聊天区只渲染一条工具行，智能体输出正文时界面更整洁。
 *
 *  「透明」判定（key）：无正文即视为占位——只要 content 为空就是锚点，即使 reasoning 有值
 *  也算透明。原因：assistant 每次被唤起都会带 reasoning（思考流水），LLM 在多次工具调用之间
 *  会持续注入 reasoning 而不更新正文，此时若把 reasoning 也当作"有内容"就不透明，
 *  会把一整轮内连续的 tool_call 拆成多条工具行（视觉上就是"多个工具行没被折叠到一起"）。
 *  只有真正产出了正文（content 非空）才算这一轮的"答复"，才算天然轮次分隔。
 *  已认领的工具不会被后面的 assistant 重复分组（消费到哪条消息就从下一条继续）。 */
export function buildToolGroups(msgs: any[]): Map<number, any[]> {
  const map = new Map<number, any[]>()
  const isPlaceholderAssistant = (n: any) =>
    !!n && n.role === 'assistant' && !(n.content || '').trim()
  let i = 0
  while (i < msgs.length) {
    const m = msgs[i]
    if (!m || m.role !== 'assistant') { i++; continue }
    const bucket: any[] = []
    let j = i + 1
    let lastTool = -1
    while (j < msgs.length) {
      const n = msgs[j]
      if ((n.role === 'tool_call' || n.role === 'tool_result') && n.agent_id === m.agent_id) {
        bucket.push(n); lastTool = j; j++
      } else if (isPlaceholderAssistant(n) && n.agent_id === m.agent_id) {
        j++   // 轮次间的空占位 assistant（可能带 reasoning）→ 透明，继续向后合并
      } else {
        break
      }
    }
    if (bucket.length) map.set(i, bucket)
    i = lastTool >= 0 ? lastTool + 1 : i + 1
  }
  return map
}

/** 能力调用流式状态：args=正在接收参数（流式未完）→ exec=参数收齐、执行中 */
export interface ToolCallPhase {
  name: string
  phase: 'args' | 'exec'
  streamingArgs?: string   // 参数流式中：累计到当前的原始 JSON 字符串片段
  fileName?: string        // 参数里解析出的文件路径：一旦识别即记住，不再随流式窗口/阶段变化丢失
}

// ============ 落库历史水合：后端落库格式 → 渲染格式（tool_call/tool_result） ============
// 落库单通道化后，后端按 OpenAI 契约写消息：
//   · 每轮 assistant 带 tool_calls（OpenAI 格式 [{id,type,function:{name,arguments}}]，仅中间轮）；
//   · 工具结果为紧随的 role='tool' 消息（{tool_call_id, content, images?}）；
//   · 运行收尾时最终 assistant 聚合 tool_history=[{name,args,result}]（覆盖全部轮次）。
// 而聊天区/画布的工具行渲染只认 tool_call/tool_result 角色（流式时由 C:/R: 行现场合成），
// 会话重开/切换后从后端拉到的落库数组若不水合，工具行就消失（只剩正文没有过程）。
// 水合规则（按 user 消息分段）：
//   · role='tool' 的原始结果消息不直接渲染（结果已聚合进 tool_history）→ 移除；
//   · 段内存在带 tool_history 的 assistant（最终回复）→ 以 tool_history 为准合成
//     tool_call/tool_result 对挂在它后面（与流式"锚点 assistant + 工具行"同构），
//     tool_call_id / image_refs 按落库顺序从段内 role='tool' 消息回填；
//   · 段内没有 tool_history（运行中断只有中间轮）→ 按 assistant.tool_calls 精确 id 配对合成；
//   · 每条输出消息打 _rawIdx（原始落库索引），deleteMessage/undo 等按索引操作后端数组的接口用它换算。
// 幂等：已含 tool_call 的数组视为已水合，原样返回。
function _stampRaw(m: any, rawIdx: number): any {
  if (m && typeof m === 'object') m._rawIdx = rawIdx
  return m
}

/** 段内合成一对 tool_call/tool_result 并推入 out（agent_id 归属所属 assistant） */
function _pushSynthPair(out: any[], tcId: string, name: string, args: any, result: any,
  images: any[] | null, agentId: number | undefined, ts: string | undefined,
  subProcess?: any[] | null, rawIdx?: number) {
  const tcMsg: any = { role: 'tool_call', content: '', name, tool_call_id: tcId, args: args || {}, ts, agent_id: agentId ?? undefined }
  // 继承父 assistant 的原始落库下标：供压缩摘要按 split 隐藏时把同段合成配对一起隐藏
  // （合成配对无独立落库行；右键菜单/撤销只作用于 assistant/user 消息，不会误用此下标）
  if (rawIdx != null) tcMsg._rawIdx = rawIdx
  // agent.spawn 的子智能体运行事件（后端落库在 tool 消息 sub_process 字段）→ 挂回合成 tool_call
  if (Array.isArray(subProcess) && subProcess.length) tcMsg.sub_process = subProcess
  out.push(tcMsg)
  const rMsg: any = { role: 'tool_result', content: '', tool_call_id: tcId, result: result ?? {}, ts, agent_id: agentId ?? undefined }
  if (rawIdx != null) rMsg._rawIdx = rawIdx
  if (Array.isArray(images) && images.length) rMsg.image_refs = images
  out.push(rMsg)
}

export function hydrateHistoryMsgs(raw: any[]): any[] {
  if (!Array.isArray(raw) || !raw.length) return raw
  if (raw.some(m => m && m.role === 'tool_call')) return raw
  const out: any[] = []
  const n = raw.length
  let i = 0
  while (i < n) {
    if (raw[i]?.role === 'user') { out.push(_stampRaw(raw[i], i)); i++; continue }
    // 本段 [i, e)：直到下一条 user（含 a2a / assistant / tool 等全部非 user 消息）
    let e = i
    while (e < n && raw[e]?.role !== 'user') e++
    // 段内原始 tool 结果池（按落库顺序；tool_history 与其一一对应，用于回填 id 与图片）
    const pool: { m: any; used: boolean }[] = []
    let hasFinal = false
    for (let k = i; k < e; k++) {
      const m = raw[k]
      if (m?.role === 'tool') pool.push({ m, used: false })
      if (m?.role === 'assistant' && Array.isArray(m.tool_history) && m.tool_history.length) hasFinal = true
    }
    let nextTool = 0
    const takeTool = () => (nextTool < pool.length ? pool[nextTool++] : null)
    for (let k = i; k < e; k++) {
      const m = raw[k]
      if (!m || m.role === 'tool') continue
      out.push(_stampRaw(m, k))
      if (m.role !== 'assistant') continue
      // 最终 assistant：tool_history 全量聚合（优先，避免与中间轮重复）
      if (Array.isArray(m.tool_history) && m.tool_history.length) {
        for (const h of m.tool_history) {
          const t = takeTool()
          _pushSynthPair(out,
            t?.m?.tool_call_id || `hist-${k}-${nextTool}`,
            h?.name || '?', h?.args || {}, h?.result ?? {},
            t?.m?.images || null, m.agent_id, m.ts, t?.m?.sub_process || null, k)
        }
      } else if (!hasFinal && Array.isArray(m.tool_calls) && m.tool_calls.length) {
        // 无最终回复的段（运行中断）：按中间轮 OpenAI tool_calls 精确 id 配对
        for (const tc of m.tool_calls) {
          const tcId = tc?.id || `hist-${k}-${nextTool}`
          let args: any = {}
          const argRaw = tc?.function?.arguments
          if (typeof argRaw === 'string') { try { args = JSON.parse(argRaw) } catch { args = { _raw: argRaw } } }
          else if (argRaw && typeof argRaw === 'object') args = argRaw
          const t = pool.find(x => !x.used && x.m?.tool_call_id === tcId)
          if (t) { t.used = true; nextTool = Math.max(nextTool, pool.indexOf(t) + 1) }
          let result: any = {}
          const rc = t?.m?.content
          if (rc != null) { try { result = JSON.parse(rc) } catch { result = { _raw: rc } } }
          _pushSynthPair(out, tcId, tc?.function?.name || '?', args, result, t?.m?.images || null, m.agent_id, m.ts, t?.m?.sub_process || null, k)
        }
      }
    }
    i = e
  }
  return out
}

export const useConvStore = defineStore('conv', {
  state: () => ({
    list: [] as any[],
    current: null as number | null,
    // —— 流式状态：按会话隔离（同一智能体/画布在不同会话中互相独立、可同时运行）——
    // 下划线开头的字段是各会话的流式状态，通过下方 getter 以「当前会话」为视角暴露给
    // 消费者（聊天区/画布只看当前会话）。streamingConvIds 记录正在流式的会话集合。
    streamingConvIds: new Set<number>(),
    // —— 按「会话 + 智能体」隔离的运行状态（同一会话多智能体可并发流式输出）——
    // runKey = `${cid}:${agentId}`
    _ctrls: new Map<string, AbortController>(),                 // runKey → 独立的 AbortController
    _runAgents: {} as Record<number, Set<number>>,              // 会话 → 正在流式运行的 agentId 集合
    _runSpeaker: {} as Record<string, number | null>,            // runKey → 该运行内的当前发言者（SPEAK 按运行隔离）
    _runSeq: {} as Record<string, number>,                      // runKey → 已消费的事件序号（断连续订用）
    _runParts: {} as Record<string, Set<number>>,               // runKey → 该运行参与过的 agent（收尾按归属清理）
    _speakingAgent: {} as Record<number, number | null>,        // 会话 → 当前发言智能体
    // 并行模式下可以同时有多个发言智能体（一个发送方同时唤起 N 个接收方）。
    // speakingAgents 是集合，画布节点靠它做 "speaking" 高亮；
    // speakingAgent 保留为"最近一个"，供聊天区等只关心单一发言者的逻辑兼容。
    _speakingAgents: {} as Record<number, Set<number>>,         // 会话 → 并行发言集合
    _originSpeaker: {} as Record<number, number | null>,        // 会话 → 本轮集群调用的源头发送者（切回源头时恢复可见段）
    // 会话 → 运行时锁定的执行模式（镜像后端 turn._locked_exec_mode：会话开始后切模式不影响本轮）。
    // 串行 = speakingAgents 替换（同时只有一个高亮）；并行 = 累加（多个接收方同时高亮）。
    _execModeLocked: {} as Record<number, string | null>,

    _handoffActive: new Set<number>(),                          // 正在 cluster.handoff / A2A 接力的会话集合
    _callEdges: {} as Record<number, { from: number; to: number; tcId: string }[]>, // 会话 → call 进行中的连线流动
    // 能力调用流式状态：会话 → (agent_id → { name, phase })
    //   phase='args' → 名称已确定、参数还在流（TS: 行）
    //   phase='exec' → 参数收齐（C: 行），工具执行中
    // R: 收到该 agent 最后一个结果后移除该条（见 toolPending）
    _toolCalls: {} as Record<number, Record<number, ToolCallPhase>>,
    // 会话 → 本批未返回结果的工具数（agent_id → 数量，C: +1，R: -1）
    // 一次性调用多个工具时，第一个 R: 不能立刻清掉 toolCalls，
    // 否则画布节点的"执行中"状态提前消失 → 渲染成空白气泡
    _toolPending: {} as Record<number, Record<number, number>>,
    // 会话 → agent_id → 工具进入 exec 阶段的时间戳（ms）；超过 TOOL_PENDING_TIMEOUT 仍无 R: 结果视为挂死兜底
    _toolPendingSince: {} as Record<number, Record<number, number>>,
    selectedAgentId: null as number | null, // 节点💬直接对话选中的智能体
    focusChatAt: 0,                          // 触发对话区聚焦输入框
    running: false,                          // 手动链路运行中（定时计划不依赖它，见 initScheduler）
    runCanvasId: null as number | null,
    _timer: null as ReturnType<typeof setTimeout> | null,
    _schedStarted: false,                    // 常驻调度只启动一次（多窗口下只有主窗口会启动）
    _fired: {} as Record<string, string>,    // 防重 {agentId: 'YYYY-M-DTHH:MM'}（持久化到 localStorage）
    _lastRun: {} as Record<string, number>,  // 最近一次定时触发的时间戳（catch_up 判定用）
    _schedQueue: [] as any[],                // 会话正忙时暂存的待触发项

    _sendError: {} as Record<number, boolean>, // 会话 → 本轮 send 是否出现错误（E: 行 / 异常）
    _adopting: new Set<number>(), // 正在接管恢复的后端运行会话（防重复订阅）
    _beforeUnloadBound: false,   // beforeunload 监听只绑一次（send 每次调用，防监听器泄漏）
  }),
  getters: {
    /** 当前会话是否正在流式（发送/停止按钮据此切换：仅当前会话在流式才显示"停止"，
     *  新建会话不在集合中 → 返回 false → 按钮显示"发送"） */
    streaming(state): boolean {
      return state.current != null && state.streamingConvIds.has(state.current)
    },
    /** 指定智能体是否正在输出（对话区停止按钮按「下拉框选中的智能体」切换）。
     *  按消息 streaming 标记判断而非 _runAgents 订阅归属：串行接力（A send_message 给 B）下
     *  B 的输出经 A 的运行流转，_runAgents 只登记链首 A——按订阅判断会出现"A 已停仍显示
     *  停止、B 在跑仍显示发送"的错位；SPEAK:/A2A:/DONE/STOP/收尾兜底全程维护 streaming 标记，
     *  与「谁正在输出」严格一致（A 发出消息即闭合自己的泡泡 → 按钮回发送；B 懒开流式
     *  assistant → 按钮变停止；收尾/停止统一清除 → 恢复发送）。 */
    agentStreaming(state): (agentId: number | null | undefined) => boolean {
      return (agentId) => {
        if (agentId == null || state.current == null) return false
        // 工具执行窗口：C: 行已闭合正文（streaming=false）、R: 行尚未开"正在输入"占位
        // ——该 agent 有未返回结果的工具（_toolPending>0）即为运行中（pip install 等长工具）
        const _pend = (state._toolPending[state.current] ?? {})[agentId]
        if (_pend > 0) {
          // 挂死兜底：进入 exec 超过阈值仍无 R: 结果 → 不计为运行中（避免按钮永久禁用）
          const _s = (state._toolPendingSince[state.current] ?? {})[agentId]
          if (!(_s && Date.now() - _s > TOOL_PENDING_TIMEOUT)) return true
        }
        const msgs = state.list.find(x => x.id === state.current)?.messages || []
        // 倒序扫描：输出中的 agent 的流式消息靠近尾部，命中即短路返回
        // （不能在遇到"别的 agent 的流式消息"时提前判 false——并行模式下多方流式消息共存）
        for (let i = msgs.length - 1; i >= 0; i--) {
          const m = msgs[i] as any
          if (m?.role === 'assistant' && m.streaming === true && m.agent_id === agentId) return true
        }
        return false
      }
    },
    /** 当前会话的发言智能体（最近一个） */
    speakingAgent(state): number | null {
      return state.current != null ? (state._speakingAgent[state.current] ?? null) : null
    },
    /** 当前会话的并行发言集合 */
    speakingAgents(state): Set<number> {
      return state.current != null ? (state._speakingAgents[state.current] ?? new Set()) : new Set()
    },
    /** 当前会话是否正在 cluster.handoff / A2A 接力（连线流动） */
    handoffActive(state): boolean {
      return state.current != null && state._handoffActive.has(state.current)
    },
    /** 当前会话的 call 进行中连线流动 */
    callEdges(state): { from: number; to: number; tcId: string }[] {
      return state.current != null ? (state._callEdges[state.current] ?? []) : []
    },
    /** 当前会话的能力调用流式状态（agent_id → { name, phase }）；超时挂死的条目剔除，避免卡片永久转圈 */
    toolCalls(state): Record<number, ToolCallPhase> {
      if (state.current == null) return {}
      const calls = state._toolCalls[state.current] ?? {}
      const since = state._toolPendingSince[state.current] ?? {}
      const now = Date.now()
      const out: Record<number, ToolCallPhase> = {}
      for (const [k, v] of Object.entries(calls)) {
        const aid = Number(k)
        const s = since[aid]
        if (!(s && now - s > TOOL_PENDING_TIMEOUT)) out[aid] = v
      }
      return out
    },
    /** 当前会话的本批未返回工具数 */
    toolPending(state): Record<number, number> {
      return state.current != null ? (state._toolPending[state.current] ?? {}) : {}
    },
    /** 当前发言智能体正在调用的能力（用于气泡顶部状态条） */
    speakingToolCall(state): ToolCallPhase | null {
      const cur = state.current
      if (cur == null) return null
      const sa = state._speakingAgent[cur] ?? null
      if (sa == null) return null
      return this.toolCalls[sa] || null
    },
  },
  actions: {
    async fetch() {
      // 后端 GET /api/conversations 现已返回**精简列表**（剥离了 messages 大数组），
      // 启动时数据量从 24MB 降至约 100KB，加载速度提升 100x+。
      // 完整消息在 ensureCurrent() 或 refreshConv() 时按需加载。
      const list: any[] = await api.convs.list()
      // —— 关键：合并策略 ——
      // 后端返回的精简列表没有 messages。我们必须保护本地已有的完整会话对象：
      //   1) 流式中的 conv → 保留本地（含实时输出，运行期对象不能脱钩）
      //   2) 已有完整 messages 的 conv → 保留本地（否则 fetch 会把已加载的消息清空）
      //      （回复完成后 streamingConvIds 会移除该 conv，但 messages 数组应该保留）
      //   3) 新出现的 conv → 直接用后端精简版（后面 ensureCurrent 会按需加载完整数据）
      const merged = list.map((c: any) => {
        const localIdx = this.list.findIndex(x => x.id === c.id)
        const local = localIdx >= 0 ? this.list[localIdx] : null
        const shouldPreserve =
          (c?.id != null && this.streamingConvIds.has(c.id)) ||  // ① 流式中
          (local && Array.isArray((local as any).messages))     // ② 已加载完整消息
        if (shouldPreserve && local) {
          // 同步后端最新元信息（名字/画布/智能体列表等），保留 messages 和本地引用
          for (const k of ['mode', 'canvas_id', 'name', 'agent_ids', 'workdir', 'execution_mode',
            'message_count', 'last_ts', 'last_role', 'last_agent_id', 'last_preview']) {
            if (k in c) (local as any)[k] = c[k]
          }
          return local
        }
        return c
      })
      this.list = sortConvsByActivity(merged)
    },
    async create(d: any = { name: '新对话', agent_ids: [] }) {
      const c = await api.convs.create(d); this.list = sortConvsByActivity([c, ...this.list]); this.current = c.id
      // 新建成功后顺带清理遗留的空会话（0 条消息）：反复点「新建」不再堆积空对话。
      // 安全边界（防"无法新建/发送"回归）：先创建成功再清理、清理全程容错不影响本次返回；
      // 排除当前会话（CanvasBoard 对空会话有换绑复用逻辑）与流式中的会话，绝不误删使用中的。
      try {
        const isEmpty = (x: any) => Array.isArray(x.messages)
          ? x.messages.length === 0
          : x.message_count === 0
        const emptyIds = this.list
          .filter((x: any) => x?.id != null && x.id !== c.id && x.id !== this.current
            && !this.streamingConvIds.has(x.id) && isEmpty(x))
          .map((x: any) => x.id)
        if (emptyIds.length) void this.removeMany(emptyIds)
      } catch { /* 清理失败不影响新建 */ }
      return c
    },
    async update(id: number, d: any) {
      const c = await api.convs.update(id, d)
      const i = this.list.findIndex(x => x.id === id)
      // 只合并元信息，保留本地 messages 引用：运行中 send()/_handleLine 往 list 里的会话对象
      // 写流式输出，整对象替换会让输出写到被丢弃的旧对象上 → 界面不更新 + 收尾 flush 用旧快照
      // 覆盖后端已完整落库的内容（运行中切换智能体时丢输出）。
      if (i >= 0 && c) {
        const cur = this.list[i] as any
        for (const k of ['mode', 'canvas_id', 'name', 'agent_ids', 'workdir', 'execution_mode']) {
          if (k in c) cur[k] = (c as any)[k]
        }
      }
      return c
    },
    /** 从后端同步单个会话到本地（"切回智能体/会话时同步"）。
     *  先检测后端运行态：发现本地未接管的运行（他端发起 / 重开窗口）→ 走 _adoptRun
     *  接管事件流恢复显示，_runAgents 随之填充 → 停止按钮与选中智能体运行状态同步；
     *  无运行才拉落库整体替换。会话正在流式时本地已含实时输出，整体替换会打断
     *  后续流式渲染，故以本地为准直接返回本地运行集合。
     *  返回该会话运行中的 agentId 列表（供调用方回填选中智能体）。 */
    async refreshConv(cid: number): Promise<number[]> {
      if (cid == null) return []
      const local = [...(this._runAgents[cid] ?? new Set<number>())].filter(a => a != null)
      if (this.streamingConvIds.has(cid)) return local
      try {
        const st = await api.convs.running(cid)
        const runs: any[] = st?.runs || []
        if (st?.running && runs.length) {
          // 走到这里时本地必无流式（上方守卫）→ 运行均为未接管，全量接管恢复。
          // 同步先占 _adopting：watch(current) 与 watch(currentAgentId) 可能并发触发
          // 两份 refreshConv，双重 _adoptRun 会对同一运行订阅两份事件流 → 消息重复
          if (!this._adopting.has(cid)) {
            this._adopting.add(cid)
            runs.sort((a: any, b: any) => (a.started_at ?? 0) - (b.started_at ?? 0))
            void this._adoptRun(cid, runs)
          }
          return [...new Set([...local, ...runs.map((r: any) => r.agent_id).filter((a: any) => a != null)])]
        }
      } catch { /* 后端不可达 → 退回落库拉取 */ }
      try {
        const c = await api.convs.get(cid)
        if (!c || !Array.isArray(c.messages)) return []
        for (const m of c.messages) {
          if (m && typeof m === 'object' && m.streaming) m.streaming = false
          if (m && !m.image_refs && Array.isArray(m.images) && m.images.length) m.image_refs = m.images
        }
        c.messages = hydrateHistoryMsgs(c.messages)
        const i = this.list.findIndex(x => x.id === cid)
        if (i >= 0) this.list[i] = c
        else this.list.push(c)
      } catch { /* 会话可能已被删除 / 后端短暂不可达 → 静默 */ }
      return []
    },
    async remove(id: number) { await api.convs.remove(id); this.list = this.list.filter(x => x.id !== id); if (this.current === id) this.current = this.list[0]?.id ?? null },
    async removeMany(ids: number[]) {
      for (const id of ids) { try { await api.convs.remove(id) } catch { /* ignore */ } }
      const gone = new Set(ids)
      this.list = this.list.filter(x => !gone.has(x.id))
      if (this.current != null && gone.has(this.current)) this.current = this.list[0]?.id ?? null
    },
    currentData() { return this.list.find(x => x.id === this.current) },

    /** 会话绑定画布自动跟随：打开会话时若其绑定了画布（canvas_id）且画布仍在列表中，
     *  自动把 canvases.current 切到该画布；未绑定或画布已删则不动当前画布。
     *  切换后 CanvasBoard 的会话→画布 watch（cur.canvas_id === cv.id）自动衔接，
     *  会话的工作区与串并行模式同步回画布。 */
    _followConvCanvas(cid: number | null) {
      if (cid == null) return
      const cvId = (this.list.find(x => x.id === cid) as any)?.canvas_id
      if (cvId == null) return
      const cvs = useCanvasStore()
      const target = cvs.list.find((x: any) => x.id === cvId)
      if (target && cvs.current?.id !== cvId) cvs.current = target
    },

    /** 统一的切换会话入口：设置 current + 按需加载完整消息历史 */
    selectConv(cid: number | null) {
      this.current = cid
      this._followConvCanvas(cid)
      if (cid != null) void this._ensureFullMessages(cid)
    },

    /** 删除单条消息（仅删除该条，保留其余消息）。
     *  若删除的是带 tool_calls 的 assistant 消息，后端会连带删除紧随的 tool 结果，
     *  避免留下孤立 tool 消息让模型"记得"刚才做过的事。
     *  @param target 消息对象引用（前端可见区经过过滤，按对象引用 indexOf 定位原始索引） */
    async deleteMessage(target: any): Promise<{ ok: boolean; msg?: string; removed?: number }> {
      const c = this.currentData()
      if (!c) return { ok: false, msg: '无当前会话' }
      // 水合后本地数组与后端落库数组索引不同（原始 tool 消息被移除、工具对被插入），
      // 优先用 _rawIdx（水合时打的原始落库索引）换算
      const rawIdx = (target as any)?._rawIdx ?? (c.messages || []).indexOf(target)
      if (rawIdx < 0 || rawIdx == null) return { ok: false, msg: '找不到消息' }
      try {
        const r = await api.convs.deleteMessage(c.id, rawIdx)
        // 同 undoFromUserMessage：fetch() 保留本地已加载 messages → 后端删除成功后
        // 按对象引用同步移除，否则 UI 残留（刷新前消息看起来没删掉）
        const msgs = (c.messages || []) as any[]
        const localIdx = msgs.indexOf(target)
        if (localIdx >= 0) {
          msgs.splice(localIdx, 1)
          // 水合把工具结果合成 tool_call/tool_result 对挂在所属 assistant 之后：
          // 删除 assistant 时连带移除其后紧随的合成对（对齐后端连带删 tool 结果的语义）
          if (target?.role === 'assistant') {
            while (localIdx < msgs.length
              && (msgs[localIdx]?.role === 'tool_call' || msgs[localIdx]?.role === 'tool_result')) {
              msgs.splice(localIdx, 1)
            }
          }
        }
        await this.fetch()
        if (this.current != null) {
          const found = this.list.find(x => x.id === this.current)
          if (found) this.current = found.id
        }
        return { ok: true, removed: (r as any)?.removed ?? 1 }
      } catch (e: any) {
        return { ok: false, msg: e?.message || String(e) }
      }
    },

    /** 撤销：删除该用户消息及其后的所有对话，并还原之后的所有文件操作。
     *  仅对用户消息（role === 'user'）有效。
     *  @param target 用户消息对象引用 */
    async undoFromUserMessage(target: any): Promise<{ ok: boolean; msg?: string; restoredOps?: number }> {
      const c = this.currentData()
      if (!c) return { ok: false, msg: '无当前会话' }
      if (target.role !== 'user') return { ok: false, msg: '仅可对用户消息执行撤销' }
      // 水合消息带 _rawIdx（原始落库索引）可直接用；本地 push 的消息没有——本地渲染数组
      // （含合成 tool_call/tool_result 对）与后端落库数组（OpenAI 格式含 role='tool'）结构不同，
      // indexOf 会错位 → 拉落库数组按「第 k 条 user」锚点换算（user 在两数组中一一对应）
      let rawIdx = (target as any)?._rawIdx ?? null
      if (rawIdx == null) {
        const msgs0 = (c.messages || []) as any[]
        const localIdx0 = msgs0.indexOf(target)
        if (localIdx0 < 0) return { ok: false, msg: '找不到消息' }
        const k = msgs0.slice(0, localIdx0 + 1).filter((x: any) => x?.role === 'user').length
        try {
          const full: any = await api.convs.get(c.id)
          const dbMsgs: any[] = Array.isArray(full?.messages) ? full.messages : []
          let seen = 0
          for (let i = 0; i < dbMsgs.length; i++) {
            if (dbMsgs[i]?.role === 'user' && ++seen === k) { rawIdx = i; break }
          }
        } catch { /* 后端不可达 → 退回本地索引 */ }
        if (rawIdx == null) rawIdx = localIdx0
      }
      if (rawIdx < 0) return { ok: false, msg: '找不到消息' }
      try {
        const r = await api.convs.undoFrom(c.id, rawIdx)
        // fetch() 的合并策略保留本地已加载 messages（见 fetch 注释②）：后端已截断而本地不动
        // → UI 残留旧消息，编辑重发表现为「没先撤回就直接发送」→ 按对象引用同步截断该消息及之后全部
        const msgs = (c.messages || []) as any[]
        const localIdx = msgs.indexOf(target)
        if (localIdx >= 0) msgs.length = localIdx
        await this.fetch()
        if (this.current != null) {
          const found = this.list.find(x => x.id === this.current)
          if (found) this.current = found.id
        }
        return { ok: true, restoredOps: r?.restored_ops ?? 0 }
      } catch (e: any) {
        return { ok: false, msg: e?.message || String(e) }
      }
    },

    // ========== 流式持久化 ==========
    /** 强制把指定会话（含 streaming:true 的 assistant）写回后端。同步/异步都能跑。
     *  未传 id 时回退到当前会话。流式状态按会话隔离后，send() 必须传入对应会话 id，
     *  否则用户中途切换会话后会写错对象。 */
    async flushCurrentNow(useSyncXHR = false, id: number | null = null): Promise<void> {
      const cid = id ?? this.current
      if (cid == null) return
      const c = this.list.find(x => x.id === cid)
      if (!c) return
      const payload = {
        messages: (c.messages || []).map((m: any) => ({ ...m })),
      }
      try {
        if (useSyncXHR) {
          const xhr = new XMLHttpRequest()
          xhr.open('PUT', `${API_BASE}/api/conversations/${cid}`, false)
          xhr.setRequestHeader('Content-Type', 'application/json')
          try { xhr.send(JSON.stringify(payload)) } catch { /* ignore */ }
        } else {
          await api.convs.update(cid, payload)
        }
      } catch {
        // 静默：流式过程中后端短暂不可达不应该炸掉整个流
      }
    },
    /** 取消挂起的节流 flush */
    cancelScheduledFlush(id: number | null = null) {
      // 节流定时器已在后端 send 端点落库 + DONE 前 final upsert 双通道保障，
      // 前端只保留 flushCurrentNow 在关键节点（send 前 / finish 后）显式调用
    },
    /** 绑定 window.beforeunload：关页/关标签时用同步 XHR 强制保存。幂等（只绑一次）。 */
    bindBeforeUnload() {
      if (this._beforeUnloadBound) return
      this._beforeUnloadBound = true
      const handler = () => {
        const ids = new Set<number>()
        if (this.current != null) ids.add(this.current)
        for (const cid of ids) {
          if (this.streamingConvIds.has(cid)) continue
          try { this.flushCurrentNow(true, cid) } catch { /* ignore */ }
        }
      }
      window.addEventListener('beforeunload', handler)
    },

    async send(agentId: number, content: string) {
      if (this.current == null) await this.create()
      const cid = this.current!  // 捕获本次发送的会话 id：整个流程（含 finally）都按此 id 操作，
      // 用户中途切换会话不会影响本流的收尾与状态复位
      const runKey = `${cid}:${agentId}`
      // 防重入按「会话 + 智能体」：同一智能体重复发送忽略；其它智能体可并发流式。
      // 注意停止按钮已按消息 streaming 判断（接力中 A 无输出即回"发送"），但 A 的运行订阅
      // 仍未结束（等接力链收尾）→ 这里拦下并提示，避免"按钮是发送却点了没反应"
      if ((this._runAgents[cid] ?? new Set<number>()).has(agentId)) {
        alert('该智能体的接力链仍在运行，请等待完成或停止后再发送')
        return
      }
      const c = this.currentData()
      // 本会话首个运行才复位会话级状态（已有并发运行时不清，避免踩掉对方状态）
      const isFirstRun = !(this._runAgents[cid] && this._runAgents[cid].size)

      if (isFirstRun) {
        // 链首不是接力段：复位本会话的接力/工具状态

        this._handoffActive.delete(cid)
        this._callEdges[cid] = []
        this._toolCalls[cid] = {}
        this._toolPending[cid] = {}
        this._toolPendingSince[cid] = {}
        // 运行时锁定执行模式（镜像后端 turn._locked_exec_mode）：本轮内高亮行为不随画布设置漂移。
        // 会话记录的模式优先（会话级串并行记录，与工作区同语义），再回退画布当前设置
        const _cv = (c as any).canvas_id != null ? useCanvasStore().list.find((x: any) => x.id === (c as any).canvas_id) : null
        this._execModeLocked[cid] = (c as any).execution_mode || _cv?.execution_mode || 'serial'
      }
      this._sendError[cid] = false  // 本轮 send 错误标志（E: 行 / 网络异常 → true；用户主动 abort → 保持 false）
      this._originSpeaker[cid] = agentId  // 本轮源头 speaker（切回源头时恢复可见段）
      // 按运行隔离的初始状态
      this._runSpeaker[runKey] = agentId
      this._runSeq[runKey] = 0
      this._runParts[runKey] = new Set([agentId])

      // 构建当前轮消息数组（混合：用户 + 工具卡片 + 流式 assistant）
      const msgs: RichMsg[] = c.messages || []
      msgs.push({ role: 'user', content, ts: new Date().toISOString(), to_agent_id: agentId })
      msgs.push({ role: 'assistant', content: '', streaming: true, ts: new Date().toISOString(), startedAt: Date.now(), agent_id: agentId })
      c.messages = msgs
      this.streamingConvIds.add(cid)
      if (!this._runAgents[cid]) this._runAgents[cid] = new Set()
      this._runAgents[cid].add(agentId)
      this._speakingAgent[cid] = agentId
      this._speakingAgents[cid] = new Set([agentId])
      const ctrl = new AbortController()
      this._ctrls.set(runKey, ctrl)

      // 绑定一次 beforeunload（幂等），关页/关标签会同步 XHR 强制保存
      this.bindBeforeUnload()

      // 先立刻落库一次（用户消息 + 空的 assistant 占位）：后端 send 端点以此为运行基底快照，
      // 重开窗口恢复时用它 + 全量重放行协议重建界面
      await this.flushCurrentNow(false, cid)

      let _aborted = false  // 用户主动停止：区别于真实错误，播放静音
      const t0 = Date.now()  // 本轮起点：判断是否长任务（长任务完成才响提示音，闲聊不打扰）

      let ok = false
      try {
        // 逐行解析新协议。运行已与连接解耦（后端后台任务 + 事件缓冲），
        // 断连不再中止智能体，由 _recoverRun 重新订阅恢复
        ok = await this._drainEventStream(c, `${API_BASE}/api/conversations/${cid}/send`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ agent_id: agentId, content }),
          signal: ctrl.signal,
        }, runKey)
      } catch (e: any) {
        if (e?.name === 'AbortError') {
          _aborted = true
        } else {
          // 传输/后端异常（断网、后端重启、流中断）：运行在后端继续 → 恢复订阅直到结束
          ok = await this._recoverRun(cid, agentId)
        }
      }
      if (!ok && !_aborted) {
        // 恢复彻底失败（长时间不可达）：给本运行末尾流式消息补中断标记，避免持久化"空泡泡+闪烁光标"
        this._sendError[cid] = true
        const cc = (this.list.find(x => x.id === cid) as any) || c
        const ms: RichMsg[] = cc.messages || []
        const parts = this._runParts[runKey]
        for (let i = ms.length - 1; i >= 0; i--) {
          const m = ms[i] as any
          if (m?.role !== 'assistant' || !m.streaming) continue
          if (parts && m.agent_id != null && !parts.has(m.agent_id)) continue
          m.streaming = false
          m.content = (m.content || '') + ' [输出中断]'
          break
        }
      }
      await this._finishRun(cid, agentId, c, _aborted, t0)
    },

    /** 拉取行协议流并逐行喂给 _handleLine；返回是否以 DONE 行正常结束。
     *  网络异常 / AbortError / 读空闲超时向外抛出，由调用方决定重连恢复或中止收尾。
     *  运行期间不做前端 PUT：落库由后端节流负责（多前端实例同时在线时避免双写竞争）。
     *  runKey = `${cid}:${agentId}`，用于按运行隔离发言者与断连续订序号。
     *  读空闲超时（45s 无任何字节，含后端 15s 心跳）：TCP 半开连接（睡眠唤醒/网络切换/
     *  后端阻塞但连接未断）下 reader.read() 永不 resolve → streaming 状态锁死、按钮永久
     *  禁用、Ctrl+R 才能恢复——超时抛错走 _recoverRun 自动重连续订，自愈。 */
    async _drainEventStream(c: any, url: string, init?: RequestInit, runKey?: string): Promise<boolean> {
      const r = await fetch(url, init)
      if (!r.ok) throw new Error(await r.text().catch(() => r.statusText) || r.statusText)
      const reader = r.body!.getReader()
      const decoder = new TextDecoder()
      let buf = ''
      let sawDone = false
      const READ_IDLE_TIMEOUT = 45_000
      const readWithTimeout = (): Promise<any> => new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          try { reader.cancel() } catch { /* ignore */ }
          reject(new Error('STREAM_IDLE_TIMEOUT'))
        }, READ_IDLE_TIMEOUT)
        reader.read().then(
          (v: any) => { clearTimeout(timer); resolve(v) },
          (e: any) => { clearTimeout(timer); reject(e) },
        )
      })
      while (true) {
        const { done, value } = await readWithTimeout()
        if (done) break
        buf += decoder.decode(value, { stream: true })
        let idx: number
        while ((idx = buf.indexOf('\n')) !== -1) {
          const line = buf.slice(0, idx); buf = buf.slice(idx + 1)
          // 序号计数（对齐后端 session seq：从 0 订阅时第 n 行即 seq=n）→ 断连续订 since 用
          //（心跳行 ": hb" 也占一个后端 seq，此处同步计数保持对齐）
          if (runKey) this._runSeq[runKey] = (this._runSeq[runKey] ?? 0) + 1
          if (!line.trim()) continue
          this._handleLine(c, line, runKey)
          if (line === 'DONE') sawDone = true
        }
      }
      return sawDone
    },

    /** 断连后恢复单个运行：运行在后端继续，从断点续订事件流。
     *  - 本地已消费过该运行的行（_runSeq>0）→ 保留本地消息，从断点 since 续播；
     *  - 全新接管且本会话无其它并发流 → 从该运行 send 时刻基底快照重置 + 全量重放；
     *  - 有其它并发运行 → 不重置（避免抹掉对方流式中的消息），从 0 补播本运行的行。
     *  返回 true=该运行已结束（重放完成或后端已落库）；false=恢复失败（不可达等）。 */
    async _recoverRun(cid: number, agentId: number | null): Promise<boolean> {
      const runKey = agentId != null ? `${cid}:${agentId}` : `${cid}:`
      for (let attempt = 0; attempt < 20; attempt++) {
        if (attempt > 0) await new Promise(r => setTimeout(r, Math.min(1000 * attempt, 5000)))
        try {
          const st = await api.convs.running(cid)
          const runs: any[] = st?.runs || []
          const myRun = agentId != null ? runs.find(x => x.agent_id === agentId) : runs[0]
          if (!st?.running || !myRun) {
            // 本运行已结束：后端已完整落库，以服务端数据为准
            // （同会话还有其它并发流在本地跑 → 不整段重载，等最后一次 _finishRun 统一 fetch）
            const othersLeft = (this._runAgents[cid] ?? new Set<number>()).size > (agentId != null && (this._runAgents[cid]?.has(agentId)) ? 1 : 0)
            if (!othersLeft) await this._reloadConv(cid)
            return true
          }
          const c = this.list.find(x => x.id === cid)
          if (!c) return true  // 会话已被删除 → 当作结束
          const othersStreaming = [...(this._runAgents[cid] ?? [])].some(a => a !== agentId)
          const seq = this._runSeq[runKey] ?? 0
          if (seq === 0 && !othersStreaming) {
            // 基底重置：丢弃本地半截状态，从 send 时刻快照 + 全量重放重建（幂等，可反复重入）
            c.messages = JSON.parse(JSON.stringify(myRun.base_conv?.messages || []))
            // 压缩卡片一并对齐快照基底，避免回放 CX 把旧卡片重复 push
            if (myRun.base_conv?.agent_compactions) {
              c.agent_compactions = JSON.parse(JSON.stringify(myRun.base_conv.agent_compactions))
            }
          }
          this.streamingConvIds.add(cid)
          if (!this._runAgents[cid]) this._runAgents[cid] = new Set()
          if (agentId != null) this._runAgents[cid].add(agentId)
          if (this._runSpeaker[runKey] == null) this._runSpeaker[runKey] = agentId
          if (!this._runParts[runKey]) this._runParts[runKey] = new Set(agentId != null ? [agentId] : [])
          const ctrl = this._ctrls.get(runKey) ?? new AbortController()
          this._ctrls.set(runKey, ctrl)
          const done = await this._drainEventStream(
            c, `${API_BASE}/api/conversations/${cid}/events?since=${seq}` +
          (agentId != null ? `&agent_id=${agentId}` : ''), { signal: ctrl.signal }, runKey)
          if (done) return true
          // events 流中途又断（未收到 DONE）→ 下一轮重试（_runSeq 已前进，从新断点续播）
        } catch (e: any) {
          if (e?.name === 'AbortError') return true  // 本地兜底 abort → 结束等待，收尾交给 _finishRun
          // 网络仍不可达 → 退避重试
        }
      }
      return false
    },

    /** 从后端重载单个会话（恢复流程发现运行已结束时对齐服务端状态） */
    async _reloadConv(cid: number) {
      try {
        const c = await api.convs.get(cid)
        if (c?.messages) {
          for (const m of c.messages) {
            if (m && typeof m === 'object' && m.streaming) m.streaming = false
            if (m && !m.image_refs && Array.isArray(m.images) && m.images.length) m.image_refs = m.images
          }
          c.messages = hydrateHistoryMsgs(c.messages)
        }
        const i = this.list.findIndex(x => x.id === cid)
        if (i >= 0 && c) this.list[i] = c
        else if (c) this.list.push(c)
      } catch { /* 会话可能已被删除 → 静默 */ }
    },

    /** 运行收尾（send 正常结束 / 恢复结束 / 中止共用）：复位本运行的流式状态、清残留标记、落库、刷新。
     *  同会话还有其它并发运行时只做「本运行归属消息」的收敛，不动会话级状态、不整段 flush/fetch
     *  （避免用本地半份消息覆盖后端正在写的落库）；最后一个运行结束才统一落库刷新。 */
    async _finishRun(cid: number, agentId: number | null, cOrig: any, _aborted: boolean, t0: number) {
      const runKey = agentId != null ? `${cid}:${agentId}` : `${cid}:`
      const parts = this._runParts[runKey] ?? null
      // —— 复位本运行的隔离状态 ——
      this._ctrls.delete(runKey)
      delete this._runSpeaker[runKey]
      delete this._runSeq[runKey]
      delete this._runParts[runKey]
      const runAgents = this._runAgents[cid] ?? new Set<number>()
      if (agentId != null) runAgents.delete(agentId)
      const othersLeft = runAgents.size > 0
      // 消息归属过滤：还有并发运行时只收敛本运行参与过的 agent 的消息
      const owned = (m: any) => {
        if (!othersLeft || !parts) return true
        const aid = m?.agent_id ?? null
        if (aid == null) return false
        return parts.has(aid)
      }

      if (!othersLeft) {
        delete this._runAgents[cid]
        // 本会话已无运行：复位会话级流式状态
        this.streamingConvIds.delete(cid)
        this._speakingAgent[cid] = null
        this._speakingAgents[cid] = new Set()
        this._originSpeaker[cid] = null
        this._execModeLocked[cid] = null

        this._handoffActive.delete(cid)
        this._callEdges[cid] = []
        this._toolCalls[cid] = {}
        this._toolPending[cid] = {}
        this._toolPendingSince[cid] = {}
      } else if (agentId != null) {
        // 还有并发运行：把发言者从已结束的运行上摘掉（画布高亮不再指向它）
        const sa = this._speakingAgents[cid]
        if (sa) { sa.delete(agentId); this._speakingAgents[cid] = new Set(sa) }
        if (this._speakingAgent[cid] === agentId) {
          const rest = [...runAgents][0]
          this._speakingAgent[cid] = rest ?? null
        }
        // 本运行的工具流式状态清掉（按 agent 归属）
        if (agentId != null) {
          if (this._toolCalls[cid]) { delete this._toolCalls[cid][agentId] }
          if (this._toolPending[cid]) { delete this._toolPending[cid][agentId] }
          if (this._toolPendingSince[cid]) { delete this._toolPendingSince[cid][agentId] }
        }
      }
      // 恢复流程可能替换过 list 中的对象 → 重新定位当前引用
      // ⚠️ 保险：优先选**有完整 messages 数组**的版本（精简列表 fetch 后 messages 可能为 undefined）
      const inList = this.list.find(x => x.id === cid) as any
      const c = (inList && Array.isArray(inList.messages)) ? inList : (cOrig || inList)
      const msgs: RichMsg[] = c?.messages || []
      // 兜底：清空本运行残留的 streaming 标记（正常结束 / 中断 / 异常统一收敛到这里），
      // 确保最终落库的 messages 不带"活的"流式标记，防止空泡泡+光标被持久化
      // 同时为所有有 startedAt 但尚未记录 endedAt 的消息补上结束时间戳（用于最终用时计算）
      const endedAt = Date.now()
      // 先清掉本运行"一个字都没有"的流式占位（串并穿插下可能残留在列表中途；
      // 其后的工具结果不算它的锚点——工具锚点是无 streaming 标记的 C: 行空 assistant）。
      // 带 tool_calls 的空 assistant 是工具卡片挂载锚点，保留（仅复位其 streaming），不可删除。
      for (let i = msgs.length - 1; i >= 0; i--) {
        const m = msgs[i] as any
        if (m?.role === 'assistant' && m.streaming && owned(m)
            && !(m.content || '').trim() && !(m.reasoning || '').trim()
            && !m.tool_calls) {
          msgs.splice(i, 1)
        }
      }
      for (const m of msgs) {
        const anyM = m as any
        if (!owned(anyM)) continue
        if (anyM.streaming) anyM.streaming = false
        if (typeof anyM.startedAt === 'number' && typeof anyM.endedAt !== 'number') anyM.endedAt = endedAt
      }
      if (othersLeft) {
        // 还有并发运行在跑：不整段 flush/fetch（后端节流落库负责），等最后一个运行收尾
        return
      }
      // 兜底：丢掉末尾仍然一个字都没有的 assistant 占位（模型整轮没输出正文时，
      // 不让空占位落库/渲染成空消息泡泡；带工具的锚点必在工具卡片之前，不会被误删）
      while (msgs.length) {
        const m = msgs[msgs.length - 1] as any
        if (m?.role !== 'assistant' || (m.content || '').trim() || (m.reasoning || '').trim() || m.tool_calls) break
        msgs.pop()
      }
      // 兜底 2：串并穿插输出下，中途也可能残留孤立空占位（其后紧跟其它 agent 的消息/信封，
      // 末尾清理够不到）→ 全列表清一遍。带工具行的锚点保留（工具卡片要挂在它下面渲染）。
      for (let i = msgs.length - 1; i >= 0; i--) {
        const m = msgs[i] as any
        if (m?.role !== 'assistant' || (m.content || '').trim() || (m.reasoning || '').trim() || m.tool_calls) continue
        let anchored = false
        for (let j = i + 1; j < msgs.length; j++) {
          const r = (msgs[j] as any)?.role
          if (r === 'tool_call' || r === 'tool_result') { anchored = true; break }
          if (r === 'assistant' || r === 'user' || r === 'a2a') break
        }
        if (!anchored) msgs.splice(i, 1)
      }
      // 关键：先把最终状态立刻写回后端，再 fetch 刷新。
      // 前端是流式增量输出（_handleLine 逐行 append），后端节流落库可能还没写完全部内容。
      // 这里 flushCurrentNow 确保 messages 与流式渲染 100% 一致后再 fetch 对齐。
      await this.flushCurrentNow(false, cid)
      // 刷新列表（保守：find 失败不把 current 清 null，避免内存里的 messages 被"闪空"）
      await this.fetch()
      if (this.current != null) {
        const found = this.list.find(x => x.id === this.current)
        if (found) this.current = found.id
        // 找不到就保留原 current —— abort 后后端 list 可能暂时没同步
      }

      // 提示音：画布运行模式 + 手动跑的长任务（>10s）+ 用户主动 abort 静音
      // 正常完成 → 愉悦音；有错误（E: 行 / 网络异常）→ 急促音
      try {
        if (!_aborted && (this.running || Date.now() - t0 > 10000)) {
          const st = useSettingsStore()
          if (st.data.sound_enabled !== false) {
            if (this._sendError[cid]) playError()
            else playSuccess()
          }
        }
      } finally {
        delete this._sendError[cid]
      }
    },

    /** 挂载时恢复：查询后端正在运行的会话，按会话分组逐个接管显示（Electron 重开窗 / 浏览器打开均生效） */
    async restoreRunning() {
      try {
        const r = await api.convs.runs()
        const running: any[] = r?.running || []
        // 按会话分组：同一会话的多个并发运行统一接管（最早运行的 base 做一次重置基底）
        const byCid = new Map<number, any[]>()
        for (const run of running) {
          const cid = run?.conv_id
          if (cid == null) continue
          if (!byCid.has(cid)) byCid.set(cid, [])
          byCid.get(cid)!.push(run)
        }
        for (const [cid, runs] of byCid) {
          if (this._adopting.has(cid)) continue
          runs.sort((a, b) => (a.started_at ?? 0) - (b.started_at ?? 0))
          // 当前会话有运行 → 选中首个运行智能体（重开窗口后停止按钮立即可用）
          if (cid === this.current) {
            const first = runs.map((r: any) => r.agent_id).find((a: any) => a != null)
            if (first != null) this.selectedAgentId = first
          }
          void this._adoptRun(cid, runs)
        }
      } catch { /* 后端不可达 / 无运行 → 静默 */ }
    },

    /** 接管一个后端会话的全部运行：标记运行态 → 按运行并发恢复订阅 → 逐个收尾 */
    async _adoptRun(cid: number, runs: any[]) {
      if (!this.list.find(x => x.id === cid)) return
      this._adopting.add(cid)
      try {
        // 基底重置一次：取最早开始运行的 send 时刻快照（公共前缀），其余运行从 0 补播
        const c = this.list.find(x => x.id === cid) as any
        if (c && runs[0]?.base_conv) {
          const bc = runs[0].base_conv
          c.messages = hydrateHistoryMsgs(JSON.parse(JSON.stringify(bc.messages || [])))
          // 同步对齐 send 时刻的压缩卡片基底：只重置消息会让回放 CX 重复 push 旧卡片
          if (bc.agent_compactions) c.agent_compactions = JSON.parse(JSON.stringify(bc.agent_compactions))
        }
        this._sendError[cid] = false
        await Promise.all(runs.map(async (run) => {
          const agentId = run.agent_id ?? null
          const t0 = Date.now()
          const runKey = agentId != null ? `${cid}:${agentId}` : `${cid}:`
          // 运行态标记（重放中 SPEAK:/TS:/C: 行会进一步补全发言者与工具状态）
          this.streamingConvIds.add(cid)
          if (!this._runAgents[cid]) this._runAgents[cid] = new Set()
          if (agentId != null) this._runAgents[cid].add(agentId)
          if (agentId != null) {
            this._speakingAgent[cid] = agentId
            this._speakingAgents[cid] = new Set([...(this._speakingAgents[cid] ?? []), agentId])
            this._originSpeaker[cid] = agentId   // 重放恢复也要有源头 speaker，否则接力段过滤退化为"全部隐藏"
          }
          this._runSpeaker[runKey] = agentId
          this._runSeq[runKey] = 0
          this._runParts[runKey] = new Set(agentId != null ? [agentId] : [])
          const ok = await this._recoverRun(cid, agentId)
          if (!ok) {
            this._sendError[cid] = true
            const cc = this.list.find(x => x.id === cid) as any
            const msgs: RichMsg[] = cc?.messages || []
            const parts = this._runParts[runKey]
            for (let i = msgs.length - 1; i >= 0; i--) {
              const m = msgs[i] as any
              if (m?.role !== 'assistant' || !m.streaming) continue
              if (parts && m.agent_id != null && !parts.has(m.agent_id)) continue
              m.streaming = false
              m.content = (m.content || '') + ' [输出中断]'
              break
            }
          }
          await this._finishRun(cid, agentId, null, false, t0)
        }))
      } finally {
        this._adopting.delete(cid)
      }
    },

    /** 挂载兜底：优先恢复上次选中的会话（localStorage 记忆），否则最新活跃会话 */
    ensureCurrent() {
      if (this.current != null && this.list.find(x => x.id === this.current)) {
        // 已有 current → 确保完整消息已加载（精简列表 fetch 后 messages 缺失）
        this._followConvCanvas(this.current)
        void this._ensureFullMessages(this.current)
        return
      }
      let saved: number | null = null
      try { saved = +(localStorage.getItem('agent-cluster.conversation.current') || '') || null } catch { /* ignore */ }
      if (saved != null && this.list.find(x => x.id === saved)) {
        this.current = saved
        this._followConvCanvas(saved)
        void this._ensureFullMessages(saved)
        return
      }
      const first = this.list[0]?.id ?? null
      this.current = first
      this._followConvCanvas(first)
      if (first != null) void this._ensureFullMessages(first)
    },

    /** 确保指定会话已加载完整消息（精简列表只有元数据，messages 为 undefined）。
     *  如果已有 messages 数组（>=0 条）说明已是完整数据，直接跳过。
     *  异步调用，不阻塞调用方。 */
    async _ensureFullMessages(cid: number) {
      if (cid == null || this.streamingConvIds.has(cid)) return
      const c = this.list.find(x => x.id === cid) as any
      if (c && Array.isArray(c.messages)) return  // 已有完整数据，跳过
      await this.refreshConv(cid)
    },

    // —— 运行/停止：只管「手动链路」；定时计划由常驻调度独立驱动（见 initScheduler）——
    startRun(canvasId: number) {
      this.ensureScheduler()
      if (this.running) return
      this.running = true
      this.runCanvasId = canvasId
      this._cronTick()
    },
    stopRun() {
      this.running = false
      this.runCanvasId = null
      // 中止当前会话的运行（流式按会话隔离，停止运行只影响当前会话）
      // 注意：常驻调度不停——定时任务是否生效由节点自己的触发设置决定
      const cid = this.current
      if (cid != null) void this.stopSend()
    },
    /** 停止对话流：agentId 给定 → 只停该智能体；缺省 → 停该会话全部智能体。
     *  原设计：先 await 通知后端停止，后端成功后本地流自然会收到 STOP/DONE 行结束；
     *  后端不可达或 8s 超时 → abort 本地流兜底。
     *  新版同步无条件 abort 本地流会导致：正常回复进行中被提前 abort → 前端 ERR_ABORTED → 对话清空。
     *  ⚠️ 兜底定时器必须先于 await 注册（旧实现注册在 await 之后：stop 请求挂死时兜底
     *  永不触发 → 停止按钮彻底失效，界面无响应）；stop 请求本身另有 api 层 30s 超时。 */
    async stopSend(agentId?: number | null) {
      const cid = this.current
      if (cid == null) return
      const stillStreaming = () => agentId != null
        ? this._ctrls.has(`${cid}:${agentId}`)
        : [...this._ctrls.keys()].some(k => k.startsWith(`${cid}:`))
      if (stillStreaming()) {
        setTimeout(() => {
          if (stillStreaming()) this._abortLocal(cid, agentId)
        }, 8000)
      }
      try {
        // 先通知后端取消运行——后端会发出 STOP 行，前端事件流自然结束（DONE 收尾）
        await api.convs.stop(cid, agentId ?? null)
      } catch {
        // 后端不可达 / stop 请求超时 → 兜底 abort 本地流（不等后端了）
        this._abortLocal(cid, agentId)
      }
    },
    /** 停止指定会话的指定智能体（沉浸态输出浮窗用：目标会话不一定是当前会话）。
     *  与 stopSend 同策略：先通知后端取消运行，后端不可达/超时再 abort 本地流兜底。 */
    async stopAgentRun(cid: number, agentId?: number | null) {
      if (cid == null) return
      const stillRunning = () => agentId != null
        ? this._ctrls.has(`${cid}:${agentId}`)
        : [...this._ctrls.keys()].some(k => k.startsWith(`${cid}:`))
      if (stillRunning()) {
        setTimeout(() => { if (stillRunning()) this._abortLocal(cid, agentId) }, 8000)
      }
      try {
        await api.convs.stop(cid, agentId ?? null)
      } catch {
        this._abortLocal(cid, agentId)
      }
    },
    _abortLocal(cid: number, agentId?: number | null) {
      if (agentId != null) {
        this._ctrls.get(`${cid}:${agentId}`)?.abort()
        return
      }
      for (const [k, ctrl] of [...this._ctrls]) {
        if (k.startsWith(`${cid}:`)) ctrl.abort()
      }
    },
    /* ---------------- 常驻定时调度 ----------------
     * - 与应用同寿命：不依赖画布「运行」开关，窗口收进托盘后渲染进程仍在，照常触发
     * - 对齐整分钟（不是 20s 轮询），分钟精度不漂移；休眠/切回前台补一次
     * - 一轮可发出多个到点任务（≤4），会话正流式则排队下一分钟重试（最多 3 次）
     * - 防重键持久化到 localStorage：重启落在同一分钟也不会重复触发
     */
    ensureScheduler() {
      if (this._schedStarted) return
      this._schedStarted = true
      this._loadSchedState()
      this._armSchedLoop()
      if (typeof document !== 'undefined') {
        const kick = () => { if (document.visibilityState === 'visible') void this._cronTick() }
        document.addEventListener('visibilitychange', kick)
        if (typeof window !== 'undefined') window.addEventListener('focus', kick)
      }
      // 等画布/智能体列表加载完再做补跑扫描
      setTimeout(() => this._catchUpScan(), 3000)
    },
    _loadSchedState() {
      try {
        const f = JSON.parse(localStorage.getItem(SCHED_FIRED_KEY) || '{}')
        if (f && typeof f === 'object') this._fired = f
        const l = JSON.parse(localStorage.getItem(SCHED_LAST_KEY) || '{}')
        if (l && typeof l === 'object') this._lastRun = l
      } catch { /* 本地缓存损坏 → 忽略 */ }
    },
    _saveSchedState() {
      try {
        localStorage.setItem(SCHED_FIRED_KEY, JSON.stringify(this._fired))
        localStorage.setItem(SCHED_LAST_KEY, JSON.stringify(this._lastRun))
      } catch { /* 隐私模式等存储不可用 → 忽略 */ }
    },
    _armSchedLoop() {
      if (this._timer) clearTimeout(this._timer)
      const now = new Date()
      // 对齐到下一个整分：60000 - 已过的秒数 + 120ms 余量，避免每次都差一点
      const wait = 60000 - (now.getSeconds() * 1000 + now.getMilliseconds()) + 120
      this._timer = setTimeout(() => {
        void this._cronTick()
        this._armSchedLoop()
      }, wait)
    },
    _minuteKey(d: Date) {
      return `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}T${d.getHours()}:${d.getMinutes()}`
    },
    /** 'YYYY-MM-DD HH:MM' → Date（本地时区） */
    _parseAt(raw: string): Date | null {
      const m = /^(\d{4}-\d{2}-\d{2})[ T](\d{1,2}):(\d{2})/.exec(String(raw || '').trim())
      if (!m) return null
      const hh = m[2].length === 1 ? `0${m[2]}` : m[2]
      const d = new Date(`${m[1]}T${hh}:${m[3]}:00`)
      return Number.isNaN(d.getTime()) ? null : d
    },
    /** 向后找最近一次 cron 命中（catch_up 用） */
    _prevCronRun(expr: string, now: Date, maxMinutes = 1440): Date | null {
      if (!expr) return null
      const d = new Date(now.getTime())
      d.setSeconds(0, 0)
      for (let i = 0; i < maxMinutes; i++) {
        d.setMinutes(d.getMinutes() - 1)
        if (cronMatch(expr, d)) return new Date(d.getTime())
      }
      return null
    },
    /** 画布上所有配了定时/一次的节点（同一 agent 只取一次，多画布去重） */
    _scheduledItems() {
      const canvases = useCanvasStore().list
      const agents = useAgentStore().list
      const out: any[] = []
      const seen = new Set<number>()
      for (const canvas of canvases as any[]) {
        for (const n of canvas.nodes || []) {
          const a: any = (agents as any[]).find((x: any) => x.id === n.agent_id)
          if (!a || a.enabled === false || seen.has(a.id)) continue
          const t: any = a.trigger || {}
          if (t.type !== 'cron' && t.type !== 'schedule' && t.type !== 'once') continue
          seen.add(a.id)
          out.push({ a, t, canvas })
        }
      }
      return out
    },
    /** 落点会话：当前选中的同画布会话 → 该画布最近会话 → 新建 */
    async _convForCanvas(canvas: any) {
      let conv: any = this.list.find((x: any) => x.id === this.current && x.canvas_id === canvas.id)
        ?? this.list.find((x: any) => x.canvas_id === canvas.id)
      if (!conv) {
        conv = await this.create({
          name: `⏱ ${canvas.name}`, agent_ids: (canvas.nodes || []).map((x: any) => x.agent_id),
          canvas_id: canvas.id, workdir: canvas.workdir ?? null, execution_mode: canvas.execution_mode ?? null,
        })
      }
      return conv
    },
    async _setTriggerDone(a: any, t: any) {
      try { await useAgentStore().update(a.id, { ...a, trigger: { ...t, done: true } }) } catch { /* 标记失败不影响已触发的执行 */ }
    },
    _markFired(agentId: number, minuteKey: string, when: Date) {
      this._fired[agentId] = minuteKey
      this._lastRun[agentId] = when.getTime()
      this._saveSchedState()
    },
    async _fireScheduled(item: any, conv: any) {
      // 该智能体的接力链仍在跑：不再叠一轮（send 里的防重入会 alert，后台触发时绝不能弹窗）
      if ((this._runAgents[conv.id] ?? new Set<number>()).has(item.a.id)) {
        console.warn('[scheduler] 该智能体上一轮还没结束，跳过本次触发', item.a?.name)
        return
      }
      this.current = conv.id
      if (item.t.type === 'once') void this._setTriggerDone(item.a, item.t)
      const msg = String(item.t.message || '').trim() || '【定时触发】请执行任务'
      try {
        await this.send(item.a.id, msg)
      } catch (e) {
        console.warn('[scheduler] 触发失败', item.a?.name, e)
      }
    },
    async _cronTick() {
      const now = new Date()
      const mk = this._minuteKey(now)
      for (const item of this._scheduledItems()) {
        const { a, t } = item
        if (this._fired[a.id] === mk) continue
        let when: Date | null = null
        if (t.type === 'once') {
          if (t.done) continue
          const at = this._parseAt(t.at)
          if (!at || now.getTime() < at.getTime()) continue
          // 过期超过 24 小时：视为失效，只做标记（避免一周后突然弹出一条旧提醒）
          if (now.getTime() - at.getTime() > 24 * 3600 * 1000) {
            void this._setTriggerDone(a, t)
            continue
          }
          // 一次性任务按「预定时间所在分钟」防重（done 标记是异步落库的，不能只靠它）
          if (this._fired[a.id] === this._minuteKey(at)) continue
          when = at
        } else {
          if (!t.cron || !cronMatch(t.cron, now)) continue
          when = new Date(now.getFullYear(), now.getMonth(), now.getDate(), now.getHours(), now.getMinutes())
        }
        if (!this._schedQueue.some((q: any) => q.a.id === a.id && q.when.getTime() === when!.getTime())) {
          this._schedQueue.push({ a, t, canvas: item.canvas, when, retry: 0 })
        }
      }
      await this._drainSchedQueue()
    },
    async _drainSchedQueue() {
      let fired = 0
      while (this._schedQueue.length && fired < 4) {
        const item: any = this._schedQueue[0]
        const mk = this._minuteKey(item.when)
        if (this._fired[item.a.id] === mk) { this._schedQueue.shift(); continue }
        const conv = await this._convForCanvas(item.canvas)
        if (!conv) { this._schedQueue.shift(); continue }
        if (this.streamingConvIds.has(conv.id)) {
          // 会话正在流式：本轮不发，下一分钟再来；连续 3 次仍忙则丢弃（避免无限堆积）
          item.retry = (item.retry || 0) + 1
          if (item.retry >= 3) {
            this._schedQueue.shift()
            console.warn('[scheduler] 会话持续忙碌，跳过本轮触发', item.a?.name)
          }
          break
        }
        this._schedQueue.shift()
        this._markFired(item.a.id, mk, item.when)
        fired++
        void this._fireScheduled(item, conv)
      }
    },
    /** 启动补跑：只对勾了 catch_up 的周期任务生效（一次性任务在 tick 里天然补跑） */
    _catchUpScan() {
      const now = new Date()
      const mk = this._minuteKey(now)
      for (const item of this._scheduledItems()) {
        const { a, t, canvas } = item
        if (!t.catch_up || t.type === 'once') continue
        if (this._fired[a.id] === mk) continue
        const prev = this._prevCronRun(String(t.cron || ''), now)
        if (!prev) continue
        const last = this._lastRun[a.id] || 0
        if (last >= prev.getTime()) continue
        this._schedQueue.push({ a, t, canvas, when: prev, retry: 0 })
      }
      void this._drainSchedQueue()
    },


    /** 被消息目标开始输出（当前发言者是某条 call 连线的 to）→ 结束该条连线流动
     *  按 cid 操作对应会话的状态，避免并发流互相干扰。 */
    _callTargetOutputted(cid: number) {
      const edges = this._callEdges[cid]
      if (!edges || !edges.length) return
      const sp = this._speakingAgent[cid] ?? null
      if (sp == null) return
      const left = edges.filter(d => d.to !== sp)
      if (left.length !== edges.length) this._callEdges[cid] = left
    },

    /** 记录发言者（对齐历史版本按执行模式分流的高亮行为）：
     *  - 串行：speakingAgents 替换为当前 agent（同一时刻只有一个节点高亮发言）
     *  - 并行：speakingAgents 累加（一个发送方同时唤起 N 个接收方，同时高亮）
     *  执行模式优先取本轮 send 时锁定的值（镜像后端 turn._locked_exec_mode），
     *  恢复重放场景无锁定值时回落画布当前设置。 */
    _setSpeaker(cid: number, agentId: number) {
      this._speakingAgent[cid] = agentId
      let execMode = this._execModeLocked[cid] ?? null
      if (execMode == null) {
        const c = this.list.find((x: any) => x.id === cid)
        const canvas = c?.canvas_id != null ? useCanvasStore().list.find((x: any) => x.id === c.canvas_id) : null
        execMode = c?.execution_mode || canvas?.execution_mode || 'serial'
      }
      if (execMode === 'parallel') {
        const next = new Set(this._speakingAgents[cid] ?? new Set<number>())
        next.add(agentId)
        this._speakingAgents[cid] = next
      } else {
        this._speakingAgents[cid] = new Set([agentId])
      }
    },

    /** 高亮自愈：输出 / 工具行到达时，若发言者已不在高亮集合（异常轮次、F: 摘除、
     *  SPK_DONE 误清等），按当前串/并行模式补回，避免"气泡在正常输出但节点不高亮"。 */
    _ensureSpeaker(cid: number, agentId: number | null) {
      if (agentId == null) return
      const sa = this._speakingAgents[cid]
      if (!sa || !sa.has(agentId)) this._setSpeaker(cid, agentId)
    },

    _handleLine(c: any, line: string, runKey?: string) {
      const cid = c.id
      const msgs: RichMsg[] = c.messages || []
      const lastAssistant = msgs[msgs.length - 1]
      // 当前发言者（工具调用的发起者）——按运行隔离优先（并发运行互不串扰），let 以便 SPEAK: 行处理后同步更新
      let curAgent: number | null =
        runKey != null && runKey in this._runSpeaker ? (this._runSpeaker[runKey] ?? null) : (this._speakingAgent[cid] ?? null)
      // 登记参与归属：本运行内出现过的 agent 都记入 _runParts，收尾 _finishRun 按归属收敛消息
      const regPart = (id: number | null | undefined) => {
        if (runKey == null || id == null) return
        if (!this._runParts[runKey]) this._runParts[runKey] = new Set()
        this._runParts[runKey].add(id)
      }
      regPart(curAgent)

      // 行级发言方：新协议输出行自带 agent_id，优先按它归属；缺失时回落 curAgent（旧协议兼容）。
      // 并行并发下两条流交错到达，不能只靠最近一条 SPEAK: 隐式确定发言者。
      const tagged = _splitTagged(line)
      let lineAgent: number | null = curAgent
      if (tagged.aid != null) {
        lineAgent = tagged.aid
        if (lineAgent !== curAgent) {
          if (runKey != null) this._runSpeaker[runKey] = lineAgent
          this._setSpeaker(cid, lineAgent)
          curAgent = lineAgent
          regPart(lineAgent)
        }
      }

      if (line === 'DONE') {
        // 本运行结束：只有该会话没有其它并发运行时才复位会话级共享状态
        // （与 _finishRun 同口径——有并发运行时清共享状态会踩掉对方，收尾由各自 _finishRun 归属清理）
        const _mkIdx = runKey != null ? runKey.indexOf(':') : -1
        const _mkAidStr = _mkIdx >= 0 ? runKey!.slice(_mkIdx + 1) : ''
        const myAgent = _mkAidStr !== '' ? Number(_mkAidStr) : null
        const ra = this._runAgents[cid] ?? new Set<number>()
        const othersLeft = [...ra].some(a => a !== myAgent)
        if (!othersLeft) {
          this._handoffActive.delete(cid)

          this._callEdges[cid] = []
          this._toolCalls[cid] = {}
          this._toolPending[cid] = {}
          this._speakingAgent[cid] = null
          this._speakingAgents[cid] = new Set()
          this._originSpeaker[cid] = null
          this._execModeLocked[cid] = null
        }
        return
      }

      if (line === 'STOP') {
        // 后台运行被显式停止（POST /stop）：不算错误，给末尾流式消息补 [已停止] 标记
        this._sendError[cid] = false
        // 停止时一并清空未返回的工具流式状态，避免工具卡片永久"执行中"
        this._toolCalls[cid] = {}
        this._toolPending[cid] = {}
        this._toolPendingSince[cid] = {}
        const target = _resumableAssistantOf(msgs, curAgent)
          || (lastAssistant?.role === 'assistant' && lastAssistant.streaming ? lastAssistant : null)
        if (target) {
          target.streaming = false
          target.content = (target.content || '') + ' [已停止]'
        }
        return
      }

      if (line === 'RESET') {
        // 快通道检测到 <continue> → 后端清空本轮已流出的正文/思考，慢通道重新生成
        const own = _resumableAssistantOf(msgs, curAgent)
        if (own) {
          own.content = ''
          own.reasoning = ''
        }
        return
      }

      if (line.startsWith('SPK_DONE:')) {
        // 某个智能体的运行真正结束（正常完成/出错/被精确停止）→ 立即摘掉该节点高亮。
        // 接收方（接力子任务）的 DONE 行被后端过滤（会话级 DONE 只由顶层流发一次），
        // 若不单独通知，已停止运行的接收方节点会一直保持 speaking 高亮直到整轮结束。
        const id = parseInt(line.slice(9), 10)
        if (!Number.isNaN(id)) {
          const sa = this._speakingAgents[cid]
          if (sa && sa.has(id)) {
            const next = new Set(sa)
            next.delete(id)
            this._speakingAgents[cid] = next
          }
          if (this._speakingAgent[cid] === id) {
            // 该发言者已结束：把"最近发言者"让给仍在运行的第一个，没有则清空
            const rest = [...(this._speakingAgents[cid] ?? [])]
            this._speakingAgent[cid] = rest[0] ?? null
          }
          // 兜底复位该智能体残留的流式消息：接力链首递交任务后，会话级流仍在（下游在跑），
          // 若 F:/SPEAK:/A2A: 任一环节未闭合到它的泡泡，残留 streaming 会让其过程框强制展开、
          // 计时一直走（且气泡悬到下游节点旁被误认归属）。运行真正结束 → 闭合活动泡泡并补结束时间。
          const _ended = Date.now()
          for (const _m of msgs) {
            const am = _m as any
            if (am?.role === 'assistant' && am.streaming && (am.agent_id ?? null) === id) {
              am.streaming = false
              if (typeof am.startedAt === 'number' && typeof am.endedAt !== 'number') am.endedAt = _ended
            }
          }
          // 清掉该智能体尚未回结果的工具流式态，避免工具卡片永久"执行中"
          if (this._toolCalls[cid]) delete this._toolCalls[cid][id]
          if (this._toolPending[cid]) delete this._toolPending[cid][id]
          if (this._toolPendingSince[cid]) delete this._toolPendingSince[cid][id]
        }
        return
      }

      if (line.startsWith('N:')) {
        // 上限/中止提醒：对话区可见的独立消息（区别于进推理区的 RN:、区别于报错 E:）
        // ⚠️ 后端 _esc 转义了载荷内的 \n/\r/\\，这里用 _unesc 还原
        const text = stripContinueTag(_unesc(tagged.body))
        msgs.push({ role: 'assistant', content: text, notice: 'limit', streaming: false, ts: new Date().toISOString(), agent_id: lineAgent ?? undefined })
        return
      }

      if (line.startsWith('E:')) {
        // 后端错误行（LLM 调用失败/运行时异常/上游 HTTP 错误）→ 必须呈现给用户，
        // 否则表现为"无缘无故停止运行"
        // ⚠️ 后端 _esc 转义了 err_msg 内的 \n/\r/\\（防止多行异常详情破坏行协议），这里用 _unesc 还原
        this._sendError[cid] = true  // 后端报错 → 标记本轮为错误，finally 播放急促提示音
        const text = _unesc(tagged.body)
        // 错误文本按行级发言者归属（避免落到其他 agent 的消息上）
        const own = _resumableAssistantOf(msgs, lineAgent)
        if (own) {
          own.content = ((own.content || '') + (own.content ? '\n\n' : '') + text)
        } else {
          msgs.push({ role: 'assistant', content: text, streaming: false, ts: new Date().toISOString(), agent_id: lineAgent ?? undefined })
        }
        return
      }

      if (line.startsWith('RN:')) {
        // 深度思考流式增量 → 实时累加到当前流式 assistant 的 reasoning 字段
        // ⚠️ 后端 _esc 转义了 payload 内的 \n/\r/\\，这里用 _unesc 还原
        const text = stripContinueTag(_unesc(tagged.body))
        console.log('[RN] 收到思考增量 len=' + text.length + ', 预览=' + text.slice(0, 40).replace(/\n/g, '\\n'))
        // 按行级 agent 归属续写（不盲取末尾）：串并穿插输出下末尾可能是其他 agent 的消息
        this._ensureSpeaker(cid, lineAgent)
        const own = _resumableAssistantOf(msgs, lineAgent)
        if (own) {
          own.reasoning = (own.reasoning || '') + text
          console.log('[RN] 已累加到本 agent 的流式消息，累计总长=' + (own.reasoning || '').length)
        } else {
          // 思考先于正文到达（快通道常见）→ 先开一条流式 assistant 承接思考
          msgs.push({ role: 'assistant', content: '', reasoning: text, streaming: true, ts: new Date().toISOString(), startedAt: Date.now(), agent_id: lineAgent ?? undefined })
          console.log('[RN] 懒创建新的 assistant 来承接思考')
        }
      } else if (line.startsWith('T:')) {
        // 对方开始输出文字 → 结束指向它的 call 连线流动
        this._callTargetOutputted(cid)
        this._ensureSpeaker(cid, lineAgent)
        // 普通文字 → 追加到「行级发言者自己的」流式 assistant
        // ⚠️ 后端 _esc 转义了 payload 内的 \n/\r/\\，这里用 _unesc 还原
        const text = stripContinueTag(_unesc(tagged.body))
        const own = _resumableAssistantOf(msgs, lineAgent)
        if (own) {
          own.content = (own.content || '') + text
        } else {
          // 懒创建：正文真正到达时才开新的 assistant（不在 R: 后预建空泡泡，
          // 一次性多工具调用会产生 N-1 条空 assistant → 空消息泡泡）
          msgs.push({ role: 'assistant', content: text, streaming: true, ts: new Date().toISOString(), startedAt: Date.now(), agent_id: lineAgent ?? undefined })
        }
      } else if (line.startsWith('TS:')) {
        // 能力调用开始（名称已确定，参数仍在流式）→ 立即显示"正在调用: xxx"
        const name = tagged.body.trim()
        // name 位若误为调用 ID 形态，不覆盖已有工具名（保留状态 / 留空兜底）
        if (name && lineAgent != null && !_looksLikeToolCallId(name)) {
          this._ensureSpeaker(cid, lineAgent)
          // 工具行要挂在同 agent 的 assistant 下才渲染得出来：模型"只调工具、还没吐正文"
          // 时先补一条空占位当锚点，否则整条工具行（含文件名）要等 C: 才出现。
          // 参数收齐时 C: 会复用这条占位，不会多出空泡泡。
          if (!_resumableAssistantOf(msgs, lineAgent)) {
            msgs.push({ role: 'assistant', content: '', streaming: true, ts: new Date().toISOString(), startedAt: Date.now(), agent_id: lineAgent })
          }
          this._toolCalls[cid] = { ...(this._toolCalls[cid] ?? {}), [lineAgent]: { name, phase: 'args', streamingArgs: '', fileName: '' } }
        }
      } else if (line.startsWith('TD:')) {
        // 参数增量（accumulated 是累计到当前的原始 JSON 字符串）→ 实时更新
        const accumulated = _unesc(tagged.body)
        if (lineAgent != null && (this._toolCalls[cid] ?? {})[lineAgent]) {
          const tc = (this._toolCalls[cid] ?? {})[lineAgent]
          // 文件名一出现就记住：TD 大参数时只广播"首窗+尾窗"，路径可能滚出窗口，
          // 若每次都用当前片段重算，工具行上的文件名会闪一下就消失（要等 C: 才回来）。
          // 这里取「本次解析结果 || 已记住的值」，保证出现后立即显示且不再丢失。
          const fileName = extractToolFileName(tc.name, { _raw: accumulated }) || tc.fileName || ''
          this._toolCalls[cid] = { ...(this._toolCalls[cid] ?? {}), [lineAgent]: { ...tc, streamingArgs: accumulated, fileName } }
        } else {
          // 诊断日志：TD 到达但无法写入（未收到对应 TS 行 / speakingAgent 为空）
          console.warn('[TD] 无法写入 streamingArgs', { lineAgent, hasToolCall: lineAgent != null && !!(this._toolCalls[cid] ?? {})[lineAgent], len: accumulated.length, preview: accumulated.slice(0, 60) })
        }
      } else if (line.startsWith('C:')) {
        // tool_call 行协议兼容两种打标：
        //   三段 `id|name|args`（aid 已被 _splitTagged 剥离）；四段 `aid|id|name|args`
        //   （aid 非整数未被剥离时兜底）。
        // 注意：参数 JSON 内部可能含竖线（PowerShell 管道 `|` 等），不能按 split 后的
        // 段数判断四段——否则参数里的 `|` 会被误当成 aid 段，把 id/name/args 整体右移一格：
        // 命令前半段跑进工具名位、后半段落进 _raw。aid 是否剥离以 tagged.aid 为准。
        const _parts = tagged.body.split('|')
        let tcId: string, tcName: string, argsJson: string
        if (tagged.aid != null) {
          tcId = _parts[0] ?? ''; tcName = _parts[1] ?? ''; argsJson = _parts.slice(2).join('|')
        } else if (_parts.length >= 4) {
          tcId = _parts[1]; tcName = _parts[2]; argsJson = _parts.slice(3).join('|')
        } else {
          tcId = _parts[0] ?? ''; tcName = _parts[1] ?? ''; argsJson = _parts.slice(2).join('|')
        }
        let args: any = {}; try { args = JSON.parse(argsJson) } catch { args = { _raw: argsJson } }
        // 畸形兜底：name 位落入调用 ID（call_ 前缀 / 与 id 相同）→ 回退 TS 阶段已确定的工具名；
        // 仍缺则置空，绝不把 ID 写进名字字段（避免卡片把 tool_call_id 当工具名渲染）。
        const _stateName = (lineAgent != null ? (this._toolCalls[cid] ?? {})[lineAgent]?.name : '') || ''
        if (_looksLikeToolCallId(tcName, tcId)) {
          tcName = (_stateName && !_looksLikeToolCallId(_stateName, tcId)) ? _stateName : ''
        }
        // 参数收齐 → 阶段从 args 切到 exec（工具开始执行），同时清空流式参数；
        // 文件名沿用 args 阶段已解析出的值（C: 行里也能再算一次，双保险）
        if (lineAgent != null && tcName) {
          this._ensureSpeaker(cid, lineAgent)
          const _prevFile = (this._toolCalls[cid] ?? {})[lineAgent]?.fileName || ''
          this._toolCalls[cid] = { ...(this._toolCalls[cid] ?? {}), [lineAgent]: { name: tcName, phase: 'exec', fileName: extractToolFileName(tcName, args) || _prevFile } }
          this._toolPending[cid] = { ...(this._toolPending[cid] ?? {}), [lineAgent]: ((this._toolPending[cid] ?? {})[lineAgent] || 0) + 1 }
          if (!this._toolPendingSince[cid]) this._toolPendingSince[cid] = {}
          if (!this._toolPendingSince[cid][lineAgent]) this._toolPendingSince[cid][lineAgent] = Date.now()
        }
        // 沟通工具 cluster.handoff / cluster.send_message → 连线流动
        if (tcName === 'cluster.handoff' || tcName === 'cluster.send_message') this._handoffActive.add(cid)
        // 被消息目标以工具调用开场 → 结束指向它的流动
        this._callTargetOutputted(cid)
        // call 调用 → 仅「调用方 → 对方」一条连线开始流动
        if (tcName === 'cluster.send_message') {
          const toId = resolveAgentId(args?.to_agent)
          if (toId != null && lineAgent != null && toId !== lineAgent) {
            if (!this._callEdges[cid]) this._callEdges[cid] = []
            this._callEdges[cid].push({ from: lineAgent, to: toId, tcId })
          }
        }
        // 结束「行级发言者自己的」流式 assistant（串并穿插下末尾可能是其他 agent 的消息，不能一刀切）
        const ownC = _resumableAssistantOf(msgs, lineAgent)
        if (ownC) ownC.streaming = false
        // 去重：同一次工具调用（同一 tool_call_id）只保留一条，避免接力/多连接下重复落库
        if (!msgs.some((mm: any) => mm.role === 'tool_call' && mm.tool_call_id === tcId)) {
          // 工具卡片要挂在「前面最近一条同 agent 的 assistant」下才渲染得出来：
          // 末尾（跳过连续 tool_call/tool_result 后）不是同 agent 的 assistant
          // （接力切换发言者 / 正文还没到）→ 补一条空 assistant 作为工具行锚点
          let k = msgs.length - 1
          while (k >= 0 && (msgs[k].role === 'tool_call' || msgs[k].role === 'tool_result')) k--
          const anchor = k >= 0 ? msgs[k] : null
          if (anchor && anchor.role === 'assistant' && (anchor.agent_id ?? null) === (lineAgent ?? null)) {
            if (anchor.agent_id == null && lineAgent != null) anchor.agent_id = lineAgent
          } else {
            msgs.push({ role: 'assistant', content: '', ts: new Date().toISOString(), startedAt: Date.now(), agent_id: lineAgent ?? undefined })
          }
          msgs.push({ role: 'tool_call', content: '', name: tcName, tool_call_id: tcId, args, ts: new Date().toISOString(), agent_id: lineAgent ?? undefined })
        }
      } else if (line.startsWith('R:')) {
        // tool_result: [aid]|id|{json result}（aid 为行级发言方，旧协议省略）
        const rest = tagged.body; const sep = rest.indexOf('|')
        const tcId = rest.slice(0, sep), resultJson = rest.slice(sep + 1)
        let result: any = {}; try { result = JSON.parse(resultJson) } catch { result = { _raw: resultJson } }
        // tool_result 的 agent_id = 对应 tool_call 的发起者
        const tc = msgs.find((m: RichMsg) => m.role === 'tool_call' && m.tool_call_id === tcId)
        const tcAgent = tc?.agent_id ?? lineAgent ?? undefined
        const existedR = msgs.find((m: RichMsg) => m.role === 'tool_result' && m.tool_call_id === tcId)
        if (existedR) {
          existedR.result = result
          existedR.agent_id = tcAgent
        } else {
          msgs.push({ role: 'tool_result', content: '', tool_call_id: tcId, result, ts: new Date().toISOString(), agent_id: tcAgent })
        }
        // 文件被改动的工具执行完 → 广播事件，打开着的工作区面板立即刷新（不用等轮询间隔）
        if (tc?.name && MUTATING_FILE_TOOLS.has(_sanitizeToolName(tc.name))) {
          try { window.dispatchEvent(new CustomEvent('agentcluster:workspace-changed')) } catch { /* 非浏览器环境忽略 */ }
        }
        // 工具执行完成 → 只有本批所有工具都返回结果后才移除能力调用流式状态
        // （一次性多个工具时，第一个 R: 就清掉会让画布/聊天的"执行中"提前消失 → 空白气泡）
        let remain = -1
        if (tcAgent != null) {
          const leftP = { ...(this._toolPending[cid] ?? {}) }
          remain = (leftP[tcAgent] || 0) - 1
          if (remain > 0) leftP[tcAgent] = remain
          else delete leftP[tcAgent]
          this._toolPending[cid] = leftP
          if (remain <= 0) {
            if (this._toolPendingSince[cid]) delete this._toolPendingSince[cid][tcAgent]
          }
          if (remain <= 0 && (this._toolCalls[cid] ?? {})[tcAgent]) {
            const left = { ...(this._toolCalls[cid] ?? {}) }
            delete left[tcAgent]
            this._toolCalls[cid] = left
          }
        }
        // 集群编排改动画布/智能体 → 立即拉取，避免画布停留在旧内容
        if (tc?.name && CLUSTER_REFETCH.has(tc.name)) {
          void useCanvasStore().fetch()
          void useAgentStore().fetch()
        }
        // call 调用失败（未连线/找不到目标等）→ 立即结束该条连线流动
        if (tc?.name === 'cluster.send_message' && result?.error) {
          this._callEdges[cid] = (this._callEdges[cid] || []).filter(d => d.tcId !== tcId)
        }
        // 本批工具全部返回 → 才开一条流式 assistant 承接后续正文（"正在输入"指示）。
        // ⚠️ 不能每个 R: 都开：一次性调用多个工具会产生 N-1 条没有任何内容的空 assistant，
        // 它们永远收不到正文 → 渲染成空消息泡泡，还会把 tool_result 和 tool_call 拆散归属。
        if (remain <= 0) {
          // 按行级发言者归属判断是否已有"正在输入"空占位（串并穿插下末尾可能是其他 agent 的消息）
          const own = _resumableAssistantOf(msgs, lineAgent)
          const hasOpen = !!own && !(own.content || '').trim()
          if (!hasOpen) {
            msgs.push({ role: 'assistant', content: '', streaming: true, ts: new Date().toISOString(), startedAt: Date.now(), agent_id: lineAgent ?? undefined })
          }
        }
      } else if (line.startsWith('CX:')) {
        // 运行中上下文压缩事件（后端在把较早历史压成摘要后实时发出）：
        // 携带 {agent_id, summary_msg, split}，前端即时补写 conv.agent_compactions，
        // 让流式中的历史压缩遮挡摘要卡片立即显示（streaming 期间 refreshConv 提前返回、
        // 不会拉取后端最新 conv，若不在此补写卡片要等流式结束后才会出现）
        let st: any = null
        try { st = JSON.parse(line.slice(3)) } catch { st = null }
        const stAid = st?.agent_id
        const entry = st?.entry
        // entry = {summary_msg, split, ts}：把新卡片追加进该智能体的卡片列表（旧卡片保留）
        if (stAid != null && entry?.summary_msg && Number.isFinite(Number(entry?.split))) {
          if (!c.agent_compactions) c.agent_compactions = {}
          const aidKey = String(stAid)
          const list = c.agent_compactions[aidKey]
          const splitVal = Number(entry.split)
          // 幂等：同一 split 的卡片已存在则跳过（断连续订 / 接管回放会重复投递 CX 行）
          const exists = Array.isArray(list)
            ? list.some((x: any) => x && Number(x.split) === splitVal)
            : !!list && Number(list.split) === splitVal
          if (!exists) {
            if (Array.isArray(list)) list.push(entry)
            else if (list) c.agent_compactions[aidKey] = [list, entry]  // 旧版单卡 → 升级为列表
            else c.agent_compactions[aidKey] = [entry]
          }
        }
      } else if (line.startsWith('P:')) {
        // 危险操作手动确认（设置 → 权限设置 → 操作权限 = 手动确认）：P:{json 请求}
        // 后端在派发工具前阻塞等本弹窗，点允许/拒绝后经 POST /api/permissions/confirm 唤醒
        let preq: any = null
        try { preq = JSON.parse(line.slice(2)) } catch { preq = null }
        if (preq && typeof preq === 'object' && preq.id) usePermissionStore().push(preq)
      } else if (line.startsWith('SUB:')) {
        // 子智能体运行事件（agent.spawn 工具执行中实时发来）：tcId|{json ev}
        // 按工具调用归属：把事件追加到对应 tool_call 消息的 sub_process 数组，
        // 工具详情展开区的「子智能体过程」框实时渲染；历史会话由 tool 消息
        // 的 sub_process 字段（落库时写入）经 hydrateHistoryMsgs 恢复。
        const rest = line.slice(4); const sep = rest.indexOf('|')
        const tcId = rest.slice(0, sep), evJson = rest.slice(sep + 1)
        let ev: any = null
        try { ev = JSON.parse(evJson) } catch { ev = null }
        if (ev && typeof ev === 'object') {
          // 子智能体内部的危险操作 → 同样弹全局确认窗（permission 事件）
          if (ev.t === 'permission' && ev.id) usePermissionStore().push(ev)
          const tc = msgs.find((m: RichMsg) => m.role === 'tool_call' && m.tool_call_id === tcId)
          if (tc) {
            if (!Array.isArray(tc.sub_process)) tc.sub_process = []
            tc.sub_process.push(ev)
          }
        }
      } else if (line.startsWith('I:')) {
        // 图片引用（紧接 R: 行之后）：id|{json refs}
        const rest = line.slice(2); const sep = rest.indexOf('|')
        const tcId = rest.slice(0, sep), refsJson = rest.slice(sep + 1)
        let refs: any[] = []
        try { refs = JSON.parse(refsJson) } catch { refs = [] }
        if (!Array.isArray(refs)) refs = []
        // 找到刚刚的 tool_result 消息（按 tcId 匹配，取最后一条），把图片引用挂上去
        let target: RichMsg | undefined
        for (let i = msgs.length - 1; i >= 0; i--) {
          const m = msgs[i]
          if (m.role === 'tool_result' && m.tool_call_id === tcId) { target = m; break }
        }
        if (target) target.image_refs = refs
      } else if (line.startsWith('IMAGE:')) {
        // 历史协议兼容：工具生成的图片本地路径 IMAGE:<file_path>
        // 转换为新格式 image_refs={type:'file', src:<path>} 挂到最近的 tool_result
        const imgPath = line.slice(6).trim()
        if (imgPath) {
          let targetIdx = -1
          for (let i = msgs.length - 1; i >= 0; i--) {
            if (msgs[i].role === 'tool_result') { targetIdx = i; break }
          }
          if (targetIdx >= 0) {
            const t = msgs[targetIdx] as RichMsg
            if (!t.image_refs) t.image_refs = []
            if (!t.image_refs.find(r => r.src === imgPath)) {
              t.image_refs.push({ type: 'file', src: imgPath })
            }
          }
        }
      } else if (line.startsWith('F:')) {
        // 最终完整文本（通常前端不需要，已经有流式拼接了）
        this._callTargetOutputted(cid)
        // 本轮正文定稿 → 闭合行级发言者泡泡（再次被唤起/发言时必须新开，不续写旧泡泡）
        const finalIdx = _lastStreamingAssistantIdx(msgs, lineAgent)
        if (finalIdx >= 0) {
          const fin = msgs[finalIdx] as any
          fin.streaming = false
          if (typeof fin.startedAt === 'number' && typeof fin.endedAt !== 'number') fin.endedAt = Date.now()
        }
        // 并行模式下：源头 speaker 输出最终文本后立即从 speakingAgents 移除，
        // 让节点不再高亮——即使后端还在等待接收方完成
        const originId = this._originSpeaker[cid]
        if (originId != null && lineAgent === originId) {
          const sa = this._speakingAgents[cid]
          if (sa && sa.has(originId)) {
            const next = new Set(sa)
            next.delete(originId)
            this._speakingAgents[cid] = next
          }
          if (this._speakingAgent[cid] === originId) {
            // 还有其他 agent 在 speaking？把 speakingAgent 让给第一个
            const rest = [...(this._speakingAgents[cid] ?? [])]
            this._speakingAgent[cid] = rest[0] ?? null
          }
        }
      } else if (line.startsWith('SPEAK:')) {
        // 切换发言者：结束「旧发言者自己的」流式消息（末尾空占位直接丢弃），保持消息流时间序；
        // 后续进入接力段（聊天区过滤）。不能一刀切关末尾——串并穿插输出下末尾可能是新发言者的消息。
        const id = parseInt(line.slice(6), 10)
        if (curAgent != null && curAgent !== id) {
          const oldIdx = _lastStreamingAssistantIdx(msgs, curAgent)
          if (oldIdx >= 0) {
            const old = msgs[oldIdx] as any
            // 发言权交出去 → 前一发言者的泡泡必须闭合：
            // 空占位直接移除（R: 后开的"正在输入"无意义；工具锚点无 streaming 标记不受影响）；
            // 有内容的结束流式并补结束时间，绝不保留 streaming 供下次续写——
            // 否则该 agent 再次被唤起时的输出会粘连进旧泡泡（A 发消息给 B、B 回信再唤起 A 的场景）。
            if (!(old.content || '').trim() && !(old.reasoning || '').trim()) {
              old.streaming = false
              msgs.splice(oldIdx, 1)
            } else {
              old.streaming = false
              if (typeof old.startedAt === 'number' && typeof old.endedAt !== 'number') old.endedAt = Date.now()
            }
          }
        }
        if (!Number.isNaN(id)) {
          if (runKey != null) this._runSpeaker[runKey] = id   // 按运行隔离的发言者
          this._setSpeaker(cid, id)
          curAgent = id   // 同步更新局部变量，让后续 A2A:/T:/RN:/C: 行用正确的 agent_id
          regPart(id)
        }

        this._handoffActive.add(cid)
      } else if (line.startsWith('A2A:')) {
        // A2A 消息信封：结束「发送方自己的」流式消息 → 插入信封卡片（正文由后续 T: 懒创建）
        let env: any = null
        try { env = JSON.parse(line.slice(4)) } catch { env = { _raw: line.slice(4) } }
        this._handoffActive.add(cid)
        const fromAid = env?.from?.agent_id ?? curAgent
        regPart(env?.from?.agent_id ?? null)
        regPart(env?.to?.agent_id ?? null)
        const fromIdx = _lastStreamingAssistantIdx(msgs, fromAid)
        if (fromIdx >= 0) {
          const fromMsg = msgs[fromIdx] as any
          // 同 SPEAK:：发送方泡泡闭合——空占位移除，有内容结束流式并补 endedAt（不保留续写）
          if (!(fromMsg.content || '').trim() && !(fromMsg.reasoning || '').trim()) {
            fromMsg.streaming = false
            msgs.splice(fromIdx, 1)
          } else {
            fromMsg.streaming = false
            if (typeof fromMsg.startedAt === 'number' && typeof fromMsg.endedAt !== 'number') fromMsg.endedAt = Date.now()
          }
        }
        // 信封带双 agent_id：from.agent_id=发送方（画布源节点也应显示这条"我发出的"消息）
        //                 to.agent_id=接收方（画布目标节点应显示这条"我收到的"消息）
        msgs.push({
          role: 'a2a', envelope: env, ts: new Date().toISOString(),
          agent_id: env?.to?.agent_id ?? curAgent ?? undefined,   // 主 agent_id 存接收方，给接收方节点显示
          from_agent_id: env?.from?.agent_id ?? undefined,       // 发送方，给源节点也显示"我发的"
        } as any)
      }
      c.messages = msgs
    }
  }
})
