"""Exercise the stable Goal directory through the authenticated public gateway."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from gateway import api, routes, streaming
from gateway.conversation_store import CONTINUATION_PENDING, ConversationStore, GoalContinuation
from src.message_provenance import TASK_RESUME_SOURCE, TURN_INPUT_RECEIPT
from src.task_checklist import TaskCheckpointUpdate, TaskEdit, TaskResume, TaskStart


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


def test_create_only_replays_the_exact_goal_after_handoff_without_replacing_scope(tmp_path, monkeypatch):
    store, client, headers = fixture_gateway(tmp_path, monkeypatch)
    receipt = str(uuid4())
    path = f"/api/conversations/{receipt}/task?create_only=true"
    request = {"objective": "Verify a saved fixture.", "criteria": ["First result", "Second result"]}
    assert client.put(path, json=request).status_code == 401
    result = client.put(path, headers=headers, json=request).raise_for_status().json()
    goal = result["task"]
    assert goal["id"] != receipt and goal["conversation_id"] == receipt and goal["status"] == "paused"
    assert client.put(path, headers=headers, json=request).json() == result
    assert client.put(path, headers=headers, json={**request, "criteria": ["Replacement"]}).status_code == 409
    assert store.tasks.find(goal["id"]).revision == goal["revision"]

    successor = store.create_conversation()
    moved = store.tasks.save(store.tasks.find(goal["id"]), conversation_ids=[receipt, successor], status="completed")
    assert client.delete(f"/api/conversations/{receipt}", headers=headers).status_code == 200
    reopened = ConversationStore(tmp_path / "conversations")
    monkeypatch.setattr(routes, "store", reopened)
    updated = client.put(path, headers=headers, json=request).raise_for_status().json()["task"]
    assert updated["id"] == moved.id and updated["conversation_id"] == successor and updated["status"] == "completed"
    assert reopened.get_metadata(receipt) is None
    monkeypatch.setattr(routes, "task_workspace", lambda: str(tmp_path / "foreign"))
    assert client.put(path, headers=headers, json=request).status_code == 409
    assert reopened.tasks.find(goal["id"]).workspace == str(tmp_path)


def test_pause_targets_the_exact_goal_run_and_rejects_an_old_view(tmp_path, monkeypatch):
    store, client, headers = fixture_gateway(tmp_path, monkeypatch)
    source = store.create_conversation()
    goal = store.tasks.edit(source, TaskEdit(objective="Verify the fixture"), str(tmp_path))
    goal = store.tasks.save(goal, status="active")
    owner = streaming.ActiveStream(source, task_token="synthetic-run-token", initial_task_progress=goal.progress)
    routes.active_streams[source] = owner
    stopped = []

    async def cancel(conversation_id):
        stopped.append(conversation_id)

    monkeypatch.setattr(routes, "_cancel_active_stream", cancel)
    path = f"/api/goals/{goal.id}/pause"
    request = {"conversation_id": source, "revision": goal.revision, "expected_run_id": owner.run_id}
    assert client.post(path, json=request).status_code == 401
    for obsolete in ({"conversation_id": str(uuid4())}, {"revision": goal.revision - 1}, {"expected_run_id": str(uuid4())}):
        assert client.post(path, headers=headers, json={**request, **obsolete}).status_code == 409
    assert stopped == []
    assert store.tasks.find(goal.id).status == "active"
    result = client.post(path, headers=headers, json=request).raise_for_status().json()["task"]
    assert result["id"] == goal.id and result["status"] == "paused"
    assert stopped == [source]
    assert client.post(path, headers=headers, json=request).status_code == 409


def test_pause_can_stop_a_saved_goal_successor_before_dispatch(tmp_path, monkeypatch):
    store, client, headers = fixture_gateway(tmp_path, monkeypatch)
    source = store.create_conversation()
    goal = store.tasks.edit(source, TaskEdit(objective="Verify the successor"), str(tmp_path))
    goal = store.tasks.save(goal, status="active")
    goal = store.tasks.queue_steering(goal, "Keep the already accepted direction.", str(uuid4()))
    launch = GoalContinuation(goal.id, goal.revision, "", 0)
    successor = store.publish_continuation(source, source_turn_id=None, receipt="fixture-handoff", workspace=str(tmp_path),
                                           prompt="Continue verifying the fixture", provider="fixture", options={}, goal=launch)
    uri = f"/api/goals/{goal.id}"
    snapshot = client.get(uri, headers=headers).raise_for_status().json()["task"]
    assert snapshot["conversation_id"] == successor and snapshot["status"] == "active" and "active_run_id" not in snapshot
    options = {"conversation_id": successor, "revision": snapshot["revision"]}
    paused = client.post(uri + "/pause", headers=headers, json=options).raise_for_status().json()["task"]
    assert paused["status"] == "paused" and paused["id"] == goal.id
    reopened = ConversationStore(tmp_path / "conversations")
    assert reopened.claim_continuation(successor, str(tmp_path)) is None
    assert reopened.get_messages(successor)[-1]["content"] == "Keep the already accepted direction."


@pytest.mark.parametrize("stop_waiting", [False, True])
def test_manual_goal_resume_saves_exact_execution_before_gateway_loss(tmp_path, monkeypatch, stop_waiting):
    store, client, headers = fixture_gateway(tmp_path, monkeypatch)
    monkeypatch.setattr(streaming, "WORKSPACE", tmp_path)
    monkeypatch.setattr(streaming, "active_streams", routes.active_streams)
    monkeypatch.setattr(streaming, "_register_saved_continuation", lambda _child: False)
    source = store.create_conversation()
    turn = str(uuid4())
    store.update_status(source, "interrupted", accepted_turn_id=turn)
    task = store.tasks.start(source, TaskStart(objective="Verify release", items=["Check build", "Check package"]),
                             str(tmp_path), "Verify the saved release", TaskResume(provider="fixture", model="previous"))
    task = store.tasks.checkpoint(task, TaskCheckpointUpdate(items=[{"text": "Check build", "evidence": "Build passed"}],
                                                           blocker="Wait for the package index."))
    first, second = str(uuid4()), str(uuid4())
    task = store.tasks.queue_steering(task, "Retain the build evidence.", first)
    task = store.tasks.queue_steering(task, "Check the package again.", second)
    task = store.tasks.save(task, status="paused", terminal_jobs=["fixture-package-job"])
    goal_path = f"/api/goals/{task.id}"
    settings = {"goal_id": task.id, "revision": task.revision, "provider_id": "fixture", "model": "selected"}
    path = f"/api/conversations/{source}/task/resume"
    result = client.post(path, headers=headers, json=settings).raise_for_status().json()
    child = result["conversation_id"]
    assert child != source and store.get_metadata(child)["status"] == CONTINUATION_PENDING
    assert store.get_metadata(source)["accepted_turn_id"] == turn
    assert store.latest_continuation(source) == child
    snapshot = client.get(goal_path, headers=headers).raise_for_status().json()["task"]
    assert snapshot["id"] == task.id and snapshot["conversation_id"] == child and snapshot["status"] == "active"
    assert [row["id"] for row in client.get("/api/goals?status=active", headers=headers).raise_for_status().json()["goals"]] == [task.id]
    assert client.post(path, headers=headers, json=settings).raise_for_status().json() == result
    assert client.post(f"/api/conversations/{child}/task/resume", headers=headers, json=settings).raise_for_status().json() == result
    assert client.post(path, headers=headers, json={**settings, "model": "replacement"}).status_code == 409
    assert client.post(path, headers=headers, json={**settings, "provider_id": "other"}).status_code == 409
    alias = {**settings, "provider": settings["provider_id"]}
    alias.pop("provider_id")
    assert client.post(path, headers=headers, json=alias).raise_for_status().json() == result
    assert client.post(path, headers=headers, json={"goal_id": task.id}).raise_for_status().json() == result
    assert client.post(path, headers=headers, json={"goal_id": task.id, "model": "selected"}).raise_for_status().json() == result
    assert client.put(f"/api/conversations/{source}/task", headers=headers,
                      json={"revision": task.revision, "objective": "Overwrite the waiting task"}).status_code == 409
    if stop_waiting:
        stopped = client.post(goal_path + "/pause", headers=headers, json={
            "conversation_id": child, "revision": snapshot["revision"],
        }).raise_for_status().json()["task"]
        assert stopped["conversation_id"] == source and stopped["status"] == "paused"
        assert client.post(path, headers=headers, json=settings).status_code == 409
        result = client.post(path, headers=headers, json={**settings, "revision": stopped["revision"]}).raise_for_status().json()
        assert result["conversation_id"] != child
        assert store.claim_continuation(child, str(tmp_path)) is None
        child = result["conversation_id"]
        assert store.latest_continuation(source) == child

    reopened = ConversationStore(tmp_path / "conversations")
    assert reopened.recover_running_after_restart() == 0
    options, seed = reopened.claim_continuation(child, str(tmp_path))
    assert options["model"] == "selected" and options["provider_id"] == "fixture"
    assert options["task_state"]["progress"]["items"][0]["evidence"] == "Build passed"
    assert options["task_state"]["progress"]["blocker"] == ""
    assert options["task_state"]["terminal_jobs"] == ["fixture-package-job"]
    assert seed[0]["source"] == TASK_RESUME_SOURCE
    assert [row[TURN_INPUT_RECEIPT] for row in seed[1:]] == [first, second]
    saved = reopened.tasks.find(task.id)
    assert saved.options.model == "selected" and saved.conversation_ids == [source, child]
    assert reopened.claim_continuation(child, str(tmp_path)) is None

    monkeypatch.setattr(routes, "store", reopened)
    monkeypatch.setitem(routes.active_streams, child, streaming.ActiveStream(child, goal_id=task.id))
    active_path = f"/api/conversations/{child}/task/resume"
    assert client.post(active_path, headers=headers, json=alias).raise_for_status().json() == {"conversation_id": child}
    assert client.post(active_path, headers=headers, json={**alias, "model": "replacement"}).status_code == 409


def test_receipt_is_bound_to_the_submitting_run_and_survives_source_deletion(tmp_path, monkeypatch):
    store, client, auth = fixture_gateway(tmp_path, monkeypatch)
    source = store.create_conversation()
    successor = store.create_conversation()
    plan = TaskStart(objective="Verify the synthetic result", items=["Inspect the saved result"])
    goal = store.tasks.start(source, plan, str(tmp_path), "Original synthetic request", TaskResume())
    owner = streaming.ActiveStream(source, task_token="fixture-token", initial_task_progress=goal.progress)
    routes.active_streams[source] = owner
    submit = f"/api/conversations/{source}/task/steering"
    receipt = str(uuid4())
    exact = {"goal_id": goal.id, "receipt": receipt, "message": "Check the later synthetic result.", "expected_run_id": owner.run_id}
    assert client.post(submit, json={**exact, "expected_run_id": str(uuid4())}, headers=auth).status_code == 409
    assert client.post(submit, json=exact, headers=auth).status_code == 202
    assert client.post(submit, json=exact, headers=auth).status_code == 202
    assert client.post(submit, json={**exact, "message": "Another direction"}, headers=auth).status_code == 409
    path = f"/api/goals/{goal.id}/directions/{receipt}"
    saved = client.get(path, headers=auth).raise_for_status().json()
    assert saved == {"goal_id": goal.id, "receipt": receipt, "state": "queued", "accepted_conversation_id": source,
                     "accepted_run_id": owner.run_id, "applied_conversation_id": None}

    current = store.tasks.find(goal.id)
    assert len(current.steering_entries) == 1
    applied = current.steering_entries[0].model_copy(update={"applied_to": successor})
    store.tasks.save(current, conversation_ids=[source, successor], steering_entries=[applied])
    routes.active_streams.pop(source)
    assert client.delete(f"/api/conversations/{source}", headers=auth).status_code == 200
    reopened = ConversationStore(tmp_path / "conversations")
    monkeypatch.setattr(routes, "store", reopened)
    assert reopened.tasks.list_for_conversation(source) == []
    assert client.get(path, headers=auth).json() == {**saved, "state": "applied", "applied_conversation_id": successor}
    replay = client.post(submit, json=exact, headers=auth)
    assert replay.status_code == 202 and replay.json() == {"receipt": receipt}
    assert client.post(submit, json={**exact, "message": "Replacement text"}, headers=auth).status_code == 409
    assert client.post(submit, json={**exact, "receipt": str(uuid4())}, headers=auth).status_code == 409
    assert client.post(f"/api/conversations/{successor}/task/steering", json=exact, headers=auth).status_code == 409
    monkeypatch.setattr(routes, "task_workspace", lambda: str(tmp_path / "other"))
    assert client.get(path, headers=auth).status_code == 404
    assert client.post(submit, json=exact, headers=auth).status_code == 409


def test_activity_pages_stay_with_the_saved_goal_revision_and_exclude_content(tmp_path, monkeypatch):
    store, client, auth = fixture_gateway(tmp_path, monkeypatch)
    source = store.create_conversation()
    successor = store.create_conversation()
    label = "Inspect fixture"
    goal = store.tasks.edit(source, TaskEdit(objective=label, criteria=[label]), str(tmp_path))
    queued = store.tasks.queue_steering(goal, "Private fixture direction", "receipt-one")
    moved = store.tasks.save(queued, conversation_ids=[source, successor], status="active", steering_entries=[
        queued.steering_entries[0].model_copy(update={"applied_to": successor}),
    ])
    checked = store.tasks.checkpoint(moved, TaskCheckpointUpdate(items=[{"text": label, "evidence": "Private proof A"}]))
    url = f"/api/goals/{goal.id}/activity"
    page = client.get(url, params={"limit": 1}, headers=auth).raise_for_status().json()
    assert page["events"][0]["kinds"] == ["verification_changed"]
    assert page["events"][0]["occurred_at"]
    updated = store.tasks.checkpoint(checked, TaskCheckpointUpdate(items=[{"text": label, "evidence": "Private proof B"}]))
    assert updated.activity.events[-1].verified_count == checked.activity.events[-1].verified_count
    older = client.get(url, params={"cursor": page["next_cursor"]}, headers=auth).raise_for_status().json()
    assert older["as_of_revision"] == checked.revision
    assert [event["revision"] for event in older["events"]] == [moved.revision, queued.revision, goal.revision]
    assert older["events"][0]["kinds"] == ["direction_applied", "handed_off", "resumed"]
    assert "Private" not in str(older) + str(page)
