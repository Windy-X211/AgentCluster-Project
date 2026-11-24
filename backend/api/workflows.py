"""工作流状态查询接口：给前端对话区的「工作流状态卡片」提供唯一状态源。

GET /api/workflows/status?conversation_id=&agent_id=&mode=
- 状态存放在 AppData/workflows/{conv}_{agent}.json（见 core/workflows.py），
  前端直接按 会话 + 智能体 拉取，不依赖对话消息里的工具调用片段自拼状态。
- active=false 表示该智能体在本次会话里还没进入过工作流，卡片不显示。
"""
from fastapi import APIRouter, Query

from core.workflows import read_workflow

router = APIRouter()

# 三种模式的阶段名（与 core/workflows.py 的状态机一致，供卡片做步进显示）
_STAGES = {
    "plan": ["PLANNING", "AWAIT_CONFIRM", "EXECUTING", "DONE"],
    "spec": ["DRAFTING", "LOCKED", "EXECUTING", "DONE"],
    "goal": ["SETTING", "RUNNING", "DONE"],
}


def _inactive(mode: str) -> dict:
    return {"mode": mode, "active": False, "stage": "", "stages": []}


@router.get("/status")
def workflow_status(
    conversation_id: int = Query(0, description="会话 id"),
    agent_id: int = Query(0, description="智能体 id"),
    mode: str = Query("", description="plan / spec / goal"),
):
    if mode not in _STAGES or conversation_id <= 0 or agent_id <= 0:
        return _inactive(mode)
    wf = read_workflow(conversation_id, agent_id, mode)
    if not wf:
        return _inactive(mode)

    out: dict = {
        "mode": mode,
        "active": True,
        "stage": wf.get("stage", ""),
        "stages": _STAGES[mode],
    }
    if mode == "plan":
        out.update({
            "plan_text": wf.get("plan_text", ""),
            "tasks": wf.get("tasks", []),
            "done_tasks": wf.get("done_tasks", []),
        })
    elif mode == "spec":
        out.update({
            "spec_md": wf.get("spec_md", ""),
            "tasks_md": wf.get("tasks_md", ""),
            "checklist": wf.get("checklist", []),
            "checklist_passed": wf.get("checklist_passed", {}),
            "task_status": wf.get("task_status", {}),
        })
    else:  # goal
        out.update({
            "objective": wf.get("objective", ""),
            "success_criteria": wf.get("success_criteria", []),
            "threshold": wf.get("threshold", 0.8),
            "last_score": wf.get("last_score", 0.0),
            "last_gaps": wf.get("last_gaps", ""),
        })
    return out
