"""Direct chat routes must respect existing task and stream ownership."""
import pytest
from fastapi.testclient import TestClient

from gateway import routes, streaming
from gateway.api import app
from gateway.conversation_store import ConversationStore
from src.task_checklist import TaskEdit


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    for module in (routes, streaming):
        monkeypatch.setattr(module, "store", store)
        monkeypatch.setattr(module, "active_streams", {})
    monkeypatch.setattr(routes, "task_workspace", lambda: str(tmp_path))
    return TestClient(app), store


@pytest.mark.parametrize("operation", [
    "replace", "cancel", "delete", "delete-child", "chat", "new-child", "save-child",
])
def test_foreign_task_cannot_be_changed_through_chat_routes(gateway, tmp_path, monkeypatch, operation):
    client, store = gateway
    cid = store.create_conversation()
    child = store.create_conversation(parent_id=cid, conv_type="subagent")
    task = store.tasks.edit(cid, TaskEdit(objective="Preserve task"), str(tmp_path / "original"))
    store.save_messages(cid, [{"role": "user", "content": "keep"}])
    original = store.get_conversation(cid)
    path = f"/api/conversations/{cid}"
    if operation == "replace":
        result = client.put(path, json={"messages": []})
    elif operation == "cancel":
        result = client.post(path + "/cancel")
    elif operation == "delete":
        result = client.delete(path)
    elif operation == "delete-child":
        result = client.delete(f"/api/conversations/{child}")
    elif operation == "new-child":
        result = client.post("/api/chat", json={"parent_id": cid, "message": "other"})
    elif operation == "save-child":
        result = client.put("/api/conversations/new-child", json={"parent_id": cid, "messages": []})
    else:
        monkeypatch.setattr(store, "recover_turn_write", lambda _: pytest.fail("admitted foreign turn"))
        result = client.post("/api/chat", json={"conversation_id": cid, "message": "other"})
    assert result.status_code == 409
    assert store.tasks.get(cid) == task
    assert store.get_conversation(cid) == original
    assert store.get_conversation(child)["parent_id"] == cid


def test_direct_save_cannot_overwrite_a_live_turn(gateway):
    client, store = gateway
    cid = store.create_conversation()
    messages = [{"role": "user", "content": "original"}]
    store.save_messages(cid, messages)
    routes.active_streams[cid] = streaming.ActiveStream(conversation_id=cid)
    path = f"/api/conversations/{cid}"
    assert client.put(path, json={"messages": []}).status_code == 409
    assert store.get_messages(cid) == messages
    routes.active_streams[cid].finished = True
    assert client.put(path, json={"messages": []}).status_code == 200
