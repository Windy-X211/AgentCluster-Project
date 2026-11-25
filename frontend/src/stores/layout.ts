import { defineStore } from 'pinia'

const KEY = 'agentcluster.layout.v1'
export const RIGHT_MIN = 180
export const RIGHT_DEFAULT = 300
// 右侧面板内「画布列表」高度（画布列表与对话区之间的分界线可拖动调节）
export const CANVAS_LIST_MIN = 96
export const CANVAS_LIST_MAX = 640
export const CANVAS_LIST_DEFAULT = 220
// 双击画布空白区进入「聚焦模式」时对话区的收窄宽度
export const RIGHT_FOCUS_COMPACT = 200
export const FONT_SCALE_MIN = 0.85
export const FONT_SCALE_MAX = 1.4
export const FONT_SCALE_DEFAULT = 1.0
export const FONT_SCALE_STEP = 0.05
export const THEMES = ['standard', 'galaxy-blue', 'tech-white', 'eye-care'] as const
export type ThemeId = typeof THEMES[number]
export const THEME_DEFAULT: ThemeId = 'standard'

// 界面字体候选（id 持久化；stack 为 CSS font-family 回退链，本机未安装的字体自动跳到下一项）
export const FONT_FAMILIES: { id: string; name: string; stack: string }[] = [
  { id: 'noto-sans-sc', name: '思源黑体 · Noto Sans SC', stack: '"Noto Sans SC", "Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif' },
  { id: 'noto-serif-sc', name: '思源宋体 · Noto Serif SC', stack: '"Noto Serif SC", "Source Han Serif SC", "SimSun", serif' },
  { id: 'dengxian', name: '等线 · DengXian', stack: '"DengXian", "等线", "Segoe UI", "Microsoft YaHei", sans-serif' },
  { id: 'yahei', name: '微软雅黑 · Microsoft YaHei', stack: '"Microsoft YaHei", "微软雅黑", "Segoe UI", "PingFang SC", sans-serif' },
  { id: 'stxihei', name: '华文细黑', stack: '"STXihei", "华文细黑", "Microsoft YaHei", sans-serif' },
  { id: 'kaiti', name: '楷体', stack: '"KaiTi", "楷体", "STKaiti", "华文楷体", serif' },
  { id: 'youyuan', name: '幼圆', stack: '"YouYuan", "幼圆", "Microsoft YaHei", sans-serif' },
  { id: 'system', name: '跟随系统', stack: '-apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif' },
  { id: 'times-new-roman', name: 'Times New Roman', stack: '"Times New Roman", "Times", "Microsoft YaHei", "PingFang SC", serif' },
]
export const FONT_FAMILY_DEFAULT: string = FONT_FAMILIES[0].id

// 背景相关
export const BG_OPACITY_MIN = 0.1
export const BG_OPACITY_MAX = 1.0
export const BG_OPACITY_DEFAULT = 1.0
export const BG_BLUR_MIN = 0
export const BG_BLUR_MAX = 30
export const BG_BLUR_DEFAULT = 0

function readStore(): Record<string, any> {
  try {
    const raw = localStorage.getItem(KEY)
    if (!raw) return {}
    return JSON.parse(raw) || {}
  } catch {
    return {}
  }
}

function writeStore(patch: Record<string, any>) {
  try {
    const prev = readStore()
    localStorage.setItem(KEY, JSON.stringify({ ...prev, ...patch }))
  } catch {
    /* localStorage 不可用时静默 */
  }
}

function readWidth(): number {
  const n = Number(readStore()?.rightWidth)
  if (!isFinite(n) || n <= 0) return RIGHT_DEFAULT
  return Math.max(RIGHT_MIN, Math.round(n))
}

function readFocusMode(): boolean {
  return readStore()?.focusMode === true
}

function readSavedRightWidth(): number {
  const n = Number(readStore()?.savedRightWidth)
  if (!isFinite(n) || n <= 0) return 0
  return Math.max(RIGHT_MIN, Math.round(n))
}

function readCanvasListHeight(): number {
  const n = Number(readStore()?.canvasListHeight)
  if (!isFinite(n) || n <= 0) return CANVAS_LIST_DEFAULT
  return Math.min(CANVAS_LIST_MAX, Math.max(CANVAS_LIST_MIN, Math.round(n)))
}

function readFontScale(): number {
  const n = Number(readStore()?.fontScale)
  if (!isFinite(n) || n <= 0) return FONT_SCALE_DEFAULT
  return Math.min(FONT_SCALE_MAX, Math.max(FONT_SCALE_MIN, Math.round(n * 100) / 100))
}

function readTheme(): ThemeId {
  const t = readStore()?.theme
  // 「深邃黑」槽位已改为「银河蓝」：迁移旧持久化值
  if (t === 'deep-black') return 'galaxy-blue'
  return (THEMES as readonly string[]).includes(t) ? t : THEME_DEFAULT
}

function readFontFamily(): string {
  const v = readStore()?.fontFamily
  return FONT_FAMILIES.some(f => f.id === v) ? v : FONT_FAMILY_DEFAULT
}

function readBackgroundId(): string | null {
  const v = readStore()?.backgroundId
  return v == null ? null : String(v)
}

function readBackgroundOpacity(): number {
  const n = Number(readStore()?.backgroundOpacity)
  if (!isFinite(n) || n <= 0) return BG_OPACITY_DEFAULT
  return Math.min(BG_OPACITY_MAX, Math.max(BG_OPACITY_MIN, Math.round(n * 100) / 100))
}

function readBackgroundBlur(): number {
  const n = Number(readStore()?.backgroundBlur)
  if (!isFinite(n) || n < 0) return BG_BLUR_DEFAULT
  return Math.min(BG_BLUR_MAX, Math.max(BG_BLUR_MIN, Math.round(n)))
}

export const useLayoutStore = defineStore('layout', {
  state: () => ({
    rightWidth: readWidth(),
    // 画布列表区高度（拖动右侧面板内分界线调节，持久化）
    canvasListHeight: readCanvasListHeight(),
    fontScale: readFontScale(),
    theme: readTheme(),
    fontFamily: readFontFamily(),
    backgroundId: readBackgroundId(),
    backgroundOpacity: readBackgroundOpacity(),
    backgroundBlur: readBackgroundBlur(),
    // —— 滚动位置缓存（仅内存，不持久化）——
    // 从设置/能力管理等页面返回首页时，恢复对话框与会话列表的滚动位置。
    // 放在 store 里是为了应对 KeepAlive 未命中（组件被重建）的情况。
    chatMsgScrollTop: 0,
    convListScrollTop: 0,
    // 左侧智能体列表折叠态（仅内存，不持久化）。新建画布成功后自动展开（见 canvas store create）。
    agentsCollapsed: true,
    // 双击画布空白区进入的「聚焦模式」：同时折叠智能体列表并收窄对话区，再次双击恢复。
    // focusMode / savedRightWidth 持久化，重启后状态一致；savedRightWidth 记忆进入聚焦前对话区宽度用于精确恢复。
    focusMode: readFocusMode(),
    savedRightWidth: readSavedRightWidth(),
    // 对话记录浮层折叠态（仅内存，不持久化）。放 store 是因为 Home 布局需感知：
    // 画布关闭时展开对话记录，对话区要缩回为浮层留位（见 Home.vue gridStyle 三态）。
    convsCollapsed: true,
    // 进入聚焦前对话记录折叠态（仅内存）：退出聚焦时恢复原样
    savedConvsCollapsed: true,
    // —— 沉浸模式（隐藏顶栏按钮/智能体列表/画布/对话区，只显示背景）——
    // 仅内存、不持久化：每次启动都从工作台开始，避免一开窗就落进背景游戏里。
    immersive: false,
    // 沉浸态细条控制栏是否展开（角落悬浮球点击切换）
    immersiveBarOpen: false,
    // 沉浸态「运行输出」浮窗是否打开
    immersivePeek: false,
    // 沉浸态「切换背景」面板是否展开（控制条「背景」按钮切换）
    immersiveBgPicker: false,
    // 背景数据版本戳（仅内存）：设置页修改背景 manifest（如轮播间隔/变换方式）后 +1，
    // BackgroundLayer 监听它重新拉取列表，让改动无需切换背景即时生效
    bgStamp: 0,
    // —— 工作区浮窗（全局单例，仅内存）——
    // wsVisible：真实显隐态，MainView 持有并渲染，右侧对话区工作区下拉「显示」按钮只读它来切文案；
    // wsShowSeq：打开请求信号，+1 触发 MainView 按 wsAnchorX/Y 定位后显示（避免在按钮侧重复定位逻辑）
    wsVisible: false,
    wsShowSeq: 0,
    wsAnchorX: 0,
    wsAnchorY: 0,
    // 最近一次激活过的画布 id（仅内存）：画布关闭后工作区停靠态仍以它的工作区为准，
    // 右侧「工作区」下拉在该画布下改目录时也同步到它（见 RightPanel.selectWorkdir）
    wsCanvasId: null as number | null,
  }),
  actions: {
    bumpBgStamp() {
      this.bgStamp++
    },
    // 请求显示工作区浮窗：记录期望弹出位置（视口坐标；不传则置 0，由 MainView 落到原画布区域）
    requestShowWorkspace(x?: number, y?: number) {
      this.wsAnchorX = typeof x === 'number' && isFinite(x) ? Math.round(x) : 0
      this.wsAnchorY = typeof y === 'number' && isFinite(y) ? Math.round(y) : 0
      this.wsShowSeq++
    },
    hideWorkspace() {
      this.wsVisible = false
    },
    // 记录最近激活的画布（画布关闭时不传，保留原值）
    setWsCanvas(id: number | null) {
      this.wsCanvasId = id
    },
    setRightWidth(v: number) {
      const n = Math.max(RIGHT_MIN, Math.round(v))
      this.rightWidth = n
      writeStore({ rightWidth: n })
    },
    resetRightWidth() {
      this.setRightWidth(RIGHT_DEFAULT)
    },
    setCanvasListHeight(v: number) {
      const n = Math.min(CANVAS_LIST_MAX, Math.max(CANVAS_LIST_MIN, Math.round(v)))
      this.canvasListHeight = n
      writeStore({ canvasListHeight: n })
    },
    resetCanvasListHeight() {
      this.setCanvasListHeight(CANVAS_LIST_DEFAULT)
    },
    // 聚焦模式开关：进入时折叠智能体列表、收窄对话区并折叠对话记录；退出时恢复三者
    toggleFocusMode() {
      if (!this.focusMode) {
        this.savedRightWidth = this.rightWidth
        writeStore({ savedRightWidth: this.rightWidth })
        this.savedConvsCollapsed = this.convsCollapsed
        this.agentsCollapsed = true
        this.convsCollapsed = true
        this.setRightWidth(RIGHT_FOCUS_COMPACT)
        this.focusMode = true
        writeStore({ focusMode: true })
      } else {
        this.agentsCollapsed = false
        this.convsCollapsed = this.savedConvsCollapsed
        this.setRightWidth(this.savedRightWidth || RIGHT_DEFAULT)
        this.focusMode = false
        writeStore({ focusMode: false })
      }
    },
    setFontScale(v: number) {
      const n = Math.min(FONT_SCALE_MAX, Math.max(FONT_SCALE_MIN, Math.round(v * 100) / 100))
      this.fontScale = n
      writeStore({ fontScale: n })
    },
    resetFontScale() {
      this.setFontScale(FONT_SCALE_DEFAULT)
    },
    setTheme(t: string) {
      const v = (THEMES as readonly string[]).includes(t) ? (t as ThemeId) : THEME_DEFAULT
      this.theme = v
      writeStore({ theme: v })
    },
    resetTheme() {
      this.setTheme(THEME_DEFAULT)
    },
    setFontFamily(id: string) {
      const v = FONT_FAMILIES.some(f => f.id === id) ? id : FONT_FAMILY_DEFAULT
      this.fontFamily = v
      writeStore({ fontFamily: v })
    },
    resetFontFamily() {
      this.setFontFamily(FONT_FAMILY_DEFAULT)
    },
    setBackground(id: string | null) {
      this.backgroundId = id
      writeStore({ backgroundId: id })
    },
    setBackgroundOpacity(v: number) {
      const n = Math.min(BG_OPACITY_MAX, Math.max(BG_OPACITY_MIN, Math.round(v * 100) / 100))
      this.backgroundOpacity = n
      writeStore({ backgroundOpacity: n })
    },
    setBackgroundBlur(v: number) {
      const n = Math.min(BG_BLUR_MAX, Math.max(BG_BLUR_MIN, Math.round(v)))
      this.backgroundBlur = n
      writeStore({ backgroundBlur: n })
    },
    // —— 沉浸模式 ——
    // 进入：展开控制条（几秒后由 ImmersiveChrome 自动收起），关闭输出浮窗与背景面板
    // 退出：全部复位，背景恢复用户设定的不透明度/模糊度
    setImmersive(v: boolean) {
      this.immersive = !!v
      this.immersiveBarOpen = !!v
      this.immersivePeek = false
      this.immersiveBgPicker = false
    },
    toggleImmersive() {
      this.setImmersive(!this.immersive)
    },
  },
})
