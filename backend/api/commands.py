from fastapi import APIRouter
from pydantic import BaseModel
from typing import Any
from core.commands import run_command, COMMAND_META, COMMAND_GROUPS
from plugins import list_plugins as list_plugins_meta, run_plugin, load_plugins, plugin_dependencies_snapshot
from skills import list_skills as list_skills_meta, get_skill_prompt, load_skills, skill_dependencies_snapshot

router = APIRouter()


class CmdIn(BaseModel):
    name: str
    params: dict[str, Any] = {}


@router.get("")
def list_capabilities():
    """一次性返回所有能力类型"""
    return {
        "commands": COMMAND_META,
        "command_groups": [g[0] for g in COMMAND_GROUPS],
        "skills": list_skills_meta(),
        "plugins": list_plugins_meta(),
    }


@router.get("/commands")
def list_commands():
    return COMMAND_META


@router.get("/skills")
def list_skills():
    return list_skills_meta()


@router.get("/skills/{name}/prompt")
def skill_prompt(name: str):
    return {"prompt": get_skill_prompt(name)}


@router.get("/plugins")
def list_plugins():
    return list_plugins_meta()


@router.post("/reload")
def reload_capabilities():
    """重新扫描插件和技能目录，热加载（无需重启后端）。

    用户主动点击"重新扫描/安装依赖"时，以同步阻塞模式安装缺失的 pip 依赖，
    确保返回时依赖已安装完成，前端能立即看到安装结果（而非后台异步导致快照仍显示缺失）。
    """
    plugins_reg = load_plugins(blocking=True)
    skills_reg = load_skills(blocking=True)
    return {
        "ok": True,
        "plugins_count": len(plugins_reg),
        "skills_count": len(skills_reg),
        "plugins": list(plugins_reg.keys()),
        "skills": list(skills_reg.keys()),
    }


@router.post("/delete")
def delete_capabilities(payload: dict):
    """卸载技能 / 插件：删除本地安装目录并热重载注册表。

    命令是内置能力，不支持删除（前端只在技能/插件上提供删除入口）。
    payload: {"type": "skills" | "plugins", "keys": ["..."]}
    返回: {"ok": bool, "deleted": [...], "failed": [{"key", "error"}]}
    """
    import shutil
    import sys
    from pathlib import Path

    from skills import SKILL_REGISTRY, load_skills, _skills_root
    from plugins import PLUGIN_REGISTRY, load_plugins, _plugins_root

    type_ = (payload or {}).get("type")
    keys = (payload or {}).get("keys") or []
    if type_ not in ("skills", "plugins"):
        return {"ok": False, "error": "仅支持删除 skills / plugins", "deleted": [], "failed": []}
    if not isinstance(keys, list) or not keys:
        return {"ok": False, "error": "keys 不能为空", "deleted": [], "failed": []}

    registry = SKILL_REGISTRY if type_ == "skills" else PLUGIN_REGISTRY
    root = (_skills_root() if type_ == "skills" else _plugins_root()).resolve()

    deleted: list[str] = []
    failed: list[dict] = []
    for key in keys:
        key = str(key)
        try:
            entry = registry.get(key) or {}
            src = entry.get("_source_dir")
            target = Path(src) if src else (root / key)
            target = target.resolve()
            if not target.exists() or not target.is_dir():
                failed.append({"key": key, "error": "目录不存在（可能已被删除）"})
                continue
            # 安全护栏：只允许删除该类型根目录下的直属子目录
            if target == root or root not in target.parents:
                failed.append({"key": key, "error": "路径非法，拒绝删除"})
                continue
            shutil.rmtree(target)
            if type_ == "plugins":
                # 清掉已加载的插件模块，避免残留旧代码
                sys.modules.pop(f"_plugin_{target.name}", None)
            deleted.append(key)
        except Exception as e:
            failed.append({"key": key, "error": f"{type(e).__name__}: {e}"})

    if deleted:
        if type_ == "skills":
            load_skills()
        else:
            load_plugins()
    return {"ok": not failed, "deleted": deleted, "failed": failed}


@router.post("/run")
def run(c: CmdIn):
    """先尝试命令，再尝试插件"""
    from core.agent_runtime import _sanitize_tool_arguments
    params = _sanitize_tool_arguments(c.name, c.params or {})
    if c.name in COMMAND_META:
        return run_command(c.name, **params)
    from core.param_presets import get_fixed_values
    fixed = get_fixed_values("plugin", c.name)
    if fixed:
        params = {**params, **fixed}
    return run_plugin(c.name, **params)


@router.get("/dependencies")
def get_dependencies():
    """返回所有插件 + 技能的依赖汇总快照（前端能力管理-依赖安装面板用）。

    返回结构：
      {
        plugins: { name: {type, label, status, load_error,
                          pip, pip_installed, pip_still_missing,
                          npm_installed, npm_missing, external} },
        skills:  { name: {...} },
        summary: { total, with_external, with_pip, with_npm, with_errors }
      }

    status 取值："ok" / "dependency_error" / "load_error"，
    异常项（status != "ok"）不会被跳过，仍会出现在快照中供前端提示。
    每个 external 条目: {name, url, description}  （供前端展示可点击的下载链接）
    """
    plugins_deps = plugin_dependencies_snapshot()
    skills_deps = skill_dependencies_snapshot()

    all_items = list(plugins_deps.values()) + list(skills_deps.values())
    summary = {
        "total": len(all_items),
        "with_external": sum(1 for d in all_items if d.get("external")),
        "with_pip": sum(1 for d in all_items if d.get("pip")),
        "with_npm": sum(1 for d in all_items if d.get("npm_installed") is not None),
        "with_assets": sum(1 for d in all_items if d.get("assets")),
        "with_assets_missing": sum(1 for d in all_items if d.get("assets_missing_required")),
        "with_errors": sum(1 for d in all_items if d.get("status") not in (None, "ok")),
        "not_ready": sum(1 for d in all_items if d.get("ready") is False),
    }

    return {
        "plugins": plugins_deps,
        "skills": skills_deps,
        "summary": summary,
    }


# ==============================================================
# 依赖安装任务（带进度）
# ==============================================================

class DepInstallIn(BaseModel):
    names: list[str] | None = None          # 空 = 全部
    types: list[str] | None = None          # pip / npm / assets，空 = 全部
    kind: str = "plugin"                    # plugin / skill


@router.post("/dependencies/install")
def install_dependencies(payload: DepInstallIn):
    """启动一个后台依赖安装任务，立即返回 job_id（前端据此显示进度条）。

    与 /reload 的区别：/reload 是同步阻塞（装完才返回），这个不阻塞，
    适合市场安装后的"自动准备依赖"和面板里的"安装缺失依赖"。
    """
    import core.install_jobs as install_jobs

    job = install_jobs.start_install_job(
        names=payload.names, types=payload.types or None, kind=payload.kind,
    )
    return {"ok": True, "job_id": job["id"], "job": job}


@router.get("/dependencies/job/{job_id}")
def get_dependency_job(job_id: str):
    import core.install_jobs as install_jobs

    job = install_jobs.get_job(job_id)
    if not job:
        return {"ok": False, "error": "任务不存在或已过期"}
    return {"ok": True, "job": job}


@router.get("/dependencies/jobs")
def list_dependency_jobs():
    import core.install_jobs as install_jobs

    return {"ok": True, "jobs": install_jobs.list_jobs()}


@router.get("/dependencies/job/{job_id}/stream")
def stream_dependency_job(job_id: str):
    """SSE 进度流（前端可优先用，失败再轮询）。"""
    import json as _json
    import time as _time

    from fastapi.responses import StreamingResponse

    import core.install_jobs as install_jobs

    def gen():
        last = ""
        deadline = _time.time() + 1800
        while _time.time() < deadline:
            job = install_jobs.get_job(job_id)
            if not job:
                yield "event: error\ndata: {\"error\":\"job not found\"}\n\n"
                return
            payload = _json.dumps(job, ensure_ascii=False)
            if payload != last:
                yield f"data: {payload}\n\n"
                last = payload
            if job.get("done"):
                yield "event: done\ndata: {}\n\n"
                return
            _time.sleep(0.8)

    return StreamingResponse(gen(), media_type="text/event-stream; charset=utf-8")
