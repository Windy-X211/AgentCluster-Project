
<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount, onActivated, onDeactivated, watch, nextTick, render, createVNode } from 'vue'
import { useRoute } from 'vue-router'
import { useConvStore, useAgentStore, useCanvasStore, useModelStore, useSettingsStore, useLayoutStore } from '@/stores'
import { CANVAS_LIST_MIN, CANVAS_LIST_MAX } from '@/stores/layout'
import { convDisplayName, convTimeLabel, sortConvsByActivity, buildToolGroups, toolLabel, toolFileNameOf, cyclicWindow, stripContinueTag, parseTs } from '@/stores/conversation'
import { renderChatMarkdown } from '@/utils/markdown'
import { getAvatarGradient, getAvatarInitial } from '@/utils/avatar'
import { api } from '@/api'
import { API_BASE } from '@/utils/env'
import FileViewer, { type ViewerFile } from './FileViewer.vue'
import AgentEditDialog from './AgentEditDialog.vue'
import VizBlock from '@/extensions/VizBlock.vue'
import ChatBody from '@/extensions/ChatBody.vue'
import { setExtAPIImpl } from '@/extensions/loader'

/** 去掉消息首尾纯空行（保留中间换行）—— 用于修复气泡顶部空白；顺带剥离 <continue> 续跑标记 */
function trimMsgContent(s: string | undefined): string {
  if (!s) return ''
  return stripContinueTag(s).replace(/^\s*\n+/, '').replace(/\n+\s*$/, '')
}


const convs = useConvStore()
const agents = useAgentStore()
const canvases = useCanvasStore()
const models = useModelStore()
const settings = useSettingsStore()
const layout = useLayoutStore()

// —— 对话区显示偏好（设置中心可配置）——
// 其他智能体发给当前智能体的消息：是否显示、显示在左侧还是右侧
const showOtherAgents = computed(() => settings.data.chat_show_other_agents !== false)
const otherAgentsSide = computed<'left' | 'right'>(() => (settings.data.chat_other_agents_side === 'left' ? 'left' : 'right'))
// 对话区消息头像大小（设置中心可配置，默认 24px）
const chatAvatarSize = computed(() => {
  const v = Number(settings.data.chat_avatar_size)
  return Number.isFinite(v) && v >= 16 && v <= 48 ? v : 24
})

// 拓展 extAPI（由 loader 在启动时挂到 window；viz 组件需要它发送用户输入）
const extAPI = computed(() => (window as any).__extAPI__)

/** 消息是否处于"活动流式"状态：仅当全局确实在流（convs.streaming）且该消息标了 streaming
 *  才视为流式。避免历史遗留的 streaming:true（异常中断被持久化）渲染出永不消失的空泡泡+闪烁光标 */
function isStreamingMsg(m: any): boolean {
  return !!(m?.streaming && convs.streaming)
}

// —— 思考用时计时器：流式期间每秒 tick 驱动实时用时；停止后用缓存 end 算最终用时 ——
const nowTick = ref(Date.now())
let _elapsedTimer: ReturnType<typeof setInterval> | null = null
watch(() => convs.streaming, (v) => {
  if (v) {
    if (!_elapsedTimer) _elapsedTimer = setInterval(() => { nowTick.value = Date.now() }, 1000)
  } else {
    if (_elapsedTimer) { clearInterval(_elapsedTimer); _elapsedTimer = null }
    nowTick.value = Date.now()
  }
}, { immediate: true })
onBeforeUnmount(() => { if (_elapsedTimer) clearInterval(_elapsedTimer) })
function formatElapsed(ms: number): string {
  const s = Math.floor(ms / 1000)
  if (s < 60) return s + 's'
  const m = Math.floor(s / 60)
  return m + 'm' + (s % 60) + 's'
}
/** 计算本轮智能体运行用时：
 *  - 流式中：nowTick - 最早 startedAt（实时计时）
 *  - 已结束：最大 endedAt - 最早 startedAt（从消息本身取结束时间，组件重挂载也不会漂移）
 *  - 两者都没有足够数据时返回空串 */
function turnElapsedLabel(turn: any): string {
  let start = Infinity
  let end = -Infinity
  for (const ch of turn?.children || []) {
    if (ch.kind !== 'assistant') continue
    const msg: any = ch.msg
    const s = msg?.startedAt
    const e = msg?.endedAt
    if (typeof s === 'number' && s < start) start = s
    if (typeof e === 'number' && e > end) end = e
  }
  if (start === Infinity) return ''
  const live = isTurnActive(turn)
  let elapsed: number
  if (live) {
    elapsed = nowTick.value - start
  } else if (end > 0) {
    elapsed = end - start
  } else {
    return ''  // 结束了但没有 endedAt（极老的历史消息或 edge case），不显示错误的 Date.now() 推算
  }
  if (elapsed < 1000) return ''
  return formatElapsed(elapsed)
}

const input = ref('')
const currentAgentId = ref<number | null>(null)
const msgBox = ref<HTMLElement | null>(null)
const convListEl = ref<HTMLElement | null>(null)
const taRef = ref<HTMLTextAreaElement | null>(null)
// 语音输入（同声传译）
const isRecording = ref(false)
let mediaStream: MediaStream | null = null
let mediaRecorder: MediaRecorder | null = null
let audioChunks: Blob[] = []
let recordTimer: number | null = null
// 工作区拖拽到输入框：填入文件/文件夹绝对路径
const chatDropHover = ref(false)
let chatDragDepth = 0

// —— 附件（从电脑拖入的文件）——
interface ChatAttachment {
  id: string
  name: string
  path: string
  size: number
  content_type: string
  ext: string
  /** 图片缩略图的 objectURL（仅图片类型有） */
  previewUrl?: string
  /** 上传中/失败状态 */
  status: 'uploading' | 'ready' | 'error'
  errorMsg?: string
}
const attachments = ref<ChatAttachment[]>([])

const IMAGE_EXTS = new Set(['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'svg', 'ico'])
function isImageFile(name: string): boolean {
  const ext = name.split('.').pop()?.toLowerCase() || ''
  return IMAGE_EXTS.has(ext)
}
function formatFileSize(bytes: number): string {
  if (bytes < 1024) return bytes + ' B'
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB'
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB'
}
function fileIconOf(name: string): string {
  const ext = name.split('.').pop()?.toLowerCase() || ''
  const map: Record<string, string> = {
    pdf: '📄', doc: '📝', docx: '📝', txt: '📃', md: '📝',
    xls: '📊', xlsx: '📊', csv: '📊', json: '📋', yaml: '📋', yml: '📋',
    py: '🐍', js: '📜', ts: '📜', vue: '📜', html: '🌐', css: '🎨',
    zip: '🗜', rar: '🗜', '7z': '🗜',
    mp3: '🎵', wav: '🎵', mp4: '🎬', mov: '🎬',
  }
  return map[ext] || '📎'
}

/**
 * 从 DragEvent 的 dataTransfer.items 里用 webkitGetAsEntry 递归收集所有 File 对象。
 * Chrome / Edge / Safari 支持；Firefox 回退用 dataTransfer.files。
 *
 * 关键点：
 *  - 拖**文件夹**时 dt.files 可能返回占位符（0 size / 目录名本身），必须用 webkitGetAsEntry 才能拿到里面的文件
 *  - 拖**多个文件**时 dt.files 已经是完整的 FileList，但 webkitGetAsEntry 也能逐个取
 *  - 过滤系统垃圾文件：.DS_Store / Thumbs.db / desktop.ini / 隐藏文件
 *  - 返回 { files, relativePaths }：relativePaths[i] 是 files[i] 相对于最顶层根的路径（用 / 分隔）
 */
async function _extractFilesFromDataTransfer(e: DragEvent): Promise<{ files: File[]; relativePaths: string[] }> {
  const dt = e.dataTransfer
  if (!dt) return { files: [], relativePaths: [] }

  const SKIP_NAMES = new Set(['.DS_Store', 'Thumbs.db', 'desktop.ini', '$RECYCLE.BIN', 'System Volume Information'])

  // 递归采集函数
  async function collect(entry: any, basePath: string, acc: { files: File[]; paths: string[] }) {
    // 跳过以 . 开头的隐藏文件/目录 + 系统垃圾名
    const name = entry.name || ''
    if (!name || SKIP_NAMES.has(name) || name.startsWith('.')) return

    if (entry.isFile) {
      const file: File = await new Promise((resolve, reject) => {
        try { entry.file(resolve, reject) } catch (err) { reject(err) }
      })
      // 过滤零字节占位符（Chrome 对某些拖入的非文件对象会返回空 file）
      if (!file || file.size === 0) return
      acc.files.push(file)
      acc.paths.push(basePath ? `${basePath}/${name}` : name)
    } else if (entry.isDirectory) {
      const reader = entry.createReader()
      // readEntries 需要循环直到返回空数组（Chrome 单次最多返回 100 条）
      const readBatch = (): Promise<any[]> =>
        new Promise((resolve, reject) => {
          try { reader.readEntries(resolve, reject) } catch (err) { reject(err) }
        })
      let batch: any[]
      while ((batch = await readBatch()).length > 0) {
        for (const child of batch) {
          await collect(child, basePath ? `${basePath}/${name}` : name, acc)
        }
      }
    }
  }

  const acc: { files: File[]; paths: string[] } = { files: [], paths: [] }

  // 优先：dataTransfer.items（含目录信息）
  if (dt.items && dt.items.length > 0) {
    // 判断是否有 webkitGetAsEntry（Chrome/Edge/Safari）
    const hasEntryApi = Array.from(dt.items).some(it => (it as any).webkitGetAsEntry)
    if (hasEntryApi) {
      for (const item of Array.from(dt.items)) {
        const entry = (item as any).webkitGetAsEntry?.()
        if (!entry) continue
        await collect(entry, '', acc)
      }
      if (acc.files.length > 0) return { files: acc.files, relativePaths: acc.paths }
    }
  }

  // 回退：dataTransfer.files（Firefox / 单文件拖入时 items 可能为空但 files 有值）
  if (dt.files && dt.files.length > 0) {
    for (const f of Array.from(dt.files)) {
      if (!f || f.size === 0) continue
      const name = f.name || ''
      if (!SKIP_NAMES.has(name) && !name.startsWith('.')) {
        acc.files.push(f)
        acc.paths.push(name)
      }
    }
  }
  return { files: acc.files, relativePaths: acc.paths }
}

/** 上传一组 File 对象到后端，返回附件信息数组 */
async function uploadFiles(files: FileList | File[], relativePaths?: string[]): Promise<ChatAttachment[]> {
  const list = Array.from(files)
  const relPaths = (relativePaths && relativePaths.length === list.length) ? relativePaths : list.map(f => f.name)

  // 为每个文件先生成临时占位（带本地预览），再并行上传
  // 用 name+size+lastModified 三元组作为上传后匹配键（比 name+size 更稳）
  const atts: ChatAttachment[] = list.map((f, i) => ({
    id: crypto.randomUUID(),
    name: relPaths[i] || f.name,  // 有相对路径就完整显示（例如 myfolder/report.docx）
    path: '',
    size: f.size,
    content_type: f.type || '',
    ext: f.name.split('.').pop()?.toLowerCase() || '',
    previewUrl: isImageFile(f.name) ? URL.createObjectURL(f) : undefined,
    status: 'uploading',
    // 内部匹配用的原始签名（不进 template，只在运行时用来匹配后端返回）
    _sign: `${f.name}::${f.size}::${f.lastModified}::${i}`,
  } as ChatAttachment & { _sign: string }))
  attachments.value.push(...atts)

  // 执行上传（一次 POST 全量）
  const form = new FormData()
  list.forEach((f, i) => {
    // 把原始文件名保留（后端返回的 name 字段），相对路径通过单独 JSON 字段传
    form.append('files', f, f.name)
  })
  form.append('relative_paths', JSON.stringify(relPaths))
  try {
    const r = await fetch(`${API_BASE}/api/fs/upload`, { method: 'POST', body: form })
    if (!r.ok) {
      const err = await r.json().catch(() => ({ detail: '上传失败' }))
      throw new Error(err.detail || `HTTP ${r.status}`)
    }
    const data = await r.json()
    const uploaded: Array<{ name: string; path: string; size: number; content_type: string; ext: string; relative_path?: string; upload_index?: number }> = data.files || []
    // 匹配：优先按 upload_index；否则按 name+size+lastModified
    uploaded.forEach(u => {
      const idx = u.upload_index
      let match = idx != null ? atts[idx] : undefined
      if (!match) {
        // 退化匹配：name + size（如果有多个同签名的，只 match 第一个）
        match = atts.find(a => a.name === u.name && a.size === u.size)
      }
      if (match) {
        match.path = u.path
        match.status = 'ready'
        // 如果后端返回了 relative_path，把附件卡片的 name 显示成带路径的
        if (u.relative_path) match.name = u.relative_path
      }
    })
    atts.forEach(a => {
      if (a.status === 'uploading') { a.status = 'error'; a.errorMsg = '上传失败' }
    })
  } catch (e: any) {
    atts.forEach(a => { a.status = 'error'; a.errorMsg = e?.message || String(e) })
  }
  return atts
}

function removeAttachment(id: string) {
  const idx = attachments.value.findIndex(a => a.id === id)
  if (idx < 0) return
  const att = attachments.value[idx]
  if (att.previewUrl) URL.revokeObjectURL(att.previewUrl)
  attachments.value.splice(idx, 1)
}

/** 把附件列表格式化为文本，合并到发送内容里（markdown + 自定义链接格式供后处理） */
function attachmentsToText(): string {
  if (!attachments.value.length) return ''
  const lines: string[] = []
  for (const a of attachments.value) {
    if (a.status !== 'ready' || !a.path) continue
    // 所有 path/name 参数做 URL 编码（Windows 路径里的 \ / : 中文等安全）
    const enc = encodeURIComponent
    if (isImageFile(a.name)) {
      // 图片：markdown 图片语法 → 后处理成带点击事件的缩略图
      lines.push(`![${a.name}](/api/fs/image?path=${enc(a.path)})`)
    } else {
      // 其他文件：markdown 链接 → 后处理替换为可点击的文件卡片
      // href 用 /file-viewer?... 前缀，data 层解码
      lines.push(`[📎 ${a.name} · ${formatFileSize(a.size)}](/file-viewer?path=${enc(a.path)}&name=${enc(a.name)}&size=${a.size})`)
    }
  }
  return lines.join('\n\n')
}

/** 从 dataTransfer 取路径：优先工作区自定义类型，其次 file:// 列表（资源管理器拖入），最后纯文本 */
function dropPathFromEvent(e: DragEvent): string {
  const dt = e.dataTransfer
  if (!dt) return ''
  const own = dt.getData('application/x-agentcluster-path')
  if (own) return own
  const uri = dt.getData('text/uri-list')
  if (uri) {
    const line = uri.split('\n').map(s => s.trim()).filter(s => s && !s.startsWith('#'))[0] || ''
    if (line.toLowerCase().startsWith('file://')) {
      try {
        // file:///F:/a/b.txt → /F:/a/b.txt → 去掉开头斜杠（Windows 盘符路径）
        return decodeURIComponent(new URL(line).pathname).replace(/^\//, '')
      } catch { /* 解析失败走下面 */ }
    }
  }
  const plain = (dt.getData('text/plain') || '').trim()
  // 纯文本只有像单行路径时才采用，避免把整段聊天文本塞进输入框
  if (plain && !plain.includes('\n') && plain.length < 512 && /[\\/]/.test(plain)) return plain
  return ''
}
/** 把文本插入到输入框光标处（前后自动补空格），并把光标移到插入内容之后 */
function insertAtCursor(text: string) {
  const ta = taRef.value
  if (!ta) {
    input.value = input.value ? input.value.replace(/\s*$/, ' ') + text : text
    return
  }
  const s = ta.selectionStart ?? input.value.length
  const en = ta.selectionEnd ?? s
  const before = input.value.slice(0, s)
  const after = input.value.slice(en)
  const padB = before && !/\s$/.test(before) ? ' ' : ''
  const padA = after && !/^\s/.test(after) ? ' ' : ''
  input.value = before + padB + text + padA + after
  nextTick(() => {
    ta.focus()
    const pos = (before + padB + text).length
    ta.setSelectionRange(pos, pos)
  })
}
function onChatDragEnter() {
  chatDragDepth++
  chatDropHover.value = true
}
function onChatDragLeave() {
  chatDragDepth = Math.max(0, chatDragDepth - 1)
  if (!chatDragDepth) chatDropHover.value = false
}
/** 从 DragEvent 里快速提取本地路径：优先 text/uri-list，其次 text/plain（单行路径） */
function _extractDropPaths(e: DragEvent): string[] {
  const dt = e.dataTransfer
  if (!dt) return []
  const out: string[] = []

  // 1) text/uri-list：Chrome/Edge 一定会给（file:///C:/xxx/yyy.docx 格式）
  const uriList = dt.getData('text/uri-list')
  if (uriList) {
    for (const line of uriList.split('\n')) {
      const s = line.trim()
      if (!s || s.startsWith('#')) continue
      if (!s.toLowerCase().startsWith('file://')) continue
      try {
        // file:///F:/path/to/file → /F:/path/to/file → F:/path/to/file
        let decoded = decodeURIComponent(new URL(s).pathname)
        decoded = decoded.replace(/^\//, '')
        if (decoded) out.push(decoded)
      } catch { /* ignore */ }
    }
  }

  // 2) text/plain：单行 + 含路径分隔符（避免把聊天文本塞进输入框）
  if (out.length === 0) {
    const plain = (dt.getData('text/plain') || '').trim()
    if (plain && !plain.includes('\n') && plain.length < 512 && /[\\/]/.test(plain)) {
      out.push(plain)
    }
  }
  return out
}

/** 判断路径指向文件还是目录（后缀启发式：有扩展名大概率文件） */
function _looksLikeFile(p: string): boolean {
  const base = p.replace(/\\/g, '/').split('/').pop() || ''
  return /\.[a-zA-Z0-9]{1,5}$/.test(base)
}

/**
 * 把一组候选路径发给后端做"路径直通验证"（毫秒级，不读任何文件内容）
 * 返回 [{ path, ok, name, size, ext, skipped?, skip_reason? }]
 * 其中 ok=true 表示可以直接用（via="path"），ok=false 表示后端拒绝（通常是不在 ROOT 内）
 */
async function _verifyPaths(paths: string[]): Promise<any[]> {
  if (!paths.length) return []
  const form = new FormData()
  form.append('absolute_paths', JSON.stringify(paths))
  try {
    const r = await fetch(`${API_BASE}/api/fs/upload`, { method: 'POST', body: form })
    if (!r.ok) return []
    const data = await r.json()
    return data.files || []
  } catch {
    return []
  }
}

async function onChatDrop(e: DragEvent) {
  chatDragDepth = 0
  chatDropHover.value = false
  e.preventDefault()
  e.stopPropagation()

  // —— 优先级 1：本地路径直通（毫秒级，零上传）——
  //    从 text/uri-list 拿路径是最快的，Chrome/Edge 100% 有；
  //    后端 _safe_resolve 只放 ROOT 内的路径通过，ROOT 外的会返回 skipped=true
  const dropPaths = _extractDropPaths(e)
  if (dropPaths.length > 0) {
    // 分类：文件 → 走附件；文件夹 → 直接塞路径，让智能体自己遍历
    const filePaths = dropPaths.filter(_looksLikeFile)
    const dirPaths  = dropPaths.filter(p => !_looksLikeFile(p))

    // 文件夹路径 → 直接 insertAtCursor（零上传）
    for (const d of dirPaths) insertAtCursor(d)

    if (filePaths.length > 0) {
      // 发给后端验证：ROOT 内的秒过，ROOT 外的返回 skipped
      const verified = await _verifyPaths(filePaths)
      const useable  = verified.filter(v => !v.skipped)
      const rejected = verified.filter(v => v.skipped)

      // ROOT 内 → 直接当附件用（零上传！只是把路径塞进卡片）
      for (const v of useable) {
        attachments.value.push({
          id: crypto.randomUUID(),
          name: v.name,
          path: v.path,
          size: v.size,
          content_type: v.content_type || '',
          ext: v.ext || '',
          previewUrl: isImageFile(v.name) ? api.fs.rawUrl(v.path, v.size) : undefined,
          status: 'ready',
        })
      }

      // ROOT 外 → 才走 webkitGetAsEntry + 上传（兜底）
      if (rejected.length > 0) {
        const names = new Set(rejected.map(v => v.name))
        const { files, relativePaths } = await _extractFilesFromDataTransfer(e)
        // 只上传被拒绝的那些（按名字+大小近似匹配）
        const toUpload = files.filter((f, i) => {
          if (names.has(f.name)) return true
          // 再用路径前缀匹配一次（避免同名字漏掉）
          return rejected.some(r => r.path.endsWith('/' + f.name) || r.path.endsWith('\\' + f.name))
        })
        if (toUpload.length > 0) {
          const toPaths = relativePaths.filter((_, i) => toUpload.includes(files[i]))
          await uploadFiles(toUpload, toPaths)
        }
      }
      return
    }
    if (dirPaths.length > 0) return   // 只有目录，已经塞完
  }

  // —— 优先级 2：webkitGetAsEntry 递归（拖文件夹进 ROOT 外，或浏览器内部拖入）——
  const { files, relativePaths } = await _extractFilesFromDataTransfer(e)
  if (files.length > 0) {
    await uploadFiles(files, relativePaths)
    return
  }

  // —— 优先级 3：工作区拖拽路径 ——
  const path = dropPathFromEvent(e)
  if (path) insertAtCursor(path)
}
const renameId = ref<number | null>(null)
const renameVal = ref('')
// 对话记录折叠态（仅内存）：存 layout store 供 Home 布局感知——画布关闭时展开对话记录，
// 对话区缩回为浮层留位（Home.vue gridStyle 三态）
const convsCollapsed = computed({ get: () => layout.convsCollapsed, set: (v: boolean) => { layout.convsCollapsed = v } })
// 对话记录浮层只属于主界面：KeepAlive 停用 Home 时 Teleport 到 body 的内容不会随页面隐藏，
// 会残留在设置等路由页上（Vue 已知行为），因此仅在路由位于主界面时渲染浮层；返回主界面自动恢复
const route = useRoute()
const isHomeRoute = computed(() => route.path === '/')
const canvasesCollapsed = ref(true) // 画布列表默认折叠

// ============ 画布列表 / 对话区 分界线拖动 ============
// .divider 兼作拖动把手（视觉上仍是 1px 细线，实际有 6px 热区）：
// 上下拖动调节画布列表区高度；拖动中只改 store 内存值（不写 localStorage），
// 松开后一次性持久化，避免每帧写盘。折叠态下画布列表只剩标题栏，按下忽略。
const cvResizing = ref(false)
let cvDragStartY = 0
let cvDragStartH = 0
let cvDragMaxH = CANVAS_LIST_MAX

const canvasesPaneStyle = computed(() => (
  canvasesCollapsed.value ? {} : { height: `${layout.canvasListHeight}px` }
))

function onDividerDown(e: MouseEvent) {
  if (canvasesCollapsed.value) return          // 折叠态不响应，避免误触
  if (e.button !== 0) return
  e.preventDefault()
  cvResizing.value = true
  cvDragStartY = e.clientY
  cvDragStartH = layout.canvasListHeight
  const panel = (e.currentTarget as HTMLElement | null)?.closest('.right-panel') as HTMLElement | null
  const panelH = panel?.clientHeight || window.innerHeight
  // 下限保证画布列表可用，上限给对话区留 160px，避免把对话区压没
  cvDragMaxH = Math.max(CANVAS_LIST_MIN, Math.min(CANVAS_LIST_MAX, panelH - 160))
  document.body.style.cursor = 'row-resize'
  document.body.style.userSelect = 'none'
  window.addEventListener('mousemove', onDividerMove)
  window.addEventListener('mouseup', onDividerUp)
}
function onDividerMove(e: MouseEvent) {
  if (!cvResizing.value) return
  const h = cvDragStartH + (e.clientY - cvDragStartY)
  layout.canvasListHeight = Math.min(cvDragMaxH, Math.max(CANVAS_LIST_MIN, h))
}
function onDividerUp() {
  if (!cvResizing.value) return
  cvResizing.value = false
  document.body.style.cursor = ''
  document.body.style.userSelect = ''
  window.removeEventListener('mousemove', onDividerMove)
  window.removeEventListener('mouseup', onDividerUp)
  layout.setCanvasListHeight(layout.canvasListHeight)   // 落定后持久化
}
function onDividerDblClick() {
  if (canvasesCollapsed.value) return
  layout.resetCanvasListHeight()
}
const convDesc = ref(true) // 对话记录排序：true = 新在上，false = 新在下

// —— 对话记录分类方式：无分类 / 按集群（画布）/ 按工作区（会话级 workdir）；localStorage 记忆上次选择 ——
type ConvGroupMode = 'none' | 'cluster' | 'workspace'
function readConvGroupMode(): ConvGroupMode {
  try {
    const v = localStorage.getItem('agent-cluster.conversation.groupMode')
    if (v === 'cluster' || v === 'workspace' || v === 'none') return v
  } catch { /* ignore */ }
  return 'none'
}
const groupMode = ref<ConvGroupMode>(readConvGroupMode())
watch(groupMode, v => { try { localStorage.setItem('agent-cluster.conversation.groupMode', v) } catch { /* ignore */ } })
// 分组折叠状态：null = 未交互（默认折叠，仅当前打开对话所在组展开）；点击组头后进入手风琴模式（展开一组时其他组折叠）
const expandedGroupKeys = ref<Set<string> | null>(null)
watch(groupMode, () => { expandedGroupKeys.value = null }) // 切换分类方式 → 重置为默认折叠

// 图片浮窗：滚轮缩放（以鼠标为锚） + 鼠标拖拽平移 + 8 方向 resize
// —— 解耦架构：窗口尺寸 ≠ 图片缩放 ≠ 图片平移 ——
//   · lightboxW/H = 浮窗尺寸（resize 改这个）
//   · lbScale     = 图片额外缩放（滚轮/键盘改）
//   · lbPanX/Y    = 图片平移（鼠标拖拽）
//   · img { object-fit: contain; transform: translate(x,y) scale(s) }
const lightboxSrc = ref<string | null>(null)
const lightboxOpen = ref(false)
const lightboxX = ref(0)
const lightboxY = ref(0)
const lightboxW = ref(320)
const lightboxH = ref(240)
const lbOrigW = ref(600)
const lbOrigH = ref(400)
const lbScale = ref(1)
const lbPanX = ref(0)
const lbPanY = ref(0)
const lbBodyRef = ref<HTMLElement | null>(null)

const LB_TITLEBAR_H = 32
const LB_MIN_W = 160
const LB_MIN_H = 120
const LB_MAX_SCALE = 8
const LB_MIN_SCALE = 0.1

// 聊天附件预览器（文件卡片 / 消息内文件引用点击后打开内置 FileViewer）
const chatViewerFile = ref<ViewerFile | null>(null)
// 预览器归属的画布：null 走根级 /api/fs（绝对路径附件）；非 null 走画布工作区相对路径解析
const chatViewerCanvasId = ref<number | null>(null)

function closeChatViewer() {
  chatViewerFile.value = null
  chatViewerCanvasId.value = null
}

/** 图片 load：只保存原始尺寸，**不再改窗口大小**（图片 object-fit: contain 自动适配）。
 *  窗口尺寸由 openLightbox 一次到位按画布区最大值算好，避免闪变。 */
function onLightboxImgLoad(e: Event) {
  const img = e.target as HTMLImageElement
  if (!img) return
  lbOrigW.value = img.naturalWidth || img.width || 600
  lbOrigH.value = img.naturalHeight || img.height || 400
  // 图片已经 object-fit: contain 填满窗口了，这里只重置缩放/平移
  lbScale.value = 1; lbPanX.value = 0; lbPanY.value = 0
}
function clampLightboxPos() {
  const pad = 8
  const maxX = Math.max(pad, window.innerWidth - lightboxW.value - pad)
  const maxY = Math.max(pad, window.innerHeight - lightboxH.value - pad)
  lightboxX.value = Math.min(Math.max(pad, lightboxX.value), maxX)
  lightboxY.value = Math.min(Math.max(pad, lightboxY.value), maxY)
}
/** 八方向 resize 专用 clamp：保持"没被拖动的那条边"固定 */
function clampResizeEdges(d: string, newX: number, newY: number, newW: number, newH: number) {
  const pad = 8
  let nx = newX, ny = newY, nw = newW, nh = newH
  if (d.includes('e')) nw = Math.min(nw, window.innerWidth - pad - nx)
  if (d.includes('s')) nh = Math.min(nh, window.innerHeight - pad - ny)
  if (d.includes('w')) {
    const rightEdge = nx + nw // 固定右边界
    nw = Math.min(nw, rightEdge - pad)
    nx = rightEdge - nw
  }
  if (d.includes('n')) {
    const bottomEdge = ny + nh // 固定下边界
    nh = Math.min(nh, bottomEdge - pad)
    ny = bottomEdge - nh
  }
  // 整体再保底（极端尺寸）
  nw = Math.max(LB_MIN_W, nw); nh = Math.max(LB_MIN_H, nh)
  nx = Math.max(pad, nx); ny = Math.max(pad, ny)
  return { x: nx, y: ny, w: nw, h: nh }
}
/** 获取画布区（center 列）的 boundingRect；找不到时降级为整个视口内缩 16px
 *  注：画布关闭而工作区停靠时，center 列展示的是工作区面板，不能当画布区用 → 需有打开的画布 */
function getCanvasRect(): { x: number; y: number; w: number; h: number } {
  const center = document.querySelector('.app-root > .center') as HTMLElement | null
  if (canvases.current && center && center.offsetWidth > 0 && center.offsetHeight > 0) {
    const r = center.getBoundingClientRect()
    const topOffset = 52
    return { x: r.left + 8, y: r.top + topOffset, w: Math.max(200, r.width - 16), h: Math.max(120, r.height - topOffset - 8) }
  }
  return { x: 16, y: 60, w: window.innerWidth - 32, h: window.innerHeight - 80 }
}
/** 打开浮窗：一次就位——按画布区最大可用尺寸开窗口并居中，避免二次 resize 闪变 */
function openLightbox(src: string, _clickEvt?: MouseEvent) {
  if (!src) return
  const c = getCanvasRect()
  // 窗口一次到位：画布区 80% 宽、80% 高，保留画布区完整的可视 margin
  const pad = 16
  const maxBodyW = Math.max(200, c.w - pad * 2)
  const maxBodyH = Math.max(120, c.h - pad * 2 - LB_TITLEBAR_H)
  lightboxW.value = Math.max(LB_MIN_W, Math.round(maxBodyW) + pad)   // +pad 给 body 的 padding 8×2
  lightboxH.value = Math.max(LB_MIN_H, Math.round(maxBodyH) + pad + LB_TITLEBAR_H)
  lbScale.value = 1; lbPanX.value = 0; lbPanY.value = 0
  lightboxSrc.value = src
  lightboxOpen.value = true
  lightboxX.value = Math.round(c.x + Math.max(0, (c.w - lightboxW.value) / 2))
  lightboxY.value = Math.round(c.y + Math.max(0, (c.h - lightboxH.value) / 2))
  requestAnimationFrame(() => clampLightboxPos())
}
function closeLightbox() {
  lightboxOpen.value = false
  setTimeout(() => { lightboxSrc.value = null }, 200)
}
/** 从 lightboxSrc（/api/fs/image?path=…）解析出本地文件绝对路径；非本地图片返回 null */
const lightboxFilePath = computed<string | null>(() => {
  const src = lightboxSrc.value || ''
  const m = src.match(/[?&]path=([^&]+)/)
  if (!m) return null
  try { return decodeURIComponent(m[1]) } catch { return m[1] }
})
/** 标题栏显示名：本地文件取文件名；网络图片取 URL 末段；其余兜底"图片预览" */
const lightboxTitle = computed<string>(() => {
  const fp = lightboxFilePath.value
  if (fp) return fp.split(/[\\/]/).pop() || fp
  const src = lightboxSrc.value || ''
  if (/^https?:/i.test(src)) {
    try {
      const u = new URL(src)
      const last = decodeURIComponent(u.pathname.split('/').pop() || '')
      return last || u.hostname
    } catch { return src }
  }
  return '图片预览'
})
async function revealLightboxFile() {
  const fp = lightboxFilePath.value
  if (!fp) return
  try { await api.fs.reveal(fp) } catch (e) { console.error('[lightbox] 打开文件位置失败:', e) }
}
function onLightboxKey(e: KeyboardEvent) {
  if (!lightboxOpen.value) return
  if (e.key === 'Escape') { e.stopImmediatePropagation(); closeLightbox() }
  else if (e.key === '+' || e.key === '=') lbZoomAtWithAnchor(lbScale.value * 1.2, null)
  else if (e.key === '-') lbZoomAtWithAnchor(lbScale.value / 1.2, null)
  else if (e.key === '0') { lbScale.value = 1; lbPanX.value = 0; lbPanY.value = 0 }
}
/** 设置缩放，锚点 = body 内 (ax, ay)；null 表示 body 中心。
 *  保证鼠标指向的那个像素在屏幕上位置不变。
 *  transform: translate(pan) scale(s) 按 CSS 右→左顺序 = scale 后 translate；
 *  视觉位置 = center + (p-center)*s + pan。
 *  推导得：pan_new = (delta)(1 - s'/s) + pan_old*(s'/s)，其中 delta = anchor - center */
function lbZoomAtWithAnchor(s: number, anchor: { x: number; y: number } | null) {
  const newScale = Math.max(LB_MIN_SCALE, Math.min(LB_MAX_SCALE, s))
  if (newScale === lbScale.value) return
  const body = lbBodyRef.value
  const bw = body?.clientWidth ?? 320
  const bh = body?.clientHeight ?? 240
  const cx = bw / 2; const cy = bh / 2
  const ax = anchor?.x ?? cx; const ay = anchor?.y ?? cy
  const dx = ax - cx; const dy = ay - cy
  const ratio = newScale / lbScale.value
  lbPanX.value = dx * (1 - ratio) + lbPanX.value * ratio
  lbPanY.value = dy * (1 - ratio) + lbPanY.value * ratio
  lbScale.value = newScale
}
/** 双击 body：让图片按窗口尺寸自动填充（scale=1，pan=0） */
function onLbBodyDblClick() {
  lbScale.value = 1
  lbPanX.value = 0
  lbPanY.value = 0
}

// —— 滚轮缩放（以鼠标位置为锚，鼠标不动） ——
function onLbWheel(e: WheelEvent) {
  e.preventDefault()
  const body = lbBodyRef.value
  if (!body) { lbZoomAtWithAnchor(lbScale.value * (e.deltaY > 0 ? 0.85 : 1.18), null); return }
  const r = body.getBoundingClientRect()
  const ax = e.clientX - r.left
  const ay = e.clientY - r.top
  lbZoomAtWithAnchor(lbScale.value * (e.deltaY > 0 ? 0.85 : 1.18), { x: ax, y: ay })
}

// —— body 内鼠标拖拽平移图片 ——
let lbPanning = false
let lbPanStartX = 0
let lbPanStartY = 0
let lbPanStartPanX = 0
let lbPanStartPanY = 0
function onLbPanStart(e: MouseEvent) {
  // 只在左键、且事件 target 不是 body 里的滚动条时触发
  if (e.button !== 0) return
  lbPanning = true
  lbPanStartX = e.clientX; lbPanStartY = e.clientY
  lbPanStartPanX = lbPanX.value; lbPanStartPanY = lbPanY.value
  e.preventDefault()
  window.addEventListener('mousemove', onLbPanMove)
  window.addEventListener('mouseup', onLbPanEnd)
}
function onLbPanMove(e: MouseEvent) {
  if (!lbPanning) return
  let px = lbPanStartPanX + (e.clientX - lbPanStartX)
  let py = lbPanStartPanY + (e.clientY - lbPanStartY)
  // 限制 pan：图片至少要留 30% 在 body 里，防止拖到完全看不见
  const body = lbBodyRef.value
  if (body) {
    const bw = body.clientWidth
    const bh = body.clientHeight
    const halfImgW = (lbOrigW.value * lbScale.value) / 2 * 0.7
    const halfImgH = (lbOrigH.value * lbScale.value) / 2 * 0.7
    px = Math.max(-bw * 0.7, Math.min(bw * 0.7, px))
    py = Math.max(-bh * 0.7, Math.min(bh * 0.7, py))
    // 额外：按图片实际尺寸算更精确的 clamp
    const maxPanX = Math.max(0, lbOrigW.value * lbScale.value / 2 - bw * 0.3)
    const maxPanY = Math.max(0, lbOrigH.value * lbScale.value / 2 - bh * 0.3)
    px = Math.max(-maxPanX, Math.min(maxPanX, px))
    py = Math.max(-maxPanY, Math.min(maxPanY, py))
  }
  lbPanX.value = px
  lbPanY.value = py
}
function onLbPanEnd() {
  lbPanning = false
  window.removeEventListener('mousemove', onLbPanMove)
  window.removeEventListener('mouseup', onLbPanEnd)
}

// —— 标题栏拖拽移动 ——
let lbDragging = false
let lbDragStartX = 0
let lbDragStartY = 0
let lbWinStartX = 0
let lbWinStartY = 0
function onLbDragStart(e: MouseEvent) {
  lbDragging = true
  lbDragStartX = e.clientX; lbDragStartY = e.clientY
  lbWinStartX = lightboxX.value; lbWinStartY = lightboxY.value
  e.preventDefault(); e.stopPropagation()
  window.addEventListener('mousemove', onLbDragMove)
  window.addEventListener('mouseup', onLbDragEnd)
}
function onLbDragMove(e: MouseEvent) {
  if (!lbDragging) return
  lightboxX.value = lbWinStartX + (e.clientX - lbDragStartX)
  lightboxY.value = lbWinStartY + (e.clientY - lbDragStartY)
  clampLightboxPos()
}
function onLbDragEnd() {
  lbDragging = false
  window.removeEventListener('mousemove', onLbDragMove)
  window.removeEventListener('mouseup', onLbDragEnd)
}

// —— 八方向 resize ——
type LbResizeDir = 'n' | 's' | 'e' | 'w' | 'ne' | 'nw' | 'se' | 'sw'
let lbResizing = false
let lbResizeDir: LbResizeDir = 'se'
let lbResizeStartX = 0
let lbResizeStartY = 0
let lbResizeStartW = 0
let lbResizeStartH = 0
let lbResizeStartWinX = 0
let lbResizeStartWinY = 0
function onLbResizeStart(e: MouseEvent, dir: LbResizeDir) {
  lbResizing = true
  lbResizeDir = dir
  lbResizeStartX = e.clientX; lbResizeStartY = e.clientY
  lbResizeStartW = lightboxW.value; lbResizeStartH = lightboxH.value
  lbResizeStartWinX = lightboxX.value; lbResizeStartWinY = lightboxY.value
  e.preventDefault(); e.stopPropagation()
  window.addEventListener('mousemove', onLbResizeMove)
  window.addEventListener('mouseup', onLbResizeEnd)
}
function onLbResizeMove(e: MouseEvent) {
  if (!lbResizing) return
  const dx = e.clientX - lbResizeStartX
  const dy = e.clientY - lbResizeStartY
  const d = lbResizeDir
  let nx = lbResizeStartWinX
  let ny = lbResizeStartWinY
  let nw = lbResizeStartW
  let nh = lbResizeStartH
  // 东西方向：w 边向左拖 → x 减 + w 加；e 边只有 w 加
  if (d.includes('w')) {
    const newW = Math.max(LB_MIN_W, lbResizeStartW - dx)
    nx = lbResizeStartWinX + (lbResizeStartW - newW)
    nw = newW
  } else if (d.includes('e')) {
    nw = Math.max(LB_MIN_W, lbResizeStartW + dx)
  }
  // 南北方向：n 边向上拖 → y 减 + h 加；s 边只有 h 加
  if (d.includes('n')) {
    const newH = Math.max(LB_MIN_H, lbResizeStartH - dy)
    ny = lbResizeStartWinY + (lbResizeStartH - newH)
    nh = newH
  } else if (d.includes('s')) {
    nh = Math.max(LB_MIN_H, lbResizeStartH + dy)
  }
  // 专用 clamp：保持 opposite edge 固定
  const c = clampResizeEdges(d, nx, ny, nw, nh)
  lightboxX.value = c.x; lightboxY.value = c.y
  lightboxW.value = c.w; lightboxH.value = c.h
}
function onLbResizeEnd() {
  lbResizing = false
  window.removeEventListener('mousemove', onLbResizeMove)
  window.removeEventListener('mouseup', onLbResizeEnd)
}

/** img transform 计算属性 */
const lbImgTransform = computed(() =>
  `translate(${lbPanX.value}px, ${lbPanY.value}px) scale(${lbScale.value})`
)

// 对话列表浮层的 right 偏移量：
// - 画布打开：跟随右侧面板宽度（rightWidth + 10 视口 padding），紧贴对话区左缘覆盖画布；
// - 画布关闭 + 浮层展开：Home 布局为浮层留 250px 固定列，浮层宽度也是 250，正好填满该列。
//   画布关闭且工作区停靠在 center 列时，留位列整体右移了停靠列宽度，不能再用「视口宽 - 左列 - 280」
//   硬算（会压到停靠的工作区上）。改为实测右侧面板左缘：浮层右缘贴它，左缘自然落在停靠列右侧一个列间距处。
const winW = ref(window.innerWidth)
const onWinResize = () => { winW.value = window.innerWidth; measureRightPanel() }
const rootEl = ref<HTMLElement | null>(null)
const rightPanelLeft = ref(0)
const rightPanelTop = ref(0)
let rightPanelRO: ResizeObserver | null = null
function measureRightPanel() {
  const el = rootEl.value
  if (!el) return
  const r = el.getBoundingClientRect()
  rightPanelLeft.value = r.left
  rightPanelTop.value = r.top
}
const convFloatStyle = computed(() => {
  const top = rightPanelTop.value
  const base: Record<string, string> = top > 0
    ? { top: `${Math.round(top)}px`, maxHeight: `calc(100vh - ${Math.round(top) + 10}px)` }
    : {}
  if (canvases.current) return { ...base, right: `${layout.rightWidth + 10}px` }
  const w = winW.value
  const left = rightPanelLeft.value
  // 浮层宽 250 = 预留列宽；右缘离对话区 10px，左缘离智能体列表/工作区停靠面板也是 10px
  if (left > 0 && w > 0) return { ...base, right: `${Math.max(0, Math.round(w - left + 10))}px` }
  const leftPx = layout.agentsCollapsed ? 36 : 240
  return { ...base, right: `${Math.max(0, w - leftPx - 280)}px` }
})
/** 画布打开时浮层紧贴对话区左缘（直角右缘，抽屉式）；画布关闭时四周留 10px 间距，改为整卡圆角 */
const convFloatAttached = computed(() => !!canvases.current)

// 对话列表右键菜单
const selMode = ref(false)
const selectedIds = ref<number[]>([])
const ctxMenu = ref({ show: false, x: 0, y: 0, id: 0 as number | null })
// 画布列表右键菜单
const cvCtxMenu = ref({ show: false, x: 0, y: 0, id: 0 as number | null })

// ============ 智能体分组下拉 ============
const agentDdOpen = ref(false)
const agentTriggerEl = ref<HTMLElement | null>(null)
const ddPopEl = ref<HTMLElement | null>(null)
const chatPaneEl = ref<HTMLElement | null>(null)
const ddPosStyle = ref<Record<string, string>>({})
/** 当前会话中有对话的智能体（messages 中产出过消息的 agent_id，按首次发言顺序去重） */
const sessionAgents = computed(() => {
  const msgs = (convs.currentData() as any)?.messages
  if (!Array.isArray(msgs)) return []
  const seen = new Set<number>()
  const out: any[] = []
  for (const m of msgs) {
    const id = m?.agent_id
    if (id == null || seen.has(id)) continue
    seen.add(id)
    const a = agents.list.find((x: any) => x.id === id)
    if (a) out.push(a)
  }
  return out
})
/** 按分组分列：会话含 ≥2 个智能体子会话时置顶「本会话」列；其后「未分组」= 无组智能体；其余每列一个自定义组 */
const agentGroupsByColumn = computed(() => {
  const out: { id: 'session' | 'all' | number; name: string; agents: any[] }[] = []
  if (sessionAgents.value.length >= 2) {
    out.push({ id: 'session', name: '本会话', agents: sessionAgents.value })
  }
  out.push({ id: 'all', name: '未分组', agents: agents.list.filter(a => a.group_id == null) })
  for (const g of agents.groups) {
    out.push({ id: g.id, name: g.name, agents: agents.list.filter(a => a.group_id === g.id) })
  }
  return out
})
function currentAgentName(): string {
  if (currentAgentId.value == null) return '选择智能体'
  return agents.list.find(a => a.id === currentAgentId.value)?.name || '选择智能体'
}
function toggleAgentDd() { agentDdOpen.value = !agentDdOpen.value }
function updateDdPos() {
  const pop = ddPopEl.value
  const pane = chatPaneEl.value
  const input = pane?.querySelector('.chat-input') as HTMLElement | null
  if (!pop || !pane) return
  const paneR = pane.getBoundingClientRect()
  const popH = pop.offsetHeight || 300
  const inputTop = input ? input.getBoundingClientRect().top : paneR.bottom
  const popBottom = inputTop - 6
  let top = popBottom - popH
  // 上方不够时翻到下方
  const spaceAbove = inputTop - 8
  if (top < 8 && popH > spaceAbove) {
    top = inputTop + 6
  }
  ddPosStyle.value = {
    position: 'fixed',
    left: paneR.left + 'px',
    width: paneR.width + 'px',
    top: top + 'px',
  }
}
function onAgentDdOutside(e: MouseEvent) {
  if (!agentDdOpen.value) return
  const tgt = e.target as Node
  if (agentTriggerEl.value && agentTriggerEl.value.contains(tgt)) return
  if (ddPopEl.value && ddPopEl.value.contains(tgt)) return
  if (ddCtxEl.value && ddCtxEl.value.contains(tgt)) return
  agentDdOpen.value = false
}
function selectAgent(id: number) {
  currentAgentId.value = id
  agentDdOpen.value = false
}

// —— 下拉框智能体右键菜单（与左侧智能体列表右键同构：编辑 / 删除 / 归纳到分组） ——
const ddCtx = ref<{ a: any; x: number; y: number } | null>(null)
const ddCtxEl = ref<HTMLElement | null>(null)
const ddEditing = ref<any>(null)
/** 右键菜单位置夹紧：渲染后测量实际尺寸，确保不溢出视口（同 AgentList.clampToViewport） */
function clampDdCtx(el: HTMLElement | null, data: { x: number; y: number } | null) {
  if (!el || !data) return
  const r = el.getBoundingClientRect()
  const m = 8
  let x = data.x, y = data.y
  if (x + r.width > window.innerWidth - m) x = Math.max(m, window.innerWidth - r.width - m)
  if (y + r.height > window.innerHeight - m) y = Math.max(m, window.innerHeight - r.height - m)
  data.x = x
  data.y = y
}
function onDdAgentCtx(e: MouseEvent, a: any) {
  e.preventDefault(); e.stopPropagation()
  ddCtx.value = { a, x: e.clientX, y: e.clientY }
  nextTick(() => clampDdCtx(ddCtxEl.value, ddCtx.value))
}
function closeDdCtx() { ddCtx.value = null }
function onDdCtxOutside(e: MouseEvent) {
  if (!ddCtx.value) return
  const tgt = e.target as Node
  if (ddCtxEl.value && ddCtxEl.value.contains(tgt)) return
  closeDdCtx()
}
function ddCtxEdit() {
  if (!ddCtx.value) return
  ddEditing.value = ddCtx.value.a
  closeDdCtx()
  agentDdOpen.value = false
}
async function ddCtxDelete() {
  if (!ddCtx.value) return
  const a = ddCtx.value.a
  closeDdCtx()
  if (window.confirm(`确定删除智能体「${a.name}」吗？其在画布上的节点与连线会一并清理。`)) {
    await agents.remove(a.id)
    if (currentAgentId.value === a.id) currentAgentId.value = null
  }
}
async function ddCtxAssign(groupId: number | null) {
  if (!ddCtx.value) return
  const a = ddCtx.value.a
  closeDdCtx()
  await agents.assignToGroup(a.id, groupId)
}
async function ddCtxNewGroupAndAssign() {
  if (!ddCtx.value) return
  const a = ddCtx.value.a
  closeDdCtx()
  const name = window.prompt('请输入组名')?.trim()
  if (!name) return
  const g = await agents.createGroup({ name })
  await agents.assignToGroup(a.id, g.id)
}

// —— 分组列横向滑杆：自定义底部滑块，支持拖拽 / 点击轨道翻页 ——
const ddScrollEl = ref<HTMLElement | null>(null)
const ddScrollLeft = ref(0)
const ddScrollW = ref(0)
const ddClientW = ref(0)

const ddNeedsSlider = computed(() => ddScrollW.value > ddClientW.value + 1)
const ddThumbW = computed(() => {
  if (!ddNeedsSlider.value || ddClientW.value === 0) return 0
  return Math.max(28, Math.round(ddClientW.value * ddClientW.value / ddScrollW.value))
})
const ddMaxScroll = computed(() => Math.max(0, ddScrollW.value - ddClientW.value))
const ddMaxThumbLeft = computed(() => Math.max(0, ddClientW.value - ddThumbW.value))
const ddThumbLeft = computed(() => {
  if (ddMaxScroll.value <= 0) return 0
  return Math.round((ddScrollLeft.value / ddMaxScroll.value) * ddMaxThumbLeft.value)
})
const ddThumbStyle = computed(() => ({
  left: ddThumbLeft.value + 'px',
  width: ddThumbW.value + 'px',
}))

function syncDdMetrics() {
  const el = ddScrollEl.value
  if (!el) return
  ddScrollW.value = el.scrollWidth
  ddClientW.value = el.clientWidth
  ddScrollLeft.value = el.scrollLeft
}
function onDdScroll() {
  const el = ddScrollEl.value
  if (!el) return
  ddScrollLeft.value = el.scrollLeft
}
function onDdWheel(e: WheelEvent) {
  // 鼠标滚轮在列区内转为横向滚动（默认竖向会触发页面滚动）
  const el = ddScrollEl.value
  if (!el) return
  if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
    e.preventDefault()
    el.scrollLeft += e.deltaY
    ddScrollLeft.value = el.scrollLeft
  }
}

let ddDragging = false
let ddDragStartX = 0
let ddDragStartLeft = 0
function onThumbDown(e: MouseEvent) {
  if (!ddNeedsSlider.value) return
  e.preventDefault()
  e.stopPropagation()
  ddDragging = true
  ddDragStartX = e.clientX
  ddDragStartLeft = ddThumbLeft.value
  window.addEventListener('mousemove', onThumbMove)
  window.addEventListener('mouseup', onThumbUp)
}
function onThumbMove(e: MouseEvent) {
  if (!ddDragging) return
  const el = ddScrollEl.value
  if (!el) return
  const dx = e.clientX - ddDragStartX
  const newLeft = Math.max(0, Math.min(ddMaxThumbLeft.value, ddDragStartLeft + dx))
  const newScroll = ddMaxScroll.value > 0
    ? (newLeft / ddMaxThumbLeft.value) * ddMaxScroll.value
    : 0
  el.scrollLeft = newScroll
  ddScrollLeft.value = newScroll
}
function onThumbUp() {
  ddDragging = false
  window.removeEventListener('mousemove', onThumbMove)
  window.removeEventListener('mouseup', onThumbUp)
}
function onTrackDown(e: MouseEvent) {
  if ((e.target as HTMLElement)?.classList.contains('dd-thumb')) return
  const el = ddScrollEl.value
  if (!el) return
  const trackRect = (e.currentTarget as HTMLElement).getBoundingClientRect()
  const clickX = e.clientX - trackRect.left
  const thumbCenter = ddThumbLeft.value + ddThumbW.value / 2
  const page = ddClientW.value * 0.8
  if (clickX < thumbCenter) el.scrollLeft = Math.max(0, ddScrollLeft.value - page)
  else el.scrollLeft = Math.min(ddMaxScroll.value, ddScrollLeft.value + page)
  ddScrollLeft.value = el.scrollLeft
}

// 弹层打开时测量；列内容变化时也需要重新测量（用 watch）
watch(agentDdOpen, async (open) => {
  if (open) {
    await nextTick()
    updateDdPos()
    syncDdMetrics()
  } else {
    if (ddScrollEl.value) ddScrollEl.value.scrollLeft = 0
    ddScrollLeft.value = 0
  }
})
watch([() => agents.list, () => agents.groups, agentGroupsByColumn], async () => {
  if (agentDdOpen.value) {
    await nextTick()
    syncDdMetrics()
  }
})
function onWinResizeDd() {
  if (agentDdOpen.value) { updateDdPos(); syncDdMetrics() }
  modelDdOpen.value = false
  wdDdOpen.value = false
  if (lightboxOpen.value) clampLightboxPos()
}
onMounted(() => {
  document.addEventListener('mousedown', onAgentDdOutside)
  document.addEventListener('mousedown', onModelDdOutside)
  document.addEventListener('mousedown', onDdCtxOutside)
  document.addEventListener('mousedown', onWdDdOutside)
  window.addEventListener('resize', onWinResizeDd)
})
onBeforeUnmount(() => {
  document.removeEventListener('mousedown', onAgentDdOutside)
  document.removeEventListener('mousedown', onModelDdOutside)
  document.removeEventListener('mousedown', onDdCtxOutside)
  document.removeEventListener('mousedown', onWdDdOutside)
  window.removeEventListener('resize', onWinResizeDd)
  window.removeEventListener('mousemove', onThumbMove)
  window.removeEventListener('mouseup', onThumbUp)
})
// ============ 智能体分组下拉 end ============

// ============ 模型快速切换下拉（接口 + 具体模型，修改当前选中智能体） ============
const modelDdOpen = ref(false)
const modelTriggerEl = ref<HTMLElement | null>(null)
const modelPopEl = ref<HTMLElement | null>(null)
const modelPosStyle = ref<Record<string, string>>({})

const currentAgent = computed(() => agents.list.find((a: any) => a.id === currentAgentId.value) || null)

/** 下拉框选中的智能体是否正在输出（含工具执行窗口）。
 *  发送/停止按钮按「选中智能体」切换，而不是会话级 streaming：同一会话里其他
 *  智能体并行/接力运行时，当前未运行的选中智能体不应显示停止按钮。 */
const currentAgentRunning = computed(() => convs.agentStreaming(currentAgentId.value))

/** 当前生效接口 id：智能体未指定接口（interface_id=null）→ 跟随设置页的默认接口
 *  （与后端 core/model_interfaces 一致：设置里登记的默认接口，未登记时回退列表第 0 个） */
const effectiveIfaceId = computed(() => {
  const a = currentAgent.value
  if (!a) return null
  if (a.interface_id != null) return a.interface_id
  return settings.defaultInterfaceId(models.list)
})
/** 是否为默认接口（所有 interface_id=null 的智能体实际使用它） */
function isDefaultIface(id: number) { return settings.defaultInterfaceId(models.list) === id }

/** 当前选中智能体的模型标签：接口名 · 具体模型名（未指定接口时按默认接口解析） */
function currentModelLabel(): string {
  const a = currentAgent.value
  if (!a) return '选择模型'
  const mi = models.list.find((m: any) => m.id === effectiveIfaceId.value)
  const modelName = a.model || mi?.default_model || ''
  if (!modelName) return mi?.name || '默认'
  return `${mi?.name || '?'} · ${modelName}`
}

/** 接口下可选模型列表：default_model 兜底置顶 */
function ifaceModelList(mi: any): string[] {
  const list = [...(mi?.models || [])]
  if (mi?.default_model && !list.includes(mi.default_model)) list.unshift(mi.default_model)
  return list
}

/** 该接口/模型是否是当前智能体正在使用的（未指定接口时按默认接口匹配） */
function isModelActive(ifaceId: number, modelName: string): boolean {
  const a = currentAgent.value
  if (!a || effectiveIfaceId.value !== ifaceId) return false
  if (a.model === modelName) return true
  if (!a.model) {
    const mi = models.list.find((m: any) => m.id === ifaceId)
    return mi?.default_model === modelName
  }
  return false
}

async function selectModel(ifaceId: number, modelName: string) {
  const a = currentAgent.value
  modelDdOpen.value = false
  if (!a) return
  await agents.update(a.id, { ...a, interface_id: ifaceId, model: modelName })
}

function toggleModelDd() { modelDdOpen.value = !modelDdOpen.value }

function updateModelDdPos() {
  const pop = modelPopEl.value
  const trigger = modelTriggerEl.value
  if (!pop || !trigger) return
  const tr = trigger.getBoundingClientRect()
  const popH = pop.offsetHeight || 320
  let top = tr.top - popH - 6
  if (top < 8) top = tr.bottom + 6
  modelPosStyle.value = {
    position: 'fixed',
    left: tr.left + 'px',
    width: '300px',
    maxWidth: (window.innerWidth - tr.left - 8) + 'px',
    top: top + 'px',
  }
}

function onModelDdOutside(e: MouseEvent) {
  if (!modelDdOpen.value) return
  const tgt = e.target as Node
  if (modelTriggerEl.value && modelTriggerEl.value.contains(tgt)) return
  if (modelPopEl.value && modelPopEl.value.contains(tgt)) return
  modelDdOpen.value = false
  reasoningDdOpen.value = false
}

watch(modelDdOpen, async (open) => {
  if (open) {
    await nextTick()
    updateModelDdPos()
    fetchReasoningCapabilities()
  }
  if (!open) { reasoningDdOpen.value = false }
})

// ============ 推理等级选择（动态检测） ============
const DEFAULT_REASONING_LEVELS = [
  { value: 'off',  label: 'Off',  desc: '不启用推理' },
  { value: 'low',  label: 'Low',  desc: '轻度推理' },
  { value: 'high', label: 'High', desc: '深度推理' },
  { value: 'max',  label: 'Max',  desc: '最大推理' },
]
const reasoningLevels = ref<any[]>(DEFAULT_REASONING_LEVELS)
const reasoningDdOpen = ref(false)
const reasoningSupported = ref(false)
const reasoningLoading = ref(false)

function reasoningLevelLabel(v?: string): string {
  const opts = reasoningLevels.value
  const opt = opts.find((o: any) => o.value === (v || 'off'))
  return opt ? opt.label : 'Off'
}

async function fetchReasoningCapabilities() {
  const a = currentAgent.value
  const ifaceId = effectiveIfaceId.value
  if (!a || ifaceId == null) {
    reasoningSupported.value = false
    return
  }
  const mi = models.list.find((m: any) => m.id === ifaceId)
  const modelName = a.model || mi?.default_model || ''
  if (!modelName) {
    reasoningSupported.value = false
    return
  }
  reasoningLoading.value = true
  reasoningLevels.value = DEFAULT_REASONING_LEVELS
  reasoningSupported.value = true
  try {
    const res = await api.models.detectReasoning(ifaceId, modelName)
    if (res.status === 'confirmed' && res.options?.length) {
      reasoningLevels.value = [
        { value: 'off', label: 'Off', desc: '不启用推理' },
        ...res.options.map((o: any) => ({ value: o.value, label: o.label, desc: '' })),
      ]
      reasoningSupported.value = true
    } else if (res.status === 'unsupported') {
      reasoningSupported.value = false
    } else {
      // unknown — 仍显示默认四级，用户可自行尝试
      reasoningLevels.value = DEFAULT_REASONING_LEVELS
      reasoningSupported.value = true
    }
  } catch {
    reasoningLevels.value = DEFAULT_REASONING_LEVELS
    reasoningSupported.value = true
  } finally {
    reasoningLoading.value = false
  }
}

async function selectReasoningLevel(level: string) {
  reasoningDdOpen.value = false
  const a = currentAgent.value
  if (!a) return
  await agents.update(a.id, { ...a, reasoning_level: level })
}
// ============ 推理等级选择 end ============
// ============ 模型快速切换下拉 end ============

// ============ 工作区下拉（会话级 workdir：浏览 / 选择历史记录，✕ 移除记录） ============
const wdDdOpen = ref(false)
const wdTriggerEl = ref<HTMLElement | null>(null)
const wdPopEl = ref<HTMLElement | null>(null)
const wdPosStyle = ref<Record<string, string>>({})
const wdHistory = ref<string[]>([])

/** 当前会话的 workdir（去空白；null=未设置，运行时回退画布/全局默认） */
const convWorkdir = computed(() => {
  const c = convs.currentData() as any
  return ((c?.workdir || '')).trim() || null
})
function toggleWdDd() { wdDdOpen.value = !wdDdOpen.value }
/** 打开时拉取历史记录（惰性播种：旧数据缺 workspace_history 时从 画布 ∪ 会话 ∪ default_workdir 汇总） */
async function loadWdHistory() {
  const seed = [
    ...canvases.list.map((c: any) => c.workdir),
    ...convs.list.map((c: any) => c.workdir),
    settings.data?.default_workdir,
  ]
  wdHistory.value = await settings.ensureWorkspaceHistory(seed)
}
function updateWdDdPos() {
  const pop = wdPopEl.value
  const trigger = wdTriggerEl.value
  if (!pop || !trigger) return
  const tr = trigger.getBoundingClientRect()
  const popH = pop.offsetHeight || 260
  let top = tr.top - popH - 6
  if (top < 8) top = tr.bottom + 6
  wdPosStyle.value = {
    position: 'fixed',
    left: tr.left + 'px',
    width: '300px',
    maxWidth: (window.innerWidth - tr.left - 8) + 'px',
    top: top + 'px',
  }
}
function onWdDdOutside(e: MouseEvent) {
  if (!wdDdOpen.value) return
  const tgt = e.target as Node
  if (wdTriggerEl.value && wdTriggerEl.value.contains(tgt)) return
  if (wdPopEl.value && wdPopEl.value.contains(tgt)) return
  wdDdOpen.value = false
}
watch(wdDdOpen, async (open) => {
  if (open) {
    await loadWdHistory()
    await nextTick()
    updateWdDdPos()
  }
})
/** 选择工作区（null=未设置）：写当前会话；选中智能体在当前画布中 → 画布工作区同步改为同值
 *  （含清空：两边始终一致）；非 null 顺带记录到历史 */
async function selectWorkdir(path: string | null) {
  const c = convs.currentData() as any
  if (!c) { wdDdOpen.value = false; return }
  wdDdOpen.value = false
  if (((c.workdir || '').trim() || null) !== path) {
    await convs.update(c.id, { workdir: path })
  }
  // 同步到「工作区面板所绑的那张画布」（画布打开时就是当前画布，关闭时是停靠画布）：
  // 选中智能体在该画布节点中 / 会话绑定该画布 / 面板正显示它，任一成立都按同一个工作区处理，
  // 保证下拉框与浮窗/停靠面板永远是同一个目录。
  const cv = wdSyncCanvas.value
  if (cv) {
    const nodes = (cv.nodes ?? []) as any[]
    const agentIn = currentAgentId.value != null
      && nodes.some((n: any) => Number(n.agent_id) === Number(currentAgentId.value))
    const convBound = c.canvas_id != null && Number(c.canvas_id) === Number(cv.id)
    if (agentIn || convBound || layout.wsVisible) {
      try {
        const res: any = await api.canvases.setWorkdir(cv.id, path)
        applyCanvasWorkdirLocal(cv.id, res?.workdir ?? path)
      } catch (e) { console.error('[RightPanel] 画布工作区同步失败:', e) }
    }
  }
  if (path) {
    await settings.recordWorkspace(path)
    wdHistory.value = await settings.ensureWorkspaceHistory()
  }
}
/** 移除一条工作区记录（仅删记录；不影响会话/画布当前设置——当前会话仍用它时按钮态保留） */
async function removeWdRecord(path: string) {
  await settings.removeWorkspaceRecord(path)
  wdHistory.value = wdHistory.value.filter(x => x !== path)
}
/** 浏览…：系统文件夹选择框，选中即设置当前会话工作区并记录 */
async function browseWdDir() {
  try {
    const res = await api.storage.pickFolder(convWorkdir.value || '', '选择工作区文件夹')
    if (res?.path) await selectWorkdir(res.path)
  } catch (e: any) {
    alert('浏览失败：' + (e?.message || e))
  }
}
/** 显示/隐藏工作区浮窗：直接开关 MainView 里的全局单例浮窗（不依赖画布右键菜单）
 *  隐藏走 hideWorkspace 立即生效；显示只发打开请求（定位交给 MainView）
 *  画布打开时锚在画布区域中心偏上；画布未打开时不给锚点，让 MainView 落到原画布区域 */
function toggleWorkspaceOverlay() {
  wdDdOpen.value = false
  if (layout.wsVisible) { layout.hideWorkspace(); return }
  const board = document.querySelector('.canvas-board') as HTMLElement | null
  const br = board?.getBoundingClientRect()
  const usable = !!br && br.width > 200 && br.height > 200
  layout.requestShowWorkspace(
    usable ? br!.left + br!.width / 2 : undefined,
    usable ? br!.top + 60 : undefined,
  )
}
// ============ 工作区下拉 end ============

const conv = computed(() => convs.currentData())
const canvas = computed(() => canvases.current)
// —— 会话工作区与画布工作区联动（选中智能体在当前打开画布中时双向一致） ——
/** 选中智能体是否在当前打开画布的节点中（与 newConv 画布绑定校验同源；小窗无画布恒 false） */
const agentInCanvas = computed(() => {
  const cv = canvas.value
  return !!(cv && currentAgentId.value != null
    && (cv.nodes ?? []).some((n: any) => Number(n.agent_id) === Number(currentAgentId.value)))
})
/** 画布工作区落到本地 store（防期间切画布串扰；与 CanvasBoard.saveWorkdir 同款更新方式）。
 *  画布可能已关闭（停靠态由右侧下拉改目录）：此时 current 为空，也要更新 list 里那一项，
 *  否则 MainView 停靠面板读到的还是旧 workdir。 */
function applyCanvasWorkdirLocal(cvId: number, wd: string | null) {
  if (canvases.current?.id === cvId) {
    canvases.current = { ...(canvases.current as any), workdir: wd }
    const i = canvases.list.findIndex(x => x.id === cvId)
    if (i >= 0) canvases.list[i] = canvases.current
    return
  }
  const i = canvases.list.findIndex(x => x.id === cvId)
  if (i >= 0) canvases.list[i] = { ...(canvases.list[i] as any), workdir: wd }
}
// 工作区下拉同步的目标画布：画布打开时是当前画布；画布关闭（停靠态）时是最近激活的画布，
// 也就是工作区面板当前显示的那张画布
const wdSyncCanvas = computed<any>(() => {
  if (canvas.value) return canvas.value
  const list = canvases.list as any[]
  // 与 MainView 停靠画布同序：会话绑定的画布 → 最近激活的画布
  const convId = (convs.currentData() as any)?.canvas_id ?? null
  if (convId != null) {
    const c = list.find((x: any) => x.id === convId)
    if (c) return c
  }
  const id = layout.wsCanvasId
  return id == null ? null : (list.find((c: any) => c.id === id) || null)
})
/** 工作区面板当前展示的目录（= 面板所绑画布的 workdir，与 WorkspaceOverlay 读的是同一份） */
const panelWorkdir = computed<string | null>(() => {
  const cv = wdSyncCanvas.value
  return cv ? (((cv.workdir || '').trim()) || null) : null
})
/** 下拉框展示值：面板可见时以面板实际目录为准，保证「下拉框显示的」和「打开的工作区」是同一个路径 */
const shownWorkdir = computed<string | null>(() => (
  layout.wsVisible && panelWorkdir.value ? panelWorkdir.value : convWorkdir.value
))
// 选中智能体在画布中（或该会话就绑定这张画布）：切智能体 / 切画布 / 切会话 / 画布工作区变化
// → 会话工作区自动跟随画布值（画布→会话方向；两边相等时不动作，与 CanvasBoard 的会话→画布 watch 不形成回环）
watch([agentInCanvas, () => canvas.value?.id, () => (canvas.value as any)?.workdir, () => convs.current], () => {
  const cv = canvas.value
  const cur = convs.currentData() as any
  if (!cv || !cur) return
  const convBound = cur.canvas_id != null && Number(cur.canvas_id) === Number(cv.id)
  if (!agentInCanvas.value && !convBound) return
  const wd = ((cv.workdir || '')).trim() || null
  if (((cur.workdir || '').trim() || null) !== wd) void convs.update(cur.id, { workdir: wd })
})
// 运行中对话所属的画布 id（用于画布列表显示"运行中"标志）
const runningCanvasId = computed<number | null>(() => {
  if (convs.running) return convs.runCanvasId ?? null
  if (convs.streaming) return convs.currentData()?.canvas_id ?? null
  return null
})
// 展示用：始终按最后一条消息时间降序
const sortedConvs = computed(() => {
  const base = sortConvsByActivity(convs.list)
  return convDesc.value ? base : [...base].reverse()
})
/** 会话序号（按活跃度，最旧 = 1），与当前排序方向无关 */
function convSeqOf(id: number): number {
  return seqMap.value.get(id) ?? 0
}
const seqMap = computed(() => {
  const m = new Map<number, number>()
  const base = sortConvsByActivity(convs.list) // 新在上
  base.forEach((c, i) => m.set(c.id, base.length - i)) // 最旧 = 1
  return m
})
function isConvRunning(id: number): boolean {
  return convs.streamingConvIds.has(id)
}
function isGroupRunning(g: ConvGroup): boolean {
  return g.convs.some(c => isConvRunning(c.id))
}

// ==================== 工作流状态卡片（plan / spec / goal） ====================
// 状态源：后端 GET /api/workflows/status（AppData/workflows/{conv}_{agent}.json）。
// 展示位置：chat-scroll-wrap 内、chat-box 之下 → 悬浮在对话区底部，与 composer 分开；
// 折叠后缩为靠左的小标志。默认自动执行，不显示任何确认按钮；
// 只有 plan 进入 AWAIT_CONFIRM（智能体明确请求确认）时才出现确认区与按钮。
const WF_STAGE_LABELS: Record<string, Record<string, string>> = {
  plan: { PLANNING: '制定计划', AWAIT_CONFIRM: '等待确认', EXECUTING: '执行中', DONE: '已完成' },
  spec: { DRAFTING: '起草规格', LOCKED: '规格已锁定', EXECUTING: '执行中', DONE: '已完成' },
  goal: { SETTING: '设定目标', RUNNING: '迭代推进', DONE: '已达成' },
}
const WF_MODE_META: Record<string, { name: string; letter: string; rgb: string }> = {
  plan: { name: 'Plan 计划', letter: 'P', rgb: '37, 99, 235' },
  spec: { name: 'Spec 规格', letter: 'S', rgb: '124, 58, 237' },
  goal: { name: 'Goal 目标', letter: 'G', rgb: '13, 148, 136' },
}
const wfState = ref<any>(null)
const wfCollapsed = ref(localStorage.getItem('wfDockCollapsed') === '1')
const wfDockEl = ref<HTMLElement | null>(null)
const wfDockH = ref(0)
let wfTimer: number | undefined
let wfRo: ResizeObserver | null = null

const wfMode = computed(() => (wfState.value?.mode || '') as string)
const wfMeta = computed(() => WF_MODE_META[wfMode.value] || { name: '', letter: '', rgb: '37, 99, 235' })
const wfStageText = computed(() => WF_STAGE_LABELS[wfMode.value]?.[wfState.value?.stage] || wfState.value?.stage || '')
const wfIsDone = computed(() => wfState.value?.stage === 'DONE')
/** 只有 plan 的 AWAIT_CONFIRM 是真正的"等人确认"闸门；其余阶段一律自动执行 */
const wfNeedConfirm = computed(() => wfMode.value === 'plan' && wfState.value?.stage === 'AWAIT_CONFIRM')

/** plan：按 done_tasks 标记，执行中把第一个未完成项标为"进行中" */
type WfTaskRow = { text: string; state: string }
const wfPlanTasks = computed<WfTaskRow[]>(() => {
  const s = wfState.value
  if (!s || s.mode !== 'plan') return []
  const done = new Set<string>((s.done_tasks || []).map((x: any) => String(x)))
  let doingTaken = false
  return (s.tasks || []).map((t: any) => {
    const text = String(t)
    if (done.has(text)) return { text, state: 'done' }
    if (!doingTaken && s.stage === 'EXECUTING') { doingTaken = true; return { text, state: 'doing' } }
    return { text, state: 'todo' }
  })
})

/** tasks.md → 任务文本列表（支持 "- [ ] xxx" / "1. xxx" 等常见写法） */
function parseWfTaskLines(md: string): string[] {
  return (md || '').split(/\r?\n/)
    .map(l => l.trim())
    .filter(l => /^([-*+]|\d+[.)])\s+/.test(l))
    .map(l => l.replace(/^([-*+]|\d+[.)])\s+/, '').replace(/^\[[ xX]\]\s*/, '').trim())
    .filter(Boolean)
    .slice(0, 8)
}
const wfSpecTasks = computed<WfTaskRow[]>(() => {
  const s = wfState.value
  if (!s || s.mode !== 'spec') return []
  const ts = (s.task_status || {}) as Record<string, string>
  return parseWfTaskLines(s.tasks_md).map((text: string) => {
    const st = ts[text]
    return { text, state: st === 'done' ? 'done' : st === 'in_progress' ? 'doing' : st === 'blocked' ? 'blocked' : 'todo' }
  })
})
/** 规格正文摘要（去掉 markdown 记号，供卡片一行内展示） */
const wfSpecBrief = computed(() => {
  const md = (wfState.value?.spec_md || '') as string
  return md.replace(/[#*`>_|-]/g, ' ').replace(/\s+/g, ' ').trim()
})
const wfChecklist = computed(() => {
  const s = wfState.value
  if (!s || s.mode !== 'spec') return [] as Array<{ text: string; pass: boolean }>
  const cp = (s.checklist_passed || {}) as Record<string, boolean>
  return (s.checklist || []).map((c: any) => ({ text: String(c), pass: !!cp[String(c)] }))
})
const wfCriteria = computed(() => {
  const s = wfState.value
  if (!s || s.mode !== 'goal') return [] as string[]
  return (s.success_criteria || []).map((c: any) => String(c))
})

/** 进度：plan=任务完成比 / spec=验收通过比 / goal=达成分对比阈值 */
const wfProgress = computed(() => {
  const s = wfState.value
  const empty = { pct: 0, main: '', done: 0, total: 0 }
  if (!s) return empty
  if (s.mode === 'plan') {
    const total = (s.tasks || []).length
    const done = (s.done_tasks || []).length
    return { pct: total ? Math.round(done / total * 100) : 0, main: `${done}/${total} 任务`, done, total }
  }
  if (s.mode === 'spec') {
    const total = (s.checklist || []).length
    const done = Object.values((s.checklist_passed || {}) as Record<string, boolean>).filter(Boolean).length
    return { pct: total ? Math.round(done / total * 100) : 0, main: `${done}/${total} 验收`, done, total }
  }
  const thr = Number(s.threshold ?? 0.8) || 0.8
  const score = Number(s.last_score ?? 0)
  return { pct: Math.min(100, Math.round(score / thr * 100)), main: `${score.toFixed(2)} / ${thr.toFixed(2)}`, done: 0, total: 0 }
})

const wfNowText = computed(() => {
  const s = wfState.value
  if (!s) return ''
  if (wfNeedConfirm.value) return '已暂停，等待你的确认'
  if (s.stage === 'DONE') return s.mode === 'goal' ? '目标已达成，工作流结束' : '全部完成，工作流结束'
  if (s.mode === 'plan') {
    const next = wfPlanTasks.value.find((t: WfTaskRow) => t.state !== 'done')
    return next ? `正在执行：${next.text}` : '全部任务已完成'
  }
  if (s.mode === 'spec') {
    if (s.stage === 'DRAFTING') return '规格起草中，等待锁定后执行'
    const t = wfSpecTasks.value.find((x: WfTaskRow) => x.state !== 'done')
    return t ? `正在执行：${t.text}` : '任务已完成，进入验收'
  }
  if (s.stage === 'SETTING') return '目标设定中'
  return s.last_gaps ? `本轮缺口：${s.last_gaps}` : '迭代推进中'
})

const wfConfirmQ = computed(() => {
  const s = wfState.value
  if (!s) return ''
  const n = (s.tasks || []).length
  return `计划已生成（共 ${n} 项任务），确认后开始执行；需要改动就在输入框补充意见。`
})

const wfMiniTitle = computed(() => {
  const s = wfState.value
  if (!s) return ''
  return `${wfMeta.value.name} · ${wfNeedConfirm.value ? '已暂停，等待确认' : wfStageText.value} · ${wfProgress.value.main}`
})

function toggleWfCollapsed() {
  wfCollapsed.value = !wfCollapsed.value
  localStorage.setItem('wfDockCollapsed', wfCollapsed.value ? '1' : '0')
}

function wfAgentMode(): string {
  const m = (currentAgent.value as any)?.workflow_mode || 'none'
  return WF_MODE_META[m] ? m : 'none'
}

async function refreshWorkflow() {
  const cid = (conv.value as any)?.id
  const aid = currentAgentId.value
  const mode = wfAgentMode()
  if (!cid || !aid || mode === 'none') { wfState.value = null; return }
  try {
    const r = await fetch(`${API_BASE}/api/workflows/status?conversation_id=${cid}&agent_id=${aid}&mode=${mode}`)
    if (!r.ok) return
    const d = await r.json()
    // 切会话/切智能体期间返回的旧结果直接丢弃
    if ((conv.value as any)?.id !== cid || currentAgentId.value !== aid) return
    wfState.value = d && d.active ? d : null
  } catch { /* 后端不可用时不显示卡片 */ }
}
function queueWfRefresh(delay = 700) {
  if (wfTimer) window.clearTimeout(wfTimer)
  wfTimer = window.setTimeout(() => { void refreshWorkflow() }, delay)
}

// 会话/智能体/消息条数变化（工具调用与结果都表现为新消息）→ 拉一次状态
watch(() => [(conv.value as any)?.id, currentAgentId.value, (conv.value as any)?.messages?.length],
  () => queueWfRefresh(), { immediate: true })
// 本轮收尾后再补一次，接住最后一批工具写入
watch(() => convs.streaming, (v: boolean) => { if (!v) queueWfRefresh(400) })
// 卡片出现/折叠改变对话区高度：原本贴底就继续贴底，避免最新消息被挡住
watch([wfState, wfCollapsed], () => {
  if (stickBottom.value) void nextTick(() => scrollToBottom())
})
// 卡片高度 → 让"回到底部"按钮浮到卡片上方
watch(wfDockEl, (el) => {
  wfRo?.disconnect(); wfRo = null
  if (el) {
    wfDockH.value = el.offsetHeight
    wfRo = new ResizeObserver(() => { wfDockH.value = el.offsetHeight })
    wfRo.observe(el)
  } else {
    wfDockH.value = 0
  }
})
onBeforeUnmount(() => { wfRo?.disconnect(); if (wfTimer) window.clearTimeout(wfTimer) })

/** 确认区主按钮：等同用户发一句确认，触发后端 stage_gate 进入 EXECUTING */
async function wfConfirmYes() {
  const aid = currentAgentId.value ?? agents.list[0]?.id
  if (!aid || convs.streaming) return
  stickBottom.value = true
  await convs.send(aid, '确认，按当前方案继续。')
  queueWfRefresh(1200)
}
/** 确认区次按钮：把输入框预填成修改语气并聚焦，由用户自己补完再发 */
function wfConfirmAdjust() {
  if (!input.value.trim()) input.value = '先别开始，计划需要调整：'
  void nextTick(() => {
    const el = taRef.value
    if (!el) return
    el.focus()
    const n = el.value.length
    el.setSelectionRange(n, n)
  })
}

// —— 对话记录分组（按集群=画布 / 按工作区=会话级 workdir）——
interface ConvGroup {
  key: string              // 'c{id}' | 'w{workdir}' | '__none__'
  kind: 'cluster' | 'workspace' | 'unbound'
  title: string            // 组标题：画布名 / 工作区文件夹名 / 未绑定文案
  hint: string             // tooltip（完整 workdir 等）
  canvasId: number | null
  workdir: string | null
  canCreate: boolean       // 已删画布的组不可新建（避免创建指向已删画布的会话）
  convs: any[]
}
const UNBOUND_TITLE = '未绑定集群'
const NOWD_TITLE = '无工作区'
/** 工作区路径 → 文件夹名（分组标题 / 会话条目标注用） */
function wdBasename(p: string): string {
  const s = (p || '').replace(/[\\/]+$/, '')
  const i = Math.max(s.lastIndexOf('\\'), s.lastIndexOf('/'))
  return i >= 0 ? s.slice(i + 1) : s
}
/**
 * 分组视图：groupMode === 'none' 返回 null（走平铺分支）。
 * 组排序：有对话的组按组内最新会话活跃度降序（sortedConvs 首次出现顺序）
 * → 空组排后（cluster 按 canvases.list 顺序、workspace 按名称字母序）
 * → 「未绑定集群」/「无工作区」组固定最后。
 */
const convGroups = computed<ConvGroup[] | null>(() => {
  if (groupMode.value === 'none') return null
  const sorted = sortedConvs.value
  const ordered: ConvGroup[] = []
  const byKey = new Map<string, ConvGroup>()
  const ensure = (g: ConvGroup): ConvGroup => {
    let e = byKey.get(g.key)
    if (!e) { e = g; byKey.set(g.key, e); ordered.push(e) }
    return e
  }
  if (groupMode.value === 'cluster') {
    for (const c of sorted) {
      const cid = (c as any).canvas_id ?? null
      if (cid == null) {
        ensure({ key: '__none__', kind: 'unbound', title: UNBOUND_TITLE, hint: UNBOUND_TITLE, canvasId: null, workdir: null, canCreate: true, convs: [] }).convs.push(c)
        continue
      }
      const cv = canvases.list.find((x: any) => x.id === cid)
      const title = cv?.name || `已删画布 #${cid}`
      ensure({ key: `c${cid}`, kind: 'cluster', title, hint: title, canvasId: cid, workdir: null, canCreate: !!cv, convs: [] }).convs.push(c)
    }
    // 空画布分组（还没有任何对话的集群也显示，供直接新建）
    const clusterGroups = ordered.filter(g => g.kind === 'cluster')
    const emptyGroups: ConvGroup[] = []
    for (const cv of canvases.list as any[]) {
      if (byKey.has(`c${cv.id}`)) continue
      emptyGroups.push({ key: `c${cv.id}`, kind: 'cluster', title: cv.name || `画布 #${cv.id}`, hint: cv.name || '', canvasId: cv.id, workdir: null, canCreate: true, convs: [] })
    }
    const unbound = byKey.get('__none__')
    return [...clusterGroups, ...emptyGroups, ...(unbound ? [unbound] : [])]
  }
  // workspace
  for (const c of sorted) {
    const wd = ((c as any).workdir || '').trim()
    if (!wd) {
      ensure({ key: '__none__', kind: 'unbound', title: NOWD_TITLE, hint: NOWD_TITLE, canvasId: null, workdir: null, canCreate: true, convs: [] }).convs.push(c)
      continue
    }
    ensure({ key: `w${wd}`, kind: 'workspace', title: wdBasename(wd) || wd, hint: wd, canvasId: null, workdir: wd, canCreate: true, convs: [] }).convs.push(c)
  }
  const wsGroups = ordered.filter(g => g.kind === 'workspace')
  const emptyGroups: ConvGroup[] = []
  const seenWd = new Set(wsGroups.map(g => g.workdir))
  for (const cv of canvases.list as any[]) {
    const wd = ((cv as any).workdir || '').trim()
    if (!wd || seenWd.has(wd)) continue
    seenWd.add(wd)
    emptyGroups.push({ key: `w${wd}`, kind: 'workspace', title: wdBasename(wd) || wd, hint: wd, canvasId: null, workdir: wd, canCreate: true, convs: [] })
  }
  emptyGroups.sort((a, b) => (a.title || '').localeCompare(b.title || ''))
  const unbound = byKey.get('__none__')
  return [...wsGroups, ...emptyGroups, ...(unbound ? [unbound] : [])]
})
/** 分组模式下会话条目的归属标注：按集群 → 工作区文件夹名；按工作区 → 画布名 */
function convGroupTag(c: any): string {
  if (groupMode.value === 'cluster') {
    const wd = (c.workdir || '').trim()
    return wd ? (wdBasename(wd) || wd) : NOWD_TITLE
  }
  if (groupMode.value === 'workspace') {
    const cid = c.canvas_id ?? null
    if (cid == null) return UNBOUND_TITLE
    return canvases.list.find((x: any) => x.id === cid)?.name || `已删画布 #${cid}`
  }
  return ''
}
/** 组是否展开：null = 未交互（默认折叠，仅当前打开对话所在组自动展开）；否则按手风琴集合判断 */
function isGroupExpanded(key: string): boolean {
  const cur = expandedGroupKeys.value
  if (cur != null) return cur.has(key)
  // 未交互：默认全折叠，只展开当前打开对话所在的组（跟随当前会话切换）
  const cid = conv.value?.id
  if (cid == null) return false
  const g = (convGroups.value || []).find(x => x.key === key)
  return !!g && g.convs.some(c => c.id === cid)
}
/** 点击组头折叠/展开：折叠 → 其余组不变；展开 → 其他展开组全部折叠（手风琴） */
function toggleGroupExpand(key: string) {
  const cur = expandedGroupKeys.value
  const expandedNow = cur != null ? cur.has(key) : isGroupExpanded(key)
  if (expandedNow) {
    // 折叠该组：其余组展开状态不变（首次交互时其余本就全折叠 → 全部折叠）
    const s = cur ? new Set(cur) : new Set<string>()
    s.delete(key)
    expandedGroupKeys.value = s
  } else {
    // 展开该组：其他展开组全部折叠（手风琴）
    expandedGroupKeys.value = new Set([key])
  }
}

/** 从 a2a 信封的 parts 中拼接出纯文字（text 类型 part 用 \n\n 连接） */
function extractEnvelopeText(envelope: any): string {
  if (!envelope?.parts) return ''
  return envelope.parts
    .filter((p: any) => p.type === 'text' && p.text)
    .map((p: any) => p.text)
    .join('\n\n')
}

// ② 消息范围：对话区是「下拉框选中智能体 A 的专属视角」——
//     · 左 侧：A 自己的 assistant / tool 输出（agent_id === cur）
//     · 右 侧：发给 A 的消息——用户消息（to_agent_id === cur）+ 其他智能体发给 A 的消息
//     · A2A 信封卡片（A→B 的 🤝 组）不再渲染；发给 A 的 a2a 信封以纯文本消息气泡呈现
//     · A2A 协议输入（接力段收到的信封渲染文本）不作为消息渲染
//     · 其它智能体 B 的 assistant/tool 输出：受「显示其他智能体消息」设置控制
//     未选中智能体（cur == null）时展示全量。左右侧由 renderItems 分段决定。
const visibleMsgs = computed(() => {
  const all: any[] = conv.value?.messages || []
  const cur = currentAgentId.value
  const isA2aInput = (m: any): boolean => m.role === 'user' &&
    (m.a2a_input === true || (typeof m.content === 'string' && m.content.startsWith('【A2A 协议消息】')))
  const fromOf = (m: any): number | null => m.from_agent_id ?? m.envelope?.from?.agent_id ?? null
  const toOf = (m: any): number | null => m.envelope?.to?.agent_id ?? null
  // 该智能体的压缩卡片列表（兼容旧版单卡 dict）：历史全部保留可见，每张卡片作为独立
  // 边界标记插在它所覆盖区间的末尾（split = 该次压缩覆盖的共享历史终点下标）之后。
  const state = cur != null ? (conv.value as any)?.agent_compactions?.[String(cur)] : null
  const entries = state
    ? (Array.isArray(state) ? state : [state])
        .filter((e: any) => e?.summary_msg)
        // 按 split 去重：兜底历史数据 / 旧版本回放残留的重复卡片
        .filter((e: any, i: number, arr: any[]) =>
          arr.findIndex((x: any) => Number(x.split) === Number(e.split)) === i)
    : []
  // split 是后端落库 conv.messages 的原始下标；水合后 c.messages 数组下标与原始不一致
  // （tool 消息被提取为 tool_call/tool_result 配对、数组变长），用 _rawIdx（水合时打的
  // 原始落库下标）对齐 split；流式新消息未水合、无 _rawIdx → 回退数组下标（流式时两者一致）
  const rawOf = (m: any, idx: number): number => (m?._rawIdx != null ? m._rawIdx : idx)
  const keep = (m: any): boolean => {
    if (m.compressed_summary) return true
    if (cur == null) return !isA2aInput(m)
    if (m.role === 'user') return !isA2aInput(m) && (m.to_agent_id == null || m.to_agent_id === cur)
    if (m.role === 'a2a') {
      if (fromOf(m) === cur) return true                 // 当前智能体自己发出的
      if (toOf(m) === cur) return showOtherAgents.value  // 其他智能体发给它的（受设置开关控制）
      return false
    }
    return m.agent_id === cur                           // assistant/tool 严格只属于自己，不受 showOtherAgents 影响
  }
  // 过滤时保留原始下标，供压缩摘要定位（split 是共享历史下标）
  const pairs = all.map((m: any, idx: number) => [m, idx] as const).filter(([m]) => keep(m))
  // 为每张压缩卡片计算插入位置（split = 该次压缩覆盖的共享历史终点）；
  // 从后往前插入，避免前面的插入偏移后面的位置。所有消息原样保留可见。
  if (entries.length) {
    const injections = entries.map((e: any) => {
      const splitE = Math.max(0, Math.min(Number(e.split) || 0, all.length))
      let pos = 0
      for (let k = 0; k < pairs.length; k++) {
        if (rawOf(pairs[k][0] as any, pairs[k][1] as number) < splitE) pos = k + 1
      }
      return { sm: e.summary_msg, pos }
    })
    for (let j = injections.length - 1; j >= 0; j--) {
      pairs.splice(injections[j].pos, 0, [injections[j].sm, -1] as const)
    }
  }
  return pairs.map(([m]) => m)
})


/** 渲染项：以"用户消息"为分界线，把每两条用户消息之间的全部智能体输出
 *  （assistant 消息 + a2a 信封组，按原顺序）按「左右侧」再切成连续段：
 *  - { type:'user', msg, idx }                     —— 用户恒在右侧
 *  - { type:'turn', start, end, side, children:[ {kind:'assistant',msg,idx,side} | {kind:'a2a',key,items,latest,side} ] }
 *    side='left'  = 下拉框选中智能体的输出（对话对象）
 *    side='right' = 其它发送方（其它智能体发给它的消息）
 *  同侧连续子块收进同一个自适应"过程框"流式展示（封顶260px，详见过程窗口逻辑）。 */
/** 渲染项稳定 key：用消息身份（而非索引）作 key，避免列表增删/流式更新时
 *  Vue 复用错位 DOM、把已挂载的交互组件（如填空题输入框）销毁重建。 */
function itemKey(it: any): string {
  if (it.type === 'user') return 'u-' + it.idx
  if (it.type === 'ctx-summary') return 'c-' + it.idx
  return 't-' + it.start + '-' + it.end + '-' + (it.side || 'l')
}

const renderItems = computed(() => {
  const msgs = visibleMsgs.value
  const cur = currentAgentId.value
  const sideOf = (m: any): 'left' | 'right' => {
    if (m.role === 'user') return 'right'   // 用户是发送方
    if (cur == null) return 'left'          // 未选中智能体：全部靠左（经典布局）
    if (m.role === 'a2a') return m.envelope?.from?.agent_id === cur ? 'left' : otherAgentsSide.value
    return m.agent_id === cur ? 'left' : 'right'
  }
  const out: any[] = []
  let i = 0
  while (i < msgs.length) {
    const m = msgs[i] as any
    if (m.compressed_summary) { out.push({ type: 'ctx-summary', msg: m, idx: i }); i++; continue }
    if (m.role === 'user') { out.push({ type: 'user', msg: m, idx: i }); i++; continue }
    // 一轮智能体输出：从 user 消息之后开始，直到下一条 user 消息或独立摘要卡片为止
    // （卡片是独立元素，绝不能混入本过程框；遇到即断开当前段，交由外层单独渲染 ctx-summary）
    const start = i
    const children: any[] = []
    while (i < msgs.length && (msgs[i] as any).role !== 'user' && !(msgs[i] as any).compressed_summary) {
      const m2 = msgs[i] as any
      if (m2.role === 'tool_call' || m2.role === 'tool_result' || m2.role === 'tool') { i++; continue }
      if (m2.notice) {
        // 上限/中止提醒：独立可见消息，不进过程框、不作为最终正文气泡
        children.push({ kind: 'notice', msg: m2, idx: i, side: 'left' })
        i++
        continue
      }
      if (m2.role === 'a2a') {
        // 只渲染"发给当前智能体"的信封（from !== cur）；自己发出的不渲染信封卡片。
        // 显示在左/右侧由 sideOf（设置项）决定，与"是否渲染"无关。
        const isOwn = cur != null && m2.envelope?.from?.agent_id === cur
        if (cur == null || isOwn) {
          i++
        } else {
          children.push({ kind: 'a2a-plain', msg: m2, idx: i, side: sideOf(m2) })
          i++
        }
      } else {
        children.push({ kind: 'assistant', msg: m2, idx: i, side: sideOf(m2) })
        i++
      }
    }
    const end = i - 1
    if (!children.length) {
      // 只有工具行（尚无正文）的一轮：占一段，保持原有流式占位行为；
      // 若该段不含任何工具行（纯粹由被过滤的 A2A 信封造成）→ 不占段，避免空气泡
      const hasTool = msgs.slice(start, end + 1).some((mm: any) => mm.role === 'tool_call' || mm.role === 'tool_result')
      if (hasTool) out.push({ type: 'turn', start, end, children, side: 'left' })
      continue
    }
    // 按左右侧切成连续段：同侧相邻子块归入同一段
    let g = 0
    while (g < children.length) {
      const side = children[g].side
      const segStart = g === 0 ? start : children[g].idx
      let ge = g
      while (ge + 1 < children.length && children[ge + 1].side === side && children[ge + 1].kind === children[g].kind) ge++
      const segEnd = ge + 1 < children.length ? children[ge + 1].idx - 1 : end
      out.push({ type: 'turn', start: segStart, end: segEnd, children: children.slice(g, ge + 1), side })
      g = ge + 1
    }
  }
  return out
})

/**
 * 展示层归约：把同一轮、同一智能体、同侧相邻的"纯正文"助手片段合并到一个气泡。
 * 背景：流式期间工具调用会把同一段正文切到多条内存 assistant；被闭合的旧片段
 * 往往只攒到半截（如目录树首行）就单独渲染成残缺泡泡。这里在展示层将相邻纯正文
 * 片段拼回一条。带工具行 / 截图 / 思考的块不参与合并，避免影响既有归属与挂载。
 * 合并块的 idx 取组内末条（lastIdx），保证"末条正文 / 提出气泡"判定落到正确消息。
 */
function compactTurnChildren(children: any[]): any[] {
  const out: any[] = []
  let group: any[] = []
  const flush = () => {
    if (!group.length) return
    if (group.length === 1) { out.push(group[0]); return }
    const first = group[0]
    const idxs = group.map(g => g.idx)
    const content = group
      .map(g => trimMsgContent(g.msg?.content || ''))
      .filter(Boolean)
      .join('\n\n')
    const merged = {
      ...first,
      idxs,
      idx: idxs[idxs.length - 1],
      msg: { ...first.msg, content, streaming: group.some(g => g.msg?.streaming) },
    }
    out.push(merged)
    group = []
  }
  for (const ch of children || []) {
    const pureText = ch.kind === 'assistant'
      && !hasReasoning(ch)
      && !hasTools(ch.idx)
      && !imageRefsOfAssistant(ch.idx).length
    const prev = group[group.length - 1]
    if (pureText && prev && prev.kind === 'assistant'
      && (prev.msg?.agent_id ?? null) === (ch.msg?.agent_id ?? null)
      && prev.side === ch.side) {
      group.push(ch)
    } else {
      flush()
      group = pureText ? [ch] : []
      if (!pureText) out.push(ch)
    }
  }
  flush()
  return out
}

// ③ 连续工具调用分组折叠 + A2A 信封折叠
const expandedA2a = ref(new Set<number>())
const expandedA2aGroup = ref(new Set<string>())  // 连续信封组的「一级展开」状态
const toolBarOpen = ref(new Set<number>())
const toolDetailOpen = ref(new Map<number, string>())

/** 按 assistant 索引 → 其后连续的工具卡片（同 agent_id）。
 *  分几轮调用工具时，轮与轮之间的空占位 assistant 会被跨过，前后工具并成一组
 *  → 只渲染一条工具行（智能体输出正文时界面更整洁） */
const msgToolsMap = computed(() => buildToolGroups(visibleMsgs.value))

const speakingTool = computed(() => convs.speakingToolCall)

/** 本轮（最近一条用户消息之后）的最后一条 assistant 索引；没有则 -1 */
const lastAssistantIdx = computed(() => {
  const msgs = visibleMsgs.value
  let start = 0
  for (let i = msgs.length - 1; i >= 0; i--) {
    if ((msgs[i] as any)?.role === 'user') { start = i + 1; break }
  }
  for (let i = msgs.length - 1; i >= start; i--) {
    if ((msgs[i] as any)?.role === 'assistant') return i
  }
  return -1
})

function toolsOfAssistant(assistantIdx: number): any[] {
  const a = visibleMsgs.value[assistantIdx] as any
  if (!a) return []
  const archived = msgToolsMap.value.get(assistantIdx) || []
  // 虚拟 running pill 只注入「本轮最后一条 assistant」：
  // 否则 TS:（参数流式中、C: 尚未到达）阶段 speakingTool 已设置而消息里还没有任何
  // tool_call，同 agent 的每条历史 assistant 都会被注入同一个 pill → 一次性冒出
  // N 条重复的工具行。
  // 仅 phase==='args' 时注入：C: 到达后阶段切到 exec，真实 tool_call 行已在消息里，
  // 再注入就会把同一件事显示两遍。反过来，不能因为"已有别的工具行"就不注入——
  // 连续/并行调多个工具时，新工具的参数流式（及其文件名）必须立刻可见。
  if (convs.streaming && speakingTool.value && speakingTool.value.phase === 'args'
      && speakingAgentSameAs(assistantIdx) && assistantIdx === lastAssistantIdx.value) {
    const hasVirtual = archived.some((x: any) => x.role === 'tool_call' && x._running)
    if (!hasVirtual) {
      // 虚拟 pill 的 args 实时反映 streamingArgs：流式参数增长时直接显示出来，
      // 不再只显示"参数流式中…"文字提示。streamingArgs 为空时 args={} 走提示兜底。
      const sa = speakingTool.value.streamingArgs || ''
      let vArgs: any = {}
      if (sa) { try { vArgs = JSON.parse(sa) } catch { vArgs = { _raw: sa } } }
      // fileName 由 store 在 TD 阶段解析并记住 → 文件名一出现就挂在工具行上，且不再丢失
      const vPill = {
        role: 'tool_call', name: speakingTool.value.name, tool_call_id: '_virtual_running',
        args: vArgs, fileName: speakingTool.value.fileName || '', _running: 'args',
      }
      // 追加在已有工具之后（同一批调用的时间顺序），折叠摘要取 running 项即最新这次
      return [...archived, vPill]
    }
  }
  return archived
}
function speakingAgentSameAs(assistantIdx: number): boolean {
  const a = visibleMsgs.value[assistantIdx] as any
  if (!a) return false
  return a.agent_id != null && a.agent_id === convs.speakingAgent
}
function isLastAssistant(idx: number): boolean {
  return idx === lastAssistantIdx.value
}
/** 工具行是否"有真实工具调用"（用于决定是否显示工具行） */
function hasTools(idx: number): boolean {
  const tools = toolsOfAssistant(idx)
  return tools.some((t: any) => t.role === 'tool_call')
}
/** 提取 assistant 消息下 tool_result 的所有图片引用（data_url / file 路径），供对话区缩略图渲染。
 *  覆盖：后端 I: 行 image_refs、历史持久化 images 字段、以及兜底 legacy 的 image_data_url 字段。 */
const _IMAGE_EXTS = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp'])
function imageRefsOfAssistant(idx: number): Array<{ type: 'data_url' | 'file'; src: string }> {
  const out: Array<{ type: 'data_url' | 'file'; src: string }> = []
  const seen = new Set<string>()
  const add = (r: { type: 'data_url' | 'file'; src: string }) => {
    if (r.src && !seen.has(r.src)) { seen.add(r.src); out.push(r) }
  }
  const isValidFileImg = (r: any): boolean => {
    // file 路径必须是图片扩展名（防御历史坏数据：.motion3.json / .pdf 等不应触发 <img>）
    if (r?.type !== 'file') return true
    const ext = (String(r.src).split('.').pop() || '').toLowerCase()
    return _IMAGE_EXTS.has('.' + ext)
  }
  const tools = toolsOfAssistant(idx)
  for (const t of tools) {
    if (t.role !== 'tool_result') continue
    // 1) 新通道：后端 I: 行 / 持久化 images 字段 → image_refs
    const refs = t.image_refs || t.images
    if (Array.isArray(refs)) {
      for (const r of refs) {
        if ((r?.type === 'data_url' || r?.type === 'file') && isValidFileImg(r)) add(r)
      }
    }
    // 2) 兜底 legacy：顶层 image_data_url（browser_control share 模式）
    if (typeof t.image_data_url === 'string') {
      add({ type: 'data_url', src: t.image_data_url })
    }
    // 3) 兜底 legacy：result JSON 里的 image_data_url（旧版可能直接塞在 result 里）
    if (typeof t.result?.image_data_url === 'string') {
      add({ type: 'data_url', src: t.result.image_data_url })
    }
  }
  return out
}
/** 把图片引用解析为可用于 <img src=> 的 URL：
 *  data_url → 原样返回；file 路径 → 走后端 /api/fs/image 接口按需加载 */
function resolveImgSrc(ref: { type: 'data_url' | 'file'; src: string }): string {
  if (ref?.type === 'file' && ref.src) {
    return `${API_BASE}/api/fs/image?path=${encodeURIComponent(ref.src)}`
  }
  return ref?.src || ''
}
/** @deprecated 用 imageRefsOfAssistant 替代。保留引用以兼容潜在的旧调用点。 */
const shareScreenshotsOfAssistant = imageRefsOfAssistant
function toolBarIsOpen(idx: number): boolean {
  return toolBarOpen.value.has(idx)
}
function toggleToolBar(idx: number, ev?: Event) {
  const s = new Set(toolBarOpen.value)
  if (s.has(idx)) {
    s.delete(idx)
    clearExpandHold(ev)
  } else {
    s.add(idx)
    // 展开工具行时，自动展开当前正在执行的工具详情（流式参数立即可见）
    const tools = toolsOfAssistant(idx)
    const running = tools.find((t: any) => t.role === 'tool_call' && toolIsRunning(t))
    if (running) {
      const m = new Map(toolDetailOpen.value)
      m.set(idx, running.tool_call_id)
      toolDetailOpen.value = m
    }
    revealAfterExpand(ev)
  }
  toolBarOpen.value = s
}
function toggleToolDetail(assistantIdx: number, tcId: string, ev?: Event) {
  const m = new Map(toolDetailOpen.value)
  if (m.get(assistantIdx) === tcId) {
    m.delete(assistantIdx)
    clearExpandHold(ev)
  } else {
    m.set(assistantIdx, tcId)
    revealAfterExpand(ev)
  }
  toolDetailOpen.value = m
}
function toolDetailIsOpen(assistantIdx: number, tcId: string): boolean {
  return toolDetailOpen.value.get(assistantIdx) === tcId
}

/**
 * 过程框内条目展开后的自动定位：
 * 条目能装进视口 → 保证整块可见（上方被裁顶对齐 / 下方被裁底对齐）；
 * 条目比视口还高 → 标题行贴顶，从开头读。
 * 期间主动脱离流式自动贴底，避免下一帧被 stickProcessBox 又拉回底部。
 */
function revealInProcessFrame(item: HTMLElement | null) {
  if (!item || !item.isConnected) return
  const box = item.closest('.process-body, .sub-proc') as HTMLElement | null
  if (!box) return
  const boxRect = box.getBoundingClientRect()
  const itRect = item.getBoundingClientRect()
  const viewH = box.clientHeight
  if (!viewH) return
  const top = itRect.top - boxRect.top + box.scrollTop
  const height = itRect.height
  const cur = box.scrollTop
  let target = cur
  if (height >= viewH - 8) target = top - 6                     // 超高条目：标题贴顶
  else if (top < cur + 6) target = top - 6                      // 上方被裁：顶对齐
  else if (top + height > cur + viewH - 6) target = top + height - viewH + 6   // 下方被裁：底对齐
  // 展开查看期间持有滚动（暂停流式自动贴底），直到用户自己滚动或收起
  ;(box as any).__expandHold = true
  ;(box as any).__stickBottom = false
  if (Math.abs(target - cur) < 2) return
  ;(box as any).__lastUserScroll = Date.now()
  ;(box as any).__autoScrolling = true
  box.scrollTop = Math.max(0, target)
  requestAnimationFrame(() => { (box as any).__autoScrolling = false })
}

/** 收起展开条目后：解除滚动保持，恢复流式自动贴底 */
function clearExpandHold(ev?: Event) {
  const pill = (ev?.currentTarget as HTMLElement | null) || null
  const box = pill?.closest('.process-body, .sub-proc') as HTMLElement | null
  if (box) (box as any).__expandHold = false
}

/** 展开动作统一入口：等两帧布局完成（第一帧等 DOM 展开、第二帧等字体/markdown 收尾）再定位 */
function revealAfterExpand(ev?: Event) {
  const pill = (ev?.currentTarget as HTMLElement | null) || null
  if (!pill) return
  const item = (pill.closest('.a2a-group-wrap')
    || pill.closest('.think-row, .think-item, .tool-row, .tr-item, .tool-card')) as HTMLElement | null
  if (!item) return
  requestAnimationFrame(() => requestAnimationFrame(() => revealInProcessFrame(item)))
}

// ============ 过程窗口（流式期间展开，高度随内容自适应、封顶 260px，停止后折叠为 "(>过程)"） ============
// 设计：以"用户消息"为分界线，每两条用户消息之间的全部智能体输出（多条 assistant 消息、
// 深度思考 / 流式正文 / 工具行 / 截图 / a2a 信封）按原顺序整合进【同一个】自适应"过程框"
// 流式展示；停止输出时，把本轮最后一条带正文的 assistant "提出来"作为正常气泡渲染，
// 过程框自动折叠为紧贴智能体名称后的 "(>过程)" 文字（无边框、字号字体差异化），点击重新展开。
const processOpen = ref(new Set<number>())   // 键 = turn.start
/** 过程窗口 DOM 引用：用于流式时自动滚到底部（键 = turn.start） */
const processBoxes = new Map<number, HTMLElement>()
/** 把某个过程框贴到内容底部（仅流式中、且用户未主动上滑时）。 */
function stickProcessBox(el: HTMLElement | null | undefined) {
  if (!el || !convs.streaming) return
  // 用户正在阅读刚展开的条目：暂停自动贴底，别把视线拉走
  if ((el as any).__expandHold) return
  const now = Date.now()
  const last = (el as any).__lastUserScroll || 0
  if (now - last > 5000) (el as any).__stickBottom = true
  if ((el as any).__stickBottom === false) return
  ;(el as any).__autoScrolling = true
  el.scrollTop = el.scrollHeight
  requestAnimationFrame(() => { (el as any).__autoScrolling = false })
}
/** 过程框内容监听：思考流 / 正文 / 工具行 / 图片等任何 DOM 变动后重新贴底，
 *  避免"跟随时底部自己开一条空隙"（只靠 scrollKey 单次 rAF 补底不够）。 */
function ensureProcessWatcher(el: HTMLElement) {
  if (!(el as any).__procObserved) {
    ;(el as any).__procObserved = true
    // 一帧内的多次变动合并成一次贴底（避免每次 mutation 都强制回流）
    const mo = new MutationObserver(() => {
      if ((el as any).__procRaf) return
      ;(el as any).__procRaf = requestAnimationFrame(() => {
        ;(el as any).__procRaf = 0
        stickProcessBox(el)
      })
    })
    mo.observe(el, { childList: true, subtree: true, characterData: true })
    ;(el as any).__procMo = mo
  }
  el.querySelectorAll('img').forEach(img => {
    if ((img as any).__procStick) return
    ;(img as any).__procStick = true
    img.addEventListener('load', () => stickProcessBox(el), { once: true })
  })
}
function onProcessBox(turnStart: number, el: HTMLElement | null) {
  const prev = processBoxes.get(turnStart)
  if (prev && prev !== el) (prev as any).__procMo?.disconnect?.()
  if (el) {
    processBoxes.set(turnStart, el)
    // 内联 :ref 在每次重渲染都会重新触发；仅初次挂载时默认跟随底部，
    // 不覆盖用户手动上滑后设置的 __stickBottom=false
    if (typeof (el as any).__stickBottom !== 'boolean') (el as any).__stickBottom = true
    ensureProcessWatcher(el)
  } else processBoxes.delete(turnStart)
}
// 新一轮输出开始：清掉上一轮"展开查看"留下的滚动保持，恢复自动贴底
watch(() => convs.streaming, (streaming) => {
  if (!streaming) return
  processBoxes.forEach((el) => { (el as any).__expandHold = false })
})
/** 用户在该过程框内滑动即脱离自动跟随；记录最近一次滑动时间，5s 无滑动后恢复跟随。
 *  注意：我们自己写的 scrollTop 也会触发 scroll 事件，那种不算"用户滑动"，必须忽略，
 *  否则每次自动滚底都会把自己标记成脱离，导致永远贴不住底部。
 *  判定用"距底部距离"而不是纯时序标记：程序滚底后 dist≈0 一定不算用户滑动；
 *  用户手动滚回底部则自动恢复跟随。 */
function onProcessScroll(turnStart: number, e: Event) {
  const el = e.target as HTMLElement
  if (!el) return
  if ((el as any).__autoScrolling) return
  const dist = el.scrollHeight - el.scrollTop - el.clientHeight
  if (dist <= 4) {   // 仍在底部 → 保持（或恢复）跟随
    ;(el as any).__stickBottom = true
    ;(el as any).__expandHold = false
    return
  }
  ;(el as any).__stickBottom = false
  ;(el as any).__expandHold = false
  ;(el as any).__lastUserScroll = Date.now()
}
/** 子过程框（agent.spawn 工具详情内的嵌套过程框）：复用主过程框的贴底机制
 *  （stickProcessBox + ensureProcessWatcher 按元素操作，天然通用）。
 *  内联 :ref 每次重渲染都会触发：仅初次挂载时置默认跟随，不覆盖用户上滑后的
 *  __stickBottom=false；watcher 已挂过（__procObserved）不重复挂。 */
function onSubProcBox(el: HTMLElement | null) {
  if (!el) return
  if (typeof (el as any).__stickBottom !== 'boolean') (el as any).__stickBottom = true
  ensureProcessWatcher(el)
}
/** 子过程框的滚动判定：与 onProcessScroll 同口径（程序滚底不误判、上滑脱离、
 *  回底恢复），但按元素自身判定（无 turn 键）。 */
function onSubProcScroll(e: Event) {
  const el = e.target as HTMLElement
  if (!el || (el as any).__autoScrolling) return
  const dist = el.scrollHeight - el.scrollTop - el.clientHeight
  if (dist <= 4) {
    ;(el as any).__stickBottom = true
    ;(el as any).__expandHold = false
    return
  }
  ;(el as any).__stickBottom = false
  ;(el as any).__expandHold = false
  ;(el as any).__lastUserScroll = Date.now()
}
/** 所有"段"的边界（renderItems 切出的左右侧连续段）—— 用于按段归属判断 */
const turns = computed(() =>
  renderItems.value.filter((x: any) => x.type === 'turn').map((x: any) => ({ start: x.start, end: x.end }))
)
/** idx 所属的段（完整渲染项，含 side / children） */
function turnOf(idx: number): any | null {
  for (const t of renderItems.value) {
    if (t.type === 'turn' && idx >= t.start && idx <= t.end) return t
  }
  return null
}
/** 本轮（最近一条 user 消息之后）的起始索引 */
function turnStartIdx(): number {
  const msgs = visibleMsgs.value
  for (let i = msgs.length - 1; i >= 0; i--) {
    if ((msgs[i] as any)?.role === 'user') return i + 1
  }
  return 0
}
/** 该段是否仍在流式（用于强制过程框展开，避免工具行/思考中途消失）：
 *  仅「最后一轮」的段才可能活跃；且段内确有流式消息（或尚无任何子块的占位段）。
 *  同轮内其它侧的已完成消息不受影响，可正常提出为最终气泡。 */
function isTurnActive(seg: any): boolean {
  if (!convs.streaming) return false
  if (!seg || seg.type !== 'turn') return false
  if (seg.start < turnStartIdx()) return false   // 不是最后一轮
  if (!seg.children.length) return true          // 尚无正文的占位段（工具/等待期）
  if (seg.children.some((ch: any) => ch.kind === 'assistant' && isStreamingMsg(ch.msg))) return true
  // 工具执行窗口：C: 已闭合正文（streaming=false）、R: 尚未开新流式占位——
  // 段内工具仍在执行时保持活跃，否则过程框会在运行中途闪隐、工具行随之中途消失
  return seg.children.some((ch: any) =>
    ch.kind === 'assistant' && toolsOfAssistant(ch.idx).some((t: any) => t.role === 'tool_call' && toolIsRunning(t))
  )
}
/** 该 assistant 是否被"提出来"作为最终正文气泡：仅在其所属轮彻底停止后、
 *  且是"该轮最后一条带正文的 assistant"时成立。流式未结束一律留在过程框里 */
function isPromotedMessage(idx: number): boolean {
  const msgs = visibleMsgs.value
  const m = msgs[idx] as any
  if (!m || m.role !== 'assistant') return false
  const t = turnOf(idx)
  if (!t) return false
  if (isTurnActive(t)) return false
  if (isStreamingMsg(m)) return false
  if (!trimMsgContent(m.content)) return false
  for (let i = t.end; i >= t.start; i--) {
    const x = msgs[i] as any
    if (x?.role === 'assistant' && trimMsgContent(x.content)) return i === idx
  }
  return false
}
/** 该轮是否含有"过程"内容（任一子块的思考 / 工具 / 截图 / 非末条正文 / a2a 信封组）
 *  注意：a2a-plain 是独立于过程框的最终消息，不算过程内容 */
function turnHasContent(turn: any): boolean {
  if (!turn) return false
  for (const ch of turn.children) {
    if (ch.kind === 'a2a') return true
    if (ch.kind === 'a2a-plain' || ch.kind === 'notice') continue  // a2a-plain 不在过程框内，跳过
    const m = ch.msg as any
    if ((m.reasoning || '').trim()) return true
    if (hasTools(ch.idx)) return true
    if (shareScreenshotsOfAssistant(ch.idx).length) return true
    if (trimMsgContent(m.content) && !isPromotedMessage(ch.idx)) return true
  }
  return false
}
/** 本轮"提出来"的 assistant 索引（停止后最后一条带正文的 assistant）；流式中或无正文返回 -1 */
function turnPromotedIdx(turn: any): number {
  if (!turn || isTurnActive(turn)) return -1
  for (let j = turn.children.length - 1; j >= 0; j--) {
    const ch = turn.children[j]
    if (ch.kind === 'assistant' && !ch.msg.notice && trimMsgContent(ch.msg.content)) return ch.idx
  }
  return -1
}
function turnPromotedMsg(turn: any): any {
  const idx = turnPromotedIdx(turn)
  return idx >= 0 ? visibleMsgs.value[idx] : null
}
/** 本轮最后一条 assistant 子块索引（用于右键菜单定位）；无则 turn.start */
function turnLastAssistantIdx(turn: any): number {
  if (!turn) return 0
  for (let j = turn.children.length - 1; j >= 0; j--) {
    const ch = turn.children[j]
    if (ch.kind === 'assistant') return ch.idx
  }
  return turn.start
}
/** 轮首智能体名：优先取 assistant 子块；只有 a2a-plain 时取信封 from.name（发送方） */
function turnName(turn: any): string {
  const ch = turn?.children?.find((c: any) => c.kind === 'assistant')
  if (ch) return agentNameOf(ch.msg.agent_id) || ''
  const plain = turn?.children?.find((c: any) => c.kind === 'a2a-plain')
  if (plain) return plain.msg?.envelope?.from?.name || ''
  return ''
}
function turnAvatar(turn: any): string {
  return (turnName(turn) || '智能体').slice(0, 1).toUpperCase()
}


function turnAvatarGradient(turn: any): string {
  const mode = settings.data.avatar_mode || 'differentiated'
  if (mode === 'unified') {
    return 'linear-gradient(135deg, var(--accent), var(--accent-2))'
  }
  const ch = turn?.children?.find((c: any) => c.kind === 'assistant')
  const agentId = ch?.msg?.agent_id || turnName(turn) || '智能体'
  return getAvatarGradient(agentId)
}

function userAvatarGradient(): string {
  const mode = settings.data.avatar_mode || 'differentiated'
  if (mode === 'unified') {
    return 'linear-gradient(135deg, var(--accent), var(--accent-2))'
  }
  return 'linear-gradient(135deg, #f97316, #ec4899)'
}
/** 子块智能体名标签：仅当与"上一个 assistant 子块"的 agent 不同时返回名字（标注接力切换） */
function childAgentLabel(child: any, turn: any): string {
  if (child.kind !== 'assistant') return ''
  let prevAgent: any = null
  for (const c of turn.children) {
    if (c === child) {
      if (prevAgent == null) return ''
      const cur = agentNameOf(child.msg.agent_id)
      const pre = agentNameOf(prevAgent)
      return cur && cur !== pre ? cur : ''
    }
    if (c.kind === 'assistant') prevAgent = c.msg.agent_id
  }
  return ''
}
/** 该轮是否完全无内容可渲染（用于 .empty 隐藏整块） */
function turnEmpty(turn: any): boolean {
  if (isTurnActive(turn)) return false
  if (turnPromotedIdx(turn) >= 0) return false
  // 有 a2a-plain 也不算空（它是独立于过程框的最终消息）
  if (turn.children?.some((ch: any) => ch.kind === 'a2a-plain')) return false
  return !turnHasContent(turn)
}
/** 过程框是否处于"展开"状态：本段流式中强制展开；停止后由 processOpen 决定 */
function isProcessOpen(seg: any): boolean {
  if (isTurnActive(seg)) return true
  return processOpen.value.has(seg.start)
}
/** 是否渲染过程框：本段流式中（承载流式光标 / 工具行）或停止后用户主动展开且有过程内容 */
function showProcessWindow(seg: any): boolean {
  if (isTurnActive(seg)) {
    return seg.children.some((ch: any) => ch.kind === 'assistant' && isStreamingMsg(ch.msg)) || turnHasContent(seg)
  }
  return turnHasContent(seg) && processOpen.value.has(seg.start)
}
/** 是否显示 "(>过程)" 折叠钮：仅停止后且有过程内容时（流式中过程框始终展开，无需折叠钮） */
function showProcToggle(seg: any): boolean {
  if (isTurnActive(seg)) return false
  return turnHasContent(seg)
}
function toggleProcess(turnStart: number) {
  const s = new Set(processOpen.value)
  const willOpen = !s.has(turnStart)
  if (willOpen) s.add(turnStart); else s.delete(turnStart)
  processOpen.value = s
  if (willOpen) nextTick(() => requestAnimationFrame(() => revealProcessWindow(turnStart)))
  else {
    // 收起过程框：解除"展开查看"的滚动保持
    const body = processBoxes.get(turnStart)
    if (body) (body as any).__expandHold = false
  }
}
/** 外层过程框展开后：把它滚到对话区里的合适位置（已完整可见则不动，避免无意义跳动） */
function revealProcessWindow(turnStart: number) {
  const body = processBoxes.get(turnStart)
  const win = body?.closest('.process-window') as HTMLElement | null
  const el = msgBox.value
  if (!win || !el) return
  const elRect = el.getBoundingClientRect()
  const wRect = win.getBoundingClientRect()
  const top = wRect.top - elRect.top + el.scrollTop
  const height = wRect.height
  const viewH = el.clientHeight
  const cur = el.scrollTop
  let target = cur
  if (height >= viewH - 8) target = top - 8                                   // 超高：顶对齐
  else if (top < cur + 8) target = top - 8                                    // 上方被裁：顶对齐
  else if (top + height > cur + viewH - 8) target = top + height - viewH + 8   // 下方被裁：底对齐
  if (Math.abs(target - cur) < 2) return
  stickBottom.value = false   // 展开查看期间不跟随底部
  el.scrollTop = Math.max(0, target)
}
// —— 过程框内的"思考过程"：默认单行（流式中循环覆盖、停止后截断首行），点击展开全文 ——
const thinkOpen = ref(new Set<number>())   // 键 = assistant 子块 idx
function thinkIsOpen(idx: number): boolean {
  return thinkOpen.value.has(idx)
}
function toggleThink(idx: number, ev?: Event) {
  const s = new Set(thinkOpen.value)
  const willOpen = !s.has(idx)
  if (willOpen) s.add(idx); else s.delete(idx)
  thinkOpen.value = s
  if (willOpen) revealAfterExpand(ev)
  else clearExpandHold(ev)
}

// —— 连续思考折叠组：与工具行（.tool-row/.tr-*）同一套逻辑 ——
// 连续 = 相邻的带思考子块之间没有夹正文 / 工具行 / 截图 / a2a 信封；
// 中间一旦出现可见过程内容就断组，另起一组。
type ThinkGroupItem = { idx: number; msg: any }
type ThinkGroup = { key: string; headIdx: number; items: ThinkGroupItem[] }

/** 子块是否夹带"可见过程内容"（在过程框内实际渲染的正文 / 工具 / 截图 / a2a）
 *  注意：被"提出"到过程框外的末条正文不算，否则会把它前面的思考错切成两组 */
function chunkHasVisibleContent(ch: any): boolean {
  if (ch.kind === 'a2a') return true
  if (ch.kind !== 'assistant') return false
  const m = ch.msg as any
  if (trimMsgContent(m?.content) && !isPromotedMessage(ch.idx)) return true
  if (hasTools(ch.idx)) return true
  if (imageRefsOfAssistant(ch.idx).length) return true
  return false
}
function hasReasoning(ch: any): boolean {
  return ch.kind === 'assistant' && !!(ch.msg?.reasoning || '').trim()
}

/** 轮次内：assistant 子块 idx → 所属连续思考组 */
const thinkGroups = computed(() => {
  const map = new Map<number, Map<number, ThinkGroup>>()
  for (const it of renderItems.value as any[]) {
    if (it.type !== 'turn') continue
    const byIdx = new Map<number, ThinkGroup>()
    let cur: ThinkGroup | null = null
    for (const ch of (it.children || []) as any[]) {
      if (ch.kind === 'a2a-plain') continue   // 不在过程框内，不参与分组
      if (hasReasoning(ch)) {
        if (cur) cur.items.push({ idx: ch.idx, msg: ch.msg })
        else cur = { key: 'tg-' + ch.idx, headIdx: ch.idx, items: [{ idx: ch.idx, msg: ch.msg }] }
        byIdx.set(ch.idx, cur)
        // 该子块自身夹了正文/工具/截图 → 连续性到此为止
        if (chunkHasVisibleContent(ch)) cur = null
      } else if (cur && chunkHasVisibleContent(ch)) {
        cur = null
      }
    }
    map.set(it.start, byIdx)
  }
  return map
})

function thinkGroupOf(turn: any, idx: number): ThinkGroup | null {
  return thinkGroups.value.get(turn?.start)?.get(idx) ?? null
}
/** 该子块是否为所在思考组的组头（组只在组头位置渲染一次） */
function isThinkHead(turn: any, idx: number): boolean {
  const g = thinkGroupOf(turn, idx)
  return !!g && g.headIdx === idx
}
function thinkGroupStreaming(g: ThinkGroup | null): boolean {
  return !!g && g.items.some((x) => isStreamingMsg(x.msg))
}
function thinkGroupLatest(g: ThinkGroup | null): any {
  return g && g.items.length ? g.items[g.items.length - 1].msg : null
}
/** 组展开状态：key 用组头 idx，流式期间组内新增思考不会改变 key */
const thinkGroupOpen = ref(new Set<string>())
function thinkGroupIsOpen(g: ThinkGroup | null): boolean {
  return !!g && thinkGroupOpen.value.has(g.key)
}
function toggleThinkGroup(g: ThinkGroup | null, ev?: Event) {
  if (!g) return
  const s = new Set(thinkGroupOpen.value)
  const willOpen = !s.has(g.key)
  if (willOpen) s.add(g.key); else s.delete(g.key)
  thinkGroupOpen.value = s
  if (willOpen) revealAfterExpand(ev)
  else clearExpandHold(ev)
}
/** 单段思考的折叠摘要：取首个非空行并截断 */
function thinkBrief(text: any, max = 42): string {
  const raw = stripContinueTag(String(text || ''))
  const line = (raw.split(/\r?\n/).find((l) => l.trim()) || '').trim()
  return line.length > max ? line.slice(0, max) + '…' : line
}
function scrollProcessBoxesToBottom() {
  if (!convs.streaming) return
  for (const [turnStart, el] of processBoxes) {
    const turn = renderItems.value.find((it: any) => it.type === 'turn' && it.start === turnStart)
    if (!turn) continue
    if (!isTurnActive(turn)) continue
    stickProcessBox(el)
  }
}

function toolIsRunning(tc: any): boolean {
  if (tc._running) return true
  if (tc.role !== 'tool_call') return false
  // 在整个 visibleMsgs 里搜索配对 tool_result（避免 bucket 归属错乱问题）
  const hasResult = visibleMsgs.value.some(
    (x: any) => x.role === 'tool_result' && x.tool_call_id === tc.tool_call_id
  )
  return !hasResult
}

// ============ 子智能体过程（agent.spawn 工具详情内的嵌套过程框） ============
// 数据源：tool_call.sub_process 事件数组 —— 运行中由 SUB: 行实时追加；
// 历史会话由 hydrateHistoryMsgs 从 tool 消息 sub_process 字段恢复。
function subProcessOf(tc: any): any[] {
  return Array.isArray(tc?.sub_process) ? tc.sub_process : []
}
function subProcessTitle(tc: any): string {
  const nm = tc?.args && typeof tc.args === 'object' ? String(tc.args.name || '').trim() : ''
  return nm ? `子智能体「${nm}」运行过程` : '子智能体运行过程'
}
/** 子工具是否执行中：最后一条事件是 call（尚未 done）且整体工具仍在运行 */
function subCallRunning(tc: any, evIdx: number): boolean {
  const evs = subProcessOf(tc)
  return toolIsRunning(tc) && evIdx === evs.length - 1 && evs[evIdx]?.t === 'call'
}

const latestToolInfoMap = computed(() => {
  const map = new Map<number, { name: string; running: boolean; total: number; index: number; fileName: string } | null>()
  const msgs = visibleMsgs.value
  for (let i = 0; i < msgs.length; i++) {
    const m = msgs[i] as any
    if (m.role !== 'assistant') continue
    const tools = toolsOfAssistant(i)
    const calls = tools.filter((t: any) => t.role === 'tool_call')
    if (calls.length === 0) continue
    // 正在参数流式（虚拟 pill）的这次最优先——它才是当前动作；其次正在执行的；
    // 都没有则取最后一个（最新完成的）
    const streamingIdx = calls.findIndex((t: any) => t._running)
    const runningIdx = calls.findIndex((t: any) => toolIsRunning(t))
    const pickedIdx = streamingIdx >= 0 ? streamingIdx : (runningIdx >= 0 ? runningIdx : calls.length - 1)
    const picked = calls[pickedIdx]
    const fileName = toolFileNameOf(picked)
    map.set(i, {
      name: toolLabel(picked.name, picked.args || {}),
      running: streamingIdx >= 0 || runningIdx >= 0,
      total: calls.length,
      index: pickedIdx,
      fileName,
    })
  }
  return map
})
function latestToolInfo(idx: number) {
  return latestToolInfoMap.value.get(idx) || null
}

function prettyArgs(args: any): string { try { return JSON.stringify(args, null, 2) } catch { return String(args) } }
function prettyResult(result: any): string {
  // share 截图结果里塞着完整 base64 data URL（用于缩略图渲染 + 落库），
  // 展开详情时把这几个字段替换成占位提示，避免详情面板出现几万字节的 base64 墙。
  let v = result
  if (v && typeof v === 'object' && (v.purpose === 'share' || v.image_data_url)) {
    v = { ...v }
    if (typeof v.image_data_url === 'string') v.image_data_url = '[base64 data URL，已用于缩略图渲染]'
    if (typeof v.data === 'string' && v.data.length > 4000) v.data = `[base64 ${v.data.length} chars，已用于缩略图渲染]`
  }
  try { return JSON.stringify(v, null, 2) } catch { return String(result) }
}
function toggleA2a(idx: number, ev?: Event) {
  const s = new Set(expandedA2a.value)
  const willOpen = !s.has(idx)
  if (willOpen) s.add(idx); else s.delete(idx)
  expandedA2a.value = s
  if (willOpen) revealAfterExpand(ev)
  else clearExpandHold(ev)
}

function toggleA2aGroup(key: string, ev?: Event) {
  const s = new Set(expandedA2aGroup.value)
  const willOpen = !s.has(key)
  if (willOpen) s.add(key); else s.delete(key)
  expandedA2aGroup.value = s
  if (willOpen) revealAfterExpand(ev)
  else clearExpandHold(ev)
}
function isA2aGroupOpen(key: string): boolean {
  return expandedA2aGroup.value.has(key)
}

// ==============================================================
// 右键菜单 + 文件操作历史还原
// ==============================================================

interface FileOp {
  tool_call_id: string
  agent_id: number
  agent_name?: string
  ts: string
  op: string
  path: string
  snapshot_dir: string
  before_exists: boolean
  note?: string
  restored?: string[]
  restored_at?: string
}

const msgCtxMenu = ref<{ x: number; y: number; msgIdx: number; role: string } | null>(null)
const msgMenuEl = ref<HTMLElement | null>(null)

function onMsgContextMenu(e: MouseEvent, idx: number) {
  e.preventDefault()
  closeInputCtx()
  const menuW = 260
  const menuH = 60
  const pad = 8
  const msgs = visibleMsgs.value
  const m = msgs[idx]
  const role = m?.role || ''
  const x = Math.max(pad, Math.min(e.clientX, window.innerWidth - menuW - pad))
  const y = Math.max(pad, Math.min(e.clientY, window.innerHeight - menuH - pad))
  msgCtxMenu.value = { x, y, msgIdx: idx, role }
  // 渲染后再按实际尺寸精确校正，避免估算偏差导致超出屏幕
  nextTick(() => {
    const el = msgMenuEl.value
    const v = msgCtxMenu.value
    if (!el || !v) return
    const r = el.getBoundingClientRect()
    let nx = v.x
    let ny = v.y
    if (r.right > window.innerWidth - pad) nx = Math.max(pad, window.innerWidth - r.width - pad)
    if (r.bottom > window.innerHeight - pad) ny = Math.max(pad, window.innerHeight - r.height - pad)
    if (nx !== v.x || ny !== v.y) msgCtxMenu.value = { ...v, x: nx, y: ny }
  })
}
function closeMsgCtx() { msgCtxMenu.value = null }

// —— 对话输入框右键菜单：粘贴 / 复制 / 清空 ——
// 记录右键时刻的选区（菜单项用 mousedown.prevent，输入框不失焦、选区不丢）
const inputCtxMenu = ref<{ x: number; y: number; selStart: number; selEnd: number; hasSel: boolean; hasText: boolean } | null>(null)
const inputMenuEl = ref<HTMLElement | null>(null)

function onInputContextMenu(e: MouseEvent) {
  e.preventDefault()
  // 同一时刻只留一个菜单
  closeMsgCtx(); closeAvatarCtx(); closeCtx(); closeCvCtx()
  const ta = taRef.value
  const selStart = ta ? ta.selectionStart : input.value.length
  const selEnd = ta ? ta.selectionEnd : input.value.length
  const menuW = 210
  const menuH = 128
  const pad = 8
  const x = Math.max(pad, Math.min(e.clientX, window.innerWidth - menuW - pad))
  const y = Math.max(pad, Math.min(e.clientY, window.innerHeight - menuH - pad))
  inputCtxMenu.value = { x, y, selStart, selEnd, hasSel: selEnd > selStart, hasText: !!input.value }
  // 渲染后按实际尺寸精确校正，避免估算偏差导致超出屏幕
  nextTick(() => {
    const el = inputMenuEl.value
    const v = inputCtxMenu.value
    if (!el || !v) return
    const r = el.getBoundingClientRect()
    let nx = v.x
    let ny = v.y
    if (r.right > window.innerWidth - pad) nx = Math.max(pad, window.innerWidth - r.width - pad)
    if (r.bottom > window.innerHeight - pad) ny = Math.max(pad, window.innerHeight - r.height - pad)
    if (nx !== v.x || ny !== v.y) inputCtxMenu.value = { ...v, x: nx, y: ny }
  })
}
function closeInputCtx() { inputCtxMenu.value = null }

/** 对话区顶部临时提示（复用消息操作状态浮层） */
function flashMsgStatus(text: string, ms = 1600) {
  msgOpStatus.value = text
  setTimeout(() => { if (msgOpStatus.value === text) msgOpStatus.value = '' }, ms)
}

/** 读剪贴板文本：Electron 主进程 clipboard 最可靠；浏览器模式回退 navigator.clipboard */
async function readClipboardText(): Promise<string> {
  const api = (window as any).electronAPI?.clipboard
  if (api?.readText) {
    try { return String((await api.readText()) ?? '') } catch { /* 继续回退 */ }
  }
  try {
    if (navigator.clipboard?.readText) return await navigator.clipboard.readText()
  } catch { /* 无权限 */ }
  return ''
}

/** 写剪贴板文本：优先 Electron clipboard，回退 navigator / execCommand */
async function writeClipboardText(text: string): Promise<boolean> {
  const api = (window as any).electronAPI?.clipboard
  if (api?.writeText) {
    try {
      const ok = await api.writeText(text)
      if (ok !== false) return true
    } catch { /* 继续回退 */ }
  }
  return await copyTextToClipboard(text)
}

/** 恢复输入框焦点并把光标放到指定位置 */
async function focusInputAt(pos: number) {
  await nextTick()
  const ta = taRef.value
  if (!ta) return
  ta.focus()
  const p = Math.max(0, Math.min(pos, input.value.length))
  try { ta.setSelectionRange(p, p) } catch { /* 忽略 */ }
}

/** 粘贴：把剪贴板文本插入右键位置（有选区则替换选区） */
async function pasteFromInputCtx() {
  const m = inputCtxMenu.value
  closeInputCtx()
  if (!m) return
  const text = await readClipboardText()
  if (!text) {
    flashMsgStatus('剪贴板里没有可粘贴的文字')
    await focusInputAt(m.selStart)
    return
  }
  const len = input.value.length
  const start = Math.max(0, Math.min(m.selStart, len))
  const end = Math.max(start, Math.min(m.selEnd, len))
  input.value = input.value.slice(0, start) + text + input.value.slice(end)
  await focusInputAt(start + text.length)
  flashMsgStatus('✅ 已粘贴')
}

/** 复制：有选区复制选区，没有选区复制输入框全部内容 */
async function copyFromInputCtx() {
  const m = inputCtxMenu.value
  closeInputCtx()
  if (!m) return
  const text = m.hasSel ? input.value.slice(m.selStart, m.selEnd) : input.value
  if (!text) {
    flashMsgStatus('输入框为空，没有可复制的文字')
    await focusInputAt(m.selStart)
    return
  }
  const ok = await writeClipboardText(text)
  flashMsgStatus(ok ? `✅ 已复制${m.hasSel ? '选中内容' : '输入框全部内容'}` : '❌ 复制失败')
  await nextTick()
  const ta = taRef.value
  if (ta) {
    ta.focus()
    try { ta.setSelectionRange(m.selStart, m.selEnd) } catch { /* 忽略 */ }
  }
}

/** 清空：清掉输入框文本（附件/智能体选择等保持不变） */
async function clearFromInputCtx() {
  closeInputCtx()
  if (!input.value) {
    flashMsgStatus('输入框已经是空的')
    await focusInputAt(0)
    return
  }
  input.value = ''
  await focusInputAt(0)
  flashMsgStatus('已清空输入框')
}

// —— 用户头像右键菜单：设置/更换头像照片 ——
const avatarCtxMenu = ref<{ x: number; y: number } | null>(null)
const avatarMenuEl = ref<HTMLElement | null>(null)
const userAvatarPhoto = computed(() => (settings.data.user_avatar as string) || '')

function onAvatarContextMenu(e: MouseEvent) {
  e.preventDefault()
  closeInputCtx()
  const menuW = 240
  const menuH = userAvatarPhoto.value ? 88 : 44
  const pad = 8
  const x = Math.max(pad, Math.min(e.clientX, window.innerWidth - menuW - pad))
  const y = Math.max(pad, Math.min(e.clientY, window.innerHeight - menuH - pad))
  avatarCtxMenu.value = { x, y }
  nextTick(() => {
    const el = avatarMenuEl.value
    const v = avatarCtxMenu.value
    if (!el || !v) return
    const r = el.getBoundingClientRect()
    let nx = v.x
    let ny = v.y
    if (r.right > window.innerWidth - pad) nx = Math.max(pad, window.innerWidth - r.width - pad)
    if (r.bottom > window.innerHeight - pad) ny = Math.max(pad, window.innerHeight - r.height - pad)
    if (nx !== v.x || ny !== v.y) avatarCtxMenu.value = { ...v, x: nx, y: ny }
  })
}
function closeAvatarCtx() { avatarCtxMenu.value = null }

const avatarInput = ref<HTMLInputElement | null>(null)

function triggerAvatarPhotoUpload() {
  closeAvatarCtx()
  if (!avatarInput.value) {
    const input = document.createElement('input')
    input.type = 'file'
    input.accept = 'image/*'
    input.style.display = 'none'
    input.addEventListener('change', handleAvatarPhotoUpload)
    document.body.appendChild(input)
    avatarInput.value = input
  }
  avatarInput.value.click()
}

async function handleAvatarPhotoUpload(e: Event) {
  const input = e.target as HTMLInputElement
  const file = input.files?.[0]
  if (avatarInput.value) {
    avatarInput.value.remove()
    avatarInput.value = null
  }
  if (!file) return
  try {
    const dataUrl = await shrinkToDataUrl(file, 256)
    await settings.update({ user_avatar: dataUrl })
  } catch {
    alert('头像照片读取失败，请换一张图片重试')
  }
}

async function resetAvatarPhoto() {
  closeAvatarCtx()
  await settings.update({ user_avatar: '' })
}

/** 图片等比缩小到 max 边长内，转成 JPEG dataURL（避免原图过大撑爆配置存储） */
function shrinkToDataUrl(file: File, max = 256): Promise<string> {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file)
    const img = new Image()
    img.onload = () => {
      URL.revokeObjectURL(url)
      try {
        const iw = img.width || 1
        const ih = img.height || 1
        const scale = Math.min(1, max / Math.max(iw, ih))
        const w = Math.max(1, Math.round(iw * scale))
        const h = Math.max(1, Math.round(ih * scale))
        const c = document.createElement('canvas')
        c.width = w
        c.height = h
        const ctx = c.getContext('2d')
        if (!ctx) return reject(new Error('canvas unsupported'))
        ctx.drawImage(img, 0, 0, w, h)
        resolve(c.toDataURL('image/jpeg', 0.85))
      } catch (err) { reject(err) }
    }
    img.onerror = () => { URL.revokeObjectURL(url); reject(new Error('invalid image')) }
    img.src = url
  })
}

// —— 删除单条消息：截断到这条之前 ——
const msgOpStatus = ref('')
// —— 复制文本到剪贴板：优先 Clipboard API，失败时回退 textarea+execCommand ——
// Electron 中 navigator.clipboard.writeText 常因失焦/权限受限而 reject，
// 此时必须回退到 execCommand 才能真正写入剪贴板，而不是直接报失败。
async function copyTextToClipboard(text: string): Promise<boolean> {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      // 落入下方 fallback
    }
  }
  try {
    const ta = document.createElement('textarea')
    ta.value = text
    ta.style.position = 'fixed'
    ta.style.top = '0'
    ta.style.left = '0'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.focus()
    ta.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(ta)
    return ok
  } catch {
    return false
  }
}

// —— 复制消息文本到剪贴板（用户/智能体消息通用） ——
async function copyMessageFromCtx() {
  const menu = msgCtxMenu.value
  closeMsgCtx()
  if (!menu) return
  const m = visibleMsgs.value[menu.msgIdx]
  const text = (m?.content || '').replace(/\s+$/, '')
  if (!text) {
    msgOpStatus.value = '（该消息无文本可复制）'
    setTimeout(() => { msgOpStatus.value = '' }, 2000)
    return
  }
  const ok = await copyTextToClipboard(text)
  msgOpStatus.value = ok ? '✅ 已复制到剪贴板' : '❌ 复制失败'
  setTimeout(() => { msgOpStatus.value = '' }, 2000)
}
async function deleteMessageFromCtx() {
  const menu = msgCtxMenu.value
  closeMsgCtx()
  if (!menu) return
  const c = conv.value
  if (!c) return
  const m = visibleMsgs.value[menu.msgIdx]
  if (!m) return
  const preview = (m.content || '').replace(/\s+/g, ' ').trim().slice(0, 30)
  if (!confirm(`删除这条消息？\n\n「${preview || '(空)'}」\n\n仅删除该条消息本身，其余对话保留。`)) return
  msgOpStatus.value = '正在删除…'
  const r = await convs.deleteMessage(m)
  if (r.ok) {
    msgOpStatus.value = r.removed && r.removed > 1
      ? `✅ 已删除（含 ${r.removed} 条工具结果，智能体不再记得此轮）`
      : '✅ 已删除'
  } else {
    msgOpStatus.value = '❌ 删除失败: ' + (r.msg || '未知错误')
  }
  setTimeout(() => { msgOpStatus.value = '' }, 3000)
}

// —— 撤销：删除该用户消息及之后的所有对话，并还原之后的所有文件操作 ——
async function undoFromCtx() {
  const menu = msgCtxMenu.value
  closeMsgCtx()
  if (!menu) return
  const c = conv.value
  if (!c) return
  const m = visibleMsgs.value[menu.msgIdx]
  if (!m) return
  const preview = (m.content || '').replace(/\s+/g, ' ').trim().slice(0, 30)
  if (!confirm(`撤销这条用户消息？\n\n「${preview || '(空)'}」\n\n该消息及其后的所有对话都会被删除，之后智能体修改的文件会被还原。`)) return
  msgOpStatus.value = '正在撤销…'
  const r = await convs.undoFromUserMessage(m)
  if (r.ok) {
    msgOpStatus.value = `✅ 已撤销${r.restoredOps ? `（还原 ${r.restoredOps} 项文件操作）` : ''}`
  } else {
    msgOpStatus.value = '❌ 撤销失败: ' + (r.msg || '未知错误')
  }
  setTimeout(() => { msgOpStatus.value = '' }, 4000)
}

// —— 编辑用户消息（仅最新一条）：撤销本轮对话并重新发送修改内容 ——
const editDlg = ref<{ open: boolean; content: string; agentId: number | null; msg: any; msgIdx: number }>(
  { open: false, content: '', agentId: null, msg: null, msgIdx: -1 }
)

/** 该用户消息是否是最新一条用户消息（其后不再有 user 消息） */
function isLastUserMsg(idx: number): boolean {
  const msgs = visibleMsgs.value
  if (!msgs[idx] || msgs[idx].role !== 'user') return false
  for (let i = idx + 1; i < msgs.length; i++) {
    if (msgs[i].role === 'user') return false
  }
  return true
}

/** 该用户消息之后第一个 assistant 的 agent_id（作为重新发送的目标智能体） */
function agentIdAfterUserMsg(rawIdx: number): number | null {
  const msgs = conv.value?.messages || []
  for (let i = rawIdx + 1; i < msgs.length; i++) {
    const x = msgs[i]
    if (x.role === 'assistant' && x.agent_id != null) return x.agent_id
  }
  return null
}

function editMessageFromCtx() {
  const menu = msgCtxMenu.value
  if (!menu) return
  const c = conv.value
  const m = visibleMsgs.value[menu.msgIdx]
  if (!c || !m || m.role !== 'user') return
  let rawIdx = (c.messages || []).indexOf(m)
  if (rawIdx < 0) rawIdx = menu.msgIdx
  const agentId = agentIdAfterUserMsg(rawIdx) ?? currentAgentId.value ?? agents.list[0]?.id ?? null
  closeMsgCtx()
  editDlg.value = { open: true, content: m.content || '', agentId, msg: m, msgIdx: menu.msgIdx }
}

async function confirmEditMessage() {
  const dlg = editDlg.value
  const text = (dlg.content || '').trim()
  if (!text) {
    msgOpStatus.value = '❌ 内容不能为空'
    setTimeout(() => { msgOpStatus.value = '' }, 2000)
    return
  }
  if (dlg.agentId == null) {
    editDlg.value = { ...dlg, open: false }
    msgOpStatus.value = '❌ 找不到目标智能体'
    setTimeout(() => { msgOpStatus.value = '' }, 2000)
    return
  }
  editDlg.value = { ...dlg, open: false }
  msgOpStatus.value = '正在撤销并重新发送…'
  const r = await convs.undoFromUserMessage(dlg.msg)
  if (!r.ok) {
    msgOpStatus.value = '❌ 撤销失败: ' + (r.msg || '未知错误')
    setTimeout(() => { msgOpStatus.value = '' }, 3000)
    return
  }
  // 撤销成功后立刻清除状态提示——send() 内部会立即把新用户消息和 assistant 占位
  // 推入消息列表，界面上马上能看到智能体开始回复，不再需要这条等待提示
  msgOpStatus.value = ''
  stickBottom.value = true
  try {
    await convs.send(dlg.agentId, text)
  } catch (e: any) {
    msgOpStatus.value = '❌ 发送失败: ' + (e?.message || String(e))
    setTimeout(() => { msgOpStatus.value = '' }, 3000)
  }
  setTimeout(() => { stickBottom.value = true; scrollToBottom() }, 50)
}

const fileOpsDlg = ref<{ open: boolean; loading: boolean; ops: FileOp[]; sinceTs: string; msgContent: string }>(
  { open: false, loading: false, ops: [], sinceTs: '', msgContent: '' }
)
const checkedOps = ref<Set<number>>(new Set())
const restoreResult = ref<string>('')

async function openFileOpsFromMsg() {
  const menu = msgCtxMenu.value
  closeMsgCtx()
  if (!menu) return
  const c = conv.value
  if (!c) return
  const msgs = visibleMsgs.value
  const m = msgs[menu.msgIdx]
  if (!m || m.role !== 'user') return

  fileOpsDlg.value = {
    open: true,
    loading: true,
    ops: [],
    sinceTs: m.ts || '',
    msgContent: (m.content || '').slice(0, 80) + ((m.content || '').length > 80 ? '…' : ''),
  }
  checkedOps.value = new Set()
  restoreResult.value = ''

  try {
    const r = await api.convs.fileOps(c.id, m.ts)
    const allOps = (await api.convs.fileOps(c.id, undefined)).ops as FileOp[]
    const fullIdxMap = new Map<string, number>()
    allOps.forEach((o, fi) => fullIdxMap.set(o.tool_call_id + '|' + o.path, fi))
    fileOpsDlg.value.ops = (r.ops || []).map((o: FileOp) => ({
      ...o,
      _fullIdx: fullIdxMap.get(o.tool_call_id + '|' + o.path) ?? -1,
    })) as any
  } catch (e: any) {
    restoreResult.value = '加载失败: ' + (e?.message || String(e))
  } finally {
    fileOpsDlg.value.loading = false
  }
}

function toggleCheckOp(i: number) {
  const idx = (fileOpsDlg.value.ops[i] as any)?._fullIdx
  if (idx < 0) return
  const s = new Set(checkedOps.value)
  if (s.has(idx)) s.delete(idx); else s.add(idx)
  checkedOps.value = s
}
function toggleCheckAll() {
  const allIdx = fileOpsDlg.value.ops
    .map((_, i) => (fileOpsDlg.value.ops[i] as any)._fullIdx)
    .filter((x: number) => x >= 0)
  if (checkedOps.value.size === allIdx.length) {
    checkedOps.value = new Set()
  } else {
    checkedOps.value = new Set(allIdx)
  }
}

async function restoreSelected() {
  const c = conv.value
  if (!c) return
  const idxList = [...checkedOps.value]
  if (!idxList.length) { restoreResult.value = '请先勾选要还原的操作'; return }
  try {
    const r = await api.convs.restoreFileOps(c.id, idxList)
    restoreResult.value = `✅ 已还原 ${r.count} 条`
    const mts = fileOpsDlg.value.sinceTs
    const r2 = await api.convs.fileOps(c.id, mts)
    const allOps = (await api.convs.fileOps(c.id, undefined)).ops as FileOp[]
    const fullIdxMap = new Map<string, number>()
    allOps.forEach((o, i) => fullIdxMap.set(o.tool_call_id + '|' + o.path, i))
    fileOpsDlg.value.ops = (r2.ops || []).map((o: FileOp) => ({
      ...o,
      _fullIdx: fullIdxMap.get(o.tool_call_id + '|' + o.path) ?? -1,
    })) as any
    checkedOps.value = new Set()
  } catch (e: any) {
    restoreResult.value = '还原失败: ' + (e?.message || String(e))
  }
}

async function restoreOneOp(i: number) {
  const c = conv.value
  if (!c) return
  const op = fileOpsDlg.value.ops[i] as any
  if (!op || op._fullIdx < 0) return
  try {
    const r = await api.convs.restoreOneFileOp(c.id, op._fullIdx)
    restoreResult.value = r?.ok ? `✅ 已还原：${op.path}` : `❌ ${r?.error || '失败'}`
    const mts = fileOpsDlg.value.sinceTs
    const r2 = await api.convs.fileOps(c.id, mts)
    const allOps = (await api.convs.fileOps(c.id, undefined)).ops as FileOp[]
    const fullIdxMap = new Map<string, number>()
    allOps.forEach((o, i) => fullIdxMap.set(o.tool_call_id + '|' + o.path, i))
    fileOpsDlg.value.ops = (r2.ops || []).map((o: FileOp) => ({
      ...o,
      _fullIdx: fullIdxMap.get(o.tool_call_id + '|' + o.path) ?? -1,
    })) as any
  } catch (e: any) {
    restoreResult.value = '还原失败: ' + (e?.message || String(e))
  }
}

function friendlyOp(op: string): string {
  const map: Record<string, string> = {
    'file.write': '✍️ 写文件',
    'file.delete': '🗑 删文件',
    'file.replace': '🔧 替换文本',
    'file.patch': '🩹 补丁编辑',
  }
  return map[op] ?? op
}

// ③ 流式自动滚动：streaming + 最后消息内容长度 + 消息数 + 工具参数流式长度
//   用户停留在底部附近时自动贴底；用户上滑即脱离，不再抢滚动焦点（避免"锁底"）
const BOTTOM_THRESHOLD = 48
const stickBottom = ref(true)
/** 对话区滚动时：距底部超过此阈值才显示"回到底部"按钮（px） */
const SCROLL_BTN_THRESHOLD = 200
const showScrollTopBtn = ref(false)

function isNearBottom(el: HTMLElement): boolean {
  return el.scrollHeight - el.scrollTop - el.clientHeight <= BOTTOM_THRESHOLD
}
function onMessagesScroll() {
  const el = msgBox.value
  if (!el) return
  stickBottom.value = isNearBottom(el)
  // 距底部超过阈值才显示回到底部按钮；滚回底部即隐藏
  showScrollTopBtn.value = !stickBottom.value
    && (el.scrollHeight - el.scrollTop - el.clientHeight > SCROLL_BTN_THRESHOLD)
  layout.chatMsgScrollTop = el.scrollTop
  console.log('[DBG scroll] saved chatMsgScrollTop=', el.scrollTop)
}
function onConvListScroll() {
  const el = convListEl.value
  if (el) layout.convListScrollTop = el.scrollTop
}
function scrollToBottom() {
  const el = msgBox.value
  if (el) el.scrollTop = el.scrollHeight
}
/** 打开会话时把最后一条有内容的消息容器顶部对齐视口顶部 —— 保证消息泡泡开头完全可见 */
function scrollToLastBubbleTop() {
  const el = msgBox.value
  if (!el) return
  // 收集所有消息容器（用户 / 助手轮次），跳过空的 assistant turn
  const allMsgs = el.querySelectorAll<HTMLElement>('.msg.user, .msg.assistant.turn')
  let target: HTMLElement | null = null
  for (let i = allMsgs.length - 1; i >= 0; i--) {
    const m = allMsgs[i]
    if (m.classList.contains('assistant') && m.classList.contains('empty')) continue
    // 完全没有文本内容也跳过（比如只有工具调用、正文还没出来）
    if (!m.textContent?.trim()) continue
    target = m
    break
  }
  if (!target) return
  const delta = target.getBoundingClientRect().top - el.getBoundingClientRect().top
  el.scrollTop = Math.max(0, el.scrollTop + delta - 8)
}
function followBottom() {
  if (stickBottom.value) scrollToBottom()
}

// ④ 本轮输出完毕：把"提出来"的最终正文气泡滚到可视区顶部第一行，便于用户从头阅读
function scrollToTurnBubbleTop() {
  const el = msgBox.value
  if (!el) return
  const turns = el.querySelectorAll<HTMLElement>('.msg.assistant.turn')
  const target = turns[turns.length - 1]?.querySelector<HTMLElement>('.promoted-bubble')
  if (!target) return
  const delta = target.getBoundingClientRect().top - el.getBoundingClientRect().top
  el.scrollTop = Math.max(0, el.scrollTop + delta - 8)
}

// 工具参数流式输出：贴近底部自动跟随，用户上滑即脱离
function onStreamingArgsScroll(e: Event) {
  const el = e.target as HTMLElement
  if (!el || !el.classList.contains('tr-streaming-args')) return
  ;(el as any).__stickBottom = isNearBottom(el)
}
function scrollStreamingArgsToBottom() {
  const root = msgBox.value
  if (!root) return
  root.querySelectorAll<HTMLElement>('.tr-streaming-args').forEach(el => {
    if ((el as any).__stickBottom === false) return
    el.scrollTop = el.scrollHeight
  })
}

const scrollKey = computed(() => {
  const msgs = conv.value?.messages || []
  const last = msgs[msgs.length - 1]
  return `${convs.streaming ? 1 : 0}:${msgs.length}:${(last?.content || '').length}:${speakingTool.value?.streamingArgs?.length || 0}`
})
watch(scrollKey, async () => {
  await nextTick()
  followBottom()
  requestAnimationFrame(scrollStreamingArgsToBottom)
  requestAnimationFrame(scrollProcessBoxesToBottom)
})

// 流式结束（本轮收尾）时：自动折叠本轮的过程框 → 让 "(>过程)" 折叠态生效。
// 只收敛「本轮」（turnStartIdx），不影响用户此前手动展开的历史轮次过程框。
// 折叠后把最终正文气泡滚到第一行；用户上滑过则不打扰。
let _wasStreamingForProc = false
watch(() => convs.streaming, async (v) => {
  if (!v) scheduleCtxRefresh()  // 流式结束（含触发过压缩的轮次）→ 刷新上下文指示
  if (_wasStreamingForProc && !v) {
    const s = new Set(processOpen.value)
    // 收敛「本轮」的全部左右侧段（side 切分后一轮可能拆成多段）
    const tsi = turnStartIdx()
    for (const it of renderItems.value) {
      if (it.type === 'turn' && it.start >= tsi) s.delete(it.start)
    }
    processOpen.value = s
    const stick = stickBottom.value
    await nextTick()
    await new Promise((r) => requestAnimationFrame(() => r(null)))
    if (stick) {
      scrollToTurnBubbleTop()
      stickBottom.value = false
    }
  }
  _wasStreamingForProc = v
})

// 切换对话记录时：滚到最后一条消息泡泡顶部（保证开头可见），并默认选中运行中的智能体（优先）或最新一条回复的智能体
watch(() => convs.current, async (id) => {
  if (id == null) return
  scheduleCtxRefresh()
  stickBottom.value = true
  await nextTick()
  scrollToLastBubbleTop()
  const data = convs.currentData()
  const msgs = data?.messages || []
  // 正在输出流式消息的智能体优先（串行接力下 B 的输出挂在 A 的运行流里，
  // _runAgents 只登记链首 A——按它回填会错选等待中的 A 而非输出中的 B）
  const streamingAgent = [...msgs].reverse().find(
    (m: any) => m?.role === 'assistant' && m.streaming === true && m.agent_id != null
  )?.agent_id ?? null
  const lastAssistant = [...msgs].reverse().find(
    (m: any) => m.role === 'assistant' && m.agent_id != null
  )
  // 兜底：精简列表（无 messages）时 selectConv 的 _ensureFullMessages 尚未返回，
  // lastAssistant 拿不到 → 用列表元数据 last_agent_id（后端 _slim_payload 取自
  // 最后一条可预览消息的 agent_id，与 lastAssistant 同源）先行选中，
  // 避免首次打开历史会话时下拉框漏选
  const pick = streamingAgent ?? lastAssistant?.agent_id ?? (data as any)?.last_agent_id ?? null
  if (pick != null) {
    currentAgentId.value = pick
    convs.selectedAgentId = pick
  }
  // 检测后端运行态（他端发起 / 重开窗口后本地未知）：接管恢复 + 选中运行中的智能体。
  // 期间用户显式切换过智能体（下拉框 / 节点💬）或本地已见流式输出（串行接力中的
  // 接收方）则不覆盖其选择——后端 running 只登记链首，接力中会错选等待中的发送方。
  const prev = pick ?? currentAgentId.value
  const running = await convs.refreshConv(id)
  if (running.length && !streamingAgent && currentAgentId.value === prev && (prev == null || !running.includes(prev))) {
    currentAgentId.value = running[0]
    convs.selectedAgentId = running[0]
  }
  // refreshConv 拉完完整消息后 DOM 会重渲染，再滚一次确保定位到最后一条
  await nextTick()
  scrollToLastBubbleTop()
})

// ① 节点💬直接对话：回填选中智能体并聚焦输入框
watch(() => convs.selectedAgentId, (id) => {
  if (id != null) currentAgentId.value = id
})

// 空会话（无消息可回填）的兜底选中：设置里的默认智能体优先（与 newConv 兜底同一语义，
// 小窗临时对话/主窗恢复空会话都同步设置选定项），未设置或已删除才退回列表第一个。
// 本组件与 Home 同帧挂载（无 v-if 守卫），onMounted 时 Home 的并行 fetch（agents/settings）
// 尚未返回，同步兜底会在空列表上被跳过 → 改为监听两者就绪后再兜底，执行一次即止：
// 已有选中（如历史会话回填了 last_agent_id）则不覆盖直接停用；小窗（等 ready 才挂载）由
// immediate 同步生效，行为与原 onMounted 版本一致
const stopDefaultAgentFallback = watch(
  () => [agents.list.length, settings.loaded] as const,
  ([n, loaded]) => {
    if (!loaded || !n) return
    if (currentAgentId.value) { stopDefaultAgentFallback(); return }
    const d = Number(settings.data?.default_agent_id)
    currentAgentId.value = (Number.isFinite(d) && d > 0 && agents.list.some((a: any) => a.id === d))
      ? d
      : agents.list[0].id
    stopDefaultAgentFallback()
  },
  { immediate: true }
)

// —— 上下文长度指示（发送按钮上方）：估算 token + 压缩线进度配色 ——
// 数据来自 GET /conversations/{cid}/context（后端按当前智能体视角组装估算）；
// 消息数 / 智能体 / 会话 / 流式结束都会触发节流刷新
const ctxInfo = ref<any>(null)
let _ctxTimer: ReturnType<typeof setTimeout> | null = null
let _ctxReqSeq = 0  // 请求序号：切换会话/智能体后丢弃过期响应，避免旧视角的 token 值覆盖指示器
function scheduleCtxRefresh() {
  if (_ctxTimer) clearTimeout(_ctxTimer)
  _ctxTimer = setTimeout(() => { void refreshCtx() }, 300)
}
async function refreshCtx() {
  const cid = convs.current
  const aid = currentAgentId.value
  if (cid == null || aid == null) { ctxInfo.value = null; return }
  const seq = ++_ctxReqSeq
  try {
    const res = await api.convs.context(cid, aid)
    // 响应返回前若已切走会话/智能体（或又发起了更新的请求），本次结果作废，不覆盖当前指示器
    if (seq !== _ctxReqSeq || convs.current !== cid || currentAgentId.value !== aid) return
    ctxInfo.value = res
  } catch {
    if (seq === _ctxReqSeq && convs.current === cid && currentAgentId.value === aid) ctxInfo.value = null
  }
}
/** token 数格式化：不足 1k 显示原值；超出用 k/m/b 单位保留两位小数 */
function fmtCtxTokens(n: number): string {
  if (!Number.isFinite(n)) return ''
  if (n < 1000) return String(Math.round(n))
  const units: [string, number][] = [['b', 1e9], ['m', 1e6], ['k', 1e3]]
  for (const [u, v] of units) if (n >= v) return (n / v).toFixed(2) + u
  return String(Math.round(n))
}
const ctxBadgeText = computed(() => (ctxInfo.value?.tokens != null ? fmtCtxTokens(ctxInfo.value.tokens) : ''))
/** 边框颜色分档：进度（当前 token ÷ 压缩线）绿 → 黄 → 橙 → 红 */
const ctxLevel = computed(() => {
  const i = ctxInfo.value
  if (!i || !i.enabled || !i.limit) return 'off'
  const p = i.progress ?? 0
  if (p >= 0.9) return 'crit'
  if (p >= 0.75) return 'warn2'
  if (p >= 0.5) return 'warn'
  return 'ok'
})
const ctxTitle = computed(() => {
  const i = ctxInfo.value
  if (!i) return ''
  if (!i.enabled) return `上下文估算 ${fmtCtxTokens(i.tokens)} token（历史压缩已停用）`
  const winPct = i.window ? Math.round((i.tokens / i.window) * 100) : 0
  const base = `上下文估算 ${fmtCtxTokens(i.tokens)} token / 上下文窗口 ${fmtCtxTokens(i.window)}（边框进度 ${winPct}%）· 压缩线 ${fmtCtxTokens(i.limit)}（窗口 × ${Math.round((i.threshold ?? 0) * 100)}%，已达 ${Math.round((i.progress ?? 0) * 100)}%）`
  // 该智能体自身的压缩状态（智能体级压缩：摘要只对本智能体生效）
  const compacted = i.compacted ? ` · 已压缩 ${i.compacted.count} 条早期消息` : ''
  return base + ' · 点击立即压缩' + compacted
})

// —— 指示器可点击：随时手动触发压缩（不论是否达到压缩线），弹窗确认（发送消息时后端也会自动压缩） ——
const ctxOverLine = computed(() => {
  const i = ctxInfo.value
  return !!(i?.enabled && i.limit && (i.progress ?? 0) >= 1)
})
const ctxCompressing = ref(false)
async function onCtxBadgeClick() {
  const i = ctxInfo.value
  if (!i || !i.enabled || ctxCompressing.value) return
  const cid = convs.current
  const aid = currentAgentId.value
  if (cid == null || aid == null) return
  const tip = ctxOverLine.value
    ? '当前上下文已达到压缩线，立即压缩历史消息？\n\n早期消息会被摘要替代，之后对话保留。'
    : '当前上下文尚未达到压缩线，仍要立即压缩历史消息？\n\n早期消息会被摘要替代，之后对话保留。'
  if (!confirm(tip)) return
  ctxCompressing.value = true
  try {
    const res = await api.convs.compress(cid, aid)
    if (res && res.compressed === false) {
      // force 下仍返回 false：没有可压缩区间（历史太短）或摘要生成失败
      alert('没有可压缩的历史区间（历史太短或摘要生成失败），本次未压缩。')
    } else {
      // 压缩成功。会话仍在流式时 refreshConv 会提前返回（conversation.ts 内
      // streamingConvIds.has(cid) → 直接返回，不拉取后端最新 conv），
      // 导致本地 conv.agent_compactions 保持旧值 → 压缩遮挡摘要卡片不显示。
      // 压缩后端一定会把 agent_compactions 落库 → 直接 GET 最新 conv 轻量合并该字段，
      // 触发 visibleMsgs 重新注入摘要卡片（不整包替换，避免打断流式渲染）。
      try {
        const fresh = await api.convs.get(cid)
        if (fresh?.agent_compactions && convs.current === cid) {
          const c = convs.currentData() as any
          if (c) c.agent_compactions = fresh.agent_compactions
        }
      } catch { /* 后端短暂不可达 → 等流式结束后 refreshConv 载入 */ }
    }
    await convs.refreshConv(cid)
    await refreshCtx()
  } catch { /* 压缩失败保持原历史，静默恢复指示器 */ }
  finally { ctxCompressing.value = false }
}

// —— ctx-badge 进度条边框：动态尺寸 + 上边中心起点顺时针 ——
const badgeRef = ref<HTMLElement | null>(null)
const badgeW = ref(44)
const badgeH = ref(18)
let badgeRo: ResizeObserver | null = null
watch(badgeRef, (el) => {
  if (!el) { badgeRo?.disconnect(); badgeRo = null; return }
  const measure = () => {
    badgeW.value = el.offsetWidth || 44
    badgeH.value = el.offsetHeight || 18
  }
  measure()
  badgeRo = new ResizeObserver(measure)
  badgeRo.observe(el)
})
onBeforeUnmount(() => badgeRo?.disconnect())

/** 把 5 段进度像素值转为 4 条边的 CSS 渐变样式 */
function buildEdgeStyles(p: { topRight: number; right: number; bottom: number; left: number; topLeft: number }) {
  const W = badgeW.value, H = badgeH.value, halfW = W / 2
  const TRACK = 'var(--edge-track)'   // 未填充段的轨道色（随主题）
  const EMPTY = { background: TRACK }
  const topStyle = {
    background: `linear-gradient(to right, var(--edge-color) ${p.topLeft}px, ${TRACK} ${p.topLeft}px) 0 0 / ${halfW}px 100% no-repeat,` +
                `linear-gradient(to right, var(--edge-color) ${p.topRight}px, ${TRACK} ${p.topRight}px) ${halfW}px 0 / ${halfW}px 100% no-repeat`,
  }
  const mkV = (fill: number, dir: 'to bottom' | 'to top') => fill > 0
    ? { background: `linear-gradient(${dir}, var(--edge-color) ${fill}px, ${TRACK} ${fill}px)` }
    : EMPTY
  const mkH = (fill: number, dir: 'to right' | 'to left') => fill > 0
    ? { background: `linear-gradient(${dir}, var(--edge-color) ${fill}px, ${TRACK} ${fill}px)` }
    : EMPTY
  // 顺时针方向：右边自上而下、下边自右向左、左边自下而上
  return { top: topStyle, right: mkV(p.right, 'to bottom'), bottom: mkH(p.bottom, 'to left'), left: mkV(p.left, 'to top') }
}

/** 每条边的进度像素值，起点=上边中心，顺时针：上边右半→右→下→左→上边左半 */
const edgeStyle = computed(() => {
  const i = ctxInfo.value
  if (!i || !i.enabled || !i.window) return buildEdgeStyles({ topRight: 0, right: 0, bottom: 0, left: 0, topLeft: 0 })
  // 进度比例 = 当前上下文 token / 默认上下文窗口（window），而非压缩线 limit
  const p = Math.max(0, Math.min(1, i.tokens / i.window))
  // 边线两端各内缩 1px（圆角端点），按实际线长计算占比
  const W = Math.max(0, badgeW.value - 2), H = Math.max(0, badgeH.value - 2)
  const halfW = W / 2
  const perimeter = W * 2 + H * 2
  let remaining = p * perimeter
  const topRight = Math.min(remaining, halfW);  remaining -= topRight
  const right    = Math.min(remaining, H);      remaining -= right
  const bottom   = Math.min(remaining, W);      remaining -= bottom
  const left     = Math.min(remaining, H);      remaining -= left
  const topLeft  = Math.min(remaining, halfW)
  return buildEdgeStyles({ topRight, right, bottom, left, topLeft })
})

// —— 历史压缩摘要卡片：展开查看摘要全文 ——
const expandedCtxSummary = ref(new Set<number>())
function toggleCtxSummary(idx: number) {
  const s = new Set(expandedCtxSummary.value)
  if (s.has(idx)) s.delete(idx); else s.add(idx)
  expandedCtxSummary.value = s
}
function ctxSummaryMeta(m: any): string {
  const parts: string[] = []
  if (m?.compressed_count) parts.push(`${m.compressed_count} 条历史消息`)
  // 后端 ts 是 UTC 且不带时区标记，必须走 parseTs（无时区按 UTC 解释），
  // 否则会被当成浏览器本地时间，整张卡片的时间早 8 小时。
  const d = parseTs(String(m?.ts || ''))
  if (d) {
    const pad = (n: number) => String(n).padStart(2, '0')
    parts.push(`${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`)
  }
  return parts.join(' · ')
}

// 切换智能体（下拉框 / 画布💬直接对话）：切回时同步该会话——后端有运行则接管恢复
// （停止按钮随运行状态切换），无运行则先显示落库结果（会话正在流式时 refreshConv 内部会跳过）
watch(() => currentAgentId.value, (id) => {
  if (id == null) return
  const cid = convs.current
  if (cid != null) void convs.refreshConv(cid)
  scheduleCtxRefresh()
})
// 会话 / 选中智能体切换：先清掉上一个视角的上下文指示，避免过渡期闪现错值，再按新视角重估
watch(() => [convs.current, currentAgentId.value] as const, () => {
  ctxInfo.value = null
  scheduleCtxRefresh()
})
// 消息数变化（流式追加 / 压缩落库 / 删除）→ 重新估算上下文
watch(() => convs.currentData()?.messages?.length, () => scheduleCtxRefresh())
watch(() => convs.focusChatAt, async (t) => {
  if (!t) return
  await nextTick()
  taRef.value?.focus()
})

/** 开始对话前的会话归属校验：会话若绑定了某张画布，而这次发言的智能体不在该画布节点中，
 *  且会话还没开始过对话（0 条消息）→ 解绑该画布（会话工作区保留）。
 *  已在对话中的会话不改归属（历史属于那个集群），这一轮的提示词由后端按「非成员」处理：
 *  不注入该画布的集群上下文与规章制度，只保留会话级工作区。 */
async function ensureConvCanvasScope(agentId: number) {
  const cur = convs.currentData() as any
  if (!cur || cur.canvas_id == null) return
  const cv = canvases.list.find((x: any) => x.id === cur.canvas_id)
  const inCv = !!cv && (cv.nodes ?? []).some((n: any) => Number(n.agent_id) === Number(agentId))
  if (inCv) return
  if (Array.isArray(cur.messages) && cur.messages.length) return
  await convs.update(cur.id, {
    canvas_id: null,
    agent_ids: Array.from(new Set([...(cur.agent_ids || []), agentId])),
  })
}

async function send() {
  // 合并消息文本 + 附件
  const msgText = input.value.trim()
  const attText = attachmentsToText()
  if (!msgText && !attText) return
  const fullText = [msgText, attText].filter(Boolean).join('\n\n')
  input.value = ''  // ← 立刻清空，不等流式结束
  // 清理附件（已合并到文本里）
  for (const a of attachments.value) { if (a.previewUrl) URL.revokeObjectURL(a.previewUrl) }
  attachments.value = []

  const agentId = currentAgentId.value ?? agents.list[0]?.id; if (!agentId) return alert('请先新建智能体')
  await ensureConvCanvasScope(agentId)
  stickBottom.value = true   // 自己发的消息必须可见
  await convs.send(agentId, fullText)
  setTimeout(() => { stickBottom.value = true; scrollToBottom() }, 50)
}
function sendStop() {
  // 停会话全部流式 agent（多 agent 并行/接力时，下拉框选中的 agent 不一定是正在流式的那个）
  void convs.stopSend(null)
}

async function toggleVoiceInput() {
  if (isRecording.value) { stopVoiceInput() } else { await startVoiceInput() }
}

async function startVoiceInput() {
  try {
    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true })
    isRecording.value = true
    startRecordingChunk()
  } catch {
    alert('无法访问麦克风，请检查浏览器权限设置')
  }
}

function startRecordingChunk() {
  if (!mediaStream) return
  audioChunks = []
  mediaRecorder = new MediaRecorder(mediaStream)
  mediaRecorder.ondataavailable = (e: BlobEvent) => { if (e.data.size > 0) audioChunks.push(e.data) }
  mediaRecorder.onstop = () => {
    if (audioChunks.length > 0) {
      const blob = new Blob(audioChunks, { type: mediaRecorder?.mimeType || 'audio/webm' })
      transcribeChunk(blob)
    }
    if (isRecording.value) startRecordingChunk()
  }
  mediaRecorder.start()
  recordTimer = window.setTimeout(() => {
    if (mediaRecorder && mediaRecorder.state !== 'inactive') mediaRecorder.stop()
  }, 2000)
}

function stopVoiceInput() {
  isRecording.value = false
  if (recordTimer) { clearTimeout(recordTimer); recordTimer = null }
  if (mediaRecorder && mediaRecorder.state !== 'inactive') mediaRecorder.stop()
  if (mediaStream) { mediaStream.getTracks().forEach(t => t.stop()); mediaStream = null }
}

async function transcribeChunk(webmBlob: Blob) {
  if (webmBlob.size < 2000) return
  try {
    const arrayBuffer = await webmBlob.arrayBuffer()
    const audioContext = new AudioContext()
    const audioBuffer = await audioContext.decodeAudioData(arrayBuffer)
    const wavBlob = audioBufferToWav(audioBuffer)
    audioContext.close()
    const wavBuf = await wavBlob.arrayBuffer()
    const bytes = new Uint8Array(wavBuf)
    let binary = ''
    for (let i = 0; i < bytes.length; i += 8192) binary += String.fromCharCode(...bytes.subarray(i, i + 8192))
    const base64 = btoa(binary)
    const r = await fetch(`${API_BASE}/api/asr/transcribe`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ audio: base64, language: 'auto' })
    })
    const data = await r.json()
    if (data.text) {
      input.value = input.value ? input.value + data.text : data.text
    }
  } catch {
    // 静默失败，不打断录音
  }
}

function audioBufferToWav(buffer: AudioBuffer): Blob {
  const numChannels = buffer.numberOfChannels
  const sampleRate = buffer.sampleRate
  const numSamples = buffer.length
  const blockAlign = numChannels * 2
  const dataSize = numSamples * blockAlign
  const ab = new ArrayBuffer(44 + dataSize)
  const view = new DataView(ab)
  const ws = (off: number, s: string) => { for (let i = 0; i < s.length; i++) view.setUint8(off + i, s.charCodeAt(i)) }
  ws(0, 'RIFF'); view.setUint32(4, 36 + dataSize, true); ws(8, 'WAVE'); ws(12, 'fmt ')
  view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, numChannels, true)
  view.setUint32(24, sampleRate, true); view.setUint32(28, sampleRate * blockAlign, true)
  view.setUint16(32, blockAlign, true); view.setUint16(34, 16, true); ws(36, 'data'); view.setUint32(40, dataSize, true)
  const channels: Float32Array[] = []
  for (let i = 0; i < numChannels; i++) channels.push(buffer.getChannelData(i))
  let off = 44
  for (let i = 0; i < numSamples; i++) {
    for (let ch = 0; ch < numChannels; ch++) {
      let s = Math.max(-1, Math.min(1, channels[ch][i]))
      view.setInt16(off, s < 0 ? s * 0x8000 : s * 0x7FFF, true); off += 2
    }
  }
  return new Blob([ab], { type: 'audio/wav' })
}
function formatResult(r: any): string {
  if (!r) return '(空)'
  try { return JSON.stringify(r, null, 2).slice(0, 2000) } catch { return String(r).slice(0, 2000) }
}
function agentNameOf(agentId: number | null | undefined): string {
  if (agentId == null) return ''
  return agents.list.find((a: any) => a.id === agentId)?.name || ''
}
function kindLabel(kind: string): string {
  return ({ handoff: '成果移交', message: '交流讨论', artifact: '成果' } as Record<string, string>)[kind] || kind
}
// 工具行标签直接用 conversation.ts 的统一 toolLabel（已内置伪协议清洗 + settings meta 查询）
// 不再维护本地硬编码映射，避免和画布/对话区行为分叉
async function newConv() {
  // 统一「新建」：一个会话记录一个画布的用户与智能体消息；
  // 带上当前设置的工作区与串并行模式（画布打开时以画布当前设置为准）
  const cur = convs.currentData() as any
  // 未选中智能体时兜底选中设置里的默认智能体（已选中则沿用，不覆盖用户选择；
  // 智能体已删除时跳过兜底）——主窗口与小窗共用本入口，行为一致
  let agentId = currentAgentId.value
  if (agentId == null) {
    const d = Number(settings.data?.default_agent_id)
    if (Number.isFinite(d) && d > 0 && agents.list.some((a: any) => a.id === d)) {
      agentId = d
      currentAgentId.value = d
    }
  }
  // 仅当选中的智能体在当前打开画布的节点中才标记会话为该集群所属；
  // 否则不绑定画布（未选中智能体同样不绑），工作区与串并行模式随之回退当前会话，保持归属与设置来源一致
  const cv = canvas.value
  const bind = cv && agentId != null && (cv.nodes ?? []).some((n: any) => Number(n.agent_id) === Number(agentId)) ? cv : null
  await convs.create({
    name: '新对话',
    agent_ids: agentId ? [agentId] : [],
    canvas_id: bind?.id ?? null,
    workdir: bind?.workdir ?? cur?.workdir ?? null,
    execution_mode: bind?.execution_mode ?? cur?.execution_mode ?? null,
  })
}
/** 分组头「＋」：在对应集群（画布）/工作区上下文中新建对话（立即创建）。
 *  集群组新建 → 工作区默认为空，并自动打开对应集群画布；工作区组新建 → 集群默认为空；均不预设智能体。
 *  创建后展开该组（其余组折叠），确保新对话立即可见。 */
async function newConvInGroup(g: ConvGroup) {
  if (g.kind === 'cluster' && g.canvasId != null) {
    await convs.create({ name: '新对话', agent_ids: [], canvas_id: g.canvasId, workdir: null, execution_mode: null })
    selectCanvas(g.canvasId) // 自动打开对应集群画布（新会话 workdir 为空 → 运行时回退画布工作区，不覆盖画布设置）
  } else if (g.kind === 'workspace' && g.workdir) {
    await convs.create({ name: '新对话', agent_ids: [], canvas_id: null, workdir: g.workdir, execution_mode: null })
  } else {
    await convs.create({ name: '新对话', agent_ids: [], canvas_id: null, workdir: null, execution_mode: null })
  }
  expandedGroupKeys.value = new Set([g.key]) // 无条件展开该组（默认折叠模式下也要让新对话立即可见）
}
function selectConv(id: number) {
  if (selMode.value) { toggleSel(id); return }
  convs.selectConv(id)
}
function startRenameCanvas(id: number, name: string) { renameId.value = id; renameVal.value = name }
// —— 画布列表右键菜单 ——
function onCanvasContext(e: MouseEvent, id: number) {
  e.preventDefault()
  e.stopPropagation()
  closeInputCtx()
  cvCtxMenu.value = { show: true, x: e.clientX, y: e.clientY, id }
  closeCtx()
}
function closeCvCtx() { cvCtxMenu.value.show = false }
function selectCanvas(id: number) { canvases.current = canvases.list.find((c: any) => c.id === id) || null }
async function deleteCanvas(id: number) {
  const c = canvases.list.find((x: any) => x.id === id); if (!c) return
  if (!confirm(`删除画布「${c.name}」？`)) return
  await canvases.remove(id); closeCvCtx()
}
async function commitRenameCanvas() {
  if (renameId.value != null && renameVal.value.trim()) await canvases.rename(renameId.value, renameVal.value.trim())
  renameId.value = null
}

/**
 * 格式化文件路径for显示：如果空间够完整显示，如果空间不够则从两端显示（保留文件名）
 * @param path 文件路径
 * @param type 'summary' 用于摘要行，'detail' 用于详情行
 * @returns 格式化后的文件路径
 */
function formatFilePath(path: string, _type: 'summary' | 'detail'): string {
  // 文件名/路径完整展示，不再按字符数截断；超长部分由 CSS 自动换行
  return path || '';
}

// —— 画布列表拖拽排序 ——
const cvDragId = ref<number | null>(null)
const cvOverId = ref<number | null>(null)
const cvOverPos = ref<'before' | 'after'>('before')
// 自定义拖拽预览卡片：原生拖影整体半透明、文字发虚，改用自绘卡片跟随光标
const cvGhost = ref<{ name: string; count: number; x: number; y: number; w: number } | null>(null)
let cvGhostCanvas: HTMLCanvasElement | null = null
function emptyDragImage(): HTMLCanvasElement {
  if (!cvGhostCanvas) {
    const el = document.createElement('canvas')
    el.width = 1; el.height = 1
    el.style.cssText = 'position:fixed;left:-20px;top:-20px;width:1px;height:1px;opacity:0;pointer-events:none'
    document.body.appendChild(el)
    cvGhostCanvas = el
  }
  return cvGhostCanvas
}
function onCvDragStart(e: DragEvent, c: any) {
  cvDragId.value = c.id
  if (e.dataTransfer) {
    e.dataTransfer.effectAllowed = 'move'
    e.dataTransfer.setData('canvas', String(c.id))
    e.dataTransfer.setData('text/plain', String(c.id))
    // 用 1×1 透明画布顶掉原生拖影，避免浏览器叠加的半透明效果
    try { e.dataTransfer.setDragImage(emptyDragImage(), 0, 0) } catch { /* 忽略不支持的平台 */ }
  }
  const el = e.currentTarget as HTMLElement | null
  cvGhost.value = {
    name: c.name || '未命名画布',
    count: c.nodes?.length || 0,
    x: e.clientX,
    y: e.clientY,
    w: Math.min(260, Math.max(140, el?.offsetWidth || 180)),
  }
}
function onCvDrag(e: DragEvent) {
  if (!cvGhost.value) return
  // 部分平台在拖拽收尾时会回传 0,0，忽略它避免卡片跳到左上角
  if (e.clientX === 0 && e.clientY === 0) return
  cvGhost.value = { ...cvGhost.value, x: e.clientX, y: e.clientY }
}
function onCvDragEnd() { cvDragId.value = null; cvOverId.value = null; cvGhost.value = null }
// 卡片以光标为中心显示，保持与鼠标同位置
const cvGhostStyle = computed(() => {
  const g = cvGhost.value
  if (!g) return {}
  return {
    left: g.x + 'px',
    top: g.y + 'px',
    width: g.w + 'px',
  }
})
function onCvDragOver(e: DragEvent, c: any) {
  if (cvDragId.value == null) return
  e.preventDefault()
  if (e.dataTransfer) e.dataTransfer.dropEffect = 'move'
  const rect = (e.currentTarget as HTMLElement).getBoundingClientRect()
  cvOverPos.value = (e.clientY - rect.top) < rect.height / 2 ? 'before' : 'after'
  cvOverId.value = c.id
}
function onCvDragLeave(c: any) { if (cvOverId.value === c.id) cvOverId.value = null }
function onCvDrop(e: DragEvent, c: any) {
  if (cvDragId.value == null) return
  e.preventDefault(); e.stopPropagation()
  const srcId = cvDragId.value
  cvDragId.value = null; cvOverId.value = null; cvGhost.value = null
  if (srcId === c.id) return
  const cur = canvases.list.map(x => x.id)
  if (!cur.includes(srcId)) return
  const without = cur.filter(id => id !== srcId)
  let to = without.indexOf(c.id)
  if (to < 0) to = without.length
  if (cvOverPos.value === 'after') to++
  without.splice(to, 0, srcId)
  canvases.reorder(without)
}

// —— 右键菜单 / 多选删除 ——
function onConvContext(e: MouseEvent, id: number) {
  e.preventDefault()
  closeInputCtx()
  ctxMenu.value = { show: true, x: e.clientX, y: e.clientY, id }
}
function closeCtx() { ctxMenu.value = { ...ctxMenu.value, show: false } }
function enterSelMode() {
  selMode.value = true
  const id = ctxMenu.value.id
  selectedIds.value = id != null && !selectedIds.value.includes(id) ? [...selectedIds.value, id] : selectedIds.value
  closeCtx()
}
function selectAll() {
  selectedIds.value = sortedConvs.value.map(c => c.id)
  selMode.value = true
  closeCtx()
}
function toggleSel(id: number) {
  const i = selectedIds.value.indexOf(id)
  if (i >= 0) selectedIds.value.splice(i, 1)
  else selectedIds.value.push(id)
  if (!selectedIds.value.length) selMode.value = false
}
function exitSel() { selMode.value = false; selectedIds.value = [] }
async function deleteSelected() {
  if (!selectedIds.value.length) return
  if (!confirm(`删除选中的 ${selectedIds.value.length} 条对话？`)) return
  await convs.removeMany(selectedIds.value)
  exitSel()
}
function onDocClick() { closeCtx(); closeCvCtx(); closeMsgCtx(); closeAvatarCtx(); closeInputCtx() }
function onDocKey(e: KeyboardEvent) {
    if (e.key === 'Escape') { closeCtx(); closeCvCtx(); closeMsgCtx(); closeAvatarCtx(); closeInputCtx(); if (selMode.value) exitSel(); modelDdOpen.value = false; reasoningDdOpen.value = false }
}
// 点击对话区空白 → toggle 对话记录浮窗；点击消息气泡/按钮等有具体交互的元素则不触发
function onChatBoxClick(e: MouseEvent) {
  const t = e.target as HTMLElement | null
  if (!t) return
  // 如果点击了消息气泡本身、按钮、链接、输入框、textarea 等可交互元素，则不触发折叠
  if (t.closest('.msg, button, a, input, textarea, select, label, .chat-attach, .chat-img-wrap, .chat-file-ref, .viz-slot, .ctx-summary-card')) return
  convsCollapsed.value = !convsCollapsed.value
}

/** 在工作区项目树里按引用名查找文件节点：优先相对路径全等，其次按文件名匹配（取路径最短者） */
function _findWorkspaceNode(nodes: any[], ref: string): any | null {
  const norm = (s: string) => (s || '').replace(/\\/g, '/').toLowerCase()
  const refNorm = norm(ref)
  const refBase = refNorm.split('/').pop() || ''
  const flat: any[] = []
  const walk = (list: any[]) => {
    for (const n of list || []) {
      if (!n) continue
      flat.push(n)
      if (n.children?.length) walk(n.children)
    }
  }
  walk(nodes)
  const exact = flat.find(n => !n.is_dir && norm(n.rel || n.path) === refNorm)
  if (exact) return exact
  const base = flat.filter(n => !n.is_dir && norm(n.name) === refBase)
  return base.sort((a, b) => String(a.path).length - String(b.path).length)[0] || null
}

/** 点击消息内的文件引用：解析到当前会话/画布工作区后用内置查看器打开 */
async function openChatFileRef(ref: string) {
  const conv = convs.currentData() as any
  const baseName = ref.split(/[\\/]/).pop() || ref
  // 绝对路径 → 根级 fs 查看器
  const absolute = /^[A-Za-z]:[\\/]/.test(ref) || ref.startsWith('//') || ref.startsWith('/')
  if (absolute) {
    chatViewerCanvasId.value = null
    chatViewerFile.value = { path: ref, name: baseName, size: 0 }
    return
  }
  const cid: number | null = conv?.canvas_id ?? null
  if (cid != null) {
    // 画布工作区：拉取项目树定位文件（裸文件名也能按名匹配到子目录）
    try {
      const res: any = await api.canvases.workspace(cid, -1)
      const hit = _findWorkspaceNode(res?.tree || [], ref)
      if (hit) {
        chatViewerCanvasId.value = cid
        chatViewerFile.value = { path: hit.path, name: hit.name, size: hit.size || 0, mtime: hit.mtime }
        return
      }
    } catch { /* 树拉取失败 → 仍按相对路径交给画布查看器，由后端返回不存在提示 */ }
    chatViewerCanvasId.value = cid
    chatViewerFile.value = { path: ref, name: baseName, size: 0 }
    return
  }
  // 无绑定画布：会话工作区 / 默认工作区拼绝对路径，走根级 fs 查看器
  const base = conv?.workdir || settings.data?.default_workdir || ''
  const abs = base ? `${base.replace(/[\\/]+$/, '')}/${ref.replace(/^[\\/]+/, '')}` : ref
  chatViewerCanvasId.value = null
  chatViewerFile.value = { path: abs, name: baseName, size: 0 }
}

/** 在工作区项目树里按引用名查找目录节点：优先相对路径全等，其次按目录名匹配（取路径最短者） */
function _findWorkspaceDir(nodes: any[], ref: string): any | null {
  const norm = (s: string) => (s || '').replace(/\\/g, '/').toLowerCase()
  const refNorm = norm(ref)
  const refBase = refNorm.split('/').pop() || ''
  const flat: any[] = []
  const walk = (list: any[]) => {
    for (const n of list || []) {
      if (!n) continue
      flat.push(n)
      if (n.children?.length) walk(n.children)
    }
  }
  walk(nodes)
  const exact = flat.find(n => n.is_dir && norm(n.rel || n.path) === refNorm)
  if (exact) return exact
  const base = flat.filter(n => n.is_dir && norm(n.name) === refBase)
  return base.sort((a, b) => String(a.path).length - String(b.path).length)[0] || null
}

/** 点击消息内的文件夹地址：解析到绝对路径后直接在系统资源管理器中打开 */
async function openChatDirRef(ref: string) {
  const conv = convs.currentData() as any
  const absolute = /^[A-Za-z]:[\\/]/.test(ref) || ref.startsWith('//') || ref.startsWith('/')
  let abs = ref
  if (!absolute) {
    const cid: number | null = conv?.canvas_id ?? null
    if (cid != null) {
      try {
        const res: any = await api.canvases.workspace(cid, -1)
        const hit = _findWorkspaceDir(res?.tree || [], ref)
        if (hit) abs = hit.path
      } catch { /* 树拉取失败 → 仍按工作区拼接 */ }
    }
    if (abs === ref) {
      const base = conv?.workdir || settings.data?.default_workdir || ''
      abs = base ? `${base.replace(/[\\/]+$/, '')}/${ref.replace(/^[\\/]+/, '')}` : ref
    }
  }
  try {
    await api.fs.openExplorer(abs)
  } catch (e: any) {
    alert('打开资源管理器失败：' + (e?.message || e))
  }
}

/** 聊天消息内附件点击事件委托（冒泡到 document 处理，支持 v-html 渲染的附件卡片） */
function onChatAttachClick(e: MouseEvent) {
  const t = e.target as HTMLElement
  if (!t) return
  // 消息内文件引用（行内代码标记）→ 在工作区打开
  const refEl = t.closest('.chat-file-ref') as HTMLElement | null
  if (refEl) {
    e.stopPropagation()
    const ref = (refEl.getAttribute('data-ref') || '').trim()
    const kind = refEl.getAttribute('data-kind') || ''
    if (ref && kind === 'dir') openChatDirRef(ref)
    else if (ref) openChatFileRef(ref)
    return
  }
  // 从目标向上找 chat-attach 或 chat-img-wrap 祖先
  const card = t.closest('.chat-attach, .chat-img-wrap') as HTMLElement | null
  if (!card) return
  e.stopPropagation()
  // 文件卡片 → 打开 FileViewer
  const path = (card.getAttribute('data-path') || '').trim()
  const name = (card.getAttribute('data-name') || '').trim()
  if (card.classList.contains('chat-attach') && path && name) {
    const sizeStr = card.getAttribute('data-size') || ''
    chatViewerCanvasId.value = null
    chatViewerFile.value = {
      path, name,
      size: sizeStr ? parseInt(sizeStr, 10) || 0 : 0,
    }
    return
  }
  // 图片缩略图 → 打开已有 lightbox
  if (card.classList.contains('chat-img-wrap')) {
    const src = (card.getAttribute('data-src') || '').trim()
    if (src) openLightbox(src, e)
  }
}

// —— viz 拓展占位挂载：扫描消息区 .viz-slot，动态挂载 VizBlock 组件 ——
const _vizMounts = new Map<HTMLElement, true>()
function _decodeVizData(enc: string): any {
  if (!enc) return null
  try { return JSON.parse(decodeURIComponent(escape(atob(enc)))) } catch { return null }
}
function mountVizSlots() {
  const root = msgBox.value
  if (!root) return
  // 1. 清理已脱离 DOM 的挂载
  for (const el of _vizMounts.keys()) {
    if (!el.isConnected) {
      try { render(null, el) } catch { /* ignore */ }
      _vizMounts.delete(el)
    }
  }
  // 2. 挂载新的 .viz-slot（仅 valid=1）
  const slots = root.querySelectorAll<HTMLElement>('.viz-slot[data-viz-valid="1"]:not([data-viz-mounted])')
  slots.forEach(el => {
    const type = el.getAttribute('data-viz-type') || ''
    const data = _decodeVizData(el.getAttribute('data-viz-enc') || '')
    const raw = el.getAttribute('data-viz-raw') || ''
    if (!type) return
    try {
      const vnode = createVNode(VizBlock, { type, data, raw, extAPI: (window as any).__extAPI__ })
      render(vnode, el)
      el.setAttribute('data-viz-mounted', '1')
      _vizMounts.set(el, true)
    } catch (e) { console.error('[viz] 挂载失败:', e) }
  })
}
function unmountAllVizSlots() {
  for (const el of _vizMounts.keys()) {
    try { render(null, el) } catch { /* ignore */ }
  }
  _vizMounts.clear()
}

// —— 精灵球截图提问：Electron 发来截图路径 → 预填附件 ——
// fairy:shot（主窗去向）：新建「⚡ 截图提问」会话 + 预填
// quick:shot（小窗去向）：小窗临时会话由 QuickChatView 管理，这里仅预填
// 截图以 ready 附件进 attachments 预览条（输入框上方直接显示缩略图卡片），
// 发送时由 attachmentsToText() 拼回 `![截图](/api/fs/image?path=…)` markdown——
// 气泡端 markdown.ts 的 chat-img-wrap 后处理再渲染成可点击缩略图，全链路一致。
// 模块级防重绑：KeepAlive 失活时 ipcRenderer 监听仍存活，重复挂载不能重复绑定
let _fairyShotBound = false
// 小窗（QuickChatView）与主窗共用本组件：靠 __qcConvId 区分截图去向槽位
function _shotScope(): 'quick' | 'main' {
  return (window as any).__qcConvId != null ? 'quick' : 'main'
}
function addShotAttachment(path: string) {
  if (!path) return
  // 同一张截图不重复堆叠（重复收到同路径事件 / push 与 takeShot 双路都命中时忽略）
  if (attachments.value.some(a => a.path === path)) return
  const name = path.split(/[\\/]/).pop() || '截图.png'
  const att: ChatAttachment = {
    id: crypto.randomUUID(),
    name,
    path,
    size: 0,
    content_type: 'image/png',
    ext: name.split('.').pop()?.toLowerCase() || 'png',
    previewUrl: `${API_BASE}/api/fs/image?path=${encodeURIComponent(path)}`,
    status: 'ready',
  }
  attachments.value.push(att)
  // 文件大小异步补上（卡片 meta 区显示）。后端 /api/fs/image 不支持 HEAD（会返回 405 + 错误体，
  // content-length 是错误 JSON 的长度，显示成「31 B」），改用 GET 读 blob.size；
  // 缩略图已经由 <img> 拉过一遍，浏览器缓存命中，等于白拿。
  fetch(att.previewUrl as string)
    .then(r => (r.ok ? r.blob() : null))
    .then(b => { if (b && b.size > 0) att.size = b.size })
    .catch(() => { /* ignore */ })
  stickBottom.value = true
  taRef.value?.focus()
}
// 主动取待入队的截图：小窗/主窗的 RightPanel 挂载时机晚于截图完成（ready 门控 + store 拉取），
// 单靠 push 会丢；挂载后取一次即可补上
async function pullPendingShot() {
  const take = (window as any).electronAPI?.fairy?.takeShot
  if (!take) return
  try {
    const p = await take(_shotScope())
    if (p) addShotAttachment(p)
  } catch { /* ignore */ }
}
function bindFairyShot() {
  if (_fairyShotBound) return
  const ea = (window as any).electronAPI
  if (!ea?.on) return
  _fairyShotBound = true
  ea.on('fairy:shot', async ({ path }: { path: string }) => {
    if (!path) return
    try {
      await convs.create({ name: '⚡ 截图提问', agent_ids: [] })
      addShotAttachment(path)
    } catch (e) { console.error('[fairy] 截图提问预填失败:', e) }
  })
  ea.on('quick:shot', ({ path }: { path: string }) => { addShotAttachment(path) })
}

onMounted(async () => {
  // 父级 Home 的 fetch 可能还没返回，这里先确保拉到列表，避免误判为空而重复新建
  if (!convs.list.length) await convs.fetch()
  convs.ensureCurrent()

  if (!convs.list.length) await newConv()
  scheduleCtxRefresh()
  // —— 注入 extAPI 给拓展渲染器 ——
  setExtAPIImpl({
    sendUserInput: (text: string) => { input.value = text; void send() },
    insertInput: (text: string) => { input.value = text },
    // 模型常给工作区内相对路径（如 tyut_img/campus1.jpg）→ 先拼当前会话/画布工作区，再走 /api/fs/image
    imageURL: (path: string) => {
      if (path && !/^(https?:|data:|blob:|file:|\/|[A-Za-z]:[\\/])/i.test(path)) {
        const wd = ((convs.currentData() as any)?.workdir || '').replace(/[\\/]+$/, '')
        if (wd) path = `${wd}/${path.replace(/^[\\/]+/, '')}`
      }
      return `${API_BASE}/api/fs/image?path=${encodeURIComponent(path)}`
    },
    openLightbox: (src: string) => openLightbox(src),
    getSettings: () => settings.data,
  })
  // —— 精灵球截图提问监听（主窗去向）——
  bindFairyShot()
  void pullPendingShot()
  window.addEventListener('focus', () => { void pullPendingShot() })
})
// 消息列表变化 / 流式停止后扫描挂载 viz 占位
watch(() => [renderItems.value.length, convs.streaming], () => {
  nextTick(() => { mountVizSlots(); if (!convs.streaming) nextTick(mountVizSlots) })
}, { flush: 'post' })
// 从设置/能力管理等页面返回首页时，浏览器/KeepAlive 会把脱离文档流的可滚动元素
// scrollTop 归零；这里保存 / 还原消息区与会话列表的滚动位置。
// 滚动位置存在 layout store（仅内存），既能覆盖 KeepAlive 命中的情况，
// 也能覆盖 KeepAlive 未命中（组件被重建）的情况。
// 保存时机（三重保障）：
//   1. Home.vue 的 onBeforeRouteLeave —— 路由离开前 DOM 仍完整时直接读取 scrollTop，最可靠；
//   2. 滚动事件 onMessagesScroll / onConvListScroll —— 实时跟随用户滚动；
//   3. onDeactivated —— 兜底，且仅当元素仍在文档流（isConnected）时才保存，
//      因为 KeepAlive 切走时 DOM 已被移出，scrollTop 会被浏览器重置为 0。
function restoreScrollPositions() {
  const mEl = msgBox.value
  const before = mEl?.scrollTop
  if (mEl) mEl.scrollTop = layout.chatMsgScrollTop
  console.log('[DBG restore] saved=', layout.chatMsgScrollTop, 'before=', before, 'after=', mEl?.scrollTop, 'sh=', mEl?.scrollHeight)
  const cEl = convListEl.value
  if (cEl) cEl.scrollTop = layout.convListScrollTop
}
onMounted(() => {
  // 组件首次挂载（或 KeepAlive 未命中被重建）时恢复滚动位置
  console.log('[DBG] onMounted')
  nextTick(() => { restoreScrollPositions(); requestAnimationFrame(restoreScrollPositions) })
  // 右侧面板左缘实测（对话记录浮层据此贴左侧 10px；停靠/折叠/拖宽改变列宽时 RO 会回调）
  nextTick(measureRightPanel)
  const el = rootEl.value
  if (el && typeof ResizeObserver !== 'undefined') {
    rightPanelRO = new ResizeObserver(() => measureRightPanel())
    rightPanelRO.observe(el)
  }
})
onActivated(() => {
  console.log('[DBG] onActivated, store.chatMsgScrollTop=', layout.chatMsgScrollTop)
  document.addEventListener('click', onDocClick)
  document.addEventListener('click', onChatAttachClick, true)   // capture 阶段先触发，避免冒泡被吞
  document.addEventListener('keydown', onDocKey)
  window.addEventListener('keydown', onLightboxKey)
  window.addEventListener('resize', onWinResize)   // 画布关闭态浮层定位依赖视口宽度
  nextTick(() => {
    restoreScrollPositions()
    requestAnimationFrame(restoreScrollPositions)
    setTimeout(restoreScrollPositions, 0)
  })
})
onDeactivated(() => {
  // 兜底保存：仅当元素仍在文档流中时才读取 scrollTop。
  // KeepAlive 切走时 DOM 已被移出文档（isConnected=false），此时 scrollTop 会被浏览器
  // 重置为 0，若在这里写入会覆盖掉 onBeforeRouteLeave / 滚动事件中保存的正确值。
  const mEl = msgBox.value
  console.log('[DBG] onDeactivated, isConnected=', mEl?.isConnected, 'el.scrollTop=', mEl?.scrollTop, 'store=', layout.chatMsgScrollTop)
  if (mEl && mEl.isConnected) layout.chatMsgScrollTop = mEl.scrollTop
  const cEl = convListEl.value
  if (cEl && cEl.isConnected) layout.convListScrollTop = cEl.scrollTop
  document.removeEventListener('click', onDocClick)
  document.removeEventListener('click', onChatAttachClick, true)
  document.removeEventListener('keydown', onDocKey)
  window.removeEventListener('keydown', onLightboxKey)
  window.removeEventListener('resize', onWinResize)
  // 浮窗拖拽 / resize / pan 期间被切走也要清干净
  window.removeEventListener('mousemove', onLbDragMove)
  window.removeEventListener('mouseup', onLbDragEnd)
  window.removeEventListener('mousemove', onLbResizeMove)
  window.removeEventListener('mouseup', onLbResizeEnd)
  window.removeEventListener('mousemove', onLbPanMove)
  window.removeEventListener('mouseup', onLbPanEnd)
  // 画布列表高度拖动：被切走时立即收尾（清监听 + 恢复光标 + 持久化）
  onDividerUp()
  unmountAllVizSlots()
})
onBeforeUnmount(() => {
  onDividerUp()
  rightPanelRO?.disconnect()
  rightPanelRO = null
  // 清理附件预览 URL
  for (const a of attachments.value) { if (a.previewUrl) URL.revokeObjectURL(a.previewUrl) }
  unmountAllVizSlots()
})
</script>

<template>
  <div class="right-panel glass" ref="rootEl">
    <!-- 画布列表 -->
    <div class="canvases-pane" :class="{ 'has-height': !canvasesCollapsed }" :style="canvasesPaneStyle">
      <div class="section-title clickable" @click="canvasesCollapsed = !canvasesCollapsed" :title="canvasesCollapsed ? '展开画布列表' : '折叠画布列表'">
        <button class="collapse-btn" type="button"
                :title="canvasesCollapsed ? '展开画布列表' : '折叠画布列表'">
          {{ canvasesCollapsed ? '▸' : '▾' }}
        </button>
        <span>画布列表</span>
        <span class="conv-count">{{ canvases.list.length }}</span>
        <span class="flex-spacer"></span>
        <button class="btn sm add-canvas-btn" @click.stop="canvases.create()" title="新建画布">+</button>
      </div>
      <div class="cv-list" v-show="!canvasesCollapsed">
        <div v-for="c in canvases.list" :key="c.id"
             :class="['cv-item', { active: canvas?.id === c.id, dragging: cvDragId === c.id, 'drop-before': cvOverId === c.id && cvOverPos === 'before' && cvDragId !== c.id, 'drop-after': cvOverId === c.id && cvOverPos === 'after' && cvDragId !== c.id }]"
             :draggable="renameId !== c.id"
             @dragstart="onCvDragStart($event, c)"
             @drag="onCvDrag"
             @dragend="onCvDragEnd"
             @dragover="onCvDragOver($event, c)"
             @dragleave="onCvDragLeave(c)"
             @drop="onCvDrop($event, c)"
             @click="selectCanvas(c.id)"
             @contextmenu="onCanvasContext($event, c.id)">
          <template v-if="renameId === c.id">
            <input class="cv-rename" :value="renameVal"
                   @input="renameVal = ($event.target as HTMLInputElement).value"
                   @keydown.enter.prevent="commitRenameCanvas"
                   @keydown.esc="renameId = null"
                   @blur="commitRenameCanvas"
                   ref="r => setTimeout(() => (r as HTMLInputElement)?.focus(), 10)" />
          </template>
          <template v-else>
            <span class="cv-label" @dblclick.stop="startRenameCanvas(c.id, c.name)"><AppIcon name="palette" /> {{ c.name }}</span>
            <span v-if="runningCanvasId === c.id" class="cv-running" title="正在运行">●</span>
            <span class="cv-count">{{ c.nodes?.length || 0 }}</span>
          </template>
          <span v-if="canvases.list.length > 1" class="del" @click.stop="deleteCanvas(c.id)">×</span>
        </div>
        <div v-if="!canvases.list.length" class="empty">还没有画布</div>
      </div>
    </div>
    <!-- 画布拖拽时的悬浮卡片（自绘，保证文字清晰可读） -->
    <Teleport to="body">
      <div v-if="cvGhost" class="cv-drag-ghost" :style="cvGhostStyle">
        <span class="cv-label"><AppIcon name="palette" /> {{ cvGhost.name }}</span>
        <span class="cv-count">{{ cvGhost.count }}</span>
      </div>
    </Teleport>
    <!-- 画布列表右键菜单 -->
    <Teleport to="body">
      <div v-if="cvCtxMenu.show" class="ctx-menu"
           :style="{ left: cvCtxMenu.x + 'px', top: cvCtxMenu.y + 'px' }"
           @click.stop>
        <button type="button" @click="renameId = cvCtxMenu.id; renameVal = canvases.list.find(c => c.id === cvCtxMenu.id)?.name || ''; closeCvCtx()">重命名</button>
        <button type="button" v-if="cvCtxMenu.id != null && canvases.list.length > 1"
                @click="deleteCanvas(cvCtxMenu.id)">删除此画布</button>
      </div>
    </Teleport>
    <div class="divider" :class="{ enabled: !canvasesCollapsed, dragging: cvResizing }"
         @mousedown="onDividerDown" @dblclick="onDividerDblClick"
         :title="canvasesCollapsed ? '展开画布列表后可上下拖动调节高度' : '上下拖动调节画布列表高度（双击恢复默认）'"></div>
    <!-- 对话 -->
    <div class="chat-pane" ref="chatPaneEl">
      <div class="chat-header">
        <div class="section-title conv-title">
          <button class="collapse-btn" type="button"
                  @click.stop="convsCollapsed = !convsCollapsed"
                  :title="convsCollapsed ? '展开对话记录（覆盖在画布上）' : '折叠对话记录'">
            {{ convsCollapsed ? '▸' : '▾' }}
          </button>
          <span class="conv-title-text">对话</span>
          <span class="conv-count">{{ convs.list.length }}</span>
          <span class="conv-name-title" :title="conv ? convDisplayName(conv) : ''">{{ conv ? convDisplayName(conv) : '' }}</span>
          <span class="flex-spacer"></span>
          <div class="new-conv-bar">
            <button class="btn sm ghost" type="button" @click="newConv()" title="新建对话（记录本画布的用户与智能体消息）">＋ 新建</button>
          </div>
        </div>
      </div>
      <!-- 对话列表：固定定位的浮层，覆盖在画布区域，不压缩对话区高度 -->
      <Teleport to="body">
        <div v-if="isHomeRoute && !convsCollapsed" class="conv-float glass" :class="{ attached: convFloatAttached }" :style="convFloatStyle" @click.stop>
          <div class="conv-float-head">
            <span class="conv-title-text">对话记录</span>
            <span class="conv-count">{{ convs.list.length }}</span>
            <button class="sort-btn" type="button"
                    @click.stop="convDesc = !convDesc"
                    :title="convDesc ? '当前：新在上。点击切换为顺序（旧在上）' : '当前：旧在上。点击切换为倒序（新在上）'">
              {{ convDesc ? '↓' : '↑' }}
            </button>
            <span class="flex-spacer"></span>
            <button class="collapse-btn" type="button" @click.stop="convsCollapsed = true" title="折叠"><AppIcon name="x" /></button>
          </div>
          <!-- 分类栏：无分类 / 按集群（画布）/ 按工作区；选择自动记忆 -->
          <div class="conv-group-bar">
            <select class="input conv-group-select" v-model="groupMode" title="对话分类方式（自动记住上次选择）">
              <option value="none">无分类</option>
              <option value="cluster">按集群</option>
              <option value="workspace">按工作区</option>
            </select>
          </div>
          <!-- 多选操作条（仅选择模式出现） -->
          <div class="sel-bar" v-if="selMode" @click.stop>
            <span class="sel-count">已选 {{ selectedIds.length }}</span>
            <button class="btn sm ghost" type="button" @click="selectAll">全选</button>
            <button class="btn sm danger" type="button" :disabled="!selectedIds.length" @click="deleteSelected">删除</button>
            <button class="btn sm ghost" type="button" @click="exitSel">取消</button>
          </div>
          <div class="conv-list-wrap" ref="convListEl" @scroll.passive="onConvListScroll">
            <div class="conv-list">
              <!-- 无分类：平铺 -->
              <template v-if="groupMode === 'none'">
                <div v-for="c in sortedConvs" :key="c.id"
                     :class="['conv-item', { active: conv?.id === c.id, checked: selectedIds.includes(c.id), running: isConvRunning(c.id) }]"
                     @click="selectConv(c.id)"
                     @contextmenu="onConvContext($event, c.id)">
                   <span v-if="selMode" class="chk">{{ selectedIds.includes(c.id) ? '☑' : '☐' }}</span>
                   <span class="seq" title="序号：按活跃度从旧到新，最旧为 1（与排序方向无关）">{{ convSeqOf(c.id) }}</span>
                   <span v-if="isConvRunning(c.id)" class="conv-running" title="正在运行">●</span>
                   <span class="conv-body">
                    <span class="conv-name">{{ convDisplayName(c) }}</span>
                    <span class="conv-time">{{ convTimeLabel(c) }}</span>
                  </span>
                  <span class="del" @click.stop="convs.remove(c.id)">×</span>
                </div>
                <div v-if="!sortedConvs.length" class="empty">暂无对话，点「＋」新建</div>
              </template>
              <!-- 分组：按集群（画布名）/ 按工作区（文件夹名）；条目标注 工作区名 / 画布名；默认折叠、当前对话所在组自动展开；组头点击折叠/展开（手风琴） -->
              <template v-else>
                <div v-for="g in convGroups" :key="g.key" class="conv-group">
                  <div class="conv-group-head" :title="(g.hint || g.title) + (isGroupExpanded(g.key) ? '（点击折叠）' : '（点击展开）')"
                       @click="toggleGroupExpand(g.key)">
                    <span class="conv-group-caret">{{ isGroupExpanded(g.key) ? '▾' : '▸' }}</span>
                     <span class="conv-group-title">{{ g.title }}</span>
                     <span class="conv-group-count">{{ g.convs.length }}</span>
                     <span v-if="isGroupRunning(g)" class="conv-group-running" title="组内有正在运行的对话">●</span>
                    <span class="flex-spacer"></span>
                    <button v-if="g.canCreate" class="conv-group-add" type="button"
                            @click.stop="newConvInGroup(g)" :title="`在「${g.title}」新建对话`">＋</button>
                  </div>
                  <template v-if="isGroupExpanded(g.key)">
                     <div v-for="c in g.convs" :key="c.id"
                          :class="['conv-item', { active: conv?.id === c.id, checked: selectedIds.includes(c.id), running: isConvRunning(c.id) }]"
                          @click="selectConv(c.id)"
                          @contextmenu="onConvContext($event, c.id)">
                       <span v-if="selMode" class="chk">{{ selectedIds.includes(c.id) ? '☑' : '☐' }}</span>
                       <span class="seq" title="序号：按活跃度从旧到新，最旧为 1（与排序方向无关）">{{ convSeqOf(c.id) }}</span>
                       <span v-if="isConvRunning(c.id)" class="conv-running" title="正在运行">●</span>
                       <span class="conv-body">
                        <span class="conv-name">{{ convDisplayName(c) }}</span>
                        <span class="conv-meta">
                          <span class="conv-tag">{{ convGroupTag(c) }}</span>
                          <span class="conv-time">{{ convTimeLabel(c) }}</span>
                        </span>
                      </span>
                      <span class="del" @click.stop="convs.remove(c.id)">×</span>
                    </div>
                  </template>
                </div>
                <div v-if="!convGroups?.length" class="empty">暂无对话</div>
              </template>
            </div>
          </div>
        </div>
      </Teleport>
      <!-- 对话列表右键菜单 -->
      <Teleport to="body">
        <div v-if="ctxMenu.show" class="ctx-menu"
             :style="{ left: ctxMenu.x + 'px', top: ctxMenu.y + 'px' }"
             @click.stop>
          <button type="button" @click="enterSelMode">多选</button>
          <button type="button" @click="selectAll">全选</button>
          <button type="button" v-if="ctxMenu.id != null"
                  @click="convs.remove(ctxMenu.id); closeCtx()">删除此对话</button>
        </div>
      </Teleport>
      <!-- 消息右键菜单 + 文件操作历史还原 -->
      <Teleport to="body">
        <div v-if="msgCtxMenu"
             ref="msgMenuEl"
             class="msg-ctx-menu"
             :style="{ left: msgCtxMenu.x + 'px', top: msgCtxMenu.y + 'px' }"
              @click.stop @mousedown.stop>
          <!-- 复制（所有消息通用） -->
          <div class="msg-ctx-item" @click.stop="copyMessageFromCtx">
            <span class="msg-ctx-icon"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg></span>
            <span>复制</span>
          </div>
          <!-- 修改（仅用户最新一条消息） -->
          <div v-if="msgCtxMenu.role === 'user' && isLastUserMsg(msgCtxMenu.msgIdx)" class="msg-ctx-item" @click.stop="editMessageFromCtx">
            <span class="msg-ctx-icon"><AppIcon name="✏" /></span>
            <span>修改此消息并重新发送</span>
          </div>
          <!-- 删除消息（所有消息通用） -->
          <div class="msg-ctx-item" @click.stop="deleteMessageFromCtx">
            <span class="msg-ctx-icon"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/></svg></span>
            <span>删除此消息</span>
          </div>
          <!-- 撤销（仅用户消息） -->
          <div v-if="msgCtxMenu.role === 'user'" class="msg-ctx-item" @click.stop="undoFromCtx">
            <span class="msg-ctx-icon"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 14L4 9l5-5"/><path d="M4 9h11a5 5 0 0 1 5 5v3"/></svg></span>
            <span>撤销此消息及之后对话（并还原文件）</span>
          </div>
          <!-- 查看文件操作历史（仅用户消息） -->
          <div v-if="msgCtxMenu.role === 'user'" class="msg-ctx-item" @click.stop="openFileOpsFromMsg">
            <span class="msg-ctx-icon"><svg width="14" height="14" viewBox="0 0 24 24" fill="none"><path d="M3 7v12a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2H10l-2-2H5a2 2 0 0 0-2 2z" fill="#fff" stroke="#2E7D8A" stroke-width="1.8" stroke-linejoin="round"/><path d="M3 7a2 2 0 0 1 2-2h3l2 2H3z" fill="#8FC1C1"/></svg></span>
            <span>查看此消息后的文件操作历史</span>
          </div>
        </div>
        <!-- 文件操作历史还原对话框 -->
        <div v-if="fileOpsDlg.open" class="modal-backdrop" @click.self="fileOpsDlg.open = false">
          <div class="modal file-ops-modal" @click.stop>
            <div class="modal-header">
              <span class="modal-title"><AppIcon name="refresh-cw" /> 文件操作历史与还原</span>
              <button class="btn sm ghost" @click="fileOpsDlg.open = false"><AppIcon name="x" /></button>
            </div>
            <div class="modal-sub">
              来源消息：「{{ fileOpsDlg.msgContent || '（空）' }}」 之后智能体对文件的操作
            </div>
            <div class="modal-body">
              <div v-if="fileOpsDlg.loading" class="ops-loading">加载中…</div>
              <div v-else-if="fileOpsDlg.ops.length === 0" class="ops-empty">
                此消息之后没有文件修改操作 ✅
              </div>
              <template v-else>
                <div class="ops-toolbar">
                  <label class="cb">
                    <input type="checkbox"
                           :checked="checkedOps.size === fileOpsDlg.ops.length && fileOpsDlg.ops.length > 0"
                           :indeterminate="checkedOps.size > 0 && checkedOps.size < fileOpsDlg.ops.length"
                           @click.prevent="toggleCheckAll" @change="toggleCheckAll">
                    <span>全选 ({{ checkedOps.size }}/{{ fileOpsDlg.ops.length }})</span>
                  </label>
                  <button class="btn sm danger" :disabled="checkedOps.size === 0" @click="restoreSelected">
                    ↩️ 批量还原选中（倒序撤销）
                  </button>
                </div>
                <div class="ops-list">
                  <div v-for="(op, i) in fileOpsDlg.ops" :key="op.tool_call_id + '-' + i"
                       class="op-row" :class="{ restored: op.restored }">
                    <label class="cb op-cb" @click.stop>
                      <input type="checkbox"
                             :checked="checkedOps.has((op as any)._fullIdx)"
                             :disabled="!!op.restored"
                             @change="toggleCheckOp(i)">
                    </label>
                    <span class="op-ico">{{ op.before_exists ? '📝' : '🆕' }}</span>
                    <span class="op-type">{{ friendlyOp(op.op) }}</span>
                    <span class="op-agent">{{ op.agent_name || '?' }}</span>
                    <span class="op-path" :title="op.path">{{ op.path }}</span>
                    <span class="op-time">{{ op.ts?.slice(11, 19) }}</span>
                    <button v-if="!op.restored" class="btn sm ghost op-restore"
                            :disabled="checkedOps.size > 0"
                            @click="restoreOneOp(i)">↩️还原</button>
                    <span v-else class="op-restored-tag">已还原</span>
                  </div>
                </div>
              </template>
              <div v-if="restoreResult" class="restore-result">{{ restoreResult }}</div>
            </div>
          </div>
        </div>
      </Teleport>
      <!-- 编辑用户消息对话框（修改后撤销本轮并重新发送） -->
      <Teleport to="body">
        <div v-if="editDlg.open" class="modal-backdrop" @click.self="editDlg.open = false">
          <div class="modal edit-msg-modal" @click.stop>
            <div class="modal-header">
              <span class="modal-title"><AppIcon name="pencil" /> 修改消息并重新发送</span>
              <button class="btn sm ghost" @click="editDlg.open = false"><AppIcon name="x" /></button>
            </div>
            <div class="modal-sub">
              保存后将撤销这条用户消息及其后智能体的回复（含还原文件操作），并把新内容重新发送给智能体。
            </div>
            <div class="modal-body">
              <textarea class="input input-ta edit-msg-ta" v-model="editDlg.content" placeholder="输入修改后的内容..."
                        @keydown.ctrl.enter.prevent="confirmEditMessage" @keydown.meta.enter.prevent="confirmEditMessage"></textarea>
            </div>
            <div class="edit-msg-actions">
              <button class="btn ghost" @click="editDlg.open = false">取消</button>
              <button class="btn" @click="confirmEditMessage">修改并重新发送</button>
            </div>
          </div>
        </div>
      </Teleport>
      <!-- 用户头像右键菜单（更换照片） -->
      <Teleport to="body">
        <div v-if="avatarCtxMenu"
             ref="avatarMenuEl"
             class="msg-ctx-menu"
             :style="{ left: avatarCtxMenu.x + 'px', top: avatarCtxMenu.y + 'px' }"
             @click.stop @mousedown.stop>
          <div class="msg-ctx-item" @click.stop="triggerAvatarPhotoUpload">
            <span class="msg-ctx-icon"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><circle cx="12" cy="8" r="3"/><path d="M6 20a6 6 0 0 1 12 0"/></svg></span>
            <span>{{ userAvatarPhoto ? '更换头像照片' : '设置头像照片' }}</span>
          </div>
          <div v-if="userAvatarPhoto" class="msg-ctx-item" @click.stop="resetAvatarPhoto">
            <span class="msg-ctx-icon"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 14L4 9l5-5"/><path d="M4 9h11a5 5 0 0 1 5 5v3"/></svg></span>
            <span>恢复默认头像</span>
          </div>
        </div>
      </Teleport>
      <!-- 对话输入框右键菜单：粘贴 / 复制 / 清空（mousedown.prevent 保证输入框不失焦、选区不丢） -->
      <Teleport to="body">
        <div v-if="inputCtxMenu"
             ref="inputMenuEl"
             class="msg-ctx-menu input-ctx-menu"
             :style="{ left: inputCtxMenu.x + 'px', top: inputCtxMenu.y + 'px' }"
             @click.stop @mousedown.stop>
          <div class="msg-ctx-item" @mousedown.prevent.stop @click.stop="pasteFromInputCtx">
            <span class="msg-ctx-icon"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="4" width="14" height="18" rx="2"/><path d="M9 4V3a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v1"/><path d="M9 12h6"/><path d="M9 16h4"/></svg></span>
            <span>粘贴</span>
            <span class="msg-ctx-kbd">Ctrl+V</span>
          </div>
          <div class="msg-ctx-item" :class="{ 'is-disabled': !inputCtxMenu.hasText }"
               @mousedown.prevent.stop @click.stop="copyFromInputCtx">
            <span class="msg-ctx-icon"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg></span>
            <span>{{ inputCtxMenu.hasSel ? '复制选中内容' : '复制全部内容' }}</span>
            <span class="msg-ctx-kbd">Ctrl+C</span>
          </div>
          <div class="msg-ctx-item" :class="{ 'is-disabled': !inputCtxMenu.hasText }"
               @mousedown.prevent.stop @click.stop="clearFromInputCtx">
            <span class="msg-ctx-icon"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/></svg></span>
            <span>清空输入框</span>
          </div>
        </div>
      </Teleport>
      <!-- 对话滚动区包裹层：让状态提示可固定在对话区顶部中央，不随消息滚动、不产生布局位移 -->
      <div class="chat-scroll-wrap">
      <!-- 消息操作状态提示（复制/删除/撤销的即时反馈）：固定在对话区顶部中央 -->
      <div v-if="msgOpStatus" class="msg-op-status">{{ msgOpStatus }}</div>
      <div class="chat-box" ref="msgBox" :style="{ '--chat-avatar-size': chatAvatarSize + 'px' }" @scroll.passive="onMessagesScroll" @click="onChatBoxClick">
        <div v-if="!conv" class="no-conv">请新建对话</div>
        <!-- ============ 消息列表 ============
             tool_call/tool_result 不单独出块，归属到紧接其前的 assistant；
             连续 a2a 信封合并成一组，默认折叠为一条摘要（两级展开） -->
<template v-for="it in renderItems" :key="itemKey(it)">
          <!-- ===== 用户消息（靠右，作为每轮智能体输出的分界） ===== -->
          <div v-if="it.type === 'user'" class="msg user" @contextmenu.prevent.stop="onMsgContextMenu($event, it.idx)">
            <div class="avatar user-avatar" :style="{ background: userAvatarGradient() }"
                 @contextmenu.prevent.stop="onAvatarContextMenu($event)">
              <img v-if="userAvatarPhoto" class="avatar-photo" :src="userAvatarPhoto" alt="U" />
              <template v-else>U</template>
            </div>
            <div class="bubble markdown user-bubble"><ChatBody :content="trimMsgContent(it.msg.content)" :streaming="isStreamingMsg(it.msg)" :extAPI="extAPI" /></div>

          </div>

          <!-- ===== 历史压缩摘要卡片（会话级，居中）===== -->
          <div v-else-if="it.type === 'ctx-summary'" class="ctx-summary-card">
            <div class="ctx-summary-head" @click="toggleCtxSummary(it.idx)">
              <span class="ctx-summary-ico"><AppIcon name="settings-2" /></span>
              <span class="ctx-summary-title">历史已压缩</span>
              <span v-if="ctxSummaryMeta(it.msg)" class="ctx-summary-meta">{{ ctxSummaryMeta(it.msg) }}</span>
              <span class="ctx-summary-chev">{{ expandedCtxSummary.has(it.idx) ? '▾' : '▸' }}</span>
            </div>
            <div v-if="expandedCtxSummary.has(it.idx)"
                 class="ctx-summary-body markdown" v-html="renderChatMarkdown(it.msg.content || '')"></div>
          </div>

          <!-- ===== 一轮智能体输出（靠左）=====
               以"用户消息"为分界：本轮（两条用户消息之间）的全部智能体连续输出
               （多条 assistant 的思考/正文/工具行/截图 + a2a 信封）按原顺序整合进
               【同一个】自适应"过程框"流式展示（封顶260px）；停止时把末条带正文的 assistant
               提出作为正常气泡，过程框折叠为名称后的 "(>过程)" -->
          <div v-else-if="it.type === 'turn'"
               class="msg assistant turn"
               :class="{ empty: turnEmpty(it), streaming: isTurnActive(it), 'side-r': it.side === 'right' }"
               @contextmenu.prevent.stop="onMsgContextMenu($event, turnLastAssistantIdx(it))">
            <!-- 头像与 col-wrap 同行（像用户消息那样），左右镜像靠 msg 的 flex-direction 切换 -->
            <div class="avatar" :style="{ background: turnAvatarGradient(it) }">{{ turnAvatar(it) }}</div>
            <div class="col-wrap">
              <!-- 名字 + 过程折叠钮 -->
              <div class="head-row">
                <div v-if="turnName(it)" class="who-assistant">{{ turnName(it) }}</div>
                <span v-if="turnElapsedLabel(it)" class="turn-elapsed" :class="{ active: isTurnActive(it) }">{{ turnElapsedLabel(it) }}</span>
                <span v-if="showProcToggle(it)"
                      class="proc-toggle"
                      :class="{ open: isProcessOpen(it) }"
                      @click.stop="toggleProcess(it.start)">{{ isProcessOpen(it) ? '(▾过程)' : '(>过程)' }}</span>
              </div>

              <!-- a2a-plain：发给当前选中智能体的信封，直接以消息泡泡显示文字内容（独立于过程框） -->
              <template v-for="ch in compactTurnChildren(it.children).filter((c: any) => c.kind === 'a2a-plain')" :key="'plain-' + ch.idx">
                <div class="a2a-plain-wrap">
                  <div v-if="extractEnvelopeText(ch.msg.envelope)"
                       class="bubble markdown"
                       v-html="renderChatMarkdown(trimMsgContent(extractEnvelopeText(ch.msg.envelope)))" />
                  <template v-for="(p, pi) in (ch.msg.envelope?.parts || []).filter((pp: any) => pp.type === 'artifact')" :key="'art-' + pi">
                    <details class="tc-body" open>
                      <summary><AppIcon name="paperclip" /> {{ p.name }}（{{ p.mime_type }}）</summary>
                      <pre>{{ p.content }}</pre>
                    </details>
                  </template>
                </div>
              </template>

              <!-- 上限/中止提醒：独立可见气泡，不进过程框、不作为最终正文 -->
              <template v-for="ch in compactTurnChildren(it.children).filter((c: any) => c.kind === 'notice')" :key="'notice-' + ch.idx">
                <div class="notice-wrap">
                  <div class="bubble notice-bubble">
                    <span class="notice-ico">⚠️</span>
                    <span class="notice-text"><ChatBody :content="trimMsgContent(ch.msg.content)" :streaming="false" :extAPI="extAPI" /></span>
                  </div>
                </div>
              </template>

              <!-- 过程框：高度随内容自适应（封顶 260px）+ 内部滚动，整合本段全部智能体输出（顺序保持）；
                   展开时位于折叠钮下方、最终正文气泡上方 -->
              <div v-if="showProcessWindow(it)" class="process-window">
                <div class="process-body"
                     :ref="(el) => onProcessBox(it.start, el as HTMLElement | null)"
                     @scroll.passive="onProcessScroll(it.start, $event)">
                  <template v-for="ch in compactTurnChildren(it.children).filter((c: any) => c.kind !== 'a2a-plain' && c.kind !== 'notice')" :key="ch.kind === 'a2a' ? ch.key : ('a-' + ch.idx)">

                    <!-- a2a 信封组：保留原两级折叠样式，作为本轮过程的一部分按顺序展示 -->
                    <div v-if="ch.kind === 'a2a'" class="a2a-group-wrap">
                      <!-- 多条时的组摘要头 -->
                      <div v-if="ch.items.length > 1" class="tool-card a2a a2a-group" :class="{ open: isA2aGroupOpen(ch.key) }">
                        <div class="tc-header a2a-toggle" @click="toggleA2aGroup(ch.key, $event)">
                          <span class="tc-ico"><AppIcon name="handshake" /></span>
                          <span class="tc-name">连续信封 ×{{ ch.items.length }}</span>
                          <span class="a2a-route">{{ ch.latest?.from?.name }} → {{ ch.latest?.to?.name }}</span>
                          <span class="tg-chev">{{ isA2aGroupOpen(ch.key) ? '▾' : '▸' }}</span>
                        </div>
                      </div>
                      <!-- 信封卡片列表：单条直接显示；多条需一级展开 -->
                      <div v-if="ch.items.length === 1 || isA2aGroupOpen(ch.key)" class="a2a-group-body" :class="{ single: ch.items.length === 1 }">
                        <div v-for="sub in ch.items" :key="sub.idx" class="tool-card a2a">
                          <div class="tc-header a2a-toggle" @click="toggleA2a(sub.idx, $event)">
                            <span class="tc-ico">{{ ch.items.length > 1 ? '✉️' : '🤝' }}</span>
                            <span class="tc-name">{{ kindLabel(sub.msg.envelope?.kind) }}</span>
                            <span class="a2a-route">{{ sub.msg.envelope?.from?.name }} → {{ sub.msg.envelope?.to?.name }}</span>
                            <span class="tc-id">{{ sub.msg.envelope?.task?.state }}</span>
                            <span class="tg-chev">{{ expandedA2a.has(sub.idx) ? '▾' : '▸' }}</span>
                          </div>
                          <div v-if="expandedA2a.has(sub.idx)" class="a2a-body">
                            <div class="a2a-meta">
                              <span class="a2a-chip">{{ sub.msg.envelope?.task_id }}</span>
                              <span class="a2a-chip dim">{{ sub.msg.envelope?.message_id }}</span>
                            </div>
                            <template v-for="(p, pi) in sub.msg.envelope?.parts || []" :key="pi">
                              <div v-if="p.type === 'text'" class="a2a-text">{{ p.text }}</div>
                              <details v-else-if="p.type === 'artifact'" class="tc-body" open>
                                <summary><AppIcon name="paperclip" /> {{ p.name }}（{{ p.mime_type }}）</summary>
                                <pre>{{ p.content }}</pre>
                              </details>
                            </template>
                          </div>
                        </div>
                      </div>
                    </div>

                    <!-- assistant 子块（思考 / 正文 / 截图 / 工具行，原样式与顺序不变） -->
                    <template v-else>
                      <!-- 接力切换发言者时，在窗口内标注当前智能体名 -->
                      <div v-if="childAgentLabel(ch, it)" class="child-agent-label">{{ childAgentLabel(ch, it) }}</div>

                      <!-- 连续思考折叠组（与工具行同一套逻辑）：仅在组头位置渲染一次。
                           折叠态一行摘要；展开后单段直接铺全文，多段逐条 pill 再点开全文 -->
                      <template v-if="(ch.msg.reasoning || '').trim() && isThinkHead(it, ch.idx)">
                        <template v-for="g in [thinkGroupOf(it, ch.idx)]" :key="(g && g.key) || ('tg-' + ch.idx)">
                          <div v-if="g" class="think-row">
                            <div class="think-summary"
                                 :class="{ open: thinkGroupIsOpen(g), running: thinkGroupStreaming(g) }"
                                 @click.stop="toggleThinkGroup(g, $event)"
                                 :title="thinkGroupIsOpen(g) ? '点击收起思考过程' : '点击展开思考过程'">
                              <span class="think-ico"><AppIcon name="brain" /></span>
                              <span class="think-name">
                                <template v-if="thinkGroupStreaming(g)">{{ cyclicWindow(stripContinueTag(thinkGroupLatest(g)?.reasoning || ''), 70) }}</template>
                                <template v-else>思考</template>
                              </span>
                              <span v-if="g.items.length > 1" class="think-count">共 {{ g.items.length }} 段</span>
                              <span v-if="thinkGroupStreaming(g)" class="think-cursor">▌</span>
                              <span class="think-chev">{{ thinkGroupIsOpen(g) ? '▾' : '▸' }}</span>
                            </div>

                            <!-- 单段：展开即全文 -->
                            <div v-if="thinkGroupIsOpen(g) && g.items.length === 1" class="think-full"
                                 @dblclick.stop="toggleThinkGroup(g)" title="双击收起思考过程">
                              <pre class="think-full-text">{{ stripContinueTag(g.items[0].msg.reasoning) }}</pre>
                            </div>
                            <!-- 多段：逐条 pill，点击单条再展开全文 -->
                            <div v-else-if="thinkGroupIsOpen(g)" class="think-items">
                              <div v-for="(ti, tii) in g.items" :key="'tgi-' + ti.idx" class="think-item">
                                <div class="think-pill"
                                     :class="{ expanded: thinkIsOpen(ti.idx), running: isStreamingMsg(ti.msg) }"
                                     @click.stop="toggleThink(ti.idx, $event)"
                                     :title="thinkIsOpen(ti.idx) ? '点击收起思考全文' : '点击展开思考全文'">
                                  <span class="think-ico"><AppIcon name="brain" /></span>
                                  <span class="think-pill-name">{{ tii + 1 }}. {{ thinkBrief(ti.msg.reasoning) }}</span>
                                  <span class="think-chev">{{ thinkIsOpen(ti.idx) ? '▾' : '▸' }}</span>
                                </div>
                                <div v-if="thinkIsOpen(ti.idx)" class="think-full"
                                     @dblclick.stop="toggleThink(ti.idx)" title="双击收起思考过程">
                                  <pre class="think-full-text">{{ stripContinueTag(ti.msg.reasoning) }}</pre>
                                </div>
                              </div>
                            </div>
                          </div>
                        </template>
                      </template>

                      <!-- 流式正文（仅流式中，带光标）—— 始终在过程框内流式显示 -->
                      <div v-if="isStreamingMsg(ch.msg) && trimMsgContent(ch.msg.content)" class="bubble markdown"><ChatBody :content="trimMsgContent(ch.msg.content)" :streaming="true" :extAPI="extAPI" /></div>
                      <div v-else-if="isStreamingMsg(ch.msg) && !hasTools(ch.idx) && !(ch.msg.reasoning || '').trim() && ch.idx === turnLastAssistantIdx(it)" class="bubble streaming-placeholder">
                        <span class="stream-cursor">▌</span>
                      </div>
                      <!-- 非末条正文（停止后留在过程框里，未被提出） -->
                      <div v-else-if="!isStreamingMsg(ch.msg) && !isPromotedMessage(ch.idx) && trimMsgContent(ch.msg.content)" class="bubble markdown"><ChatBody :content="trimMsgContent(ch.msg.content)" :streaming="false" :extAPI="extAPI" /></div>

                      <!-- 工具返回图片缩略图：覆盖本地生图（sd_webui）、浏览器截图（browser_control）、
                           桌面截图（desktop_control）、网络下载图片等所有能返回图片的插件/技能。
                           data_url 直接嵌 <img>，file 路径走 /api/fs/image 按需加载。
                           点击放大查看（复用灯箱） -->
                      <div v-if="imageRefsOfAssistant(ch.idx).length" class="share-shots">
                        <div v-for="(ref, si) in imageRefsOfAssistant(ch.idx)" :key="si" class="share-shot">
                          <img :src="resolveImgSrc(ref)" :alt="'tool result image ' + (si + 1)" loading="lazy"
                               class="share-shot-img"
                               @click.stop="(e: MouseEvent) => openLightbox(resolveImgSrc(ref), e)" />
                        </div>
                      </div>

                      <!-- 工具调用行：只在有真实 tool_call 时出现，汇总 pill + 可展开历史清单（保持原有样式与顺序） -->
                      <div v-if="hasTools(ch.idx)" class="tool-row">
                        <div class="tr-summary"
                             :class="{ open: toolBarIsOpen(ch.idx), running: latestToolInfo(ch.idx)?.running }"
                             @click="toggleToolBar(ch.idx, $event)">
                          <span class="tr-icon" :class="{ spinning: latestToolInfo(ch.idx)?.running }">{{ latestToolInfo(ch.idx)?.running ? '⟳' : '✓' }}</span>
                          <span class="tr-summary-name">{{ latestToolInfo(ch.idx)?.name }}<template v-if="latestToolInfo(ch.idx)?.fileName"> <span class="tr-filename">（{{ formatFilePath(latestToolInfo(ch.idx)?.fileName || '', 'summary') }}）</span></template></span>
                          <span class="tr-count" v-if="latestToolInfo(ch.idx)?.total && latestToolInfo(ch.idx)!.total! > 1">共 {{ latestToolInfo(ch.idx)?.total }} 个工具</span>
                          <span class="tr-chev">{{ toolBarIsOpen(ch.idx) ? '▾' : '▸' }}</span>
                        </div>
                        <div v-if="toolBarIsOpen(ch.idx)" class="tr-items">
                          <div v-for="(t, toolIndex) in toolsOfAssistant(ch.idx).filter(t => t.role === 'tool_call')" :key="t.tool_call_id || ('tc-' + ch.idx + '-' + t.name)" class="tr-item">
                            <div class="tr-pill"
                                 :class="{ running: toolIsRunning(t), expanded: toolDetailIsOpen(ch.idx, t.tool_call_id) }"
                                 @click="toggleToolDetail(ch.idx, t.tool_call_id, $event)">
                              <span class="tr-icon" :class="{ spinning: toolIsRunning(t) }">{{ toolIsRunning(t) ? '⟳' : '✓' }}</span>
                              <span class="tr-name">
                                <template v-if="latestToolInfo(ch.idx)?.total && (latestToolInfo(ch.idx)?.total ?? 0) > 1">
                                  {{ toolIndex + 1 }}. 
                                </template>
                                {{ toolLabel(t.name, t.args) }}<template v-if="toolFileNameOf(t)"> <span class="tr-filename-mini">（{{ formatFilePath(toolFileNameOf(t), 'detail') }}）</span></template>
                              </span>
                              <span class="tr-toggle">{{ toolDetailIsOpen(ch.idx, t.tool_call_id) ? '▾' : '▸' }}</span>
                            </div>
                            <div v-if="toolDetailIsOpen(ch.idx, t.tool_call_id)" class="tr-detail"
                                 @dblclick.stop="toggleToolDetail(ch.idx, t.tool_call_id)"
                                 title="双击收起工具详情">
                              <div class="tr-block">
                                <div class="tr-block-title">参数</div>
                                <!-- 虚拟 pill（参数流式中）：直接流式打印累计的原始 JSON 片段（打字机效果） -->
                                <pre v-if="t.tool_call_id === '_virtual_running' && speakingTool?.streamingArgs" class="tr-streaming-args" @scroll.passive="onStreamingArgsScroll">{{ speakingTool.streamingArgs }}</pre>
                                <div v-else-if="t.tool_call_id === '_virtual_running'" class="tr-arg-streaming"><span class="ti-spinner"></span>参数流式中…</div>
                                <pre v-else-if="prettyArgs(t.args) && prettyArgs(t.args) !== '{}'">{{ prettyArgs(t.args) }}</pre>
                                <pre v-else>{{ prettyArgs(t.args) || '（无参数）' }}</pre>
                              </div>
                              <!-- 子智能体过程框（agent.spawn 专用）：实时/历史显示子智能体运行事件 -->
                              <div v-if="subProcessOf(t).length" class="tr-block sub-proc-block">
                                <div class="tr-block-title"><AppIcon name="egg" /> {{ subProcessTitle(t) }}</div>
                                <div class="sub-proc"
                                     :ref="(el) => onSubProcBox(el as HTMLElement | null)"
                                     @scroll.passive="onSubProcScroll($event)">
                                  <div v-for="(ev, si) in subProcessOf(t)" :key="si" class="sp-item" :class="'sp-' + ev.t">
                                    <template v-if="ev.t === 'round'"><span class="sp-round"><AppIcon name="chevron-right" /></span><span class="sp-txt">第 {{ ev.n }}/{{ ev.of }} 轮</span></template>
                                    <template v-else-if="ev.t === 'call'">
                                      <span class="sp-ico" :class="{ spinning: subCallRunning(t, si) }"><AppIcon name="wrench" /></span>
                                      <span class="sp-txt">{{ toolLabel(ev.name) }}</span>
                                      <pre v-if="ev.args_preview" class="sp-args">{{ ev.args_preview }}</pre>
                                    </template>
                                    <template v-else-if="ev.t === 'done'">
                                      <span class="sp-ok" :class="{ err: !ev.ok }">{{ ev.ok ? '✓' : '✗' }}</span>
                                      <span class="sp-txt">{{ toolLabel(ev.name) }}</span>
                                      <pre v-if="ev.preview" class="sp-args">{{ ev.preview }}</pre>
                                    </template>
                                    <template v-else-if="ev.t === 'text'">
                                      <span class="sp-ico"><AppIcon name="message-square" /></span><span class="sp-round">第 {{ ev.round }} 轮输出</span>
                                      <pre class="sp-text">{{ ev.text }}</pre>
                                    </template>
                                    <template v-else-if="ev.t === 'note'"><span class="sp-ico"><AppIcon name="alert-triangle" /></span><span class="sp-txt">{{ ev.text }}</span></template>
                                  </div>
                                  <div v-if="toolIsRunning(t)" class="sp-item sp-running"><span class="ti-spinner"></span><span>子智能体运行中…</span></div>
                                </div>
                              </div>
                              <template v-for="res in toolsOfAssistant(ch.idx).filter(x => x.role === 'tool_result' && x.tool_call_id === t.tool_call_id)" :key="res.tool_call_id + '-r'">
                                <div class="tr-block"><div class="tr-block-title"><AppIcon name="clipboard-paste" /> 结果</div><pre>{{ prettyResult(res.result) }}</pre></div>
                              </template>
                              <div v-if="toolIsRunning(t)" class="tr-block running">
                                <span class="ti-spinner"></span><span>执行中…{{ speakingTool?.phase === 'args' ? '（参数流式中）' : '' }}</span>
                              </div>
                            </div>
                          </div>
                        </div>
                      </div>
                    </template>

                  </template>
                </div>
              </div>

              <!-- 提出来：本轮末条带正文的 assistant（停止后）作为正常气泡原样渲染 -->
              <div v-if="turnPromotedMsg(it)" class="bubble markdown promoted-bubble"><ChatBody :content="trimMsgContent(turnPromotedMsg(it).content)" :streaming="isStreamingMsg(turnPromotedMsg(it))" :extAPI="extAPI" /></div>
            </div>
          </div>
        </template>
      </div>
      <!-- 悬浮回到底部按钮：距底部较远时出现；position: absolute 悬浮在 chat-box 上、chat-input 上方 -->
      <button v-if="showScrollTopBtn" type="button" class="scroll-bottom-btn" title="回到底部 (End)"
              :style="{ bottom: (wfState ? wfDockH + 16 : 10) + 'px' }"
              @click="stickBottom = true; scrollToBottom()">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14"/><path d="m19 12-7 7-7-7"/></svg>
      </button>

      <!-- ============ 工作流状态卡片 ============
           悬浮在对话区底部、输入区之上（本层与 composer 不是同一个容器）；
           v-if 用 wfState：智能体在本次会话里真正跑过工作流才出现。
           默认自动执行不显示按钮；仅 plan 的 AWAIT_CONFIRM 出现确认区。 -->
      <div v-if="wfState" ref="wfDockEl" class="wf-dock" :class="{ 'is-wait': wfNeedConfirm, 'is-mini': wfCollapsed }"
           :style="{ '--wf-rgb': wfMeta.rgb }">
        <!-- 折叠态：靠左的小标志 -->
        <button v-if="wfCollapsed" type="button" class="wf-mini" :title="wfMiniTitle" @click="toggleWfCollapsed">
          <span class="wf-mini-ico">{{ wfMeta.letter }}</span>
          <span class="wf-mini-txt">{{ wfNeedConfirm ? '待确认' : wfStageText }}</span>
          <span class="wf-mini-bar"><i :style="{ width: wfProgress.pct + '%' }"></i></span>
        </button>

        <div v-else class="wf-card">
          <div class="wf-top">
            <span class="wf-mode"><b>{{ wfMeta.letter }}</b>{{ wfMeta.name }}</span>
            <span class="wf-stage">{{ wfStageText }}</span>
            <span class="wf-tag" :class="{ wait: wfNeedConfirm, done: wfIsDone }">
              <i></i>{{ wfNeedConfirm ? '已暂停' : wfIsDone ? '已完成' : '自动执行' }}
            </span>
            <span class="wf-metric">{{ wfProgress.main }}</span>
            <button type="button" class="wf-fold" title="折叠为小标志" @click="toggleWfCollapsed">−</button>
          </div>
          <div class="wf-bar"><i :style="{ width: wfProgress.pct + '%' }"></i></div>
          <div class="wf-now">{{ wfNowText }}</div>

          <!-- 具体内容：计划正文与任务 / 规格与验收 / 目标与成功标准 -->
          <div class="wf-content">
            <template v-if="wfMode === 'plan'">
              <div class="wf-lab">计划正文</div>
              <div class="wf-text">{{ wfState.plan_text }}</div>
              <div class="wf-lab">任务清单 <span>{{ wfProgress.done }}/{{ wfProgress.total }}</span></div>
              <div v-for="(t, i) in wfPlanTasks" :key="'pt' + i" class="wf-task" :class="t.state">
                <i></i><span>{{ t.text }}</span>
              </div>
            </template>

            <template v-else-if="wfMode === 'spec'">
              <div class="wf-lab">规格</div>
              <div class="wf-text">{{ wfSpecBrief }}</div>
              <div class="wf-lab">任务</div>
              <div v-for="(t, i) in wfSpecTasks" :key="'st' + i" class="wf-task" :class="t.state">
                <i></i><span>{{ t.text }}</span>
              </div>
              <div class="wf-lab">验收清单 <span>{{ wfProgress.done }}/{{ wfProgress.total }}</span></div>
              <div v-for="(c, i) in wfChecklist" :key="'ck' + i" class="wf-check" :class="{ pass: c.pass }">
                <i></i><span>{{ c.text }}</span><em>{{ c.pass ? '通过' : '待验证' }}</em>
              </div>
            </template>

            <template v-else>
              <div class="wf-lab">目标</div>
              <div class="wf-text">{{ wfState.objective }}</div>
              <div class="wf-lab">成功标准 <span>阈值 {{ Number(wfState.threshold || 0.8).toFixed(2) }}</span></div>
              <div v-for="(c, i) in wfCriteria" :key="'gc' + i" class="wf-crit">
                <i></i><span>{{ c }}</span>
              </div>
              <div v-if="wfState.last_gaps" class="wf-gap">缺口：{{ wfState.last_gaps }}</div>
            </template>
          </div>

          <!-- 确认区：只在智能体明确需要用户决定时出现；按钮 = 用户的反馈 -->
          <div v-if="wfNeedConfirm" class="wf-confirm">
            <div class="wf-q">{{ wfConfirmQ }}</div>
            <div class="wf-btns">
              <button type="button" class="wf-btn primary" :disabled="convs.streaming" @click="wfConfirmYes">同意，开始执行</button>
              <button type="button" class="wf-btn" @click="wfConfirmAdjust">先调整计划</button>
            </div>
          </div>
        </div>
      </div>
      </div>

      <!-- 图片浮窗：8 方向边界改大小，滚轮只缩放图片不动窗口 -->
      <Teleport to="body">
        <div v-if="lightboxOpen && lightboxSrc"
             class="lb-float"
             :style="{ left: lightboxX + 'px', top: lightboxY + 'px', width: lightboxW + 'px', height: lightboxH + 'px' }">
          <div class="lb-titlebar" @mousedown="onLbDragStart">
            <span class="lb-titlebar-icon"><AppIcon name="image" /></span>
            <span class="lb-titlebar-text"><span class="lb-titlebar-name" :title="lightboxFilePath || lightboxTitle">{{ lightboxTitle }}</span> <span class="lb-zoom-pct">{{ Math.round(lbScale * 100) }}%</span></span>
            <button v-if="lightboxFilePath" class="lb-reveal" type="button" @mousedown.stop @click.stop="revealLightboxFile" title="打开文件位置"><AppIcon name="folder-open" /></button>
            <button class="lb-close" type="button" @mousedown.stop @click.stop="closeLightbox" title="关闭 (Esc)"><AppIcon name="x" /></button>
          </div>
          <div class="lb-body" ref="lbBodyRef"
               @wheel="onLbWheel" @mousedown="onLbPanStart" @dblclick="onLbBodyDblClick"
               title="滚轮缩放（鼠标为锚）；按住左键拖拽平移图片；双击自适应窗口">
            <img :src="lightboxSrc" alt="image preview" class="lb-img"
                 :style="{ transform: lbImgTransform }"
                 @load="onLightboxImgLoad" draggable="false" />
          </div>
          <!-- 八方向 resize handles -->
          <div class="lb-edge lb-n"  @mousedown.stop="onLbResizeStart($event, 'n')"  title="上"></div>
          <div class="lb-edge lb-s"  @mousedown.stop="onLbResizeStart($event, 's')"  title="下"></div>
          <div class="lb-edge lb-e"  @mousedown.stop="onLbResizeStart($event, 'e')"  title="右"></div>
          <div class="lb-edge lb-w"  @mousedown.stop="onLbResizeStart($event, 'w')"  title="左"></div>
          <div class="lb-corner lb-nw" @mousedown.stop="onLbResizeStart($event, 'nw')" title="左上"></div>
          <div class="lb-corner lb-ne" @mousedown.stop="onLbResizeStart($event, 'ne')" title="右上"></div>
          <div class="lb-corner lb-sw" @mousedown.stop="onLbResizeStart($event, 'sw')" title="左下"></div>
          <div class="lb-corner lb-se" @mousedown.stop="onLbResizeStart($event, 'se')" title="右下"></div>
        </div>
      </Teleport>

      <!-- 聊天附件文件预览器（复用已有 FileViewer 组件） -->
      <FileViewer :canvas-id="chatViewerCanvasId" :file="chatViewerFile" @close="closeChatViewer" />

      <div class="chat-input" :class="{ 'drop-hover': chatDropHover }"
           @dragenter.prevent="onChatDragEnter" @dragover.prevent
           @dragleave.prevent="onChatDragLeave" @drop.prevent="onChatDrop">
        <div class="row1">
          <div class="agent-dd">
            <button type="button" class="agent-dd-trigger" ref="agentTriggerEl" @click.stop="toggleAgentDd"
                    :title="currentAgentName()">
              <span class="dd-icon"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9.5 2A2.5 2.5 0 0 1 12 4.5v15a2.5 2.5 0 0 1-4.96.44 2.5 2.5 0 0 1-2.96-3.08 3 3 0 0 1-.34-5.58 2.5 2.5 0 0 1 1.32-4.24 2.5 2.5 0 0 1 1.98-3A2.5 2.5 0 0 1 9.5 2Z"/><path d="M14.5 2A2.5 2.5 0 0 0 12 4.5v15a2.5 2.5 0 0 0 4.96.44 2.5 2.5 0 0 0 2.96-3.08 3 3 0 0 0 .34-5.58 2.5 2.5 0 0 0-1.32-4.24 2.5 2.5 0 0 0-1.98-3A2.5 2.5 0 0 0 14.5 2Z"/></svg></span>
              <span class="dd-name">{{ currentAgentName() }}</span>
              <span class="dd-chev" :class="{ open: agentDdOpen }">▾</span>
            </button>
            <Teleport to="body">
              <div v-if="agentDdOpen" class="agent-dd-pop" ref="ddPopEl" :style="ddPosStyle" @click.stop>
                <div class="dd-cols-wrap" ref="ddScrollEl"
                     @scroll.passive="onDdScroll"
                     @wheel="onDdWheel">
                  <div class="dd-col" v-for="col in agentGroupsByColumn" :key="col.id">
                    <div class="dd-col-head">
                      <span class="dd-col-name">{{ col.name }}</span>
                      <span class="dd-col-count">{{ col.agents.length }}</span>
                    </div>
                    <div class="dd-col-list">
                      <div v-for="a in col.agents" :key="a.id"
                            class="dd-item"
                            :class="{ active: currentAgentId === a.id }"
                            @click="selectAgent(a.id)"
                            @contextmenu.prevent.stop="onDdAgentCtx($event, a)"
                            :title="a.name">
                        <span class="dd-item-dot"></span>
                        <span class="dd-item-name">{{ a.name }}</span>
                      </div>
                      <div v-if="!col.agents.length" class="dd-empty">—</div>
                    </div>
                  </div>
                </div>
                <div v-if="ddNeedsSlider" class="dd-slider">
                  <div class="dd-track" @mousedown="onTrackDown">
                    <div class="dd-thumb" :style="ddThumbStyle"
                         @mousedown.stop="onThumbDown"></div>
                  </div>
                </div>
              </div>
            </Teleport>
            <!-- 下拉框智能体右键菜单（Teleport 到 body，fixed 定位；与智能体列表右键同构） -->
            <Teleport to="body">
              <div v-if="ddCtx" ref="ddCtxEl" class="dd-agent-ctx glass"
                   :style="{ left: ddCtx.x + 'px', top: ddCtx.y + 'px' }"
                   @click.stop @contextmenu.prevent.stop>
                <div class="dd-ctx-title">{{ ddCtx.a.name }}</div>
                <div class="dd-ctx-item" @click="ddCtxEdit"><AppIcon name="pencil" /> 编辑</div>
                <div class="dd-ctx-item danger" @click="ddCtxDelete"><AppIcon name="trash-2" /> 删除</div>
                <div class="dd-ctx-sep"></div>
                <div class="dd-ctx-sub">归纳到分组</div>
                <div class="dd-ctx-item" @click="ddCtxNewGroupAndAssign">➕ 新建组…</div>
                <div class="dd-ctx-item" @click="ddCtxAssign(null)">
                  未分组<span v-if="ddCtx.a.group_id == null" class="dd-ctx-cur"><AppIcon name="circle-check" /></span>
                </div>
                <div class="dd-ctx-item" v-for="g in agents.groups" :key="g.id" @click="ddCtxAssign(g.id)">
                  {{ g.name }}<span v-if="ddCtx.a.group_id === g.id" class="dd-ctx-cur"><AppIcon name="circle-check" /></span>
                </div>
              </div>
            </Teleport>
            <AgentEditDialog v-if="ddEditing" :agent="ddEditing" @close="ddEditing = null" />
          </div>
          <!-- 模型快速切换下拉（接口 + 具体模型，作用于当前选中智能体） -->
          <div class="model-dd">
            <button type="button" class="agent-dd-trigger model-dd-trigger" ref="modelTriggerEl"
                    :disabled="!currentAgent"
                    :title="currentAgent ? '切换当前智能体使用的模型' : '请先选择智能体'"
                    @click.stop="toggleModelDd">
              <span class="dd-icon"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 2v6"/><path d="M15 2v6"/><path d="M6 8h12"/><path d="M19 12v2a7 7 0 0 1-14 0v-2"/><rect x="12" y="14" width="4" height="8" rx="1"/></svg></span>
              <span class="dd-name">{{ currentModelLabel() }}</span>
              <span class="dd-chev" :class="{ open: modelDdOpen }">▾</span>
            </button>
            <Teleport to="body">
              <div v-if="modelDdOpen" class="agent-dd-pop model-dd-pop" ref="modelPopEl" :style="modelPosStyle" @click.stop>
                <div v-if="!models.list.length" class="dd-empty">暂无模型接口，请到「设置」页配置</div>
                <div v-else class="model-iface-list">
                  <template v-for="mi in models.list" :key="mi.id">
                    <div class="model-iface-head">
                      <span class="model-iface-name" :title="mi.name">{{ mi.name }}</span>
                      <span v-if="isDefaultIface(mi.id)" class="model-default-tag" title="默认接口：未指定接口的智能体使用它">默认</span>
                      <span class="dd-col-count">{{ ifaceModelList(mi).length }}</span>
                    </div>
                    <div v-for="mid in ifaceModelList(mi)" :key="mid"
                         class="dd-item model-item" :class="{ active: isModelActive(mi.id, mid) }"
                         @click="selectModel(mi.id, mid)">
                      <span class="dd-item-dot"></span>
                      <span class="dd-item-name">{{ mid }}</span>
                      <span v-if="mi.default_model === mid" class="model-default-tag">默认</span>
                    </div>
                  </template>
                </div>
                <!-- 推理等级选择 -->
                <div v-if="currentAgent && reasoningSupported" class="reasoning-section">
                  <div class="reasoning-head" @click.stop="reasoningDdOpen = !reasoningDdOpen">
                    <span class="reasoning-label">推理等级</span>
                    <span class="reasoning-cur">{{ reasoningLevelLabel(currentAgent?.reasoning_level) }}</span>
                    <span class="dd-chev" :class="{ open: reasoningDdOpen }">▾</span>
                  </div>
                  <div v-if="reasoningDdOpen" class="reasoning-opts">
                    <div v-for="opt in reasoningLevels" :key="opt.value"
                         class="reasoning-opt" :class="{ active: (currentAgent?.reasoning_level || 'off') === opt.value }"
                         @click.stop="selectReasoningLevel(opt.value)">
                      <span class="reasoning-opt-name">{{ opt.label }}</span>
                      <span class="reasoning-opt-desc">{{ opt.desc }}</span>
                      <span v-if="(currentAgent?.reasoning_level || 'off') === opt.value" class="reasoning-check"><AppIcon name="circle-check" /></span>
                    </div>
                  </div>
                </div>
              </div>
            </Teleport>
          </div>
          <!-- 会话工作区下拉：浏览 / 选择记录过的工作区；✕ 移除记录 -->
          <div class="wd-dd">
            <button type="button" class="agent-dd-trigger wd-dd-trigger" ref="wdTriggerEl"
                    :disabled="!conv"
                    :title="shownWorkdir ? '工作区：' + shownWorkdir + (layout.wsVisible ? '（当前打开的工作区面板）' : '') : '设置会话工作区（智能体文件生成目标；未设置时跟随画布/全局默认）'"
                    @click.stop="toggleWdDd">
              <span class="dd-icon"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20h16a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.93a2 2 0 0 1-1.66-.9l-.82-1.2A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13c0 1.1.9 2 2 2Z"/></svg></span>
              <span class="dd-name">{{ shownWorkdir ? (wdBasename(shownWorkdir) || shownWorkdir) : '工作区' }}</span>
              <span class="dd-chev" :class="{ open: wdDdOpen }">▾</span>
            </button>
            <Teleport to="body">
              <div v-if="wdDdOpen" class="agent-dd-pop wd-dd-pop" ref="wdPopEl" :style="wdPosStyle" @click.stop>
                <div v-if="shownWorkdir" class="wd-cur" :title="shownWorkdir">当前：{{ shownWorkdir }}</div>
                <div class="wd-item" :class="{ active: !shownWorkdir }" title="不设置会话级工作区；运行时回退画布工作区或全局默认"
                     @click="selectWorkdir(null)">
                  <span class="dd-item-dot"></span>
                  <span class="wd-item-name">未设置（跟随画布/默认）</span>
                </div>
                <div class="wd-sub">记录过的工作区</div>
                <div v-for="p in wdHistory" :key="p" class="wd-item" :class="{ active: shownWorkdir === p }"
                     :title="p" @click="selectWorkdir(p)">
                  <span class="dd-item-dot"></span>
                  <span class="wd-item-name">{{ wdBasename(p) || p }}</span>
                  <button type="button" class="wd-del" title="移除该工作区记录（不影响会话当前设置）"
                          @click.stop="removeWdRecord(p)"><AppIcon name="x" /></button>
                </div>
                <div v-if="!wdHistory.length" class="dd-empty">暂无记录，点下方「浏览…」添加</div>
                <div class="wd-actions">
                  <div class="wd-browse" @click="browseWdDir"><AppIcon name="folder-open" /> 浏览…</div>
                  <!-- 显示按钮：一键开关工作区浮窗（小窗无浮窗宿主，仅主窗显示；画布未打开时落在原画布区域） -->
                  <button v-if="isHomeRoute" type="button" class="wd-show" :class="{ on: layout.wsVisible }"
                          :title="layout.wsVisible ? '隐藏工作区浮窗' : '显示工作区浮窗（画布未打开时显示在原画布区域）'"
                          @click.stop="toggleWorkspaceOverlay">
                    <AppIcon :name="layout.wsVisible ? 'eye-off' : 'eye'" />
                    <span>{{ layout.wsVisible ? '隐藏' : '显示' }}</span>
                  </button>
                </div>
              </div>
            </Teleport>
          </div>
          <span class="flex-spacer"></span>
        </div>
        <!-- 附件预览区：从电脑拖入的文件（上传中/已就绪/失败） -->
        <div v-if="attachments.length" class="attachments-bar">
          <div v-for="a in attachments" :key="a.id"
               class="att-card" :class="{ error: a.status === 'error', uploading: a.status === 'uploading' }">
            <button type="button" class="att-remove" @click="removeAttachment(a.id)" :title="'移除 ' + a.name"><AppIcon name="x" /></button>
            <!-- 图片：缩略图预览 -->
            <template v-if="isImageFile(a.name)">
              <div class="att-thumb">
                <img v-if="a.previewUrl" :src="a.previewUrl" :alt="a.name" />
                <span v-if="a.status === 'uploading'" class="att-spinner"></span>
                <span v-if="a.status === 'error'" class="att-err-ico"><AppIcon name="alert-triangle" /></span>
              </div>
              <div class="att-info">
                <div class="att-name" :title="a.name">{{ a.name }}</div>
                <div class="att-meta">
                  <span>{{ formatFileSize(a.size) }}</span>
                  <span v-if="a.status === 'uploading'" class="att-loading">上传中…</span>
                  <span v-if="a.status === 'error'" class="att-err-msg">{{ a.errorMsg || '上传失败' }}</span>
                </div>
              </div>
            </template>
            <!-- 非图片：文件卡片（带图标） -->
            <template v-else>
              <div class="att-file-icon">{{ fileIconOf(a.name) }}</div>
              <div class="att-info">
                <div class="att-name" :title="a.name">{{ a.name }}</div>
                <div class="att-meta">
                  <span>{{ formatFileSize(a.size) }}</span>
                  <span v-if="a.status === 'uploading'" class="att-loading">上传中…</span>
                  <span v-if="a.status === 'error'" class="att-err-msg">{{ a.errorMsg || '上传失败' }}</span>
                </div>
              </div>
            </template>
          </div>
        </div>
        <div class="row2">
          <!-- 上下文长度指示：进度条边框，起点从上边中心顺时针走；点击（弹窗确认后）立即压缩 -->
          <div v-if="settings.ctxBadgeEnabled && ctxBadgeText" ref="badgeRef" class="ctx-badge" :class="['lv-' + ctxLevel, { clickable: ctxInfo?.enabled }]" :title="ctxTitle" @click="onCtxBadgeClick">
            <span class="edge edge-top"    :style="edgeStyle?.top"></span>
            <span class="edge edge-right"   :style="edgeStyle?.right"></span>
            <span class="edge edge-bottom"  :style="edgeStyle?.bottom"></span>
            <span class="edge edge-left"    :style="edgeStyle?.left"></span>
            <span class="ctx-text">{{ ctxCompressing ? '压缩中…' : ctxBadgeText }}</span>
          </div>
          <textarea ref="taRef" class="input input-ta" v-model="input" placeholder="输入消息或指令..." @keydown.enter.exact.prevent="send" @focus="canvasesCollapsed = true" @contextmenu.prevent.stop="onInputContextMenu"></textarea>
          <button v-if="settings.asrAvailable && settings.asrEnabled" class="btn voice-btn" :class="{ recording: isRecording }" @click="toggleVoiceInput" :title="isRecording ? '停止同声传译' : '同声传译'" aria-label="语音输入">
            <span class="voice-icon">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" width="18" height="18" aria-hidden="true">
                <rect x="9" y="3" width="6" height="10" rx="3" />
                <path d="M6 11 a6 6 0 0 0 12 0" />
                <line x1="12" y1="17" x2="12" y2="20" />
                <line x1="8" y1="20" x2="16" y2="20" />
              </svg>
            </span>
          </button>
          <button v-if="!currentAgentRunning" class="btn send" @click="send" aria-label="发送消息">发送</button>
          <button v-else class="btn send stop-btn" @click="sendStop" aria-label="停止输出">
            <span class="stop-icon" aria-hidden="true"></span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.right-panel { display: flex; flex-direction: column; overflow: hidden; min-height: 0; }
.canvases-pane { padding: 4px 0; flex-shrink: 0; display: flex; flex-direction: column; min-height: 0; overflow: hidden; }
/* 展开时按记忆高度固定（高度由 style 注入），并留出对话区最低空间 */
.canvases-pane.has-height { max-height: calc(100% - 140px); }
/* 画布标题与对话标题使用完全相同的 padding，确保折叠按钮左右对齐 */
.canvases-pane > .section-title { padding: 6px 8px 4px; gap: 6px; }
.section-title.clickable { cursor: pointer; border-radius: 6px; transition: background .15s; }
.section-title.clickable:hover { background: rgba(var(--surface-rgb), 0.06); }
.section-title .add-canvas-btn { width: 24px; height: 24px; padding: 0; display: inline-flex; align-items: center; justify-content: center; font-size: calc(16px * var(--font-scale)); font-weight: 500; line-height: 1; color: rgb(var(--accent-rgb)); background: rgba(var(--accent-rgb), 0.10); border: 1px solid rgba(var(--accent-rgb), 0.26); border-radius: 7px; cursor: pointer; transition: background .2s ease, border-color .2s ease, color .2s ease; }
.section-title .add-canvas-btn:hover { background: rgba(var(--accent-rgb), 0.20); border-color: rgba(var(--accent-rgb), 0.45); color: var(--accent-light); }
.section-title .add-canvas-btn:active { background: rgba(var(--accent-rgb), 0.28); }
/* 列表区占满画布面板剩余高度，内容超出时独立滚动（高度随拖动改变） */
.cv-list { padding: 2px 4px; flex: 1 1 auto; min-height: 0; overflow-y: auto; }
.cv-item { padding: 6px 10px; border-radius: 8px; font-size: calc(12px * var(--font-scale)); cursor: pointer; display: flex; justify-content: space-between; align-items: center; gap: 6px; position: relative; }
.cv-item:hover { background: rgba(var(--surface-rgb), 0.05); }
.cv-item.active { background: rgba(var(--accent-rgb), 0.15); border: 1px solid rgba(var(--accent-rgb), 0.25); }
.cv-item[draggable="true"] { cursor: grab; }
.cv-item[draggable="true"]:active { cursor: grabbing; }
.cv-item.dragging { background: rgba(var(--accent-rgb), 0.10); outline: 1px dashed rgba(var(--accent-rgb), 0.45); outline-offset: -1px; }
/* 拖拽悬浮卡片：不透明底色 + 高对比文字，避免原生拖影的半透明发灰 */
.cv-drag-ghost {
  position: fixed;
  z-index: 10000;
  pointer-events: none;
  box-sizing: border-box;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 7px 10px;
  border-radius: 8px;
  background: var(--panel-bg);
  border: 1px solid rgba(var(--accent-rgb), 0.55);
  box-shadow: 0 10px 26px rgba(var(--shadow-rgb), 0.38), 0 0 0 3px rgba(var(--accent-rgb), 0.10);
  color: rgb(var(--text-rgb));
  font-size: calc(12px * var(--font-scale));
  font-weight: 600;
  line-height: 1.35;
  opacity: 1;
  transform: translate(-50%, -50%);
}
.cv-drag-ghost .cv-label { flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.cv-drag-ghost .cv-count { flex-shrink: 0; font-size: calc(11px * var(--font-scale)); font-family: Consolas, monospace; padding: 1px 6px; border-radius: 999px; background: rgba(var(--accent2-rgb), 0.16); color: var(--purple-ink); border: 1px solid rgba(var(--accent2-rgb), 0.34); line-height: 1.5; font-weight: 700; }
/* 拖拽落点指示线：上/下各一条高亮边 */
.cv-item.drop-before { box-shadow: 0 -2px 0 0 var(--accent), 0 1px 0 0 rgba(var(--accent-rgb), 0.25); }
.cv-item.drop-after { box-shadow: 0 2px 0 0 var(--accent), 0 -1px 0 0 rgba(var(--accent-rgb), 0.25); }
.cv-item .cv-label { flex: 1; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
.cv-item .cv-label:hover::after { content: ' ✎'; opacity: .35; font-size: calc(11px * var(--font-scale)); }
.cv-item .cv-count { font-size: calc(11px * var(--font-scale)); flex-shrink: 0; font-family: Consolas, monospace; padding: 1px 6px; border-radius: 999px; background: rgba(var(--accent2-rgb), 0.15); color: var(--purple-ink); border: 1px solid rgba(var(--accent2-rgb), 0.3); line-height: 1.5; font-weight: 600; }
.cv-item .cv-running { flex-shrink: 0; font-size: calc(10px * var(--font-scale)); color: #4ade80; line-height: 1; animation: cvPulse 1.2s ease-in-out infinite; }
@keyframes cvPulse { 0%, 100% { opacity: 1; transform: scale(1); } 50% { opacity: .35; transform: scale(.8); } }
.cv-item .del { opacity: 0; font-size: calc(14px * var(--font-scale)); flex-shrink: 0; color: rgba(var(--text-rgb), 0.7); display: inline-flex; align-items: center; justify-content: center; width: 24px; height: 24px; margin: -6px -8px -6px -2px; border-radius: 50%; cursor: pointer; line-height: 1; }
.cv-item:hover .del { opacity: .6; }
.cv-item .del:hover { opacity: 1; color: #ff9090; background: rgba(232, 92, 92, 0.14); }
.cv-rename { width: 100%; font-size: calc(12px * var(--font-scale)); padding: 2px 6px; border-radius: 4px; background: rgba(var(--shadow-rgb), 0.18); border: 1px solid rgba(var(--accent-rgb), 0.4); color: rgb(var(--text-rgb)); }
/* 画布列表 / 对话区 分界线：兼作拖动把手（8px 热区，中间 1px 视觉线） */
.divider {
  height: 8px;
  flex-shrink: 0;
  position: relative;
  display: flex;
  align-items: center;
  margin: 0 10px;
  cursor: default;
}
.divider::before {
  content: '';
  position: absolute;
  left: 0;
  right: 0;
  top: 50%;
  height: 1px;
  transform: translateY(-50%);
  background: rgba(var(--surface-rgb), 0.08);
  transition: background .15s ease, height .15s ease, box-shadow .15s ease;
}
/* 画布列表展开时才可拖动（折叠态只剩标题栏，无需调节） */
.divider.enabled { cursor: row-resize; }
.divider.enabled:hover::before { height: 2px; background: rgba(var(--accent-rgb), 0.45); }
.divider.dragging::before { height: 2px; background: rgba(var(--accent-rgb), 0.8); box-shadow: 0 0 6px rgba(var(--accent-rgb), 0.35); }

.chat-pane { flex: 1; display: flex; flex-direction: column; min-height: 0; position: relative; }
.chat-header { flex-shrink: 0; display: flex; flex-direction: column; min-height: 0; border-bottom: 1px solid rgba(var(--surface-rgb), 0.06); }
/* 对话列表浮层：贴右侧面板左边缘，覆盖在画布区域上，不压缩对话区高度 */
.conv-float {
  position: fixed;
  top: 58px;
  right: 310px;
  /* 250 = Home 布局为浮层预留的整列宽（画布关闭时浮层正好填满该列，右侧紧贴对话区，
     与左边的智能体列表/工作区停靠面板只隔一个 10px 列间距） */
  width: 250px;
  max-height: calc(100vh - 68px);
  z-index: 40;
  display: flex;
  flex-direction: column;
  min-height: 0;
  overflow: hidden;
  border: 1px solid rgba(var(--surface-rgb), 0.1);
  border-radius: 10px;
  box-shadow: 0 8px 24px rgba(var(--shadow-rgb), 0.4);
}
/* 画布打开：抽屉式贴在对话区左缘（右边框去掉、右角直角） */
.conv-float.attached {
  border-right: none;
  border-radius: 10px 0 0 10px;
  box-shadow: -8px 0 24px rgba(var(--shadow-rgb), 0.4);
}
.conv-float-head { flex-shrink: 0; display: flex; justify-content: flex-start; align-items: center; gap: 6px; padding: 8px 8px 4px; min-width: 0; }
.conv-title { justify-content: flex-start !important; gap: 6px; padding: 6px 8px 4px; flex-wrap: nowrap; min-width: 0; flex-shrink: 0; }
.conv-title-text { flex-shrink: 0; }
.flex-spacer { flex: 1; min-width: 0; }
.collapse-btn { flex-shrink: 0; width: 22px; height: 22px; padding: 0; display: inline-flex; align-items: center; justify-content: center; background: transparent; border: 1px solid rgba(var(--surface-rgb), 0.12); border-radius: 6px; color: rgba(var(--text-rgb), 0.7); font-size: calc(11px * var(--font-scale)); cursor: pointer; line-height: 1; }
.collapse-btn:hover { background: rgba(var(--surface-rgb), 0.08); color: rgb(var(--text-rgb)); }
/* 排序方向切换按钮：↓ 新在上（倒序）／↑ 旧在上（顺序） */
.sort-btn { flex-shrink: 0; width: 22px; height: 22px; padding: 0; display: inline-flex; align-items: center; justify-content: center; background: transparent; border: 1px solid rgba(var(--surface-rgb), 0.12); border-radius: 6px; color: var(--accent); font-size: calc(12px * var(--font-scale)); cursor: pointer; line-height: 1; }
.sort-btn:hover { background: rgba(var(--accent-rgb), 0.18); color: #dce8ff; }
/* 分类栏：分类方式下拉框（无分类 / 按集群 / 按工作区），复用全局 select.input 深色主题 */
.conv-group-bar { flex-shrink: 0; padding: 2px 8px 6px; }
.conv-group-select { height: 24px; padding: 0 22px 0 8px; border-radius: 6px; font-size: calc(11px * var(--font-scale)); }
/* 分组头：组名（画布名/工作区文件夹名）+ 数量 + 组内新建；点击折叠/展开（手风琴） */
.conv-group { margin-bottom: 3px; }
.conv-group-head { display: flex; align-items: center; gap: 6px; padding: 5px 10px 3px; min-width: 0; cursor: pointer; user-select: none; border-radius: 6px; }
.conv-group-head:hover { background: rgba(var(--surface-rgb), 0.05); }
.conv-group-caret { flex-shrink: 0; width: 10px; text-align: center; font-size: calc(9px * var(--font-scale)); color: rgba(var(--text-rgb), 0.68); }
.conv-group-title { flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-size: calc(11px * var(--font-scale)); font-weight: 600; color: rgba(var(--text-rgb), 0.7); }
.conv-group-head:hover .conv-group-title { color: rgb(var(--text-rgb)); }
.conv-group-count { flex-shrink: 0; font-family: Consolas, monospace; font-size: calc(10px * var(--font-scale)); opacity: .7; }
.conv-group-running { flex-shrink: 0; font-size: calc(10px * var(--font-scale)); color: #4ade80; line-height: 1; animation: cvPulse 1.2s ease-in-out infinite; }
.conv-group-add { flex-shrink: 0; width: 18px; height: 18px; padding: 0; display: inline-flex; align-items: center; justify-content: center; background: transparent; border: 1px solid rgba(var(--surface-rgb), 0.12); border-radius: 5px; color: var(--accent); font-size: calc(12px * var(--font-scale)); cursor: pointer; line-height: 1; }
.conv-group-add:hover { background: rgba(var(--accent-rgb), 0.18); color: #dce8ff; }
/* 分组模式下会话条目的归属标注（按集群 → 工作区名；按工作区 → 画布名） */
.conv-item .conv-meta { display: flex; align-items: center; gap: 6px; min-width: 0; }
.conv-item .conv-tag { min-width: 0; flex: 0 1 auto; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-size: calc(10px * var(--font-scale)); color: var(--accent); opacity: .7; }
.conv-item .conv-meta .conv-time { flex-shrink: 0; }
.conv-count {
  font-size: calc(11px * var(--font-scale));
  font-family: Consolas, monospace;
  flex-shrink: 0;
  padding: 1px 7px;
  border-radius: 999px;
  background: rgba(var(--accent-rgb), 0.15);
  color: var(--accent-ink);
  border: 1px solid rgba(var(--accent-rgb), 0.3);
  line-height: 1.5;
  font-weight: 600;
}
.new-conv-bar { display: flex; gap: 4px; flex-shrink: 0; padding: 0; margin-left: auto; }
.btn.purple { background: rgba(var(--accent2-rgb), 0.15); border-color: rgba(var(--accent2-rgb), 0.35); color: var(--purple-ink); }
.btn.purple:hover { background: rgba(var(--accent2-rgb), 0.25); }
.btn.danger { background: rgba(255,80,80,0.18); border-color: rgba(255,80,80,0.4); color: var(--red-ink); }
.btn.danger:hover { background: rgba(255,80,80,0.3); }
.btn.danger:disabled { opacity: .4; cursor: not-allowed; }
.sel-bar { flex-shrink: 0; display: flex; align-items: center; gap: 6px; padding: 4px 8px; background: rgba(255,80,80,0.08); border-top: 1px dashed rgba(255,80,80,0.25); border-bottom: 1px dashed rgba(255,80,80,0.25); }
.sel-count { font-size: calc(11px * var(--font-scale)); color: var(--red-ink); flex-shrink: 0; }
.conv-list-wrap { flex: 1; min-height: 0; overflow-y: auto; overflow-x: hidden; padding: 4px 6px 6px; }
.conv-item { padding: 6px 10px; border-radius: 8px; cursor: pointer; font-size: calc(12px * var(--font-scale)); display: flex; align-items: center; gap: 6px; margin-bottom: 2px; position: relative; }
/* 对话序号：纯文本小字，低调不抢行内其它标签的视觉 */
.conv-item .seq { flex-shrink: 0; min-width: 18px; text-align: right; color: rgba(var(--text-rgb), 0.62); font-family: Consolas, monospace; font-size: calc(11.5px * var(--font-scale)); }
.conv-item.active .seq { color: #8ab8ff; }
.conv-item:hover .seq { color: rgba(var(--text-rgb), 0.75); }
.conv-item:hover { background: rgba(var(--surface-rgb), 0.05); }
.conv-item.active { background: rgba(var(--accent-rgb), 0.15); }
.conv-item.checked { background: rgba(255,80,80,0.12); border: 1px solid rgba(255,80,80,0.35); }
.conv-item.running::before { content: ''; position: absolute; left: 0; top: 4px; bottom: 4px; width: 3px; border-radius: 2px; background: #4ade80; }
.conv-item .conv-running { flex-shrink: 0; font-size: calc(10px * var(--font-scale)); color: #4ade80; line-height: 1; animation: cvPulse 1.2s ease-in-out infinite; }
.conv-item .chk { flex-shrink: 0; font-size: calc(13px * var(--font-scale)); opacity: .85; }
.conv-item .conv-body { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.conv-item .conv-name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.conv-item .conv-time { font-size: calc(10px * var(--font-scale)); opacity: .7; font-family: Consolas, monospace; line-height: 1.2; }
.conv-item .del { opacity: 0; font-size: calc(14px * var(--font-scale)); flex-shrink: 0; }
.conv-item:hover .del { opacity: .6; }

.chat-scroll-wrap { flex: 1; min-height: 0; position: relative; display: flex; flex-direction: column; }
.chat-box { flex: 1; min-height: 0; overflow-y: auto; padding: 10px 12px 24px; display: flex; flex-direction: column; gap: 14px; }

/* ============ 工作流状态卡片 ============
   悬浮在对话区底部（chat-scroll-wrap 内、composer 之上），不占输入区；
   可折叠成靠左的小标志。主题色由 --wf-rgb 注入（plan 蓝 / spec 紫 / goal 青）。 */
.wf-dock { flex: 0 0 auto; padding: 0 12px 8px; }
.wf-card {
  border-radius: 12px;
  border: 1px solid rgba(var(--wf-rgb), 0.32);
  background:
    linear-gradient(180deg, rgba(var(--wf-rgb), 0.11), rgba(var(--wf-rgb), 0.04)),
    rgba(var(--surface-rgb), 0.10);
  box-shadow: 0 4px 18px rgba(var(--shadow-rgb), 0.18);
  backdrop-filter: blur(10px);
  padding: 8px 11px 8px;
  font-size: calc(12px * var(--font-scale));
  color: var(--text);
}
.wf-top { display: flex; align-items: center; gap: 7px; min-width: 0; }
.wf-mode { display: inline-flex; align-items: center; gap: 5px; flex: 0 0 auto; font-weight: 600; font-size: calc(11.5px * var(--font-scale)); }
.wf-mode b {
  width: 16px; height: 16px; border-radius: 5px; display: inline-flex; align-items: center; justify-content: center;
  font-size: 10px; font-weight: 700; line-height: 1;
  background: rgba(var(--wf-rgb), 0.18); border: 1px solid rgba(var(--wf-rgb), 0.42);
  color: color-mix(in srgb, rgb(var(--wf-rgb)) 72%, white);
}
.wf-stage {
  flex: 0 0 auto; padding: 1px 7px; border-radius: 999px; font-size: calc(10.5px * var(--font-scale));
  border: 1px solid rgba(var(--wf-rgb), 0.30); background: rgba(var(--wf-rgb), 0.10);
  color: color-mix(in srgb, rgb(var(--wf-rgb)) 68%, var(--text));
}
.wf-tag { margin-left: auto; display: inline-flex; align-items: center; gap: 4px; flex: 0 0 auto; font-size: calc(10.5px * var(--font-scale)); opacity: .9; }
.wf-tag i { width: 6px; height: 6px; border-radius: 50%; background: #22c55e; }
.wf-tag.wait i { background: #f59e0b; animation: wfPulse 1.1s ease-in-out infinite; }
.wf-tag.done i { background: rgba(var(--text-rgb), 0.42); }
.wf-metric { flex: 0 0 auto; font-family: Consolas, monospace; font-size: calc(11px * var(--font-scale)); opacity: .85; }
.wf-fold {
  flex: 0 0 auto; width: 20px; height: 20px; padding: 0; line-height: 1;
  border-radius: 6px; border: 1px solid rgba(var(--surface-rgb), 0.18); background: transparent;
  color: inherit; opacity: .7; cursor: pointer;
}
.wf-fold:hover { opacity: 1; background: rgba(var(--surface-rgb), 0.10); }
.wf-bar { height: 3px; margin: 8px 0 6px; border-radius: 2px; overflow: hidden; background: rgba(var(--surface-rgb), 0.14); }
.wf-bar i { display: block; height: 100%; background: rgb(var(--wf-rgb)); transition: width .25s ease; }
.wf-now {
  font-size: calc(11.5px * var(--font-scale)); opacity: .82; margin-bottom: 6px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.wf-content {
  max-height: 108px; overflow-y: auto; overscroll-behavior: contain;
  border-top: 1px dashed rgba(var(--surface-rgb), 0.16); padding-top: 5px;
}
.wf-content::-webkit-scrollbar { width: 6px; }
.wf-content::-webkit-scrollbar-thumb { background: rgba(var(--surface-rgb), 0.22); border-radius: 3px; }
.wf-lab {
  display: flex; justify-content: space-between; gap: 8px;
  font-size: calc(10px * var(--font-scale)); letter-spacing: .04em; opacity: .58; margin: 3px 0 3px;
}
.wf-lab span { font-family: Consolas, monospace; opacity: .9; }
.wf-text {
  opacity: .88; line-height: 1.5; font-size: calc(11.5px * var(--font-scale));
  display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden;
}
.wf-task { display: flex; gap: 6px; align-items: flex-start; line-height: 1.55; padding: 1px 0; }
.wf-task i {
  position: relative; flex: 0 0 auto; width: 11px; height: 11px; margin-top: 3px;
  border-radius: 3px; border: 1px solid rgba(var(--surface-rgb), 0.30);
}
.wf-task.done i { border-color: rgb(var(--wf-rgb)); background: rgba(var(--wf-rgb), 0.18); }
.wf-task.done i::after { content: '✓'; position: absolute; inset: 0; font-size: 9px; line-height: 11px; text-align: center; color: rgb(var(--wf-rgb)); }
.wf-task.done span { opacity: .58; }
.wf-task.doing i { border-color: #f59e0b; background: rgba(245, 158, 11, 0.22); }
.wf-task.doing span { color: #f59e0b; }
.wf-task.blocked i { border-color: #ef4444; background: rgba(239, 68, 68, 0.20); }
.wf-check { display: flex; gap: 6px; align-items: flex-start; line-height: 1.55; padding: 1px 0; }
.wf-check i { position: relative; flex: 0 0 auto; width: 11px; height: 11px; margin-top: 3px; border-radius: 50%; border: 1px solid rgba(var(--surface-rgb), 0.30); }
.wf-check.pass i { border-color: #22c55e; background: rgba(34, 197, 94, 0.22); }
.wf-check.pass i::after { content: '✓'; position: absolute; inset: 0; font-size: 8px; line-height: 11px; text-align: center; color: #22c55e; }
.wf-check span { flex: 1; min-width: 0; }
.wf-check em { flex: 0 0 auto; font-style: normal; font-size: calc(10px * var(--font-scale)); opacity: .6; }
.wf-check.pass em { color: #22c55e; opacity: .95; }
.wf-crit { display: flex; gap: 6px; align-items: flex-start; line-height: 1.55; padding: 1px 0; }
.wf-crit i { flex: 0 0 auto; width: 4px; height: 4px; margin-top: 6px; border-radius: 50%; background: rgba(var(--wf-rgb), 0.85); }
.wf-gap { margin-top: 4px; font-size: calc(11px * var(--font-scale)); color: #f59e0b; }
.wf-confirm { margin-top: 7px; padding-top: 7px; border-top: 1px dashed rgba(245, 158, 11, 0.38); }
.wf-q { font-size: calc(11.5px * var(--font-scale)); line-height: 1.5; color: #f59e0b; font-weight: 600; }
.wf-btns { display: flex; gap: 8px; margin-top: 6px; }
.wf-btn {
  padding: 4px 10px; border-radius: 8px; cursor: pointer;
  border: 1px solid rgba(var(--surface-rgb), 0.22); background: rgba(var(--surface-rgb), 0.06);
  color: inherit; font-size: calc(11.5px * var(--font-scale));
}
.wf-btn:hover { background: rgba(var(--surface-rgb), 0.12); }
.wf-btn.primary { font-weight: 600; border-color: rgba(245, 158, 11, 0.55); background: rgba(245, 158, 11, 0.16); }
.wf-btn.primary:hover { background: rgba(245, 158, 11, 0.26); }
.wf-btn:disabled { opacity: .45; cursor: not-allowed; }
/* 暂停态：整卡转琥珀，保留模式色在进度条上 */
.wf-dock.is-wait .wf-card {
  border-color: rgba(245, 158, 11, 0.52);
  background:
    linear-gradient(180deg, rgba(245, 158, 11, 0.12), rgba(245, 158, 11, 0.04)),
    rgba(var(--surface-rgb), 0.10);
  box-shadow: 0 4px 18px rgba(245, 158, 11, 0.18);
}
/* 折叠态小标志：靠左 */
.wf-mini {
  display: inline-flex; align-items: center; gap: 7px; padding: 5px 9px;
  border-radius: 10px; cursor: pointer;
  border: 1px solid rgba(var(--wf-rgb), 0.36); background: rgba(var(--surface-rgb), 0.10);
  color: var(--text); backdrop-filter: blur(8px); box-shadow: 0 2px 10px rgba(var(--shadow-rgb), 0.16);
  font-size: calc(11.5px * var(--font-scale));
}
.wf-mini:hover { background: rgba(var(--wf-rgb), 0.14); }
.wf-dock.is-wait .wf-mini { border-color: rgba(245, 158, 11, 0.55); background: rgba(245, 158, 11, 0.12); }
.wf-mini-ico {
  width: 18px; height: 18px; border-radius: 6px; flex: 0 0 auto;
  display: inline-flex; align-items: center; justify-content: center;
  font-size: 10px; font-weight: 700; line-height: 1;
  background: rgba(var(--wf-rgb), 0.18); border: 1px solid rgba(var(--wf-rgb), 0.42);
  color: color-mix(in srgb, rgb(var(--wf-rgb)) 72%, white);
}
.wf-mini-bar { width: 54px; height: 3px; border-radius: 2px; overflow: hidden; background: rgba(var(--surface-rgb), 0.18); }
.wf-mini-bar i { display: block; height: 100%; background: rgb(var(--wf-rgb)); transition: width .25s ease; }
@keyframes wfPulse { 0%, 100% { opacity: 1; } 50% { opacity: .35; } }
.scroll-bottom-btn {
  position: absolute;
  right: 14px;
  bottom: 10px;
  z-index: 10;
  width: 34px;
  height: 34px;
  border-radius: 50%;
  border: 1px solid rgba(var(--surface-rgb), 0.18);
  background: rgba(var(--tint-input-bg), 0.96);
  backdrop-filter: blur(6px);
  color: rgba(var(--text-rgb), 0.85);
  cursor: pointer;
  display: flex; align-items: center; justify-content: center;
  box-shadow: 0 2px 8px rgba(0,0,0,0.28);
  transition: transform .12s ease, background .12s ease, color .12s ease;
}
.scroll-bottom-btn:hover { background: rgba(var(--accent-rgb), 0.22); color: var(--accent-ink); transform: translateY(1px); }
.scroll-bottom-btn:active { transform: translateY(2px) scale(0.96); }
.no-conv { text-align: center; opacity: .7; margin: 30px auto; font-size: calc(13px * var(--font-scale)); }

/* ============ 消息容器 ============ */
.msg { display: flex; gap: 6px; max-width: 82%; min-width: 0; }
/* 相邻 turn 段（智能体输出块）之间额外拉开间距，避免左右交替时挤在一起 */
.msg.assistant.turn + .msg.assistant.turn { margin-top: 6px; }
/* 用户消息靠右（row-reverse：头像在右，泡泡在左） */
.msg.user { align-self: flex-end; flex-direction: row-reverse; }
.msg.user .bubble {
  background: linear-gradient(135deg, rgba(var(--accent-rgb), 0.18), rgba(var(--accent2-rgb), 0.14));
  border-color: rgba(var(--accent-rgb), 0.28);
  border-top-right-radius: 4px;
}
/* 助手消息：头像 + 内容区同行（头像在左），纵向堆叠在外部容器里；
   右侧段整体 flex-direction: row-reverse 让头像挪到右边（与用户消息镜像对称） */
.msg.assistant { align-self: flex-start; flex-direction: row; }
.msg.assistant .bubble {
  background: var(--tint-soft-bg);
  border-top-left-radius: 4px;
}
/* 右侧段：头像在右、内容区在左；内容区内部 bubble/过程框全部靠右对齐 */
.msg.assistant.side-r { align-self: flex-end; flex-direction: row-reverse; }
.msg.assistant.side-r .col-wrap { align-items: flex-end; }
.msg.assistant.side-r .bubble {
  border-top-left-radius: 8px;
  border-top-right-radius: 4px;
  align-self: flex-end;
  max-width: 100%;
}
.msg.assistant.side-r .process-window { align-self: flex-end; }
.msg.assistant.streaming .bubble { border-color: rgba(var(--accent-rgb), 0.4); box-shadow: 0 0 0 1px rgba(var(--accent-rgb), 0.1); }
/* 思考过程：单行（流式打字机 / 停止后截断首行），点击展开全文 */
.think-stream {
  display: flex; align-items: center; gap: 6px;
  padding: 3px 9px; border-radius: 7px;
  background: rgba(var(--accent2-rgb), 0.08);
  border: 1px solid rgba(var(--accent2-rgb), 0.22);
  font-size: calc(11px * var(--font-scale)); color: rgba(var(--text-rgb), 0.65);
  max-width: 100%; min-width: 0;
}
.think-stream.clickable { cursor: pointer; transition: background .15s, border-color .15s; }
.think-stream.clickable:hover { background: rgba(var(--accent2-rgb), 0.15); border-color: rgba(var(--accent2-rgb), 0.38); }
.think-stream.open { border-color: rgba(var(--accent2-rgb), 0.42); }
.think-icon { flex-shrink: 0; font-size: calc(11px * var(--font-scale)); }
.think-icon svg { display: inline-block; vertical-align: -2px; line-height: 1; }
.think-text {
  flex: 1; min-width: 0;
  overflow: hidden; white-space: nowrap;
  font-style: italic; letter-spacing: 0.2px;
}
.think-cursor {
  flex-shrink: 0; color: var(--accent-2); font-weight: 600;
  animation: cursorBlink 1s steps(2) infinite;
}
.think-chev { flex-shrink: 0; font-size: calc(10px * var(--font-scale)); color: rgba(var(--accent2-rgb), 0.75); }
/* 点击展开后的思考全文：自然高度，由过程框内部滚动条统一处理滚动 */
.think-full {
  margin-top: -3px;
  padding: 6px 9px;
  background: rgba(var(--accent2-rgb), 0.05);
  border: 1px solid rgba(var(--accent2-rgb), 0.16);
  border-radius: 7px;
}
.think-full-text {
  margin: 0;
  white-space: pre-wrap; word-break: break-word;
  font-size: calc(10.5px * var(--font-scale)); line-height: 1.5;
  color: rgba(var(--text-rgb), 0.72);
  font-family: Consolas, monospace;
}
/* —— 连续思考折叠组：与工具行（.tr-*）同一套规格，主色用 accent2 区分 —— */
.think-row { margin-top: 5px; display: flex; flex-direction: column; gap: 3px; }
.think-row .think-full { margin-top: 0; }
.think-summary {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 2px 8px; border-radius: 9px;
  background: rgba(var(--accent2-rgb), 0.10);
  border: 1px solid rgba(var(--accent2-rgb), 0.26);
  cursor: pointer; font-size: calc(11px * var(--font-scale));
  color: rgba(var(--text-rgb), 0.72);
  user-select: none; width: fit-content; max-width: 100%;
  transition: background .15s, border-color .15s;
}
.think-summary:hover { background: rgba(var(--accent2-rgb), 0.18); }
.think-summary:hover .think-chev { color: var(--purple-ink); }
.think-summary.open { background: rgba(var(--accent2-rgb), 0.22); border-color: rgba(var(--accent2-rgb), 0.48); color: rgba(var(--text-rgb), 0.95); }
.think-summary.open .think-chev { color: var(--purple-ink); }
.think-summary.running { border-color: rgba(var(--accent2-rgb), 0.55); background: rgba(var(--accent2-rgb), 0.14); color: var(--purple-ink); }
.think-ico { flex-shrink: 0; width: 11px; text-align: center; font-size: calc(11px * var(--font-scale)); }
.think-name {
  flex: 1; min-width: 0; overflow: hidden; white-space: nowrap;
  font-style: italic; letter-spacing: 0.2px;
}
.think-count { flex-shrink: 0; font-size: calc(11px * var(--font-scale)); color: rgba(var(--text-rgb), 0.65); padding-left: 2px; }
.think-items { display: flex; flex-direction: column; gap: 3px; padding-left: 2px; }
.think-item { display: flex; flex-direction: column; gap: 2px; }
.think-pill {
  display: flex; align-items: center; gap: 5px;
  padding: 2px 7px; border-radius: 7px;
  background: rgba(var(--accent2-rgb), 0.08);
  border: 1px solid rgba(var(--accent2-rgb), 0.18);
  cursor: pointer; font-size: calc(10.5px * var(--font-scale));
  color: rgba(var(--text-rgb), 0.85); user-select: none;
  transition: background .15s, border-color .15s;
}
.think-pill:hover { border-color: rgba(var(--accent2-rgb), 0.3); }
.think-pill.expanded { border-color: rgba(var(--accent2-rgb), 0.4); }
.think-pill.running { border-color: rgba(var(--accent2-rgb), 0.55); background: rgba(var(--accent2-rgb), 0.1); color: var(--purple-ink); }
.think-pill-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-style: italic; }

/* ============ 过程窗口：流式中展开的自适应框（封顶260px），停止后折叠为 "(>过程)" 文字 ============ */
/* 折叠钮：紧贴智能体名称，无边框、纯文字，字体/字号与名称差异化 */
.proc-toggle {
  margin-left: 3px;
  padding: 0;
  border: none;
  background: none;
  font-family: Consolas, "Courier New", monospace;
  font-size: calc(9.5px * var(--font-scale));
  line-height: 1;
  letter-spacing: 0.3px;
  color: rgba(var(--text-rgb), 0.6);
  cursor: pointer;
  user-select: none;
  white-space: nowrap;
  transition: color .15s, transform .15s;
}
.proc-toggle:hover { color: var(--accent-ink); transform: translateY(-1px); }
.proc-toggle.open { color: var(--purple-ink); }

/* 过程框内：接力切换发言者时标注当前智能体名（与轮首不同时显示） */
.child-agent-label {
  align-self: flex-start;
  margin: 4px 2px 0;
  font-size: calc(10px * var(--font-scale));
  line-height: 1;
  font-weight: 500;
  letter-spacing: 0.3px;
  color: rgba(var(--text-rgb), 0.68);
}

/* 过程框本体：高度随内容自适应（封顶 260px 内部滚动），琥珀暖色 + 虚线与冷色气泡明显区分 */
.process-window {
  margin-top: 5px;
  max-height: 260px;
  width: 100%;
  background: rgba(255, 184, 82, 0.09);
  border: 1px dashed rgba(255, 184, 82, 0.45);
  border-radius: 6px;
  overflow: hidden;
  display: flex;
  flex-direction: column;
}
.process-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  padding: 8px 9px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  scrollbar-width: thin;
  scrollbar-color: rgba(var(--accent-rgb), 0.28) transparent;
  /* 禁用浏览器滚动锚定：上方内容（工具行展开/图片加载）变化时锚定会把视口
     从底部"顶开"，表现为跟随时底部莫名出现空隙 */
  overflow-anchor: none;
}
.process-body::-webkit-scrollbar { width: 5px; }
.process-body::-webkit-scrollbar-thumb { background: rgba(var(--accent-rgb), 0.28); border-radius: 999px; }
.process-body::-webkit-scrollbar-track { background: transparent; }
/* 关键修复：防止 flex 子项在父容器 max-height 限制下被 flex-shrink:1 压扁，
   导致 bubble/think-stream/tool-row 高度收缩为零并互相遮挡。
   flex-shrink:0 让子元素保持自然高度，超出部分由 overflow-y:auto 滚动显示。 */
.process-body > * { flex-shrink: 0; }

.col-wrap { display: flex; flex-direction: column; gap: 3px; flex: 1; min-width: 0; }
.head-row { display: flex; align-items: center; gap: 6px; }
.avatar {
  position: relative; overflow: hidden;
  width: var(--chat-avatar-size, 24px); height: var(--chat-avatar-size, 24px);
  border-radius: calc(var(--chat-avatar-size, 24px) * 0.29);
  display: flex; align-items: center; justify-content: center;
  font-size: calc(var(--chat-avatar-size, 24px) * 0.46 * var(--font-scale)); font-weight: 600; flex-shrink: 0; color: #fff;
  text-shadow: 0 1px 2px rgba(var(--shadow-rgb), 0.3);
  box-shadow: inset 0 1px 1px rgba(var(--surface-rgb), 0.45),
              inset 0 -3px 6px rgba(var(--shadow-rgb), 0.32),
              inset 0 0 0 1px rgba(var(--surface-rgb), 0.08),
              0 3px 8px rgba(var(--shadow-rgb), 0.4);
}
.avatar::before {
  content: '';
  position: absolute; inset: 0;
  background:
    linear-gradient(165deg, rgba(var(--surface-rgb), 0.45) 0%, rgba(var(--surface-rgb), 0.10) 32%, rgba(var(--surface-rgb), 0) 52%),
    linear-gradient(0deg, rgba(var(--shadow-rgb), 0.24) 0%, rgba(var(--shadow-rgb), 0) 42%);
  pointer-events: none;
}
.avatar.user-avatar {
  width: var(--chat-avatar-size, 24px); height: var(--chat-avatar-size, 24px);
  border-radius: calc(var(--chat-avatar-size, 24px) * 0.29);
  background: linear-gradient(135deg, #f97316, #ec4899);
  overflow: hidden;
}
.avatar .avatar-photo {
  width: 100%; height: 100%;
  object-fit: cover; display: block; border-radius: inherit;
}
.who-assistant { font-size: calc(11.5px * var(--font-scale)); color: rgba(var(--text-rgb), 0.75); opacity: .9; line-height: 1; }
.turn-elapsed { font-size: calc(10px * var(--font-scale)); color: rgba(var(--text-rgb), 0.58); font-family: Consolas, 'Courier New', monospace; line-height: 1.2; margin-left: 4px; align-self: center; white-space: nowrap; }
.turn-elapsed.active { color: var(--accent); }

/* ============ 消息泡泡（基础） ============ */
.bubble {
  padding: 9px 13px;
  border-radius: 10px;
  font-size: calc(12px * var(--font-scale));
  line-height: 1.6;
  white-space: pre-wrap;        /* 默认保留换行 */
  border: 1px solid rgba(var(--surface-rgb), 0.08);
  position: relative;
  transition: border-color .15s, box-shadow .15s;
  /* 自适应宽度：短内容自然窄，长内容撑到父容器 max-width 后自动换行 */
  width: fit-content;
  max-width: 85%;               /* 不让泡泡撑满整行，留出呼吸空间 */
  box-sizing: border-box;
  word-break: break-word;
  overflow-wrap: anywhere;
  overflow: hidden;             /* 子元素溢出（pre/table）时裁切 */
}
/* 当 bubble 带 .markdown class 时，由全局样式接管排版 */
.bubble.markdown { white-space: normal; }

/* 用户消息泡泡额外样式 */
.bubble.user-bubble { color: rgba(var(--text-rgb), 0.95); }
.bubble.user-bubble.markdown a { color: #ffd088; }
.bubble.user-bubble.markdown code { background: transparent; color: var(--code-ink); }
.bubble.user-bubble.markdown blockquote { background: rgba(var(--surface-rgb), 0.08); border-left-color: rgba(255,208,136,0.5); }

/* 流式占位泡泡（只有光标闪烁） */
.bubble.streaming-placeholder {
  background: rgba(var(--surface-rgb), 0.04);
  border-style: dashed;
  border-color: rgba(var(--accent-rgb), 0.3);
  padding: 6px 12px;
  min-height: 14px;
  line-height: 1;
}
.bubble.streaming-placeholder .stream-cursor { color: var(--accent); }

/* 空输出提示 */
.bubble.empty-bubble {
  background: transparent;
  border-style: dashed;
  border-color: rgba(var(--surface-rgb), 0.12);
  color: rgba(var(--text-rgb), 0.58);
  font-style: italic;
  font-size: calc(11px * var(--font-scale));
  padding: 6px 12px;
}

.chat-input { flex-shrink: 0; padding: 8px 12px; border-top: 1px solid rgba(var(--surface-rgb), 0.08); display: flex; flex-direction: column; gap: 6px; transition: background .15s, box-shadow .15s; }
/* 拖拽文件悬停时的高亮提示 */
.chat-input.drop-hover { background: rgba(var(--accent-rgb), 0.1); box-shadow: inset 0 0 0 1px rgba(var(--accent-rgb), 0.45); }

/* ============ 附件预览区 ============ */
.attachments-bar {
  display: flex; flex-wrap: wrap; gap: 6px;
  max-height: 120px; overflow-y: auto; padding: 2px 0;
}
.att-card {
  position: relative;
  display: flex; align-items: center; gap: 8px;
  padding: 6px 28px 6px 6px;
  background: rgba(var(--surface-rgb), 0.08);
  border: 1px solid rgba(var(--accent-rgb), 0.25);
  border-radius: 8px;
  min-width: 180px; max-width: 260px;
}
.att-card.uploading { border-color: rgba(251, 191, 36, 0.5); background: rgba(251, 191, 36, 0.06); }
.att-card.error { border-color: rgba(239, 68, 68, 0.6); background: rgba(239, 68, 68, 0.08); }
.att-remove {
  position: absolute; top: 2px; right: 2px;
  width: 18px; height: 18px;
  border: none; border-radius: 50%;
  background: rgba(var(--shadow-rgb), 0.4);
  color: rgba(var(--text-rgb), 0.7);
  font-size: 11px; line-height: 1; cursor: pointer;
  display: flex; align-items: center; justify-content: center;
}
.att-remove:hover { background: rgba(239, 68, 68, 0.7); color: #fff; }
.att-thumb {
  flex-shrink: 0; width: 44px; height: 44px;
  border-radius: 6px; overflow: hidden;
  background: rgba(var(--shadow-rgb), 0.15);
  display: flex; align-items: center; justify-content: center;
  position: relative;
}
.att-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
.att-file-icon {
  flex-shrink: 0; width: 44px; height: 44px;
  border-radius: 6px;
  background: rgba(var(--accent-rgb), 0.15);
  display: flex; align-items: center; justify-content: center;
  font-size: 22px;
}
.att-info { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
.att-name {
  font-size: calc(11px * var(--font-scale));
  color: rgb(var(--text-rgb));
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.att-meta {
  font-size: calc(10px * var(--font-scale));
  opacity: .6;
  display: flex; gap: 6px; align-items: center;
}
.att-meta .att-loading { color: #fbbf24; }
.att-meta .att-err-msg { color: #ef4444; }
.att-spinner {
  position: absolute; inset: 0;
  background: rgba(0,0,0,0.45);
  display: flex; align-items: center; justify-content: center;
  color: #fff; font-size: 10px;
  animation: attPulse 1.2s ease-in-out infinite;
}
.att-err-ico {
  position: absolute; inset: 0;
  background: rgba(239, 68, 68, 0.4);
  display: flex; align-items: center; justify-content: center;
  font-size: 16px;
}
@keyframes attPulse { 0%, 100% { opacity: .4; } 50% { opacity: 1; } }

/* ============ 消息气泡里的附件（文件卡片 + 图片缩略图） ============ */
.chat-attach {
  display: inline-flex; align-items: center; gap: 8px;
  padding: 6px 10px; margin: 4px 2px;
  background: rgba(var(--accent-rgb), 0.08);
  border: 1px solid rgba(var(--accent-rgb), 0.3);
  border-radius: 8px;
  cursor: pointer;
  user-select: none;
  transition: background .12s, border-color .12s, transform .08s;
  vertical-align: middle;
}
.chat-attach:hover {
  background: rgba(var(--accent-rgb), 0.15);
  border-color: rgba(var(--accent-rgb), 0.55);
  transform: translateY(-1px);
}
.chat-attach:active { transform: translateY(0); }
.chat-attach .chat-att-icon {
  flex-shrink: 0; font-size: 20px; line-height: 1;
  width: 32px; height: 32px; border-radius: 6px;
  background: rgba(var(--accent-rgb), 0.12);
  display: flex; align-items: center; justify-content: center;
}
.chat-attach .chat-att-info {
  display: flex; flex-direction: column; gap: 1px; min-width: 0;
}
.chat-attach .chat-att-name {
  font-size: calc(12px * var(--font-scale));
  max-width: 220px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  color: var(--green-ink);
}
.chat-attach .chat-att-size {
  font-size: calc(10px * var(--font-scale)); opacity: .6;
}

.chat-img-wrap {
  display: inline-block; cursor: zoom-in; margin: 4px 2px;
  border-radius: 8px; overflow: hidden;
  background: rgba(var(--shadow-rgb), 0.1);
  vertical-align: middle;
  user-select: none;
  transition: transform .1s, box-shadow .1s;
  line-height: 0;
}
.chat-img-wrap:hover {
  transform: scale(1.02);
  box-shadow: 0 4px 12px rgba(0,0,0,0.15);
}
.chat-img-wrap .chat-att-img {
  max-width: 120px; max-height: 90px; object-fit: cover;
  display: block;
  border-radius: 8px;
}
@media (max-width: 700px) {
  .chat-img-wrap .chat-att-img { max-width: 80px; max-height: 64px; }
}

.row1 { display: flex; gap: 6px; align-items: center; }
.conv-name-title { max-width: 300px; min-width: 0; font-size: calc(11px * var(--font-scale)); font-weight: 400; opacity: .75; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

/* —— 会话工作区下拉 —— */
.wd-dd { position: relative; flex-shrink: 0; display: inline-flex; align-items: center; }
.wd-dd-trigger { max-width: 170px; }
.wd-dd-pop { display: flex; flex-direction: column; gap: 3px; }
.wd-cur { font-size: calc(10.5px * var(--font-scale)); padding: 4px 8px 3px; color: rgba(var(--text-rgb), .5); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; border-bottom: 1px dashed rgba(var(--surface-rgb), .12); }
.wd-sub { font-size: calc(10px * var(--font-scale)); padding: 4px 10px 2px; color: rgba(var(--text-rgb), 0.58); letter-spacing: 1px; }
.wd-item { display: flex; align-items: center; gap: 8px; padding: 7px 10px; border-radius: 6px; cursor: pointer; transition: background .15s; user-select: none; min-width: 0;
  &:hover { background: rgba(var(--accent-rgb), 0.18); }
}
.wd-item.active { background: rgba(var(--accent-rgb), 0.24); box-shadow: inset 0 0 0 1px rgba(var(--accent-rgb), 0.4); }
.wd-item-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: calc(12px * var(--font-scale)); }
.wd-del { flex-shrink: 0; width: 18px; height: 18px; padding: 0; display: inline-flex; align-items: center; justify-content: center; background: transparent; border: 0; border-radius: 5px; color: rgba(var(--text-rgb), 0.62); font-size: calc(11px * var(--font-scale)); cursor: pointer; line-height: 1; opacity: .55; transition: background .15s, color .15s, opacity .15s;
  &:hover { opacity: 1; background: rgba(255,80,80,0.22); color: #ff9090; }
}
/* 底部操作行：浏览… + 工作区浮窗「显示/隐藏」按钮（同一行分列左右） */
.wd-actions { display: flex; align-items: center; gap: 6px; margin-top: 2px; padding-top: 4px; border-top: 1px solid rgba(var(--surface-rgb), 0.08); }
.wd-browse { flex: 1; min-width: 0; padding: 7px 10px; border-radius: 6px; font-size: calc(12px * var(--font-scale)); cursor: pointer; user-select: none; text-align: left; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; transition: background .15s;
  &:hover { background: rgba(var(--accent-rgb), 0.18); }
}
.wd-show { flex-shrink: 0; display: inline-flex; align-items: center; gap: 4px; height: 28px; padding: 0 9px; border: 1px solid rgba(var(--accent-rgb), 0.3); border-radius: 6px; background: rgba(var(--accent-rgb), 0.12); color: rgba(var(--text-rgb), 0.92); font-family: inherit; font-size: calc(11.5px * var(--font-scale)); cursor: pointer; transition: background .15s, border-color .15s, opacity .15s;
  &:hover:not(:disabled) { background: rgba(var(--accent-rgb), 0.24); border-color: rgba(var(--accent-rgb), 0.5); }
  &.on { background: rgba(var(--accent-rgb), 0.3); border-color: rgba(var(--accent-rgb), 0.6); color: var(--accent-ink); }
  &:disabled { opacity: .4; cursor: not-allowed; }
}

/* ============ 智能体分组下拉（一组一列） ============ */
.agent-dd { position: relative; flex-shrink: 0; display: inline-flex; align-items: center; }
.agent-dd-trigger {
  display: inline-flex; align-items: center; gap: 5px;
  height: 28px; padding: 0 10px;
  font-size: calc(12px * var(--font-scale)); font-family: inherit;
  color: rgba(var(--text-rgb), 0.92);
  background: rgba(var(--accent-rgb), 0.10);
  border: 1px solid rgba(var(--accent-rgb), 0.28);
  border-radius: 6px;
  cursor: pointer;
  max-width: 250px;
  min-width: 0;
  transition: background .15s, border-color .15s;
}
.agent-dd-trigger:hover { background: rgba(var(--accent-rgb), 0.18); border-color: rgba(var(--accent-rgb), 0.45); }
.agent-dd-trigger .dd-icon { font-size: calc(12px * var(--font-scale)); flex-shrink: 0; }
.agent-dd-trigger .dd-icon svg { display: inline-block; vertical-align: -2px; line-height: 1; }
.agent-dd-trigger .dd-name {
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  max-width: 200px;
}
.agent-dd-trigger .dd-chev {
  font-size: calc(10px * var(--font-scale)); color: rgba(var(--text-rgb), 0.68);
  flex-shrink: 0; transition: transform .15s;
}
.agent-dd-trigger .dd-chev.open { transform: rotate(180deg); color: var(--accent-ink); }

.agent-dd-pop {
  position: fixed;
  z-index: 60;
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: min(420px, calc(100vh - 180px));
  background: rgba(var(--node-bg-rgb), 0.98);
  border: 1px solid rgba(var(--surface-rgb), 0.14);
  border-radius: 10px;
  box-shadow: 0 12px 40px rgba(var(--shadow-rgb), 0.55);
  backdrop-filter: blur(10px);
  -webkit-backdrop-filter: blur(10px);
  padding: 6px;
  animation: ddFadeIn .12s ease-out;
}
@keyframes ddFadeIn { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: translateY(0); } }

/* —— 下拉框智能体右键菜单（与 AgentList 的 .agent-ctx 同款视觉） —— */
.dd-agent-ctx { position: fixed; min-width: 160px; max-height: 70vh; overflow-y: auto; padding: 6px; z-index: 9999; box-shadow: 0 12px 40px rgba(var(--shadow-rgb), 0.5); }
.dd-ctx-title { font-size: calc(11px * var(--font-scale)); padding: 6px 10px; color: rgba(var(--text-rgb), 0.68); text-transform: uppercase; letter-spacing: 1px; border-bottom: 1px solid rgba(var(--surface-rgb), 0.08); margin-bottom: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.dd-ctx-item { padding: 8px 12px; border-radius: 6px; font-size: calc(13px * var(--font-scale)); cursor: pointer; transition: background .15s; user-select: none; display: flex; align-items: center; justify-content: space-between; gap: 8px;
  &:hover { background: rgba(var(--accent-rgb), 0.18); }
  &.danger:hover { background: rgba(255,80,80,0.18); color: #ff9090; }
}
.dd-ctx-sep { height: 1px; background: rgba(var(--surface-rgb), 0.08); margin: 4px 0; }
.dd-ctx-sub { font-size: calc(10px * var(--font-scale)); padding: 4px 10px; color: rgba(var(--text-rgb), 0.58); letter-spacing: 1px; }
.dd-ctx-cur { color: var(--accent); font-size: calc(13px * var(--font-scale)); }

/* 横向滚动列容器：隐藏原生滚动条，由底部滑杆接管 */
.dd-cols-wrap {
  display: flex;
  gap: 6px;
  overflow-x: auto;
  overflow-y: hidden;
  flex: 1;
  min-height: 0;
  /* 关键：允许在交叉轴上收缩到比列内容更窄，从而触发 overflow-x */
  min-width: 0;
  padding: 2px 2px 4px;
  scrollbar-width: none;        /* Firefox */
  -ms-overflow-style: none;     /* IE10+ */
}
.dd-cols-wrap::-webkit-scrollbar { display: none; }

.dd-col {
  flex: 1 1 192px;
  max-width: none;
  min-width: 160px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  background: rgba(var(--surface-rgb), 0.06);
  border: 1px solid rgba(var(--surface-rgb), 0.08);
  border-radius: 8px;
  overflow: hidden;
}
.dd-col-head {
  display: flex; align-items: center; justify-content: space-between; gap: 6px;
  padding: 5px 8px 4px;
  background: rgba(var(--accent-rgb), 0.10);
  border-bottom: 1px solid rgba(var(--surface-rgb), 0.06);
  flex-shrink: 0;
}
.dd-col-name {
  font-size: calc(11.5px * var(--font-scale)); font-weight: 600; color: var(--accent-ink);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.dd-col-count {
  font-size: calc(10px * var(--font-scale)); font-family: Consolas, monospace;
  background: rgba(var(--surface-rgb), 0.08); color: rgba(var(--text-rgb), 0.7);
  padding: 1px 6px; border-radius: 999px; line-height: 1.4;
  flex-shrink: 0;
}
.dd-col-list {
  overflow-y: auto;
  padding: 3px;
  max-height: 340px;
  display: flex; flex-direction: column; gap: 2px;
}
.dd-item {
  display: flex; align-items: center; gap: 6px;
  padding: 5px 7px; border-radius: 5px;
  font-size: calc(12px * var(--font-scale)); color: rgba(var(--text-rgb), 0.88);
  cursor: pointer;
  transition: background .12s;
}
.dd-item:hover { background: rgba(var(--accent-rgb), 0.18); color: rgb(var(--text-rgb)); }
.dd-item.active {
  background: rgba(var(--accent-rgb), 0.28);
  color: rgb(var(--text-rgb));
  box-shadow: inset 0 0 0 1px rgba(var(--accent-rgb), 0.4);
}
.dd-item-dot {
  width: 5px; height: 5px; border-radius: 50%;
  background: linear-gradient(135deg, var(--accent), var(--accent-2));
  flex-shrink: 0;
}
.dd-item-name {
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  flex: 1; min-width: 0;
}
.dd-empty {
  padding: 8px; font-size: calc(11px * var(--font-scale)); opacity: .35;
  text-align: center;
}

/* ============ 底部横向滑杆 ============ */
.dd-slider {
  flex-shrink: 0;
  padding: 4px 6px 2px;
  margin-top: 2px;
  border-top: 1px solid rgba(var(--surface-rgb), 0.06);
}
.dd-track {
  position: relative;
  height: 8px;
  background: rgba(var(--surface-rgb), 0.08);
  border: 1px solid rgba(var(--surface-rgb), 0.06);
  border-radius: 999px;
  cursor: pointer;
  user-select: none;
}
.dd-track:hover { background: rgba(var(--surface-rgb), 0.12); }
.dd-thumb {
  position: absolute;
  top: 0; left: 0;
  height: 8px;
  min-width: 28px;
  border-radius: 999px;
  background: linear-gradient(135deg, var(--accent), var(--accent-2));
  box-shadow: 0 1px 4px rgba(var(--shadow-rgb), 0.4);
  cursor: grab;
  transition: filter .15s;
}
.dd-thumb:hover { filter: brightness(1.12); }
.dd-thumb:active { cursor: grabbing; filter: brightness(1.2); }
/* ============ 模型快速切换下拉 ============ */
.model-dd { position: relative; flex-shrink: 0; display: inline-flex; align-items: center; }
.model-dd-trigger { color: rgba(var(--text-rgb), 0.92); background: rgba(var(--accent2-rgb), 0.10); border-color: rgba(var(--accent2-rgb), 0.28); max-width: 200px; }
.model-dd-trigger:hover { background: rgba(var(--accent2-rgb), 0.18); border-color: rgba(var(--accent2-rgb), 0.45); }
.model-dd-trigger:disabled { opacity: .5; cursor: not-allowed; }
.model-dd-trigger:disabled:hover { background: rgba(var(--accent2-rgb), 0.10); border-color: rgba(var(--accent2-rgb), 0.28); }
.model-dd-pop { max-height: min(460px, calc(100vh - 140px)); display: flex; flex-direction: column; }
.model-iface-list { overflow-y: auto; flex: 1 1 auto; display: flex; flex-direction: column; gap: 2px; }
.model-iface-head {
  display: flex; align-items: center; justify-content: flex-start; gap: 6px;
  padding: 6px 8px 4px; margin-top: 2px;
  border-top: 1px solid rgba(var(--surface-rgb), 0.06);
}
.model-iface-head:first-child { margin-top: 0; border-top: none; }
.model-iface-head .dd-col-count { margin-left: auto; }
.model-iface-name {
  font-size: calc(11.5px * var(--font-scale)); font-weight: 600; color: var(--purple-ink);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.model-item { padding-left: 14px; }
.model-item.active { background: rgba(var(--accent2-rgb), 0.24); box-shadow: inset 0 0 0 1px rgba(var(--accent2-rgb), 0.4); }
.model-default-tag {
  flex-shrink: 0; font-size: calc(10px * var(--font-scale)); color: var(--purple-ink);
  background: rgba(var(--accent2-rgb), 0.18); border: 1px solid rgba(var(--accent2-rgb), 0.3);
  padding: 0 5px; border-radius: 999px; line-height: 1.5;
}
/* 推理等级选择 */
.reasoning-section {
  border-top: 1px solid rgba(var(--surface-rgb), 0.1);
  padding: 4px 0;
  position: relative;
  flex-shrink: 0;
}
.reasoning-head {
  display: flex; align-items: center; gap: 6px;
  padding: 6px 10px; cursor: pointer; border-radius: 6px;
  transition: background .15s;
}
.reasoning-head:hover { background: rgba(var(--surface-rgb), 0.08); }
.reasoning-label {
  font-size: calc(12px * var(--font-scale)); font-weight: 600; color: var(--text);
}
.reasoning-cur {
  margin-left: auto; font-size: calc(11.5px * var(--font-scale)); color: var(--purple-ink);
  font-weight: 500;
}
.reasoning-opts {
  padding: 2px 4px;
}
.reasoning-opt {
  display: flex; align-items: center; gap: 6px;
  padding: 5px 10px; border-radius: 6px; cursor: pointer;
  transition: background .15s;
}
.reasoning-opt:hover { background: rgba(var(--surface-rgb), 0.08); }
.reasoning-opt.active { background: rgba(var(--accent2-rgb), 0.18); }
.reasoning-opt-name {
  font-size: calc(12px * var(--font-scale)); font-weight: 600; color: var(--text);
  min-width: 36px;
}
.reasoning-opt-desc {
  font-size: calc(10.5px * var(--font-scale)); color: rgba(var(--text-rgb), 0.68);
}
.reasoning-check {
  margin-left: auto; color: var(--accent); font-size: 14px; font-weight: 700;
}

.row2 { display: flex; gap: 6px; align-items: flex-end; position: relative; }
/* —— 上下文长度指示：进度条边框，起点从上边中心顺时针走 —— */
.ctx-badge {
  position: absolute; right: 0; bottom: 43px;
  display: inline-block;
  padding: 0 8px;
  border-radius: 6px;
  z-index: 2;
  --edge-color: #4ade80;
  /* 未走完部分的轨道色：随主题文字色自动适配（各主题下都是柔和的半透明线） */
  --edge-track: rgba(var(--text-rgb), 0.22);
  background: rgba(var(--surface-rgb), 0.3);
  font-family: Consolas, monospace;
  font-size: calc(10.5px * var(--font-scale));
  line-height: 18px;
  letter-spacing: .3px;
  user-select: none;
  font-variant-numeric: tabular-nums;
}
.ctx-text { position: relative; color: var(--edge-color); }
/* 四条边线：胶囊圆角端点，未填充段用主题轨道色 */
.edge {
  position: absolute; background: var(--edge-track);
  border-radius: 999px;
  pointer-events: none;
}
.edge-top    { top: 0;    left: 1px;  width: calc(100% - 2px); height: 1.5px; }
.edge-right  { top: 1px;  right: 0;  width: 1.5px;  height: calc(100% - 2px); }
.edge-bottom { bottom: 0; left: 1px;  width: calc(100% - 2px); height: 1.5px; }
.edge-left   { top: 1px;  left: 0;    width: 1.5px;  height: calc(100% - 2px); }
.ctx-badge.lv-ok     { --edge-color: #4ade80; }
.ctx-badge.lv-warn   { --edge-color: #eab308; }
.ctx-badge.lv-warn2  { --edge-color: #fb923c; }
.ctx-badge.lv-crit   { --edge-color: #f87171; animation: ctxBadgePulse 1.6s ease-in-out infinite; }
.ctx-badge.lv-off    { --edge-color: rgba(var(--text-rgb), .5); }
/* 超过压缩线：可点击立即压缩 */
.ctx-badge.clickable { cursor: pointer; }
.ctx-badge.clickable:hover .ctx-text { text-decoration: underline dotted; text-underline-offset: 2px; }
.ctx-badge.clickable:hover { filter: brightness(1.15); }
@keyframes ctxBadgePulse { 0%, 100% { opacity: 1; } 50% { opacity: .55; } }

/* 浅色主题：指示器背景跟随主题底色（科技白=泡泡同款浅灰、护眼=暖米色），
   原 rgba(surface-rgb,0.3) 在浅底上是突兀深色块；亮色状态字同步换深色版保证浅底可读 */
[data-theme="tech-white"] .ctx-badge { background: var(--tint-soft-bg); }
[data-theme="eye-care"] .ctx-badge { background: var(--panel-bg); }
[data-theme="tech-white"] .ctx-badge.lv-ok,
[data-theme="eye-care"] .ctx-badge.lv-ok { --edge-color: #16a34a; }
[data-theme="tech-white"] .ctx-badge.lv-warn,
[data-theme="eye-care"] .ctx-badge.lv-warn { --edge-color: #ca8a04; }
[data-theme="tech-white"] .ctx-badge.lv-warn2,
[data-theme="eye-care"] .ctx-badge.lv-warn2 { --edge-color: #ea580c; }
[data-theme="tech-white"] .ctx-badge.lv-crit,
[data-theme="eye-care"] .ctx-badge.lv-crit { --edge-color: #dc2626; }
/* —— 历史压缩摘要卡片（会话级，居中） —— */
.ctx-summary-card { align-self: center; max-width: 86%; margin: 2px 0; border: 1px dashed rgba(var(--accent2-rgb), .4); border-radius: 10px; padding: 4px 12px; font-size: calc(11px * var(--font-scale)); color: rgba(var(--text-rgb), .65); background: rgba(var(--accent2-rgb), .05); }
.ctx-summary-head { display: flex; align-items: center; gap: 6px; cursor: pointer; user-select: none; }
.ctx-summary-title { font-weight: 600; color: var(--purple-ink); }
.ctx-summary-meta { opacity: .72; }
.ctx-summary-chev { font-size: calc(10px * var(--font-scale)); opacity: .72; }
.ctx-summary-body { margin-top: 6px; padding-top: 6px; border-top: 1px dashed rgba(var(--surface-rgb), .15); max-height: 220px; overflow-y: auto; font-size: calc(11.5px * var(--font-scale)); line-height: 1.6; }
.voice-btn { flex-shrink: 0; width: 40px; height: 40px; padding: 0; min-width: 40px; display: inline-flex; align-items: center; justify-content: center; font-size: 18px; border-radius: 8px; background: rgba(var(--surface-rgb), 0.08); border: 1px solid rgba(var(--surface-rgb), 0.12); color: var(--text); transition: all .2s; }
.voice-btn:hover:not(:disabled) { background: rgba(var(--accent-rgb), 0.15); border-color: rgba(var(--accent-rgb), 0.3); }
.voice-btn:disabled { opacity: .5; cursor: wait; }
.voice-btn.recording { background: rgba(255,80,80,0.2); border-color: rgba(255,80,80,0.5); animation: voicePulse 1.2s ease-in-out infinite; }
.voice-btn.recording .voice-icon { animation: voiceIconBounce .6s ease-in-out infinite; }
.voice-loading { width: 16px; height: 16px; border: 2px solid rgba(var(--accent-rgb), 0.3); border-top-color: var(--accent-ink); border-radius: 50%; animation: voiceSpin .8s linear infinite; }
@keyframes voicePulse { 0%,100% { box-shadow: 0 0 0 0 rgba(255,80,80,0.4); } 50% { box-shadow: 0 0 0 6px rgba(255,80,80,0); } }
@keyframes voiceIconBounce { 0%,100% { transform: translateY(0); } 50% { transform: translateY(-2px); } }
@keyframes voiceSpin { to { transform: rotate(360deg); } }
.sm { padding: 3px 8px; font-size: calc(11px * var(--font-scale)); }
.input-ta { min-height: 44px; max-height: 100px; resize: vertical; font-family: inherit; background: var(--tint-input-bg); }
.msg.assistant.empty { display: none; }
.tool-card { max-width: 95%; margin: 4px 0; align-self: flex-start; border-radius: 10px; padding: 8px 12px; border: 1px solid rgba(var(--surface-rgb), 0.1); font-size: calc(12px * var(--font-scale)); }
/* 连续 a2a 信封组：一级展开后逐条列出（嵌套缩进 + 左侧竖线提示层级） */
.a2a-group-wrap { display: flex; flex-direction: column; gap: 4px; margin: 4px 0; min-width: 0; }
/* 上限/中止提醒：独立可见警告气泡（不进过程框、不作为最终正文） */
.notice-wrap { display: flex; margin: 6px 0; min-width: 0; }
.notice-bubble {
  display: flex; gap: 8px; align-items: flex-start; max-width: 95%;
  background: color-mix(in srgb, var(--warn-ink, #ffcba0) 10%, transparent);
  border: 1px solid color-mix(in srgb, var(--warn-ink, #ffcba0) 28%, transparent);
  border-radius: 10px; padding: 8px 12px;
  font-size: calc(12px * var(--font-scale)); color: var(--warn-ink, #ffcba0); line-height: 1.6;
}
.notice-ico { flex-shrink: 0; line-height: 1.6; }
.notice-text { min-width: 0; }
.notice-text :deep(.cb-md) { margin: 0; }
.a2a-group-body { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.a2a-group-body:not(.single) { margin-left: 4px; padding-left: 10px; border-left: 2px solid rgba(var(--accent2-rgb), 0.35); }
.a2a-group.open { border-color: rgba(var(--accent2-rgb), 0.65); }
.tc-card { background: rgba(var(--accent-rgb), 0.1); border-color: rgba(var(--accent-rgb), 0.25); }
.tr-card { background: rgba(100,220,160,0.08); border-color: rgba(100,220,160,0.25); align-self: flex-start; }
.a2a-card { background: rgba(var(--accent2-rgb), 0.12); border-color: rgba(var(--accent2-rgb), 0.4); }
.a2a-card .tc-title { color: var(--purple-ink); }
.a2a-route { font-weight: 600; color: var(--purple-ink); text-transform: none; letter-spacing: 0; font-size: calc(12px * var(--font-scale)); }
.a2a-state { margin-left: auto; font-family: Consolas, monospace; font-size: calc(10px * var(--font-scale)); background: rgba(var(--accent2-rgb), 0.2); color: var(--purple-ink); padding: 1px 6px; border-radius: 3px; text-transform: none; }
.a2a-text { font-size: calc(12px * var(--font-scale)); line-height: 1.55; white-space: pre-wrap; margin-top: 6px; max-height: 180px; overflow-y: auto; }
.a2a-art summary { cursor: pointer; font-size: calc(11px * var(--font-scale)); opacity: .7; margin-top: 6px; user-select: none; }
.a2a-art summary::-webkit-details-marker { display: none; }
.tc-head { display: flex; gap: 6px; align-items: center; font-size: calc(11px * var(--font-scale)); text-transform: uppercase; letter-spacing: 0.5px; color: rgba(var(--text-rgb), 0.6); }
.tc-icon { font-size: calc(14px * var(--font-scale)); }
.tc-title { font-weight: 600; }
.tc-name { font-family: Consolas, monospace; font-size: calc(12px * var(--font-scale)); background: rgba(var(--shadow-rgb), 0.18); padding: 2px 8px; border-radius: 4px; color: var(--accent-ink); text-transform: none; letter-spacing: 0; margin-left: 4px; }
.tc-args { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 6px; }
.arg-chip { background: rgba(var(--shadow-rgb), 0.15); border: 1px solid rgba(var(--surface-rgb), 0.08); padding: 2px 6px; border-radius: 4px; font-family: Consolas, monospace; font-size: calc(11px * var(--font-scale)); display: inline-flex; gap: 2px; }
.ak { color: var(--purple-ink); }
.av { color: rgb(var(--text-rgb)); max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tc-error { color: #ff9090; background: rgba(255,80,80,0.15); padding: 1px 6px; border-radius: 3px; font-size: calc(10px * var(--font-scale)); }
.tr-body { font-family: Consolas, monospace; font-size: calc(11px * var(--font-scale)); background: rgba(var(--shadow-rgb), 0.12); padding: 6px 10px; border-radius: 6px; margin: 6px 0 0; white-space: pre-wrap; word-break: break-all; max-height: 300px; overflow-y: auto; color: var(--green-ink); }

/* —— 助手消息下的工具行 —— */
.tool-row { margin-top: 5px; display: flex; flex-direction: column; gap: 3px; }
.tr-summary { display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 9px; background: rgba(var(--accent-rgb), 0.08); border: 1px solid rgba(var(--accent-rgb), 0.22); cursor: pointer; font-size: calc(11px * var(--font-scale)); color: rgba(var(--text-rgb), 0.72); user-select: none; width: 100%; max-width: 100%; transition: background .15s; }
.tr-summary:hover { background: rgba(var(--accent-rgb), 0.18); }
.tr-summary:hover .tr-chev { color: var(--accent-ink); }
.tr-summary.open { background: rgba(var(--accent-rgb), 0.22); border-color: rgba(var(--accent-rgb), 0.45); color: rgba(var(--text-rgb), 0.95); }
.tr-summary.open .tr-chev { color: var(--accent-ink); }
.tr-summary.running { border-color: rgba(var(--accent-rgb), 0.55); background: rgba(var(--accent-rgb), 0.12); color: var(--accent-ink); }
.tr-summary.running .tr-icon { color: var(--accent-ink); }
.tr-summary-name { flex: 1 1 auto; min-width: 0; font-weight: 500; color: rgba(var(--text-rgb), 0.92); white-space: normal; word-break: break-word; }
.tr-status { font-size: calc(10px * var(--font-scale)); opacity: .72; flex-shrink: 0; }
.tr-items { display: flex; flex-direction: column; gap: 3px; padding-left: 2px; }
.tr-ico { font-size: calc(11px * var(--font-scale)); }
.tr-count { font-size: calc(11px * var(--font-scale)); color: rgba(var(--text-rgb), 0.65); margin-left: auto; padding-right: 4px; flex-shrink: 0; }
.tr-label { opacity: .75; }
.tr-list { display: inline-flex; gap: 2px; flex-wrap: wrap; max-width: 220px; overflow: hidden; }
.tr-chip { font-size: calc(10px * var(--font-scale)); padding: 1px 5px; border-radius: 4px; background: rgba(var(--shadow-rgb), 0.16); color: rgba(var(--text-rgb), 0.7); white-space: nowrap; }
.tr-chip.more { background: rgba(var(--accent-rgb), 0.2); color: var(--accent-ink); }
.tr-chev { color: rgba(var(--text-rgb), 0.58); font-size: calc(10px * var(--font-scale)); margin-left: 3px; flex-shrink: 0; transition: color .15s; }
.tr-item { display: flex; flex-direction: column; gap: 2px; }
.tr-pill { display: flex; align-items: center; gap: 5px; padding: 2px 7px; border-radius: 7px; background: rgba(var(--shadow-rgb), 0.18); border: 1px solid rgba(var(--surface-rgb), 0.08); cursor: pointer; font-size: calc(10.5px * var(--font-scale)); color: rgba(var(--text-rgb), 0.85); user-select: none; max-width: 100%; }
.tr-pill:hover { background: rgba(var(--shadow-rgb), 0.2); border-color: rgba(var(--accent-rgb), 0.3); }
.tr-pill.running { border-color: rgba(var(--accent-rgb), 0.55); background: rgba(var(--accent-rgb), 0.1); color: var(--accent-ink); }
.tr-pill.expanded { border-color: rgba(var(--accent-rgb), 0.4); }
.tr-icon { width: 11px; flex-shrink: 0; text-align: center; font-size: calc(10px * var(--font-scale)); transition: transform .3s; }
.tr-icon.spinning { display: inline-block; animation: tiSpin .8s linear infinite; }
@keyframes tiSpin { to { transform: rotate(360deg); } }
.tr-name { flex: 1; min-width: 0; white-space: normal; word-break: break-word; }
.tr-toggle { color: rgba(var(--text-rgb), 0.58); font-size: calc(10px * var(--font-scale)); flex-shrink: 0; }
.tr-detail { padding-left: 12px; border-left: 2px solid rgba(var(--accent-rgb), 0.2); margin-top: 2px; display: flex; flex-direction: column; gap: 3px; }
.tr-block { padding: 3px 7px; border-radius: 5px; background: rgba(var(--shadow-rgb), 0.15); border: 1px solid rgba(var(--surface-rgb), 0.07); font-size: calc(10.5px * var(--font-scale)); }
.tr-block.running { display: inline-flex; align-items: center; gap: 5px; background: rgba(var(--accent-rgb), 0.1); border-color: rgba(var(--accent-rgb), 0.3); color: var(--accent-ink); padding: 2px 7px; width: fit-content; }
.tr-arg-streaming { display: inline-flex; align-items: center; gap: 5px; color: var(--accent-ink); font-size: calc(10px * var(--font-scale)); }
.tr-arg-streaming-wrap { display: flex; flex-direction: column; gap: 2px; }
.tr-streaming-args { margin: 0; white-space: pre-wrap; word-break: break-word; font-size: calc(10px * var(--font-scale)); max-height: 180px; overflow-y: auto; color: rgb(var(--text-rgb)); opacity: .9; padding: 0 0 10px; }
.tr-filename { color: var(--green-ink); font-size: calc(10px * var(--font-scale)); font-family: Consolas, monospace; word-break: break-all; }
.tr-filename-mini { color: var(--green-ink); font-size: calc(9.5px * var(--font-scale)); font-family: Consolas, monospace; word-break: break-all; }
.tr-block-title { font-size: calc(9.5px * var(--font-scale)); opacity: .65; margin-bottom: 1px; font-family: Consolas, monospace; }
.tr-block pre { margin: 0; white-space: pre-wrap; word-break: break-word; font-size: calc(10px * var(--font-scale)); max-height: 180px; overflow-y: auto; }
.ti-spinner { width: 9px; height: 9px; border-radius: 50%; border: 1.5px solid rgba(var(--accent-rgb), 0.25); border-top-color: var(--accent); animation: tiSpin .8s linear infinite; flex-shrink: 0; display: inline-block; }

/* 子智能体过程框（agent.spawn 工具详情内嵌套）：比 tr-block 再浅一级的琥珀底，
   事件条目按类型着色（轮次灰 / 调用蓝 / 完成 绿红 / 提示黄） */
.sub-proc-block { padding: 4px 7px; }
.sub-proc { display: flex; flex-direction: column; gap: 2px; padding: 3px 5px; border-radius: 4px; background: rgba(var(--shadow-rgb), 0.12); border: 1px solid rgba(var(--surface-rgb), 0.06); font-size: calc(10px * var(--font-scale)); max-height: 220px; overflow-y: auto; }
/* 同 .process-body：防止 max-height + flex-shrink:1 把事件条目压缩 */
.sub-proc > * { flex-shrink: 0; }
.sp-item { display: flex; align-items: baseline; gap: 5px; line-height: 1.5; min-width: 0; flex-wrap: wrap; }
.sp-round { color: rgba(var(--text-rgb), 0.62); font-size: calc(9px * var(--font-scale)); }
.sp-txt { color: rgba(var(--text-rgb), 0.85); }
.sp-ico { font-size: calc(10px * var(--font-scale)); }
.sp-ico.spinning { display: inline-block; animation: tiSpin 1.2s linear infinite; }
.sp-ok { color: var(--green-ink); font-size: calc(10px * var(--font-scale)); }
.sp-ok.err { color: #e06c5f; }
.sp-args { margin: 0; white-space: pre-wrap; word-break: break-word; font-size: calc(9.5px * var(--font-scale)); font-family: Consolas, monospace; opacity: .7; max-height: 90px; overflow-y: auto; flex: 1 1 100%; padding-left: 16px; }
.sp-text { margin: 0; white-space: pre-wrap; word-break: break-word; font-size: calc(10px * var(--font-scale)); line-height: 1.55; color: rgba(var(--text-rgb), 0.9); background: rgba(var(--shadow-rgb), 0.14); border-radius: 4px; padding: 4px 7px; max-height: 180px; overflow-y: auto; flex: 1 1 100%; }
.sp-running { display: inline-flex; align-items: center; gap: 5px; color: var(--accent-ink); }

/* Share 截图缩略图：purpose=share 的截图直接挂在对话流里，点击可放大 */
.share-shots { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.share-shot { position: relative; border-radius: 6px; overflow: hidden; border: 1px solid rgba(var(--accent-rgb), 0.35); background: rgba(var(--shadow-rgb), 0.35); cursor: zoom-in; transition: transform .15s ease, box-shadow .15s ease; }
.share-shot:hover { transform: translateY(-1px); box-shadow: 0 4px 12px rgba(var(--shadow-rgb), 0.35); border-color: rgba(var(--accent-rgb), 0.6); }
.share-shot-img { display: block; max-width: 260px; max-height: 160px; width: auto; height: auto; object-fit: contain; }
.a2a-toggle { cursor: pointer; user-select: none; }
.a2a-toggle:hover { opacity: 0.85; }
.send { flex-shrink: 0; padding: 0 18px; height: 40px; min-width: 64px; line-height: 1.2; display: inline-flex; align-items: center; justify-content: center; }
/* 流式中：发送按钮变形为「停止」——虚线环旋转 + 中心方块脉冲，
   点击后 abort 后端 fetch，send() 的 catch/finally 会补 "[已停止]" 并复位状态 */
.send.stop-btn {
  padding: 0; width: 52px; min-width: 52px;
  background: linear-gradient(135deg, rgba(255,90,110,0.55), rgba(255,60,80,0.55));
  border: 1px solid rgba(255,140,150,0.7);
  color: rgb(var(--text-rgb));
  animation: stopBtnPulse 1.4s ease-in-out infinite;
}
.send.stop-btn:hover {
  transform: translateY(-1px) scale(1.03);
  box-shadow: 0 4px 18px rgba(255,80,100,0.45);
}
.send.stop-btn .stop-icon {
  position: relative; width: 14px; height: 14px; border-radius: 3px;
  background: #fff;
  box-shadow: 0 0 8px rgba(var(--surface-rgb), 0.55);
  animation: stopIconPulse 1.4s ease-in-out infinite;
}
.send.stop-btn .stop-icon::before,
.send.stop-btn .stop-icon::after {
  content: ''; position: absolute; inset: -6px; border-radius: 50%;
  border: 1.5px dashed rgba(var(--surface-rgb), 0.65);
  animation: stopRingSpin 3s linear infinite;
}
.send.stop-btn .stop-icon::after {
  inset: -10px; border-style: dotted;
  border-color: rgba(var(--surface-rgb), 0.35);
  animation: stopRingSpin 6s linear infinite reverse;
}
@keyframes stopBtnPulse {
  0%, 100% { box-shadow: 0 0 0 0 rgba(255,80,100,0.5); }
  50%       { box-shadow: 0 0 0 6px rgba(255,80,100,0); }
}
@keyframes stopIconPulse {
  0%, 100% { transform: scale(1);   opacity: 1;   }
  50%      { transform: scale(0.75); opacity: 0.85; }
}
@keyframes stopRingSpin {
  from { transform: rotate(0deg); }
  to   { transform: rotate(360deg); }
}
.empty { text-align: center; padding: 16px; font-size: calc(12px * var(--font-scale)); opacity: .7; }

.hint-right { font-size: calc(10px * var(--font-scale)); opacity: .35; align-self: flex-end; margin-left: 8px; user-select: none; pointer-events: none; }


</style>

<style>
/* —— 滚动容器内 flex 子项禁止压缩（防止 max-height 限制下 flex-shrink:1 把气泡/思考行压扁）—— */
.process-body > * { flex-shrink: 0; }
.sub-proc > * { flex-shrink: 0; }

/* —— 泡泡内 Markdown（v-html 注入的元素无法被 scoped 命中，必须用全局样式）—— */
.bubble.markdown { white-space: normal; word-break: break-word; overflow-wrap: anywhere; line-height: 1.6; }
.bubble.markdown > :first-child { margin-top: 0 !important; }
.bubble.markdown > :last-child { margin-bottom: 0 !important; }
/* ChatBody 的 Markdown 段包裹层：保持与原「直接子元素」一致的间距表现 */
.bubble.markdown > .cb-md { margin: 0; }
.bubble.markdown > .cb-md > :first-child { margin-top: 0 !important; }
.bubble.markdown > .cb-md > :last-child { margin-bottom: 0 !important; }

/* —— 段落 —— */
.bubble.markdown p { margin: 0 0 6px; line-height: 1.65; }
.bubble.markdown p:last-child { margin-bottom: 0; }
.bubble.markdown br { display: block; }

/* —— 标题 —— */
.bubble.markdown h1, .bubble.markdown h2, .bubble.markdown h3,
.bubble.markdown h4, .bubble.markdown h5, .bubble.markdown h6 {
  margin: 10px 0 5px; line-height: 1.35; font-weight: 600; color: inherit;
}
.bubble.markdown h1 { font-size: calc(15px * var(--font-scale)); border-bottom: 1px solid rgba(var(--surface-rgb), 0.1); padding-bottom: 3px; }
.bubble.markdown h2 { font-size: calc(14px * var(--font-scale)); border-bottom: 1px solid rgba(var(--surface-rgb), 0.08); padding-bottom: 2px; }
.bubble.markdown h3 { font-size: calc(13px * var(--font-scale)); }
.bubble.markdown h4, .bubble.markdown h5, .bubble.markdown h6 { font-size: calc(12px * var(--font-scale)); opacity: .9; }
.bubble.markdown h1:first-child, .bubble.markdown h2:first-child, .bubble.markdown h3:first-child { margin-top: 0; }

/* —— 列表 —— */
.bubble.markdown ul, .bubble.markdown ol { margin: 4px 0 6px; padding-left: 20px; }
.bubble.markdown li { margin: 2px 0; line-height: 1.55; }
.bubble.markdown li > ul, .bubble.markdown li > ol { margin: 2px 0; }

/* —— 行内代码（去掉背景填充色，仅保留等宽字体与文字色） —— */
.bubble.markdown code {
  font-family: Consolas, "Courier New", monospace; font-size: calc(11.5px * var(--font-scale));
  background: transparent; padding: 1px 5px; border-radius: 4px; color: var(--code-ink);
  word-break: break-word;
}

/* 消息内可点击的工作区文件引用：用绿色与蓝色超链接区分，手型 + 下划线 */
.bubble.markdown .chat-file-ref {
  cursor: pointer; color: var(--green-ink);
  text-decoration: underline; text-underline-offset: 2px;
}
.bubble.markdown .chat-file-ref code {
  background: transparent; padding: 0 2px; border-radius: 3px; color: inherit;
}
.bubble.markdown .chat-file-ref:hover { opacity: 0.82; }
/* 文件夹地址：绿色系不变，虚线下划线与文件引用区分 */
.bubble.markdown .chat-file-ref[data-kind="dir"] { text-decoration-style: dashed; }

/* —— 代码块 —— */
.bubble.markdown pre {
  background: var(--code-tint-pre); padding: 10px 12px; border-radius: 6px;
  overflow-x: auto; margin: 6px 0; border: 1px solid rgba(var(--surface-rgb), 0.1);
  max-height: 400px;
}
.bubble.markdown pre code { background: none; padding: 0; color: rgb(var(--text-rgb)); font-size: calc(11.5px * var(--font-scale)); white-space: pre; word-break: normal; }

/* —— 引用块 —— */
.bubble.markdown blockquote {
  margin: 6px 0; padding: 4px 12px; border-left: 3px solid rgba(var(--accent-rgb), 0.5);
  background: rgba(var(--accent-rgb), 0.08); color: rgba(var(--text-rgb), 0.85); border-radius: 0 6px 6px 0;
}
.bubble.markdown blockquote p { margin: 0; }

/* —— 链接（核心：默认 target=_blank 由 JS 注入，这里管视觉）—— */
.bubble.markdown a {
  color: var(--accent-ink);
  text-decoration: underline;
  text-underline-offset: 2px;
  transition: color .15s, background-color .15s;
  word-break: break-all;
  padding: 0 1px;
  border-radius: 3px;
}
.bubble.markdown a:hover {
  color: var(--purple-ink);
  background: rgba(var(--accent-rgb), 0.12);
}
.bubble.markdown a:active { color: #ffb088; }
/* 外链提示小箭头（通过 CSS ::after，避免污染 HTML） */
.bubble.markdown a[href^="http"]::after {
  content: '↗';
  display: inline-block;
  margin-left: 1px;
  font-size: calc(9px * var(--font-scale));
  opacity: .6;
  vertical-align: super;
  text-decoration: none;
}

/* —— 分割线 —— */
.bubble.markdown hr { border: none; border-top: 1px solid rgba(var(--surface-rgb), 0.12); margin: 10px 0; }

/* —— 加粗 / 斜体 / 删除线 —— */
.bubble.markdown strong { font-weight: 700; color: inherit; }
.bubble.markdown em { font-style: italic; }
.bubble.markdown del, .bubble.markdown s { text-decoration: line-through; opacity: .55; }

/* —— 表格 —— */
.bubble.markdown table {
  border-collapse: collapse; border: 1px solid rgba(var(--surface-rgb), 0.3);
  background: var(--code-tint-bg); margin: 8px 0; font-size: calc(11.5px * var(--font-scale));
  width: max-content; max-width: 100%; border-radius: 6px; overflow: auto; display: block;
}
.bubble.markdown th, .bubble.markdown td {
  border: 1px solid rgba(var(--surface-rgb), 0.28); padding: 5px 9px;
  text-align: left; vertical-align: top; max-width: 350px;
}
.bubble.markdown th {
  background: var(--code-tint-strong); font-weight: 600;
  border-bottom: 2px solid rgba(var(--surface-rgb), 0.4); white-space: nowrap;
}
/* 正文行统一使用表格底色，不做隔行变色 */

/* 科技白主题：对话区表格底色调浅，避免偏深的蓝灰块 */
html[data-theme="tech-white"] .bubble.markdown table { background: rgba(var(--surface-rgb), 0.03); }
html[data-theme="tech-white"] .bubble.markdown th { background: rgba(var(--surface-rgb), 0.09); }
html[data-theme="tech-white"] .bubble.markdown th,
html[data-theme="tech-white"] .bubble.markdown td { border-color: rgba(var(--surface-rgb), 0.16); }
html[data-theme="tech-white"] .bubble.markdown th { border-bottom-color: rgba(var(--surface-rgb), 0.28); }

/* —— 图片 —— */
.bubble.markdown img { max-width: 100%; border-radius: 6px; margin: 4px 0; border: 1px solid rgba(var(--surface-rgb), 0.1); display: inline-block; }

/* —— GFM task list —— */
.bubble.markdown li input[type="checkbox"] { margin-right: 5px; vertical-align: middle; accent-color: var(--accent); }
.bubble.markdown li input[type="checkbox"] + * { vertical-align: middle; }

/* —— details/summary —— */
.bubble.markdown details { margin: 4px 0; border: 1px solid rgba(var(--surface-rgb), 0.1); border-radius: 6px; overflow: hidden; }
.bubble.markdown summary {
  cursor: pointer; padding: 6px 10px; background: rgba(var(--shadow-rgb), 0.12);
  font-size: calc(11.5px * var(--font-scale)); color: rgba(var(--text-rgb), 0.8); user-select: none;
  list-style: none; outline: none;
}
.bubble.markdown summary::-webkit-details-marker { display: none; }
.bubble.markdown summary::before { content: '▶'; display: inline-block; margin-right: 6px; font-size: calc(9px * var(--font-scale)); transition: transform .15s; }
.bubble.markdown details[open] > summary::before { content: '▼'; }
.bubble.markdown details > *:not(summary) { padding: 6px 10px; }

/* —— kbd —— */
.bubble.markdown kbd {
  font-family: Consolas, "Courier New", monospace; font-size: calc(11px * var(--font-scale));
  background: rgba(var(--surface-rgb), 0.08); border: 1px solid rgba(var(--surface-rgb), 0.25);
  border-radius: 4px; padding: 1px 5px; color: rgb(var(--text-rgb));
}

/* —— 流式输出光标 —— */
.bubble.markdown .stream-cursor,
.stream-cursor {
  display: inline-block;
  margin-left: 2px;
  color: var(--accent);
  font-weight: 700;
  animation: cursorBlink 1s steps(2) infinite;
}
@keyframes cursorBlink { 0%, 100% { opacity: 1; } 50% { opacity: 0; } }

.ctx-menu {
  position: fixed; z-index: 9999; min-width: 120px;
  background: rgba(var(--node-bg-rgb), 0.96); border: 1px solid rgba(var(--surface-rgb), 0.14);
  border-radius: 8px; padding: 4px; box-shadow: 0 8px 24px rgba(var(--shadow-rgb), 0.45);
  display: flex; flex-direction: column; gap: 2px;
}
.ctx-menu button {
  appearance: none; border: 0; background: transparent; color: rgb(var(--text-rgb));
  font-size: calc(12px * var(--font-scale)); text-align: left; padding: 6px 10px; border-radius: 6px; cursor: pointer;
}
.ctx-menu button:hover { background: rgba(var(--accent-rgb), 0.2); }

/* —— 消息右键菜单 —— */
.msg-ctx-menu {
  position: fixed;
  min-width: 240px;
  max-width: 320px;
  padding: 6px;
  z-index: 9999;
  background: rgba(var(--node-bg-rgb), 0.98);
  border: 1px solid rgba(var(--surface-rgb), 0.14);
  border-radius: 10px;
  box-shadow: 0 12px 40px rgba(var(--shadow-rgb), 0.55);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
}
.msg-ctx-item {
  display: flex; align-items: center; gap: 8px;
  padding: 8px 12px; border-radius: 6px; font-size: calc(13px * var(--font-scale));
  cursor: pointer; transition: background .15s;
}
.msg-ctx-item:hover { background: rgba(var(--accent-rgb), 0.2); }
.msg-ctx-icon { font-size: calc(14px * var(--font-scale)); }
/* —— 对话输入框右键菜单：更紧凑，右侧挂快捷键提示 —— */
.input-ctx-menu { min-width: 200px; max-width: 260px; }
.msg-ctx-kbd {
  margin-left: auto;
  font-family: Consolas, monospace;
  font-size: calc(11px * var(--font-scale));
  opacity: .45;
  letter-spacing: .3px;
}
.msg-ctx-item.is-disabled { opacity: .45; }

/* 消息操作状态提示（右上角浮动） */
.msg-op-status {
  position: absolute;
  top: 10px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 20;
  padding: 8px 14px;
  border-radius: 8px;
  background: rgba(var(--node-bg-rgb), 0.95);
  border: 1px solid rgba(var(--accent-rgb), 0.35);
  color: rgb(var(--text-rgb));
  font-size: calc(12px * var(--font-scale));
  box-shadow: 0 8px 24px rgba(var(--shadow-rgb), 0.5);
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
  animation: toastFadeIn .2s ease-out;
  pointer-events: none;
}
@keyframes toastFadeIn { from { opacity: 0; transform: translate(-50%, -4px); } to { opacity: 1; transform: translate(-50%, 0); } }

/* —— 文件操作历史还原对话框 —— */
.modal-backdrop {
  position: fixed; inset: 0;
  background: rgba(var(--shadow-rgb), 0.5);
  backdrop-filter: blur(4px);
  -webkit-backdrop-filter: blur(4px);
  display: flex; align-items: center; justify-content: center;
  z-index: 1500;
}
.modal {
  background: rgba(var(--node-bg-rgb), 0.98);
  border: 1px solid rgba(var(--surface-rgb), 0.14);
  border-radius: 14px;
  box-shadow: 0 20px 60px rgba(var(--shadow-rgb), 0.6);
}
.modal.file-ops-modal {
  width: 900px;
  max-width: 94vw;
  max-height: 86vh;
  display: flex; flex-direction: column;
  overflow: hidden;
  /* 去掉透出的灰色底色，跟随主题面板底色 */
  background: var(--panel-bg);
}
/* 去掉说明文字横条的灰色填充 */
.modal.file-ops-modal .modal-sub {
  background: transparent;
}
.modal-header {
  display: flex; align-items: center; gap: 12px;
  padding: 12px 16px;
  border-bottom: 1px solid rgba(var(--surface-rgb), 0.08);
}
.modal-title { font-size: calc(15px * var(--font-scale)); font-weight: 600; flex: 1; }
.modal-sub {
  padding: 8px 16px; font-size: calc(12px * var(--font-scale)); color: rgba(var(--text-rgb), 0.6);
  background: rgba(var(--shadow-rgb), 0.15);
  border-bottom: 1px solid rgba(var(--surface-rgb), 0.06);
  line-height: 1.5;
}
.modal-body { flex: 1; overflow-y: auto; padding: 12px 16px; display: flex; flex-direction: column; gap: 10px; }

/* —— 编辑用户消息对话框 —— */
.modal.edit-msg-modal {
  width: 560px;
  max-width: 94vw;
  max-height: 86vh;
  display: flex; flex-direction: column;
  overflow: hidden;
  /* 去掉透出的灰色底色，跟随主题面板底色 */
  background: var(--panel-bg);
}
/* 去掉说明文字横条的灰色填充 */
.modal.edit-msg-modal .modal-sub {
  background: transparent;
}
.edit-msg-ta { min-height: 120px; resize: vertical; font-family: inherit; }
.edit-msg-actions {
  display: flex; justify-content: flex-end; gap: 8px;
  padding: 12px 16px; border-top: 1px solid rgba(var(--surface-rgb), 0.08);
}

/* 工具栏 */
.ops-toolbar {
  display: flex; align-items: center; justify-content: space-between;
  gap: 10px; padding: 6px 0;
  border-bottom: 1px solid rgba(var(--surface-rgb), 0.06);
  margin-bottom: 4px;
}
.cb {
  display: inline-flex; align-items: center; gap: 6px;
  font-size: calc(12px * var(--font-scale)); cursor: pointer; user-select: none;
}
.cb input[type="checkbox"] { cursor: pointer; }

/* 操作列表 */
.ops-list { display: flex; flex-direction: column; gap: 4px; }
.op-row {
  display: flex; align-items: center; gap: 8px;
  padding: 6px 8px; border-radius: 8px;
  background: transparent;
  border: 1px solid rgba(var(--surface-rgb), 0.1);
  font-size: calc(12px * var(--font-scale));
  transition: background .15s;
}
.op-row:hover { background: rgba(var(--surface-rgb), 0.08); }
.op-row.restored { opacity: .55; }
.op-row .op-cb { flex-shrink: 0; }
.op-ico { font-size: calc(14px * var(--font-scale)); flex-shrink: 0; }
.op-type { font-weight: 600; color: var(--accent-ink); flex-shrink: 0; }
.op-agent {
  font-size: calc(11px * var(--font-scale)); padding: 1px 6px; border-radius: 4px;
  background: rgba(var(--accent2-rgb), 0.15); color: var(--purple-ink);
  flex-shrink: 0; max-width: 120px; overflow: hidden;
  text-overflow: ellipsis; white-space: nowrap;
}
.op-path {
  flex: 1; min-width: 0;
  font-family: Consolas, monospace; font-size: calc(11.5px * var(--font-scale));
  color: rgba(var(--text-rgb), 0.85);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.op-time {
  font-family: Consolas, monospace; font-size: calc(10.5px * var(--font-scale));
  color: rgba(var(--text-rgb), 0.62); flex-shrink: 0;
}
.op-restore { flex-shrink: 0; }
.op-restored-tag {
  font-size: calc(11px * var(--font-scale)); padding: 2px 8px; border-radius: 4px;
  background: rgba(100,220,160,0.15); color: var(--green-ink);
  flex-shrink: 0;
}

/* 空/加载状态 */
.ops-loading, .ops-empty {
  padding: 24px; text-align: center; font-size: calc(13px * var(--font-scale)); opacity: .7;
}
.restore-result {
  padding: 8px 12px; border-radius: 8px; font-size: calc(12px * var(--font-scale));
  background: rgba(var(--accent-rgb), 0.12);
  border: 1px solid rgba(var(--accent-rgb), 0.3);
  color: rgba(var(--text-rgb), 0.9);
  word-break: break-word;
}

/* 按钮变体 */
.btn.sm.danger {
  background: rgba(255,80,80,0.15);
  color: #ff9090;
  border-color: rgba(255,80,80,0.25);
}
.btn.sm.danger:hover { background: rgba(255,80,80,0.28); }
.btn.sm.danger:disabled { opacity: .4; cursor: not-allowed; }
.btn.sm.ghost { padding: 3px 8px; font-size: calc(11px * var(--font-scale)); background: transparent; }
.btn.sm.ghost:hover { background: rgba(var(--surface-rgb), 0.08); }

/* 图片浮窗：窗口尺寸 ≠ 图片缩放；8 方向边界改大小 */
.lb-float {
  position: fixed; z-index: 10000;
  background: rgba(var(--node-bg-rgb), 0.98);   /* 主题化弹层底 */
  border: 1px solid rgba(var(--surface-rgb), 0.28);
  border-radius: 10px;
  box-shadow: 0 12px 36px rgba(var(--shadow-rgb), 0.55), 0 2px 8px rgba(var(--shadow-rgb), 0.3);
  user-select: none;
  animation: lbFloatIn .16s ease-out;
  cursor: default;
  display: flex;
  flex-direction: column;
  overflow: hidden; /* 让 body 的 overflow:hidden 能生效，同时圆角能裁剪内容 */
  color: var(--text);  /* 主题化前景色：保证与背景对比度 */
}
.lb-titlebar {
  height: 32px; flex-shrink: 0;
  display: flex; align-items: center; gap: 6px;
  padding: 0 8px 0 10px;
  background: linear-gradient(180deg, rgba(var(--node-bg-rgb), 0.95), rgba(var(--node-bg-rgb), 0.8));
  border-bottom: 1px solid rgba(var(--surface-rgb), 0.18);
  cursor: grab;
  font-size: calc(12px * var(--font-scale));
  line-height: 1;
  border-radius: 10px 10px 0 0;
}
.lb-titlebar:active { cursor: grabbing; }
.lb-titlebar-icon { font-size: 13px; opacity: 0.85; }
.lb-titlebar-text { flex: 1; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; opacity: 0.9; display: inline-flex; align-items: center; gap: 6px; }
.lb-zoom-pct {
  font-variant-numeric: tabular-nums;
  font-size: calc(11px * var(--font-scale));
  padding: 1px 6px;
  background: rgba(var(--accent-rgb), 0.18);
  color: rgb(var(--accent));
  border-radius: 999px;
  border: 1px solid rgba(var(--accent-rgb), 0.3);
}
.lb-close {
  width: 24px; height: 24px; border-radius: 6px;
  background: transparent; border: 1px solid transparent;
  color: rgb(var(--text-rgb));
  cursor: pointer; font-size: calc(12px * var(--font-scale)); line-height: 1;
  display: inline-flex; align-items: center; justify-content: center;
  transition: background .12s, border-color .12s, color .12s;
}
.lb-close:hover { background: rgba(255,80,80,0.22); border-color: rgba(255,80,80,0.48); color: #ff9090; }
.lb-titlebar-name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
.lb-reveal {
  width: 24px; height: 24px; border-radius: 6px; flex-shrink: 0;
  background: transparent; border: 1px solid transparent;
  color: rgb(var(--text-rgb)); opacity: 0.85;
  cursor: pointer; font-size: calc(12px * var(--font-scale)); line-height: 1;
  display: inline-flex; align-items: center; justify-content: center;
  transition: background .12s, border-color .12s, color .12s, opacity .12s;
}
.lb-reveal:hover { background: rgba(var(--accent-rgb), 0.18); border-color: rgba(var(--accent-rgb), 0.35); color: rgb(var(--accent)); opacity: 1; }
.lb-body {
  flex: 1;
  padding: 8px;
  background: rgba(var(--node-bg-rgb), 0.95); /* 与浮窗背景一致的主题色 */
  display: flex; align-items: center; justify-content: center;
  overflow: hidden; /* 阻止原生滚动 —— 放大图用鼠标拖拽平移看（自定义 pan） */
  border-radius: 0 0 10px 10px;
  min-height: 0; /* 让 flex 子元素能正确收缩 */
  cursor: grab;
}
.lb-body:active { cursor: grabbing; }
.lb-img {
  width: 100%; height: 100%;
  object-fit: contain;  /* 窗口多大，图片按比例填满多大 */
  border-radius: 6px;
  display: block;
  pointer-events: none;   /* wheel / mousedown 事件冒泡到 .lb-body */
  transform-origin: center center;  /* 缩放以 body 中心为原点（pan 叠加在 translate 上） */
  transition: none;      /* 滚轮缩放要即时响应 */
}
/* —— 8 方向 resize handles —— */
/* 边条：粗 6px，hover 时变色 + 加粗到 8px 以便抓取 */
.lb-edge {
  position: absolute;
  z-index: 3;
  background: transparent;
  transition: background .12s;
}
.lb-edge:hover { background: rgba(var(--accent-rgb), 0.35); }
.lb-n { top: 0; left: 6px; right: 6px; height: 6px; cursor: ns-resize; }
.lb-s { bottom: 0; left: 6px; right: 6px; height: 6px; cursor: ns-resize; }
.lb-e { right: 0; top: 6px; bottom: 6px; width: 6px; cursor: ew-resize; }
.lb-w { left: 0; top: 6px; bottom: 6px; width: 6px; cursor: ew-resize; }
/* 角：12×12 点击热区，比视觉 6px 大，更易抓取 */
.lb-corner {
  position: absolute;
  z-index: 4;
  width: 12px; height: 12px;
  background: transparent;
}
.lb-corner::before {
  content: '';
  position: absolute; inset: 2px;
  background: rgba(var(--accent-rgb), 0);
  border-radius: 2px;
  transition: background .12s;
}
.lb-corner:hover::before { background: rgba(var(--accent-rgb), 0.55); }
.lb-nw { top: 0; left: 0; cursor: nwse-resize; }
.lb-ne { top: 0; right: 0; cursor: nesw-resize; }
.lb-sw { bottom: 0; left: 0; cursor: nesw-resize; }
.lb-se { bottom: 0; right: 0; cursor: nwse-resize; }
@keyframes lbFloatIn {
  from { opacity: 0; transform: scale(0.94); }
  to { opacity: 1; transform: scale(1); }
}
</style>
