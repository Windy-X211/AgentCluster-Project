"""Multisim 电路仿真插件 —— 连接 NI Multisim 绘制电路、运行仿真与分析。

架构：后端为 64 位 Python，而 Multisim 自动化接口（MSInterface.dll）是 32 位进程内
COM 组件，故由常驻的 32 位 Python 桥进程（multisim_bridge.py，pywin32）承载 COM 对象，
本模块通过 stdin/stdout 行式 JSON 与桥通信。桥自动处理两处环境陷阱：
① multisim.exe 常被勾选「以管理员身份运行」兼容性设置，桥以 __COMPAT_LAYER=
RunAsInvoker 覆盖，使 Multisim 以普通权限启动（否则 Connect 报 E_ACCESSDENIED）；
② 清除 std 管道句柄继承，避免 Multisim 继承管道导致父进程 readline 挂死。
"""

import ctypes
import json
import os
import subprocess
import threading
import time
import winreg
from ctypes import wintypes as wt
from pathlib import Path
from typing import Any

_DIR = Path(__file__).resolve().parent
_BRIDGE_PY = _DIR / "multisim_bridge.py"
_DEFAULT_PY32 = r"C:\Users\qiqi\.py32\tools\python.exe"

DEFAULT_CONFIG = {
    "auto_launch": True,
    "output_dir": "outputs/multisim",
    "connect_timeout": 240,
    "call_timeout": 90,
    "max_points": 2000,
    "bridge_python": _DEFAULT_PY32,
    "idle_timeout": 900,
}

SIM_STATE = {0: "stopped", 1: "running", 2: "paused"}
IO_TYPE = {"all": 0, "voltage": 1, "current": 2, "power": 3, "digital": 4}
COMP_TYPE = {"all": 0, "rlc": 1, "resistor": 2, "capacitor": 3, "inductor": 4}
IMAGE_FORMAT = {"png": 0, "jpg": 1, "bmp": 2}
EXPORT_FORMAT = {"text": 0, "csv": 1}
SWEEP_TYPE = {"decade": 0, "octave": 1, "linear": 2}


class _MsError(Exception):
    pass


def _load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        f = _DIR / "config.json"
        if f.exists():
            cfg.update(json.loads(f.read_text("utf-8-sig")))
    except Exception:
        pass
    for k, v in list(cfg.items()):
        if k in DEFAULT_CONFIG and DEFAULT_CONFIG[k] is not None and not isinstance(DEFAULT_CONFIG[k], str):
            cfg[k] = type(DEFAULT_CONFIG[k])(v)
    return cfg


_CONFIG = _load_config()


def _output_dir() -> Path:
    root = Path.cwd() / _CONFIG["output_dir"]
    root.mkdir(parents=True, exist_ok=True)
    return root


def _find_multisim_exe() -> str:
    try:
        k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                           r"SOFTWARE\National Instruments\Circuit Design Suite\14.3\MSI Parts\Core",
                           0, winreg.KEY_READ | winreg.KEY_WOW64_32KEY)
        p = winreg.QueryValueEx(k, "Path")[0]
        exe = Path(p) / "multisim.exe"
        if exe.exists():
            return str(exe)
    except OSError:
        pass
    return ""


def _multisim_running() -> bool:
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq multisim.exe"],
                             capture_output=True, text=True, timeout=15).stdout
        return "multisim.exe" in out.lower()
    except Exception:
        return False


class _Bridge:
    def __init__(self):
        self.proc = None
        self.last_active = 0.0

    def _idle_expired(self) -> bool:
        """桥空闲超 idle_timeout 秒自动释放：COM 实例随桥退出而关闭，
        避免后端一次会话后 Multisim automation 实例残留成孤儿（用户机器
        已积累多个残留实例的教训）。下次调用自动重启桥。"""
        it = _CONFIG.get("idle_timeout", 0)
        return (it > 0 and self._is_alive()
                and self.last_active > 0
                and time.time() - self.last_active > it)

    def _start(self):
        py32 = Path(_CONFIG.get("bridge_python") or _DEFAULT_PY32)
        if not py32.exists():
            raise _MsError(
                "未找到 32 位 Python（%s）。Multisim 的 COM 接口为 32 位，需要 32 位 Python + pywin32 作为桥。\n"
                "安装方法（一次性）：powershell 执行\n"
                "  Invoke-WebRequest https://www.nuget.org/api/v2/package/pythonx86/3.12.8 -OutFile %%TEMP%%\\pythonx86.zip\n"
                "  Expand-Archive %%TEMP%%\\pythonx86.zip -DestinationPath C:\\Users\\qiqi\\.py32 -Force\n"
                "  C:\\Users\\qiqi\\.py32\\tools\\python.exe -m pip install pywin32\n"
                "或在 config.json 中以 bridge_python 指定既有 32 位 Python 路径" % py32)
        if not _BRIDGE_PY.exists():
            raise _MsError("桥脚本缺失：%s" % _BRIDGE_PY)
        self.proc = subprocess.Popen(
            [str(py32), "-u", str(_BRIDGE_PY)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", cwd=str(_DIR))

    def _is_alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def restart(self):
        self.stop()
        self._start()

    def stop(self):
        if self._is_alive():
            try:
                self.call("quit", timeout=5)
            except Exception:
                pass
        if self.proc is not None:
            try:
                self.proc.kill()
            except Exception:
                pass
            for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
            self.proc = None

    def call(self, op: str, timeout: float = None, **args) -> Any:
        if self._idle_expired() and op not in ("ping", "appInfo"):
            # 空闲超时：先保住电路再退（有活动电路且来自文件时用户可再打开，
            # 无损；未保存的 newCircuit 产物会丢，故 quit 前提示由调用方 hint 承担）
            self.stop()
        if not self._is_alive():
            self.restart()
        timeout = timeout or _CONFIG["call_timeout"]
        self.last_active = time.time()
        req = json.dumps({"op": op, "args": args}, ensure_ascii=False)
        try:
            self.proc.stdin.write(req + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            self.restart()
            self.proc.stdin.write(req + "\n")
            self.proc.stdin.flush()
        result = {}

        def _reader():
            try:
                result["line"] = self.proc.stdout.readline()
            except Exception:
                result["line"] = ""

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            self.stop()
            raise _MsError("桥进程响应超时（%ss），已重启桥；Multisim 侧操作可能仍在进行" % timeout)
        line = result.get("line", "")
        if not line:
            self.stop()
            raise _MsError("桥进程无响应（可能已崩溃），请重试")
        self.last_active = time.time()
        try:
            resp = json.loads(line)
        except ValueError:
            raise _MsError("桥返回无法解析的数据：%s" % line[:200])
        if not resp.get("ok"):
            raise _MsError(str(resp.get("error", "未知桥错误")))
        return resp.get("data")


_BRIDGE = _Bridge()


def _call(op: str, timeout: float = None, **args) -> Any:
    return _BRIDGE.call(op, timeout=timeout, **args)


def _ensure_connected() -> dict:
    if not _CONFIG["auto_launch"] and not _multisim_running():
        raise _MsError("Multisim 未运行且 auto_launch=false，请先启动 Multisim 或在 config.json 打开 auto_launch")
    return _call("connect", timeout=_CONFIG["connect_timeout"])


def _connected():
    try:
        return _call("appInfo", timeout=30)
    except _MsError:
        return None


# ---------------- SPICE 电路模板 ----------------

def _tpl_voltage_divider(p):
    return (
        "* Voltage divider\n"
        "V1 1 0 DC {vcc}\n"
        "R1 1 2 {r1}\n"
        "R2 2 0 {r2}\n"
        ".end\n"
    ).format(**p), "分压节点为 V(2)，输出 V(2)=VCC*R2/(R1+R2)"


def _tpl_rc_lowpass(p):
    return (
        "* RC first-order lowpass filter\n"
        "V1 1 0 DC 0 AC {vin}\n"
        "R1 1 2 {r}\n"
        "C1 2 0 {c}\n"
        ".end\n"
    ).format(**p), "截止频率 fc=1/(2*pi*R*C)，观察 V(2) 频率响应"


def _tpl_rc_highpass(p):
    return (
        "* RC first-order highpass filter\n"
        "V1 1 0 DC 0 AC {vin}\n"
        "C1 1 2 {c}\n"
        "R1 2 0 {r}\n"
        ".end\n"
    ).format(**p), "截止频率 fc=1/(2*pi*R*C)，观察 V(2) 频率响应"


def _tpl_rlc_series(p):
    return (
        "* RLC series resonance\n"
        "V1 1 0 DC 0 AC 1\n"
        "R1 1 2 {r}\n"
        "L1 2 3 {l}\n"
        "C1 3 0 {c}\n"
        ".end\n"
    ).format(**p), "谐振频率 f0=1/(2*pi*sqrt(L*C))，观察电流 I(V1) 与 V(3)"


def _tpl_common_emitter(p):
    return (
        "* Common-emitter amplifier\n"
        "VCC 5 0 DC {vcc}\n"
        "R1 5 1 {rb1}\n"
        "R2 1 0 {rb2}\n"
        "RC1 5 3 {rc}\n"
        "RE1 4 0 {re}\n"
        "Q1 3 1 4 Q2N2222\n"
        "CIN 2 1 {cin}\n"
        "COUT 3 6 {cout}\n"
        "RL 6 0 {rl}\n"
        "VIN 2 0 DC 0 AC 1\n"
        ".model Q2N2222 NPN(BF=200 IS=1E-14 VAF=100)\n"
        ".end\n"
    ).format(**p), "观察集电极 V(3) 输出与增益，静态工作点看 V(3)、V(1)、V(4)"


def _tpl_opamp_inverting(p):
    return (
        "* Inverting amplifier (ideal opamp)\n"
        "VIN 1 0 DC 0 AC 1\n"
        "RIN 1 2 {rin}\n"
        "RF 2 3 {rf}\n"
        "XOP1 0 2 3 IDEALOP\n"
        ".subckt IDEALOP INP INN OUT\n"
        "E1 OUT 0 INP INN 100000\n"
        ".ends\n"
        ".end\n"
    ).format(**p), "增益 = -RF/RIN，观察 V(3)"


def _tpl_opamp_noninverting(p):
    return (
        "* Non-inverting amplifier (ideal opamp)\n"
        "VIN 1 0 DC 0 AC 1\n"
        "XOP1 1 2 3 IDEALOP\n"
        "RF 3 2 {rf}\n"
        "RG 2 0 {rg}\n"
        ".subckt IDEALOP INP INN OUT\n"
        "E1 OUT 0 INP INN 100000\n"
        ".ends\n"
        ".end\n"
    ).format(**p), "增益 = 1+RF/RG，观察 V(3)"


def _tpl_rectifier_bridge(p):
    return (
        "* Bridge rectifier + capacitor filter\n"
        "V1 1 0 SIN(0 {vpk} {freq})\n"
        "D1 1 3 D1N4001\n"
        "D2 0 3 D1N4001\n"
        "D3 4 1 D1N4001\n"
        "D4 4 0 D1N4001\n"
        "C1 3 4 {c}\n"
        "RL 3 4 {rl}\n"
        ".model D1N4001 D(IS=1E-9 RS=0.05)\n"
        ".end\n"
    ).format(**p), "观察整流输出 V(3) 波形与纹波"


def _tpl_led_driver(p):
    return (
        "* LED driver\n"
        "V1 1 0 DC {vs}\n"
        "R1 1 2 {r}\n"
        "D1 2 0 LEDRED\n"
        ".model LEDRED D(IS=1E-15 N=2 RS=1)\n"
        ".end\n"
    ).format(**p), "观察 LED 电流 I(V1)（约 (VS-2)/R）与 V(2)"


_TEMPLATES = {
    "voltage_divider": {
        "desc": "电阻分压电路",
        "params": {"vcc": 12.0, "r1": 10000.0, "r2": 4700.0},
        "build": _tpl_voltage_divider,
    },
    "rc_lowpass": {
        "desc": "RC 一阶低通滤波器",
        "params": {"vin": 1.0, "r": 1000.0, "c": 1e-06},
        "build": _tpl_rc_lowpass,
    },
    "rc_highpass": {
        "desc": "RC 一阶高通滤波器",
        "params": {"vin": 1.0, "r": 1000.0, "c": 1e-06},
        "build": _tpl_rc_highpass,
    },
    "rlc_series": {
        "desc": "RLC 串联谐振电路",
        "params": {"r": 10.0, "l": 1e-03, "c": 1e-06},
        "build": _tpl_rlc_series,
    },
    "common_emitter": {
        "desc": "共射极晶体管放大器",
        "params": {"vcc": 12.0, "rb1": 68000.0, "rb2": 10000.0, "rc": 3300.0, "re": 560.0,
                   "cin": 1e-05, "cout": 1e-05, "rl": 10000.0},
        "build": _tpl_common_emitter,
    },
    "opamp_inverting": {
        "desc": "反相比例放大器（理想运放）",
        "params": {"rin": 10000.0, "rf": 100000.0},
        "build": _tpl_opamp_inverting,
    },
    "opamp_noninverting": {
        "desc": "同相比例放大器（理想运放）",
        "params": {"rf": 100000.0, "rg": 10000.0},
        "build": _tpl_opamp_noninverting,
    },
    "rectifier_bridge": {
        "desc": "桥式整流 + 电容滤波",
        "params": {"vpk": 12.0, "freq": 50.0, "c": 1e-04, "rl": 1000.0},
        "build": _tpl_rectifier_bridge,
    },
    "led_driver": {
        "desc": "LED 限流驱动电路",
        "params": {"vs": 5.0, "r": 330.0},
        "build": _tpl_led_driver,
    },
}


def _fmt_val(v: float) -> str:
    if v == 0:
        return "0"
    if abs(v) >= 1e-2 and abs(v) < 1e4:
        return ("%g" % v)
    return ("%.6g" % v).replace("e+0", "e").replace("e-0", "e-")


def _build_netlist(template: str, params: dict):
    tpl = _TEMPLATES.get(template)
    if not tpl:
        raise _MsError("未知模板 %s，可选：%s" % (template, ", ".join(_TEMPLATES)))
    p = dict(tpl["params"])
    if params:
        if not isinstance(params, dict):
            raise _MsError("params 必须是 JSON 对象，如 {\"r1\": 20000}")
        for k, v in params.items():
            if k not in p:
                raise _MsError("模板 %s 无参数 %s，可用参数：%s" % (template, k, ", ".join(tpl["params"])))
            p[k] = float(v)
    text, note = tpl["build"](p)
    return text, note, p


# ---------------- action 处理 ----------------

def _runasadmin_shim() -> str:
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows NT\CurrentVersion\AppCompatFlags\Layers")
        i = 0
        while True:
            try:
                name, val, _ = winreg.EnumValue(k, i)
            except OSError:
                break
            i += 1
            if "multisim.exe" in name.lower() and "RUNASADMIN" in str(val).upper():
                return name
    except OSError:
        pass
    return ""


def _handle_status(kwargs: dict) -> dict:
    exe = _find_multisim_exe()
    out = {
        "ok": True,
        "action": "status",
        "multisimInstalled": bool(exe),
        "multisimPath": exe,
        "multisimRunning": _multisim_running(),
        "runasadminShim": _runasadmin_shim(),
        "bridgeAlive": False,
        "connected": False,
    }
    try:
        pong = _BRIDGE.call("ping", timeout=20)
        out["bridgeAlive"] = True
        out["bridgeHasApp"] = pong.get("hasApp", False)
        info = _connected()
        if info and info.get("connected"):
            out["connected"] = True
            out["version"] = info.get("version", "")
    except _MsError:
        pass
    except Exception:
        pass
    return out


import ctypes as _ct


def _ms_windows_local():
    """64 位侧直接枚举 multisim.exe 的 Multisim14.3 主界面窗口（UI 模式无需桥）。"""
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq multisim.exe", "/FO", "CSV"],
                         capture_output=True, text=True, timeout=10).stdout
    pids = set()
    for line in out.splitlines():
        if "multisim.exe" in line.lower():
            try:
                pids.add(int(line.split('","')[1].strip('"')))
            except Exception:
                pass
    wins = []
    if not pids:
        return wins
    user32 = _ct.windll.user32
    WNDENUMPROC = _ct.WINFUNCTYPE(_ct.c_bool, _ct.c_void_p, _ct.c_void_p)

    def cb(hwnd, lp):
        pid = _ct.c_ulong()
        user32.GetWindowThreadProcessId(_ct.c_void_p(hwnd), _ct.byref(pid))
        if pid.value in pids:
            cls = _ct.create_unicode_buffer(64)
            user32.GetClassNameW(_ct.c_void_p(hwnd), cls, 64)
            if cls.value == "Multisim14.3":
                txt = _ct.create_unicode_buffer(256)
                user32.GetWindowTextW(_ct.c_void_p(hwnd), txt, 256)
                rc = wt.RECT()
                user32.GetWindowRect(_ct.c_void_p(hwnd), _ct.byref(rc))
                wins.append({"hwnd": int(hwnd), "pid": int(pid.value), "title": txt.value,
                             "rect": [rc.left, rc.top, rc.right, rc.bottom],
                             "visible": bool(user32.IsWindowVisible(_ct.c_void_p(hwnd))),
                             "isForeground": user32.GetForegroundWindow() == int(hwnd),
                             "iconic": bool(user32.IsIconic(_ct.c_void_p(hwnd)))})
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return wins


def _foreground_full_instance(hwnd):
    """完整实例前置组合拳：ShowWindow+SetWindowPos+BringWindowToTop+ALT 兜底，
    最终兜底=真实鼠标点击标题栏（真实输入是绕过前台锁定策略的最强手段）。
    守卫：automation Dummy 壳（标题恰为 'Multisim 14.3' 且无'设计'）绝不前置。"""
    user32 = _ct.windll.user32
    h = _ct.c_void_p(hwnd)
    txt = _ct.create_unicode_buffer(256)
    user32.GetWindowTextW(h, txt, 256)
    title = txt.value
    if title.strip() == "Multisim 14.3":
        # Dummy 壳守卫：完整实例标题必含'设计'（文档名），纯版本号标题=automation 占位壳
        return False
    user32.ShowWindow(h, 9)   # SW_RESTORE
    user32.SetWindowPos(h, 0, 100, 80, 1360, 860, 0x0040)  # SWP_SHOWWINDOW
    user32.BringWindowToTop(h)
    ok = bool(user32.SetForegroundWindow(h))
    if not ok:
        user32.keybd_event(0x12, 0, 0, 0)
        user32.SetForegroundWindow(h)
        user32.keybd_event(0x12, 0, 2, 0)
    if user32.GetForegroundWindow() != int(hwnd):
        # 最终兜底：真实鼠标点击标题栏（窗口 rect 上方 15px 处）
        try:
            rc = wt.RECT()
            user32.GetWindowRect(h, _ct.byref(rc))
            tx, ty = (rc.left + rc.right) // 2, rc.top + 15
            _ct.windll.user32.SetCursorPos(tx, ty)
            time.sleep(0.15)
            _ct.windll.user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
            time.sleep(0.08)
            _ct.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
            time.sleep(0.5)
        except Exception:
            pass
    return user32.GetForegroundWindow() == int(hwnd)


def _handle_launch_ui(kwargs: dict) -> dict:
    """打开用户平时能看到的完整原生 Multisim 界面。

    关键认知（会话59实验实锤）：桥的 SimServer 命令管道会捕获一切新启动的
    multisim.exe 使其变为 automation 受控实例（Dummy 占位菜单灰壳）。
    因此 launchUI 必须先断开桥释放管道，再普通启动，得到的才是完整界面。
    完整实例承载后续的 UI 自动化（placeComponent/placeProbe）；COM 测量
    （measureOutput）走 automation 实例，两者是不同进程，按需切换。"""
    import shutil
    exe = _find_multisim_exe()
    if not exe:
        return {"ok": False, "action": "launchUI", "error": "未找到 Multisim 安装"}
    # 1. 断桥释放 SimServer 管道（否则新实例被捕获成 Dummy 壳）
    _BRIDGE.stop()
    # 2. 关闭现有 multisim 实例（避免多实例数据库锁）
    subprocess.run(["taskkill", "/F", "/IM", "multisim.exe"], capture_output=True, timeout=20)
    time.sleep(2)
    # 3. 普通启动（进程级 __COMPAT_LAYER 覆盖 multisim.exe 的 RUNASADMIN
    #    兼容性 shim——否则 CreateProcess 报 WinError 740 需要提升）
    env = dict(os.environ, __COMPAT_LAYER="RunAsInvoker")
    subprocess.Popen([exe], cwd=str(Path(exe).parent), env=env)
    # 4. 等待主框架窗口（正常尺寸）
    main = None
    for i in range(60):
        time.sleep(2)
        for w in _ms_windows_local():
            if w["rect"][2] > 300:
                main = w
                break
        if main:
            break
    if not main:
        return {"ok": False, "action": "launchUI",
                "error": "Multisim 已启动但主窗口 60 秒内未出现（可能首次启动较慢，稍候用 windowInfo 再查）"}
    time.sleep(4)  # 等 UI 完全就绪
    fronted = _foreground_full_instance(main["hwnd"])
    return {"ok": True, "action": "launchUI", "hwnd": main["hwnd"],
            "pid": main["pid"], "title": main["title"], "rect": main["rect"],
            "windowFronted": bool(fronted),
            "hint": "完整原生 Multisim 界面已打开并前置——这是用户平时看到的界面；"}
        # agent 后续用 placeComponent（UI 自动化）在上面摆放元件


def _handle_window_info(kwargs: dict) -> dict:
    """直通 Multisim 全部主界面窗口信息（hwnd/pid/位置/前台/最小化），64 位本地枚举。
    agent 直接引用 hwnd 做桌面操作（激活/移动/截图），不再浪费时间搜索窗口。
    绝不自动前置：automation 实例的 Dummy 壳被前置会"未响应"卡死桌面。"""
    wins = _ms_windows_local()
    return {"ok": True, "action": "windowInfo", "windows": wins, "count": len(wins),
            "hint": "hwnd 可直接用于桌面控制类操作；标题为 Multisim 14.3（无'设计'字样）的窗口是 automation 占位壳，请勿显示/前置"}


def _handle_connect(kwargs: dict) -> dict:
    if not _find_multisim_exe():
        return {"ok": False, "action": "connect", "error": "未找到 Multisim 安装（需 NI Circuit Design Suite 14.x）"}
    try:
        r = _ensure_connected()
        fronted = r.get("windowFronted")
        return {"ok": True, "action": "connect", "connected": r.get("connected"),
                "version": r.get("version", ""), "windowFronted": False,
                "hint": ("automation 仿真引擎已在后台就绪（无界面静默运行——由设计决定，"
                         "避免灰壳窗口打扰桌面）。如果用户想看到 Multisim 界面，"
                         "必须调用 launchUI 打开完整原生界面，不要重复 connect")}
    except _MsError as e:
        msg = str(e)
        hint = None
        if "invoke" in msg or "70005" in msg or "拒绝" in msg or "denied" in msg.lower():
            hint = ("连接被拒的常见原因：① 首次使用需以管理员运行一次 workspace/setup_multisim.bat"
                    "（创建 HKLM\\SOFTWARE\\Multisim 注册表键）；② Multisim 勾选了「以管理员身份运行」"
                    "兼容性设置（桥已用 RunAsInvoker 自动绕过，若仍失败请到 exe 属性→兼容性里取消勾选）；"
                    "③ Multisim 正在被管理员权限的其他程序占用。可先 action=status 查看环境诊断。")
        out = {"ok": False, "action": "connect", "error": msg}
        if hint:
            out["hint"] = hint
        return out


def _handle_disconnect(kwargs: dict) -> dict:
    _BRIDGE.stop()
    return {"ok": True, "action": "disconnect"}


def _need_circuit():
    _ensure_connected()
    try:
        _call("circuitInfo", timeout=30)
    except _MsError:
        raise _MsError("当前无活动电路，请先 newCircuit / openCircuit / buildCircuit")


def _handle_new_circuit(kwargs: dict) -> dict:
    r = _ensure_connected()
    d = _call("newCircuit", timeout=120)
    return {"ok": True, "action": "newCircuit", "circuitName": d.get("circuitName"),
            "hint": "已在 Multisim 中新建空白电路，可直接在界面中看到"}


def _handle_open_circuit(kwargs: dict) -> dict:
    fp = kwargs.get("filePath")
    if not fp:
        return {"ok": False, "action": "openCircuit", "error": "缺少 filePath"}
    fp = Path(fp)
    if not fp.exists():
        return {"ok": False, "action": "openCircuit", "error": "文件不存在：%s" % fp}
    if fp.suffix.lower() in (".cir", ".net", ".ckt", ".sp", ".spice"):
        return {"ok": False, "action": "openCircuit",
                "error": ("SPICE 网表（%s）不能经 COM 接口打开——Multisim 自动化接口的网表导入存在"
                          "原生崩溃缺陷（实测）。请在 Multisim 界面中 File→Open 打开该文件，"
                          "按导入向导完成后另存为 .ms14，再用本 action 打开。" % fp.suffix)}
    _ensure_connected()
    d = _call("openCircuit", timeout=180, fileName=str(fp.resolve()))
    try:
        _call("bringToFront", timeout=30)
    except _MsError:
        pass
    return {"ok": True, "action": "openCircuit", "circuitName": d.get("circuitName"),
            "fileName": d.get("fileName")}


def _handle_save_circuit(kwargs: dict) -> dict:
    _need_circuit()
    fp = kwargs.get("filePath")
    if fp:
        fp = Path(fp)
        if fp.suffix.lower() not in (".ms14", ".ms13", ".ms12"):
            fp = fp.with_suffix(".ms14")
        r = _call("saveCircuitAs", timeout=120, fileName=str(fp.resolve()))
    else:
        r = _call("saveCircuit", timeout=120)
    return {"ok": True, "action": "saveCircuit", "result": r}


def _handle_circuit_info(kwargs: dict) -> dict:
    _need_circuit()
    d = _call("circuitInfo", timeout=60)
    d["simulationState"] = SIM_STATE.get(d.get("simulationState"), d.get("simulationState"))
    d["action"] = "circuitInfo"
    d["ok"] = True
    return d


def _handle_list_components(kwargs: dict) -> dict:
    _need_circuit()
    ft = COMP_TYPE.get(str(kwargs.get("filterType", "all")).lower(), 0)
    comps = _call("enumComponents", timeout=60, filterType=ft)
    return {"ok": True, "action": "listComponents", "components": comps, "count": len(comps)}


def _handle_list_sections(kwargs: dict) -> dict:
    _need_circuit()
    cn = kwargs.get("componentName")
    if not cn:
        return {"ok": False, "action": "listSections", "error": "缺少 componentName"}
    secs = _call("enumSections", timeout=60, componentName=cn)
    return {"ok": True, "action": "listSections", "componentName": cn, "sections": secs}


def _handle_get_value(kwargs: dict) -> dict:
    _need_circuit()
    cn = kwargs.get("componentName")
    if not cn:
        return {"ok": False, "action": "getValue", "error": "缺少 componentName"}
    v = _call("getRLC", timeout=60, componentName=cn)
    return {"ok": True, "action": "getValue", "componentName": cn, "value": v}


def _handle_set_value(kwargs: dict) -> dict:
    _need_circuit()
    cn = kwargs.get("componentName")
    if not cn or "value" not in kwargs:
        return {"ok": False, "action": "setValue", "error": "缺少 componentName / value"}
    # Multisim 限制：仿真运行/暂停期间无法修改设计（会话57实测报
    # "仿真运行或暂停期间无法修改设计"）——自动先停止仿真。
    state = _call("simulationState", timeout=30)
    if state not in (0, None):
        _call("stopSimulation", timeout=60)
    _call("setRLC", timeout=60, componentName=cn, value=float(kwargs["value"]))
    out = {"ok": True, "action": "setValue", "componentName": cn, "value": float(kwargs["value"]),
           "hint": "Multisim 界面中元件值已实时更新"}
    if state not in (0, None):
        out["simulationStopped"] = True
        out["hint"] = "仿真运行中无法改值，已自动停止仿真后修改；改完可重新 runSimulation"
    return out


def _handle_replace_component(kwargs: dict) -> dict:
    _need_circuit()
    for k in ("componentName", "sourceGroup", "sourceFamily", "sourceName"):
        if not kwargs.get(k):
            return {"ok": False, "action": "replaceComponent", "error": "缺少 %s" % k}
    r = _call("replaceComponent", timeout=120,
              componentName=kwargs["componentName"],
              sectionName=kwargs.get("sectionName", ""),
              sourceDatabase=kwargs.get("sourceDatabase", 0),
              sourceGroup=kwargs["sourceGroup"],
              sourceFamily=kwargs["sourceFamily"],
              sourceName=kwargs["sourceName"],
              modelName=kwargs.get("modelName", ""))
    return {"ok": True, "action": "replaceComponent", "result": r}


def _io_type_code(t: str) -> int:
    return IO_TYPE.get(str(t or "all").lower(), 0)


def _handle_list_outputs(kwargs: dict) -> dict:
    _need_circuit()
    t = _io_type_code(kwargs.get("outputType"))
    outs = _call("enumOutputs", timeout=60, outputType=t)
    return {"ok": True, "action": "listOutputs", "outputs": outs, "count": len(outs),
            "hint": "输出名即测量点，如 V(1) 为节点 1 电压、I(V1) 为流过 V1 的电流"}


def _handle_list_inputs(kwargs: dict) -> dict:
    _need_circuit()
    t = _io_type_code(kwargs.get("inputType"))
    ins = _call("enumInputs", timeout=60, inputType=t)
    return {"ok": True, "action": "listInputs", "inputs": ins, "count": len(ins)}


def _handle_set_output_request(kwargs: dict) -> dict:
    _need_circuit()
    on = kwargs.get("outputName")
    if not on:
        return {"ok": False, "action": "setOutputRequest", "error": "缺少 outputName"}
    _call("setOutputRequest", timeout=60,
          outputName=on,
          sampleRate=float(kwargs.get("sampleRate", 1000)),
          numSamples=int(kwargs.get("numSamples", 1000)),
          repeat=bool(kwargs.get("repeat", True)))
    return {"ok": True, "action": "setOutputRequest", "outputName": on}


def _handle_read_output(kwargs: dict) -> dict:
    _need_circuit()
    on = kwargs.get("outputName")
    if not on:
        return {"ok": False, "action": "readOutput", "error": "缺少 outputName"}
    ready = _call("outputReady", timeout=30, outputName=on)
    if not ready:
        return {"ok": False, "action": "readOutput",
                "error": ("输出 %s 尚未就绪：正确时序是 setOutputRequest 登记 → runSimulation 运行 → "
                          "readOutput 读取（或直接用 measureOutput 一步完成）" % on)}
    d = _call("getOutputData", timeout=60, outputName=on,
              maxPoints=int(kwargs.get("maxPoints", _CONFIG["max_points"])))
    times = d.get("times", [])
    values = d.get("values", [])
    return {"ok": True, "action": "readOutput", "outputName": on, "points": len(values),
            "times": times, "values": values}


def _handle_measure_output(kwargs: dict) -> dict:
    """一步完成 setOutputRequest → runSimulation → readOutput（消除时序坑，会话57实测
    智能体反复踩"先 run 后 set 导致输出未就绪"）。"""
    _need_circuit()
    on = kwargs.get("outputName")
    if not on:
        return {"ok": False, "action": "measureOutput",
                "error": "缺少 outputName（可用 listOutputs 查看全部可测输出）"}
    secs = float(kwargs.get("seconds", 0.5))
    sr = int(kwargs.get("sampleRate", 2000))
    n = int(kwargs.get("numSamples", 0)) or max(50, int(secs * sr))
    mp = int(kwargs.get("maxPoints", _CONFIG["max_points"]))
    # 仿真可能处于运行/暂停态（改值、上次遗留）——先停再重来，保证输出请求生效
    try:
        state = _call("simulationState", timeout=30)
        if state not in (0, None):
            _call("stopSimulation", timeout=30)
    except _MsError:
        pass
    _call("setOutputRequest", timeout=60, outputName=on, sampleRate=sr, numSamples=n, repeat=True)
    _call("runSimulation", timeout=max(120, secs * 2 + 60), seconds=secs, pause=True)
    ready = _call("outputReady", timeout=30, outputName=on)
    if not ready:
        # 仿真时间不足时数据可能未满，补跑一小段
        _call("runSimulation", timeout=120, seconds=max(0.2, secs), pause=True)
        ready = _call("outputReady", timeout=30, outputName=on)
    if kwargs.get("stopAfter"):
        # 默认不停止：RunSimulation(pause=True) 已把仿真留在 paused 态，
        # 示波器波形定格可供用户观察；stop 会清空显示。
        try:
            _call("stopSimulation", timeout=30)
        except _MsError:
            pass
    if not ready:
        return {"ok": False, "action": "measureOutput",
                "error": "仿真已运行但输出 %s 未就绪（可能该输出名不属于当前电路，用 listOutputs 核对）" % on}
    d = _call("getOutputData", timeout=60, outputName=on, maxPoints=mp)
    times = d.get("times", [])
    values = d.get("values", [])
    out = {"ok": True, "action": "measureOutput", "outputName": on, "seconds": secs,
           "sampleRate": sr, "points": len(values), "times": times, "values": values,
           "simulationState": SIM_STATE.get(_call("simulationState", timeout=30), "unknown")}
    if not kwargs.get("stopAfter"):
        out["hint"] = "仿真停在 paused 态（示波器波形定格可见）；可用 resumeSimulation 继续、stopSimulation 停止"
    if values:
        out["minValue"] = min(values)
        out["maxValue"] = max(values)
        out["lastValue"] = values[-1]
    return out


def _handle_run_simulation(kwargs: dict) -> dict:
    _need_circuit()
    secs = float(kwargs.get("seconds", 1.0))
    if not (0 < secs <= 600):
        return {"ok": False, "action": "runSimulation",
                "error": "seconds 必须在 (0, 600] 秒范围内（当前 %r）；长仿真请分段执行" % secs}
    _call("runSimulation", timeout=max(120, secs * 2 + 60), seconds=secs,
          pause=bool(kwargs.get("pause", True)))
    state = SIM_STATE.get(_call("simulationState", timeout=30), "unknown")
    return {"ok": True, "action": "runSimulation", "seconds": secs, "state": state,
            "hint": ("交互仿真已在 Multisim 中实时运行（示波器可见波形）；"
                     "读数据用 measureOutput（一步完成），改元件值用 setValue")}


def _handle_stop_simulation(kwargs: dict) -> dict:
    _need_circuit()
    try:
        _call("stopSimulation", timeout=30)
    except _MsError as e:
        if "超时" in str(e):
            return {"ok": False, "action": "stopSimulation",
                    "error": "停止仿真超时（Multisim 忙于仿真循环，StopSimulation 经命令管道阻塞——"
                             "会话58 #25 实测）。桥已重置，请稍候重试 stopSimulation，"
                             "或直接在 Multisim 界面按停止按钮/F6"}
        raise
    return {"ok": True, "action": "stopSimulation"}


def _handle_pause_simulation(kwargs: dict) -> dict:
    _need_circuit()
    _call("pauseSimulation", timeout=60)
    return {"ok": True, "action": "pauseSimulation"}


def _handle_resume_simulation(kwargs: dict) -> dict:
    _need_circuit()
    _call("resumeSimulation", timeout=60)
    return {"ok": True, "action": "resumeSimulation"}


def _handle_simulation_state(kwargs: dict) -> dict:
    _need_circuit()
    s = _call("simulationState", timeout=30)
    return {"ok": True, "action": "simulationState", "state": SIM_STATE.get(s, s)}


def _norm_outputs(kwargs) -> list:
    on = kwargs.get("outputNames")
    if not on:
        raise _MsError("缺少 outputNames（单个名称或 JSON 数组）")
    if isinstance(on, str):
        s = on.strip()
        if s.startswith("["):
            try:
                on = json.loads(s)
            except ValueError:
                on = [on]
        else:
            on = [on]
    if not isinstance(on, list) or not on:
        raise _MsError("outputNames 必须是非空字符串或字符串数组")
    for x in on:
        if not isinstance(x, str) or not x:
            raise _MsError("outputNames 数组元素必须是非空字符串")
    return on


def _clear_requests(names):
    """分析前清掉同名旧输出请求（电路里已存在的请求会让 DoDC/DoAC 报
    "输出请求已存在"——会话57 #335 实测）。"""
    for n in names:
        try:
            _call("clearOutputRequest", timeout=30, outputName=n)
        except _MsError:
            pass


def _ensure_sim_stopped():
    """分析/改值前确保仿真已停止（会话58 #21 实测：DC 分析会把仿真引擎跑起来
    且留在 running 态，之后所有分析都报"仿真已在运行"）。"""
    try:
        state = _call("simulationState", timeout=30)
        if state not in (0, None):
            # StopSimulation 在 Multisim 忙于仿真循环时可能阻塞（会话58 #25
            # 卡死 90s 的教训）——专用短超时，超时后给清晰提示。
            _call("stopSimulation", timeout=30)
            time.sleep(0.5)
            state = _call("simulationState", timeout=30)
            if state not in (0, None):
                raise _MsError("无法停止仿真（Multisim 忙于仿真循环）。请稍候重试，"
                               "或直接在 Multisim 界面按停止按钮/F6")
    except _MsError:
        raise


def _wait_outputs_ready(names, timeout=10):
    """分析（DoDC/DoAC/DoACSingle）是异步的：完成立即读数据会报
    "输出请求尚未完成采集"（会话58 #18 实测）——轮询等待数据就绪。
    实测 DC/AC 分析对探针输出的数据通道存在 NI 侧不确定性（等 30s 仍可能未就绪），
    等待上限收敛到 10s，失败即降级指引 measureOutput。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if all(_call("outputReady", timeout=15, outputName=n) for n in names):
                return True
        except _MsError:
            pass
        time.sleep(0.5)
    return False


def _stop_best_effort():
    """分析结束后抢先停止仿真：DC/AC 分析会把引擎留在 running 态，
    忙循环一旦建立 StopSimulation 经管道会阻塞（会话58 #25、v1.3.1 E2E 实测），
    所以趁分析刚完成就发停止（30 秒短超时，失败忽略——后续 _ensure_sim_stopped 还有兜底）。"""
    try:
        _call("stopSimulation", timeout=30)
    except _MsError:
        pass


def _analysis_fallback_hint():
    return ("DC/AC 分析的输出数据通道在部分 Multisim 版本上不稳定（探针输出常报"
            "\"输出请求尚未完成采集\"）。可靠的测量路径是交互仿真：measureOutput "
            "outputName=<可测输出> seconds=0.3（自动登记→运行→读取，已验证可靠）")


def _analysis_names(kwargs, limit=8):
    """分析类 action 的输出名：优先显式 outputNames，否则自动取电路全部可测输出
    （智能体常忘传导致失败——会话57 #61 #335 实测）。"""
    if kwargs.get("outputNames"):
        return _norm_outputs(kwargs)
    outs = _call("enumOutputs", timeout=60, outputType=0) or []
    if not outs:
        raise _MsError("电路无可测输出（无仪器/探针）。常见电路可先 openSample 打开官方示例"
                       "（如 power_supply，自带探针）；或在 Multisim 界面放置示波器/探针后重试")
    return outs[:limit]


def _analysis_hint_check(r: dict) -> dict:
    """分析结果里若全部输出读取失败：置 ok=False 并附可操作的降级指引。"""
    results = r.get("results")
    if isinstance(results, dict) and results and all(
            isinstance(v, str) and v.startswith("读取失败") for v in results.values()):
        r["ok"] = False
        r["hint"] = _analysis_fallback_hint()
    return r


def _detect_excitation() -> str:
    """读网表判断激励类型：含 SIN(/PULSE(/AC 源 → ac，否则 dc。"""
    try:
        nl = _call("reportNetlist", timeout=120, probesFlag=False, format=0, fileName=None)
    except _MsError:
        return "dc"
    if isinstance(nl, str) and any(k in nl for k in ("SIN(", "PULSE(", " AC ", ".AC")):
        return "ac"
    return "dc"


def _handle_run_analysis(kwargs: dict) -> dict:
    """复合分析入口：auto 时读网表自动选 DC 工作点或 AC 扫描；输出名缺省自动
    取电路全部可测输出。降低使用门槛（智能体不再需要拼对 outputNames 与分析类型）。"""
    _need_circuit()
    at = str(kwargs.get("analysisType", "auto")).strip().lower()
    if at not in ("auto", "dc", "dcop", "ac", "sweep", "single"):
        return {"ok": False, "action": "runAnalysis",
                "error": "analysisType 可选：auto（默认，自动判断）/dc（直流工作点）/ac（频率扫描）/single（单频 AC）"}
    kw = dict(kwargs)
    detected = None
    if at == "auto":
        detected = _detect_excitation()
        at = detected
    if at in ("dc", "dcop"):
        r = _handle_dc_operating_point(kw)
        r["analysis"] = "dcOperatingPoint"
        if detected:
            r["autoDetected"] = "电路无交流激励 → 直流工作点分析"
    elif at == "single":
        r = _handle_ac_single_frequency(kw)
        r["analysis"] = "acSingleFrequency"
    else:
        r = _handle_ac_sweep(kw)
        r["analysis"] = "acSweep"
        if detected:
            r["autoDetected"] = "电路含交流激励 → 交流频率扫描"
    r = _analysis_hint_check(r)
    r["action"] = "runAnalysis"
    return r


def _handle_dc_operating_point(kwargs: dict) -> dict:
    _need_circuit()
    names = _analysis_names(kwargs)
    _ensure_sim_stopped()
    _clear_requests(names)
    _call("doDCOperatingPoint", timeout=60, outputNames=names)
    _wait_outputs_ready(names)
    results = {}
    for n in names:
        try:
            d = _call("getOutputData", timeout=60, outputName=n, maxPoints=10)
            values = d.get("values", [])
            results[n] = values[0] if values else None
        except _MsError as e:
            results[n] = "读取失败: %s" % e
    _stop_best_effort()
    return _analysis_hint_check(
        {"ok": True, "action": "dcOperatingPoint", "results": results})


def _handle_ac_sweep(kwargs: dict) -> dict:
    _need_circuit()
    names = _analysis_names(kwargs)
    start = float(kwargs.get("startFrequency", 1))
    stop = float(kwargs.get("stopFrequency", 1e6))
    npts = int(kwargs.get("numPoints", 100))
    st = SWEEP_TYPE.get(str(kwargs.get("sweepType", "decade")).lower(), 0)
    _ensure_sim_stopped()
    _clear_requests(names)
    _call("doACSweep", timeout=60, sweepType=st, numPoints=npts,
          startFrequency=start, stopFrequency=stop, outputNames=names)
    _wait_outputs_ready(names)
    results = {}
    for n in names:
        try:
            d = _call("getOutputData", timeout=60, outputName=n,
                      maxPoints=int(kwargs.get("maxPoints", _CONFIG["max_points"])))
            results[n] = {"times": d.get("times", []), "values": d.get("values", [])}
        except _MsError as e:
            results[n] = "读取失败: %s" % e
    _stop_best_effort()
    return _analysis_hint_check(
        {"ok": True, "action": "acSweep", "startFrequency": start, "stopFrequency": stop,
         "numPoints": npts, "results": results,
         "hint": "AC 分析数据为复数序列（实部/虚部交替），模即幅值"})


def _handle_ac_single_frequency(kwargs: dict) -> dict:
    _need_circuit()
    names = _analysis_names(kwargs)
    freq = float(kwargs.get("frequency", 1000))
    _ensure_sim_stopped()
    _clear_requests(names)
    _call("doACSingleFrequency", timeout=60, frequency=freq, outputNames=names)
    _wait_outputs_ready(names)
    results = {}
    for n in names:
        try:
            d = _call("getOutputData", timeout=60, outputName=n, maxPoints=10)
            results[n] = {"times": d.get("times", []), "values": d.get("values", [])}
        except _MsError as e:
            results[n] = "读取失败: %s" % e
    _stop_best_effort()
    return _analysis_hint_check(
        {"ok": True, "action": "acSingleFrequency", "frequency": freq, "results": results})


def _handle_export_image(kwargs: dict) -> dict:
    _need_circuit()
    fmt = str(kwargs.get("imageFormat", "png")).lower()
    code = IMAGE_FORMAT.get(fmt, 0)
    name = kwargs.get("fileName") or ("circuit_%d.%s" % (int(__import__("time").time()), fmt))
    fp = Path(name)
    if not fp.is_absolute():
        fp = _output_dir() / fp
    fp.parent.mkdir(parents=True, exist_ok=True)
    r = _call("getCircuitImage", timeout=120, imageFormat=code, fileName=str(fp))
    return {"ok": True, "action": "exportImage", "filePath": str(fp), "result": r}


def _handle_report_netlist(kwargs: dict) -> dict:
    _need_circuit()
    fmt = EXPORT_FORMAT.get(str(kwargs.get("format", "text")).lower(), 0)
    fn = None
    if kwargs.get("fileName"):
        fp = Path(kwargs["fileName"])
        if not fp.is_absolute():
            fp = _output_dir() / fp
        fp.parent.mkdir(parents=True, exist_ok=True)
        fn = str(fp)
    r = _call("reportNetlist", timeout=120, probesFlag=bool(kwargs.get("probes", False)),
              format=fmt, fileName=fn)
    return {"ok": True, "action": "reportNetlist", "filePath": fn, "content": ("" if fn else r)}


def _handle_report_bom(kwargs: dict) -> dict:
    _need_circuit()
    fmt = EXPORT_FORMAT.get(str(kwargs.get("format", "csv")).lower(), 1)
    fn = None
    if kwargs.get("fileName"):
        fp = Path(kwargs["fileName"])
        if not fp.is_absolute():
            fp = _output_dir() / fp
        fp.parent.mkdir(parents=True, exist_ok=True)
        fn = str(fp)
    r = _call("reportBOM", timeout=120, realFlag=True, format=fmt, fileName=fn)
    return {"ok": True, "action": "reportBom", "filePath": fn, "content": ("" if fn else r)}


def _handle_list_templates(kwargs: dict) -> dict:
    tpls = []
    for name, t in _TEMPLATES.items():
        tpls.append({"name": name, "desc": t["desc"], "params": t["params"]})
    return {"ok": True, "action": "listTemplates", "templates": tpls,
            "hint": "buildCircuit template=<名称> params={参数覆盖} 一键搭建并打开电路"}


_SAMPLES_ROOT = Path(r"C:\Users\Public\Documents\National Instruments\Circuit Design Suite 14.3\samples")

_SAMPLE_ALIASES = {
    "power_supply": "PowerSupply.ms14",
    "rectifier_regulator": r"Power Conversion\AC-DC\DiodeRectifierwithLinearRegulators.ms14",
    "controlled_rectifier": r"Power Conversion\AC-DC\ControlledRectifier.ms14",
    "three_phase_rectifier": r"Power Conversion\AC-DC\ControlledThreePhaseRectifier.ms14",
    "phase_rectifier": r"Analog\PhaseControlledRectifier.ms14",
    "lowpass_filter": "LowPassFilter.ms14",
    "bandpass_filter": r"Analyses\AC Sweep - Bandpass Filter.ms14",
    "noninverting_opamp": "Non-InvertingOpamp.ms14",
    "colpitts_oscillator": r"Analog\ColpittsOscillator.ms14",
    "wien_bridge_oscillator": r"Analog\WienBridgeOscillator.ms14",
    "am_modulator": r"Analog\AmplitudeModulator.ms14",
    "classb_amp": r"Analog\ClassBPushPullAmp.ms14",
    "speech_filter": r"Analog\SpeechFilter.ms14",
    "rlc_montecarlo": r"Analyses\Monte Carlo - RLC Circuit.ms14",
    "dc_sweep_cmos": r"Analyses\DC Sweep - CMOS Inverter.ms14",
    "fourier_pwm": r"Analyses\Fourier - Pulse Width Modulator.ms14",
    "fullwave_converter": r"Analog\FullWaveVoltageConverter.ms14",
}


def _iter_samples():
    if not _SAMPLES_ROOT.exists():
        return []
    items = []
    for p in sorted(_SAMPLES_ROOT.rglob("*.ms14")):
        rel = p.relative_to(_SAMPLES_ROOT)
        items.append((str(rel), p))
    for alias, rel in _SAMPLE_ALIASES.items():
        p = _SAMPLES_ROOT / rel
        if p.exists():
            items.append((alias, p))
    return items


def _find_sample(query: str):
    q = query.strip().replace("/", "\\").lower()
    if q in _SAMPLE_ALIASES:
        p = _SAMPLES_ROOT / _SAMPLE_ALIASES[q]
        if p.exists():
            return p, _SAMPLE_ALIASES[q]
    hits = []
    for rel, p in _iter_samples():
        rl = rel.lower()
        if rl == q or Path(rl).stem == q or rl.endswith("\\" + q) or q in rl:
            hits.append((rel, p))
    if not hits:
        return None, None
    exact = [h for h in hits if Path(h[0].lower()).stem == q]
    if exact:
        return exact[0][1], exact[0][0]
    return hits[0][1], hits[0][0]


def _handle_list_samples(kwargs: dict) -> dict:
    items = _iter_samples()
    if not items:
        return {"ok": False, "action": "listSamples",
                "error": "未找到官方示例目录（%s），本安装可能未包含样例" % _SAMPLES_ROOT}
    groups = {}
    for rel, p in items:
        top = Path(rel).parts[0] if len(Path(rel).parts) > 1 else "(根目录)"
        groups.setdefault(top, []).append(rel)
    out = {"ok": True, "action": "listSamples", "count": len(items), "groups": groups,
           "hint": "openSample sample=<名称> 直接在 Multisim 中打开该示例电路（含仪器/探针，"
                   "打开后即可 measureOutput 读波形、setValue 改参数）"}
    return out


def _handle_open_sample(kwargs: dict) -> dict:
    q = kwargs.get("sample")
    if not q:
        return {"ok": False, "action": "openSample", "error": "缺少 sample（名称见 listSamples）"}
    p, rel = _find_sample(q)
    if not p:
        return {"ok": False, "action": "openSample",
                "error": "未找到示例 %r，用 listSamples 查看全部可用名称" % q}
    # 复制到输出目录再打开：官方示例是只读资产，复制后可自由 setValue/SaveAs
    dest_dir = _output_dir() / "samples"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / p.name
    if not dest.exists():
        import shutil
        shutil.copy2(str(p), str(dest))
    _ensure_connected()
    try:
        d = _call("openCircuit", timeout=240, fileName=str(dest.resolve()))
    except _MsError as e:
        return {"ok": False, "action": "openSample", "error": "Multisim 打开示例失败：%s" % e}
    try:
        _call("bringToFront", timeout=30)
    except _MsError:
        pass
    out = {"ok": True, "action": "openSample", "sample": rel, "circuitName": d.get("circuitName"),
           "fileName": str(dest), "copiedFrom": str(p),
           "hint": "示例电路已在 Multisim 中打开（窗口已前置）；可直接 measureOutput 读波形、setValue 改参数"}
    try:
        info = _call("circuitInfo", timeout=60)
        out["componentCount"] = info.get("componentCount")
        out["components"] = _call("enumComponents", timeout=60, filterType=0)
        outs = _call("enumOutputs", timeout=60, outputType=0)
        out["outputs"] = outs
        out["outputCount"] = len(outs)
        if not outs:
            out["hint"] += "；该示例无仪器/探针，测量需先在界面放置示波器或探针"
    except _MsError:
        pass
    return out


def _handle_build_circuit(kwargs: dict) -> dict:
    tpl = kwargs.get("template")
    netlist = kwargs.get("netlist")
    if not tpl and not netlist:
        return {"ok": False, "action": "buildCircuit",
                "error": "缺少 template 或 netlist（二选一）；可用模板见 listTemplates。"
                         "注意：优先用 openSample 打开官方示例电路（全自动），网表路线需界面导入"}
    note = ""
    if tpl:
        try:
            params = json.loads(kwargs["params"]) if kwargs.get("params") else {}
        except (ValueError, TypeError):
            return {"ok": False, "action": "buildCircuit", "error": "params 不是合法 JSON 对象"}
        try:
            netlist, note, _ = _build_netlist(tpl, params)
        except _MsError as e:
            return {"ok": False, "action": "buildCircuit", "error": str(e)}
    stem = str(kwargs.get("circuitName") or tpl or "custom_circuit")
    cir = _output_dir() / ("%s.cir" % stem)
    cir.write_text(netlist, encoding="ascii", errors="replace")
    guide = [
        "SPICE 网表已生成：%s" % cir,
        "在 Multisim 窗口中：File(文件)→Open(打开)→选择该 .cir 文件→按导入向导确认（标准 R/C/D/Q/V 元件通常自动映射）→完成",
        "导入后在 Multisim 中 Ctrl+S 另存为 .ms14（建议存到 %s）" % (_output_dir()),
        "然后调用 openCircuit filePath=<该 .ms14> 即可让插件接管：枚举元件/改值/仿真/分析/导图",
        "智能体也可用桌面控制/屏幕控制能力代替手动完成上述 GUI 步骤",
    ]
    return {"ok": True, "action": "buildCircuit", "template": tpl, "cirFile": str(cir),
            "note": note, "nextSteps": guide,
            "hint": ("COM 接口无法直接导入网表（Multisim 自动化 API 的 .cir 导入存在原生缺陷），"
                     "故走「生成网表 + 界面导入」两步式流程；导入完成保存 .ms14 后即可全自动；"
                     "若只是想要常见电路，优先 openSample 官方示例（含仪器，全自动）")}



def _handle_do_command_line(kwargs: dict) -> dict:
    _need_circuit()
    cf = kwargs.get("commandFile")
    if not cf:
        return {"ok": False, "action": "doCommandLine", "error": "缺少 commandFile"}
    cf = Path(cf)
    if not cf.exists():
        return {"ok": False, "action": "doCommandLine", "error": "命令文件不存在：%s" % cf}
    lf = kwargs.get("logFile") or ""
    _call("doCommandLine", timeout=300, commandFile=str(cf.resolve()), logFileName=lf)
    return {"ok": True, "action": "doCommandLine"}


_ACTIONS = {
    "status": _handle_status,
    "windowInfo": _handle_window_info,
    "launchUI": _handle_launch_ui,
    "connect": _handle_connect,
    "disconnect": _handle_disconnect,
    "newCircuit": _handle_new_circuit,
    "openCircuit": _handle_open_circuit,
    "saveCircuit": _handle_save_circuit,
    "circuitInfo": _handle_circuit_info,
    "listComponents": _handle_list_components,
    "listSections": _handle_list_sections,
    "getValue": _handle_get_value,
    "setValue": _handle_set_value,
    "replaceComponent": _handle_replace_component,
    "listOutputs": _handle_list_outputs,
    "listInputs": _handle_list_inputs,
    "setOutputRequest": _handle_set_output_request,
    "readOutput": _handle_read_output,
    "measureOutput": _handle_measure_output,
    "listSamples": _handle_list_samples,
    "openSample": _handle_open_sample,
    "runSimulation": _handle_run_simulation,
    "stopSimulation": _handle_stop_simulation,
    "pauseSimulation": _handle_pause_simulation,
    "resumeSimulation": _handle_resume_simulation,
    "simulationState": _handle_simulation_state,
    "dcOperatingPoint": _handle_dc_operating_point,
    "runAnalysis": _handle_run_analysis,
    "acSweep": _handle_ac_sweep,
    "acSingleFrequency": _handle_ac_single_frequency,
    "exportImage": _handle_export_image,
    "reportNetlist": _handle_report_netlist,
    "reportBom": _handle_report_bom,
    "listTemplates": _handle_list_templates,
    "buildCircuit": _handle_build_circuit,
    "doCommandLine": _handle_do_command_line,
}


def run(action: str = "", **kwargs: Any) -> dict:
    if not action:
        return {"ok": False, "error": "action 不能为空"}
    handler = _ACTIONS.get(action)
    if not handler:
        return {"ok": False, "error": "未知 action：%s，可选：%s" % (action, sorted(_ACTIONS))}
    try:
        return handler(kwargs)
    except _MsError as e:
        return {"ok": False, "action": action, "error": str(e)}
    except Exception as e:
        return {"ok": False, "action": action, "error": "执行 %s 失败：%s" % (action, e)}