"""依赖安装任务（可查询进度）

为什么需要它：
  原先的"重新扫描 / 安装依赖"是**同步**调用（`load_plugins(blocking=True)`），
  pip 装几分钟、资产下几百 MB 时前端会一直卡着，市场安装后也没法跟进度。
  这里把安装过程放到后台线程，用 job_id 暴露进度，前端轮询或走 SSE。

设计：
  - 单例内存字典 + 锁，进程内有效（重启即丢，天然不会残留脏状态）
  - 每个 job 只跑一条后台线程，串行安装，避免多个 pip/下载互相踩
  - 进度回调只写字典（不打印大日志），保留最近 80 行供排错
"""
from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_MAX_KEEP = 40          # 最多保留历史 job 数量


def _now() -> float:
    return time.time()


def _trim() -> None:
    if len(_JOBS) <= _MAX_KEEP:
        return
    for jid in sorted(_JOBS, key=lambda k: _JOBS[k].get("started_at", 0))[: len(_JOBS) - _MAX_KEEP]:
        if _JOBS[jid].get("done"):
            _JOBS.pop(jid, None)


def get_job(job_id: str) -> dict[str, Any] | None:
    with _LOCK:
        job = _JOBS.get(job_id)
        return dict(job) if job else None


def list_jobs() -> list[dict[str, Any]]:
    with _LOCK:
        return [dict(j) for j in _JOBS.values() if not j.get("done")]


def _update(job: dict, **kw: Any) -> None:
    with _LOCK:
        job.update(kw)
        job["updated_at"] = _now()


def _log(job: dict, line: str) -> None:
    with _LOCK:
        logs = job.setdefault("logs", [])
        logs.append(line)
        del logs[:-80]
        job["updated_at"] = _now()


def start_install_job(names: list[str] | None = None, types: list[str] | None = None,
                      kind: str = "plugin") -> dict[str, Any]:
    """启动一个安装任务。names 为空 = 全部已注册的该类能力。"""
    job: dict[str, Any] = {
        "id": uuid.uuid4().hex[:12],
        "kind": kind,
        "targets": [],
        "types": types or ["pip", "npm", "assets"],
        "stage": "queued",
        "pct": 0,
        "current": "",
        "bytes_done": 0,
        "bytes_total": 0,
        "logs": [],
        "done": False,
        "error": None,
        "results": [],
        "started_at": _now(),
        "updated_at": _now(),
    }
    with _LOCK:
        _JOBS[job["id"]] = job
        _trim()
    threading.Thread(target=_run, args=(job, names), daemon=True,
                     name=f"dep-install-{job['id']}").start()
    return dict(job)


def _resolve_targets(job: dict, names: list[str] | None) -> list[tuple[str, Path]]:
    if job["kind"] == "plugin":
        from plugins import PLUGIN_REGISTRY, _plugins_root
        root = _plugins_root()
        if names:
            out = []
            for n in names:
                entry = PLUGIN_REGISTRY.get(n)
                d = Path(entry["_source_dir"]) if entry else (root / n)
                out.append((n, d))
            return out
        reg = list(PLUGIN_REGISTRY.items())
        return [(n, Path(e["_source_dir"])) for n, e in reg]
    from skills import SKILL_REGISTRY, _skills_root
    root = _skills_root()
    if names:
        out = []
        for n in names:
            entry = SKILL_REGISTRY.get(n)
            d = Path(entry["_source_dir"]) if entry and entry.get("_source_dir") else (root / n)
            out.append((n, d))
        return out
    return [(n, Path(e["_source_dir"])) for n, e in SKILL_REGISTRY.items() if e.get("_source_dir")]


def _run(job: dict, names: list[str] | None) -> None:
    try:
        from core.dependency_manager import parse_dependencies, ensure_dependencies
        import plugins as plugins_mod

        _update(job, stage="scan")
        targets = _resolve_targets(job, names)
        _update(job, targets=[n for n, _ in targets])
        if not targets:
            _update(job, stage="done", done=True, pct=100, error="没有可安装的目标")
            return

        total = len(targets)
        for idx, (name, pdir) in enumerate(targets):
            base_pct = int(idx * 100 / total)
            _update(job, stage="install", current=name,
                    pct=base_pct, bytes_done=0, bytes_total=0)

            manifest_fp = pdir / ("manifest.yaml" if job["kind"] == "plugin" else "manifest.yaml")
            raw = None
            try:
                if manifest_fp.exists():
                    raw = plugins_mod._load_yaml_file(manifest_fp).get("dependencies")
                elif job["kind"] == "plugin":
                    tool_fp = pdir / "tool.yaml"
                    if tool_fp.exists():
                        raw = plugins_mod._load_yaml_file(tool_fp).get("dependencies")
            except Exception as e:      # noqa: BLE001
                _log(job, f"[{name}] manifest 解析失败: {e}")

            if raw is None:
                _log(job, f"[{name}] 未声明依赖，跳过")
                _update(job, pct=int((idx + 1) * 100 / total))
                continue

            parsed = parse_dependencies(raw)
            # 只装请求的类型
            if "pip" not in job["types"]:
                parsed["pip"] = []
            if "npm" not in job["types"]:
                parsed["npm"] = False

            def _cb(ev: dict, _name: str = name, _base: int = base_pct, _span: int = 100 // total) -> None:
                pct = (ev.get("pct") or 0)
                overall = _base + int(_span * (pct / 100.0))
                _update(job, stage=ev.get("stage") or job["stage"], pct=min(99, overall),
                        current=f"{_name}/{ev.get('id', '')}",
                        bytes_done=int(ev.get("bytes_done") or 0),
                        bytes_total=int(ev.get("bytes_total") or 0))
                msg = ev.get("message")
                if msg:
                    _log(job, f"[{_name}/{ev.get('id','')}] {msg}")

            summary = ensure_dependencies(
                parsed, pdir, source_label=f"{job['kind']}:{name}",
                blocking=True,
                install_assets=("assets" in job["types"]),
                progress_cb=_cb,
            )
            with _LOCK:
                job["results"].append({"name": name, "summary": {
                    k: v for k, v in summary.items() if k != "assets"
                }, "assets": summary.get("assets", [])})
            _update(job, pct=int((idx + 1) * 100 / total))

        # 安装完刷新注册表（状态/ready 才能立即反映）
        _update(job, stage="reload")
        try:
            if job["kind"] == "plugin":
                plugins_mod.load_plugins(blocking=False)
            else:
                from skills import load_skills
                load_skills(blocking=False)
        except Exception as e:      # noqa: BLE001
            _log(job, f"热重载失败（重启后生效）: {e}")

        _update(job, stage="done", done=True, pct=100, current="")
    except Exception as e:          # noqa: BLE001 任务不能把后端带崩
        import traceback
        _update(job, stage="failed", done=True, error=f"{type(e).__name__}: {e}")
        _log(job, traceback.format_exc()[-800:])
