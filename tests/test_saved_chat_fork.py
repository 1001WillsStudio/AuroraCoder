"""Test durable desktop forks through the authenticated chat routes."""

from uuid import uuid4

import httpx
import pytest

from gateway import api, conversation_store, routes
from gateway.conversation_store import ConversationStore
from src.message_provenance import TURN_INPUT_RECEIPT
from src.task_checklist import TaskEdit


def source_chat(store):
    source = store.create_conversation(provider_id="fixture")
    raw = [
        {"role": "user", "content": "Keep this user request.", TURN_INPUT_RECEIPT: "old-receipt"},
        {"role": "assistant", "tool_calls": [{"id": "known", "function": {"name": "fixture"}}]},
        {"role": "tool", "tool_call_id": "known", "content": "Keep the complete tool result."},
        {"role": "assistant", "tool_calls": [{"id": "unfinished"}]},
        {"role": "assistant", "content": "Keep this saved reply."},
        {"role": "user", "content": "[TASK INSTRUCTION]\nHistorical scope\n[/TASK INSTRUCTION]\nFork before this message."},
        {"role": "assistant", "content": "Leave this later reply in the original chat."},
    ]
    visible = [
        {"role": "user", "content": "Keep this user request."},
        {"role": "assistant", "content": "Keep this saved reply."},
        {"role": "user", "content": "Fork before this message."},
        {"role": "assistant", "content": "Leave this later reply in the original chat."},
    ]
    store.save_messages(source, raw)
    store.save_frontend_messages(source, visible)
    store.update_status(source, "completed", accepted_turn_id=str(uuid4()))
    return source


@pytest.mark.asyncio
async def test_fork_receipt_and_saved_history_survive_restart_and_source_deletion(tmp_path, monkeypatch):
    db = ConversationStore(tmp_path)
    source = source_chat(db)
    child = str(uuid4())
    request = {"receipt": child, "before_user_message": 1, "expected_message": "Fork before this message."}
    active = {}
    monkeypatch.setattr(routes, "store", db)
    monkeypatch.setattr(routes, "task_workspace", lambda: str(tmp_path))
    monkeypatch.setattr(routes, "active_streams", active)
    monkeypatch.setattr(api, "AUTH_PASSWORD", "fork-fixture")
    monkeypatch.setattr(api, "_auth_tokens", {})
    dispatch = []

    async def backend(stream, body):
        dispatch.append(body)
        data = {"conversation_id": child, "status": "completed"}
        stream.finished = True
        stream.latest_event_type = "done"
        stream.latest_event_data = data
        for queue in stream.subscribers:
            queue.put_nowait(("done", data))
        routes.store.update_status(child, "completed")
        active.pop(child)

    monkeypatch.setattr(routes, "_proxy_backend_stream", backend)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://gateway") as client:
        path = f"/api/conversations/{source}/fork"
        assert (await client.post(path, json=request)).status_code == 401
        auth = (await client.post("/api/auth/login", json={"password": api.AUTH_PASSWORD})).raise_for_status().json()
        client.headers["Authorization"] = f"Bearer {auth['token']}"
        assert (await client.post(path, json={**request, "expected_message": "Different selected text."})).status_code == 409
        success = await client.post(path, json=request)
        assert success.status_code == 201 and success.json() == {"id": child, "forked_from_id": source}
        reopened = ConversationStore(tmp_path)
        monkeypatch.setattr(routes, "store", reopened)
        assert (await client.post(path, json=request)).json() == success.json()
        assert (await client.post(path, json={"receipt": child})).status_code == 409
        assert (await client.post(path, json={"before_user_message": 1})).status_code == 422
        assert (await client.delete(f"/api/conversations/{source}")).status_code == 200
        branch = (await client.get(f"/api/conversations/{child}")).raise_for_status().json()
        assert branch["forked_from_id"] == source and branch["parent_id"] is None
        assert "fork_request" not in branch and branch["status"] == "completed"
        assert [row["role"] for row in branch["messages"]] == ["user", "assistant", "tool", "assistant"]
        assert TURN_INPUT_RECEIPT not in branch["messages"][0]
        assert [row["content"] for row in branch["frontend_messages"]] == ["Keep this user request.", "Keep this saved reply."]
        reply = await client.post("/api/chat", json={"conversation_id": child, "message": "Continue independently.",
                                                    "messages": [{"role": "user", "content": "Outdated browser data."}]})
        assert reply.status_code == 200
        assert dispatch[0]["messages"] == branch["messages"]


def test_failed_fork_publication_leaves_the_original_intact(tmp_path, monkeypatch):
    db = ConversationStore(tmp_path)
    source = source_chat(db)
    child = str(uuid4())
    options = {"fork_id": child, "workspace": str(tmp_path), "before_user_message": None, "expected_message": None}
    original = db.get_messages(source)
    write = conversation_store._atomic_write_json

    def fail_publication(path, value):
        if path.name == "index.json" and child in value:
            raise OSError("simulated fork publication failure")
        write(path, value)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(conversation_store, "_atomic_write_json", fail_publication)
        with pytest.raises(OSError, match="fork publication"):
            db.fork_conversation(source, **options)
    reopened = ConversationStore(tmp_path)
    assert reopened.get_metadata(child) is None
    assert list(tmp_path.glob(f"{child}*")) == []
    assert reopened.get_messages(source) == original
    assert reopened.fork_conversation(source, **options) == child


def test_fork_rejects_running_foreign_and_nested_sources(tmp_path):
    db = ConversationStore(tmp_path)
    source = db.create_conversation()
    child = db.create_conversation(parent_id=source, conv_type="subagent")
    options = {"fork_id": str(uuid4()), "workspace": str(tmp_path), "before_user_message": None, "expected_message": None}
    with pytest.raises(conversation_store.ForkConflict, match="current turn"):
        db.fork_conversation(source, **options)
    with pytest.raises(KeyError):
        db.fork_conversation(child, **options)
    db.update_status(source, "completed")
    db.tasks.edit(source, TaskEdit(objective="A different workspace"), str(tmp_path / "foreign"))
    with pytest.raises(KeyError):
        db.fork_conversation(source, **options)
