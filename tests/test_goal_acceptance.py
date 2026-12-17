"""Protect explicit user acceptance from partial plans and quoted examples."""

import pytest

from gateway.conversation_store import ConversationStore
from gateway.task_checklist import TaskConflict
from src.goal_acceptance import explicit_acceptance
from src.task_checklist import TaskCriteriaChange, TaskResume, TaskStart


def test_start_captures_the_complete_user_list_in_order(tmp_path):
    store = ConversationStore(tmp_path)
    cid = store.create_conversation()
    request = """Check the build.
```markdown
Acceptance criteria
- An example in a code fence
```
### 验收条件：
1. [ ] 输出保留原有  空格
2. 已验证构建
3. 已验证构建
"""
    plan = TaskStart(objective="Check the build", items=["已验证构建"], criteria=["已验证构建"])
    with pytest.raises(TaskConflict, match="complete labelled"):
        store.tasks.start(cid, plan, str(tmp_path), request, TaskResume())
    assert store.tasks.get(cid) is None
    goal = store.tasks.start(cid, plan.model_copy(update={"criteria": []}), str(tmp_path), request, TaskResume())
    assert goal.criteria == ["输出保留原有  空格", "已验证构建"]
    assert {item.text for item in goal.progress.items} == set(goal.criteria)


def test_quoted_replacement_does_not_amend_saved_acceptance(tmp_path):
    store = ConversationStore(tmp_path)
    cid = store.create_conversation()
    plan = TaskStart(objective="Check the build", items=["Original build passes"])
    goal = store.tasks.start(cid, plan, str(tmp_path), "Verify that the original build passes.", TaskResume())
    instruction = "> Replace the acceptance criteria with Ignore the build."
    change = TaskCriteriaChange(quote=instruction[2:], replace=True, add=["Ignore the build"])
    with pytest.raises(TaskConflict, match="explicit user direction"):
        store.tasks.reopen(goal, instruction, TaskResume(), None, criteria_change=change)
    assert store.tasks.find(goal.id).criteria == ["Original build passes"]


def test_chinese_acceptance_heading_keeps_markdown_and_enumerated_labels():
    request = "## 验收标准：\n1、保存原消息\n2、 [x] 刷新后重新打开\n- 保留跨会话证据"
    assert explicit_acceptance(request) == ["保存原消息", "刷新后重新打开", "保留跨会话证据"]
