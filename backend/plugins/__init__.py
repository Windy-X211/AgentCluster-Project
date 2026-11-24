"""插件系统 — 遵循 Dify 插件规范（最小集）

AppData/plugins/
  http_request/
    manifest.yaml        ← 插件级元数据（name/label/version/description/author/dependencies）
    tool.yaml            ← function calling schema（LLM 自动调的参数定义）
    tool.py              ← 真正执行，里面要有 run(**kwargs) 函数
  send_email/
    manifest.yaml
    tool.yaml
    tool.py

manifest.yaml 最小结构：
  version: "0.0.1"
  type: "plugin"
  name: "http_request"           ← kebab-case，与文件夹名一致
  label: { zh_Hans: "...", en_US: "..." }
  author: "AgentCluster"
  description:
    zh_Hans: "..."
    en_US: "..."
  icon: "🌐"
  tags: [...]

  # 【可选】依赖声明 — 系统加载时自动检测安装
  dependencies:
    pip:
      - "requests>=2.28.0"
      - "Pillow>=9.0.0"
    external:
      - name: "Everything Search"
        url: "https://www.voidtools.com/"
        description: "快速文件搜索工具（everything_search 插件必需）"

tool.yaml 最小结构（每个插件至少一个 tool）：
  identity:
    name: "http_request"
  description: "一句话，LLM 调它前读"
  parameters:
    - name: "method"
      type: string
      required: true
      description: "HTTP 方法"
      enum: ["GET", "POST"]
    - name: "url"
      type: string
      required: true
      description: "目标 URL"

tool.py：标准 run(**kwargs) 返回 dict。

能力分组（用户自定义）：
  系统支持在「能力列表」界面给插件和技能按功能/用途分组（如 浏览器类、自动化类、PPT制作）。
  分组信息存储在用户数据 `{storage_root}/capability_groups/plugins.json`（独立文件，不在 settings.json 中），
  持久化生效。生成插件时建议 kebab-case 名称带上领域关键词（如 `browser_control`、`ppt_translate`），
  便于用户拖进对应分组；批量生成同类插件时可提醒用户到「能力列表」把它们拖到合适的分组，
  编排师选能力时会优先从同组挑选。

对外 API（保持不变，agent_runtime 和 commands.py 无感知）：
  list_plugins() → dict[name] = {label, description, params, ...}
  run_plugin(tool_name, **kwargs) → result dict（首参故意不叫 name，避开插件参数 name 冲突）
  build_plugin_tool(name) → OpenAI function-calling schema（commands.py 调用）
"""
import importlib.util, sys, re, json, hashlib, os
from pathlib import Path
from typing import Any
import contextvars
import threading

_STOP_EVENT_CTX: contextvars.ContextVar = contextvars.ContextVar("plugin_stop_event", default=None)


def set_stop_event(event):
    """设置当前上下文的停止事件，agent_reply 开始时调用。返回 reset token。"""
    return _STOP_EVENT_CTX.set(event)


def get_stop_event():
    """获取当前上下文的停止事件，插件在长轮询中检查 is_set()。"""
    return _STOP_EVENT_CTX.get()


def reset_stop_event(token):
    """恢复停止事件 ContextVar，agent_reply finally 中调用。"""
    _STOP_EVENT_CTX.reset(token)


import core.store as _store
from core.dependency_manager import (
    parse_dependencies, ensure_dependencies, check_dependencies,
)


def _plugins_root() -> Path:
    return _store.ROOT / "plugins"


_plugins_root().mkdir(parents=True, exist_ok=True)

PLUGIN_REGISTRY: dict[str, dict] = {}


# ==============================================================
# YAML 简易解析（manifest.yaml 和 tool.yaml 用）
# 递归下降，足够覆盖 Dify manifest/tool/skill 标准结构
# ==============================================================
def _parse_yaml(text: str) -> dict:
    raw_lines = text.splitlines()
    # 去掉注释和空行，保留缩进
    lines: list[tuple[int, str]] = []
    for ln in raw_lines:
        stripped = ln.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(ln) - len(stripped)
        lines.append((indent, ln.rstrip()))

    def _unquote(v: str) -> Any:
        v = v.strip()
        if not v: return ""
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            return v[1:-1]
        if v.lower() == "true": return True
        if v.lower() == "false": return False
        if v.lower() in ("null", "~"): return None
        try:
            if "." in v: return float(v)
            return int(v)
        except ValueError:
            pass
        if v.startswith("[") and v.endswith("]"):
            inner = v[1:-1].strip()
            if not inner: return []
            return [_unquote(x) for x in inner.split(",")]
        return v

    BLOCK_SCALAR_TAGS = ("|", "|-", "|+", ">", ">-", ">+")

    def _read_block_scalar(i: int, key_indent: int) -> tuple[str, int]:
        """处理 `key: |` 这样的多行字面量块：收集所有缩进更深的行，去掉公共缩进、保留相对缩进。"""
        parts: list[str] = []
        block_indent: int | None = None
        while i < len(lines):
            ci, cl = lines[i]
            if ci <= key_indent:
                break
            if block_indent is None:
                block_indent = ci
            parts.append(cl[block_indent:] if ci >= block_indent else cl.strip())
            i += 1
        return "\n".join(parts), i

    # 递归：从 i 开始，base_indent 是当前 block 的缩进阈值
    def _parse_block(i: int, base_indent: int) -> tuple[Any, int]:
        # 判断是 list block 还是 dict block
        if i >= len(lines):
            return None, i
        first_indent, first_ln = lines[i]
        stripped_first = first_ln.strip()
        # 缩进不匹配 —— 结束当前 block
        if first_indent < base_indent:
            return None, i

        if stripped_first.startswith("- "):
            # list
            result: list[Any] = []
            item_indent = first_indent
            while i < len(lines):
                cur_indent, cur_ln = lines[i]
                if cur_indent < item_indent:
                    break
                if cur_indent > item_indent:
                    # 嵌套结构（如 list item 里还有子 dict）—— 交给递归处理
                    i += 1
                    continue
                cur_stripped = cur_ln.strip()
                if not cur_stripped.startswith("- "):
                    break
                item_text = cur_stripped[2:].strip()
                if ":" not in item_text:
                    # list item 是纯标量
                    result.append(_unquote(item_text))
                    i += 1
                    continue
                # list item 是 dict
                k, _, rest = item_text.partition(":")
                k = k.strip()
                rest = rest.strip()
                item_dict: dict[str, Any] = {}
                if rest:
                    item_dict[k] = _unquote(rest)
                    i += 1
                else:
                    i += 1
                # 收集缩进更大的行（属于这个 list item 的子 key）
                child_indent = item_indent + 2  # "- xxx:" 之后的子行缩进比 item 大
                while i < len(lines):
                    ci, cl = lines[i]
                    if ci <= item_indent:
                        break
                    cstripped = cl.strip()
                    if cstripped.startswith("- "):
                        # 嵌套 list
                        sub_list, i = _parse_block(i, ci)
                        # sub_list 放到 item_dict 里最后一个 key？不对
                        # 需要追踪 list item 里最后一个 k（空值的那个）
                        # 重新处理：用 item_dict 里的占位 key
                        break
                    # 普通 dict key
                    ck, _, crest = cstripped.partition(":")
                    ck = ck.strip(); crest = crest.strip()
                    if crest:
                        i += 1
                        if crest in BLOCK_SCALAR_TAGS:
                            text, i = _read_block_scalar(i, ci)
                            item_dict[ck] = text
                        else:
                            item_dict[ck] = _unquote(crest)
                    else:
                        i += 1
                        sub_val, i = _parse_block(i, ci + 2)
                        item_dict[ck] = sub_val
                result.append(item_dict)
            return result, i

        # dict
        result: dict[str, Any] = {}
        while i < len(lines):
            cur_indent, cur_ln = lines[i]
            if cur_indent < base_indent:
                break
            if cur_indent > base_indent:
                i += 1
                continue
            cur_stripped = cur_ln.strip()
            if cur_stripped.startswith("- "):
                break  # 不该在 dict block 遇到 list item 同一层级
            if ":" not in cur_stripped:
                break
            k, _, rest = cur_stripped.partition(":")
            k = k.strip(); rest = rest.strip()
            if rest:
                i += 1
                if rest in BLOCK_SCALAR_TAGS:
                    val, i = _read_block_scalar(i, cur_indent)
                    result[k] = val
                else:
                    result[k] = _unquote(rest)
            else:
                i += 1
                # 下一行是子 block
                if i < len(lines) and lines[i][0] > base_indent:
                    sub_val, i = _parse_block(i, lines[i][0])
                    result[k] = sub_val
                else:
                    result[k] = {}
        return result, i

    result, _ = _parse_block(0, 0)
    return result if isinstance(result, dict) else {}


# ==============================================================
# manifest.yaml + tool.yaml 解析
# ==============================================================
def _load_yaml_file(fp: Path) -> dict:
    try:
        return _parse_yaml(fp.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[plugins] WARN 解析 {fp} 失败：{e}")
        return {}


def _label_or_default(label: Any) -> str:
    """manifest.yaml 的 label 可能是 {zh_Hans: ..., en_US: ...} 或纯字符串。"""
    if isinstance(label, dict):
        return label.get("zh_Hans") or label.get("en_US") or ""
    return str(label) if label else ""


def _description_or_default(d: Any) -> str:
    if isinstance(d, dict):
        return d.get("zh_Hans") or d.get("en_US") or ""
    return str(d) if d else ""


def _parameter_to_schema(param: dict) -> dict:
    """tool.yaml parameter → OpenAI function-calling 参数 schema。"""
    schema: dict[str, Any] = {
        "type": param.get("type", "string"),
        "description": param.get("description", ""),
    }
    if "enum" in param:
        schema["enum"] = list(param["enum"])
    if "default" in param:
        schema["default"] = param["default"]
    return schema


def _build_function_schema(tool_yaml: dict, manifest: dict) -> dict | None:
    """把 tool.yaml 的 parameters 列表转成 OpenAI function schema。"""
    tool_name = tool_yaml.get("identity", {}).get("name") or manifest.get("name")
    if not tool_name:
        return None
    params_list: list[dict] = tool_yaml.get("parameters", []) or []
    props: dict[str, Any] = {}
    required: list[str] = []
    for p in params_list:
        name = p.get("name")
        if not name: continue
        props[name] = _parameter_to_schema(p)
        if p.get("required"):
            required.append(name)
    return {
        "type": "function",
        "function": {
            "name": tool_name,
            "description": _description_or_default(tool_yaml.get("description", {})) or manifest.get("description", ""),
            "parameters": {
                "type": "object",
                "properties": props,
                "required": required,
            },
        },
    }


# ==============================================================
# 加载 & 注册
# ==============================================================
# tool.py 内容哈希缓存：文件未变时复用旧模块（保留运行态：正在运行的窗口/线程/连接不被重置）
_PLUGIN_SOURCE_HASH: dict[str, str] = {}


def _file_hash(fp: Path) -> str:
    try:
        return hashlib.sha256(fp.read_bytes()).hexdigest()
    except Exception:
        return ""


def _register_one(plugin_dir: Path, blocking: bool = False) -> dict | None:
    """注册单个插件，返回注册表条目（失败返回 None；但 exec_module 失败时仍返回 placeholder 条目）。

    blocking=True 时同步等待 pip install 完成（用户主动点击"重新扫描/安装依赖"时用）。
    """
    manifest_fp = plugin_dir / "manifest.yaml"
    tool_fp = plugin_dir / "tool.yaml"
    tool_py = plugin_dir / "tool.py"

    if not manifest_fp.exists() or not tool_fp.exists() or not tool_py.exists():
        return None

    manifest = _load_yaml_file(manifest_fp)
    tool_yaml = _load_yaml_file(tool_fp)

    name = manifest.get("name") or tool_yaml.get("identity", {}).get("name") or plugin_dir.name
    if not name:
        return None

    # ----------------------------------------------------------
    # 依赖检测与安装
    #   - blocking=True（用户主动点「重新扫描 / 安装依赖」）：同步装 pip + npm + assets
    #   - blocking=False（启动 / 热重载 / 市场安装后）：只做零开销体检（stat 文件），
    #     不 pip show、不联网、不下载 —— 保证后端启动不被拖慢
    # ----------------------------------------------------------
    dep_summary: dict = {}
    raw_deps = manifest.get("dependencies")
    # 若 manifest 没有，也尝试从 tool.yaml 顶层取
    if raw_deps is None:
        raw_deps = tool_yaml.get("dependencies")
    if raw_deps is not None:
        parsed = parse_dependencies(raw_deps)
        try:
            if blocking:
                dep_summary = ensure_dependencies(
                    parsed, plugin_dir, source_label=f"plugin:{name}",
                    blocking=True,
                    # 这里**不装 assets**：走阻塞式 HTTP 请求去下 115MB 资产会让前端超时，
                    # 资产统一由 /commands/dependencies/install 的后台任务安装。
                    install_assets=False,
                )
            else:
                dep_summary = check_dependencies(parsed, plugin_dir)
        except Exception as e:
            print(f"[plugins] WARN 插件 {name} 依赖检测异常: {e}")

    # ----------------------------------------------------------
    # tool.py 加载 —— 即使缺失依赖导致 import 失败，也返回 placeholder 条目
    # 让前端能力管理面板能看到缺失依赖的插件
    # ----------------------------------------------------------
    status = "ok"
    load_error: str | None = None
    run_fn = None

    h = _file_hash(tool_py)
    prev = PLUGIN_REGISTRY.get(name)
    if (prev is not None and prev.get("_source_tool_py") == str(tool_py)
            and _PLUGIN_SOURCE_HASH.get(str(tool_py)) == h
            and prev.get("status") == "ok"):
        # 上次加载成功且文件未变 → 复用旧 run
        run_fn = prev["run"]
    else:
        # 动态导入 tool.py（新模块对象替换 sys.modules 里的旧模块）
        spec = importlib.util.spec_from_file_location(f"_plugin_{plugin_dir.name}", tool_py)
        if spec is None or spec.loader is None:
            load_error = "无法创建模块 spec"
        else:
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod
            try:
                spec.loader.exec_module(mod)  # type: ignore[union-attr]
            except Exception as e:
                load_error = f"{type(e).__name__}: {e}"
                print(f"[plugins] WARN 执行 {tool_py} 失败：{load_error}")
                # 清理失败的模块
                sys.modules.pop(spec.name, None)
                mod = None

            if mod is not None and not hasattr(mod, "run"):
                load_error = f"{tool_py} 没有 run() 函数"
                print(f"[plugins] WARN {load_error}")
                mod = None

            if mod is not None:
                run_fn = mod.run
                _PLUGIN_SOURCE_HASH[str(tool_py)] = h

    if run_fn is None:
        # 构造 stub run 函数
        _err_msg = load_error or "插件无法加载（未知原因）"
        def _stub_run(**kwargs: Any) -> dict[str, Any]:
            missing = dep_summary.get("pip_still_missing", []) or dep_summary.get("pip_install_failed", [])
            parts = [f"插件 {name} 无法加载：{_err_msg}"]
            if missing:
                parts.append(f"缺失依赖: {', '.join(missing)}")
            if dep_summary.get("npm_missing"):
                parts.append("npm 依赖未满足（npm 不可用或 install 失败）")
            if dep_summary.get("external"):
                ext_names = [d.get("name", "") for d in dep_summary["external"] if d.get("name")]
                if ext_names:
                    parts.append(f"需要外部应用: {', '.join(ext_names)}")
            miss_assets = dep_summary.get("assets_missing_required") or []
            if miss_assets:
                parts.append(f"缺少文件型依赖: {', '.join(miss_assets)}（能力管理 → 依赖安装 可一键安装）")
            return {"error": " | ".join(parts)}
        run_fn = _stub_run
        status = "dependency_error" if dep_summary.get("pip_still_missing") or dep_summary.get("pip_install_failed") or dep_summary.get("npm_missing") else "load_error"

    # 代码能加载、但 manifest 声明的"必需"文件型依赖还没就位 —— 也要如实标出来，
    # 否则用户看到"已安装"却用不了（桌宠缺 Electron 运行时就是这种）
    if status == "ok" and dep_summary.get("assets_missing_required"):
        status = "dependency_error"
        _miss = ", ".join(dep_summary["assets_missing_required"])
        load_error = load_error or f"缺少文件型依赖: {_miss}（能力管理 → 依赖安装 可一键安装）"
        print(f"[plugins] WARN 插件 {name} 缺少文件型依赖: {_miss}")

    # 从 tool.yaml 拿参数列表（兼容旧 PLUGIN_PARAMS 字段）
    params_list: list[dict] = tool_yaml.get("parameters", []) or []
    param_names: list[str] = [p.get("name") for p in params_list if p.get("name")]
    if not param_names:
        mod = sys.modules.get(f"_plugin_{plugin_dir.name}")
        if mod is not None and hasattr(mod, "PLUGIN_PARAMS"):
            param_names = list(getattr(mod, "PLUGIN_PARAMS", []))
        elif prev is not None:
            param_names = list(prev.get("params", []))

    # function calling schema
    fn_schema = _build_function_schema(tool_yaml, manifest)

    return {
        "name": name,
        "label": _label_or_default(manifest.get("label")) or manifest.get("name", plugin_dir.name),
        "description": _description_or_default(manifest.get("description")),
        "version": manifest.get("version", "0.0.1"),
        "author": manifest.get("author", ""),
        "icon": manifest.get("icon", ""),
        "tags": manifest.get("tags", []),
        "params": param_names,              # 兼容旧 API
        "parameters": params_list,           # 完整参数定义（带 required/enum/default）
        "function_schema": fn_schema,        # OpenAI function-calling 直接用
        "run": run_fn,
        "_source_dir": str(plugin_dir),
        "_source_tool_py": str(tool_py),
        "dependencies": dep_summary,  # 依赖安装结果（公开视图保留此字段）
        "status": status,              # "ok" / "dependency_error" / "load_error"
        "load_error": load_error,      # exec_module 失败时的错误信息
    }


def _public_view(registry: dict[str, dict] | None = None) -> dict[str, dict]:
    """去掉 run / 内部字段，返回可序列化的公开视图。"""
    registry = PLUGIN_REGISTRY if registry is None else registry
    return {k: {kk: vv for kk, vv in v.items()
                if not kk.startswith("_") and kk not in ("run", "name")}
            for k, v in registry.items()}


def plugin_dependencies_snapshot() -> dict[str, dict]:
    """返回所有插件的依赖汇总快照（前端依赖管理面板用）。

    每个条目：
      {type, label, status, load_error, ready,
       pip: [...所有 pip 规格], pip_still_missing: [...最终缺失的],
       npm_installed: bool|None, npm_missing: bool, external: [{name, url, description}],
       assets: [{id, kind, optional, status, size, sha256, target, marker, reason, warn}],
       assets_missing: [...], assets_missing_required: [...]}

    ready = 代码加载成功 且 所有"必需"文件型依赖都已就位 —— 前端据此区分
    「已安装」与「可直接使用」。
    """
    out: dict[str, dict] = {}
    for name, p in PLUGIN_REGISTRY.items():
        deps = p.get("dependencies") or {}
        miss_req = deps.get("assets_missing_required") or []
        out[name] = {
            "type": "plugin",
            "label": p.get("label", name),
            "status": p.get("status", "ok"),
            "load_error": p.get("load_error"),
            "ready": p.get("status", "ok") == "ok" and not miss_req,
            "pip": deps.get("pip_checked", []),
            "pip_installed": deps.get("pip_installed", []),
            "pip_still_missing": deps.get("pip_still_missing", []),
            "npm_installed": deps.get("npm_installed"),
            "npm_missing": deps.get("npm_missing", False),
            "external": deps.get("external", []),
            "assets": deps.get("assets", []),
            "assets_missing": deps.get("assets_missing", []),
            "assets_missing_required": miss_req,
            "assets_installed": deps.get("assets_installed", []),
            "assets_failed": deps.get("assets_failed", []),
        }
    return out


def load_plugins(blocking: bool = False) -> dict[str, dict]:
    """扫描 AppData/plugins/*/，重建 PLUGIN_REGISTRY（热重载，无需重启）。

    - 已删除的插件目录会从注册表移除
    - tool.py 内容未变的插件复用旧模块（保留运行态，不重复执行）
    - tool.py 变化的插件重新执行模块，新代码立即生效
    - blocking=True 时同步等待缺失的 pip 依赖安装完成（用户主动点击"重新扫描/安装依赖"时用）
    """
    new_registry: dict[str, dict] = {}
    if _plugins_root().exists():
        for sub in sorted(_plugins_root().iterdir()):
            if not sub.is_dir() or sub.name.startswith(("_", ".")):
                continue
            entry = _register_one(sub, blocking=blocking)
            if entry:
                new_registry[entry["name"]] = entry
    # 原地更新：保持 PLUGIN_REGISTRY 对象引用不变，避免其他模块通过
    # `from plugins import PLUGIN_REGISTRY` 值导入的引用在热重载后变成陈旧对象
    # （否则注入 LLM 的 schema 与实际 run_plugin 执行入口错位，导致调用插件崩溃）。
    PLUGIN_REGISTRY.clear()
    PLUGIN_REGISTRY.update(new_registry)
    return _public_view(new_registry)


def list_plugins() -> dict:
    """只返回元数据（不含 run/内部字段/function_schema），给 /api/commands/plugins 用。"""
    return {k: {kk: vv for kk, vv in v.items()
                if not kk.startswith("_") and kk not in ("run", "function_schema", "name")}
            for k, v in PLUGIN_REGISTRY.items()}


def _resolve_workspace(kwargs: dict, param_names: list[str]) -> None:
    """插件声明了 workspace 参数、模型又没给时，补上会话工作区。

    插件跑在后端进程里，`os.getcwd()` 是 backend 目录而不是用户看到的工作区；
    如果让它按进程 cwd 兜底，同一工程的 create 和 read 会落到两个不同的
    `.anyaudio/projects/` 下，表现为 "cannot read project xxx: no such project"。
    这里与 core.commands 的路径约定保持一致：WORKDIR_CTX > settings.default_workdir。
    """
    if "workspace" not in param_names or kwargs.get("workspace"):
        return
    try:
        from core.commands import WORKDIR_CTX, get_default_workdir

        candidate = WORKDIR_CTX.get() or get_default_workdir()
        if candidate and os.path.isdir(candidate):
            kwargs["workspace"] = candidate
    except Exception:
        # 工作区解析失败不能拖垮工具调用：保持插件原有默认行为
        pass


def run_plugin(tool_name: str = "", **kwargs: Any) -> Any:
    """执行插件。首个位置参数取名 tool_name 而不是 name。

    插件参数里常有 name（例如 anyaudio_project 的工程名）。如果形参也叫 name，
    调用 `run_plugin(name, **{"name": "..."})` 会报
    "run_plugin() got multiple values for argument 'name'"，插件永远调不动。
    """
    name = tool_name or ""
    p = PLUGIN_REGISTRY.get(name) or PLUGIN_REGISTRY.get(name.replace("_", "-"))
    if not p:
        return {"error": f"unknown plugin: {name}"}
    _resolve_workspace(kwargs, list(p.get("params") or []))
    try:
        return p["run"](**kwargs)
    except TypeError as e:
        # 参数不对友好提示
        return {"error": f"参数不匹配：{e}（需要的参数：{p.get('params', [])}）"}
    except SystemExit as e:
        # 插件内部调用 sys.exit()：绝不能让它把整个后端进程带走（SystemExit 是 BaseException，
        # 普通 except Exception 拦不住；在 worker 线程里冒出会直接终止事件循环）
        print(f"[plugins] WARN 插件 {name} 调用了 sys.exit({e.code})，已拦截", flush=True)
        return {"error": f"插件 {name} 内部调用了 sys.exit()，已拦截防止进程退出"}
    except KeyboardInterrupt:
        print(f"[plugins] WARN 插件 {name} 收到 KeyboardInterrupt，已拦截", flush=True)
        return {"error": f"插件 {name} 被中断"}
    except Exception as e:
        return {"error": str(e)}


def build_plugin_tool(name: str) -> dict | None:
    """commands.py 调用：把插件转换成 OpenAI function calling 的 tool 条目。"""
    p = PLUGIN_REGISTRY.get(name) or PLUGIN_REGISTRY.get(name.replace("_", "-"))
    if not p:
        return None
    if p.get("function_schema"):
        return p["function_schema"]
    # 兜底：用 description + params 粗略生成
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": p.get("description", p.get("label", "")),
            "parameters": {
                "type": "object",
                "properties": {pn: {"type": "string", "description": f"参数 {pn}"} for pn in p.get("params", [])},
                "required": p.get("params", []),
            },
        },
    }


# 启动时加载一次
load_plugins()
