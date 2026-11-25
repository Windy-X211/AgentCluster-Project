<script setup lang="ts">
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { useCanvasStore, useLayoutStore, useConvStore } from '@/stores'
import CanvasBoard from './CanvasBoard.vue'
import WorkspaceOverlay from './WorkspaceOverlay.vue'

const canvases = useCanvasStore()
const layout = useLayoutStore()
const convs = useConvStore()

// ========================================================
// 全局唯一的工作区浮窗状态（跨画布统一）
// ========================================================
type Bbox = { x: number; y: number; w: number; h: number; hasNodes: boolean }

// 钉住位置模型：按"最近相邻边对"保持面板(a)与节点总包围盒(b)的相对位移一致。
// xMode / yMode 表示 a 与 b 配对的边缘：
//   xMode: 0=a左↔b左  1=a左↔b右  2=a右↔b左  3=a右↔b右
//   yMode: 0=a上↔b上  1=a上↔b下  2=a下↔b上  3=a下↔b下
// xOff/yOff 为该边对的位移（画布坐标，正方向：面板边 − b 边）。
type EdgeState = { xMode: number; xOff: number; yMode: number; yOff: number }

const wsGlobal = ref<{
  pinned: boolean
  edge: EdgeState
  floatX: number
  floatY: number
}>({
  pinned: false,
  edge: { xMode: 1, xOff: 12, yMode: 0, yOff: 12 },  // 默认：紧贴 bbox 右上角
  floatX: 80,
  floatY: 80,
})

const WS_KEY = 'agent-cluster.workspace-global'
let lsNeedsRewrite = false
try {
  const raw = localStorage.getItem(WS_KEY)
  if (raw) {
    const saved = JSON.parse(raw)
    wsGlobal.value = { ...wsGlobal.value, ...saved }
    // 旧版数据兼容：若存在 dx/dy/anchor 但无 edge，则忽略旧字段使用默认 edge
    if (!wsGlobal.value.edge) wsGlobal.value.edge = { xMode: 1, xOff: 12, yMode: 0, yOff: 12 }
    // 坏值修复：边对位移绝对值过大说明面板被钉到画布外了
    if (Math.abs(wsGlobal.value.edge.xOff) > 5000 || Math.abs(wsGlobal.value.edge.yOff) > 5000) {
      wsGlobal.value.edge = { xMode: 1, xOff: 12, yMode: 0, yOff: 12 }
      wsGlobal.value.pinned = false
      lsNeedsRewrite = true
    }
  }
} catch {}
if (lsNeedsRewrite) {
  try { localStorage.setItem(WS_KEY, JSON.stringify(wsGlobal.value)) } catch {}
}
watch(wsGlobal, (v) => {
  try { localStorage.setItem(WS_KEY, JSON.stringify(v)) } catch {}
}, { deep: true })

// —— 当前画布传递过来的数据 ——
const currentBbox = ref<Bbox | null>(null)
const currentWorkdir = ref<string | null>(null)
const currentCanvasId = ref<number | null>(null)
const currentScale = ref(1)

// 停靠态（画布关闭）后端工作区仍以某个画布为准：优先当前打开的画布，否则沿用最近激活画布
// （画布节点/工作区都在 canvases.list 里，画布关闭后依然可读）。
const dockCanvas = computed<any>(() => {
  if (canvases.current) return canvases.current
  const list = canvases.list as any[]
  // 画布关闭时按优先级选停靠画布：当前会话绑定的画布 → 最近激活的画布
  const convId = (convs.currentData() as any)?.canvas_id ?? null
  if (convId != null) {
    const c = list.find((x: any) => x.id === convId)
    if (c) return c
  }
  const id = layout.wsCanvasId
  return id == null ? null : (list.find((c: any) => c.id === id) || null)
})
/** 传给 WorkspaceOverlay 的画布 id：画布打开用当前画布 id，停靠态用停靠画布 id */
const wsCanvasId = computed<number | null>(() => {
  const c = dockCanvas.value
  return c ? (Number(c.id) || null) : null
})

// CanvasBoard 组件引用（用于拿 viewportRef / computeNodeBbox）
const canvasBoardRef = ref<InstanceType<typeof CanvasBoard> | null>(null)
const viewportEl = ref<HTMLElement | null>(null)

// —— 浮窗可见（钉住或解锁打开都显示）——
// 真实显隐态放 layout store：右侧对话区工作区下拉的同名「显示/隐藏」按钮要读它展示按钮态，
// MainView 仍是唯一渲染方，模板与开关逻辑都通过这个可写 computed 收口。
const wsVisible = computed({
  get: () => layout.wsVisible,
  set: (v: boolean) => { layout.wsVisible = !!v },
})
onBeforeUnmount(() => { layout.wsVisible = false })

// —— CanvasBoard 事件处理 ——
function onCanvasBbox(bbox: Bbox) { currentBbox.value = bbox }
function onCanvasActivate(payload: {
  id: number; workdir: string | null; nodeBbox: Bbox | null; scale: number
}) {
  currentCanvasId.value = payload.id
  currentWorkdir.value = payload.workdir
  currentScale.value = payload.scale
  layout.setWsCanvas(payload.id)
  if (payload.nodeBbox) currentBbox.value = payload.nodeBbox
  // 刷新 viewport DOM 引用（钉住模式 Teleport 目标）
  viewportEl.value = (canvasBoardRef.value as any)?.viewportRef ?? null
}
// 画布工作区路径变化（画布内保存设置 / 右侧「工作区」下拉同步）→ 立刻同步给工作区浮窗。
// 此前只在 canvas-activate（切画布/挂载）时取 workdir，导致改完工作区再打开浮窗仍是旧目录。
// 画布关闭后改看停靠画布（同一画布在 list 里的 workdir 仍会被 applyCanvasWorkdirLocal 更新）。
watch(() => {
  const c = dockCanvas.value
  return c ? (((c.workdir || '').trim()) || null) : null
}, (wd) => {
  currentWorkdir.value = wd
}, { immediate: true })
function onOpenWorkspace(pos: { clientX: number; clientY: number }) {
  if (wsVisible.value) {
    // 已经显示：再点一次即隐藏（再次打开时强制回到浮动，见下方 else 分支）
    wsVisible.value = false
  } else {
    // 首次打开：以鼠标位置为中心
    // 只记录期望位置；越界钳制交由 WorkspaceOverlay 按面板实际高度处理（允许落到底部）
    wsGlobal.value.pinned = false   // 任何方式打开都强制回到浮动（不继承上次的钉住态）
    const halfW = 180
    wsGlobal.value.floatX = Math.max(8, Math.min(pos.clientX - halfW, window.innerWidth - 360 - 8))
    wsGlobal.value.floatY = Math.max(8, pos.clientY - 24)
    wsVisible.value = true
  }
}
function onCloseWorkspace() { wsVisible.value = false }
/** 无画布时工作区浮窗的落点：原画布区域左上角（左栏右侧 + 顶栏下方，含布局 10px 间隙） */
function canvasAreaAnchor() {
  const leftEl = document.querySelector('.app-root > .left') as HTMLElement | null
  const topEl = document.querySelector('.app-root > .topbar') as HTMLElement | null
  const lr = leftEl?.getBoundingClientRect()
  const tr = topEl?.getBoundingClientRect()
  return {
    x: (lr?.right ?? (layout.agentsCollapsed ? 36 : 240) + 10) + 20,
    y: (tr?.bottom ?? 58) + 20,
  }
}
/** 定位并显示浮窗（所有「打开」入口共用）：先取消钉住，再按锚点落位
 *  锚点缺省时落到原画布区域（画布未打开的情况） */
function showWorkspaceAt(clientX?: number, clientY?: number) {
  const halfW = 180
  if (typeof clientX === 'number' && typeof clientY === 'number') {
    wsGlobal.value.floatX = Math.max(8, Math.min(clientX - halfW, window.innerWidth - 360 - 8))
    wsGlobal.value.floatY = Math.max(8, clientY - 24)
  } else {
    const a = canvasAreaAnchor()
    wsGlobal.value.floatX = a.x
    wsGlobal.value.floatY = a.y
  }
  wsGlobal.value.pinned = false
  wsVisible.value = true
}
// 右侧对话区工作区下拉「显示」按钮：只请求打开（隐藏走 hideWorkspace，不再走这里）
watch(() => layout.wsShowSeq, () => {
  if (wsVisible.value) return
  const hasAnchor = layout.wsAnchorX > 0 && layout.wsAnchorY > 0
  showWorkspaceAt(hasAnchor ? layout.wsAnchorX : undefined, hasAnchor ? layout.wsAnchorY : undefined)
})
// 画布关闭：钉住态嵌在旧 viewport DOM 里（随 CanvasBoard 一起销毁）会直接看不见，
// 必须退回浮动并落到原画布区域；画布再打开时继续以浮动窗显示
watch(() => canvases.current?.id ?? null, (id) => {
  if (id != null) return
  viewportEl.value = null
  wsGlobal.value.pinned = false
  if (wsVisible.value) {
    const a = canvasAreaAnchor()
    wsGlobal.value.floatX = a.x
    wsGlobal.value.floatY = a.y
  }
})
function onSetupWorkdir() {
  // WorkspaceOverlay 的"去设置"按钮 → 递增信号 → CanvasBoard 监听后弹出对话框
  setupWdSignal.value++
}

// —— WorkspaceOverlay emit 处理 ——
function onSetPinned(v: boolean) {
  if (v && !wsGlobal.value.pinned) {
    // 从浮动切钉住：给一个默认边对（紧贴 bbox 右上角），拖动后由 Overlay 重算并下发
    wsGlobal.value.edge = { xMode: 1, xOff: 12, yMode: 0, yOff: 12 }
  }
  wsGlobal.value.pinned = v
}
function onSetEdge(edge: EdgeState) {
  // 钉住拖动：Overlay 计算好"最近相邻边对 + 位移"后直接覆盖（非累加）
  wsGlobal.value.edge = edge
}
function onUpdateFloatPos(x: number, y: number) { wsGlobal.value.floatX = x; wsGlobal.value.floatY = y }

// 信号：CanvasBoard 监听 setupWdSignal 变化弹出 wd 对话框
const setupWdSignal = ref(0)
</script>

<template>
  <div class="main-view">
    <!-- CanvasBoard：画布本体 -->
    <CanvasBoard v-if="canvases.current" ref="canvasBoardRef"
                 :setup-wd-signal="setupWdSignal"
                 @canvas-bbox="onCanvasBbox"
                 @canvas-activate="onCanvasActivate"
                 @open-workspace="onOpenWorkspace"
                 @close-workspace="onCloseWorkspace" />
    <!-- 画布关闭但工作区浮窗停靠在本列时，不显示“画布已关闭”占位 -->
    <div v-else-if="!wsVisible" class="empty-center glass">
      <div style="font-size: calc(24px * var(--font-scale)); margin-bottom:8px"><AppIcon name="palette" /></div>
      <template v-if="canvases.list.length">
        <div style="font-size: calc(15px * var(--font-scale)); margin-bottom:8px">画布已关闭</div>
        <div style="font-size: calc(12px * var(--font-scale)); opacity:.6">在右侧「画布列表」点击画布名可重新打开</div>
      </template>
      <template v-else>
        <div style="font-size: calc(15px * var(--font-scale)); margin-bottom:8px">还没有画布</div>
        <div style="font-size: calc(12px * var(--font-scale)); opacity:.6">在右侧「画布列表」点 "+" 新建，或从左侧拖拽智能体到此处</div>
      </template>
    </div>

    <!-- 🗂 全局唯一的工作区浮窗（跨画布单例）：画布打开时浮动/可钉住，画布关闭时停靠在
         center 列内（docked，不可拖动） -->
    <WorkspaceOverlay v-if="wsVisible"
                      :visible="wsVisible"
                      :canvas-id="wsCanvasId"
                      :canvas-open="!!canvases.current"
                      :docked="!canvases.current"
                      :workdir="currentWorkdir"
                      :pinned="wsGlobal.pinned"
                      :edge="wsGlobal.edge"
                      :scale="currentScale"
                      :bbox="currentBbox"
                      :viewport-el="viewportEl"
                      :float-x="wsGlobal.floatX"
                      :float-y="wsGlobal.floatY"
                      @close="onCloseWorkspace"
                      @setup-workdir="onSetupWorkdir"
                      @set-pinned="onSetPinned"
                      @set-edge="onSetEdge"
                      @update-float-pos="onUpdateFloatPos" />
  </div>
</template>

<style scoped>
.main-view { display: flex; flex-direction: column; min-height: 0; }
.empty-center { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; }
</style>
