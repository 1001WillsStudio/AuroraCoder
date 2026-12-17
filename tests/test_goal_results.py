"""Keep exact earlier terminal results within the Goal that produced them."""

from fastapi.testclient import TestClient

from gateway import routes, streaming
from gateway.api import app
from gateway.conversation_store import ConversationStore
from src.task_checklist import AgentTaskTools, TaskResume, TaskStart


def tool_exchange(call_id, content, tool="run_terminal_command"):
    return [
        {"role": "assistant", "tool_calls": [{"id": call_id, "function": {"name": tool}}]},
        {"role": "tool", "tool_call_id": call_id, "content": content},
    ]


def test_goal_recovers_only_its_anchored_terminal_results(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    origin, current, foreign = [store.create_conversation() for _ in range(3)]
    workspace = str(tmp_path)
    task = store.tasks.start(origin, TaskStart(objective="Check the release", items=["Inspect the fixture"]),
                             workspace, "Check the release", TaskResume())
    monkeypatch.setattr(streaming, "store", store)
    first_stream = streaming.ActiveStream(origin, initial_task_progress=task.progress)
    output = "Exit Code: 0\nOutput:\n校验通过\n" + "x" * 70
    raw = [*tool_exchange("earlier-turn", "Unrelated previous turn output"),
           *tool_exchange("edited", "A previous file read", "read_file"),
           *tool_exchange("duplicate", "First duplicate"), *tool_exchange("duplicate", "Second duplicate"),
           *tool_exchange("last-check", output),
           *tool_exchange("status", "Status: unknown", "terminal_job_status")]
    store.save_messages(origin, raw)
    streaming._record_task_terminal_state(first_stream, raw, {"earlier-turn"})
    indexed = store.tasks.find(task.id)
    assert [entry.tool_call_id for entry in indexed.result_references] == ["last-check", "status"]
    assert "earlier_terminal_results" not in indexed.prompt_state()
    streaming._record_task_terminal_state(first_stream, raw, {"earlier-turn"})
    assert store.tasks.find(task.id).revision == indexed.revision
    store.tasks.save(indexed, conversation_ids=[origin, current])

    reopened = ConversationStore(tmp_path)
    active = streaming.ActiveStream(current, task_token="fixture-goal", initial_task_progress=task.progress)
    other = streaming.ActiveStream(foreign, task_token="fixture-foreign")
    monkeypatch.setattr(routes, "store", reopened)
    monkeypatch.setattr(routes, "active_streams", {current: active, foreign: other})
    monkeypatch.setattr(routes, "task_workspace", lambda: workspace)
    client = TestClient(app)
    path = f"/internal/task-results/{current}"
    token = {"X-Task-Token": "fixture-goal"}
    assert client.post(path + "/list", json={}).status_code == 409
    assert client.post(path + "/list", headers={"X-Task-Token": "fixture-foreign"}, json={}).status_code == 409
    assert client.post(f"/internal/task-results/{foreign}/list", headers={"X-Task-Token": "fixture-foreign"}, json={}).status_code == 404

    listed = client.post(path + "/list", headers=token, json={}).raise_for_status().json()["results"]
    assert [ref["tool_call_id"] for ref in listed] == ["status", "last-check"]
    assert all(set(ref) == {"conversation_id", "tool_call_id", "tool", "anchor"} for ref in listed)
    assert client.post(path + "/list", headers=token, json={"limit": 1, "tool": "run_terminal_command"}).json() == {
        "results": listed[1:],
    }
    target = listed[1]
    first = client.post(path + "/read", headers=token, json={**target, "max_chars": 24}).raise_for_status().json()
    rest = client.post(path + "/read", headers=token, json={**target, "offset": first["next_offset"]}).raise_for_status().json()
    assert first["text"] + rest["text"] == output and rest["next_offset"] is None
    assert client.post(path + "/read", headers=token, json={**target, "offset": len(output) + 1}).status_code == 409
    assert client.post(path + "/read", headers=token, json={**target, "tool_call_id": "earlier-turn"}).status_code == 409
    assert client.post(path + "/read", headers=token, json={**target, "conversation_id": foreign}).status_code == 404
    reopened.save_messages(origin, [*raw, *tool_exchange("last-check", "Replacement result")])
    assert client.post(path + "/read", headers=token, json=target).status_code == 409
    reopened.delete_conversation(origin)
    assert client.post(path + "/read", headers=token, json=target).status_code == 404
    assert client.post(path + "/list", headers=token, json={}).json() == {"results": []}


def test_goal_result_tools_require_an_active_goal_with_an_earlier_result():
    names = {"list_task_results", "read_original_tool_result"}
    for state, gateway_bound in ((None, True), ({"status": "paused", "earlier_terminal_results": True}, True),
                                 ({"status": "active"}, True),
                                 ({"status": "active", "earlier_terminal_results": True}, False)):
        runtime = AgentTaskTools("fixture", "token", state, accept_turn_inputs=gateway_bound)
        assert not names.intersection(schema["function"]["name"] for schema in runtime.schemas())
    runtime = AgentTaskTools("fixture", "token", {"status": "active", "earlier_terminal_results": True}, accept_turn_inputs=True)
    assert names.issubset(schema["function"]["name"] for schema in runtime.schemas())
    assert "list_task_results" in runtime.prompt()
