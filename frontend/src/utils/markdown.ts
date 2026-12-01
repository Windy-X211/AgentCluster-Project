import { marked } from 'marked'
import katex from 'katex'
import { API_BASE } from './env'
import { parseVizSegments, hasVizSegment } from '@/extensions/viz-parse'

marked.setOptions({
  gfm: true,
  breaks: true,
  // @ts-expect-error marked v15+ 支持 autolink
  autolink: true,   // 自动把裸 http(s) URL 转为 <a> 标签
})

/**
 * 流式 markdown 补丁：在渲染前修复常见的不完整情况。
 * 只做"安全且精准"的补丁，绝不破坏已闭合的正常 markdown。
 */
function patchStreamingMarkdown(text: string): string {
  if (!text) return text

  let result = text

  // 1. 修复未闭合的代码块：统计 ``` 行数量，奇数补一个闭合
  //    只匹配行首的 ```（可能带语言标记），这样不会误匹配代码块内的 ``` 文本
  const codeFenceMatches = result.match(/^```/gm)
  if (codeFenceMatches && codeFenceMatches.length % 2 !== 0) {
    result = result.trimEnd() + '\n```'
  }

  // 2. 修复未闭合的行内反引号：在"代码块外"统计 `，奇数补一个
  //    先用正则剥离成对的代码块，剩下的内容里统计反引号
  const codeBlockStripped = result.replace(/^```[\s\S]*?```/gm, '')
  const backtickMatches = codeBlockStripped.match(/`/g)
  if (backtickMatches && backtickMatches.length % 2 !== 0) {
    result = result.trimEnd() + '`'
  }

  // 3. 修复最后一行的悬空链接：只在最后一行、且整行就是不完整链接时才补
  //    正常 markdown 的完整链接 [text](url) 已经闭合，不会匹配 $
  const lastLineIdx = result.lastIndexOf('\n')
  const lastLine = lastLineIdx >= 0 ? result.slice(lastLineIdx + 1) : result
  // 仅在最后一行"全部"是不完整链接/图片语法时才处理（更保守）
  const openLinkMatch = lastLine.match(/^!?\[([^\]]*)\]\(([^)]*)$/)
  if (openLinkMatch) {
    const replacement = openLinkMatch[0] + ')'
    result = result.slice(0, result.length - lastLine.length) + replacement
  }

  // 4. 修复流式中未闭合的块级公式：$$ 与 \[ 数量不配对时补闭合
  //    在代码块/行内代码之外统计，避免代码里的 $$(shell PID) 误触发
  const strippedForMath = result.replace(/^```[\s\S]*?^```/gm, '').replace(/`[^`\n]*`/g, '')
  const dollarCount = (strippedForMath.match(/\$\$/g) || []).length
  if (dollarCount % 2 !== 0) {
    result += '\n$$'
  }
  const openBrackets = (strippedForMath.match(/\\\[/g) || []).length
  const closeBrackets = (strippedForMath.match(/\\\]/g) || []).length
  if (openBrackets > closeBrackets) {
    result += '\n\\]'
  }

  // 5. 修复流式中未闭合的行内公式 $...$：只看最后一行（生成中的公式必在末尾），
  //    单 $ 为奇数且其后的内容"像 LaTeX"（含 \命令 或 ^/_ 上下标）才补闭合；
  //    特征要求可避免把货币金额（"$5 和 $1"）误补成公式
  const nlIdx = result.lastIndexOf('\n')
  const tailLine = result.slice(nlIdx + 1)
  const singleDollarCount = (tailLine.replace(/\$\$/g, '').match(/\$/g) || []).length
  if (singleDollarCount % 2 === 1) {
    const tail = tailLine.slice(tailLine.lastIndexOf('$') + 1)
    if (/(\\[a-zA-Z]+|[_^])/.test(tail)) {
      result += '$'
    }
  }

  // 6. 修复流式中未闭合的行内公式 \(...\)：同上，仅在末尾且像 LaTeX 时补 \)
  if ((tailLine.match(/\\\(/g) || []).length > (tailLine.match(/\\\)/g) || []).length) {
    const tail = tailLine.slice(tailLine.lastIndexOf('\\(') + 2)
    if (/(\\[a-zA-Z]+|[_^])/.test(tail)) {
      result += '\\)'
    }
  }

  return result
}

// —— 数学公式（LaTeX/KaTeX）支持 ——
interface MathSeg { display: boolean; tex: string }

/** 扫描文本，把 LaTeX 公式替换为占位符（%%KBX{n}%%）。
 *  跳过围栏代码块与行内代码，避免把代码里的 $ 误当公式；
 *  占位符为纯 ASCII 文本，可安全穿过 marked 与 sanitizeHtml，渲染后统一还原成 KaTeX HTML。 */
function extractMathSegments(src: string): { text: string; segs: MathSeg[] } {
  // 快速通道：不含 $ 也不含 \( \[ 定界符时原样返回
  if (!src.includes('$') && !src.includes('\\(') && !src.includes('\\[')) {
    return { text: src, segs: [] }
  }
  const segs: MathSeg[] = []
  const placeholder = (display: boolean, tex: string): string => {
    segs.push({ display, tex })
    return `%%KBX${segs.length - 1}%%`
  }
  let out = ''
  let i = 0
  const n = src.length
  while (i < n) {
    // 围栏代码块整体跳过（未闭合时跳到结尾）
    if (src.startsWith('```', i)) {
      const end = src.indexOf('```', i + 3)
      const stop = end < 0 ? n : end + 3
      out += src.slice(i, stop)
      i = stop
      continue
    }
    const ch = src[i]
    // 行内代码整体跳过（支持多反引号围栏）
    if (ch === '`') {
      let run = 1
      while (src[i + run] === '`') run++
      const fence = '`'.repeat(run)
      const end = src.indexOf(fence, i + run)
      const stop = end < 0 ? i + run : end + run
      out += src.slice(i, stop)
      i = stop
      continue
    }
    // 块级公式 $$...$$（可跨行）
    if (src.startsWith('$$', i)) {
      const end = src.indexOf('$$', i + 2)
      if (end < 0) { out += src[i]; i++; continue }
      const tex = src.slice(i + 2, end).trim()
      out += tex ? placeholder(true, tex) : src.slice(i, end + 2)
      i = end + 2
      continue
    }
    // 块级公式 \[...\]
    if (src.startsWith('\\[', i)) {
      const end = src.indexOf('\\]', i + 2)
      if (end < 0) { out += src.slice(i, i + 2); i += 2; continue }
      const tex = src.slice(i + 2, end).trim()
      out += tex ? placeholder(true, tex) : src.slice(i, end + 2)
      i = end + 2
      continue
    }
    // 行内公式 \(...\)
    if (src.startsWith('\\(', i)) {
      const end = src.indexOf('\\)', i + 2)
      if (end < 0) { out += src.slice(i, i + 2); i += 2; continue }
      const tex = src.slice(i + 2, end).trim()
      out += tex ? placeholder(false, tex) : src.slice(i, end + 2)
      i = end + 2
      continue
    }
    // 行内公式 $...$（不跨行；开界后与闭界前不能是空白，防误伤货币金额）
    if (ch === '$') {
      const next = src[i + 1]
      if (next && next !== ' ' && next !== '\t' && next !== '\n' && next !== '$') {
        let j = i + 1
        let close = -1
        while (j < n) {
          const c = src[j]
          if (c === '\n') break
          if (c === '$') { close = j; break }
          j += c === '\\' ? 2 : 1
        }
        if (close > i + 1) {
          const tex = src.slice(i + 1, close)
          const lastCh = tex[tex.length - 1]
          // 含 CJK 中文 → 视为正文里的普通 $（货币/误写），不当公式解析，避免 KaTeX 对中文刷 math-mode 警告
          const hasCjk = /[\u4e00-\u9fff\uff00-\uffef]/.test(tex)
          if (!hasCjk && lastCh !== ' ' && lastCh !== '\t') {
            out += placeholder(false, tex)
            i = close + 1
            continue
          }
        }
      }
      out += src[i]
      i++
      continue
    }
    out += src[i]
    i++
  }
  return { text: out, segs }
}

/** 判断 TeX 是否为"流式截断"形态：末尾悬空 token（不完整命令/开括号/上下标）或花括号未配平。
 *  截断形态走剥尾重试（渲染已到达的部分），避免 KaTeX 红色 error 逐帧闪烁。 */
function looksTruncated(tex: string): boolean {
  if (/\\[a-zA-Z]*$/.test(tex)) return true
  if (/[_^]$/.test(tex)) return true
  let depth = 0
  for (const c of tex) {
    if (c === '{') depth++
    else if (c === '}') depth--
  }
  if (depth > 0) return true
  let paren = 0
  for (const c of tex) {
    if (c === '[') paren++
    else if (c === ']') paren--
  }
  return paren > 0
}

/** 单条公式渲染：完整公式正常渲染（真实语法错误才显示 KaTeX 红标）；
 *  截断公式剥掉末尾悬空 token 重试，渲染出"已生成的部分"，等下一帧补全。 */
function renderTex(tex: string, display: boolean): string {
  // strict:false 关闭 KaTeX 对 unicodeTextInMathMode 等的 strict 告警刷屏（中文误入公式时不再逐条写 console/主日志）
  const opts = { throwOnError: true, displayMode: display, strict: false } as const
  if (!looksTruncated(tex)) {
    try {
      return katex.renderToString(tex, opts)
    } catch {
      return katex.renderToString(tex, { ...opts, throwOnError: false })
    }
  }
  let t = tex.trimEnd()
  for (let i = 0; i < 14 && t; i++) {
    try {
      return katex.renderToString(t, opts)
    } catch {
      const m = t.match(/(\\[a-zA-Z]+|\\[\s\S]|[\s\S])\s*$/)
      if (!m || m.index === undefined) break
      t = t.slice(0, m.index).trimEnd()
    }
  }
  return ''
}

/** 把占位符替换回 KaTeX 渲染出的 HTML（KaTeX 输出可信，无需再过 sanitize）。 */
function restoreMath(html: string, segs: MathSeg[]): string {
  if (!segs.length) return html
  return html.replace(/%%KBX(\d+)%%/g, (m, idxStr) => {
    const seg = segs[parseInt(idxStr, 10)]
    if (!seg) return m
    try {
      return renderTex(seg.tex, seg.display)
    } catch {
      return escHtml(seg.tex)
    }
  })
}

const ALLOWED_TAGS: Record<string, string[]> = {
  h1: ['align'],

  h2: ['align'],
  h3: ['align'],
  h4: ['align'],
  h5: ['align'],
  h6: ['align'],
  p: [],
  br: [],
  hr: [],
  blockquote: [],
  ul: ['align'],
  ol: ['align', 'start'],
  li: ['value'],
  em: [],
  strong: [],
  s: [],
  del: [],
  code: ['class'],
  pre: [],
  a: ['href', 'title', 'target', 'rel'],
  img: ['src', 'alt', 'title', 'width', 'height', 'align'],
  table: [],
  thead: [],
  tbody: [],
  tfoot: [],
  tr: [],
  th: ['align', 'colspan', 'rowspan'],
  td: ['align', 'colspan', 'rowspan'],
  span: ['class', 'style'],
  input: ['type', 'checked', 'disabled'],
  details: [],
  summary: [],
  kbd: [],
}

const SAFE_STYLES = [
  'color',
  'font-family',
  'font-size',
  'font-style',
  'font-weight',
  'text-align',
  'text-decoration',
  'background-color',
  'background',
  'border',
  'border-color',
  'border-radius',
  'border-style',
  'border-width',
  'margin',
  'margin-top',
  'margin-bottom',
  'margin-left',
  'margin-right',
  'padding',
  'padding-top',
  'padding-bottom',
  'padding-left',
  'padding-right',
  'display',
  'opacity',
]

function escHtml(s: string): string {
  return s
    .replace(/&(?!#?\w+;)/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function safeAttr(name: string, value: string, allowed: Set<string>): string {
  const v = value.trim()
  if (name === 'href') {
    if (!/^(https?:|mailto:|#|\/)/i.test(v)) return ''
    if (/\s|javascript:|data:|vbscript:|file:/i.test(v)) return ''
  } else if (name === 'src') {
    if (!/^(https?:|data:image\/(png|jpe?g|gif|webp|svg\+xml)|blob:|#|\/)/i.test(v)) return ''
  } else if (name === 'target') {
    return v === '_blank' ? ' target="_blank" rel="noopener noreferrer"' : ''
  } else if (name === 'style') {
    const safe = v
      .split(';')
      .map(part => {
        const idx = part.indexOf(':')
        if (idx < 0) return ''
        const prop = part.slice(0, idx).trim().toLowerCase()
        const val = part.slice(idx + 1).trim()
        if (!SAFE_STYLES.includes(prop)) return ''
        if (/\burl\s*\(|expression\s*\(|behavior\s*:/i.test(val)) return ''
        return `${prop}:${val}`
      })
      .filter(Boolean)
      .join(';')
    return safe ? ` style="${escHtml(safe)}"` : ''
  }
  return ` ${name}="${escHtml(v)}"`
}

function sanitizeHtml(html: string): string {
  let out = ''
  let i = 0
  while (i < html.length) {
    const lt = html.indexOf('<', i)
    if (lt < 0) {
      out += escHtml(html.slice(i))
      break
    }
    out += escHtml(html.slice(i, lt))
    const isClose = html[lt + 1] === '/'
    const isSelfClose = html[lt + 1] === '!' || html[lt + 1] === '?'
    const close = html.indexOf('>', lt)
    if (close < 0) {
      out += escHtml(html.slice(lt))
      break
    }
    const tagContent = html.slice(lt, close + 1)
    out += isSelfClose ? escHtml(tagContent) : sanitizeTag(tagContent, isClose)
    i = close + 1
  }
  return out
}

function sanitizeTag(tag: string, isClose: boolean): string {
  let body = tag.slice(1)
  if (isClose) {
    const name = body.slice(1, body.length - 1).toLowerCase().trim()
    return ALLOWED_TAGS[name] ? tag : escHtml(tag)
  }
  const end = body.lastIndexOf('>')
  if (end <= 0) return escHtml(tag)
  const inner = body.slice(0, end)
  const selfClose = inner.endsWith('/')
  const headMatch = inner.match(/^([a-zA-Z][a-zA-Z0-9-]*)([\s\S]*)$/)
  if (!headMatch) return escHtml(tag)
  const name = headMatch[1].toLowerCase()
  if (!(name in ALLOWED_TAGS)) return escHtml(tag)
  const allowed = new Set(ALLOWED_TAGS[name])
  const attrs = (headMatch[2] || '').match(/([\w-]+)(?:\s*=\s*"([^"]*)"|'([^']*)')?/g)
  let attrStr = ''
  if (attrs) {
    for (const a of attrs) {
      const m = a.match(/^([\w-]+)(?:\s*=\s*"([^"]*)"|'([^']*)')?$/)
      if (!m) continue
      const an = m[1].toLowerCase()
      if (!allowed.has(an)) continue
      const val = m[2] ?? m[3] ?? ''
      attrStr += safeAttr(an, val, allowed)
    }
  }
  return selfClose ? `<${name}${attrStr}/>` : `<${name}${attrStr}>`
}

/** 单次渲染：流式补丁 → 公式提取 → marked → 消毒 → 外链处理 → 公式还原 */
function _renderOnce(src: string): string {
  const patched = patchStreamingMarkdown(src)
  const { text: withPh, segs } = extractMathSegments(patched)
  const html = marked.parse(withPh, { async: false }) as string
  return restoreMath(_autoOpenExternalInNewTab(sanitizeHtml(html)), segs)
}

/* ============================================================
 * 渲染结果缓存（LRU）
 *
 * 背景：画布/聊天区在流式期间会以「token 频率」重跑渲染函数。已结束消息的文本
 * 根本没变，却每来一个 token 就被 marked + 消毒 + KaTeX 重新解析一次——成本与
 * 历史文本总量成正比，会话越长大越卡（1715 条 / 270 万字符时单次重渲染可达
 * 数百 ms）。
 *
 * 这里按「源文本」缓存 HTML：命中直接返回同一份字符串对象，既省掉整轮解析，
 * 也让 v-html 的新旧值严格相等，Vue 的 patch 会跳过 DOM 写入（不再重建气泡）。
 * 预算按源文本字符数控制，避免大历史把内存吃掉。
 *
 * ⚠️ 正在流式的那一条必须传 { cache: false }：它的文本每个 token 都在变，
 * 每条都是新 key、且体积很大（单条可达上百 KB），一旦入缓存会以每秒数 MB 的
 * 速度把稳定的历史挤出去，缓存就彻底失效了。
 * ============================================================ */
const MD_CACHE_MAX_ENTRIES = 1600
const MD_CACHE_MAX_CHARS = 16 * 1024 * 1024
const _mdCache = new Map<string, string>()   // Map 的插入顺序即 LRU 顺序
let _mdCacheChars = 0

export interface RenderMarkdownOptions {
  /** 默认 true。流式（内容每个 token 都在变）时传 false，避免污染缓存 */
  cache?: boolean
}

/** 等价于 String#trim，但"本来就没有空白"时返回原字符串引用。
 *  这一点很关键：缓存 key 是同一份字符串对象时，V8 只需算一次 hash，
 *  命中判定才是 O(1)；否则每个 token 都要对 170KB 的文本重新算 hash。 */
function _trimFast(s: string): string {
  if (!s) return s
  if (s.charCodeAt(0) > 32 && s.charCodeAt(s.length - 1) > 32) return s
  return s.trim()
}

function _mdCacheGet(src: string): string | undefined {
  const hit = _mdCache.get(src)
  if (hit !== undefined) {
    // 命中 → 移到队尾（最近使用）
    _mdCache.delete(src)
    _mdCache.set(src, hit)
  }
  return hit
}

function _mdCachePut(src: string, html: string): void {
  if (src.length > MD_CACHE_MAX_CHARS) return      // 单条超大：不入缓存，免得挤掉别的
  if (_mdCache.has(src)) return
  _mdCache.set(src, html)
  _mdCacheChars += src.length
  while (_mdCache.size > MD_CACHE_MAX_ENTRIES || _mdCacheChars > MD_CACHE_MAX_CHARS) {
    const oldest = _mdCache.keys().next()
    if (oldest.done) break
    _mdCache.delete(oldest.value)
    _mdCacheChars -= oldest.value.length
  }
}

/** Markdown → 安全 HTML。异常时返回转义后的原文，避免 v-html 出现裸内容。 */
export function renderMarkdown(text: string | undefined | null, opts?: RenderMarkdownOptions): string {
  const src = _trimFast(text || '')
  if (!src) return ''
  const useCache = opts?.cache !== false
  if (useCache) {
    const cached = _mdCacheGet(src)
    if (cached !== undefined) return cached
  }
  let html: string
  try {
    // 流式时内容可能不完整，先做补丁修复
    html = _renderOnce(src)
  } catch (e) {
    // 备用：尝试不带补丁直接解析
    try {
      const { text: withPh, segs } = extractMathSegments(src)
      html = restoreMath(_autoOpenExternalInNewTab(
        sanitizeHtml(marked.parse(withPh, { async: false }) as string)), segs)
    } catch {
      html = escHtml(src).replace(/\n/g, '<br>')
    }
  }
  if (useCache) _mdCachePut(src, html)
  return html
}

/** 仅渲染纯 Markdown 片段（不做 viz 协议分段）——供 ChatBody 逐段渲染 md 用。
 *  viz 段由 ChatBody 以 Vue 组件方式渲染，避免 v-html 整体重建销毁组件。 */
export function renderMarkdownSegment(text: string | undefined | null, opts?: RenderMarkdownOptions): string {
  const html = renderMarkdown(text, opts)
  return html ? _postChatAttachments(html) : html
}

/** 在 renderMarkdown 基础上，额外处理"聊天附件"场景：
 *   - `/file-viewer?path=...&name=...&size=...` 的 <a> → 可点击的文件卡片 HTML
 *   - `/api/fs/image?path=...` 的 <img> → 加 data-chat-img 标记，供外层做缩略图+点击灯箱
 * 产出的 HTML 仍通过 sanitizeHtml，保证安全。
 */
export function renderChatMarkdown(text: string | undefined | null, opts?: RenderMarkdownOptions): string {
  // —— viz 协议：若含 ```viz:type 代码块或裸 __viz__ JSON，分段渲染 ——
  const src = (text || '')
  if (hasVizSegment(src)) {
    const segs = parseVizSegments(src)
    let out = ''
    for (const s of segs) {
      if (s.kind === 'md') {
        const html = renderMarkdown(s.text || '', opts)
        out += html ? _postChatAttachments(html) : ''
      } else if (s.error) {
        // JSON 解析失败（自动修复也无效）：静态失败框（无交互，无需挂载 Vue 组件）
        out += `<div class="viz-slot-fallback" style="padding:8px 12px;background:rgba(255,180,80,.12);border:1px dashed rgba(255,180,80,.5);border-radius:6px;font-size:12px;">`
          + `<div style="margin-bottom:4px;">⚠ viz JSON 解析失败（${escHtml(s.type || '')}）</div>`
          + `<div style="margin:4px 0;opacity:.9;">${escHtml(s.error)}</div>`
          + `<pre style="margin:0;white-space:pre-wrap;word-break:break-all;font-size:11px;opacity:.8;">${escHtml((s.raw || '').slice(0, 2000))}</pre>`
          + `</div>`
      } else {
        // viz 占位 div：data-viz-type + data-viz-enc(base64(Unicode-safe JSON)) + data-viz-valid
        // 挂载层（RightPanel）扫描 .viz-slot 并动态挂载 VizBlock 组件
        let enc = ''
        let valid = '0'
        if (s.data != null) {
          try {
            enc = btoa(unescape(encodeURIComponent(JSON.stringify(s.data))))
            valid = '1'
          } catch { /* 编码失败，保留 invalid */ }
        }
        out += `<div class="viz-slot" data-viz-type="${escAttrValue(s.type || '')}" data-viz-enc="${enc}" data-viz-valid="${valid}" data-viz-raw="${escAttrValue((s.raw || '').slice(0, 2000))}"></div>`
      }
    }
    return out
  }
  // —— 普通消息：原逻辑 ——
  const html = renderMarkdown(src, opts)
  if (!html) return html
  return _postChatAttachments(html)
}

// 聊天消息里可识别为工作区文件引用的常见扩展名（带目录的相对路径不限制扩展名）
const FILE_REF_EXTS = new Set([
  'json', 'jsonl', 'md', 'txt', 'py', 'js', 'mjs', 'cjs', 'ts', 'vue', 'html',
  'css', 'scss', 'svg', 'yaml', 'yml', 'toml', 'ini', 'cfg', 'log', 'csv',
  'xml', 'env', 'map', 'sql', 'sh', 'bat', 'png', 'jpg', 'jpeg', 'gif', 'webp',
  'bmp', 'ico', 'pdf', 'doc', 'docx', 'ppt', 'pptx', 'xls', 'xlsx', 'zip',
])

/** 判断行内代码文本是否像一个工作区文件引用（文件名 / 相对路径 / 绝对路径） */
function _isFileRefRef(ref: string): boolean {
  if (!ref || ref.length > 200) return false
  // 绝对路径：Windows 盘符 / UNC / POSIX 根
  const absolute = /^[A-Za-z]:[\\/]/.test(ref) || ref.startsWith('//') || ref.startsWith('/')
  if (absolute) {
    if (/[\s'"<>|]/.test(ref)) return false
    return /\.[A-Za-z0-9]{1,10}$/.test(ref)
  }
  // 相对路径：拒绝空格与常见运算符 / 标点（排除 `1u = 1m`、`#7FB6D9` 等非代码引用）
  if (/[\s=()\[\]{}'"#$~;*?!<>|,，。；：！？]/.test(ref)) return false
  const m = ref.match(/^([\w.\-\u4e00-\u9fff]+(?:[\\/][\w.\-\u4e00-\u9fff]+)*)\.([A-Za-z0-9]{1,10})$/)
  if (!m) return false
  const ext = m[2].toLowerCase()
  return /[\\/]/.test(ref) || FILE_REF_EXTS.has(ext)
}

/** 判断行内代码文本是否像一个目录引用（绝对路径、末段无已知文件扩展名） */
function _isDirRefRef(ref: string): boolean {
  if (!ref || ref.length > 200) return false
  const absolute = /^[A-Za-z]:[\\/]/.test(ref) || ref.startsWith('//') || ref.startsWith('/')
  if (!absolute) return false
  if (/[\s'"<>|]/.test(ref)) return false
  const seg = ref.replace(/[\\/]+$/, '').split(/[\\/]/).pop() || ''
  if (!seg) return false
  const dot = seg.lastIndexOf('.')
  if (dot < 0) return true
  const ext = seg.slice(dot + 1).toLowerCase()
  return !FILE_REF_EXTS.has(ext)
}

function _postChatAttachments(html: string): string {
  let out = html

  // 1. 文件卡片：把 <a href="/file-viewer?path=...&name=...&size=...">text</a> 替换为卡片
  //    注意：href 里的 path/name 经过 URL 编码
  out = out.replace(/<a\b([^>]*)href="(\/file-viewer\?[^"]+)"([^>]*)>([^<]*)<\/a>/gi,
    (_m, preAttrs, href, postAttrs, inner) => {
      const q = href.split('?')[1] || ''
      const params = new URLSearchParams(q.replace(/&amp;/g, '&'))
      const path = params.get('path') || ''
      const name = params.get('name') || ''
      const sizeStr = params.get('size') || ''
      // 文件名必须是 Office/PDF/文本类型才当作附件（防止误替换智能体写的普通 /file-viewer 链接）
      const ext = name.split('.').pop()?.toLowerCase() || ''
      if (!path || !ext) {
        // 不是合法附件标记 → 原样返回（保留 sanitizeHtml 输出的安全 <a>）
        return _m
      }
      const ICON_MAP: Record<string, string> = {
        doc: '📝', docx: '📝', txt: '📄', md: '📝', pdf: '📕',
        xls: '📊', xlsx: '📊', csv: '📊', json: '📋', yaml: '📋',
        ppt: '🎞', pptx: '🎞',
        py: '🐍', js: '📜', ts: '📜', vue: '📜', html: '🌐', css: '🎨',
      }
      const icon = ICON_MAP[ext] || '📎'
      const sizeText = sizeStr ? _formatSize(parseInt(sizeStr, 10)) : ''
      // 构造卡片：数据属性保留原始值（外层点击事件委托时再解码）
      const card = `<span class="chat-attach" data-chat-file="1" ` +
        `data-path="${escAttrValue(path)}" data-name="${escAttrValue(name)}" ` +
        `data-size="${escAttrValue(sizeStr)}" data-ext="${escAttrValue(ext)}">` +
        `<span class="chat-att-icon">${icon}</span>` +
        `<span class="chat-att-info">` +
        `<span class="chat-att-name">${escHtml(name)}</span>` +
        (sizeText ? `<span class="chat-att-size">${escHtml(sizeText)}</span>` : '') +
        `</span>` +
        `</span>`
      return card
    })

  // 2. 图片缩略图标记：给 /api/fs/image 开头的 <img> 加 data-chat-img 属性 + 样式类
  //    同时把相对路径补成绝对地址（prod 模式页面在 5173，相对路径会被 SPA fallback 吃掉）
  out = out.replace(/<img\b([^>]*)src="(\/api\/fs\/image\?[^"]+)"([^>]*)>/gi,
    (_m, preAttrs, src, postAttrs) => {
      const altMatch = (preAttrs + postAttrs).match(/alt="([^"]*)"/i)
      const alt = altMatch ? altMatch[1] : ''
      const absSrc = API_BASE + src
      return `<span class="chat-img-wrap" data-chat-img="1" data-src="${escAttrValue(absSrc)}">` +
        `<img${preAttrs}src="${absSrc}"${postAttrs} class="chat-att-img" alt="${escAttrValue(alt)}">` +
        `</span>`
    })

  // 3. 行内代码中的文件引用 → 可点击标记（点击后在当前会话工作区打开）
  //    先保护 <pre> 代码块，避免把块内 <code> 误包成文件引用
  const prePlaceholders: string[] = []
  out = out.replace(/<pre\b[\s\S]*?<\/pre>/gi, (m) => {
    prePlaceholders.push(m)
    return `%%PRE${prePlaceholders.length - 1}%%`
  })
  out = out.replace(/<code>([^<]*)<\/code>/gi, (m, inner: string) => {
    const ref = (inner || '').trim()
    if (!ref) return m
    // 整段就是文件引用
    if (_isFileRefRef(ref)) {
      return `<span class="chat-file-ref" data-ref="${escAttrValue(ref)}" data-kind="file"><code>${inner}</code></span>`
    }
    // 整段就是目录引用（文件夹地址）
    if (_isDirRefRef(ref)) {
      return `<span class="chat-file-ref" data-ref="${escAttrValue(ref)}" data-kind="dir"><code>${inner}</code></span>`
    }
    // 混合代码段（如 `scene_algorithm.md §12`）：按空白拆出其中的文件名/目录 token 单独可点击
    const tokens = ref.split(/(\s+)/)
    const parts: string[] = []
    let wrapped = false
    for (const tok of tokens) {
      if (!tok || /^\s+$/.test(tok)) { parts.push(tok); continue }
      if (_isFileRefRef(tok)) {
        parts.push(`<span class="chat-file-ref" data-ref="${escAttrValue(tok)}" data-kind="file">${tok}</span>`)
        wrapped = true
      } else if (_isDirRefRef(tok)) {
        parts.push(`<span class="chat-file-ref" data-ref="${escAttrValue(tok)}" data-kind="dir">${tok}</span>`)
        wrapped = true
      } else {
        parts.push(tok)
      }
    }
    return wrapped ? `<code>${parts.join('')}</code>` : m
  })
  out = out.replace(/%%PRE(\d+)%%/g, (_m, idx: string) => prePlaceholders[parseInt(idx, 10)] ?? '')

  return out
}

function escAttrValue(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

function _formatSize(bytes: number): string {
  if (!bytes || bytes <= 0) return ''
  if (bytes < 1024) return bytes + ' B'
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB'
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB'
}

/** 给所有 http(s) 外链自动补 target="_blank"，避免把智能体集群 SPA 覆盖掉。
 *  - 已有 target 属性的（用户显式写了 _self/_top/...）保持不动
 *  - 站内锚点 / 相对路径 / mailto / javascript / data 协议不动
 */
function _autoOpenExternalInNewTab(html: string): string {
  // 匹配整个 <a ...> 开始标签（贪婪但正确：从 <a 到第一个 >）
  return html.replace(/<a\b([^>]*)>/gi, (match, attrs) => {
    // 已有 target → 保持不动
    if (/\starget\s*=/i.test(attrs)) return match
    // 找 href="..." 或 href='...'
    const hrefMatch = attrs.match(/\shref\s*=\s*(["'])([^"'<>]*?)\1/i)
    if (!hrefMatch) return match
    const url = hrefMatch[2]
    // 只处理 http(s) 外链
    if (!/^https?:/i.test(url)) return match
    // 在 href 后面插入 target + rel
    const insert = ' target="_blank" rel="noopener noreferrer"'
    const quoteChar = hrefMatch[1]
    const insertPos = hrefMatch.index! + hrefMatch[0].length
    const before = attrs.slice(0, insertPos)
    const after = attrs.slice(insertPos)
    return `<a${before}${insert}${after}>`
  })
}

// —— 修复 marked autolink 贪婪吞入尾部 CJK/Unicode 字符的 bug ——
// marked v18 的 url tokenizer 用 [^\s<]* 匹配裸 URL，再靠 _backpedal 回退尾部 ASCII 标点；
// 但 _backpedal 只识别 ASCII 标点，导致带全角括号/中文上下文的 URL 一起被吞进 href。
// 这里重写 url tokenizer：在原始匹配后，从尾部剥离所有非 RFC 3986 合法字符。
(function patchUrlTokenizer() {
  const origUrl = marked.Tokenizer.prototype.url
  function stripInvalidUrlTail(raw: string): string {
    let end = raw.length
    for (let i = raw.length - 1; i >= 0; i--) {
      const ch = raw[i]
      if (/[a-zA-Z0-9._~:/?#\[\]@!'()*+,;=%-]/.test(ch)) break
      end = i
    }
    return raw.slice(0, end)
  }
  marked.Tokenizer.prototype.url = function (e: string) {
    const result = origUrl.call(this, e)
    if (!result) return result
    const stripped = stripInvalidUrlTail(result.raw)
    if (stripped.length < 8 || !/^(https?:\/\/|www\.|ftp:\/\/|mailto:|xmpp:)/i.test(stripped)) {
      return result
    }
    const scheme = /^www\./i.test(stripped) ? 'http://' : ''
    return {
      ...result,
      raw: stripped,
      text: stripped,
      href: scheme + stripped,
      tokens: [{ type: 'text', raw: stripped, text: stripped }],
    }
  }
})()
