<script setup lang="ts">
/**
 * 沉浸模式「切换背景」浮层
 *
 * 目标：用户在看背景（也可能正在玩 HTML 小游戏）时，不切回设置页就能换背景。
 *   · 卡片网格：默认渐变 + 全部背景（缩略图 / 名称 / 类型角标 / 选中态）
 *   · 点击即生效，写入 layout.setBackground → 与设置页同一份全局设定（持久化）
 *   · 选完不自动关闭，方便连续对比；只做切换，上传 / 删除 / 轮播参数仍在设置页
 *   · 悬停动画 / 视频卡片：卡片内换真实画面，并浮出带实时预览的放大浮层（与设置页同一套交互）
 *
 * 注意：浮层挂在组件根（即 .im-root）上，不能放进 .bgs 里 —— .bgs 有
 * overflow:hidden + backdrop-filter，会把浮层裁掉 / 变成它的定位参照。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { useLayoutStore } from '@/stores'
import { api } from '@/api'
import { bgCardStyle, bgThumbStyle, defaultBgStyleFor } from '@/utils/background'

const layout = useLayoutStore()

const list = ref<any[]>([])
const loading = ref(false)
const err = ref('')
const panelRef = ref<HTMLElement | null>(null)

const defaultStyle = computed(() => defaultBgStyleFor(layout.theme))

/** 后端启动可能晚于前端 / 被打断，首次请求失败时退避重试几次（与 BackgroundLayer 同策略） */
async function reload() {
  loading.value = true
  err.value = ''
  for (let i = 0; i < 4; i++) {
    try {
      list.value = await api.backgrounds.list()
      loading.value = false
      return
    } catch (e: any) {
      err.value = e?.message || String(e)
      await new Promise(r => setTimeout(r, 300 * (i + 1)))
    }
  }
  loading.value = false
}

onMounted(async () => {
  reload()
  // 点面板以外的宿主区域即关闭。这里用 pointerdown 而不是 click，
  // 保证先于其它按钮的 click 生效（按钮自己的行为不受影响）。
  document.addEventListener('pointerdown', onDocPointerDown)
  await nextTick()
  // 主动拿焦点：可玩背景下焦点原本在 iframe 里，iframe 与宿主不同源，
  // 焦点不回来宿主就收不到 Esc，面板会「关不掉」。
  panelRef.value?.focus()
})

onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', onDocPointerDown)
  clearHoverTimers()
})

function onDocPointerDown(e: PointerEvent) {
  const el = panelRef.value
  if (!el) return
  const t = e.target as HTMLElement | null
  if (t && el.contains(t)) return
  // 触发按钮由 ImmersiveChrome 自己 toggle：这里若先关掉，会紧接着被 toggle 又打开
  if (t?.closest?.('[data-bg-picker-trigger]')) return
  close()
}

function close() { layout.immersiveBgPicker = false }

function pick(id: string | null) {
  if (layout.backgroundId === id) return
  layout.setBackground(id)
}

function rawEntryUrl(bg: any) {
  const file = bg.entry || (Array.isArray(bg.images) ? bg.images[0] : '')
  return file ? api.backgrounds.rawUrl(bg.id, file) : ''
}

function typeLabel(t: string) {
  return t === 'animation' ? '动画' : t === 'video' ? '视频' : t === 'slideshow' ? '轮播' : '图片'
}

/* —— 悬停：卡片内换真实画面 + 浮出放大实时预览 ——
   节奏与设置页一致（120ms 换片 / 460ms 浮层），避免鼠标划过整排卡片时
   连带把每个背景的 iframe 都启动一遍。
   浮层位置：面板贴屏幕右侧，所以优先放卡片左侧；左侧空间不够再退回右侧，
   最后统一夹在窗口内 —— 不做拖拽，鼠标离开卡片即消失。 */
const hoverId = ref<string | null>(null)
const magnify = ref<{
  id: string
  name: string
  type: string
  url: string
  x: number
  y: number
  w: number
  h: number
  base: Record<string, string>
} | null>(null)

let hoverCardEl: HTMLElement | null = null
let hoverTimer: ReturnType<typeof setTimeout> | null = null
let magnifyTimer: ReturnType<typeof setTimeout> | null = null
let scrollRaf = 0

function clearHoverTimers() {
  if (hoverTimer) { clearTimeout(hoverTimer); hoverTimer = null }
  if (magnifyTimer) { clearTimeout(magnifyTimer); magnifyTimer = null }
}

function onCardEnter(bg: any, e: MouseEvent) {
  if (bg.type !== 'animation' && bg.type !== 'video') return
  hoverCardEl = e.currentTarget as HTMLElement
  clearHoverTimers()
  hoverTimer = setTimeout(() => {
    hoverId.value = bg.id
  }, 120)
  magnifyTimer = setTimeout(() => {
    // 基础样式兜底：动画帧加载出来前先铺 manifest.preview 的底色，避免先闪一块黑
    magnify.value = {
      id: bg.id, name: bg.name, type: bg.type, url: rawEntryUrl(bg),
      x: 0, y: 0, w: 340, h: 213, base: bgThumbStyle(bg),
    }
    placeMagnify()
  }, 460)
}

function placeMagnify() {
  if (!magnify.value || !hoverCardEl) return
  const card = hoverCardEl.getBoundingClientRect()
  const panel = panelRef.value?.getBoundingClientRect() || null
  const { w, h } = magnify.value
  const gap = 12
  // 关键：横向以「面板左边界」为基准，而不是卡片左边界。
  // 卡片在网格第 2/3 列时明显偏右，按卡片算会让浮层横跨到面板底下被盖住。
  let x = (panel ? panel.left : card.left) - w - gap
  if (x < 12) {
    // 左侧放不下（窗口很窄）：退到面板右侧；右侧也放不下就贴左边
    const rx = (panel ? panel.right : card.right) + gap
    x = (rx + w <= window.innerWidth - 12) ? rx : 12
  }
  if (x + w > window.innerWidth - 12) x = window.innerWidth - w - 12
  let y = card.top - 60
  if (y + h > window.innerHeight - 12) y = window.innerHeight - h - 12
  // 下沿让开细条控制条（条占 6~50px），避免放大预览把「背景 / 工作输出」按钮盖住
  if (y < 56) y = 56
  magnify.value = { ...magnify.value, x, y }
}

function onBodyScroll() {
  if (!magnify.value || scrollRaf) return
  scrollRaf = window.requestAnimationFrame(() => {
    scrollRaf = 0
    placeMagnify()
  })
}

function onCardLeave() {
  clearHoverTimers()
  hoverId.value = null
  magnify.value = null
  hoverCardEl = null
}
</script>

<template>
  <div ref="panelRef" class="bgs" tabindex="-1">
    <div class="bgs-head">
      <span class="bgs-title"><AppIcon name="image" size="13" /> 切换背景</span>
      <span class="bgs-sub">点击即生效 · 退出沉浸后仍保留</span>
      <button class="bgs-close" title="关闭（Esc）" @click="close">
        <AppIcon name="x" size="12" />
      </button>
    </div>

    <div class="bgs-body" @scroll="onBodyScroll">
      <div class="bgs-grid">
        <button
          class="bgs-card"
          :class="{ active: layout.backgroundId === null }"
          title="默认渐变"
          @click="pick(null)"
        >
          <span class="bgs-thumb" :style="defaultStyle" />
          <span class="bgs-name">默认渐变</span>
          <span v-if="layout.backgroundId === null" class="bgs-check">
            <AppIcon name="circle-check" size="12" />
          </span>
        </button>

        <button
          v-for="bg in list"
          :key="bg.id"
          class="bgs-card"
          :class="{ active: layout.backgroundId === bg.id }"
          :title="bg.description ? `${bg.name} · ${bg.description}` : bg.name"
          @click="pick(bg.id)"
          @mouseenter="onCardEnter(bg, $event)"
          @mouseleave="onCardLeave"
        >
          <span class="bgs-thumb" :style="bgCardStyle(bg)">
            <iframe
              v-if="bg.type === 'animation' && hoverId === bg.id"
              class="bgs-live"
              :src="rawEntryUrl(bg)"
              tabindex="-1"
              scrolling="no"
              aria-hidden="true"
            />
            <video
              v-else-if="bg.type === 'video' && hoverId === bg.id"
              class="bgs-live"
              :src="rawEntryUrl(bg)"
              muted
              loop
              autoplay
              playsinline
            />
            <video
              v-else-if="bg.type === 'video'"
              class="bgs-live"
              :src="rawEntryUrl(bg) + '#t=0.2'"
              muted
              preload="auto"
              playsinline
            />
            <span class="bgs-tag">{{ typeLabel(bg.type) }}</span>
          </span>
          <span class="bgs-name">{{ bg.name }}</span>
          <span v-if="layout.backgroundId === bg.id" class="bgs-check">
            <AppIcon name="circle-check" size="12" />
          </span>
        </button>
      </div>

      <div v-if="loading && !list.length" class="bgs-state">加载中…</div>
      <div v-else-if="err && !list.length" class="bgs-state">
        背景列表加载失败
        <button class="bgs-retry" @click="reload">重试</button>
      </div>
      <div v-else-if="!list.length" class="bgs-state">暂无背景，去 设置 → 外观设置 → 背景 导入</div>
    </div>

    <div class="bgs-foot">上传 / 删除 / 轮播间隔：设置 → 外观设置 → 背景</div>
  </div>

  <!-- 放大实时预览：刻意放在 .bgs 之外（同级挂在 .im-root 上），
       .bgs 的 overflow:hidden / backdrop-filter 会把它裁掉。
       横向以面板左边界定位，保证整块浮层落在面板左侧、不被遮挡。 -->
  <div
    v-if="magnify"
    class="bgs-magnify"
    :style="{
      left: magnify.x + 'px',
      top: magnify.y + 'px',
      width: magnify.w + 'px',
      height: magnify.h + 'px',
      ...magnify.base,
    }"
  >
    <iframe
      v-if="magnify.type === 'animation'"
      :src="magnify.url"
      tabindex="-1"
      scrolling="no"
      aria-hidden="true"
    />
    <video v-else :src="magnify.url" muted loop autoplay playsinline />
    <div class="bgs-magnify-name">{{ magnify.name }} · 实时预览</div>
  </div>
</template>

<style scoped>
.bgs {
  position: absolute;
  top: 56px;
  right: 10px;
  /* 层级：运行输出浮窗 .peek 是 z-index 8，背景面板必须压在它上面（后开的面板在上），
     放大预览再压一层；三者都在 .im-root 的堆叠上下文里，比大小即可 */
  z-index: 9;
  width: 420px;
  max-width: calc(100vw - 24px);
  max-height: 62vh;
  display: flex;
  flex-direction: column;
  pointer-events: auto;
  /* 面板整体不能是窗口拖动区，否则点不到卡片 */
  -webkit-app-region: no-drag;
  app-region: no-drag;
  border-radius: 14px;
  overflow: hidden;
  background: var(--im-bg-strong, rgba(8, 10, 14, 0.68));
  backdrop-filter: blur(22px) saturate(160%);
  -webkit-backdrop-filter: blur(22px) saturate(160%);
  border: 1px solid var(--im-edge-strong, rgba(255, 255, 255, 0.16));
  box-shadow: var(--im-shadow, 0 10px 30px rgba(0, 0, 0, 0.35)), inset 0 1px 0 rgba(255, 255, 255, 0.08);
  color: var(--im-ink, rgba(255, 255, 255, 0.92));
  outline: none;
  animation: bgs-drop .18s ease-out;
}
@keyframes bgs-drop {
  from { opacity: 0; transform: translateY(-6px); }
  to { opacity: 1; transform: none; }
}

.bgs-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 10px 8px 12px;
  flex-shrink: 0;
  border-bottom: 1px solid var(--im-edge, rgba(255, 255, 255, 0.1));
  user-select: none;
}
.bgs-title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: calc(12.5px * var(--font-scale));
  font-weight: 600;
  letter-spacing: .2px;
  flex-shrink: 0;
}
.bgs-sub {
  flex: 1;
  min-width: 0;
  font-size: calc(10.5px * var(--font-scale));
  color: var(--im-ink-dim, rgba(255, 255, 255, 0.6));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.bgs-close {
  width: 22px;
  height: 22px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: var(--im-ink-soft, rgba(255, 255, 255, 0.78));
  cursor: pointer;
  flex-shrink: 0;
}
.bgs-close:hover { background: var(--im-hover, rgba(255, 255, 255, 0.14)); color: var(--im-ink-strong, #fff); }

.bgs-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 10px;
  max-height: 46vh;
}
.bgs-body::-webkit-scrollbar { width: 6px; }
.bgs-body::-webkit-scrollbar-thumb {
  border-radius: 3px;
  background: var(--im-edge-strong, rgba(255, 255, 255, 0.16));
}

.bgs-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}
.bgs-card {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 0;
  border: 1px solid var(--im-edge, rgba(255, 255, 255, 0.12));
  border-radius: 9px;
  background: var(--im-surface, rgba(255, 255, 255, 0.06));
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  overflow: hidden;
  transition: border-color .15s, background .15s;
}
.bgs-card:hover { background: var(--im-hover, rgba(255, 255, 255, 0.13)); }
.bgs-card.active {
  border-color: var(--im-accent-edge, rgba(126, 226, 168, 0.5));
  background: var(--im-accent-bg, rgba(126, 226, 168, 0.14));
}

.bgs-thumb {
  position: relative;
  display: block;
  width: 100%;
  height: 58px;
  overflow: hidden;
  flex-shrink: 0;
}
/* 卡片内的真实画面：动画 iframe / 视频首帧 / 悬停后循环播放的视频，
   统一铺满缩略图，且不接收鼠标（否则会吞掉卡片的 hover 与 click） */
.bgs-live {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  display: block;
  border: 0;
  object-fit: cover;
  pointer-events: none;
}
.bgs-tag {
  position: absolute;
  left: 5px;
  bottom: 4px;
  padding: 1px 5px;
  border-radius: 4px;
  font-size: calc(9.5px * var(--font-scale));
  line-height: 1.5;
  color: #fff;
  background: rgba(0, 0, 0, 0.46);
  backdrop-filter: blur(4px);
  -webkit-backdrop-filter: blur(4px);
}

.bgs-name {
  padding: 0 6px 6px;
  font-size: calc(11px * var(--font-scale));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.bgs-check {
  position: absolute;
  top: 4px;
  right: 4px;
  width: 18px;
  height: 18px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.42);
  backdrop-filter: blur(4px);
  -webkit-backdrop-filter: blur(4px);
  color: var(--im-accent-ink, #d7ffe7);
}

.bgs-state {
  padding: 14px 6px 8px;
  text-align: center;
  font-size: calc(11.5px * var(--font-scale));
  color: var(--im-ink-dim, rgba(255, 255, 255, 0.66));
}
.bgs-retry {
  margin-left: 8px;
  padding: 2px 9px;
  border-radius: 6px;
  border: 1px solid var(--im-edge-strong, rgba(255, 255, 255, 0.16));
  background: var(--im-surface, rgba(255, 255, 255, 0.06));
  color: inherit;
  font-size: calc(11px * var(--font-scale));
  cursor: pointer;
}
.bgs-retry:hover { background: var(--im-hover, rgba(255, 255, 255, 0.14)); }

.bgs-foot {
  flex-shrink: 0;
  padding: 7px 12px 9px;
  border-top: 1px solid var(--im-edge, rgba(255, 255, 255, 0.1));
  font-size: calc(10.5px * var(--font-scale));
  color: var(--im-ink-dim, rgba(255, 255, 255, 0.56));
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  user-select: none;
}

/* —— 放大实时预览（.bgs 的同级节点，坐标即视口坐标，因为 .im-root 是 inset:0 的 fixed 层）—— */
.bgs-magnify {
  position: absolute;
  /* 高于面板（9）：极端窄窗口下贴边会与面板重叠，宁可盖住面板也不能让预览被糊掉 */
  z-index: 10;
  border-radius: 12px;
  overflow: hidden;
  pointer-events: none;
  background: #080808;
  border: 1px solid var(--im-edge-strong, rgba(255, 255, 255, 0.16));
  box-shadow: var(--im-shadow, 0 22px 60px rgba(0, 0, 0, 0.55)), inset 0 1px 0 rgba(255, 255, 255, 0.08);
  animation: bgs-mag-in .16s ease-out;
}
.bgs-magnify iframe,
.bgs-magnify video {
  width: 100%;
  height: 100%;
  display: block;
  border: 0;
  object-fit: cover;
  pointer-events: none;
}
.bgs-magnify-name {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 16px 10px 6px;
  font-size: calc(12px * var(--font-scale));
  color: #fff;
  background: linear-gradient(transparent, rgba(0, 0, 0, 0.5));
}
@keyframes bgs-mag-in {
  from { opacity: 0; transform: translateY(4px) scale(.97); }
  to { opacity: 1; transform: none; }
}
</style>
