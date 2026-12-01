# -*- coding: utf-8 -*-
"""Multisim COM 桥（32 位 Python + pywin32 常驻进程）。

协议：stdin 每行一个 JSON 请求 {"op": "...", "args": {...}}，
stdout 每行一个 JSON 响应 {"ok": true, "data": ...} / {"ok": false, "error": "..."}。

由 64 位后端 tool.py 启动。承载 MultisimInterface.MultisimApp COM 对象
（MSInterface.dll 为 32 位进程内 COM，64 位进程无法加载）。
"""

import ctypes
import json
import os
import sys

# 防 Multisim 继承本进程的 std 管道句柄：MSInterface 内部 CreateProcessW
# 以 bInheritHandles 启动 multisim.exe，若管道被其继承，桥死后父进程的
# readline 将拿不到 EOF 而永久挂起（真实踩坑）。启动即清除继承标志。
try:
    from ctypes import wintypes as wt

    _k32 = ctypes.windll.kernel32
    _HANDLE_FLAG_INHERIT = 0x1
    for _fd in (0, 1, 2):
        _h = wt.HANDLE(_k32.GetStdHandle(-10 - _fd))
        if _h:
            _k32.SetHandleInformation(_h, _HANDLE_FLAG_INHERIT, 0)
except Exception:
    pass

# 关键：multisim.exe 若被用户勾选“以管理员身份运行”兼容性设置
# （HKCU AppCompatFlags\Layers -> RUNASADMIN），普通权限进程 CreateProcess
# 启动它会得到 err 740，Connect() 报 E_ACCESSDENIED。
# 进程级 __COMPAT_LAYER 覆盖注册表 shim，让 Multisim 以普通权限启动。
os.environ["__COMPAT_LAYER"] = "RunAsInvoker"

import pythoncom  # noqa: E402
import win32com.client  # noqa: E402
from win32com.client import VARIANT  # noqa: E402

# 桥 stdout 默认编码跟随控制台（Windows 中文系统=gbk），ensure_ascii=False 的中文
# 会按 gbk 字节写出，64 位侧按 utf-8 解码即乱码（会话57实测 mojibake）。强制 UTF-8。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

APP = None
CIRCUIT = None


def _names_variant(names):
    """outputNames 必须是显式 SAFEARRAY(BSTR)：pywin32 对普通 list 的自动
    编组会被 MSInterface 判为 E_INVALIDARG（实测）。"""
    return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_BSTR, [str(n) for n in (names or [])])


def _foreground_multisim():
    """显示并前置 Multisim 原生界面。三个实测陷阱（会话57/58/实验复现）：
    ① automation 实例有两层窗口：LVFrame（vis=True 但 0×0 尺寸，消息泵外壳，
    对它做前置"成功"也看不见任何东西）和 **Multisim14.3（正常尺寸 1280×745
    但被 automation 模式隐藏）**——真正的原生界面是后者，必须显式显示+设尺寸；
    ② 从后台进程调 SetForegroundWindow 被前台锁定策略拦截（只闪任务栏）
    ——模拟 ALT 键兜底；
    ③ 只 SW_RESTORE 对 0 尺寸 LVFrame 无效——必须 SetWindowPos 显式设定宽高。"""
    try:
        import subprocess
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq multisim.exe", "/FO", "CSV"],
            capture_output=True, text=True, timeout=10).stdout
        pids = set()
        for line in out.splitlines():
            if "multisim.exe" in line.lower():
                try:
                    pids.add(int(line.split('","')[1]))
                except Exception:
                    pass
        if not pids:
            return False

        import ctypes
        from ctypes import wintypes as wt
        user32 = ctypes.windll.user32
        newest = max(pids)
        m143 = []

        def cb(hwnd, lp):
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == newest:
                cls = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, cls, 64)
                if cls.value == "Multisim14.3":
                    m143.append(hwnd)
            return True

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
        user32.EnumWindows(WNDENUMPROC(cb), 0)
        if not m143:
            return False
        h = m143[0]
        user32.ShowWindow(h, 9)   # SW_RESTORE（解除隐藏/最小化）
        user32.SetWindowPos(h, 0, 100, 80, 1360, 860, 0x0040)  # SWP_SHOWWINDOW+显式尺寸
        user32.BringWindowToTop(h)
        ok = bool(user32.SetForegroundWindow(h))
        if not ok:
            # 前台锁定兜底：模拟一次 ALT 键释放锁，再前置
            user32.keybd_event(0x12, 0, 0, 0)      # VK_MENU down
            user32.SetForegroundWindow(h)
            user32.keybd_event(0x12, 0, 2, 0)      # VK_MENU up (KEYEVENTF_KEYUP)
            ok = user32.GetForegroundWindow() == h
        return ok
    except Exception:
        return False


def reply(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def ok(data=None):
    reply({"ok": True, "data": data})


def _pretty_com_error(msg):
    """com_error 的 str() 是 "(-2147467259, '未指定的错误', None, None)"，
    对智能体与用户不友好——转成可读形式。"""
    try:
        import pywintypes
        if isinstance(msg, pywintypes.com_error) and msg.args:
            hr = msg.args[0] & 0xFFFFFFFF if isinstance(msg.args[0], int) else 0
            text = msg.args[1] if len(msg.args) > 1 else ""
            out = "COM 错误 0x%08X: %s" % (hr, text)
            if len(msg.args) > 2 and msg.args[2]:
                exc = msg.args[2]
                try:
                    out += "（%s: %s）" % (exc[1], exc[2] if len(exc) > 2 else "")
                except Exception:
                    pass
            return out
    except Exception:
        pass
    return str(msg)


def _fix_mojibake(s):
    """MSInterface 的 LastErrorMessage 有原生编码缺陷：中文以 UTF-8 字节被误转
    为宽字符（latin-1 形态，如 'è¾åºæªæ¾å°' 实为 '输出未找到'，会话58实测
    repr 验证）。尝试反转义还原；已是正常文本则原样返回。"""
    if not s or not isinstance(s, str):
        return s
    try:
        fixed = s.encode("latin-1").decode("utf-8")
        # 还原成功且确实发生变化才采用
        if fixed != s:
            return fixed
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return s


def err(msg):
    m = _pretty_com_error(msg)
    if APP is not None:
        try:
            le = _fix_mojibake(APP.LastErrorMessage)
            if le:
                m = m + " | Multisim: " + le
        except Exception:
            pass
    reply({"ok": False, "error": m})


def ensure_app():
    if APP is None:
        raise RuntimeError("Multisim app not connected (call connect first)")


def ensure_circuit():
    ensure_app()
    if CIRCUIT is None:
        raise RuntimeError("No active circuit (call newCircuit or openCircuit first)")


def downsample(arr, max_points):
    n = len(arr)
    if max_points > 0 and n > max_points:
        step = n / float(max_points)
        return [arr[min(n - 1, int(i * step))] for i in range(max_points)]
    return list(arr)


def op_connect(a):
    global APP
    if APP is None:
        APP = win32com.client.gencache.EnsureDispatch("MultisimInterface.MultisimApp")
    if not APP.IsConnected:
        APP.Connect()
    # 注意：绝不能显示/前置 automation 实例的窗口——它是 Dummy 占位壳
    # （"Dummy Menu for mainframe create"），强行显示会因消息泵残废而"未响应"
    # 并造成用户桌面卡顿（用户截图 19:53 实锤）。automation 模式定位=无界面批处理。
    return {"connected": bool(APP.IsConnected), "version": str(APP.VersionInfo)}


def op_disconnect(a):
    global APP, CIRCUIT
    if APP is not None:
        try:
            APP.Disconnect()
        except Exception:
            pass
        APP = None
        CIRCUIT = None
    return "disconnected"


def op_app_info(a):
    ensure_app()
    return {"connected": bool(APP.IsConnected), "version": str(APP.VersionInfo),
            "lastError": _fix_mojibake(str(APP.LastErrorMessage)), "path": str(APP.Path)}


def op_new_circuit(a):
    global CIRCUIT
    ensure_app()
    CIRCUIT = APP.NewFile()
    return {"circuitName": str(CIRCUIT.CircuitName)}


def op_open_circuit(a):
    global CIRCUIT
    ensure_app()
    CIRCUIT = APP.OpenFile(str(a["fileName"]))
    return {"circuitName": str(CIRCUIT.CircuitName), "fileName": str(CIRCUIT.FileName)}


def op_circuit_info(a):
    ensure_circuit()
    comps = CIRCUIT.EnumComponents(0) or []
    outs = CIRCUIT.EnumOutputs(0) or []
    return {"circuitName": str(CIRCUIT.CircuitName), "fileName": str(CIRCUIT.FileName),
            "lastError": _fix_mojibake(str(CIRCUIT.LastErrorMessage)),
            "simulationState": int(CIRCUIT.SimulationState),
            "componentCount": len(comps), "outputCount": len(outs)}


def op_save_circuit(a):
    ensure_circuit()
    return str(CIRCUIT.Save())


def op_save_circuit_as(a):
    ensure_circuit()
    return str(CIRCUIT.SaveAs(str(a["fileName"])))


def op_enum_components(a):
    ensure_circuit()
    return list(CIRCUIT.EnumComponents(int(a.get("filterType", 0))) or [])


def op_enum_sections(a):
    ensure_circuit()
    return list(CIRCUIT.EnumSections(str(a["componentName"])) or [])


def op_get_rlc(a):
    ensure_circuit()
    return float(CIRCUIT.RLCValue(str(a["componentName"])))


def op_set_rlc(a):
    ensure_circuit()
    CIRCUIT.SetRLCValue(str(a["componentName"]), float(a["value"]))
    return "ok"


def op_replace_component(a):
    ensure_circuit()
    return str(CIRCUIT.ReplaceComponent(
        str(a["componentName"]), str(a.get("sectionName", "")),
        int(a.get("sourceDatabase", 0)), str(a["sourceGroup"]),
        str(a["sourceFamily"]), str(a["sourceName"]), str(a.get("modelName", ""))))


def op_enum_outputs(a):
    ensure_circuit()
    return list(CIRCUIT.EnumOutputs(int(a.get("outputType", 0))) or [])


def op_enum_inputs(a):
    ensure_circuit()
    return list(CIRCUIT.EnumInputs(int(a.get("inputType", 0))) or [])


def op_set_output_request(a):
    ensure_circuit()
    CIRCUIT.SetOutputRequest(str(a["outputName"]), int(a.get("method", 2)),
                             float(a.get("sampleRate", 1000)), int(a.get("numSamples", 1000)),
                             bool(a.get("repeat", True)))
    return "ok"


def op_output_ready(a):
    ensure_circuit()
    return bool(CIRCUIT.OutputReady(str(a["outputName"])))


def op_get_output_data(a):
    ensure_circuit()
    data, method = CIRCUIT.GetOutputData(str(a["outputName"]))
    if data is None:
        return {"times": [], "values": [], "method": int(method)}
    # GetOutputData 返回二元组 (times, values)（会话57实测）；
    # 兼容万一返回一维的情形。
    rows = list(data)
    if len(rows) == 2:
        try:
            t_row = list(rows[0])
            v_row = list(rows[1])
            if len(t_row) == len(v_row):
                mp = int(a.get("maxPoints", 2000))
                return {"times": downsample(t_row, mp),
                        "values": downsample(v_row, mp),
                        "method": int(method)}
        except Exception:
            pass
    flat = rows
    mp = int(a.get("maxPoints", 2000))
    return {"times": [], "values": downsample(flat, mp), "method": int(method)}


def op_clear_output_request(a):
    ensure_circuit()
    CIRCUIT.ClearOutputRequest(str(a["outputName"]))
    return "ok"


def op_run_simulation(a):
    ensure_circuit()
    CIRCUIT.RunSimulation(float(a.get("seconds", 1.0)), bool(a.get("pause", True)))
    return "ok"


def op_run_until_next_output(a):
    ensure_circuit()
    CIRCUIT.RunSimulationUntilNextOutput()
    return "ok"


def op_stop_simulation(a):
    ensure_circuit()
    CIRCUIT.StopSimulation()
    return "ok"


def op_pause_simulation(a):
    ensure_circuit()
    CIRCUIT.PauseSimulation()
    return "ok"


def op_resume_simulation(a):
    ensure_circuit()
    CIRCUIT.ResumeSimulation()
    return "ok"


def op_simulation_state(a):
    ensure_circuit()
    return int(CIRCUIT.SimulationState)


def op_reserve_input(a):
    ensure_circuit()
    CIRCUIT.ReserveInput(str(a["inputName"]))
    return "ok"


def _mk_double_array(vals):
    return [float(v) for v in vals]


def op_set_input_data_raw(a):
    ensure_circuit()
    CIRCUIT.SetInputDataRaw(str(a["inputName"]),
                            _mk_double_array(a.get("dataArray", [])),
                            bool(a.get("repeat", False)))
    return "ok"


def op_set_input_data_sampled(a):
    ensure_circuit()
    CIRCUIT.SetInputDataSampled(str(a["inputName"]), float(a["sampleRate"]),
                                _mk_double_array(a.get("dataArray", [])),
                                bool(a.get("repeat", False)))
    return "ok"


def op_clear_input_data(a):
    ensure_circuit()
    CIRCUIT.ClearInputData(str(a["inputName"]))
    return "ok"


def op_do_dc_operating_point(a):
    ensure_circuit()
    CIRCUIT.DoDCOperatingPoint(_names_variant(a.get("outputNames")))
    return "ok"


def op_do_ac_sweep(a):
    ensure_circuit()
    CIRCUIT.DoACSweep(int(a.get("sweepType", 0)), int(a.get("numPoints", 100)),
                      float(a["startFrequency"]), float(a["stopFrequency"]),
                      _names_variant(a.get("outputNames")))
    return "ok"


def op_do_ac_single_frequency(a):
    ensure_circuit()
    CIRCUIT.DoACSingleFrequency(float(a["frequency"]), _names_variant(a.get("outputNames")))
    return "ok"


def op_do_command_line(a):
    ensure_circuit()
    CIRCUIT.DoCommandLine(str(a["commandFileName"]), str(a.get("logFileName", "")))
    return "ok"


def op_report_bom(a):
    ensure_circuit()
    fn = a.get("fileName")
    return str(CIRCUIT.ReportBOM(bool(a.get("realFlag", True)),
                                  int(a.get("format", 1)), fn))


def op_report_netlist(a):
    ensure_circuit()
    fn = a.get("fileName")
    return str(CIRCUIT.ReportNetlist(bool(a.get("probesFlag", False)),
                                      int(a.get("format", 0)), fn))


def op_get_circuit_image(a):
    ensure_circuit()
    return str(CIRCUIT.GetCircuitImage(int(a.get("imageFormat", 0)), str(a["fileName"])))


def op_enum_variants(a):
    ensure_circuit()
    return list(CIRCUIT.EnumVariants() or [])


def op_get_active_variant(a):
    ensure_circuit()
    return str(CIRCUIT.ActiveVariant)


def op_set_active_variant(a):
    ensure_circuit()
    CIRCUIT.SetActiveVariant(str(a["variantName"]))
    return "ok"


def op_enum_circuit_parameters(a):
    ensure_circuit()
    return list(CIRCUIT.EnumCircuitParameters(int(a.get("level", 0))) or [])


def op_get_circuit_parameter(a):
    ensure_circuit()
    return float(CIRCUIT.CircuitParameterValue(str(a["paramName"])))


def op_set_circuit_parameter(a):
    ensure_circuit()
    CIRCUIT.SetCircuitParameter(str(a["paramName"]), float(a["value"]))
    return "ok"


def op_save_design_as_snippet(a):
    ensure_circuit()
    return str(CIRCUIT.SaveDesignAsSnippet(str(a["fileName"]), float(a.get("zoomFactor", 1.0))))


def op_create_snippet(a):
    ensure_circuit()
    return str(CIRCUIT.CreateSnippet(str(a["fileName"]), bool(a.get("selectionOnly", False)),
                                     float(a.get("zoomFactor", 1.0))))


def op_quit(a):
    # 桥退出前主动断开 COM：实例生命周期绑定 COM 客户端，
    # 不断开则 Multisim automation 实例残留成孤儿进程。
    global APP, CIRCUIT
    if APP is not None:
        try:
            APP.Disconnect()
        except Exception:
            pass
        APP = None
        CIRCUIT = None
    return "bye"



def op_window_info(a):
    """返回 Multisim 全部实例的主窗口信息（hwnd/进程/位置/标题/可见/前台），
    供 agent 直接引用句柄做桌面操作，不再浪费时间搜索窗口（用户明确反馈的痛点）。"""
    import subprocess
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq multisim.exe", "/FO", "CSV"],
        capture_output=True, text=True, timeout=10).stdout
    pids = {}
    for line in out.splitlines():
        if "multisim.exe" in line.lower():
            try:
                pids[int(line.split(('","'))[1].strip('"'))] = True
            except Exception:
                pass
    import ctypes
    from ctypes import wintypes as wt
    user32 = ctypes.windll.user32
    wins = []

    def cb(hwnd, lp):
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            cls = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls, 64)
            # 主界面窗口是 Multisim14.3 类（正常尺寸但 automation 模式下隐藏）——
            # 不能按 IsWindowVisible 过滤，否则把用户要看的窗口漏掉；
            # visible 字段如实报告状态。LVFrame 是 0×0 消息泵外壳，不报。
            if cls.value == "Multisim14.3":
                txt = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, txt, 256)
                r = wt.RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(r))
                wins.append({
                    "hwnd": int(hwnd), "pid": int(pid.value),
                    "title": txt.value,
                    "rect": [r.left, r.top, r.right, r.bottom],
                    "isForeground": user32.GetForegroundWindow() == hwnd,
                    "iconic": bool(user32.IsIconic(hwnd)),
                    "visible": bool(user32.IsWindowVisible(hwnd))})
        return True

    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return wins

OPS = {
    "ping": lambda a: {"pong": True, "hasApp": APP is not None, "hasCircuit": CIRCUIT is not None},
    "bringToFront": lambda a: _foreground_multisim(),
    "windowInfo": op_window_info,
    "quit": op_quit,
    "connect": op_connect,
    "disconnect": op_disconnect,
    "appInfo": op_app_info,
    "newCircuit": op_new_circuit,
    "openCircuit": op_open_circuit,
    "circuitInfo": op_circuit_info,
    "saveCircuit": op_save_circuit,
    "saveCircuitAs": op_save_circuit_as,
    "enumComponents": op_enum_components,
    "enumSections": op_enum_sections,
    "getRLC": op_get_rlc,
    "setRLC": op_set_rlc,
    "replaceComponent": op_replace_component,
    "enumOutputs": op_enum_outputs,
    "enumInputs": op_enum_inputs,
    "setOutputRequest": op_set_output_request,
    "outputReady": op_output_ready,
    "getOutputData": op_get_output_data,
    "clearOutputRequest": op_clear_output_request,
    "runSimulation": op_run_simulation,
    "runUntilNextOutput": op_run_until_next_output,
    "stopSimulation": op_stop_simulation,
    "pauseSimulation": op_pause_simulation,
    "resumeSimulation": op_resume_simulation,
    "simulationState": op_simulation_state,
    "reserveInput": op_reserve_input,
    "setInputDataRaw": op_set_input_data_raw,
    "setInputDataSampled": op_set_input_data_sampled,
    "clearInputData": op_clear_input_data,
    "doDCOperatingPoint": op_do_dc_operating_point,
    "doACSweep": op_do_ac_sweep,
    "doACSingleFrequency": op_do_ac_single_frequency,
    "doCommandLine": op_do_command_line,
    "reportBOM": op_report_bom,
    "reportNetlist": op_report_netlist,
    "getCircuitImage": op_get_circuit_image,
    "enumVariants": op_enum_variants,
    "getActiveVariant": op_get_active_variant,
    "setActiveVariant": op_set_active_variant,
    "enumCircuitParameters": op_enum_circuit_parameters,
    "getCircuitParameter": op_get_circuit_parameter,
    "setCircuitParameter": op_set_circuit_parameter,
    "saveDesignAsSnippet": op_save_design_as_snippet,
    "createSnippet": op_create_snippet,
}


def main():
    pythoncom.CoInitialize()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError as e:
            reply({"ok": False, "error": "bad request json: %s" % e})
            continue
        op = req.get("op")
        fn = OPS.get(op)
        if fn is None:
            reply({"ok": False, "error": "unknown op: %s" % op})
            continue
        try:
            ok(fn(req.get("args") or {}))
        except Exception as e:
            err(e)


if __name__ == "__main__":
    main()