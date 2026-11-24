"""统一的本地 JSON 存储 — v2：每域一个文件夹，每条记录一个 json

目录结构：
  AppData/
    settings.json                        ← 全局配置（单文件对象）
    agents/          1.json, 2.json ...  ← 每条智能体一个文件
    canvases/        1.json, 2.json ...  ← 画布（节点+连线）
    conversations/   49.json, 50.json ... ← 每次对话（含 messages）
    model_interfaces/ 1.json ...          ← 模型接口
    skills/                                ← 自定义技能目录（预留）
    plugins/                               ← 自定义插件目录（预留）
    capability_groups/       ← 用户自定义能力分组（按类型分）：{commands,skills,plugins}.json
    _legacy/                              ← 旧版单文件数组迁移后的归档

迁移是安全的：init_store 时若检测到旧版 flat 文件，会全量读入 → 逐条写入新目录 →
移动旧文件到 _legacy/（永不删除，永不覆盖已迁移数据）。storage_version 写入 settings.json。

**可靠性保证（2026-09 加入；2026-10 fsync 改为可配置）**：
所有写入走「临时文件 + 原子替换」，任何时刻崩溃都不会留下半截 JSON（下次加载会报错并备份）。
fsync 策略由 AGENTCLUSTER_FSYNC 控制（见下方 FSYNC_MODE 注释），默认 async：
写请求立即返回，后台线程补刷到磁盘，断电最多丢最近不到 1s 的写入（该文件整体回退到
旧内容，不会损坏）；设为 sync 可恢复「先落盘再返回」的旧行为（本机 ~45ms/次，偏慢）。
"""
import atexit, json, os, queue, shutil, tempfile, threading, glob, time
import asyncio
from pathlib import Path
from copy import deepcopy
from datetime import datetime

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _default_root() -> Path:
    """默认存储根：项目外的用户数据目录。

    Windows → ``%LOCALAPPDATA%\\AgentCluster``；其他平台 → ``~/.local/share/agentcluster``。
    用户数据不再放进项目文件夹，避免被 git 跟踪、也避免换项目目录时丢数据。
    """
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "AgentCluster"
    return Path.home() / ".local" / "share" / "agentcluster"


ROOT_DEFAULT = _default_root()
# 旧版项目内数据目录：首次启动自动复制到 ROOT_DEFAULT，并改名保留为备份（AppData.backup-<时间戳>）
_LEGACY_APP_DATA = _PROJECT_ROOT / "AppData"
# 自定义存储路径记录文件，固定放在项目根目录（独立于 ROOT，避免“存储位置存在存储位置里”的套娃）。
# 内容为相对项目根的路径（位于项目内时）或绝对路径（位于项目外时）。
_BOOTSTRAP_FILE = _PROJECT_ROOT / ".storage_location"


def _resolve_root() -> Path:
    """启动时解析存储根：优先读项目根目录下的 .storage_location，无效则回退默认用户目录。"""
    try:
        if _BOOTSTRAP_FILE.exists():
            custom = _BOOTSTRAP_FILE.read_text(encoding="utf-8").strip()
            if custom:
                p = Path(custom)
                if not p.is_absolute():
                    p = _PROJECT_ROOT / p
                if p.exists() and p.is_dir():
                    return p
    except Exception:
        pass
    return ROOT_DEFAULT


ROOT = _resolve_root()
LEGACY_DIR = ROOT / "_legacy"
LOCK = threading.RLock()

ROOT_CAPABILITY_GROUPS = ROOT / "capability_groups"


def _capability_groups_file(type_: str) -> Path:
    """返回某个能力类型的分组文件路径。"""
    return ROOT_CAPABILITY_GROUPS / f"{type_}.json"


def _combos_file() -> Path:
    """跨类型「组合技」存储文件路径（与单类型分组同目录）。"""
    return ROOT_CAPABILITY_GROUPS / "combos.json"


def load_combos() -> dict:
    """加载用户自定义「组合技」（跨类型能力组合）。

    返回：{"组合名": {"description": str, "members": [{"type","key"}, ...]}, ...}
    """
    fp = _combos_file()
    if not fp.exists():
        return {}
    try:
        data = json.loads(fp.read_text(encoding="utf-8")) or {}
    except Exception as e:
        print(f"[store] WARN 读取 {fp} 失败：{e}")
        return {}
    # 容错：确保结构合法
    out: dict = {}
    if isinstance(data, dict):
        for name, rec in data.items():
            if not isinstance(rec, dict):
                continue
            members = [m for m in (rec.get("members") or []) if isinstance(m, dict)
                       and m.get("type") in ("commands", "skills", "plugins") and m.get("key")]
            rec_out = {"description": str(rec.get("description") or ""), "members": members}
            if rec.get("market_id"):
                rec_out["market_id"] = str(rec["market_id"])
            out[name] = rec_out
    return out


def save_combos(combos: dict) -> None:
    """保存用户自定义「组合技」到独立文件。"""
    fp = _combos_file()
    fp.parent.mkdir(parents=True, exist_ok=True)
    clean: dict = {}
    for name, rec in (combos or {}).items():
        if not isinstance(name, str) or not name.strip() or not isinstance(rec, dict):
            continue
        members = [m for m in (rec.get("members") or []) if isinstance(m, dict)
                   and m.get("type") in ("commands", "skills", "plugins") and m.get("key")]
        rec_clean = {"description": str(rec.get("description") or ""), "members": members}
        # market_id：从市场安装的组合技保留来源标记，用于「已安装」判定
        if rec.get("market_id"):
            rec_clean["market_id"] = str(rec["market_id"])
        clean[name] = rec_clean
    _atomic_write_json(fp, clean)


def load_capability_groups(type_: str) -> dict:
    """加载用户自定义能力分组。

    返回：{"组名": ["能力名1", "能力名2"], ...}
    默认：空字典 {}（若文件不存在或读取失败）
    """
    fp = _capability_groups_file(type_)
    if not fp.exists():
        return {}
    try:
        return json.loads(fp.read_text(encoding="utf-8")) or {}
    except Exception as e:
        print(f"[store] WARN 读取 {fp} 失败：{e}")
        return {}


def save_capability_groups(type_: str, groups: dict) -> None:
    """保存用户自定义能力分组到独立文件。

    类型：
      - "commands"
      - "skills"
      - "plugins"
    """
    fp = _capability_groups_file(type_)
    fp.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(fp, groups)


def _migrate_capability_groups_from_settings() -> None:
    """如果 settings.json 中已有 capability_groups，则迁移到独立文件。"""
    settings_file = ROOT / "settings.json"
    if not settings_file.exists():
        return
    try:
        cur = json.loads(settings_file.read_text(encoding="utf-8"))
    except Exception:
        return
    old_groups = cur.get("capability_groups") or {}
    if not old_groups:
        return

    print(f"[store] 迁移能力分组数据：从 settings.json 能力分组 → {ROOT_CAPABILITY_GROUPS} 目录")

    # 迁移到独立文件（仅迁移非空且类型合法的）
    for type_, groups in old_groups.items():
        if type_ not in ("commands", "skills", "plugins"):
            continue
        if groups:
            save_capability_groups(type_, groups)

    # 迁移完成后从 settings.json 中移除旧字段
    cur.pop("capability_groups", None)
    _atomic_write_json(settings_file, cur)

    # 写入迁移标记
    (ROOT / ".migrated_from_settings_capability_groups").write_text(
        f"migrated_at={datetime.now().isoformat()}\n", encoding="utf-8"
    )

# 写盘 fsync 策略（可用环境变量 AGENTCLUSTER_FSYNC 覆盖）：
#   sync  - 旧版行为：每次写盘同步 fsync，数据先落盘再返回（本机实测 ~45ms/次）
#   async - 默认：原子替换照常执行（不会出现半截 JSON），fsync 交给后台线程队列，
#           写请求 ~2ms 返回；后台通常几 ms 内补刷。进程被杀不会丢数据（数据在 OS 缓存），
#           只有断电/系统崩溃才可能丢最近未刷完的写入，且原子替换保证旧文件仍完好。
#   off   - 完全不 fsync
FSYNC_MODE = os.getenv("AGENTCLUSTER_FSYNC", "async").strip().lower()
if FSYNC_MODE not in ("sync", "async", "off"):
    print(f"[store] AGENTCLUSTER_FSYNC={FSYNC_MODE!r} 无法识别，回退为 async")
    FSYNC_MODE = "async"

_sync_q: "queue.Queue" = queue.Queue()
_sync_thread: threading.Thread | None = None
_sync_init_lock = threading.Lock()


def _fsync_path(p: Path) -> None:
    """对已写完的文件补一次 fsync。后台线程调用，失败直接放弃（不影响主流程）。

    Windows 必须用 CreateFileW(FILE_SHARE_READ|WRITE|DELETE) 打开再 FlushFileBuffers：
    os.open() 的句柄不带 FILE_SHARE_DELETE，后台刷盘期间主线程对同一文件
    os.replace / unlink 会报 WinError 32（文件被占用），必须避免。
    POSIX 上用只读句柄即可 fsync，且读句柄不会阻塞 rename/unlink。"""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.windll.kernel32
            # argtypes/restype 必须显式设置：不设置时 int 会按 32 位 C int 传递，
            # 64 位句柄被截断 → FlushFileBuffers 失败、CloseHandle 泄漏句柄
            CreateFileW = k32.CreateFileW
            CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                    wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            CreateFileW.restype = wintypes.HANDLE
            FlushFileBuffers = k32.FlushFileBuffers
            FlushFileBuffers.argtypes = [wintypes.HANDLE]
            FlushFileBuffers.restype = wintypes.BOOL
            CloseHandle = k32.CloseHandle
            CloseHandle.argtypes = [wintypes.HANDLE]
            CloseHandle.restype = wintypes.BOOL
            GENERIC_WRITE = 0x40000000
            SHARE_ALL = 0x07          # READ | WRITE | DELETE
            OPEN_EXISTING = 3
            h = CreateFileW(str(p), GENERIC_WRITE, SHARE_ALL, None, OPEN_EXISTING, 0, None)
            if not h or h == ctypes.c_void_p(-1).value:
                return                # 文件已被删 / 被独占占用 → 跳过这次补刷
            try:
                FlushFileBuffers(h)
            finally:
                CloseHandle(h)
        else:
            fd = os.open(str(p), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except Exception:
        pass


def _sync_worker_loop() -> None:
    while True:
        p = _sync_q.get()
        if p is None:
            return
        _fsync_path(p)


def _enqueue_fsync(p: Path) -> None:
    global _sync_thread
    with _sync_init_lock:
        if _sync_thread is None:
            _sync_thread = threading.Thread(target=_sync_worker_loop, name="store-fsync", daemon=True)
            _sync_thread.start()
            atexit.register(_drain_sync_queue)
    _sync_q.put(p)


def _drain_sync_queue() -> None:
    """进程退出前把队列里没刷完的文件刷掉（FIFO，正常几百 ms 内完成）。"""
    t = _sync_thread
    if t is None:
        return
    try:
        _sync_q.put(None)
        t.join(timeout=5)
    except Exception:
        pass

# 记录型域 → 目录下每条一个 id.json
RECORD_DOMAINS = ["agents", "agent_groups", "canvases", "conversations", "model_interfaces", "rules", "param_presets"]
# 单文件域 → 整个域一个 json
SINGLE_DOMAINS = ["settings"]
# 预留的文件夹（用户可在这里放自定义 skills / plugins / backgrounds / capability_groups）
EXTRA_DIRS = ["skills", "plugins", "backgrounds", "capability_groups"]

DEFAULT_SETTINGS = {
    "storage_version": 2,
    "default_model_interface": None,
    "default_commands": ["file.read", "file.write", "file.delete", "file.structure",
                        "file.search", "file.find", "workspace.search", "cmd.run"],
    "default_skills": [],
    "default_plugins": [],
    "max_tool_rounds": 500,
    # 独立对话模式（无画布）下的默认输出目录；为空则回退到进程 CWD
    "default_workdir": "",
    # 工作区历史记录（绝对路径列表，新在前）：输入框工作区下拉的数据源；
    # 首次由前端从 画布 workdir ∪ 会话 workdir ∪ default_workdir 播种
    "workspace_history": [],
    # 画布运行停止时的提示音开关（完成=愉悦/错误=急促）
    "sound_enabled": True,
    # —— 历史上下文压缩：达到压缩线（模型窗口×百分比）时自动把较早历史压缩成摘要 ——
    "context_compress_enabled": True,
    "context_compress_threshold": 0.8,   # 压缩线 = 模型上下文窗口 × 该比例
    "context_keep_recent": 20,           # 压缩时保留最近 N 条完整对话
    "context_window_default": 128000,    # 模型未在接口里配置窗口时的默认窗口（token）
    # —— 权限设置（设置页「权限设置」面板，执行端见 core/permissions.py）——
    # 操作权限模式：manual 手动确认（每次弹窗问用户） / auto 自动审核（默认，放行并记录）
    #               / full 完全权限（不做任何检查）
    "permission_mode": "auto",
    # 工作范围：workspace 仅限工作区（默认） / custom 指定范围 / global 电脑全局
    "work_scope_mode": "workspace",
    # 指定范围的目录列表（work_scope_mode=custom 时生效；为空则回退「仅限工作区」）
    "scope_paths": [],
}


# ==============================================================
# 基础路径工具 + 原子写
# ==============================================================
def _ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def _file_for(domain: str, record_id: int) -> Path:
    return ROOT / domain / f"{record_id}.json"


def _atomic_write_json(path: Path, payload) -> None:
    """原子写 JSON —— 任何时刻崩溃都不会留下半截文件。

    流程：同目录写 .tmp → 关闭 → os.replace（原子替换）。
    fsync 按 FSYNC_MODE 处理：sync = 关闭前同步 fsync（旧行为，写请求阻塞到落盘）；
    async = 替换后丢给后台线程补刷（写请求 ~2ms 返回）；off = 不 fsync。
    Windows 上 os.replace 会覆盖目标；跨盘失败会回退到 shutil.move + unlink。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    # 临时文件放在同目录，保证 os.replace 原子
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{path.stem}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            if FSYNC_MODE == "sync":
                os.fsync(f.fileno())
        # 父目录 fsync（某些 OS 要求）
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except Exception:
            pass
        try:
            os.replace(tmp_path, path)
        except OSError:
            # 跨盘 / 文件被占用兜底
            import shutil
            shutil.move(tmp_path, path)
        if FSYNC_MODE == "async":
            _enqueue_fsync(path)
    except Exception:
        # 失败也要清理 tmp，防止目录堆积
        try: os.unlink(tmp_path)
        except Exception: pass
        raise


def _glob_record_files(domain: str) -> list[Path]:
    """返回域文件夹内所有数字命名的 json 文件，按 id 升序"""
    folder = ROOT / domain
    if not folder.exists():
        return []
    files = []
    for fp in folder.glob("*.json"):
        stem = fp.stem
        if stem.isdigit():
            files.append((int(stem), fp))
    files.sort(key=lambda x: x[0])
    return [fp for _, fp in files]


# ==============================================================
# 初始化 + 自动迁移
# ==============================================================
def _migrate_from_project_appdata() -> None:
    """首次启动：把项目内旧 AppData 复制到默认用户目录，旧目录改名保留为备份。

    - 仅在 ROOT 为默认用户目录、且新根尚未初始化（没有 settings.json）时执行；
    - 复制成功后把项目内 AppData 改名为 ``AppData.backup-<时间戳>``（不删除，保留副本）；
    - 复制失败时回退到项目内 AppData，保证程序仍可用；
    - 用户自定义过存储位置（ROOT != 默认根）时不迁移。
    """
    global ROOT, LEGACY_DIR
    if ROOT.resolve() != ROOT_DEFAULT.resolve():
        return
    if (ROOT / "settings.json").exists():
        return          # 新根已初始化，无需迁移
    if not _LEGACY_APP_DATA.exists():
        return

    backup = _PROJECT_ROOT / f"AppData.backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    try:
        shutil.copytree(_LEGACY_APP_DATA, ROOT, dirs_exist_ok=True)
        (ROOT / ".migrated_from_project_appdata").write_text(
            f"migrated_at={datetime.now().isoformat()}\nbackup={backup}\n", encoding="utf-8"
        )
    except Exception as e:
        print(f"[store] 迁移项目内 AppData 失败，回退旧目录：{e}")
        ROOT = _LEGACY_APP_DATA
        LEGACY_DIR = ROOT / "_legacy"
        return

    try:
        _LEGACY_APP_DATA.rename(backup)
        print(f"[store] 已迁移数据到 {ROOT}，旧目录备份为 {backup.name}")
    except Exception as e:
        print(f"[store] 数据已复制到 {ROOT}，但旧目录改名失败（可手动删除）：{e}")
    try:
        _BOOTSTRAP_FILE.unlink()
    except Exception:
        pass


def init_store() -> None:
    with LOCK:
        _migrate_from_project_appdata()
        print(f"[store] fsync mode = {FSYNC_MODE} (AGENTCLUSTER_FSYNC)")
        # 顶层目录
        ROOT.mkdir(parents=True, exist_ok=True)
        LEGACY_DIR.mkdir(parents=True, exist_ok=True)

        # 记录型域 → 创建文件夹
        for d in RECORD_DOMAINS:
            (ROOT / d).mkdir(parents=True, exist_ok=True)

        # 预留目录
        for d in EXTRA_DIRS:
            (ROOT / d).mkdir(parents=True, exist_ok=True)

        # settings.json：没有就建一个
        settings_file = ROOT / "settings.json"
        if not settings_file.exists():
            _atomic_write_json(settings_file, DEFAULT_SETTINGS)

        # 迁移检查
        _migrate_if_needed()


def _migrate_if_needed() -> None:
    """旧版单文件数组 → 新版目录 per-id 一条"""
    settings_file = ROOT / "settings.json"
    try:
        current = json.loads(settings_file.read_text(encoding="utf-8"))
    except Exception:
        current = {}

    version = current.get("storage_version", 1)
    if version >= 2:
        # 已是新版；仍要检查旧版 capability_groups 字段是否残留在 settings.json 中
        _migrate_capability_groups_from_settings()
        return

    migrated_any = False
    for domain in RECORD_DOMAINS:
        old_file = ROOT / f"{domain}.json"
        if not old_file.exists():
            continue
        try:
            items = json.loads(old_file.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                continue
        except Exception:
            continue

        target_folder = ROOT / domain
        target_folder.mkdir(parents=True, exist_ok=True)
        already_ids = {p.stem for p in target_folder.glob("*.json")}
        for item in items:
            rid = item.get("id")
            if rid is None:
                continue
            # 已存在则不覆盖（幂等）
            if str(rid) in already_ids:
                continue
            target = target_folder / f"{rid}.json"
            _atomic_write_json(target, item)
        # 归档旧文件（移动到 _legacy，重命名避免冲突）
        dest = LEGACY_DIR / f"{domain}_v1_flat.json"
        # 如果 dest 已存在（多次启动），加时间戳后缀
        if dest.exists():
            import time
            dest = LEGACY_DIR / f"{domain}_v1_flat.{int(time.time())}.json"
        old_file.rename(dest)
        migrated_any = True

    # 处理 messages.json（旧版有、新版不再需要，也归档）
    old_msgs = ROOT / "messages.json"
    if old_msgs.exists():
        dest = LEGACY_DIR / "messages_v1_flat.json"
        if dest.exists():
            import time
            dest = LEGACY_DIR / f"messages_v1_flat.{int(time.time())}.json"
        old_msgs.rename(dest)
        migrated_any = True

    # 升级版本号
    current["storage_version"] = 2
    _atomic_write_json(settings_file, current)
    print(f"[store] storage migrated to v2: {migrated_any} domains archived to _legacy/")

    # 新版专用迁移：settings.json 中的能力分组 → 独立文件
    _migrate_capability_groups_from_settings()


# ==============================================================
# 读/写 API（签名保持不变，向后兼容）
# ==============================================================
def load(name: str):
    """加载整个域：settings → dict；agents/canvases/... → list[record]

    坏文件容错：解析失败的 json 重命名为 .corrupt-<ts>.bak 并跳过，
    防止一次崩溃留下的半截 JSON 污染整个域。"""
    with LOCK:
        if name == "settings":
            fp = ROOT / "settings.json"
            if not fp.exists():
                _atomic_write_json(fp, DEFAULT_SETTINGS)
            try:
                return json.loads(fp.read_text(encoding="utf-8"))
            except Exception as e:
                print(f"[store] WARN settings.json 损坏，重命名为 .bak 并用默认值重建: {e}")
                _backup_bad(fp)
                _atomic_write_json(fp, DEFAULT_SETTINGS)
                return deepcopy(DEFAULT_SETTINGS)

        if name in RECORD_DOMAINS:
            result = []
            for fp in _glob_record_files(name):
                try:
                    result.append(json.loads(fp.read_text(encoding="utf-8")))
                except Exception as e:
                    print(f"[store] WARN 读取 {fp} 失败：{e}，备份并跳过")
                    _backup_bad(fp)
            return result

        # 兼容：messages / 其他未知域（单文件模式，若不存在则返回空）
        fp = ROOT / f"{name}.json"
        if not fp.exists():
            return []
        try:
            return json.loads(fp.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[store] WARN {name}.json 损坏: {e}，备份并返回空")
            _backup_bad(fp)
            return []


def _backup_bad(path: Path) -> None:
    """把损坏文件挪到同目录 .corrupt-<ts>.bak 保留现场，不阻塞后续启动"""
    try:
        ts = int(time.time())
        bak = path.with_name(f"{path.name}.corrupt-{ts}.bak")
        path.rename(bak)
    except Exception:
        try: path.unlink(missing_ok=True)
        except Exception: pass


def save(name: str, data) -> None:
    """保存整个域（幂等）。
    - settings: 写一个 json
    - 记录型域：清空文件夹 + 逐条写入（慎用，一般用 upsert）
    """
    with LOCK:
        if name == "settings":
            fp = ROOT / "settings.json"
            fp.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(fp, data)
            return

        if name in RECORD_DOMAINS:
            folder = ROOT / name
            folder.mkdir(parents=True, exist_ok=True)
            # 先收集所有 id
            new_ids = set()
            if isinstance(data, list):
                for item in data:
                    rid = item.get("id")
                    if rid is None:
                        continue
                    _atomic_write_json(folder / f"{rid}.json", item)
                    new_ids.add(str(rid))
            # 删除不在新集合中的旧文件（安全：只删数字 id 的）
            for fp in folder.glob("*.json"):
                if fp.stem.isdigit() and fp.stem not in new_ids:
                    fp.unlink(missing_ok=True)
            return

        # 兼容单文件域
        fp = ROOT / f"{name}.json"
        _atomic_write_json(fp, data)


def upsert(name: str, item, key: str = "id"):
    """按 key 插入或更新一条记录。返回写入后的 item。"""
    with LOCK:
        if name in RECORD_DOMAINS:
            rid = item.get(key)
            if rid is None:
                raise ValueError(f"item['{key}'] is required for upsert on {name}")
            folder = ROOT / name
            folder.mkdir(parents=True, exist_ok=True)
            fp = folder / f"{rid}.json"
            _atomic_write_json(fp, item)
            return item

        # settings 合并写
        if name == "settings":
            cur = load("settings")
            if isinstance(item, dict):
                cur.update(item)
            else:
                cur = item
            save("settings", cur)
            return cur

        # 其他单文件域（兼容）
        items = load(name) or []
        found = False
        for i, x in enumerate(items):
            if x.get(key) == item.get(key):
                items[i] = item
                found = True
                break
        if not found:
            items.append(item)
        save(name, items)
        return item


# 事件循环内安全落盘：json.dumps + 写盘都是同步大 IO（大会话可达数 MB），
# 直接在 async 端点/后台任务里调用会阻塞事件循环数百毫秒 → 健康检查 1.5s 超时
# 误报「后端崩溃」。upsert_async 把写盘放线程池，并用 asyncio.Lock 串行化——
# 事件循环内直调本是天然串行，to_thread 后必须加锁避免并发写同一记录文件竞态。
_ASYNC_UPSERT_LOCK: asyncio.Lock | None = None


async def upsert_async(name: str, item, key: str = "id"):
    """upsert 的异步安全版本（事件循环内调用；同步上下文仍用 upsert）。"""
    global _ASYNC_UPSERT_LOCK
    if _ASYNC_UPSERT_LOCK is None:
        _ASYNC_UPSERT_LOCK = asyncio.Lock()
    async with _ASYNC_UPSERT_LOCK:
        return await asyncio.to_thread(upsert, name, item, key)


def delete_by(name: str, value, key: str = "id") -> bool:
    """按 key 删除一条。返回 True 表示确实删了东西。"""
    with LOCK:
        if name in RECORD_DOMAINS:
            # key 通常是 id
            rid = value if key == "id" else None
            if rid is None:
                # 其他 key：要遍历文件找出匹配 id
                for fp in _glob_record_files(name):
                    try:
                        obj = json.loads(fp.read_text(encoding="utf-8"))
                        if obj.get(key) == value:
                            fp.unlink(missing_ok=True)
                            return True
                    except Exception:
                        continue
                return False
            fp = ROOT / name / f"{rid}.json"
            if fp.exists():
                fp.unlink()
                return True
            return False

        if name == "settings":
            cur = load("settings")
            if isinstance(cur, dict) and key in cur:
                cur.pop(key, None)
                save("settings", cur)
                return True
            return False

        # 其他单文件域（兼容）
        items = load(name) or []
        new = [x for x in items if x.get(key) != value]
        if len(new) == len(items):
            return False
        save(name, new)
        return True


def get_by(name: str, value, key: str = "id"):
    """按 key 查一条，返回 deepcopy。找不到返回 None。"""
    with LOCK:
        if name in RECORD_DOMAINS:
            if key == "id":
                fp = ROOT / name / f"{value}.json"
                if not fp.exists():
                    return None
                try:
                    return deepcopy(json.loads(fp.read_text(encoding="utf-8")))
                except Exception:
                    return None
            # 其他 key：遍历
            for fp in _glob_record_files(name):
                try:
                    obj = json.loads(fp.read_text(encoding="utf-8"))
                    if obj.get(key) == value:
                        return deepcopy(obj)
                except Exception:
                    continue
            return None

        if name == "settings":
            cur = load("settings")
            if isinstance(cur, dict):
                val = cur.get(key)
                return deepcopy(val) if val is not None else None
            return None

        # 其他单文件域（兼容）
        items = load(name) or []
        for x in items:
            if x.get(key) == value:
                return deepcopy(x)
        return None


def next_id(name: str) -> int:
    """下一个可用 id（最大值 + 1）。"""
    with LOCK:
        if name in RECORD_DOMAINS:
            max_id = 0
            for fp in _glob_record_files(name):
                try:
                    rid = int(fp.stem)
                    if rid > max_id:
                        max_id = rid
                except ValueError:
                    continue
            return max_id + 1

        # 单文件域兜底
        items = load(name) or []
        return max((x.get("id", 0) for x in items), default=0) + 1


# ==============================================================
# 列表接口的序列化缓存（2026-10 加入）
# ==============================================================
# 列表接口每次都要读+解析全部记录（实测 45 条 / 3.2MB ≈ 90ms），再交给 FastAPI
# 序列化（≈40ms）。这里按文件缓存 (mtime_ns, size) → (排序键, JSON 字节)：stat 校验
# 通过就直接复用（只 stat、不读盘、不解析），外部手工改文件也会因 mtime 变化自动失效。
_LIST_PAYLOAD_CACHE: dict[str, tuple[int, int, bytes, object]] = {}


def load_list_payloads(name: str, key_fn):
    """记录型域的列表快速读取，返回 [(sort_key, payload_bytes), ...]（按 id 升序）。

    payload_bytes 与 FastAPI JSONResponse 的序列化完全等价（紧凑分隔符、
    ensure_ascii=False、allow_nan=False），调用方直接拼成 JSON 数组返回即可。
    坏文件处理与 load() 一致：备份并跳过。
    """
    if name not in RECORD_DOMAINS:
        raise ValueError(f"load_list_payloads 只支持记录型域: {name}")
    with LOCK:
        entries = []
        seen: set = set()
        for fp in _glob_record_files(name):
            seen.add(fp.name)
            try:
                st = fp.stat()
            except OSError:
                continue
            hit = _LIST_PAYLOAD_CACHE.get(fp.name)
            if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
                entries.append((hit[3], hit[2]))
                continue
            try:
                obj = json.loads(fp.read_text(encoding="utf-8"))
            except Exception as e:
                print(f"[store] WARN 读取 {fp} 失败：{e}，备份并跳过")
                _backup_bad(fp)
                _LIST_PAYLOAD_CACHE.pop(fp.name, None)
                continue
            payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            _LIST_PAYLOAD_CACHE[fp.name] = (st.st_mtime_ns, st.st_size, payload, key_fn(obj))
            entries.append((key_fn(obj), payload))
        # 清掉已被删除记录的缓存
        for gone in set(_LIST_PAYLOAD_CACHE) - seen:
            _LIST_PAYLOAD_CACHE.pop(gone, None)
        return entries


# ==============================================================
# 辅助：给前端返回路径（用于 Settings 里"打开文件夹"）
# ==============================================================
def get_store_paths() -> dict:
    """返回所有数据位置的绝对路径。"""
    with LOCK:
        paths = {
            "root": str(ROOT),
            "settings_file": str(ROOT / "settings.json"),
            "agents_dir": str(ROOT / "agents"),
            "canvases_dir": str(ROOT / "canvases"),
            "conversations_dir": str(ROOT / "conversations"),
            "model_interfaces_dir": str(ROOT / "model_interfaces"),
            "skills_dir": str(ROOT / "skills"),
            "plugins_dir": str(ROOT / "plugins"),
            "backgrounds_dir": str(ROOT / "backgrounds"),
            "capability_groups_dir": str(ROOT_CAPABILITY_GROUPS),
            "param_presets_dir": str(ROOT / "param_presets"),
            "agent_groups_dir": str(ROOT / "agent_groups"),
            "legacy_dir": str(LEGACY_DIR),
        }
        # 每个域的统计
        paths["stats"] = {}
        for d in RECORD_DOMAINS:
            paths["stats"][d] = len(_glob_record_files(d))
        # 自定义技能/插件：按子目录实际加载的文件数统计
        paths["stats"]["skills"] = _count_skill_dirs()
        paths["stats"]["plugins"] = _count_plugin_dirs()
        return paths


def set_root(new_path: str) -> dict:
    """切换存储根目录到新位置（不迁移旧数据），并让后续读写都走新位置。

    新位置会补建目录结构与 settings.json；若已有数据则原样读取。
    设置信息写入项目根目录的 .storage_location：位于项目内时存相对路径（便于整体迁移），
    位于项目外时存绝对路径；切回默认 AppData 则删除该文件。
    返回 get_store_paths() 的最新结果，供前端立即刷新展示。"""
    global ROOT, LEGACY_DIR, ROOT_CAPABILITY_GROUPS
    p = Path(new_path).expanduser()
    if not p.is_absolute():
        p = _PROJECT_ROOT / p
    p = p.resolve()
    if p == ROOT.resolve():
        return get_store_paths()
    with LOCK:
        p.mkdir(parents=True, exist_ok=True)
        if not p.is_dir():
            raise ValueError(f"不是有效目录：{new_path}")
        if p == ROOT_DEFAULT.resolve():
            # 切回默认位置：删除记录文件，恢复“出厂”状态
            try:
                _BOOTSTRAP_FILE.unlink()
            except FileNotFoundError:
                pass
        else:
            _BOOTSTRAP_FILE.parent.mkdir(parents=True, exist_ok=True)
            try:
                stored = str(p.relative_to(_PROJECT_ROOT))
            except ValueError:
                stored = str(p)
            _BOOTSTRAP_FILE.write_text(stored, encoding="utf-8")
        ROOT = p
        LEGACY_DIR = ROOT / "_legacy"
        # 能力分组目录是模块级常量，切根后必须一起改，否则新位置的能力分组读不到/写不回
        ROOT_CAPABILITY_GROUPS = ROOT / "capability_groups"
        _LIST_PAYLOAD_CACHE.clear()
        init_store()
    return get_store_paths()


# ==============================================================
# 迁移：把当前用户数据搬到指定位置
# ==============================================================
# 迁移跳过的目录：_legacy 是历史归档（只留在原处做备份）、__pycache__ 是解释器缓存
_MIGRATE_SKIP_DIRS = {"_legacy", "__pycache__"}


def _iter_data_files(root: Path):
    """遍历需要迁移的数据文件，产出 (绝对路径, 相对 root 的路径)。

    跳过 _legacy / __pycache__ / 隐藏文件 / *.tmp：*.tmp 是原子写的中间态，
    可能正被其它请求写入，搬过去只会得到半截数据。
    """
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _MIGRATE_SKIP_DIRS]
        base = Path(dirpath)
        for name in filenames:
            if name.startswith(".") or name.endswith(".tmp"):
                continue
            fp = base / name
            try:
                yield fp, fp.relative_to(root)
            except ValueError:
                continue


def _is_within(p: Path, root: Path) -> bool:
    """p 是否位于 root 内（含相等）。"""
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False


def migrate_to(new_path: str, dry_run: bool = False, delete_source: bool = False) -> dict:
    """把当前 ROOT 下的用户数据复制到指定位置，随后把存储根切过去。

    安全约定（迁移是不可逆风险点，全部按「不破坏数据」设计）：
      - 只复制、不删除（默认）：源位置数据原样保留，复制中途失败也不会丢数据；
      - delete_source=True 时，复制+切根成功后删除源位置整个目录（包含 _legacy，务必确认）；
      - 不覆盖：目标已有同名文件时跳过（避免用旧数据盖掉目标里的新数据），
        目标为空 = 完整迁移，目标已有数据 = 合并（目标优先）；
      - 拒绝同一位置 / 互相包含的目录（复制到自己内部会生成嵌套垃圾，包含关系还可能覆盖源文件）；
      - dry_run 只统计，不建目录、不写文件、不切换 ROOT、不删源（供确认弹窗预估文件数）。

    返回 {"source", "target", "copied", "skipped", "bytes", "dry_run", "switched", "source_deleted", "paths"}。
    """
    raw = (new_path or "").strip()
    if not raw:
        raise ValueError("目标位置不能为空")
    target = Path(raw).expanduser()
    if not target.is_absolute():
        target = _PROJECT_ROOT / target
    try:
        target = target.resolve()
    except OSError as e:
        raise ValueError(f"目标位置无法解析：{new_path}（{e}）")
    source = ROOT.resolve()

    if target == source:
        raise ValueError("目标位置与当前存储位置相同，无需迁移")
    if _is_within(target, source) or _is_within(source, target):
        raise ValueError("目标位置与当前存储位置互相包含，请选择独立目录")
    if not source.is_dir():
        raise ValueError(f"当前存储位置不存在：{source}")

    copied = skipped = total = 0
    with LOCK:
        if not dry_run:
            try:
                target.mkdir(parents=True, exist_ok=True)
                # 先探一次可写，避免复制到一半才发现没权限
                probe = target / f".migrate_probe_{os.getpid()}"
                probe.write_text("ok", encoding="utf-8")
                probe.unlink()
            except OSError as e:
                raise ValueError(f"目标位置不可写：{target}（{e}）")
        for fp, rel in _iter_data_files(source):
            dst = target / rel
            if dst.exists():
                skipped += 1
                continue
            copied += 1
            try:
                total += fp.stat().st_size
            except OSError:
                pass
            if dry_run:
                continue
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(fp, dst)
            except OSError as e:
                raise ValueError(f"复制失败：{fp} → {dst}（{e}）")

    result = {
        "source": str(source),
        "target": str(target),
        "copied": copied,
        "skipped": skipped,
        "bytes": total,
        "dry_run": dry_run,
        "switched": False,
        "source_deleted": False,
        "paths": get_store_paths(),
    }
    if dry_run:
        return result

    result["paths"] = set_root(str(target))   # 切根后 paths 指向新位置
    result["switched"] = True
    print(f"[store] 已迁移用户数据：{source} → {target}（复制 {copied} 个，跳过 {skipped} 个）")

    if delete_source:
        _delete_migrate_source(source)
        result["source_deleted"] = True

    return result


def _delete_migrate_source(source: Path) -> None:
    """迁移成功后删除源位置整个目录（含 _legacy）—— migrate_to 内部调用。"""
    delete_data_dir(str(source))


def delete_data_dir(path_str: str) -> dict:
    """删除一个已生效的用户数据目录（公开 API，供前端"迁移后删除源位置"调用）。

    安全检查：
      - 目录必须存在
      - 目录必须包含 settings.json 或 agents/ 子目录（防止误删系统目录）
      - 目录不能是当前 ROOT 或 ROOT 的父/子目录（防止误删正在使用的数据）

    返回 {"ok": True/False, "path": str, "reason": str}。
    """
    raw = (path_str or "").strip()
    if not raw:
        return {"ok": False, "path": "", "reason": "路径不能为空"}
    source = Path(raw).expanduser()
    try:
        source = source.resolve()
    except OSError as e:
        return {"ok": False, "path": str(source), "reason": f"无法解析路径：{e}"}

    if not source.exists():
        return {"ok": False, "path": str(source), "reason": "目录不存在"}
    if not source.is_dir():
        return {"ok": False, "path": str(source), "reason": "不是目录"}

    cur_root = ROOT.resolve()
    if source == cur_root:
        return {"ok": False, "path": str(source), "reason": "该目录正是当前使用的存储位置，不能删除"}
    if _is_within(source, cur_root) or _is_within(cur_root, source):
        return {"ok": False, "path": str(source), "reason": "目录与当前存储位置存在包含关系，安全兜底拒绝删除"}

    # 防误删保护：目录必须包含 settings.json 或 agents/（确认为我们的数据目录）
    if not (source / "settings.json").exists() and not (source / "agents").is_dir():
        return {"ok": False, "path": str(source), "reason": "未检测到数据目录特征（settings.json / agents），拒绝删除以防误删系统目录"}

    try:
        shutil.rmtree(source)
        print(f"[store] 已删除数据目录：{source}")
        return {"ok": True, "path": str(source), "reason": ""}
    except Exception as e:
        print(f"[store] 删除数据目录失败：{source}（{e}）")
        return {"ok": False, "path": str(source), "reason": str(e)}


def _count_skill_dirs() -> int:
    """统计已生效的自定义技能数量（AppData/skills/*/SKILL.md）。"""
    folder = ROOT / "skills"
    if not folder.exists():
        return 0
    return sum(1 for sub in folder.iterdir()
               if sub.is_dir() and not sub.name.startswith(("_", ".")) and (sub / "SKILL.md").is_file())


def _count_plugin_dirs() -> int:
    """统计已生效的自定义插件数量（AppData/plugins/*/manifest.yaml）。"""
    folder = ROOT / "plugins"
    if not folder.exists():
        return 0
    return sum(1 for sub in folder.iterdir()
               if sub.is_dir() and not sub.name.startswith(("_", ".")) and (sub / "manifest.yaml").is_file())


def _list_explorer_hwnds() -> list:
    """枚举当前所有可见的资源管理器窗口句柄（CabinetWClass / ExploreWClass）。"""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    # argtypes/restype 必须显式设置：不设置时 HWND 会按 32 位 C int 传递，64 位指针被截断
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [EnumWindowsProc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int

    hwnds: list = []

    @EnumWindowsProc
    def _cb(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(256)
            if user32.GetClassNameW(hwnd, buf, 256):
                if buf.value in ("CabinetWClass", "ExploreWClass"):
                    hwnds.append(hwnd)
        return True

    user32.EnumWindows(_cb, 0)
    return hwnds


def _raise_explorer_to_foreground(before: list) -> None:
    """把打开目录后新出现的资源管理器窗口拉到最前并置顶。

    Windows 有前台锁定：后台进程直接 SetForegroundWindow 会被拒绝，
    新窗口只会闪烁在任务栏。先模拟一次 Alt 按键重置空闲计时器，再置顶即可生效。"""
    if os.name != "nt":
        return
    import ctypes
    import time
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    new_hwnd = None
    for _ in range(15):
        time.sleep(0.1)
        candidates = [h for h in _list_explorer_hwnds() if h not in before]
        if candidates:
            new_hwnd = candidates[-1]
            break

    if new_hwnd is None:
        existing = _list_explorer_hwnds()
        if not existing:
            return
        new_hwnd = existing[-1]

    VK_MENU = 0x12
    KEYEVENTF_KEYUP = 0x0002
    user32.keybd_event(VK_MENU, 0, 0, 0)
    user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    SW_RESTORE = 9
    if user32.IsIconic(new_hwnd):
        user32.ShowWindow(new_hwnd, SW_RESTORE)
    user32.SetForegroundWindow(new_hwnd)


def open_folder(path: str) -> bool:
    """在资源管理器里打开指定目录；Windows 下尝试把窗口拉到最前。"""
    p = Path(path)
    if not p.exists():
        return False
    try:
        if os.name == "nt":
            before = _list_explorer_hwnds()
            os.startfile(str(p))  # type: ignore[attr-defined]
            _raise_explorer_to_foreground(before)
        elif sys.platform == "darwin":
            import subprocess
            subprocess.Popen(["open", str(p)])
        else:
            import subprocess
            subprocess.Popen(["xdg-open", str(p)])
        return True
    except Exception as e:
        print(f"[store] open_folder 失败：{e}")
        return False


def pick_folder(initial: str = "", title: str = "选择数据存储位置") -> str:
    """弹出系统文件夹选择对话框，返回所选绝对路径（取消则返回空串）。

    title 可自定义对话框标题；initial 若为空或不是已存在目录则忽略，避免 tkinter 报错。
    """
    try:
        import tkinter as tk
        from tkinter import filedialog
        initialdir = initial if initial and Path(initial).is_dir() else None
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        root.update()
        selected = filedialog.askdirectory(initialdir=initialdir, title=title)
        root.destroy()
        return selected or ""
    except Exception as e:
        print(f"[store] pick_folder 失败：{e}")
        return ""


import sys

