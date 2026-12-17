"""Cover exact continuation publication, recovery, and cancellation."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest

from gateway import conversation_store, routes, streaming
from gateway.api import app
from gateway.conversation_store import CONTINUATION_PENDING, ConversationStore, ConversationWorkspaceMismatch, GoalContinuation
from src.message_provenance import TASK_RESUME_SOURCE, TURN_INPUT_RECEIPT
from src.task_checklist import TaskCheckpointUpdate, TaskResume, TaskStart


def publish_fixture(store, workspace):
    origin = store.create_conversation()
    turn = str(uuid4())
    store.update_status(origin, "running", accepted_turn_id=turn)
    store.save_messages(origin, [{"role": "user", "content": "Check the synthetic deployment."}])
    store.queue_turn_input(origin, "first-direction", "Check the staging build first.")
    store.queue_turn_input(origin, "second-direction", "Keep the saved scope.")
    plan = {"source_turn_id": turn, "workspace": str(workspace), "receipt": "first-publication",
            "prompt": "Continue checking the synthetic deployment.", "provider": "fixture",
            "options": {"provider_id": "fixture", "model": "fixture-model", "max_iterations": 7}}
    return origin, plan, store.publish_continuation(origin, **plan)


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["source", "child"])
async def test_replace_cannot_strand_a_saved_launch(tmp_path, monkeypatch, side):
    store = ConversationStore(tmp_path)
    source, _, child = publish_fixture(store, tmp_path)
    monkeypatch.setattr(routes, "store", store)
    monkeypatch.setattr(routes, "task_workspace", lambda: str(tmp_path))
    target = child if side == "child" else source
    original = store.get_messages(target)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.put(f"/api/conversations/{target}", json={"messages": []})
    assert response.status_code == 409
    reopened = ConversationStore(tmp_path)
    assert reopened.pending_continuations(str(tmp_path)) == [child]
    assert reopened.get_messages(target) == original
    assert reopened.claim_continuation(child, str(tmp_path)) is not None
    assert reopened.claim_continuation(child, str(tmp_path)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["source", "successor", "subagent"])
async def test_delete_checks_workspace_before_cancelling_or_removing(tmp_path, monkeypatch, target):
    workspace = str(tmp_path / "original")
    store = ConversationStore(tmp_path)
    source = store.create_conversation(workspace=workspace)
    successor = store.publish_continuation(source, source_turn_id=None, workspace=workspace, receipt="handoff",
                                           prompt="continue", provider="fixture", options={})
    nested = store.create_conversation(parent_id=source, conv_type="subagent")
    monkeypatch.setattr(routes, "store", store)
    monkeypatch.setattr(routes, "task_workspace", lambda: str(tmp_path / "other"))
    cancelled = []

    async def cancel(cid):
        cancelled.append(cid)

    monkeypatch.setattr(routes, "_cancel_active_stream", cancel)
    cid = {"source": source, "successor": successor, "subagent": nested}[target]
    with pytest.raises(ConversationWorkspaceMismatch):
        await routes.delete_conversation(cid)
    assert cancelled == []
    assert store.pending_continuations(workspace) == [successor]
    monkeypatch.setattr(routes, "task_workspace", lambda: workspace)
    assert (await routes.delete_conversation(cid))["deleted"] == cid


def test_publication_is_exact_and_keeps_committed_inputs_until_the_successor(tmp_path):
    store = ConversationStore(tmp_path)
    origin, plan, successor = publish_fixture(store, tmp_path)
    assert store.publish_continuation(origin, **plan) == successor
    assert len(store.list_conversations()) == 2
    assert store.get_metadata(successor)["status"] == CONTINUATION_PENDING
    assert store.get_metadata(successor)["continued_from"] == origin
    assert "continuation_launch" not in store.get_metadata(successor)
    assert store.pending_turn_inputs(origin) == []
    for change in ({"source_turn_id": str(uuid4())}, {"receipt": "changed"}, {"prompt": "Replacement"},
                   {"options": {"model": "changed"}}):
        with pytest.raises(ValueError):
            store.publish_continuation(origin, **{**plan, **change})

    reopened = ConversationStore(tmp_path)
    assert reopened.recover_running_after_restart() == 0
    assert reopened.pending_continuations(str(tmp_path / "other")) == []
    assert reopened.claim_continuation(successor, str(tmp_path / "other")) is None
    options, seed = reopened.claim_continuation(successor, str(tmp_path))
    assert options == {**plan["options"], "provider": plan["provider"]}
    assert [message[TURN_INPUT_RECEIPT] for message in seed[1:]] == ["first-direction", "second-direction"]
    assert [row["content"] for row in reopened.get_frontend_messages(successor)] == [row["content"] for row in seed]
    assert reopened.claim_continuation(successor, str(tmp_path)) is None
    restarted_after_claim = ConversationStore(tmp_path)
    assert restarted_after_claim.recover_running_after_restart() == 1
    assert restarted_after_claim.pending_continuations(str(tmp_path)) == []
    assert restarted_after_claim.latest_continuation(origin) == successor


@pytest.mark.asyncio
async def test_pending_stream_refuses_a_different_workspace_even_for_a_legacy_launch(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    _, _, successor = publish_fixture(store, tmp_path)
    with store._lock:
        store._index[successor].pop("workspace_scope")
        store._save_index()
    reopened = ConversationStore(tmp_path)
    monkeypatch.setattr(routes, "store", reopened)
    monkeypatch.setattr(routes, "task_workspace", lambda: str(tmp_path / "foreign"))
    with pytest.raises(ConversationWorkspaceMismatch, match="original workspace"):
        await routes.resume_stream(successor, None)
    assert reopened.pending_continuations(str(tmp_path)) == [successor]


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_source", [False, True])
async def test_cancelling_a_saved_goal_requires_its_original_workspace(tmp_path, monkeypatch, legacy_source):
    workspace = str(tmp_path / "original")
    store = ConversationStore(tmp_path)
    source = store.create_conversation(workspace=None if legacy_source else workspace)
    turn = str(uuid4())
    store.update_status(source, "max_iterations_reached", accepted_turn_id=turn)
    objective = "Check the saved fixture."
    options = TaskResume(provider="fixture", model="selected")
    goal = store.tasks.start(source, TaskStart(objective=objective, items=[objective]), workspace, objective, options)
    successor = store.publish_continuation(source, source_turn_id=turn, receipt="fixture-goal-cancel",
                                           workspace=workspace, prompt=objective, provider="fixture",
                                           options=options.model_dump(exclude_none=True),
                                           goal=GoalContinuation(goal.id, goal.revision, "", 0))
    monkeypatch.setattr(routes, "store", store)
    monkeypatch.setattr(routes, "task_workspace", lambda: str(tmp_path / "other"))
    monkeypatch.setattr(routes, "active_streams", {})

    for conversation_id in (source, successor):
        with pytest.raises(ConversationWorkspaceMismatch, match="original workspace"):
            await routes.cancel_conversation_stream(conversation_id)
    assert store.tasks.find(goal.id) == goal
    assert store.pending_goal_continuations(workspace) == {goal.id: successor}

    monkeypatch.setattr(routes, "task_workspace", lambda: workspace)
    await routes.cancel_conversation_stream(source)
    assert store.tasks.find(goal.id).status == "paused"
    assert store.pending_goal_continuations(workspace) == {}
    assert store.get_metadata(successor)["status"] == "interrupted"


@pytest.mark.asyncio
async def test_saved_launch_uses_original_options_once_even_when_dispatchers_race(tmp_path, monkeypatch):
    original = ConversationStore(tmp_path)
    _, _, successor = publish_fixture(original, tmp_path)
    store = ConversationStore(tmp_path)
    monkeypatch.setattr(streaming, "store", store)
    monkeypatch.setattr(streaming, "task_workspace", lambda: str(tmp_path))
    monkeypatch.setattr(streaming, "active_streams", {})
    monkeypatch.setattr(streaming, "_streams_lock", asyncio.Lock())
    dispatched = []

    async def proxy(stream, body):
        dispatched.append(body)

    monkeypatch.setattr(streaming, "_proxy_backend_stream", proxy)
    attempts = await asyncio.gather(*(streaming.launch_saved_continuation(successor) for _ in range(8)))
    assert attempts.count(True) == 1
    await streaming.active_streams[successor].task
    assert len(dispatched) == 1
    body = dispatched[0]
    assert (body["provider_id"], body["model"], body["max_iterations"]) == ("fixture", "fixture-model", 7)
    assert body["message_receipt"] == "second-direction"
    assert body["messages"][-1][TURN_INPUT_RECEIPT] == "first-direction"


@pytest.mark.asyncio
async def test_idle_recovery_waits_for_a_saved_continuation(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    source = store.create_conversation()
    stream = streaming.ActiveStream(source, provider="fixture")
    active = {}
    first_scan, dispatched = asyncio.Event(), asyncio.Event()
    pending = store.pending_continuations
    scan_count = 0
    register = streaming._register_saved_continuation
    attempts = []

    def scan(workspace):
        nonlocal scan_count
        scan_count += 1
        first_scan.set()
        return pending(workspace)

    def transient_claim_error(cid):
        attempts.append(cid)
        if len(attempts) == 1:
            raise OSError("temporary fixture write error")
        return register(cid)

    class ReadyWorker:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, *_args, **_kwargs):
            return httpx.Response(200, json={"shell_alive": True})

    async def proxy(_stream, _body):
        dispatched.set()

    monkeypatch.setattr(streaming, "store", store)
    monkeypatch.setattr(streaming, "task_workspace", lambda: str(tmp_path))
    monkeypatch.setattr(streaming, "active_streams", active)
    monkeypatch.setattr(streaming, "_streams_lock", asyncio.Lock())
    monkeypatch.setattr(store, "pending_continuations", scan)
    monkeypatch.setattr(streaming, "_register_saved_continuation", transient_claim_error)
    monkeypatch.setattr(streaming, "_proxy_backend_stream", proxy)
    monkeypatch.setattr(streaming, "_run_session_end_memory_ops", lambda *_: None)
    monkeypatch.setattr(streaming.httpx, "AsyncClient", lambda **_: ReadyWorker())
    recovery = asyncio.create_task(streaming.recover_saved_continuations())
    try:
        await asyncio.wait_for(first_scan.wait(), timeout=1)
        assert scan_count == 1
        original = [{"role": "user", "content": "Check saved fixture output."}]
        await streaming._start_continuation(stream, "Read the saved fixture output.", original, {})
        await asyncio.wait_for(dispatched.wait(), timeout=0.8)
        assert attempts == [stream.new_conversation_id] * 2
        assert list(active) == [stream.new_conversation_id]
    finally:
        recovery.cancel()
        await asyncio.gather(recovery, return_exceptions=True)
    assert streaming._continuation_wakeup is None


def test_cancelling_waiting_successor_keeps_the_transcript_and_prevents_launch(tmp_path):
    store = ConversationStore(tmp_path)
    origin, _, successor = publish_fixture(store, tmp_path)
    assert not store.stop_pending_continuation(successor, str(tmp_path / "other"))
    assert store.stop_pending_continuation(successor, str(tmp_path))
    reopened = ConversationStore(tmp_path)
    assert reopened.claim_continuation(successor, str(tmp_path)) is None
    assert reopened.latest_continuation(origin) == successor
    assert reopened.get_messages(successor)[-1][TURN_INPUT_RECEIPT] == "second-direction"


def test_deleting_source_stops_only_the_unclaimed_successor(tmp_path):
    store = ConversationStore(tmp_path)
    source, _, pending = publish_fixture(store, tmp_path)
    another, _, claimed = publish_fixture(store, tmp_path)
    assert store.claim_continuation(claimed, str(tmp_path)) is not None
    assert store.delete_conversation(source) == [source]
    assert store.delete_conversation(another) == [another]
    reopened = ConversationStore(tmp_path)
    assert reopened.pending_continuations(str(tmp_path)) == []
    assert reopened.get_metadata(pending)["status"] == "interrupted"
    assert reopened.get_metadata(claimed)["status"] == "running"
    assert reopened.get_messages(pending)[-1][TURN_INPUT_RECEIPT] == "second-direction"


@pytest.mark.asyncio
async def test_new_post_to_the_old_chat_cannot_replace_a_saved_waiting_successor(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    source, plan, pending = publish_fixture(store, tmp_path)
    monkeypatch.setattr(routes, "store", store)
    monkeypatch.setattr(routes, "active_streams", {})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
        response = await client.post("/api/chat", json={"conversation_id": source, "message": "Send another task."},
                                     headers={"X-Aurora-Turn-ID": str(uuid4())})
    assert response.status_code == 409
    assert response.json()["detail"] == {"code": "continuation_pending", "conversation_id": pending}
    assert store.get_metadata(source)["accepted_turn_id"] == plan["source_turn_id"]
    assert store.pending_continuations(str(tmp_path)) == [pending]


@pytest.mark.asyncio
async def test_turn_admission_rechecks_the_successor_after_waiting_for_cancellation(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    source = store.create_conversation()
    before = str(uuid4())
    store.update_status(source, "running", accepted_turn_id=before)
    store.save_messages(source, [{"role": "user", "content": "Keep the exact original turn."}])
    successor = None

    class Request:
        async def json(self):
            return {"conversation_id": source, "message": "A new late turn."}

    async def finish_during_cancel(cid):
        nonlocal successor
        await asyncio.sleep(0)
        successor = store.publish_continuation(cid, source_turn_id=before, receipt="published-during-cancel",
                                               workspace=str(tmp_path), prompt="Continue the original turn.",
                                               provider="fixture", options={})

    async def unexpected_dispatch(_stream, _body):
        pass

    monkeypatch.setattr(routes, "store", store)
    monkeypatch.setattr(routes, "active_streams", {})
    monkeypatch.setattr(routes, "_cancel_active_stream", finish_during_cancel)
    monkeypatch.setattr(routes, "_proxy_backend_stream", unexpected_dispatch)
    with pytest.raises(routes.HTTPException) as error:
        await routes.proxy_chat(Request(), uuid4())
    assert error.value.status_code == 409
    assert error.value.detail["conversation_id"] == successor
    assert store.get_metadata(source)["accepted_turn_id"] == before
    assert store.pending_continuations(str(tmp_path)) == [successor]


def test_goal_recovers_after_ownership_move_but_before_worker_claim(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    source = store.create_conversation()
    turn = str(uuid4())
    store.update_status(source, "max_iterations_reached", accepted_turn_id=turn)
    labels = ["Verify the fixture build", "Verify the fixture integration"]
    goal = store.tasks.start(source, TaskStart(objective="Verify release", items=labels), str(tmp_path),
                             "Verify the fixture release", TaskResume(provider="fixture", model="selected"))
    checkpoint = TaskCheckpointUpdate(items=[{"text": labels[0], "evidence": "Observed exit zero"}])
    saved = store.tasks.checkpoint(goal, checkpoint)
    saved = store.tasks.save(saved, terminal_jobs=["persistent-fixture-handle"])
    saved = store.tasks.queue_steering(saved, "Keep the integration check in scope.", "accepted-direction")
    plan = GoalContinuation(saved.id, saved.revision, "Continue after the build", 0)
    successor = store.publish_continuation(source, source_turn_id=turn, receipt="exact-goal-handoff", workspace=str(tmp_path),
                                           prompt="Continue task: Verify release", provider="fixture",
                                           options={"model": "selected", "max_iterations": 8}, goal=plan)
    assert store.pending_goal_continuations(str(tmp_path)) == {goal.id: successor}
    assert store.pending_goal_continuation(saved) == successor
    assert store.tasks.find(goal.id).conversation_id == source
    write = conversation_store._atomic_write_json

    def interrupt(path, value):
        if path.name == "index.json" and value.get(successor, {}).get("status") == "running":
            raise OSError("synthetic interrupted worker claim")
        write(path, value)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(conversation_store, "_atomic_write_json", interrupt)
        with pytest.raises(OSError, match="worker claim"):
            store.claim_continuation(successor, str(tmp_path))
    reopened = ConversationStore(tmp_path)
    transferred = reopened.tasks.find(goal.id)
    assert transferred.conversation_ids == [source, successor]
    assert reopened.pending_goal_continuation(transferred) == successor
    assert len([event for event in transferred.activity.events if "handed_off" in event.kinds]) == 1
    assert reopened.recover_running_after_restart() == 0
    assert reopened.claim_continuation(successor, str(tmp_path / "foreign")) is None
    options, seed = reopened.claim_continuation(successor, str(tmp_path))
    assert options["model"] == "selected" and options["max_iterations"] == 8
    assert options["task_state"]["progress"]["items"][0]["evidence"] == "Observed exit zero"
    assert options["task_state"]["terminal_jobs"] == ["persistent-fixture-handle"]
    assert seed[0]["source"] == TASK_RESUME_SOURCE
    assert reopened.get_frontend_messages(successor)[0]["source"] == TASK_RESUME_SOURCE
    assert seed[1][TURN_INPUT_RECEIPT] == "accepted-direction" and len(seed) == 2
    assert transferred.steering_history[0].applied_to == successor
    assert reopened.tasks.find(goal.id).revision == transferred.revision
    assert reopened.claim_continuation(successor, str(tmp_path)) is None
    assert reopened.pending_goal_continuation(reopened.tasks.find(goal.id)) is None


@pytest.mark.asyncio
async def test_saved_goal_continues_with_a_legacy_user_reply_without_a_receipt(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    source = store.create_conversation()
    store.update_status(source, "completed")
    task = store.tasks.start(source, TaskStart(objective="Verify the fixture", items=["Read the result"]),
                             str(tmp_path), "Verify the fixture", TaskResume())
    queued = store.tasks.queue_steering(task, "Read the first saved output.", "queued-direction")
    paused = store.tasks.save(queued, status="paused")
    goal = store.tasks.reopen(paused, "Then read the new output.", TaskResume(), None)
    plan = GoalContinuation(goal.id, goal.revision, "Continue together", 0)
    successor = store.publish_continuation(source, source_turn_id=None, receipt="legacy-goal-handoff",
                                           workspace=str(tmp_path), prompt="Continue the fixture", provider="fixture",
                                           options={"model": "chosen"}, goal=plan)
    reopened = ConversationStore(tmp_path)
    monkeypatch.setattr(streaming, "store", reopened)
    monkeypatch.setattr(streaming, "task_workspace", lambda: str(tmp_path))
    monkeypatch.setattr(streaming, "WORKSPACE", tmp_path)
    monkeypatch.setattr(streaming, "active_streams", {})
    monkeypatch.setattr(streaming, "_streams_lock", asyncio.Lock())
    calls = []

    async def proxy(_stream, body):
        calls.append(body)

    monkeypatch.setattr(streaming, "_proxy_backend_stream", proxy)
    assert await streaming.launch_saved_continuation(successor)
    await streaming.active_streams[successor].task
    assert len(calls) == 1 and calls[0]["message"] == "Then read the new output."
    assert calls[0].get("message_receipt") is None
    assert calls[0]["messages"][-1][TURN_INPUT_RECEIPT] == "queued-direction"
    assert [entry.applied_to for entry in reopened.tasks.find(goal.id).steering_history] == [successor, successor]
    assert not await streaming.launch_saved_continuation(successor)


@pytest.mark.asyncio
async def test_source_finalizer_preserves_a_goal_when_worker_claim_fails(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    source = store.create_conversation()
    turn = str(uuid4())
    store.update_status(source, "running", accepted_turn_id=turn)
    goal = store.tasks.start(source, TaskStart(objective="Verify the fixture", items=["Inspect the result"]),
                             str(tmp_path), "Verify the fixture", TaskResume(provider="fixture", model="selected"))
    goal = store.tasks.queue_steering(goal, "Keep the accepted fixture direction.", "queued-fixture-direction")
    stream = streaming.ActiveStream(source, task_token="fixture-token", goal_id=goal.id, turn_id=turn,
                                    initial_task_progress=goal.progress)
    monkeypatch.setattr(streaming, "store", store)
    monkeypatch.setattr(streaming, "WORKSPACE", tmp_path)
    monkeypatch.setattr(streaming, "active_streams", {source: stream})
    monkeypatch.setattr(streaming, "_streams_lock", asyncio.Lock())
    monkeypatch.setattr(streaming, "_run_session_end_memory_ops", lambda *_: None)

    def cannot_claim(_conversation_id):
        raise OSError("The fixture interrupts the worker claim.")

    monkeypatch.setattr(streaming, "_register_saved_continuation", cannot_claim)
    history = [{"role": "user", "content": "Verify the fixture."}]
    done = json.dumps({"status": "max_iterations_reached", "messages": history, "raw_messages": history})
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=f"event: done\ndata: {done}\n\n"))
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: real_client(transport=transport, **options))
    await streaming._proxy_backend_stream(stream, {"messages": []})

    child = stream.new_conversation_id
    assert child and stream.finished and store.get_metadata(source)["status"] == "continued"
    reopened = ConversationStore(tmp_path)
    assert reopened.tasks.find(goal.id).status == "active"
    assert reopened.pending_goal_continuations(str(tmp_path)) == {goal.id: child}
    settings, inputs = reopened.claim_continuation(child, str(tmp_path))
    assert settings["model"] == "selected"
    assert inputs[-1][TURN_INPUT_RECEIPT] == "queued-fixture-direction"
    assert reopened.tasks.find(goal.id).conversation_id == child
    assert reopened.claim_continuation(child, str(tmp_path)) is None


@pytest.mark.parametrize("stalled", [0, 1])
def test_generation_limit_handoff_preserves_checks_and_stops_if_no_progress(tmp_path, monkeypatch, stalled):
    store = ConversationStore(tmp_path)
    source = store.create_conversation()
    store.update_status(source, "completion_budget_reached")
    labels = ["Verify the fixture build", "Verify the fixture integration"]
    goal = store.tasks.start(source, TaskStart(objective="Verify release", items=labels), str(tmp_path),
                             "Verify the fixture release", TaskResume())
    progress = TaskCheckpointUpdate(items=[{"text": labels[0], "evidence": "Observed exit zero"}])
    goal = store.tasks.checkpoint(goal, progress)
    goal = store.tasks.save(goal, stalled=stalled)
    stream = streaming.ActiveStream(source, initial_task_progress=goal.progress, status="completion_budget_reached")
    monkeypatch.setattr(streaming, "store", store)
    monkeypatch.setattr(streaming, "task_workspace", lambda: str(tmp_path))
    monkeypatch.setattr(streaming, "active_streams", {source: stream})
    monkeypatch.setattr(streaming, "_register_saved_continuation", lambda _: False)
    monkeypatch.setattr(streaming, "_run_session_end_memory_ops", lambda *_: None)

    streaming._finish_task_segment(stream, [{"role": "user", "content": "Verify the fixture release"}], set())

    if stalled:
        assert store.tasks.find(goal.id).status == "paused"
        assert store.tasks.find(goal.id).reason == "no_progress" and stream.status == "interrupted"
        assert stream.new_conversation_id is None
    else:
        assert stream.status == "continued"
        body, seed = store.claim_continuation(stream.new_conversation_id, str(tmp_path))
        assert body["task_state"]["progress"]["items"][0]["evidence"] == "Observed exit zero"
        assert "reached its output limit" in store.tasks.find(goal.id).handoff
        assert seed[0]["source"] == TASK_RESUME_SOURCE
