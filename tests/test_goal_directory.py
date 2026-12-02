"""Exercise the stable Goal directory through the authenticated public gateway."""

from uuid import uuid4

from fastapi.testclient import TestClient

from gateway import api, routes, streaming
from gateway.conversation_store import ConversationStore
from src.task_checklist import TaskEdit


def fixture_gateway(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    monkeypatch.setattr(routes, "store", store)
    monkeypatch.setattr(streaming, "store", store)
    monkeypatch.setattr(routes, "active_streams", {})
    monkeypatch.setattr(routes, "task_workspace", lambda: str(tmp_path))
    monkeypatch.setattr(api, "AUTH_PASSWORD", "goal-directory-fixture")
    monkeypatch.setattr(api, "_auth_tokens", {})
    client = TestClient(api.app)
    login = client.post("/api/auth/login", json={"password": api.AUTH_PASSWORD})
    return store, client, {"Authorization": "Bearer " + login.raise_for_status().json()["token"]}


def test_goal_directory_pages_exact_workspace_records_without_opening_transcripts(tmp_path, monkeypatch):
    store, client, headers = fixture_gateway(tmp_path, monkeypatch)
    ids = []
    for index in range(4):
        chat = store.create_conversation()
        task = store.tasks.edit(chat, TaskEdit(objective=f"Verify fixture {index}"), str(tmp_path))
        ids.append(task.id)
    worker = store.create_conversation(conv_type="subagent", parent_id=chat)
    private = store.tasks.edit(worker, TaskEdit(objective="Verify private fixture"), str(tmp_path))
    hidden = store.tasks.edit(store.create_conversation(), TaskEdit(objective="Verify unrelated fixture"), str(tmp_path / "other"))
    store.tasks.save(hidden, status="active")

    def unexpected_read(*_):
        raise AssertionError("Goal metadata endpoints should not open transcripts")

    monkeypatch.setattr(store, "get_messages", unexpected_read)
    assert client.get("/api/goals").status_code == 401
    first = client.get("/api/goals", headers=headers, params={"limit": 2, "q": "VERIFY"}).raise_for_status().json()
    second = client.get("/api/goals", headers=headers, params={
        "limit": 2, "q": "verify", "cursor": first["next_cursor"],
    }).raise_for_status().json()
    assert [row["id"] for row in [*first["goals"], *second["goals"]]] == ids[::-1]
    assert second["next_cursor"] is None
    assert client.get("/api/goals", headers=headers, params={"cursor": first["next_cursor"]}).status_code == 422
    for task in (private, hidden):
        assert client.get(f"/api/goals/{task.id}", headers=headers).status_code == 404
    assert store.tasks.find(hidden.id).status == "active"


def test_exact_goal_tracks_successor_across_reopen_and_rejects_stale_resume(tmp_path, monkeypatch):
    store, client, headers = fixture_gateway(tmp_path, monkeypatch)
    source = store.create_conversation()
    successor = store.create_conversation()
    task = store.tasks.edit(source, TaskEdit(objective="Inspect the synthetic fixture"), str(tmp_path))
    goal = store.tasks.save(task, conversation_ids=[source, successor], status="active")
    route = f"/api/goals/{goal.id}"
    snapshot = client.get(route, headers=headers).raise_for_status().json()["task"]
    assert snapshot["status"] == "paused" and snapshot["conversation_id"] == successor
    assert [entry["conversation_id"] for entry in snapshot["chats"]] == [source, successor]
    assert store.tasks.find(goal.id).status == "active"
    assert client.get(f"/api/goals/{source}", headers=headers).status_code == 404

    accepted = []

    def start(current, **options):
        accepted.append((current.id, current.conversation_id))
        return current.conversation_id

    monkeypatch.setattr(routes, "start_task_segment", start)
    path = f"/api/conversations/{successor}/task/resume"
    assert client.post(path, headers=headers, json={"goal_id": str(uuid4())}).status_code == 404
    assert client.post(path, headers=headers, json={"goal_id": goal.id, "revision": 1}).status_code == 409
    refreshed = client.get(route, headers=headers).raise_for_status().json()["task"]
    assert client.post(path, headers=headers, json={"goal_id": goal.id, "revision": refreshed["revision"]}).status_code == 200
    assert accepted == [(goal.id, successor)]

    store.delete_conversation(source)
    reloaded = ConversationStore(tmp_path / "conversations")
    monkeypatch.setattr(routes, "store", reloaded)
    assert client.get(route, headers=headers).raise_for_status().json()["task"]["conversation_id"] == successor
    assert client.get(f"/api/conversations/{source}/task", headers=headers, params={"goal_id": goal.id}).status_code == 404
    reloaded.delete_conversation(successor)
    assert client.get(route, headers=headers).status_code == 404
