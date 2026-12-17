"""The agent and authenticated desktop read the same exact saved history."""

from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from gateway import api, routes, streaming
from gateway.conversation_store import ConversationStore
from src.task_checklist import AgentTaskTools, TaskEdit, TaskResume, TaskStart


def test_new_plain_chat_history_remembers_its_workspace_after_restart(tmp_path, monkeypatch):
    storage = tmp_path / "conversations"
    store = ConversationStore(storage)
    home, other = (str(tmp_path / name) for name in ("fixture-a", "fixture-b"))
    workspace = home
    monkeypatch.setattr(routes, "store", store)
    monkeypatch.setattr(routes, "task_workspace", lambda: workspace)
    monkeypatch.setattr(api, "AUTH_PASSWORD", "")
    client = TestClient(api.app)
    scoped = str(uuid4())
    source = f"/api/conversations/{scoped}"
    messages = [{"role": "user", "content": "Verify the project marker."},
                {"role": "assistant", "content": "The scoped synthetic marker appears in the original."}]
    client.put(source, json={"messages": messages, "status": "completed"}).raise_for_status()
    persisted = client.get(source).raise_for_status().json()["messages"]
    assert store.tasks.get(scoped) is None
    legacy = store.create_conversation()
    store.save_messages(legacy, [{"role": "assistant", "content": "An older synthetic marker remains readable."}])
    hits = client.get("/api/history/search", params={"q": "synthetic marker"}).raise_for_status().json()["matches"]
    exact = next({key: hit[key] for key in ("conversation_id", "index", "anchor")}
                 for hit in hits if hit["conversation_id"] == scoped)
    assert client.get("/api/history/source", params=exact).status_code == 200

    workspace = other
    monkeypatch.setattr(routes, "store", ConversationStore(storage))
    matches = client.get("/api/history/search", params={"q": "synthetic marker"}).raise_for_status().json()["matches"]
    assert [hit["conversation_id"] for hit in matches] == [legacy]
    assert client.get("/api/history/source", params=exact).status_code == 404
    assert client.put(source, json={"messages": [], "status": "completed"}).status_code == 409
    assert client.put(source, json={"messages": [], "status": "completed", "type": "subagent"}).status_code == 409
    original = client.get(source).raise_for_status().json()
    assert "workspace_scope" not in original and original["messages"] == persisted


def test_history_sources_use_only_the_active_user_turn_and_exact_visible_messages(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    current = store.create_conversation()
    earlier = store.create_conversation()
    later = store.create_conversation()
    worker = store.create_conversation(parent_id=current, conv_type="subagent")
    foreign = store.create_conversation()
    store.tasks.edit(foreign, TaskEdit(objective="Foreign task"), str(tmp_path / "other"))
    store.save_messages(earlier, [
        {"role": "user", "content": "[TASK INSTRUCTION]\nsecret instructions\n[/TASK INSTRUCTION]\n复盘交付"},
        {"role": "assistant", "content": "", "reasoning_content": "secret thinking", "tool_calls": [{"id": "tool-1"}]},
        {"role": "tool", "content": "secret tool output", "tool_call_id": "tool-1"},
        {"role": "assistant", "content": "复盘交付的结论是桦木标记。", "reasoning_content": "secret thinking"},
    ])
    store.save_messages(later, [{"role": "assistant", "content": "复盘交付继续使用松木标记。"}])
    for cid in (current, worker, foreign):
        store.save_messages(cid, [{"role": "user", "content": "复盘交付 hidden from the current turn"}])
    streams = {cid: streaming.ActiveStream(cid, task_token="fixture-token") for cid in (current, worker)}
    monkeypatch.setattr(routes, "store", store)
    monkeypatch.setattr(routes, "active_streams", streams)
    monkeypatch.setattr(routes, "task_workspace", lambda: str(tmp_path))
    monkeypatch.setattr(api, "AUTH_PASSWORD", "history-fixture")
    monkeypatch.setattr(api, "_auth_tokens", {})
    client = TestClient(api.app)
    token = {"X-Task-Token": "fixture-token"}
    request = {"query": "复盘交付"}
    search = f"/internal/chat-history/{current}/search"
    assert client.post(search, json=request).status_code == 409
    assert client.post(f"/internal/chat-history/{worker}/search", json=request, headers=token).status_code == 404
    matches = client.post(search, json=request, headers=token).raise_for_status().json()["matches"]
    assert [(hit["conversation_id"], hit["role"]) for hit in matches] == [(later, "assistant"), (earlier, "user"), (earlier, "assistant")]
    assert client.post(search, json={"query": "secret"}, headers=token).raise_for_status().json() == {"matches": []}
    fields = ("conversation_id", "index", "anchor")
    later_ref, earlier_ref = [{key: hit[key] for key in fields} for hit in (matches[0], matches[2])]
    batch = f"/internal/chat-history/{current}/batch"
    payload = {"references": [earlier_ref, {**later_ref, "max_chars": 4}, earlier_ref]}
    read = client.post(batch, json=payload, headers=token).raise_for_status().json()["messages"]
    assert [row["conversation_id"] for row in read] == [earlier, later, earlier]
    assert read[1]["text"] == "复盘交付" and read[1]["next_offset"] == 4 and read[0] == read[2]
    assert client.get("/api/history/source", params=earlier_ref).status_code == 401
    token_response = client.post("/api/auth/login", json={"password": api.AUTH_PASSWORD}).raise_for_status().json()
    headers = {"Authorization": "Bearer " + token_response["token"]}
    public = client.get("/api/history/source", params=earlier_ref, headers=headers).raise_for_status().json()
    assert public == read[0]
    public_search = "/api/history/search"
    assert client.get(public_search, params={"q": "复盘交付"}).status_code == 401
    public_matches = client.get(public_search, params={"q": "复盘交付"}, headers=headers).raise_for_status().json()["matches"]
    assert {hit["conversation_id"] for hit in public_matches} == {current, earlier, later}
    assert client.get(public_search, params={"q": "secret"}, headers=headers).raise_for_status().json() == {"matches": []}
    assert client.get(public_search, params={"q": "复盘交付", "limit": 25}, headers=headers).status_code == 422
    store.save_messages(later, [{"role": "assistant", "content": "ß" * 380 + "STRAẞE found at the end."}])
    public_hits = client.get(public_search, params={"q": "strasse", "limit": 1}, headers=headers).raise_for_status().json()["matches"]
    assert len(public_hits) == 1 and "STRAẞE" in public_hits[0]["snippet"]
    assert len(public_hits[0]["snippet"]) <= 320
    assert client.get("/api/history/source", params={key: public_hits[0][key] for key in fields}, headers=headers).raise_for_status().json()["text"].endswith("found at the end.")

    label = "Verify the saved fixture result"
    goal = store.tasks.start(current, TaskStart(objective=label, items=[label]), str(tmp_path), label, TaskResume())
    streams[current].initial_task_progress = goal.progress
    checkpoint = f"/internal/task-checkpoint/{current}"
    proof = {"items": [{"text": label, "evidence": "The original result includes the agreed marker."}],
             "evidence_sources": {label: earlier_ref}}
    wrong = {**proof, "evidence_sources": {label: {**earlier_ref, "anchor": "msg1:" + "a" * 32}}}
    assert client.post(checkpoint, json=wrong, headers=token).status_code == 409
    assert store.tasks.find(goal.id).evidence_sources == {}
    verified = client.post(checkpoint, json=proof, headers=token).raise_for_status().json()
    assert verified["task_state"]["evidence_sources"] == {label: earlier_ref}
    successor = store.create_conversation()
    store.tasks.save(store.tasks.find(goal.id), conversation_ids=[current, successor])
    saved = client.get(f"/api/goals/{goal.id}", headers=headers).raise_for_status().json()["task"]
    assert saved["conversation_id"] == successor and saved["evidence_sources"] == {label: earlier_ref}

    store.save_messages(earlier, [{"role": "assistant", "content": "The exact message has moved."}])
    assert client.post(batch, json=payload, headers=token).status_code == 409
    streams[current].cancel_event.set()
    assert client.post(batch, json=payload, headers=token).status_code == 409


def test_history_tools_only_advertise_in_a_gateway_bound_user_turn():
    ordinary = AgentTaskTools("fixture", "fixture-token", None, accept_turn_inputs=True)
    detached = AgentTaskTools("fixture", "fixture-token", None)
    names = {rule["function"]["name"] for rule in ordinary.schemas()}
    assert {"search_conversations", "read_conversation", "read_conversation_page",
            "read_conversation_batch", "list_conversations"} <= names
    assert {rule["function"]["name"] for rule in detached.schemas()} == {"start_task"}
    assert "unavailable" in detached.call("search_conversations", {"query": "fixture"})


def test_tool_validation_names_the_nested_field_without_echoing_input(monkeypatch):
    tools = AgentTaskTools("fixture", "fixture-token", None, accept_turn_inputs=True)

    def invalid(*_args, **kwargs):
        assert kwargs["trust_env"] is False
        return httpx.Response(422, json={"detail": [{
            "loc": ["body", "references", 0, "anchor"], "type": "string_pattern_mismatch",
            "input": "private fixture input", "ctx": {"hint": "private fixture hint"},
        }]})

    monkeypatch.setattr(httpx, "post", invalid)
    reply = tools.call("read_conversation_batch", {"references": []})
    assert "references.0.anchor (string_pattern_mismatch)" in reply
    assert "private fixture" not in reply
    assert "private fixture" not in tools.call("start_task", {})
    monkeypatch.setattr(httpx, "post", lambda *_args, **_kwargs: httpx.Response(502, text="<html>local gateway</html>"))
    assert tools.call("start_task", {}) == "Task operation failed: HTTP 502"
