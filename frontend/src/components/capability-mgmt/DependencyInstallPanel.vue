<script setup lang="ts">
import { onMounted, ref, computed } from 'vue'
import { api } from '@/api'

interface DepAsset {
  id: string
  kind: string
  optional: boolean
  status: string            // ok / missing
  reason?: string
  size?: number             // 字节（压缩包大小，用于进度/预期管理）
  sha256?: string
  target?: string
  marker?: string
  warn?: string[]
}

interface DepEntry {
  type: 'plugin' | 'skill'
  label: string
  status?: string              // "ok" | "dependency_error" | "load_error"
  load_error?: string | null   // exec_module 失败时的错误信息
  ready?: boolean              // 装了且必需资产都在 → 才叫"可直接使用"
  pip: string[]
  pip_installed: string[]
  pip_still_missing: string[]  // 最终仍未满足的 pip 包
  npm_installed: boolean | null
  npm_missing: boolean         // npm 依赖未满足（npm 不可用或 install 失败）
  external: { name: string; url: string; description: string }[]
  assets?: DepAsset[]
  assets_missing?: string[]
  assets_missing_required?: string[]
}

interface DepSnapshot {
  plugins: Record<string, DepEntry>
  skills: Record<string, DepEntry>
  summary: {
    total: number; with_external: number; with_pip: number; with_npm: number
    with_assets?: number; with_assets_missing?: number; not_ready?: number
  }
}

interface JobState {
  id: string
  pct: number
  stage: string
  current: string
  bytes_done: number
  bytes_total: number
  done: boolean
  error?: string | null
  target: string          // 哪个插件
}

function statusBadge(s: string | undefined): { cls: string; text: string } | null {
  if (s === 'dependency_error') return { cls: 'st-missing', text: '⚠ 依赖缺失' }
  if (s === 'load_error') return { cls: 'st-error', text: '✗ 加载失败' }
  return null
}

function mb(bytes?: number): string {
  if (!bytes) return ''
  return bytes >= 1048576 ? `${(bytes / 1048576).toFixed(0)} MB` : `${(bytes / 1024).toFixed(0)} KB`
}

const loading = ref(false)
const error = ref('')
const data = ref<DepSnapshot | null>(null)

async function load() {
  loading.value = true
  error.value = ''
  try {
    data.value = await api.capabilities.dependencies()
  } catch (e: any) {
    error.value = e?.message || String(e)
  } finally {
    loading.value = false
  }
}
// 进入面板（点进依赖安装 Tab）时自动刷新：先展示缓存快照，再自动重新扫描+安装
onMounted(async () => {
  await load()
  reload()
})

// —— 安装任务（后台跑，前端只轮询进度）——
const job = ref<JobState | null>(null)
const reloadMsg = ref<{ type: 'ok' | 'warn' | 'err'; text: string } | null>(null)
let pollTimer: number | undefined

function stopPoll() {
  if (pollTimer) window.clearInterval(pollTimer)
  pollTimer = undefined
}

async function startInstall(names: string[], label: string) {
  if (job.value && !job.value.done) return
  reloadMsg.value = null
  try {
    const r = await api.capabilities.installDeps(names, ['pip', 'npm', 'assets'])
    job.value = {
      id: r.job_id, pct: 0, stage: 'queued', current: '', bytes_done: 0,
      bytes_total: 0, done: false, target: label,
    }
    stopPoll()
    pollTimer = window.setInterval(async () => {
      if (!job.value) return stopPoll()
      try {
        const j = await api.capabilities.depJob(job.value.id)
        if (!j.ok || !j.job) {
          stopPoll()
          reloadMsg.value = { type: 'err', text: `任务丢失：${j.error || '未知原因'}` }
          job.value = null
          return
        }
        const jb = j.job
        job.value = {
          id: jb.id, pct: jb.pct || 0, stage: jb.stage || '', current: jb.current || '',
          bytes_done: jb.bytes_done || 0, bytes_total: jb.bytes_total || 0,
          done: !!jb.done, error: jb.error, target: job.value.target,
        }
        if (jb.done) {
          stopPoll()
          await load()
          if (jb.error) {
            reloadMsg.value = { type: 'err', text: `✗ 安装失败：${jb.error}` }
          } else {
            const missing = [...Object.values(data.value?.plugins || {}), ...Object.values(data.value?.skills || {})]
              .filter(e => (e.assets_missing_required || []).length || e.pip_still_missing?.length || e.npm_missing)
            if (missing.length) {
              reloadMsg.value = { type: 'warn', text: `⚠ 已处理，但仍有 ${missing.length} 项依赖未就绪（可重试或看后端日志）` }
            } else {
              reloadMsg.value = { type: 'ok', text: '✓ 依赖已就绪，可直接使用' }
            }
          }
          window.setTimeout(() => { job.value = null }, 2500)
        }
      } catch (e: any) {
        stopPoll()
        reloadMsg.value = { type: 'err', text: `轮询失败：${e?.message || e}` }
      }
    }, 900)
  } catch (e: any) {
    reloadMsg.value = { type: 'err', text: `启动安装失败：${e?.message || e}` }
  }
}

function installAll() {
  const keys = [
    ...Object.keys(data.value?.plugins || {}),
    ...Object.keys(data.value?.skills || {}),
  ]
  void startInstall(keys, '全部能力')
}

// 按"插件/技能"两列分别排序（有错误的最前，其次未就绪的，再次 external/pip 多的）
function sortEntries(map: Record<string, DepEntry> | undefined): { key: string; deps: DepEntry }[] {
  if (!map) return []
  return Object.entries(map)
    .map(([k, v]) => ({ key: k, deps: v }))
    .sort((a, b) => {
      const ae = a.deps.status && a.deps.status !== 'ok' ? 1 : 0
      const be_ = b.deps.status && b.deps.status !== 'ok' ? 1 : 0
      if (be_ !== ae) return be_ - ae
      const an = a.deps.ready === false ? 1 : 0
      const bn = b.deps.ready === false ? 1 : 0
      if (bn !== an) return bn - an
      const be = (b.deps.external?.length || 0) - (a.deps.external?.length || 0)
      if (be) return be
      return (b.deps.pip?.length || 0) - (a.deps.pip?.length || 0)
    })
}

// 两列结构：左列插件 / 右列技能
const columns = computed(() => [
  { id: 'plugins', title: '插件', icon: 'puzzle', cls: 'col-plugins', entries: sortEntries(data.value?.plugins) },
  { id: 'skills', title: '技能', icon: 'zap', cls: 'col-skills', entries: sortEntries(data.value?.skills) },
])

// 有异常（依赖缺失 / 加载失败）的条目总数
const errorCount = computed(() => {
  const all = [...(data.value?.plugins ? Object.values(data.value.plugins) : []),
               ...(data.value?.skills ? Object.values(data.value.skills) : [])]
  return all.filter(e => e.status && e.status !== 'ok').length
})

const notReadyCount = computed(() => {
  const all = [...(data.value?.plugins ? Object.values(data.value.plugins) : []),
               ...(data.value?.skills ? Object.values(data.value.skills) : [])]
  return all.filter(e => e.ready === false).length
})

function pipStatus(spec: string, entry: DepEntry): 'missing' | 'new' | 'ok' {
  if (entry.pip_still_missing?.includes(spec)) return 'missing'
  return entry.pip_installed?.includes(spec) ? 'new' : 'ok'
}

function assetMissing(entry: DepEntry, a: DepAsset): boolean {
  return a.status !== 'ok'
}

function entryNeedsInstall(entry: DepEntry): boolean {
  return !!(entry.assets_missing_required?.length
    || (entry.assets_missing?.length && entry.type === 'plugin')
    || entry.pip_still_missing?.length
    || entry.npm_missing)
}

function columnSummary(entries: { key: string; deps: DepEntry }[]) {
  if (!entries.length) return null
  return {
    total: entries.length,
    with_pip: entries.filter(e => e.deps.pip?.length).length,
    with_assets: entries.filter(e => e.deps.assets?.length).length,
    with_external: entries.filter(e => e.deps.external?.length).length,
    with_errors: entries.filter(e => e.deps.status && e.deps.status !== 'ok').length,
  }
}
</script>

<template>
  <div class="dep-panel">
    <!-- 头部汇总 -->
    <div class="dep-header">
      <div class="dep-summary" v-if="data">
        <span class="ds-chip"><AppIcon name="package" /> 共 {{ data.summary.total }} 项</span>
        <span class="ds-chip pip"><AppIcon name="terminal" /> pip {{ data.summary.with_pip }} 项</span>
        <span class="ds-chip npm"><AppIcon name="package" /> npm {{ data.summary.with_npm }} 项</span>
        <span class="ds-chip ext"><AppIcon name="download" /> 文件型 {{ data.summary.with_assets ?? 0 }} 项</span>
        <span class="ds-chip ext" v-if="data.summary.with_external"><AppIcon name="link" /> 外部应用 {{ data.summary.with_external }} 项</span>
        <span v-if="notReadyCount" class="ds-chip err"><AppIcon name="alert-triangle" /> {{ notReadyCount }} 项未就绪</span>
        <span v-else-if="errorCount" class="ds-chip err"><AppIcon name="alert-triangle" /> {{ errorCount }} 项异常</span>
      </div>
      <div class="dep-actions">
        <button class="btn sm ghost" @click="load" :disabled="loading || (!!job && !job.done)" title="重新读取依赖状态（不安装）">
          ⟳ 刷新
        </button>
        <button class="btn sm primary" @click="installAll" :disabled="!!job && !job.done"
                title="后台安装缺失的 pip / npm / 文件型依赖，装完自动热重载">
          <span v-if="job && !job.done">安装中 {{ job.pct }}%</span>
          <span v-else>⬇ 安装缺失依赖</span>
        </button>
      </div>
    </div>

    <!-- 任务进度 -->
    <div v-if="job" class="job-bar" :class="{ done: job.done }">
      <div class="jb-head">
        <span class="jb-stage">{{ job.stage }}</span>
        <span class="jb-cur mono">{{ job.current || job.target }}</span>
        <span class="jb-bytes" v-if="job.bytes_total">{{ mb(job.bytes_done) }} / {{ mb(job.bytes_total) }}</span>
        <span class="jb-pct">{{ job.pct }}%</span>
      </div>
      <div class="jb-track"><div class="jb-fill" :style="{ width: job.pct + '%' }"></div></div>
    </div>

    <!-- 安装结果提示 -->
    <div v-if="reloadMsg" class="reload-msg" :class="reloadMsg.type">{{ reloadMsg.text }}</div>

    <!-- 加载 / 错误 -->
    <div v-if="(loading || refreshLoading) && !data" class="dep-empty">{{ refreshLoading ? '⟳ 正在扫描并安装依赖…' : '加载中…' }}</div>
    <div v-else-if="error" class="dep-empty err">加载失败：{{ error }}</div>
    <div v-else-if="!data" class="dep-empty">暂无数据</div>

    <!-- 两列布局：左插件 / 右技能 -->
    <div v-else class="dep-cols">
      <section v-for="col in columns" :key="col.id" class="dep-col" :class="col.cls">
        <header class="col-head">
          <h3><AppIcon :name="col.icon" /> {{ col.title }}</h3>
          <span v-if="columnSummary(col.entries)" class="col-summary">
            {{ columnSummary(col.entries)!.total }} 项
            · <AppIcon name="terminal" /> {{ columnSummary(col.entries)!.with_pip }}
            · <AppIcon name="download" /> {{ columnSummary(col.entries)!.with_assets }}
            <template v-if="columnSummary(col.entries)!.with_errors">
              · <AppIcon name="alert-triangle" /> {{ columnSummary(col.entries)!.with_errors }} 异常
            </template>
          </span>
        </header>

        <div v-if="col.entries.length" class="dep-list">
          <div v-for="item in col.entries" :key="item.key" class="dep-card glass">
            <!-- 卡片头部 -->
            <div class="dc-head">
              <span class="dc-type" :class="item.deps.type === 'plugin' ? 'tp' : 'ts'">
                <template v-if="item.deps.type === 'plugin'"><AppIcon name="puzzle" /> 插件</template>
                <template v-else><AppIcon name="zap" /> 技能</template>
              </span>
              <span class="dc-label">{{ item.deps.label || item.key }}</span>
              <span class="dc-key mono">{{ item.key }}</span>
              <span v-if="item.deps.ready === false" class="dc-status st-missing">未就绪</span>
              <span v-else-if="statusBadge(item.deps.status)"
                    class="dc-status"
                    :class="statusBadge(item.deps.status)!.cls"
                    :title="item.deps.load_error || ''">
                {{ statusBadge(item.deps.status)!.text }}
              </span>
              <button v-if="entryNeedsInstall(item.deps)" class="btn xs ghost dc-fix"
                      :disabled="!!job && !job.done"
                      @click="startInstall([item.key], item.deps.label || item.key)">
                安装此项
              </button>
            </div>
            <!-- 加载失败原因 -->
            <div v-if="item.deps.load_error" class="dc-load-err mono">
              {{ item.deps.load_error }}
            </div>

            <!-- 文件型依赖（assets）：二进制运行时 / 私有 venv / 模型权重 -->
            <div class="dc-section" v-if="item.deps.assets?.length">
              <div class="dc-sec-title"><AppIcon name="download" /> 文件型依赖</div>
              <div class="asset-list">
                <div v-for="a in item.deps.assets" :key="a.id" class="asset-item"
                     :class="{ ok: !assetMissing(item.deps, a), miss: assetMissing(item.deps, a) }">
                  <span class="as-id mono">{{ a.id }}</span>
                  <span class="as-kind">{{ a.kind }}</span>
                  <span v-if="a.size" class="as-size">{{ mb(a.size) }}</span>
                  <span v-if="a.optional" class="as-opt">可选</span>
                  <span v-if="!assetMissing(item.deps, a)" class="as-badge ok">已就位</span>
                  <span v-else class="as-badge miss">
                    {{ a.optional ? '未安装（不影响主功能）' : '缺失（必须安装）' }}
                  </span>
                  <span v-if="a.reason && assetMissing(item.deps, a)" class="as-reason" :title="a.reason">{{ a.reason }}</span>
                </div>
              </div>
            </div>

            <!-- pip 依赖 -->
            <div class="dc-section">
              <div class="dc-sec-title"><AppIcon name="terminal" /> pip 依赖</div>
              <div v-if="item.deps.pip?.length" class="dc-pip-list">
                <div v-for="spec in item.deps.pip" :key="spec" class="pip-item"
                     :class="pipStatus(spec, item.deps)">
                  <span class="pip-spec mono">{{ spec }}</span>
                  <span v-if="pipStatus(spec, item.deps) === 'missing'" class="pip-badge missing"><AppIcon name="alert-triangle" /> 缺失</span>
                  <span v-else-if="pipStatus(spec, item.deps) === 'new'" class="pip-badge new">本次新安装</span>
                  <span v-else class="pip-badge ok">已声明</span>
                </div>
              </div>
              <div v-else class="dc-none">— 无 pip 依赖 —</div>
            </div>

            <!-- npm 状态 -->
            <div class="dc-section">
              <div class="dc-sec-title"><AppIcon name="package" /> npm 依赖</div>
              <div v-if="item.deps.npm_installed === null" class="dc-none">— 未声明 —</div>
              <div v-else-if="item.deps.npm_installed" class="npm-badge ok"><AppIcon name="circle-check" /> npm 依赖已就绪</div>
              <div v-else-if="item.deps.npm_missing" class="npm-badge unavail"><AppIcon name="alert-triangle" /> npm 不可用或安装失败</div>
              <div v-else class="npm-badge err"><AppIcon name="circle-x" /> npm 依赖安装失败</div>
            </div>

            <!-- external 下载链接 -->
            <div v-if="item.deps.external?.length" class="dc-section dc-ext">
              <div class="dc-sec-title"><AppIcon name="link" /> 外部应用（需手动安装）</div>
              <div v-for="ext in item.deps.external" :key="ext.name" class="ext-item">
                <div class="ext-name"><AppIcon name="clipboard-paste" /> {{ ext.name }}</div>
                <div v-if="ext.description" class="ext-desc">{{ ext.description }}</div>
                <a v-if="ext.url" :href="ext.url" target="_blank" rel="noopener" class="ext-link">
                  下载 → {{ ext.url }}
                </a>
                <div v-else class="ext-no-url">（未提供下载地址）</div>
              </div>
            </div>
          </div>
        </div>
        <div v-else class="dep-empty-col">暂无{{ col.id === 'plugins' ? '插件' : '技能' }}</div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.dep-panel { display: flex; flex-direction: column; gap: 10px; height: 100%; }
.dep-header {
  display: flex; align-items: center; gap: 12px; justify-content: space-between;
  padding: 8px 12px; border-radius: 10px; flex-shrink: 0;
  background: rgba(var(--surface-rgb), 0.04); border: 1px solid rgba(var(--surface-rgb), 0.08);
}
.dep-summary { display: flex; gap: 8px; flex-wrap: wrap; }
.dep-actions { display: flex; gap: 8px; flex-shrink: 0; }
.ds-chip {
  font-size: calc(12px * var(--font-scale)); padding: 2px 9px; border-radius: 999px;
  background: rgba(var(--surface-rgb), 0.08); border: 1px solid rgba(var(--surface-rgb), 0.12);
}
/* pip / npm / 扩展 三类来源标签统一强调色（原蓝/红/绿三色过于花哨） */
.ds-chip.pip { background: rgba(var(--accent-rgb), 0.15); color: var(--accent-light); border-color: rgba(var(--accent-rgb), 0.3); }
.ds-chip.npm { background: rgba(var(--accent-rgb), 0.15); color: var(--accent-light); border-color: rgba(var(--accent-rgb), 0.3); }
.ds-chip.ext { background: rgba(var(--accent-rgb), 0.15); color: var(--accent-light); border-color: rgba(var(--accent-rgb), 0.3); }
.ds-chip.err { background: rgba(220, 100, 100, 0.15); color: #e09090; border-color: rgba(220, 100, 100, 0.3); }
.dep-empty { padding: 40px; text-align: center; opacity: .5; font-size: calc(13px * var(--font-scale)); }
.dep-empty.err { color: #e08080; opacity: 1; }

/* 任务进度条 */
.job-bar {
  padding: 8px 12px; border-radius: 8px; flex-shrink: 0;
  background: rgba(var(--accent-rgb), 0.08); border: 1px solid rgba(var(--accent-rgb), 0.25);
}
.job-bar.done { background: rgba(100, 220, 160, 0.08); border-color: rgba(100, 220, 160, 0.3); }
.jb-head { display: flex; align-items: center; gap: 10px; font-size: calc(11px * var(--font-scale)); margin-bottom: 6px; }
.jb-stage { padding: 1px 7px; border-radius: 4px; background: rgba(var(--surface-rgb), 0.1); }
.jb-cur { opacity: .8; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
.jb-bytes { opacity: .6; }
.jb-pct { font-weight: 600; color: var(--accent-light); }
.jb-track { height: 5px; border-radius: 3px; background: rgba(var(--surface-rgb), 0.12); overflow: hidden; }
.jb-fill { height: 100%; background: linear-gradient(90deg, var(--accent), var(--accent-light)); transition: width .4s ease; }

.reload-msg {
  padding: 8px 14px; border-radius: 8px; font-size: calc(12px * var(--font-scale));
  border: 1px solid; flex-shrink: 0;
}
.reload-msg.ok { color: #80d8b0; background: rgba(100, 220, 160, 0.08); border-color: rgba(100, 220, 160, 0.3); }
.reload-msg.warn { color: #f0c060; background: rgba(220, 180, 60, 0.08); border-color: rgba(220, 180, 60, 0.3); }
.reload-msg.err { color: #e09090; background: rgba(220, 100, 100, 0.08); border-color: rgba(220, 100, 100, 0.3); }

/* —— 两列布局 —— */
.dep-cols {
  display: grid; grid-template-columns: 1fr 1fr; gap: 12px;
  flex: 1; min-height: 0;
}
@media (max-width: 960px) { .dep-cols { grid-template-columns: 1fr; } }
.dep-col {
  display: flex; flex-direction: column; min-height: 0;
  background: rgba(var(--surface-rgb), 0.02); border: 1px solid rgba(var(--surface-rgb), 0.06);
  border-radius: 10px; padding: 10px; overflow: hidden;
}
.col-plugins { border-color: rgba(var(--accent-rgb), 0.18); }
.col-skills  { border-color: rgba(var(--accent-rgb), 0.18); }

.col-head {
  display: flex; align-items: center; gap: 10px; margin-bottom: 8px; padding: 4px 8px;
  flex-shrink: 0; border-radius: 6px;
  background: rgba(var(--surface-rgb), 0.04);
}
.col-head h3 { font-size: calc(13px * var(--font-scale)); margin: 0; }
.col-summary { font-size: calc(11px * var(--font-scale)); opacity: .55; margin-left: auto; }

.dep-list { display: flex; flex-direction: column; gap: 8px; overflow-y: auto; flex: 1; padding-right: 2px; }
.dep-empty-col { padding: 30px; text-align: center; opacity: .45; font-size: calc(12px * var(--font-scale)); }

/* —— 卡片 —— */
.dep-card { padding: 12px 14px; }
.dc-head { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; flex-wrap: wrap; }
.dc-type {
  font-size: calc(10px * var(--font-scale)); padding: 2px 7px; border-radius: 4px;
  border: 1px solid rgba(var(--surface-rgb), 0.15); background: rgba(var(--surface-rgb), 0.06);
}
.dc-type.tp { color: var(--accent-light); border-color: rgba(var(--accent-rgb), 0.3); background: rgba(var(--accent-rgb), 0.1); }
.dc-type.ts { color: var(--accent-light); border-color: rgba(var(--accent-rgb), 0.3); background: rgba(var(--accent-rgb), 0.1); }
.dc-label { font-weight: 600; font-size: calc(13px * var(--font-scale)); }
.dc-key { font-size: calc(10px * var(--font-scale)); opacity: .5; }
.dc-status {
  font-size: calc(10px * var(--font-scale)); padding: 2px 7px; border-radius: 4px;
  border: 1px solid;
}
.dc-status.st-missing { color: #f0c060; border-color: rgba(220, 180, 60, 0.35); background: rgba(220, 180, 60, 0.1); }
.dc-status.st-error { color: #e09090; border-color: rgba(220, 100, 100, 0.35); background: rgba(220, 100, 100, 0.1); }
.dc-fix { margin-left: auto; }
.dc-load-err {
  font-size: calc(10px * var(--font-scale)); padding: 5px 8px; border-radius: 5px;
  margin-bottom: 8px; color: #e09090; opacity: .85;
  background: rgba(220, 100, 100, 0.06); border: 1px solid rgba(220, 100, 100, 0.18);
  word-break: break-all; line-height: 1.5;
}
.dc-section { margin-top: 8px; }
.dc-sec-title {
  font-size: calc(10px * var(--font-scale)); text-transform: uppercase; letter-spacing: 1px;
  color: rgba(var(--text-rgb), 0.68); margin-bottom: 5px;
}
.dc-none { font-size: calc(11px * var(--font-scale)); opacity: .4; padding: 2px 0; }

/* 文件型依赖 */
.asset-list { display: flex; flex-direction: column; gap: 5px; }
.asset-item {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  padding: 5px 9px; border-radius: 6px; font-size: calc(11px * var(--font-scale));
  border: 1px solid rgba(var(--surface-rgb), 0.12); background: rgba(var(--surface-rgb), 0.03);
}
.asset-item.miss { border-color: rgba(220, 180, 60, 0.35); background: rgba(220, 180, 60, 0.07); }
.asset-item.ok { border-color: rgba(100, 220, 160, 0.28); }
.as-id { font-weight: 600; }
.as-kind { font-size: calc(9px * var(--font-scale)); opacity: .6; padding: 1px 5px; border: 1px solid rgba(var(--surface-rgb), 0.15); border-radius: 3px; }
.as-size { opacity: .7; }
.as-opt { font-size: calc(9px * var(--font-scale)); opacity: .6; padding: 1px 5px; border-radius: 3px; background: rgba(var(--surface-rgb), 0.1); }
.as-badge { font-size: calc(9px * var(--font-scale)); padding: 1px 6px; border-radius: 3px; margin-left: auto; }
.as-badge.ok { color: #80d8b0; background: rgba(100, 220, 160, 0.15); }
.as-badge.miss { color: #f0c060; background: rgba(220, 180, 60, 0.18); }
.as-reason { font-size: calc(9px * var(--font-scale)); opacity: .5; flex-basis: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.dc-pip-list { display: flex; flex-wrap: wrap; gap: 5px; }
.pip-item {
  display: inline-flex; align-items: center; gap: 5px;
  padding: 3px 8px; border-radius: 5px; font-size: calc(11px * var(--font-scale));
  border: 1px solid rgba(var(--surface-rgb), 0.15); background: rgba(var(--surface-rgb), 0.04);
}
.pip-item.new { border-color: rgba(100, 220, 160, 0.4); background: rgba(100, 220, 160, 0.08); }
.pip-spec { font-size: calc(10px * var(--font-scale)); }
.pip-badge { font-size: calc(9px * var(--font-scale)); padding: 1px 5px; border-radius: 3px; }
.pip-badge.ok { color: #80d8b0; opacity: .7; }
.pip-badge.new { color: #a0ffc8; background: rgba(100, 220, 160, 0.2); }
.pip-badge.missing { color: #f0c060; background: rgba(220, 180, 60, 0.2); }
.pip-item.missing { border-color: rgba(220, 180, 60, 0.4); background: rgba(220, 180, 60, 0.08); }

.npm-badge { display: inline-block; font-size: calc(11px * var(--font-scale)); padding: 3px 8px; border-radius: 5px; }
.npm-badge.ok { color: #80d8b0; background: rgba(100, 220, 160, 0.1); border: 1px solid rgba(100, 220, 160, 0.3); }
.npm-badge.err { color: #e09090; background: rgba(220, 100, 100, 0.1); border: 1px solid rgba(220, 100, 100, 0.3); }
.npm-badge.unavail { color: #f0c060; background: rgba(220, 180, 60, 0.1); border: 1px solid rgba(220, 180, 60, 0.3); }

.dc-ext {
  background: rgba(var(--surface-rgb), 0.04); border: 1px dashed rgba(var(--surface-rgb), 0.18);
  border-radius: 7px; padding: 8px 10px; margin-top: 10px;
}
.ext-item { padding: 5px 0; border-bottom: 1px dashed rgba(var(--surface-rgb), 0.08); }
.ext-item:last-child { border-bottom: none; }
.ext-name { font-weight: 600; font-size: calc(12px * var(--font-scale)); }
.ext-desc { font-size: calc(11px * var(--font-scale)); opacity: .75; margin: 2px 0 3px; }
.ext-link {
  display: inline-block; color: var(--accent); text-decoration: none; font-size: calc(11px * var(--font-scale));
  padding: 3px 8px; border-radius: 5px; background: rgba(var(--accent-rgb), 0.12); border: 1px solid rgba(var(--accent-rgb), 0.25);
  transition: background .15s; word-break: break-all;
}
.ext-link:hover { background: rgba(var(--accent-rgb), 0.22); }
.ext-no-url { font-size: calc(10px * var(--font-scale)); opacity: .4; font-style: italic; }
</style>
