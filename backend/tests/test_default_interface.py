"""默认模型接口（settings.default_model_interface）回归测试。

背景：这个字段早就在数据模型里，但后端各处「未指定接口」时都直接取
``model_interfaces`` 列表第 0 个（= 最早建的接口），导致设置页「设为默认」
形同虚设：改了默认，老智能体仍然调用旧接口。这里锁住统一解析链路。
"""
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


@pytest.fixture(autouse=True)
def _isolated_root(tmp_path, monkeypatch):
    """把 store 的数据根目录重定向到临时目录，避免污染真实用户数据。"""
    import core.store as store

    monkeypatch.setattr(store, "ROOT", tmp_path)
    yield


def _iface(iid: int, name: str, default_model: str, models: list[str] | None = None):
    return {
        "id": iid,
        "name": name,
        "url": f"http://{name}.example/v1",
        "api_key": "",
        "default_model": default_model,
        "models": models or [default_model],
    }


def _seed():
    from core.store import upsert
    upsert("model_interfaces", _iface(1, "old", "old-model"))
    upsert("model_interfaces", _iface(2, "new", "new-model"))


def _set_default(iid):
    from core.store import load, save
    cur = load("settings") or {}
    cur["default_model_interface"] = iid
    save("settings", cur)


def test_resolve_uses_settings_default_not_first_item():
    """核心回归：未指定接口时取设置页的默认接口，而不是列表第 0 个。"""
    from core.model_interfaces import resolve_interface, resolve_model

    _seed()
    _set_default(2)
    itf = resolve_interface()
    assert itf["id"] == 2
    assert itf["name"] == "new"
    assert resolve_model(itf) == "new-model"


def test_resolve_ignores_stale_default_and_falls_back():
    """设置的默认接口已被删除 → 回退到列表里第一个有 default_model 的接口。"""
    from core.model_interfaces import resolve_interface

    _seed()
    _set_default(99)
    assert resolve_interface()["id"] == 1


def test_resolve_without_setting_falls_back_to_first():
    """从未点过「设为默认」→ 兼容旧行为：列表第 0 个。"""
    from core.model_interfaces import resolve_interface

    _seed()
    assert resolve_interface()["id"] == 1


def test_explicit_interface_id_wins():
    """智能体显式指定接口 → 用指定的那个，不受默认接口影响。"""
    from core.model_interfaces import resolve_interface

    _seed()
    _set_default(2)
    assert resolve_interface(1)["id"] == 1
    assert resolve_interface("2")["id"] == 2  # 字符串 id 也能认


def test_switching_default_moves_pinned_agents():
    """切换默认接口后：原本指向旧默认的智能体改为「跟随默认」，旧默认模型被清空。"""
    from core.store import load, upsert
    from core.model_interfaces import on_default_changed

    _seed()
    _set_default(1)
    upsert("agents", {"id": 1, "name": "a1", "interface_id": 1, "model": ""})
    upsert("agents", {"id": 2, "name": "a2", "interface_id": 1, "model": "old-model"})
    upsert("agents", {"id": 3, "name": "a3", "interface_id": 2, "model": "new-model"})

    moved = on_default_changed(1, 2)
    assert moved == 2

    agents = {a["id"]: a for a in load("agents")}
    assert agents[1]["interface_id"] is None
    assert agents[1]["model"] == ""
    assert agents[2]["interface_id"] is None
    assert agents[2]["model"] == ""
    # 显式指向新默认的智能体不动
    assert agents[3]["interface_id"] == 2
    assert agents[3]["model"] == "new-model"


def test_switching_default_keeps_model_still_available():
    """新默认接口也有这个模型 → 只改接口指向，模型保留（少动用户数据）。"""
    from core.store import load, upsert
    from core.model_interfaces import on_default_changed

    _seed()
    upsert("model_interfaces", _iface(2, "new", "new-model", ["new-model", "shared-model"]))
    _set_default(1)
    upsert("agents", {"id": 1, "name": "a1", "interface_id": 1, "model": "shared-model"})

    on_default_changed(1, 2)
    agent = load("agents")[0]
    assert agent["interface_id"] is None
    assert agent["model"] == "shared-model"


def test_settings_put_switches_default_and_migrates_agents():
    """整条链路：设置页 PUT 改默认 → 解析换接口 + 指向旧默认的智能体改回跟随默认。"""
    from core.store import load, upsert
    from core.model_interfaces import resolve_interface

    _seed()
    _set_default(1)
    upsert("agents", {"id": 1, "name": "a1", "interface_id": 1, "model": ""})

    from api.settings import update_settings
    update_settings({"default_model_interface": 2})

    assert resolve_interface()["id"] == 2
    agent = load("agents")[0]
    assert agent["interface_id"] is None


def test_unrelated_settings_save_does_not_touch_agents():
    """前端每次保存都回传整个 settings；默认接口没变时不能顺带迁移智能体。"""
    from core.store import load, upsert
    from api.settings import update_settings

    _seed()  # 未登记默认 → 生效默认是列表第 0 个（id=1）
    upsert("agents", {"id": 1, "name": "a1", "interface_id": 1, "model": ""})
    cur = dict(load("settings") or {})
    cur["sound_enabled"] = False
    cur.setdefault("default_model_interface", None)

    update_settings(cur)

    assert load("agents")[0]["interface_id"] == 1
    assert load("settings")["sound_enabled"] is False

