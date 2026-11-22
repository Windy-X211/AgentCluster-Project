"""文件型依赖安装器（assets）—— 为"重依赖"补上自动安装能力。

背景：
  原来的依赖管理器只认 pip / npm / external（仅提示）。像桌宠这类插件真正缺的是
  **二进制运行时**（Electron 282MB）、**私有 venv**（TTS 环境）、**大模型权重**，
  这些既不能用 pip 表达，也放不进市场 git 仓库（单文件 >100MiB 会被 GitHub 拒收）。
  本模块把它们抽象成 manifest 里的 `dependencies.assets`，由宿主统一下载、校验、
  解压、落地，从而做到"市场装完即可用"。

设计原则（都为了不把宿主玩坏）：
  - 只用标准库（zipfile / tarfile / urllib），不新增 pip 依赖；
  - 安装失败**不抛异常给调用方**，只把状态写进结果，插件加载照旧；
  - 幂等：以 manifest 里的 `marker` 文件为唯一"已安装"判据，装过就跳过；
  - 全局缓存：按 sha256 缓存，同一份运行时被多个插件/版本复用只下载一次；
  - 原子落地：解压到临时目录 → 校验 marker → rename 换上去，失败回滚；
  - 安全：拒绝 zip-slip（`..`/绝对路径/符号链接），只允许 http(s) 与 file:// 来源。

manifest 示例：
  dependencies:
    assets:
      - id: "electron_runtime"
        kind: "zip"
        url: "https://github.com/.../releases/download/assets-v1/electron_runtime-win32-x64.zip"
        sha256: "…"
        size: 104857600
        target: "electron_runtime"
        marker: "electron_runtime/Hime Display.exe"
        optional: false            # 必填：缺了是否可降级
        mirrors: ["https://ghproxy…/…"]
        strip_root: true
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Iterable

ProgressFn = Callable[[dict], None] | None

# 支持的 kind。7z 需要额外依赖（py7zr），故意不支持，统一用 zip。
_KINDS = {"zip", "tar.gz", "tgz", "file", "script", "model"}
_DIR_KINDS = {"zip", "tar.gz", "tgz", "model"}
_REMOTE_SCHEMES = ("http://", "https://", "file://")

_CHUNK = 1 << 20              # 1MiB
_DOWNLOAD_TIMEOUT = 30        # 秒（单次读超时）
_DOWNLOAD_RETRIES = 3
_UA = "AgentCluster/AssetInstaller"

# 同一份资产的并发保护：市场安装会自动起一个后台任务，用户点"安装缺失依赖"
# 又可能起第二个，两条线程往同一个 .part 写会把文件搞坏。
_LOCK = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}


# ==============================================================
# 缓存目录
# ==============================================================

def cache_root() -> Path:
    """全局资产缓存目录（用户数据根下的 cache/assets）。"""
    try:
        import core.store as store
        root = Path(store.ROOT)
    except Exception:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        root = Path(base) / "AgentCluster"
    p = root / "cache" / "assets"
    p.mkdir(parents=True, exist_ok=True)
    return p


# ==============================================================
# 声明解析与校验
# ==============================================================

def parse_assets(raw: Any) -> list[dict]:
    """把 manifest 的 dependencies.assets 规范化成条目列表。

    宽容解析（不在这里报错，避免一个笔误整份 manifest 失效），
    但会在返回的条目里带上 `_warn` 列表，供快照/前端展示。
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        # 允许 {electron_runtime: {...}} 这种以 id 为键的写法
        items: list[Any] = []
        for k, v in raw.items():
            if isinstance(v, dict):
                v = dict(v)
                v.setdefault("id", str(k))
                items.append(v)
            else:
                items.append({"id": str(k), "url": str(v)})
    elif isinstance(raw, list):
        items = raw
    else:
        return []

    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        entry = dict(it)
        entry["id"] = str(entry.get("id") or entry.get("name") or "").strip()
        entry["kind"] = str(entry.get("kind") or "").strip().lower()
        entry["url"] = str(entry.get("url") or "").strip()
        entry["repo"] = str(entry.get("repo") or entry.get("model") or "").strip()
        entry["entry"] = str(entry.get("entry") or entry.get("script") or "").strip()
        entry["target"] = str(entry.get("target") or entry.get("path") or "").strip()
        entry["marker"] = str(entry.get("marker") or "").strip()
        entry["sha256"] = str(entry.get("sha256") or "").strip().lower()
        entry["target"] = entry["target"] or entry["id"]
        args = entry.get("args") or []
        if isinstance(args, str):
            args = [args]
        entry["args"] = [str(a) for a in args]
        mirrors = entry.get("mirrors") or []
        if isinstance(mirrors, str):
            mirrors = [mirrors]
        entry["mirrors"] = [str(m).strip() for m in mirrors if str(m).strip()]
        entry["strip_root"] = bool(entry.get("strip_root", False))
        entry["optional"] = bool(entry.get("optional", False))
        try:
            entry["size"] = int(entry.get("size") or entry.get("est_size") or 0)
        except (TypeError, ValueError):
            entry["size"] = 0
        # script/model 没有真实 download size，用 est_size 兜住前端"要下多大"的预期
        if not entry["size"]:
            try:
                entry["size"] = int(entry.get("est_size") or 0)
            except (TypeError, ValueError):
                entry["size"] = 0

        warns: list[str] = []
        if not entry["id"]:
            entry["id"] = "asset"
            warns.append("缺少 id")
        if entry["kind"] not in _KINDS:
            warns.append(f"kind 不支持：{entry['kind'] or '(空)'}")
        if entry["kind"] in ("zip", "tar.gz", "tgz", "file") and not entry["url"]:
            warns.append("缺少 url")
        if entry["kind"] == "script" and not entry["entry"]:
            warns.append("缺少 entry（自举脚本路径）")
        if entry["kind"] == "model" and not entry["repo"]:
            warns.append("缺少 repo（HF/ModelScope 仓库 id）")
        if not entry["marker"]:
            warns.append("缺少 marker：无法幂等判断是否已安装（文档要求必填）")
        if entry["kind"] in ("zip", "tar.gz", "tgz", "file") and not entry["sha256"]:
            warns.append("缺少 sha256：将无法校验与跨版本复用缓存")
        if "optional" not in it:
            warns.append("未显式声明 optional（按 false 处理）")
        if warns:
            entry["_warn"] = warns
        out.append(entry)
    return out


def _digest_file(fp: Path) -> str:
    h = hashlib.sha256()
    with fp.open("rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _marker_path(entry: dict, plugin_dir: Path) -> Path | None:
    marker = entry.get("marker") or ""
    if not marker:
        return None
    p = (plugin_dir / marker).resolve()
    try:
        p.relative_to(plugin_dir.resolve())
    except ValueError:
        return None          # 越界 → 视为无效 marker（防路径穿越）
    return p


# ==============================================================
# 检测（只做 stat，绝不联网、绝不 subprocess）
# ==============================================================

def check_asset(entry: dict, plugin_dir: Path) -> dict:
    """判定单个资产是否已就位。返回 {id, status, ...}，status ∈ ok/script-ready/missing。"""
    marker = _marker_path(entry, plugin_dir)
    target = (plugin_dir / entry["target"]).resolve()

    info: dict[str, Any] = {
        "id": entry["id"],
        "kind": entry["kind"],
        "optional": entry["optional"],
        "target": entry["target"],
        "marker": entry["marker"],
        "size": entry["size"],
        "sha256": entry["sha256"],
        "warn": entry.get("_warn") or [],
        "status": "missing",
        "reason": "",
    }

    if marker is None:
        # 没 marker 时退化为"目标路径存在就算好"，但仍提示不规范
        if target.exists():
            info["status"] = "ok"
            info["reason"] = "无 marker，按目标路径存在判定"
        else:
            info["reason"] = "无 marker 且目标路径不存在"
        return info

    if marker.exists():
        info["status"] = "ok"
        return info

    info["reason"] = f"缺少 marker: {entry['marker']}"
    return info


def check_assets(entries: Iterable[dict], plugin_dir: Path) -> list[dict]:
    return [check_asset(e, plugin_dir) for e in entries]


# ==============================================================
# 下载
# ==============================================================

def _http_get(url: str, dest: Path, expect_size: int, on_chunk: Callable[[int], None] | None = None,
              stop_flag: threading.Event | None = None) -> int:
    """带断点续传的下载。返回已写入的总字节数（含续传前已有部分）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    have = part.stat().st_size if part.exists() else 0

    if url.startswith("file://"):
        # Windows 上 Path.as_uri() 形如 file:///C:/x/y.zip，直接切 7 位会得到 "/C:/..." → 非法
        raw = urllib.parse.unquote(urllib.parse.urlparse(url).path)
        if raw.startswith("/") and len(raw) > 2 and raw[2] == ":":
            raw = raw[1:]
        src = Path(raw)
        if not src.is_file():
            raise FileNotFoundError(f"本地文件不存在: {src}")
        total = src.stat().st_size
        written = 0
        with src.open("rb") as rf, part.open("wb") as wf:
            while True:
                if stop_flag is not None and stop_flag.is_set():
                    raise RuntimeError("已取消")
                chunk = rf.read(_CHUNK)
                if not chunk:
                    break
                wf.write(chunk)
                written += len(chunk)
                if on_chunk:
                    on_chunk(written)
        part.replace(dest)
        return written

    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    if have:
        req.add_header("Range", f"bytes={have}-")
    try:
        with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT) as resp:
            code = getattr(resp, "status", 200)
            if code == 200 and have:
                have = 0            # 服务端不支持续传 → 从头来
                part.unlink(missing_ok=True)
            elif code not in (200, 206):
                raise urllib.error.HTTPError(url, code, "unexpected status", resp.headers, None)
            with part.open("ab") as wf:
                written = have
                while True:
                    if stop_flag is not None and stop_flag.is_set():
                        raise RuntimeError("已取消")
                    chunk = resp.read(_CHUNK)
                    if not chunk:
                        break
                    wf.write(chunk)
                    written += len(chunk)
                    if on_chunk:
                        on_chunk(written)
            part.replace(dest)
            return written
    except urllib.error.HTTPError as e:
        if e.code == 416:           # 已经下完（Range 越界）
            part.replace(dest)
            return part.stat().st_size if part.exists() else have
        raise


def _download(entry: dict, progress: ProgressFn) -> Path:
    """下载（含镜像回退、大小/sha256 校验、缓存复用）。返回本地缓存文件路径。"""
    key = entry["sha256"] if entry["sha256"] else "u_" + hashlib.sha256(
        (entry["url"] + entry["id"]).encode("utf-8")).hexdigest()[:16]
    cache_dir = cache_root() / key
    cache_dir.mkdir(parents=True, exist_ok=True)
    filename = urllib.parse.unquote(Path(urllib.parse.urlparse(entry["url"]).path).name) or f"{entry['id']}.bin"
    dest = cache_dir / filename

    # 缓存命中（有 sha256 时必须复核，防缓存被污染）
    if dest.exists() and dest.stat().st_size > 0:
        if not entry["sha256"] or _digest_file(dest) == entry["sha256"]:
            if progress:
                progress({"stage": "download", "id": entry["id"], "pct": 100,
                          "bytes_done": dest.stat().st_size,
                          "bytes_total": entry["size"] or dest.stat().st_size,
                          "message": "缓存命中"})
            return dest

    urls = [entry["url"]] + [m for m in entry.get("mirrors", []) if m not in entry["url"]]
    last_err: Exception | None = None
    for u in urls:
        for attempt in range(_DOWNLOAD_RETRIES):
            try:
                _http_get(
                    u, dest, entry["size"],
                    on_chunk=(lambda done, _id=entry["id"], _sz=entry["size"]: progress({
                        "stage": "download", "id": _id,
                        "pct": int(done * 100 / _sz) if _sz else 0,
                        "bytes_done": done, "bytes_total": _sz,
                        "message": f"下载中 {done // 1048576}/{( _sz // 1048576) if _sz else '?'} MB",
                    }) if progress else None),
                )
                break
            except Exception as e:      # noqa: BLE001 下载失败要换镜像/重试
                last_err = e
                if attempt < _DOWNLOAD_RETRIES - 1:
                    time.sleep(1 + attempt)
        else:
            continue
        # 校验
        if entry["size"] and dest.stat().st_size != entry["size"]:
            last_err = RuntimeError(f"大小不符：期望 {entry['size']}，实际 {dest.stat().st_size}")
            dest.unlink(missing_ok=True)
            continue
        if entry["sha256"]:
            got = _digest_file(dest)
            if got != entry["sha256"]:
                last_err = RuntimeError(f"sha256 不符：期望 {entry['sha256'][:12]}…，实际 {got[:12]}…")
                dest.unlink(missing_ok=True)
                continue
        return dest

    raise RuntimeError(f"下载失败：{last_err}")


# ==============================================================
# 解压
# ==============================================================

def _safe_rel(name: str) -> Path | None:
    """把压缩包成员名转成安全的相对路径；不合法返回 None。"""
    name = name.replace("\\", "/")
    if name.startswith("/") or (len(name) > 1 and name[1] == ":"):
        return None
    p = Path(name)
    if any(part == ".." for part in p.parts):
        return None
    return p


def _extract_zip(src: Path, dst: Path, progress: ProgressFn, asset_id: str, strip_root: bool) -> None:
    with zipfile.ZipFile(src) as zf:
        infos = zf.infolist()
        total = sum(i.file_size for i in infos) or 1
        done = 0
        roots = {i.filename.split("/")[0] for i in infos if "/" in i.filename}
        common_root = next(iter(roots)) if len(roots) == 1 else None

        for info in infos:
            rel = _safe_rel(info.filename)
            if rel is None:
                raise RuntimeError(f"压缩包含不安全路径：{info.filename}")
            if info.is_dir():
                continue
            if strip_root and common_root and rel.parts and rel.parts[0] == common_root:
                rel = Path(*rel.parts[1:]) if len(rel.parts) > 1 else None
                if rel is None:
                    continue
            out = (dst / rel).resolve()
            if dst.resolve() not in out.parents:
                raise RuntimeError(f"压缩包越界：{info.filename}")
            out.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as rf, out.open("wb") as wf:
                shutil.copyfileobj(rf, wf, _CHUNK)
            done += info.file_size
            if progress:
                progress({"stage": "extract", "id": asset_id,
                          "pct": int(done * 100 / total),
                          "message": f"解压 {rel.name}"})


def _extract_tar(src: Path, dst: Path, progress: ProgressFn, asset_id: str,
                 strip_root: bool) -> None:
    with tarfile.open(src, "r:*") as tf:
        members = [m for m in tf.getmembers() if m.isfile()]
        total = sum(m.size for m in members) or 1
        done = 0
        roots = {m.name.split("/")[0] for m in members if "/" in m.name}
        common_root = next(iter(roots)) if len(roots) == 1 else None
        for m in members:
            rel = _safe_rel(m.name)
            if rel is None:
                raise RuntimeError(f"压缩包含不安全路径：{m.name}")
            if strip_root and common_root and rel.parts and rel.parts[0] == common_root:
                if len(rel.parts) <= 1:
                    continue
                rel = Path(*rel.parts[1:])
            out = (dst / rel).resolve()
            if dst.resolve() not in out.parents:
                raise RuntimeError(f"压缩包越界：{m.name}")
            out.parent.mkdir(parents=True, exist_ok=True)
            rf = tf.extractfile(m)
            if rf is None:
                continue
            with rf, out.open("wb") as wf:
                shutil.copyfileobj(rf, wf, _CHUNK)
            done += m.size
            if progress:
                progress({"stage": "extract", "id": asset_id,
                          "pct": int(done * 100 / total),
                          "message": f"解压 {rel.name}"})


# ==============================================================
# 安装
# ==============================================================

def _swap_in(src: Path, target: Path) -> None:
    """把 src 原子换到 target（target 已存在则先挪开，失败回滚）。"""
    bak = target.with_name(target.name + ".old")
    if bak.exists():
        shutil.rmtree(bak, ignore_errors=True)
    if target.exists():
        target.replace(bak)
    try:
        src.replace(target)
    except Exception:
        if bak.exists() and not target.exists():
            bak.replace(target)
        raise
    shutil.rmtree(bak, ignore_errors=True)


def _run_script(entry: dict, plugin_dir: Path, progress: ProgressFn) -> None:
    """执行插件自带的自举脚本，逐行解析 JSON 进度。"""
    py = (plugin_dir / entry["entry"]).resolve()
    if plugin_dir.resolve() not in py.parents:
        raise RuntimeError(f"自举脚本越界：{entry['entry']}")
    if not py.is_file():
        raise RuntimeError(f"自举脚本不存在：{entry['entry']}")

    cmd = [sys.executable, "-u", str(py)] + list(entry.get("args") or [])
    print(f"[asset] 执行自举脚本: {' '.join(cmd)}")
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    proc = subprocess.Popen(
        cmd, cwd=str(plugin_dir), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", env=env,
    )
    tail: list[str] = []
    timeout = float(entry.get("timeout") or 1800)
    deadline = time.time() + timeout
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip()
        if not line:
            continue
        tail.append(line)
        del tail[:-40]
        if line.startswith("{") and line.endswith("}"):
            try:
                ev = json.loads(line)
            except ValueError:
                ev = None
            if isinstance(ev, dict) and progress:
                progress({
                    "stage": ev.get("stage") or "script",
                    "id": entry["id"],
                    "pct": ev.get("pct"),
                    "message": ev.get("message") or line[:120],
                })
        if time.time() > deadline:
            proc.kill()
            raise RuntimeError(f"自举脚本超时（{int(timeout)}s）")
    code = proc.wait()
    if code != 0:
        raise RuntimeError(f"自举脚本退出码 {code}；日志尾部：{' / '.join(tail[-6:])}")


def install_asset(entry: dict, plugin_dir: Path, progress: ProgressFn = None,
                  stop_flag: threading.Event | None = None) -> dict:
    """安装单个资产。返回 {id, ok, status, message}；异常一律收敛成 ok=False。

    同一份资产（按 kind+target+sha 判）串行安装：市场安装和面板"安装缺失依赖"
    可能同时触发，两条线程抢同一个 .part 文件会把下载搞坏。
    """
    _key = f"{plugin_dir.resolve()}|{entry['kind']}|{entry['target']}|{entry['sha256']}"
    with _LOCK:
        lock = _LOCKS.setdefault(_key, threading.Lock())
    if not lock.acquire(timeout=900):
        return {"id": entry["id"], "ok": False, "status": "failed",
                "message": "已有同项安装任务在跑，等待超时"}
    try:
        return _install_asset_inner(entry, plugin_dir, progress)
    finally:
        lock.release()


def _install_asset_inner(entry: dict, plugin_dir: Path, progress: ProgressFn = None) -> dict:
    asset_id = entry["id"]
    kind = entry["kind"]
    target = (plugin_dir / entry["target"]).resolve()
    if plugin_dir.resolve() not in target.parents and target != plugin_dir.resolve():
        return {"id": asset_id, "ok": False, "status": "failed",
                "message": f"target 越界：{entry['target']}"}

    before = check_asset(entry, plugin_dir)
    if before["status"] == "ok":
        if progress:
            progress({"stage": "done", "id": asset_id, "pct": 100, "message": "已就位，跳过"})
        return {"id": asset_id, "ok": True, "status": "ok", "message": "已就位，跳过"}

    try:
        if kind == "script":
            _run_script(entry, plugin_dir, progress)
        elif kind == "model":
            _install_model(entry, target, progress)
        elif kind == "file":
            src = _download(entry, progress)
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".tmp")
            shutil.copyfile(src, tmp)
            tmp.replace(target)
        elif kind in ("zip", "tar.gz", "tgz"):
            src = _download(entry, progress)
            tmp_dir = target.with_name(target.name + ".tmp")
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
            tmp_dir.mkdir(parents=True, exist_ok=True)
            if kind == "zip":
                _extract_zip(src, tmp_dir, progress, asset_id, entry["strip_root"])
            else:
                _extract_tar(src, tmp_dir, progress, asset_id, entry["strip_root"])
            _swap_in(tmp_dir, target)
        else:
            return {"id": asset_id, "ok": False, "status": "failed",
                    "message": f"不支持的 kind：{kind}"}

        after = check_asset(entry, plugin_dir)
        if after["status"] != "ok":
            return {"id": asset_id, "ok": False, "status": "failed",
                    "message": f"安装完成但 marker 校验失败：{after.get('reason')}"}
        if progress:
            progress({"stage": "done", "id": asset_id, "pct": 100, "message": "安装完成"})
        return {"id": asset_id, "ok": True, "status": "ok", "message": "安装完成"}
    except Exception as e:     # noqa: BLE001 安装失败只报错，不向上抛
        print(f"[asset] ✗ {asset_id} 安装失败: {e}")
        return {"id": asset_id, "ok": False, "status": "failed", "message": str(e)[:300]}


def _install_model(entry: dict, target: Path, progress: ProgressFn) -> None:
    """下载模型权重（HF / ModelScope）。"""
    repo = entry["repo"]
    target.mkdir(parents=True, exist_ok=True)
    if progress:
        progress({"stage": "download", "id": entry["id"], "pct": 0,
                  "message": f"拉取模型 {repo}"})
    try:
        from modelscope import snapshot_download  # type: ignore
        snapshot_download(repo_id=repo, local_dir=str(target))
        return
    except ImportError:
        pass
    try:
        from huggingface_hub import snapshot_download  # type: ignore
        snapshot_download(repo_id=repo, local_dir=str(target))
        return
    except ImportError as e:
        raise RuntimeError("缺少模型下载器（modelscope 或 huggingface_hub 均未安装）") from e


def install_assets(entries: Iterable[dict], plugin_dir: Path, progress: ProgressFn = None,
                   only_ids: Iterable[str] | None = None,
                   stop_flag: threading.Event | None = None) -> dict:
    """批量安装。返回 {results: [...], ok: bool, failed: [...], skipped: [...]}。"""
    want = set(only_ids) if only_ids else None
    results: list[dict] = []
    for e in entries:
        if want and e["id"] not in want:
            continue
        r = install_asset(e, plugin_dir, progress, stop_flag)
        results.append(r)
        # 非可选项失败 → 后续同类安装意义不大，但仍继续（不同资产互相独立）
    failed = [r for r in results if not r["ok"] and not _is_optional(r, entries)]
    skipped = [r for r in results if r["status"] == "ok" and r.get("message") == "已就位，跳过"]
    return {"results": results, "ok": not failed, "failed": failed, "skipped": skipped}


def _is_optional(result: dict, entries: Iterable[dict]) -> bool:
    for e in entries:
        if e["id"] == result["id"]:
            return bool(e.get("optional"))
    return False
