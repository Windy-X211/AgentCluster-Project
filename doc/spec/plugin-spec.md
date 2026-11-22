# 插件开发规范 (Plugin Specification)

> 本规范描述 AgentCluster 插件系统的目录结构、文件格式、依赖声明与加载机制。
> 遵循此规范创建的插件会被系统自动发现、自动安装依赖、自动注册为可调用工具。

## 1. 目录结构

每个插件是一个独立文件夹，放在 `AppData/plugins/` 下：

```
AppData/plugins/
  my_plugin/               ← 文件夹名 = kebab-case / snake_case，与 manifest.yaml 的 name 字段一致
    manifest.yaml          ← 【必选】插件级元数据
    tool.yaml              ← 【必选】LLM 工具定义（function calling schema）
    tool.py                ← 【必选】执行代码（必须有 run(**kwargs) 函数）
    requirements.txt       ← 【可选】额外 pip 依赖（也可写在 manifest 的 dependencies 里）
    package.json           ← 【可选】npm 依赖（如果插件用 Node.js）
    *.py / *.json / ...    ← 【可选】插件需要的其他模块/配置文件
```

## 2. manifest.yaml（插件元数据）

最小示例：

```yaml
version: "1.0.0"
type: "plugin"
name: "my_plugin"                    # 必须与文件夹名一致
label:
  zh_Hans: "我的插件"
  en_US: "My Plugin"
author: "YourName"
description:
  zh_Hans: "一句话描述插件做什么"
  en_US: "One-sentence description"
icon: "🔧"                            # emoji 图标
tags: ["utility"]
```

### 字段说明

| 字段 | 必选 | 类型 | 说明 |
|------|------|------|------|
| `version` | 是 | string | 版本号，遵循 semver |
| `type` | 是 | string | 固定 `"plugin"` |
| `name` | 是 | string | kebab-case 或 snake-case，必须与文件夹名一致 |
| `label` | 是 | dict | 多语言显示名，至少提供 `zh_Hans` 或 `en_US` |
| `author` | 否 | string | 作者名或团队名 |
| `description` | 是 | dict | 多语言描述 |
| `icon` | 否 | string | emoji 图标 |
| `tags` | 否 | list[string] | 分类标签 |
| `dependencies` | **推荐** | object | 依赖声明（见第 4 节） |

## 3. tool.yaml（工具定义）

LLM 通过此文件知道插件能做什么、需要什么参数：

```yaml
identity:
  name: "my_plugin"                   # 必须与 manifest 的 name 一致

description: "执行某个操作，LLM 调之前会读这句话"

parameters:
  - name: "input_text"
    type: string
    required: true
    description: "用户要处理的文本"
  - name: "max_length"
    type: integer
    required: false
    description: "最大输出长度"
    default: 100
  - name: "mode"
    type: string
    required: false
    description: "处理模式"
    enum: ["fast", "deep"]

outputs:                              # 可选：描述 tool.py run() 的返回字段
  - name: "result"
    type: string
```

### parameter 字段说明

| 字段 | 必选 | 类型 | 说明 |
|------|------|------|------|
| `name` | 是 | string | 参数名 |
| `type` | 是 | string | `"string"` / `"integer"` / `"number"` / `"boolean"` |
| `required` | 否 | bool | 是否必填，默认 false |
| `description` | 否 | string | LLM 如何使用这个参数 |
| `default` | 否 | any | 默认值 |
| `enum` | 否 | list | 可选值列表 |

## 4. tool.py（执行代码）

必须暴露一个 `run(**kwargs)` 函数，返回 dict 结果：

```python
"""my_plugin —— 工具实现"""

def run(input_text: str, max_length: int = 100, mode: str = "fast") -> dict:
    """插件执行入口。

    Args:
        input_text: 用户传入的文本
        max_length: 最大输出长度
        mode: 处理模式

    Returns:
        {"result": "...", "meta": {...}}  或  {"error": "..."}
    """
    try:
        # 你的业务逻辑
        result = input_text[:max_length]
        return {"result": result, "mode": mode}
    except Exception as e:
        return {"error": str(e)}
```

### 最佳实践

- **总是 try-except**：捕获所有异常，返回 `{"error": "..."}` 而非让程序崩溃
- **kwargs 兼容**：函数签名可以用明确的参数名，LLM 会按 tool.yaml 传参
- **不要阻塞过久**：`run()` 应在合理时间内返回，耗时操作放到子线程
- **状态管理**：如果插件需要跨调用保持状态（如窗口句柄、连接），用模块级变量保存

## 5. 依赖声明（dependencies）

在 `manifest.yaml` 中声明依赖，系统加载插件时会**自动检测并安装**。

### 5.1 完整格式

```yaml
dependencies:
  # Python pip 包（缺失时自动 pip install）
  pip:
    - "requests>=2.28.0"
    - "Pillow>=9.0.0"
    - "python-docx>=1.0.0"

  # Node.js 包（插件目录有 package.json 时自动 npm install）
  # 写 true 表示"检查 package.json 并安装"
  npm: true

  # 外部应用（只打印下载提示，不自动安装）
  external:
    - name: "Everything Search"
      url: "https://www.voidtools.com/"
      description: "快速文件搜索工具，everything_search 插件必需"

    - name: "Python 3.10+"
      url: "https://www.python.org/downloads/"
      description: "运行插件所需的 Python 版本"
```

### 5.2 简写格式

如果只有 pip 依赖，可以用最简写法：

```yaml
dependencies: ["requests", "Pillow>=9.0.0"]
```

### 5.3 依赖检测机制

| 类型 | 检测方式 | 安装方式 | 失败处理 |
|------|----------|----------|----------|
| pip | importlib + `pip show` | `python -m pip install` | 打印 WARN，插件状态置 `dependency_error`，不阻塞加载 |
| npm | 检查 `package.json` 是否存在 | `npm install` | 打印 WARN，不阻塞插件加载 |
| assets（文件型） | 只 stat `marker` 文件（零开销、不联网） | 后台任务下载/解压/跑自举脚本（见 §5.5） | 必需项缺失 → `status=dependency_error`，`ready=false`；可选项缺失只提示 |
| external | 不检测 | 只打印名称 + 下载 URL | 一次性提示，不阻塞 |

> 检测分两种：**加载时体检**（`check_dependencies`，只读本地状态，绝不起 pip/网络）
> 和 **安装时执行**（`ensure_dependencies`，真正 pip/npm/下载）。
> 程序启动与 `/commands/reload` 只做体检，安装统一走后台任务，避免前端卡死。

### 5.4 requirements.txt 兼容

如果插件目录下有 `requirements.txt` 但没有 manifest 的 `dependencies.pip`，
系统**不会**自动读 requirements.txt（保持 manifest 为唯一依赖声明源）。
建议把核心依赖统一写到 manifest 中。

### 5.5 文件型依赖（assets）：重资源的标准声明方式

**适用场景**：pip 装不了的东西——Electron/Chromium 运行时、私有虚拟环境（venv）、
模型权重、预编译二进制、几十 MB 以上的静态资源。

**核心约定（必须遵守）**：

1. **不进 git**。市场仓库是 git 仓库，任何单文件 >100 MiB 都会被 GitHub 拒绝推送。
   大文件一律走 **Release 附件**（`https://github.com/<owner>/<repo>/releases/download/<tag>/<file>`）
   或任意可直链下载的存储，靠 `url` 字段获取。
2. **必须给 `marker`**。系统只通过 `marker`（相对插件目录的文件路径）判断"有没有装好"，
   不会去扫目录体积。`marker` 要选"装完才会出现的文件"（如 `electron_runtime/xxx.exe`、
   `_venv/.setup_ok`），不能选解压时可能已存在的文件名。
3. **必须给 `sha256` + `size`**（`kind: zip/tar.gz/file`）。下载后校验，防止半截包/CDN 篡改；
   缓存按 sha256 全局复用，多个插件引同一资产不会重复下载。
4. **`target` 必须在插件目录内**。系统对 target 做越界校验，`../` 一律拒绝。
5. **`optional: false` 才阻断**。必需资产缺失 → `status=dependency_error`，`ready=false`，
   前端显示"未就绪"；可选资产缺失只提示，不影响主功能。
6. **压缩包统一用 zip**（系统只用标准库解压，不引入 7z 依赖）。

```yaml
dependencies:
  pip: ["PyQt5>=5.15.9"]
  npm: true
  assets:
    # ① 下载官方 Release 的 zip，剥掉顶层目录后落到 electron_runtime/
    - id: electron_runtime            # 唯一标识，前端/日志里用它区分
      kind: zip                       # zip | tar.gz | tgz | file | script | model
      url: "https://github.com/Windy-X211/AgentCluster-Market/releases/download/assets-v1/electron_runtime-win32-x64.zip"
      sha256: "ac890ab88018a59cf56ffd2f39cf50484bbd3d0c3e000f779e7bb504321c03e3"
      size: 120283181                 # 字节，用于进度条和"要下多大"的预期
      target: electron_runtime        # 解压落地目录（相对插件目录）
      marker: electron_runtime/Hime Display.exe   # 判定"已就位"的文件
      strip_root: true                # zip 内含顶层目录时剥掉它
      optional: false

    # ② 私有 venv：交给插件自带的自举脚本装（pip 包太大、需要独立环境）
    - id: tts_env
      kind: script
      entry: tools/tts_setup.py       # 必须在插件目录内
      args: ["--install", "--json"]
      target: _tts_env
      marker: _tts_env/.setup_ok
      est_size: 176160768
      optional: true                  # 首次用到时再装也能接受 → 不阻断主功能
      timeout: 1800
```

**字段说明**

| 字段 | 必填 | 说明 |
|------|------|------|
| `id` | 是 | 资产唯一标识，同一插件内不可重复 |
| `kind` | 是 | `zip` / `tar.gz` / `tgz` / `file`（单文件下载）/ `script`（跑自举脚本）/ `model`（modelscope→huggingface 兜底） |
| `url` | zip/tar/file 必填 | 直链；支持 `http(s)://` 和 `file://`（本地测试用） |
| `sha256` | zip/tar/file 必填 | 小写十六进制，下载后校验，不匹配即失败并删坏包 |
| `size` | 建议 | 字节数，用于进度条 `bytes_total` 与"缺失体积 `missing_bytes`" |
| `target` | 是 | 落地路径（相对插件目录，禁止越界） |
| `marker` | 是 | 就位判定文件（相对插件目录） |
| `strip_root` | 否 | zip/tar 去掉单一顶层目录后落地，默认 false |
| `optional` | 否 | 默认 **false**（必需）。写 `true` 表示缺失不阻断 |
| `entry` / `args` | script 必填 | 自举脚本路径（插件目录内）+ 参数列表 |
| `timeout` | 否 | 自举脚本超时秒数，默认 1800 |

**安装语义**

- 已就位（marker 存在）→ 直接跳过，幂等；重复点安装不会重下。
- 下载 → 校验 sha256 → 解压到临时目录 → **原子替换** target（旧目录先备份，失败回滚）。
- 下载支持 **Range 断点续传**、镜像 `mirrors` 回退、3 次重试；缓存落在
  `%LOCALAPPDATA%\AgentCluster\cache\assets\<sha256>\`，删插件不影响缓存，重装秒完成。
- 同一资产并发安装会串行化（市场装插件 + 手动点"安装缺失依赖"不会抢同一个半截文件）。

### 5.6 自举脚本（bootstrap）的三条边界

`kind: script` 让插件自己装复杂环境（典型是私有 venv），但必须守住三条：

1. **必须在插件目录内**：`entry` 越界（`../`、绝对路径）直接拒绝执行。
2. **只允许 `.py` / `.ps1`**：其他后缀一律拒绝，避免被市场里的坏包当任意可执行文件跑。
3. **装前可见**：前端会在安装确认里列出**将执行的确切命令**（解释器 + 脚本 + args），
   用户点过才跑。

脚本自身要求：

- **幂等，且判据是"真实状态"而不是 marker**：先做真实自检（导入关键包 / 校验版本），
  通过就直接返回并**补写** marker；不通过才建 venv、装依赖。
  只看 marker 会踩两个坑：老安装、手工装的现成环境**没有 marker 但完全可用**（会被误判成
  "未安装"，用户点了安装又要白装一遍）；装了半截却残留 marker 则会误判"已就位"。
- **只写自己的 target 目录**：不要碰插件源码、不要写系统目录。
- **进度用 JSON 行**：`--json` 模式下每行输出一个对象，系统逐行解析并转成进度：

```json
{"stage": "venv", "pct": 10, "message": "创建虚拟环境"}
{"stage": "pip", "pct": 55, "message": "安装 torch"}
{"stage": "done", "pct": 100, "message": "已就绪"}
```

  非 JSON 行会被当作日志收集（前端最多展示 80 行），不会打断进度解析。
- **只有真正装完才写 marker**：装完再自检一次，通过才写；仍不可用就非 0 退出并说明原因。

最小自举脚本骨架：

```python
#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TARGET = HERE.parent / "_venv"          # 与 manifest 的 target 一致
MARKER = TARGET / ".setup_ok"
JSON = "--json" in sys.argv

def emit(stage, pct, message=""):
    if JSON:
        print(json.dumps({"stage": stage, "pct": pct, "message": message}, ensure_ascii=False), flush=True)

def ready() -> tuple[bool, str]:
    """幂等判定：不看 marker，直接做真实自检（关键包能不能 import）"""
    py = TARGET / "Scripts" / "python.exe" if os.name == "nt" else TARGET / "bin" / "python"
    if not py.exists():
        return False, "venv 不存在"
    r = subprocess.run([str(py), "-c", "import requests, numpy"], capture_output=True, text=True)
    return (r.returncode == 0), (r.stderr or "").strip()[-160:]

def main():
    ok, why = ready()
    if ok:
        if not MARKER.exists():          # 老环境/手工装：补写标记，别重装
            MARKER.write_text("ok", encoding="utf-8")
        emit("done", 100, "已就绪，跳过")
        return 0
    MARKER.unlink(missing_ok=True)       # 半残则重装
    emit("check", 2, "自检未通过：" + why)
    emit("venv", 10, "创建虚拟环境")
    subprocess.run([sys.executable, "-m", "venv", str(TARGET)], check=True)
    py = TARGET / "Scripts" / "python.exe" if os.name == "nt" else TARGET / "bin" / "python"
    emit("pip", 20, "安装依赖")
    subprocess.run([str(py), "-m", "pip", "install", "-r", str(HERE / "requirements-tts.txt")], check=True)
    ok, why = ready()                    # 装完再自检，通过才写 marker
    if not ok:
        emit("failed", 100, "安装后仍不可用：" + why)
        return 1
    MARKER.write_text("ok", encoding="utf-8")
    emit("done", 100, "已就绪")
    return 0

if __name__ == "__main__":
    sys.exit(main())
```

### 5.7 发布到市场前的 10 条检查

| # | 检查项 | 不通过的后果 |
|---|--------|-------------|
| 1 | 目录里没有 >100 MiB 的单文件（`electron_runtime/`、`_venv/`、权重都在 `.gitignore` 里） | GitHub 拒收，整个发布失败 |
| 2 | 大文件已打 zip 并**上传成 Release 附件**，`url`/`sha256`/`size` 三件套与实物一致 | 用户装上后永远缺资产 |
| 3 | 每个资产都有 `marker`，且 marker 只有"装完"才存在 | 误判已就位 / 反复重装 |
| 4 | `optional` 想清楚：缺了会阻断主功能的才写 `false` | 用户功能残废或被迫下大包 |
| 5 | `.gitignore` 排除运行期产物（`_tts_env/ _workers/ assets/ _frames/ _webdriver_profile/ *.log`） | 市场仓库膨胀、推送超时 |
| 6 | manifest 的 `version` 与市场 `index.json` 一致（发布脚本自动同步） | 用户看到旧版本/装到旧声明 |
| 7 | 插件里没有密钥、账号、绝对路径写死（见 §9） | 泄露 / 别人机器直接报错 |
| 8 | 缺依赖时的降级路径明确：要么报错，要么降级并**大声告警**（不要静默） | 用户以为装好了其实没好 |
| 9 | 本地跑过一次 `POST /commands/dependencies/install` 全流程，`ready=true` | 市场端第一次真实下载就翻车 |
| 10 | README 写明"首次使用会下载多大"，并给出离线安装方式（手动放目录 + marker） | 用户被 115 MB 下载惊到 / 断网没法用 |

### 5.8 前后端契约（开发者需要知道的现状）

| 层 | 接口 | 说明 |
|----|------|------|
| 加载体检 | `check_dependencies(deps, plugin_dir)` | 只 stat marker，零网络零 pip，返回 `assets/assets_missing/assets_missing_required` |
| 执行安装 | `ensure_dependencies(deps, plugin_dir, install_assets=True, progress_cb=…)` | 后台线程里跑，pip/npm/assets 全走完 |
| 后台任务 | `POST /commands/dependencies/install` `{names, types}` → `{job_id}` | `types` 取 `pip/npm/assets` 子集 |
| 任务进度 | `GET /commands/dependencies/job/<id>` / `.../stream`（SSE） | 字段 `stage/pct/current/bytes_done/bytes_total/done/error` |
| 状态快照 | `GET /commands/dependencies` | 每项带 `ready`、`assets_missing`、`missing_bytes` |
| 市场安装 | `POST /market/install` | 装完若依赖仍缺，**自动**入队一个后台任务并回 `job_id`；`plugin.ready=false` 时前端显示"补装依赖" |

> 因此插件作者**不需要**自己写"检测/下载/重试/解压/校验"逻辑——manifest 写清 `assets` 即可，
> 市场装、面板装、市场外手动装走的都是同一条路径。

## 6. 加载流程

```
程序启动 → load_plugins()
  ├─ 扫描 AppData/plugins/*/
  ├─ 对每个目录：
  │    ├─ 检查 manifest.yaml / tool.yaml / tool.py 是否都存在
  │    ├─ 解析 manifest.yaml 元数据
  │    ├─ 解析 dependencies 字段
  │    │    ├─ 加载时【只体检】：pip 已装？npm 有 package.json？assets 的 marker 在？
  │    │    │    （不起 pip、不联网、不下载 → 启动不被 115 MB 卡住）
  │    │    ├─ blocking=True（/commands/reload、能力管理页手动触发）时才真正 pip install
  │    │    └─ external: 打印下载提示（一次性）
  │    ├─ 动态 import tool.py
  │    ├─ 代码 OK 但必需 assets 缺失 → status=dependency_error + load_error 写明缺什么
  │    └─ 注册到 PLUGIN_REGISTRY
  └─ 已删除/损坏的插件自动从注册表移除

后台安装任务（市场安装 / 面板"安装缺失依赖"）
  → install_jobs.start_install_job(names, types)
     ├─ ensure_dependencies(blocking=True, install_assets=…)
     └─ 完成后 load_plugins(blocking=False) 刷新注册表
```

### 热重载

修改插件文件后，调用 `load_plugins()` 即可刷新注册表，无需重启程序：

```python
from plugins import load_plugins
load_plugins()  # 会自动重新检测依赖
```

## 7. 完整示例

### 示例 A：简单 HTTP 请求插件

```
AppData/plugins/http_request/
├── manifest.yaml
├── tool.yaml
└── tool.py
```

**manifest.yaml：**
```yaml
version: "0.0.1"
type: "plugin"
name: "http_request"
label:
  zh_Hans: "HTTP 请求"
  en_US: "HTTP Request"
author: "AgentCluster"
description:
  zh_Hans: "发起 GET/POST 请求访问外部 HTTP API"
  en_US: "Make HTTP requests to external APIs"
icon: "🌐"
tags: ["network", "http"]
dependencies:
  pip: ["requests>=2.28.0"]
```

**tool.yaml：**
```yaml
identity:
  name: "http_request"
description: "发起 HTTP 请求，返回响应内容"
parameters:
  - name: "url"
    type: string
    required: true
    description: "目标 URL"
  - name: "method"
    type: string
    required: false
    default: "GET"
    enum: ["GET", "POST", "PUT", "DELETE"]
    description: "HTTP 方法"
  - name: "headers"
    type: string
    required: false
    description: "可选的 JSON headers 字符串"
  - name: "body"
    type: string
    required: false
    description: "请求体（POST/PUT 时使用）"
  - name: "timeout"
    type: integer
    required: false
    default: 10
    description: "超时秒数"
```

**tool.py：**
```python
import json

def run(url: str, method: str = "GET", headers: str = "", body: str = "", timeout: int = 10) -> dict:
    try:
        import requests
        hdrs = json.loads(headers) if headers else {}
        resp = requests.request(method, url, headers=hdrs, data=body, timeout=timeout)
        return {
            "status_code": resp.status_code,
            "headers": dict(resp.headers),
            "body": resp.text,
        }
    except ImportError:
        return {"error": "requests 库未安装。请确保 dependencies 已正确声明。"}
    except Exception as e:
        return {"error": str(e)}
```

### 示例 B：需要外部应用的插件

```yaml
# manifest.yaml
name: "everything_search"
description: "Everything 快速文件搜索"
dependencies:
  pip: ["pywin32>=306"]
  external:
    - name: "Everything Search"
      url: "https://www.voidtools.com/"
      description: "必须先安装 Everything 并启用 HTTP 服务器（端口默认 8080）"
```

加载时会自动安装 pywin32，并在控制台打印 Everything 的下载提示。

## 8. 故障排查

| 现象 | 原因 | 解决 |
|------|------|------|
| 插件不加载 | 缺少 manifest.yaml / tool.yaml / tool.py | 检查三文件是否齐全 |
| `import xxx` 失败 | 依赖没声明或 pip install 失败 | 在 dependencies.pip 里声明，重启程序让它自动装 |
| npm install 没执行 | 目录下没 package.json 或 npm 不在 PATH | 确认 package.json 存在，手动 npm install |
| 依赖安装失败但插件还在 | 依赖检测失败不会阻止加载 | 在 tool.py 的 run() 里 try-except 返回 error |
| 依赖提示一直出现 | external 下载提示只会打印一次 | 重启程序会重置提示缓存 |
| 插件显示"未就绪 / 依赖异常" | 必需 `assets` 的 marker 不存在 | 能力管理 → 依赖安装 → 安装此插件；或按 README 手动放目录后补齐 marker |
| 目录里文件都在，面板却写"未安装（不影响主功能）" | 老环境/手工装的资产**没有 marker**，而宿主只认 marker | 点一次"安装此项"：自举脚本先做真实自检，通过就只补写 marker（秒回，不会重装几百 MB） |
| 市场装完点"补装依赖"没反应 | 资产服务器不可达 / sha256 不符 | 看任务日志（`/commands/dependencies/job/<id>`），确认 `url` 与 Release 附件一致 |
| 每次启动都提示要下载 | 上次装到一半就中断（marker 被写了） | 删掉 target 目录与 marker 重装；自举脚本只在真正成功后写 marker |
| 分享插件后泄露邮箱/授权码 | 敏感配置误存进插件文件夹 | 按第 9 节把配置移到用户级目录（`%LOCALAPPDATA%\AgentCluster\userdata\`），并从插件目录清除残留的 `*config*.json` |

## 9. 敏感信息与配置存储（强制）

**插件目录会被整体分享、拷贝、同步。任何包含密钥、授权码、账号、个人信息的配置绝不能放在插件文件夹内。**

| 类型 | 允许存放位置 | 禁止存放位置 |
|------|-------------|-------------|
| 密钥 / 授权码 / Token / 密码 | 用户级目录（如 `%LOCALAPPDATA%\AgentCluster\userdata\<plugin-name>\config.json`） | 插件目录（含子目录） |
| 个人化配置（用户账号、邮箱、偏好设置、路径映射） | 用户级目录（同上） | 插件目录 |
| 模板 / 公共默认值 / 示例 | 插件目录 | — |
| 用户数据快照 / 日志 / 缓存 | 用户级目录或系统临时目录（`%TEMP%`） | 插件目录 |

**规范要求：**

1. **存储位置**：含敏感信息的配置文件固定写入用户级目录（不在插件文件夹内），用 `os.makedirs(..., exist_ok=True)` 自动创建；**绝不回退到插件目录**（避免目录不存在时又写回插件文件夹）。
2. **manifest / tool.yaml**：不硬编码任何真实凭据（全部占位符），在 `description` 中说明用途与配置来源。
3. **tool.py**：读写配置的路径必须指向用户级目录；`run()` 读取后**不回显**敏感字段（如 `password`），只返回脱敏信息（如 `x***@***.com`）。
4. **分享前自检**：把插件目录打包给他人前，确认目录内无 `*config*.json`、无 `.env`、无含密钥的文件；敏感配置文件天然在用户级目录，不会被随之分享。

> 参考实现：技能 `progress-email-notify`（邮箱授权码存 `%LOCALAPPDATA%\AgentCluster\userdata\email_config.json`），其规则与技能规范 §6.6 一致。

## 10. 规范演进

- 当前版本：v1.2（新增 §5.5 文件型依赖 assets / §5.6 自举脚本边界 / §5.7 发布前检查 / §5.8 前后端契约）
- v1.1（新增 9. 敏感信息与配置存储强制规范）
- v1.0（2026-10）：首版
- 与 Dify plugin 规范兼容（manifest.yaml / tool.yaml 字段对齐）
- 新增 `dependencies` 字段为本系统扩展，其他平台会忽略它
- v1.2 的 `assets` 同样是本系统扩展：其他平台不认，但只要 `marker` 在，本系统就能正确识别"已手动装好"
