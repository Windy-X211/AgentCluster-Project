"""SolidWorks 建模插件 —— 连接本机 SolidWorks 实时 3D 建模（零件/装配体/工程图）。

通过官方 COM API（pywin32 + makepy 静态绑定）驱动 SolidWorks：未运行时自动启动，
建模过程在 SolidWorks 界面实时可见。所有长度参数单位为毫米（mm），角度为度，内部换算为米/弧度。
"""

import json
import math
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import pythoncom
import win32com.client
from win32com.client import VARIANT

_PLUGIN_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _PLUGIN_DIR.parent.parent
_OUTPUT_DIR = _PROJECT_ROOT / "outputs" / "solidworks"

MM = 0.001
_LAUNCH_WAIT = 150
_NEWDOC_RETRY = 10

END_BLIND = 0
END_THROUGH_ALL = 1
START_SKETCH_PLANE = 0
SAVE_SILENT = 1
TPL_PART = 8
TPL_ASM = 9
TPL_DRW = 10
PAPER_CODE = {"A3": 8, "A4": 6}
PAPER_SIZE = {"A3": (0.42, 0.297), "A4": (0.21, 0.297)}
MATE_TYPES = {
    "coincident": 0, "concentric": 1, "perpendicular": 2, "parallel": 3,
    "tangent": 4, "distance": 5, "angle": 6, "symmetric": 8, "lock": 16,
}
DOC_TYPE = {1: "零件", 2: "装配体", 3: "工程图"}
PLANE_IDX = {"front": 0, "top": 1, "right": 2}

_MOD = None


class _SwError(Exception):
    pass


def _byref_i4() -> VARIANT:
    return VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)


def _mod():
    global _MOD
    if _MOD is not None:
        return _MOD
    from win32com.client import gencache
    m = gencache.GetModuleForProgID("SldWorks.Application")
    if m is None:
        import win32com.client.selecttlb as selecttlb
        for t in selecttlb.EnumTlbs():
            name = (t.name or "").lower()
            if "sldworks" in name and "type library" in name:
                m = gencache.EnsureModule(t.clsid, t.lcid, t.major, t.minor)
                if m is not None:
                    break
    if m is None:
        raise _SwError("无法加载 SolidWorks 类型库绑定（请确认已安装 SolidWorks）")
    _MOD = m
    return m


def _wrap(cls_name: str, obj):
    if obj is None:
        return None
    ole = getattr(obj, "_oleobj_", obj)
    return getattr(_mod(), cls_name)(ole)


def _parse_json(v: Any, default: Any = None) -> Any:
    if v is None or v == "":
        return default
    if isinstance(v, (list, dict)):
        return v
    try:
        return json.loads(str(v))
    except Exception:
        raise _SwError(f"JSON 解析失败：{v!r}")


def _mm(v: Any, name: str, default: float | None = None) -> float:
    if v is None or v == "":
        if default is None:
            raise _SwError(f"缺少参数 {name}")
        return default
    return float(v) * MM


def _point3(v: Any, name: str) -> list[float]:
    p = _parse_json(v)
    if not isinstance(p, (list, tuple)) or len(p) < 3:
        raise _SwError(f"{name} 需要 [x, y, z] 坐标（mm）")
    return [float(p[0]) * MM, float(p[1]) * MM, float(p[2]) * MM]


def _point2(v: Any, name: str) -> list[float]:
    p = _parse_json(v)
    if not isinstance(p, (list, tuple)) or len(p) < 2:
        raise _SwError(f"{name} 需要 [x, y] 坐标（mm）")
    return [float(p[0]) * MM, float(p[1]) * MM]


def _points3(v: Any, name: str) -> list[list[float]]:
    pts = _parse_json(v)
    if not pts:
        raise _SwError(f"缺少参数 {name}（[[x,y,z],...]）")
    return [_point3(p, name) for p in pts]


def _sw_running() -> bool:
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq SLDWORKS.exe"],
                             capture_output=True, text=True, timeout=15).stdout
        return "SLDWORKS" in out.upper()
    except Exception:
        return False


def _get_sw(auto_launch: bool = True):
    try:
        pythoncom.CoInitialize()
    except Exception:
        pass
    was_running = _sw_running()
    if not was_running and not auto_launch:
        raise _SwError("SolidWorks 未运行。传 autoLaunch=true 可自动启动")
    sw_dyn = win32com.client.Dispatch("SldWorks.Application")
    if not was_running:
        deadline = time.time() + _LAUNCH_WAIT
        while time.time() < deadline:
            try:
                if sw_dyn.RevisionNumber:
                    break
            except Exception:
                pass
            time.sleep(2)
        else:
            raise _SwError(f"等待 SolidWorks 就绪超时（{_LAUNCH_WAIT}s）")
    sw = _wrap("ISldWorks", sw_dyn)
    try:
        sw.Visible = True
    except Exception:
        pass
    return sw, was_running


def _require_model(sw, want_type: int | None = None):
    model = _wrap("IModelDoc2", sw.ActiveDoc)
    if not model:
        raise _SwError("SolidWorks 中没有打开的文档，请先执行 newPart/newAssembly/newDrawing")
    t = model.GetType()
    if want_type is not None and t != want_type:
        raise _SwError(f"当前活动文档是{DOC_TYPE.get(t, t)}，需要{DOC_TYPE.get(want_type, want_type)}")
    return model


def _ext(model):
    return _wrap("IModelDocExtension", model.Extension)


def _select(model, name: str, sel_type: str, x: float = 0.0, y: float = 0.0, z: float = 0.0,
            append: bool = False, mark: int = 0) -> bool:
    return bool(_ext(model).SelectByID2(name, sel_type, x, y, z, append, mark, None, 0))


def _iter_features(model):
    feat = _wrap("IFeature", model.FirstFeature())
    while feat:
        yield feat
        feat = _wrap("IFeature", feat.GetNextFeature())


def _plane_name(model, plane: str) -> str:
    idx = PLANE_IDX.get(str(plane).lower())
    if idx is None:
        raise _SwError(f"未知基准面 {plane}，可选 front/top/right")
    names = [f.Name for f in _iter_features(model) if f.GetTypeName2() == "RefPlane"]
    if idx >= len(names):
        raise _SwError(f"找不到基准面（{plane}），请确认文档为新建零件")
    return names[idx]


def _last_sketch_name(model) -> str | None:
    last = None
    for f in _iter_features(model):
        if f.GetTypeName2() in ("ProfileFeature", "3DProfileFeature", "Sketch"):
            last = f.Name
    return last


def _feature_tree(model) -> list[dict]:
    out = []
    for f in _iter_features(model):
        try:
            out.append({"name": f.Name, "type": f.GetTypeName2()})
        except Exception:
            break
    return out


def _template(sw, pref: int, ext: str, paper: str | None = None) -> str:
    tpl = ""
    try:
        tpl = str(sw.GetUserPreferenceStringValue(pref) or "")
    except Exception:
        pass
    if tpl and Path(tpl).exists():
        return tpl
    for d in sorted(Path(r"C:\ProgramData\SolidWorks").glob("SOLIDWORKS */templates"), reverse=True):
        if paper:
            hits = sorted(d.glob(f"*{paper.lower()}*.{ext}")) or sorted(d.glob(f"*.{ext}"))
        else:
            hits = sorted(d.glob(f"*.{ext}"))
        if hits:
            return str(hits[0])
    if tpl:
        return tpl
    raise _SwError("未找到 SolidWorks 默认模板（零件/装配体/工程图）")


def _new_doc(sw, pref: int, ext: str, paper: str | None = None):
    tpl = _template(sw, pref, ext, paper=paper)
    if paper:
        code = PAPER_CODE.get(paper)
        if code is None:
            raise _SwError(f"未知图纸幅面 {paper}，可选 A3/A4")
        w, h = PAPER_SIZE[paper]
        model = sw.NewDocument(tpl, code, w, h)
    else:
        model = sw.NewDocument(tpl, 0, 0, 0)
        for _ in range(_NEWDOC_RETRY):
            if model:
                break
            time.sleep(3)
            model = sw.NewDocument(tpl, 0, 0, 0)
    if not model:
        raise _SwError(f"新建文档失败（模板：{tpl}）")
    return _wrap("IModelDoc2", model)


def _resolve_model_path(v: Any) -> str:
    p = str(v or "").strip().strip('"')
    if not p:
        raise _SwError("缺少模型路径参数 modelPath")
    path = Path(p)
    if not path.is_absolute():
        cand = _OUTPUT_DIR / p
        if cand.suffix == "":
            cand = cand.with_suffix(".SLDPRT")
        path = cand
    if not path.exists():
        raise _SwError(f"模型文件不存在：{path}")
    return str(path.resolve())


def _safe_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]', "_", str(name or "").strip())
    return name or f"sw_{int(time.time())}"


def _feat_name(feat) -> str | None:
    try:
        return feat.Name if feat else None
    except Exception:
        return None


def _zoom(model) -> None:
    try:
        model.ViewZoomtofit2()
    except Exception:
        pass


# ---------------------------------------------------------------- 零件：文档

def _handle_status(k: dict) -> dict:
    if not _sw_running():
        return {"ok": True, "action": "status", "running": False,
                "message": "SolidWorks 未运行",
                "hint": "执行 newPart 等建模命令会自动启动 SolidWorks"}
    try:
        sw, _ = _get_sw(auto_launch=True)
    except _SwError as e:
        return {"ok": True, "action": "status", "running": False, "message": str(e)}
    info: dict[str, Any] = {"ok": True, "action": "status", "running": True}
    try:
        info["version"] = str(sw.RevisionNumber())
    except Exception:
        pass
    try:
        model = _wrap("IModelDoc2", sw.ActiveDoc)
        if model:
            info["activeDoc"] = {"title": str(model.GetTitle()),
                                 "type": DOC_TYPE.get(model.GetType(), model.GetType()),
                                 "path": str(model.GetPathName())}
    except Exception:
        pass
    return info


def _handle_new_part(k: dict) -> dict:
    sw, was_running = _get_sw(k.get("autoLaunch") is not False)
    model = _new_doc(sw, TPL_PART, "prtdot")
    _zoom(model)
    return {"ok": True, "action": "newPart", "wasRunning": was_running,
            "title": str(model.GetTitle()),
            "hint": "已新建零件，可用 sketch 画草图、extrude/revolve 生成特征"}


def _handle_new_assembly(k: dict) -> dict:
    sw, was_running = _get_sw(k.get("autoLaunch") is not False)
    model = _new_doc(sw, TPL_ASM, "asmdot")
    _zoom(model)
    return {"ok": True, "action": "newAssembly", "wasRunning": was_running,
            "title": str(model.GetTitle()),
            "hint": "已新建装配体，可用 insertComponent 插入零件、mate 添加配合"}


def _handle_new_drawing(k: dict) -> dict:
    sw, was_running = _get_sw(k.get("autoLaunch") is not False)
    paper = str(k.get("paperSize") or "A3").upper()
    model = _new_doc(sw, TPL_DRW, "drwdot", paper=paper)
    return {"ok": True, "action": "newDrawing", "wasRunning": was_running,
            "paperSize": paper, "title": str(model.GetTitle()),
            "hint": "已新建工程图，可用 views 从零件/装配体生成三视图、autoDim 自动标注"}


# ---------------------------------------------------------------- 零件：草图

def _handle_sketch(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw, 1)
    plane = str(k.get("plane") or "front").lower()
    segments = _parse_json(k.get("segments"), [])
    if not segments:
        raise _SwError("缺少 segments（草图段 JSON 数组）")
    pname = _plane_name(model, plane)
    if not _select(model, pname, "PLANE"):
        raise _SwError(f"无法选中基准面 {pname}")
    sk = _wrap("ISketchManager", model.SketchManager)
    sk.InsertSketch(True)
    drawn = 0
    for seg in segments:
        t = str(seg.get("type", "")).lower()
        if t == "line":
            x1, y1 = _point2([seg.get("x1"), seg.get("y1")], "line x1/y1")
            x2, y2 = _point2([seg.get("x2"), seg.get("y2")], "line x2/y2")
            sk.CreateLine(x1[0], x1[1], 0, x2[0], x2[1], 0)
            drawn += 1
        elif t == "circle":
            c = _point2([seg.get("cx"), seg.get("cy")], "circle cx/cy")
            r = _mm(seg.get("r"), "circle r")
            sk.CreateCircle(c[0], c[1], 0, c[0] + r, c[1], 0)
            drawn += 1
        elif t in ("rect", "rectangle"):
            p1 = _point2([seg.get("x1"), seg.get("y1")], "rect x1/y1")
            p2 = _point2([seg.get("x2"), seg.get("y2")], "rect x2/y2")
            sk.CreateCornerRectangle(p1[0], p1[1], 0, p2[0], p2[1], 0)
            drawn += 1
        elif t == "polygon":
            c = _point2([seg.get("cx"), seg.get("cy")], "polygon cx/cy")
            r = _mm(seg.get("r"), "polygon r")
            sides = int(seg.get("sides") or 6)
            if sides < 3:
                raise _SwError("polygon sides 至少为 3")
            pts = [(c[0] + r * math.cos(2 * math.pi * i / sides),
                    c[1] + r * math.sin(2 * math.pi * i / sides)) for i in range(sides)]
            for i in range(sides):
                a, b = pts[i], pts[(i + 1) % sides]
                sk.CreateLine(a[0], a[1], 0, b[0], b[1], 0)
            drawn += 1
        elif t == "arc":
            c = _point2([seg.get("cx"), seg.get("cy")], "arc cx/cy")
            r = _mm(seg.get("r"), "arc r")
            a1 = math.radians(float(seg.get("startAngle", 0)))
            a2 = math.radians(float(seg.get("endAngle", 90)))
            x1, y1 = c[0] + r * math.cos(a1), c[1] + r * math.sin(a1)
            x2, y2 = c[0] + r * math.cos(a2), c[1] + r * math.sin(a2)
            sk.CreateArc(c[0], c[1], 0, x1, y1, 0, x2, y2, 0, 1)
            drawn += 1
        elif t == "centerline":
            p1 = _point2([seg.get("x1"), seg.get("y1")], "centerline x1/y1")
            p2 = _point2([seg.get("x2"), seg.get("y2")], "centerline x2/y2")
            sk.CreateCenterLine(p1[0], p1[1], 0, p2[0], p2[1], 0)
            drawn += 1
        else:
            raise _SwError(f"未知草图段类型 {t}，可选 line/circle/rect/polygon/arc/centerline")
    sk.InsertSketch(True)
    _zoom(model)
    sname = _last_sketch_name(model)
    return {"ok": True, "action": "sketch", "plane": plane, "segments": len(segments),
            "entities": drawn, "sketchName": sname,
            "hint": "草图已完成，可用 extrude/revolve 生成特征"}


def _select_last_sketch(model) -> str:
    sname = _last_sketch_name(model)
    if not sname:
        raise _SwError("找不到草图，请先执行 sketch")
    if not _select(model, sname, "SKETCH"):
        raise _SwError(f"无法选中草图 {sname}")
    return sname


def _cut_feature(fm, depth: float, through: bool):
    t1 = END_THROUGH_ALL if through else END_BLIND
    args = [True, False, False, t1, t1, depth, depth,
            False, False, False, False, 0, 0,
            False, False, False, False, False,
            True, True, False, False, False,
            START_SKETCH_PLANE, 0, False]
    feat = fm.FeatureCut3(*args)
    flipped = False
    if not feat:
        args[2] = True
        feat = fm.FeatureCut3(*args)
        flipped = True
    return feat, flipped


# ---------------------------------------------------------------- 零件：特征

def _handle_extrude(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw, 1)
    depth = _mm(k.get("depth"), "depth", 10.0)
    cut = bool(k.get("cut"))
    both = bool(k.get("bothDirections"))
    through = bool(k.get("throughAll"))
    sname = _select_last_sketch(model)
    fm = _wrap("IFeatureManager", model.FeatureManager)
    t1 = END_THROUGH_ALL if through else END_BLIND
    d1 = depth
    d2 = depth if both else 0.0
    sd = not both
    flipped = False
    if cut:
        feat, flipped = _cut_feature(fm, depth if not through else 0.0, through)
    else:
        feat = fm.FeatureExtrusion3(sd, False, False, t1, t1, d1, d2,
                                    False, False, False, False, 0, 0,
                                    False, False, False, False, True,
                                    True, True, START_SKETCH_PLANE, 0, False)
    name = _feat_name(_wrap("IFeature", feat))
    if not name:
        raise _SwError(f"{'切除' if cut else '凸台'}拉伸失败，请检查草图是否闭合、深度是否有效")
    _zoom(model)
    return {"ok": True, "action": "extrude", "cut": cut, "throughAll": through,
            "depthMm": depth / MM, "featureName": name, "sketchName": sname,
            "flippedDirection": flipped}


def _handle_revolve(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw, 1)
    cut = bool(k.get("cut"))
    angle_deg = float(k.get("angle") or 360)
    angle = math.radians(angle_deg)
    sname = _select_last_sketch(model)
    fm = _wrap("IFeatureManager", model.FeatureManager)
    feat = fm.FeatureRevolve2(True, True, False, cut, False, True,
                              END_BLIND, END_BLIND, angle, 0,
                              False, False, 0, 0, 0, 0, 0,
                              True, True, False)
    name = _feat_name(_wrap("IFeature", feat))
    if not name:
        raise _SwError("旋转失败：草图需为闭合轮廓且包含一条 centerline（旋转轴），轮廓不得与轴线交叉")
    _zoom(model)
    return {"ok": True, "action": "revolve", "cut": cut, "angle": angle_deg,
            "featureName": name, "sketchName": sname}


def _handle_fillet(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw, 1)
    radius = _mm(k.get("radius"), "radius")
    pts = _points3(k.get("points"), "points")
    for i, p in enumerate(pts):
        if not _select(model, "", "EDGE", p[0], p[1], p[2], append=i > 0, mark=1):
            raise _SwError(f"无法在坐标 {p} 处拾取到边，请给出边上的精确坐标（mm）")
    fm = _wrap("IFeatureManager", model.FeatureManager)
    feat = fm.FeatureFillet3(195, radius, 0, 0, 0, 0, 0,
                             None, None, None, None, None, None, None)
    name = _feat_name(_wrap("IFeature", feat))
    if not name:
        raise _SwError(f"圆角失败：半径 {radius / MM}mm 可能过大或所选边无法圆角")
    _zoom(model)
    return {"ok": True, "action": "fillet", "radiusMm": radius / MM,
            "edges": len(pts), "featureName": name}


def _handle_chamfer(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw, 1)
    dist = _mm(k.get("chamferDistance"), "chamferDistance")
    dist2 = _mm(k.get("chamferDistance2"), "chamferDistance2", 0.0)
    angle_deg = float(k.get("chamferAngle") or 0)
    pts = _points3(k.get("points"), "points")
    before = {f.Name for f in _iter_features(model)}
    for i, p in enumerate(pts):
        if not _select(model, "", "EDGE", p[0], p[1], p[2], append=i > 0, mark=1):
            raise _SwError(f"无法在坐标 {p} 处拾取到边")
    if dist2 > 0:
        ctype, width, ang, other = 2, dist, 0.0, dist2
    elif angle_deg > 0:
        ctype, width, ang, other = 1, dist, math.radians(angle_deg), 0.0
    else:
        ctype, width, ang, other = 16, dist, 0.0, 0.0
    model.FeatureChamferType(ctype, width, ang, False, other, 0, 0, 0)
    new_feats = [f.Name for f in _iter_features(model) if f.Name not in before]
    if not new_feats:
        raise _SwError("倒角失败，请检查所选边与距离参数")
    _zoom(model)
    return {"ok": True, "action": "chamfer",
            "chamferType": {16: "等距距离", 2: "距离-距离", 1: "角度-距离"}.get(ctype),
            "distanceMm": dist / MM, "edges": len(pts), "featureName": new_feats[-1]}


def _handle_hole(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw, 1)
    plane = str(k.get("plane") or "front").lower()
    center = _point2(k.get("center"), "center")
    dia = _mm(k.get("diameter"), "diameter")
    depth = _mm(k.get("depth"), "depth", 10.0)
    through = bool(k.get("throughAll"))
    pname = _plane_name(model, plane)
    if not _select(model, pname, "PLANE"):
        raise _SwError(f"无法选中基准面 {pname}")
    sk = _wrap("ISketchManager", model.SketchManager)
    sk.InsertSketch(True)
    sk.CreateCircle(center[0], center[1], 0, center[0] + dia / 2, center[1], 0)
    sk.InsertSketch(True)
    sname = _select_last_sketch(model)
    fm = _wrap("IFeatureManager", model.FeatureManager)

    feat, flipped = _cut_feature(fm, depth, through)
    name = _feat_name(_wrap("IFeature", feat))
    if not name:
        raise _SwError("打孔失败：请确认孔位置在实体范围内、直径/深度有效")
    _zoom(model)
    return {"ok": True, "action": "hole", "plane": plane, "diameterMm": dia / MM,
            "depthMm": depth / MM, "throughAll": through,
            "featureName": name, "sketchName": sname}


def _handle_shell(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw, 1)
    thickness = _mm(k.get("thickness"), "thickness")
    pts = _points3(k.get("openFaces"), "openFaces")
    before = {f.Name for f in _iter_features(model)}
    for i, p in enumerate(pts):
        if not _select(model, "", "FACE", p[0], p[1], p[2], append=i > 0, mark=1):
            raise _SwError(f"无法在坐标 {p} 处拾取到开口面")
    model.InsertFeatureShell(thickness, False)
    new_feats = [f.Name for f in _iter_features(model) if f.Name not in before]
    if not new_feats:
        raise _SwError(f"抽壳失败：厚度 {thickness / MM}mm 可能过大或所选面无法抽壳")
    _zoom(model)
    return {"ok": True, "action": "shell", "thicknessMm": thickness / MM,
            "openFaces": len(pts), "featureName": new_feats[-1]}


def _handle_mirror(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw, 1)
    mirror_plane = str(k.get("mirrorPlane") or "front").lower()
    features = _parse_json(k.get("features"), [])
    if not features:
        raise _SwError("缺少 features（要镜像的特征名列表，可用 tree 查询特征名）")
    before = {f.Name for f in _iter_features(model)}
    for i, f in enumerate(features):
        if not _select(model, str(f), "BODYFEATURE", append=i > 0, mark=1):
            raise _SwError(f"无法选中特征 {f}（可用 tree 查询特征名）")
    pname = _plane_name(model, mirror_plane)
    if not _select(model, pname, "PLANE", append=True, mark=1):
        raise _SwError(f"无法选中镜像基准面 {pname}")
    fm = _wrap("IFeatureManager", model.FeatureManager)
    feat = fm.InsertMirrorFeature2(True, False, True, False, 0)
    name = _feat_name(_wrap("IFeature", feat))
    new_feats = [f.Name for f in _iter_features(model) if f.Name not in before]
    if not name and not new_feats:
        raise _SwError("镜像失败：请确认特征名与基准面有效")
    _zoom(model)
    return {"ok": True, "action": "mirror", "mirrorPlane": mirror_plane,
            "features": [str(f) for f in features], "featureName": new_feats[-1]}


def _handle_pattern(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw, 1)
    ptype = str(k.get("patternType") or "linear").lower()
    features = _parse_json(k.get("features"), [])
    if not features:
        raise _SwError("缺少 features（要阵列的特征名列表）")
    count = int(k.get("count") or 2)
    if count < 2:
        raise _SwError("count 至少为 2")
    fm = _wrap("IFeatureManager", model.FeatureManager)
    for f in features:
        if not _select(model, str(f), "BODYFEATURE", append=True, mark=1):
            raise _SwError(f"无法选中特征 {f}")
    if ptype == "linear":
        spacing = _mm(k.get("spacing"), "spacing")
        dp = _point3(k.get("directionPoint"), "directionPoint")
        if not _select(model, "", "EDGE", dp[0], dp[1], dp[2], append=True, mark=2):
            raise _SwError(f"无法在坐标拾取到方向边 {dp}")
        feat = fm.FeatureLinearPattern4(count, spacing, 1, 0.01,
                                        False, False, "", "", True, False,
                                        False, False, False, False, False, False,
                                        0, 0, 0, 0)
    elif ptype == "circular":
        total_angle = float(k.get("totalAngle") or 360)
        ap = _point3(k.get("axisPoint"), "axisPoint")
        ok = _select(model, "", "AXIS", ap[0], ap[1], ap[2], append=True, mark=1)
        if not ok:
            ok = _select(model, "", "AXISTEMP", ap[0], ap[1], ap[2], append=True, mark=1)
        if not ok:
            raise _SwError(f"无法在坐标拾取到旋转轴 {ap}（可给圆柱面/圆锥面上的点，或先创建基准轴）")
        feat = fm.FeatureCircularPattern3(count, total_angle, False, "", True, False)
    else:
        raise _SwError("patternType 可选 linear/circular")
    name = _feat_name(_wrap("IFeature", feat))
    if not name:
        raise _SwError("阵列失败：请检查特征名、方向/轴参考与间距参数")
    _zoom(model)
    return {"ok": True, "action": "pattern", "patternType": ptype, "count": count,
            "featureName": name}


# ---------------------------------------------------------------- 保存/测量

def _handle_save(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw)
    fmt = str(k.get("format") or "SLDPRT").upper()
    ext_map = {"SLDPRT": "SLDPRT", "SLDASM": "SLDASM", "SLDDRW": "SLDDRW",
               "STEP": "STEP", "STL": "STL", "IGES": "IGS", "PARASOLID": "X_T"}
    ext = ext_map.get(fmt)
    if not ext:
        raise _SwError(f"未知格式 {fmt}，可选 {sorted(ext_map)}")
    name = _safe_name(k.get("fileName") or f"sw_{int(time.time())}")
    _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    path = _OUTPUT_DIR / f"{name}.{ext}"
    try:
        err_code = int(model.SaveAs3(str(path), 0, SAVE_SILENT))
    except Exception as e:
        raise _SwError(f"保存失败：{e}")
    if err_code != 0 or not path.exists():
        raise _SwError(f"保存失败（错误码 {err_code}），请检查文件是否被占用或格式是否受支持")
    return {"ok": True, "action": "save", "format": fmt, "path": str(path),
            "sizeBytes": path.stat().st_size, "saveError": err_code}


def _handle_measure(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw)
    doc_type = model.GetType()
    if doc_type == 1:
        part = _wrap("IPartDoc", model._oleobj_)
        body = part.GetProcessedBody()
        if not body:
            raise _SwError("零件中没有实体")
        box = list(body.GetBodyBox())

    elif doc_type == 2:
        asm = _wrap("IAssemblyDoc", model._oleobj_)
        box = list(asm.GetBox(False, False))
    else:
        raise _SwError("measure 仅支持零件与装配体文档")
    if not box or len(box) < 6:
        raise _SwError("无法获取包围盒（文档中可能没有实体）")
    size = [(box[i + 3] - box[i]) / MM for i in range(3)]
    out: dict[str, Any] = {
        "ok": True, "action": "measure",
        "boundingBoxMm": {
            "min": [box[0] / MM, box[1] / MM, box[2] / MM],
            "max": [box[3] / MM, box[4] / MM, box[5] / MM],
            "size": size,
        },
    }
    try:
        mp = _wrap("IMassProperty", _ext(model).CreateMassProperty())
        out["massKg"] = round(float(mp.Mass), 6)
        out["volumeMm3"] = round(float(mp.Volume) / (MM ** 3), 3)
        out["surfaceAreaMm2"] = round(float(mp.SurfaceArea) / (MM ** 2), 3)
        com = mp.CenterOfMass
        out["centerOfMassMm"] = [round(com[0] / MM, 4), round(com[1] / MM, 4), round(com[2] / MM, 4)]
    except Exception:
        pass
    return out


def _handle_tree(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw)
    feats = _feature_tree(model)
    return {"ok": True, "action": "tree", "count": len(feats), "features": feats}


# ---------------------------------------------------------------- 装配体

def _handle_insert_component(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    asm = _wrap("IAssemblyDoc", _require_model(sw, 2)._oleobj_)
    mpath = _resolve_model_path(k.get("modelPath"))
    pos = _point3(k.get("position") or [0, 0, 0], "position")
    comp = _wrap("IComponent2", asm.AddComponent5(mpath, 0, "", False, "", pos[0], pos[1], pos[2]))
    cname = None
    try:
        cname = comp.Name
    except Exception:
        pass
    if not cname:
        raise _SwError(f"插入零件失败：{mpath}")
    return {"ok": True, "action": "insertComponent", "modelPath": mpath,
            "componentName": cname,
            "positionMm": [p / MM for p in pos],
            "hint": "可用 mate 添加配合（实体用坐标拾取）"}


def _handle_mate(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    model = _require_model(sw, 2)
    asm = _wrap("IAssemblyDoc", model._oleobj_)
    mtype = str(k.get("mateType") or "coincident").lower()
    code = MATE_TYPES.get(mtype)
    if code is None:
        raise _SwError(f"未知配合类型 {mtype}，可选 {sorted(MATE_TYPES)}")
    ents = _points3(k.get("entities"), "entities")
    if len(ents) < 2:
        raise _SwError("mate 需要 entities 至少两个拾取坐标 [[x,y,z],...]（mm）")
    for i, p in enumerate(ents):
        ok = _select(model, "", "FACE", p[0], p[1], p[2], append=i > 0, mark=1)
        if not ok:
            ok = _select(model, "", "EDGE", p[0], p[1], p[2], append=i > 0, mark=1)
        if not ok:
            ok = _select(model, "", "VERTEX", p[0], p[1], p[2], append=i > 0, mark=1)
        if not ok:
            raise _SwError(f"无法在坐标 {p} 处拾取到配合实体（面/边/顶点）")
    dist = _mm(k.get("mateDistance"), "mateDistance", 0.0)
    ang = math.radians(float(k.get("mateAngle") or 0))
    result = asm.AddMate3(code, 0, False, dist, 0, 0, 1, 1, ang, 0, 0, False)
    if isinstance(result, tuple):
        mate_raw, err_code = result[0], result[1]
    else:
        mate_raw, err_code = result, 0
    if not mate_raw:
        raise _SwError(f"添加配合失败（错误码 {err_code}），请检查实体拾取坐标与配合类型")
    return {"ok": True, "action": "mate", "mateType": mtype,
            "entities": len(ents), "mateError": int(err_code),
            "hint": "errCode 非 0 时配合仍可能已创建，可用 tree 查看特征树确认"}


# ---------------------------------------------------------------- 工程图

def _handle_views(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    drw = _wrap("IDrawingDoc", _require_model(sw, 3)._oleobj_)
    mpath = _resolve_model_path(k.get("modelPath"))
    proj = str(k.get("projection") or "third").lower()
    if proj == "third":
        ok = bool(drw.Create3rdAngleViews(mpath))
    elif proj == "first":
        ok = bool(drw.Create1stAngleViews(mpath))
    else:
        raise _SwError("projection 可选 first/third")
    if not ok:
        raise _SwError(f"生成三视图失败：{mpath}（请确认模型文件有效且为零件/装配体）")
    _zoom(_require_model(sw, 3))
    return {"ok": True, "action": "views", "projection": proj, "modelPath": mpath,
            "hint": "可用 autoDim 自动标注尺寸，save 保存工程图"}


def _handle_autodim(k: dict) -> dict:
    sw, _ = _get_sw(k.get("autoLaunch") is not False)
    drw = _wrap("IDrawingDoc", _require_model(sw, 3)._oleobj_)
    ok = bool(drw.InsertModelAnnotations(0, True, -1, True))
    if not ok:
        raise _SwError("自动标注失败：请先执行 views 生成视图")
    return {"ok": True, "action": "autoDim",
            "hint": "已从模型导入尺寸标注到所有视图"}


# ---------------------------------------------------------------- 入口

_ACTIONS = {
    "status": _handle_status,
    "newPart": _handle_new_part,
    "newAssembly": _handle_new_assembly,
    "newDrawing": _handle_new_drawing,
    "sketch": _handle_sketch,
    "extrude": _handle_extrude,
    "revolve": _handle_revolve,
    "fillet": _handle_fillet,
    "chamfer": _handle_chamfer,
    "hole": _handle_hole,
    "shell": _handle_shell,
    "mirror": _handle_mirror,
    "pattern": _handle_pattern,
    "save": _handle_save,
    "measure": _handle_measure,
    "tree": _handle_tree,
    "insertComponent": _handle_insert_component,
    "mate": _handle_mate,
    "views": _handle_views,
    "autoDim": _handle_autodim,
}


def run(action: str = "", **kwargs: Any) -> dict:
    if not action:
        return {"ok": False, "error": "action 不能为空"}
    handler = _ACTIONS.get(action)
    if not handler:
        return {"ok": False, "error": f"未知 action：{action}，可选：{sorted(_ACTIONS)}"}
    try:
        return handler(kwargs)
    except _SwError as e:
        return {"ok": False, "action": action, "error": str(e)}
    except Exception as e:
        return {"ok": False, "action": action, "error": f"执行 {action} 失败：{e}"}