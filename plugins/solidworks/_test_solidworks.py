"""SolidWorks 建模插件真机自测：启动真实 SolidWorks 跑通零件/装配体/工程图全链路。"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tool

RESULTS = []


def run_case(name, **kwargs):
    r = tool.run(**kwargs)
    ok = bool(r.get("ok"))
    RESULTS.append((name, ok))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {json.dumps(r, ensure_ascii=False, default=str)[:360]}")
    return r


def expect(name, cond, detail=""):
    RESULTS.append((f"断言:{name}", bool(cond)))
    print(f"[{'PASS' if cond else 'FAIL'}] 断言:{name} {detail}")
    return cond


def close(a, b, tol=0.5):
    return abs(a - b) <= tol


def main():
    print("=== 0. 清理残留文档（释放旧装配体对输出文件的引用） ===")
    import win32com.client
    try:
        sw = win32com.client.Dispatch("SldWorks.Application")
        sw.CloseAllDocuments(True)
        print("已关闭所有文档（含未保存）")
    except Exception as e:
        print("清理跳过:", e)

    print("=== 1. 状态探测（不启动） ===")
    st = run_case("status", action="status")
    print("running:", st.get("running"))

    print("=== 2. 新建零件（自动启动 SolidWorks） ===")
    r = run_case("newPart", action="newPart")
    expect("newPart 成功", r.get("ok"))

    print("=== 3. 草图：front 矩形 100x50 ===")
    r = run_case("sketch rect", action="sketch", plane="front",
                 segments=[{"type": "rect", "x1": -50, "y1": -25, "x2": 50, "y2": 25}])
    expect("sketch 成功", r.get("ok"))

    print("=== 4. 拉伸凸台 20mm ===")
    r = run_case("extrude", action="extrude", depth=20)
    expect("extrude 成功", r.get("ok"))

    print("=== 5. 测量包围盒 ===")
    r = run_case("measure", action="measure")
    if r.get("ok"):
        size = r["boundingBoxMm"]["size"]
        expect("包围盒 100x50x20", close(size[0], 100) and close(size[1], 50) and close(size[2], 20), str(size))
        vol_solid = r.get("volumeMm3")

    print("=== 6. 打贯穿孔 d=10 ===")
    r = run_case("hole", action="hole", plane="front", center=[0, 0], diameter=10, throughAll=True)
    expect("hole 成功", r.get("ok"))

    print("=== 7. 圆角 R3（顶面长边） ===")
    r = run_case("fillet", action="fillet", radius=3, points=[[0, 25, 20]])
    expect("fillet 成功", r.get("ok"))

    print("=== 8. 倒角 2mm（对边） ===")
    r = run_case("chamfer", action="chamfer", chamferDistance=2, points=[[0, -25, 20]])
    expect("chamfer 成功", r.get("ok"))

    print("=== 9. 特征树 ===")
    r = run_case("tree", action="tree")
    hole_feat = None
    if r.get("ok"):
        feats = [f["name"] for f in r["features"] if "切除" in f["name"]]
        if feats:
            hole_feat = feats[-1]
    expect("tree 拿到切除特征名", hole_feat is not None, f"hole_feat={hole_feat}")

    print("=== 10. 线性阵列孔 x3 间距 20 ===")
    if hole_feat:
        r = run_case("pattern linear", action="pattern", patternType="linear",
                     features=[hole_feat], count=3, spacing=20, directionPoint=[30, -25, 0])
        expect("pattern 成功", r.get("ok"))

    print("=== 11. 保存 SLDPRT/STEP/STL ===")
    r = run_case("save SLDPRT", action="save", fileName="swtest_part", format="SLDPRT")
    expect("SLDPRT 存在", r.get("ok") and Path(r["path"]).exists() if r.get("ok") else False)
    r = run_case("save STEP", action="save", fileName="swtest_part", format="STEP")
    expect("STEP 存在", r.get("ok") and Path(r["path"]).exists() if r.get("ok") else False)
    r = run_case("save STL", action="save", fileName="swtest_part", format="STL")
    expect("STL 存在", r.get("ok") and Path(r["path"]).exists() if r.get("ok") else False)

    print("=== 12. 旋转体：30 半径圆柱 ===")
    run_case("newPart revolve", action="newPart")
    r = run_case("sketch revolve", action="sketch", plane="front",
                 segments=[{"type": "rect", "x1": 0, "y1": 0, "x2": 30, "y2": 50},
                           {"type": "centerline", "x1": 0, "y1": -5, "x2": 0, "y2": 55}])
    expect("sketch revolve 成功", r.get("ok"))
    r = run_case("revolve", action="revolve")
    expect("revolve 成功", r.get("ok"))
    r = run_case("measure revolve", action="measure")
    if r.get("ok"):
        size = r["boundingBoxMm"]["size"]
        expect("旋转体包围盒 60x50x60", close(size[0], 60) and close(size[1], 50) and close(size[2], 60), str(size))

    print("=== 13. 镜像 ===")
    run_case("newPart mirror", action="newPart")
    run_case("sketch mirror", action="sketch", plane="front",
             segments=[{"type": "rect", "x1": 0, "y1": 0, "x2": 20, "y2": 20}])
    r = run_case("extrude mirror", action="extrude", depth=5)
    expect("extrude mirror 成功", r.get("ok"))
    boss_feat = (r.get("featureName") or "凸台-拉伸1") if r.get("ok") else "凸台-拉伸1"
    r = run_case("mirror", action="mirror", mirrorPlane="front", features=[boss_feat])
    expect("mirror 成功", r.get("ok"))
    r = run_case("measure mirror", action="measure")
    if r.get("ok"):
        size = r["boundingBoxMm"]["size"]
        expect("镜像后包围盒 40x20x5", close(size[0], 40) and close(size[1], 20) and close(size[2], 5), str(size))

    print("=== 14. 抽壳 ===")
    run_case("newPart shell", action="newPart")
    run_case("sketch shell", action="sketch", plane="front",
             segments=[{"type": "rect", "x1": -20, "y1": -20, "x2": 20, "y2": 20}])
    r = run_case("extrude shell", action="extrude", depth=20)
    expect("extrude shell 成功", r.get("ok"))
    r = run_case("shell", action="shell", thickness=2, openFaces=[[0, 0, 20]])
    expect("shell 成功", r.get("ok"))
    r = run_case("measure shell", action="measure")
    if r.get("ok"):
        expect("抽壳后体积小于实体", r.get("volumeMm3", 1e9) < 20000, f"volume={r.get('volumeMm3')}")

    print("=== 15. 装配体：插入零件 + 配合 ===")
    run_case("newAssembly", action="newAssembly")
    r = run_case("insertComponent 1", action="insertComponent", modelPath="swtest_part", position=[0, 0, 0])
    expect("插入零件1", r.get("ok"))
    r = run_case("insertComponent 2", action="insertComponent", modelPath="swtest_part", position=[0, 60, 0])
    expect("插入零件2", r.get("ok"))
    r = run_case("mate coincident", action="mate", mateType="coincident",
                 entities=[[0, 0, 20], [0, 60, 20]])
    expect("mate 成功", r.get("ok"))

    print("=== 16. 工程图：三视图 + 自动标注 ===")
    run_case("newDrawing", action="newDrawing", paperSize="A3")
    r = run_case("views", action="views", modelPath="swtest_part", projection="third")
    expect("views 成功", r.get("ok"))
    r = run_case("autoDim", action="autoDim")
    expect("autoDim 成功", r.get("ok"))
    r = run_case("save SLDDRW", action="save", fileName="swtest_drawing", format="SLDDRW")
    expect("SLDDRW 存在", r.get("ok") and Path(r["path"]).exists() if r.get("ok") else False)

    print("=== 17. 最终状态 ===")
    run_case("status final", action="status")

    total = len(RESULTS)
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\n========== 汇总：{passed}/{total} 通过 ==========")
    for name, ok in RESULTS:
        if not ok:
            print(f"  FAIL: {name}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())