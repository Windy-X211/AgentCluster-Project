/**
 * Preload 脚本 —— 通过 contextBridge 暴露安全 API 给前端
 *
 * 前端调用方式：
 *   window.electronAPI.window.minimize()
 *   window.electronAPI.window.toggleMax()
 *   window.electronAPI.window.setBounds(x, y, w, h)
 *   ...
 *
 * 比 pywebview.api 更清晰的命名空间，同时保持 pywebview 风格的 camelCase
 */

const { contextBridge, ipcRenderer } = require('electron')

// 后端端口（和 main.cjs 里的 BACKEND_PORT 保持一致）
const BACKEND_PORT = 8870

contextBridge.exposeInMainWorld('electronAPI', {
  // ⚠️ API 基础地址（prod 模式下 file:// 协议 fetch('/api/...') 会变成 file:///api/...，
  // 必须用绝对 URL 才能打到后端！）
  apiBase: `http://127.0.0.1:${BACKEND_PORT}`,
  backendPort: BACKEND_PORT,

  // 主窗口显示信号：Vue 数据加载完后调这个，主进程才 show 窗口（防白屏闪烁）
  notifyReady: () => ipcRenderer.send('app:ready'),

  // 启动中窗口进度（内部用，splash 窗口自己监听）
  onSplashStep: (callback) => {
    ipcRenderer.on('splash:step', (_e, text, pct) => callback(text, pct))
  },
  // 启动中窗口：最小化 / 中止启动（内部用；✕=取消启动退出，主窗已存在时仅关画面）
  splashMinimize: () => ipcRenderer.send('splash:minimize'),
  splashAbort: () => ipcRenderer.send('splash:abort'),
  // 窗口控制
  window: {
    minimize: () => ipcRenderer.invoke('win:minimize'),
    toggleMax: () => ipcRenderer.invoke('win:toggleMax'),
    maximize: () => ipcRenderer.invoke('win:maximize'),
    restore: () => ipcRenderer.invoke('win:restore'),
    close: () => ipcRenderer.invoke('win:close'),
    getBounds: () => ipcRenderer.invoke('win:getBounds'),
    setBounds: (x, y, w, h) => ipcRenderer.invoke('win:setBounds', { x, y, width: w, height: h }),
    resize: (w, h) => ipcRenderer.invoke('win:resize', w, h),
    move: (x, y) => ipcRenderer.invoke('win:move', x, y),
    isMaximized: () => ipcRenderer.invoke('win:isMaximized'),
    /** 切换窗口全屏（true=进入全屏，false=退出全屏） */
    toggleFullscreen: () => ipcRenderer.invoke('win:toggleFullscreen'),
  },
  // 后端状态
  api: {
    health: () => ipcRenderer.invoke('api:health'),
  },
  // 剪贴板读写（对话输入框右键菜单「粘贴 / 复制」用）
  clipboard: {
    /** 读剪贴板纯文本（无内容返回 ''） */
    readText: () => ipcRenderer.invoke('clip:readText'),
    /** 写纯文本到剪贴板，成功返回 true */
    writeText: (text) => ipcRenderer.invoke('clip:writeText', text),
  },
  // 精灵悬浮球拓展（fairy_ball）：球窗/小对话窗/选区窗共用的桥
  fairy: {
    /** 打开主窗口（route 可选，如 '#/settings'） */
    openMain: (route) => ipcRenderer.invoke('fairy:openMain', route),
    /** 菜单动作：screenshot | quickchat | settings */
    action: (name, payload) => ipcRenderer.invoke('fairy:action', name, payload),
    /** 点击穿透开关（hit-test 模式：空白穿透、精灵可见部分接收；forward 保持 mousemove 派发供命中测试） */
    setIgnoreMouse: (ignore) => ipcRenderer.invoke('fairy:setIgnoreMouse', ignore),
    /** 上报精灵命中矩形（窗口内 CSS px）：主进程轮询光标位置做穿透兜底，不依赖转发钩子 */
    hitRect: (r) => ipcRenderer.invoke('fairy:hitRect', r),
    /** 右键 → 独立菜单窗：球窗把鼠标屏幕坐标交主进程定位弹窗 */
    openMenu: (x, y) => ipcRenderer.invoke('fairy:openMenu', x, y),
    /** 关闭菜单（菜单窗选完自关 / 全屏捕获层点击外部关闭时调用） */
    closeMenu: () => ipcRenderer.invoke('fairy:closeMenu'),
    /** 菜单页上报实际内容尺寸（主进程 setContentSize + 重定位） */
    menuSize: (w, h) => ipcRenderer.invoke('fairy:menuSize', w, h),

    /** 当前窗口位置（拖动计算用） */
    winPos: () => ipcRenderer.invoke('fairy:winPos'),
    /** 移动当前窗口到屏幕坐标 */
    moveTo: (x, y) => ipcRenderer.invoke('fairy:moveTo', x, y),

    /** 按下：主进程记录窗口原点 + 真实光标起点，返回本次拖动的 id */
    dragStart: () => ipcRenderer.invoke('fairy:dragStart'),
    /** 拖动中：主进程按真实光标位移移动窗口，返回是否已判定为拖动 */
    dragMove: (id) => ipcRenderer.invoke('fairy:dragMove', id),
    /** 松开：主进程裁决点击/拖动，返回 true 表示「点击」 */
    dragEnd: (id) => ipcRenderer.invoke('fairy:dragEnd', id),
    /** 主动取截图（'quick' 小窗 / 'main' 主窗）：挂载后调用，防 push 早于监听丢失 */
    takeShot: (scope) => ipcRenderer.invoke('fairy:takeShot', scope),
    /** 关闭当前窗口（frameless 自绘关闭按钮用） */
    closeWin: () => ipcRenderer.invoke('fairy:closeWin'),
  },
  // 区域截图选区窗桥
  snip: {
    /** 主进程把全屏截图 dataURL 发来（选区窗就绪后） */
    onImage: (callback) => {
      ipcRenderer.on('snip:image', (_e, dataUrl) => callback(dataUrl))
    },
    /** 选区完成/取消：{target:'main'|'quick'|'cancel', rect:{x,y,w,h}} */
    choose: (data) => ipcRenderer.invoke('snip:choose', data),
  },
  // 事件监听（主窗口最大化状态同步 / 精灵球截图提问 / 小窗补充截图）
  on: (channel, callback) => {
    const validChannels = ['win:maximized', 'fairy:shot', 'quick:shot']
    if (validChannels.includes(channel)) {
      ipcRenderer.on(channel, (_e, ...args) => callback(...args))
    }
  },
})
