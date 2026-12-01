# -*- coding: utf-8 -*-
"""comfy_ui 插件回归自测 —— 需本机 ComfyUI 在线，会真实执行生图任务（约 1-3 分钟）。"""
import importlib.util
import json
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("comfy_tool", HERE / "tool.py")
T = importlib.util.module_from_spec(spec)
spec.loader.exec_module(T)

BASE = "http://127.0.0.1:8188"
PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {str(detail)[:400]}")


print("== 1. status ==")
r = T.run(action="status")
check("status 在线", r.get("ok") and r.get("comfyuiVersion"), json.dumps(r, ensure_ascii=False)[:300])
print("   version:", r.get("comfyuiVersion"), "| queue:", r.get("queue"))

print("== 2. nodeInfo ==")
r = T.run(action="nodeInfo", nodeType="KSampler")
check("nodeInfo KSampler", r.get("ok") and "seed" in json.dumps(r), str(r)[:200])
r = T.run(action="nodeInfo", keyword="lora")
check("nodeInfo keyword 搜索", r.get("ok") and r.get("total", 0) > 0, str(r)[:200])

print("== 3. listWorkflows ==")
r = T.run(action="listWorkflows")
check("listWorkflows", r.get("ok") and isinstance(r.get("drafts"), list), str(r)[:300])
print("   drafts:", r.get("drafts"), "| template:", r.get("template"))

print("== 4. inspectWorkflow（auto 源）==")
r = T.run(action="inspectWorkflow")
check("inspectWorkflow auto", r.get("ok") and r.get("nodeCount", 0) > 0, str(r)[:400])
print("   source:", r.get("source"), "| nodes:", r.get("nodeCount"),
      "| promptNodes:", r.get("promptNodes"))

print("== 5. UI->API 转换（真实草稿）==")
draft_api = None
try:
    names = T._list_userdata_workflows(BASE)
    check("userdata 工作流列表非空", len(names) >= 1, str(names))
    if names:
        prefer = [n for n in names if n.endswith("Unsaved Workflow.json")] or names[:1]
        ui = T._fetch_userdata_workflow(BASE, prefer[0])
        oi = T._get_object_info(BASE)
        draft_api = T._ui_to_api(ui, oi)
        check("UI->API 转换", len(draft_api) > 0, f"nodes={len(draft_api)}")
        pos, neg = T._find_prompt_nodes(draft_api)
        check("提示词节点定位", len(pos) >= 1 or len(neg) >= 1, f"pos={pos} neg={neg}")
        print("   草稿节点类型:", sorted({n['class_type'] for n in draft_api.values()}))
except Exception as e:
    check("UI->API 转换", False, repr(e))

print("== 6. API->UI 转换 + userdata 保存/读回/往返 ==")
TEST_NAME = "Agent 自测画布.json"
try:
    tmpl = T._build_template(BASE, {})
    check("内置模板构建（三件套/checkpoint 自动）", len(tmpl) >= 7, str(tmpl)[:300])
    oi = T._get_object_info(BASE)
    ui2 = T._api_to_ui(tmpl, oi, title=TEST_NAME)
    check("API->UI 转换", len(ui2.get("nodes", [])) == len(tmpl)
          and len(ui2.get("links", [])) > 0, f"nodes={len(ui2.get('nodes', []))} links={len(ui2.get('links', []))}")
    saved = T._save_userdata_workflow(BASE, TEST_NAME, ui2)
    check("保存到 userdata", saved in T._list_userdata_workflows(BASE))
    back = T._fetch_userdata_workflow(BASE, saved)
    api3 = T._ui_to_api(back, oi)
    check("UI->API 往返一致", len(api3) == len(tmpl), f"{len(api3)} vs {len(tmpl)}")
    ok_vals = all(
        api3[n].get("inputs", {}).get(f) == tmpl[n]["inputs"].get(f)
        for n in tmpl for f in ("steps", "cfg", "width", "height")
        if f in tmpl[n]["inputs"]
    )
    check("往返后 widget 值保真", ok_vals)
    T._delete_userdata_workflow(BASE, saved)
    check("删除测试画布", saved not in T._list_userdata_workflows(BASE))
except Exception as e:
    check("API->UI + userdata 链路", False, repr(e))

print("== 7. generate 端到端（auto 源，真实出图）==")
t0 = time.time()
r = T.run(action="generate",
          prompt="a cute cat sitting by a window, anime style, best quality",
          negativePrompt="worst quality, low quality",
          steps=8, cfg=4.0, width=512, height=512, timeout=300)
ok = r.get("ok") and r.get("file") and Path(str(r["file"])).exists()
check("generate 端到端出图", ok, json.dumps(r, ensure_ascii=False)[:500])
print("   source:", r.get("source"), "| canvas:", r.get("canvas"),
      "| seed:", r.get("seed"), "| elapsed:", r.get("elapsedSeconds"), "s")
print("   file:", r.get("file"))

print("== 8. drawCanvas 模板绘制 + 立即出图 ==")
t0 = time.time()
r = T.run(action="drawCanvas", saveName="Agent 模板画布", run=True,
          prompt="a silver-haired girl standing in a flower garden, anime style, best quality",
          negativePrompt="worst quality, low quality",
          steps=8, cfg=4.0, width=512, height=512, timeout=300)
ok = r.get("ok") and r.get("file") and Path(str(r["file"])).exists()
check("drawCanvas 模板出图", ok, json.dumps(r, ensure_ascii=False)[:500])
check("drawCanvas 画布已保存", bool(r.get("savedTo")), str(r.get("saveWarning")))
print("   mode:", r.get("mode"), "| nodes:", r.get("nodeCount"),
      "| savedTo:", r.get("savedTo"), "| elapsed:", r.get("elapsedSeconds"), "s")
try:
    T._delete_userdata_workflow(BASE, "Agent 模板画布.json")
except Exception:
    pass

print(f"\n==== 结果: {PASS} PASS / {FAIL} FAIL ====")
raise SystemExit(1 if FAIL else 0)