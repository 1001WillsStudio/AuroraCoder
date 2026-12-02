"""Cover exact continuation publication, recovery, and cancellation."""

import asyncio
from uuid import uuid4

import pytest

from gateway import streaming
from gateway.conversation_store import CONTINUATION_PENDING, ConversationStore
from src.message_provenance import TURN_INPUT_RECEIPT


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


def test_publication_is_exact_and_keeps_committed_inputs_until_the_successor(tmp_path):
    store = ConversationStore(tmp_path)
    origin, plan, successor = publish_fixture(store, tmp_path)
    assert store.publish_continuation(origin, **plan) == successor
    assert len(store.list_conversations()) == 2
    assert store.get_metadata(successor)["status"] == CONTINUATION_PENDING
    assert store.get_metadata(successor)["continued_from"] == origin
    assert "continuation_launch" not in store.get_metadata(successor)
    assert store.pending_turn_inputs(origin) == []
    for change in ({"source_turn_id": str(uuid4())}, {"receipt": "changed"}):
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


def test_cancelling_waiting_successor_keeps_the_transcript_and_prevents_launch(tmp_path):
    store = ConversationStore(tmp_path)
    origin, _, successor = publish_fixture(store, tmp_path)
    assert not store.stop_pending_continuation(successor, str(tmp_path / "other"))
    assert store.stop_pending_continuation(successor, str(tmp_path))
    reopened = ConversationStore(tmp_path)
    assert reopened.claim_continuation(successor, str(tmp_path)) is None
    assert reopened.latest_continuation(origin) == successor
    assert reopened.get_messages(successor)[-1][TURN_INPUT_RECEIPT] == "second-direction"
