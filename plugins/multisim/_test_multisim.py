"""multisim 插件自测。

用法：
  python _test_multisim.py          # 全部（含桥协议冒烟，需 32 位 PowerShell）
  python _test_multisim.py offline  # 仅离线部分（不启动桥进程）
"""

import json
import subprocess
import sys
import time
from pathlib import Path

_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_DIR))

import tool  # noqa: E402

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("  PASS  %s" % name)
    else:
        FAIL.append(name)
        print("  FAIL  %s  %s" % (name, detail))


# ---------------- 离线：action 分发 ----------------

def _fix_mojibake_standalone(s):
    """与 multisim_bridge._fix_mojibake 相同逻辑的独立副本（无法 import 32 位桥）。"""
    if not s or not isinstance(s, str):
        return s
    try:
        fixed = s.encode("latin-1").decode("utf-8")
        if fixed != s:
            return fixed
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return s


def test_mojibake_fix():
    moji = "è¾åºæªæ¾å°ã"
    fixed = _fix_mojibake_standalone(moji)
    check("mojibake-fix", fixed == "输出未找到。", repr(fixed))
    check("mojibake-passthrough", _fix_mojibake_standalone("正常中文") == "正常中文")
    check("mojibake-empty", _fix_mojibake_standalone("") == "")


def test_dispatch():
    r = tool.run("")
    check("dispatch-empty-action", r.get("ok") is False)
    r = tool.run("noSuchAction")
    check("dispatch-unknown", r.get("ok") is False and "未知 action" in r.get("error", ""))


# ---------------- 离线：模板 ----------------

def test_templates():
    r = tool.run("listTemplates")
    check("templates-list", r.get("ok") and len(r.get("templates", [])) == 9,
          str(r)[:200])
    for name in ("voltage_divider", "rc_lowpass", "rc_highpass", "rlc_series",
                 "common_emitter", "opamp_inverting", "opamp_noninverting",
                 "rectifier_bridge", "led_driver"):
        text, note, p = tool._build_netlist(name, {})
        check("template-%s" % name, ".end" in text and len(text.splitlines()) >= 4)
    text, _, p = tool._build_netlist("voltage_divider", {"r1": 20000, "vcc": 9})
    check("template-param-override", "20000" in text and " 9" in text, text)
    try:
        tool._build_netlist("voltage_divider", {"nope": 1})
        check("template-bad-param", False, "应抛错")
    except tool._MsError:
        check("template-bad-param", True)
    try:
        tool._build_netlist("nope", {})
        check("template-bad-name", False, "应抛错")
    except tool._MsError:
        check("template-bad-name", True)


# ---------------- 离线：mock 桥下的 Python 侧逻辑 ----------------

class _MockBridge:
    def __init__(self):
        self.calls = []
        self.sim_state = 1  # 初始 running：验证 _ensure_sim_stopped 能把它停掉

    def call(self, op, timeout=None, **args):
        self.calls.append((op, args))
        if op == "simulationState":
            return self.sim_state
        if op == "stopSimulation":
            self.sim_state = 0
        if op == "runSimulation":
            self.sim_state = 1
        resp = _MOCK.get(op)
        if resp is None:
            raise tool._MsError("mock: unknown op %s" % op)
        return resp(args) if callable(resp) else resp


_MOCK = {
    "ping": {"pong": True, "hasApp": True, "hasCircuit": True},
    "connect": {"connected": True, "version": "14.3.3"},
    "appInfo": {"connected": True, "version": "14.3.3", "lastError": "", "path": "C:\\x\\multisim.exe"},
    "newCircuit": {"circuitName": "Circuit1"},
    "openCircuit": {"circuitName": "Circuit1", "fileName": "x.cir"},
    "circuitInfo": {"circuitName": "Circuit1", "fileName": "", "lastError": "",
                    "simulationState": 0, "componentCount": 3, "outputCount": 5},
    "enumComponents": ["R1", "R2", "V1"],
    "enumOutputs": ["V(1)", "V(2)", "I(V1)"],
    "setOutputRequest": "ok",
    "setRLC": "ok",
    "outputReady": True,
    "getOutputData": {"times": [0.0, 0.001, 0.002], "values": [1.0, 2.0, 3.0], "method": 2},
    "runSimulation": "ok",

    "doDCOperatingPoint": "ok",
    "doACSweep": "ok",
    "reportNetlist": "V1 1 0 DC 5\nR1 1 0 1000\n",
    "getCircuitImage": "ok",
    "saveCircuitAs": "ok",
    "clearOutputRequest": "ok",
    "stopSimulation": "ok",
    "openCircuit": {"circuitName": "PowerSupply", "fileName": "x.ms14"},
    "bringToFront": True,
    "windowInfo": [{"hwnd": 111, "pid": 42, "title": "multisim", "rect": [0, 0, 100, 80],
                    "isForeground": True, "iconic": False}],
}


def test_mock_actions():
    real = tool._BRIDGE
    mock = _MockBridge()
    tool._BRIDGE = mock
    try:
        r = tool.run("status")
        check("mock-status", r.get("connected") is True, str(r)[:200])

        r = tool.run("connect")
        check("mock-connect", r.get("ok") and r.get("connected") is True, str(r)[:200])

        r = tool.run("windowInfo")
        check("local-windowInfo", r.get("ok") and isinstance(r.get("windows"), list),
              "windowInfo 已改为 64 位本地枚举（不经过桥），返回 %s 条" % r.get("count"))

        r = tool.run("newCircuit")
        check("mock-newCircuit", r.get("ok") and r.get("circuitName") == "Circuit1", str(r)[:200])

        r = tool.run("circuitInfo")
        check("mock-circuitInfo", r.get("ok") and r.get("simulationState") == "stopped", str(r)[:200])

        r = tool.run("listOutputs")
        check("mock-listOutputs", r.get("ok") and r.get("count") == 3, str(r)[:200])

        r = tool.run("setOutputRequest", outputName="V(2)")
        check("mock-setOutputRequest", r.get("ok"), str(r)[:200])

        r = tool.run("runSimulation", seconds=0.5)
        check("mock-runSimulation", r.get("ok") and r.get("state") == "running", str(r)[:200])

        r = tool.run("readOutput", outputName="V(2)")
        check("mock-readOutput", r.get("ok") and r.get("values") == [1.0, 2.0, 3.0]
              and r.get("times") == [0.0, 0.001, 0.002] and r.get("points") == 3, str(r)[:200])

        r = tool.run("measureOutput", outputName="V(2)", seconds=0.2)
        check("mock-measureOutput", r.get("ok") and r.get("values") == [1.0, 2.0, 3.0]
              and r.get("lastValue") == 3.0 and r.get("maxValue") == 3.0, str(r)[:300])
        check("mock-measureOutput-paused", r.get("simulationState") == "running"
              and "hint" in r, "默认留在 paused 态并带提示")

        r = tool.run("runAnalysis")
        check("mock-runAnalysis-auto-dc", r.get("ok") and r.get("analysis") == "dcOperatingPoint"
              and "autoDetected" in r and r.get("results", {}).get("V(1)") == 1.0, str(r)[:300])

        r = tool.run("runAnalysis", analysisType="ac", startFrequency=10, stopFrequency=100000)
        check("mock-runAnalysis-ac", r.get("ok") and r.get("analysis") == "acSweep"
              and r.get("startFrequency") == 10, str(r)[:300])

        r = tool.run("runAnalysis", analysisType="bogus")
        check("mock-runAnalysis-badtype", r.get("ok") is False
              and "analysisType" in str(r.get("error", "")), str(r)[:200])

        r = tool.run("runSimulation", seconds=100000)
        check("mock-runSim-secs-range", r.get("ok") is False
              and "seconds" in str(r.get("error", "")), str(r)[:200])

        tool._BRIDGE.call("runSimulation")  # 把仿真置回 running，验证 setValue 自动停
        r = tool.run("setValue", componentName="R1", value=1000)
        check("mock-setValue-running-stop", r.get("ok") and r.get("simulationStopped") is True
              and ("stopSimulation" in [c[0] for c in mock.calls]), str(r)[:300])

        r = tool.run("dcOperatingPoint", outputNames='["V(2)", "I(V1)"]')
        check("mock-dcOp", r.get("ok") and r.get("results", {}).get("V(2)") == 1.0, str(r)[:300])

        r = tool.run("acSweep", outputNames="V(2)", startFrequency=1, stopFrequency=1000000)
        check("mock-acSweep", r.get("ok") and "V(2)" in r.get("results", {}), str(r)[:300])

        r = tool.run("acSweep", outputNames="")
        check("mock-acSweep-autonames", r.get("ok") and len(r.get("results", {})) == 3,
              "outputNames 缺省自动取全部可测输出（v1.3.0 行为）")

        r = tool.run("exportImage", imageFormat="png", fileName="t.png")
        check("mock-exportImage", r.get("ok") and r.get("filePath", "").endswith("t.png"), str(r)[:200])

        r = tool.run("buildCircuit", template="voltage_divider",
                     circuitName="mydiv", params='{"r1": 20000}')
        check("mock-buildCircuit", r.get("ok") and r.get("cirFile", "").endswith("mydiv.cir")
              and len(r.get("nextSteps", [])) >= 3, str(r)[:300])
        cir = Path(r.get("cirFile", ""))
        check("mock-buildCircuit-file", cir.exists() and "20000" in cir.read_text())
        check("mock-buildCircuit-nocom", "openCircuit" not in [c[0] for c in mock.calls],
              "buildCircuit 不应再经 COM 打开 .cir（原生崩溃缺陷）")

        ops = [c[0] for c in mock.calls]
        check("mock-call-sequence", ops[0] == "ping" and ops[1] == "appInfo"
              and "connect" in ops[:4] and "newCircuit" in ops[:6], str(ops[:7]))

        r = tool.run("listSamples")
        check("mock-listSamples", r.get("ok") and r.get("count", 0) >= 100
              and "power_supply" in r.get("groups", {}).get("(根目录)", []) + sum(
                  [v for v in r.get("groups", {}).values()], []), str(r)[:250])

        mock.calls.clear()
        r = tool.run("openSample", sample="power_supply")
        okr = r.get("ok")
        check("mock-openSample", okr and r.get("circuitName") == "PowerSupply"
              and r.get("outputs") == ["V(1)", "V(2)", "I(V1)"], str(r)[:300])
        if okr:
            dest = Path(r.get("fileName", ""))
            check("mock-openSample-copy", dest.exists() and dest.name == "PowerSupply.ms14")
        ops = [c[0] for c in mock.calls]
        check("mock-openSample-seq", "openCircuit" in ops and "enumComponents" in ops
              and "enumOutputs" in ops, str(ops))

        r = tool.run("openSample", sample="不存在的示例xyz")
        check("mock-openSample-missing", r.get("ok") is False and "listSamples" in str(r.get("error", "")), str(r)[:200])

    finally:
        tool._BRIDGE = real


# ---------------- 桥协议冒烟（真 32 位 PowerShell，不连 Multisim） ----------------

def test_bridge_protocol():
    py = Path(tool._CONFIG.get("bridge_python") or tool._DEFAULT_PY32)
    if not py.exists():
        check("bridge-spawn", False, "无 32 位 Python（%s）" % py)
        return
    if not tool._BRIDGE_PY.exists():
        check("bridge-spawn", False, "桥脚本缺失 %s" % tool._BRIDGE_PY)
        return
    proc = subprocess.Popen(
        [str(py), "-u", str(tool._BRIDGE_PY)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", cwd=str(_DIR))
    try:
        def send(obj):
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            return json.loads(line) if line else None

        r = send({"op": "ping", "args": {}})
        check("bridge-ping", r and r.get("ok") and r.get("data", {}).get("pong") is True, str(r))

        r = send({"op": "newCircuit", "args": {}})
        check("bridge-newCircuit-noConn", r and r.get("ok") is False
              and "connect" in r.get("error", ""), str(r))

        r = send({"op": "nonsense", "args": {}})
        check("bridge-unknown-op", r and r.get("ok") is False and "unknown op" in r.get("error", ""), str(r))

        r = send({"op": "quit", "args": {}})
        check("bridge-quit", r and r.get("ok") is True, str(r))
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "all"
    print("== dispatch & mojibake ==")
    test_dispatch()
    test_mojibake_fix()
    print("== templates ==")
    test_templates()
    print("== mock actions ==")
    test_mock_actions()
    if mode != "offline":
        print("== bridge protocol ==")
        test_bridge_protocol()
    print()
    print("PASS: %d  FAIL: %d" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项：", FAIL)
        sys.exit(1)


if __name__ == "__main__":
    main()