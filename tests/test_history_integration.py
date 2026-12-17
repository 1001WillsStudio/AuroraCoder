"""One workspace and live-turn policy for browsing and exact citations."""
import pytest
from fastapi.testclient import TestClient

from gateway import api, routes, streaming
from gateway.conversation_store import ConversationStore
from gateway.history_sources import VisibleHistoryCache, search_history
from src.history_reference import HistorySearch
from src.task_checklist import AgentTaskTools


@pytest.fixture
def history(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    current, previous = [store.create_conversation(workspace="current") for _ in range(2)]
    stream = streaming.ActiveStream(current, task_token="test-turn")
    monkeypatch.setattr(routes, "active_streams", {current: stream})
    monkeypatch.setattr(routes, "task_workspace", lambda: "current")
    monkeypatch.setattr(routes, "store", store)
    monkeypatch.setattr(api, "AUTH_PASSWORD", "")
    client = TestClient(api.app, headers={"X-Task-Token": stream.task_token})
    yield store, client, previous, stream
    client.close()


def test_page_has_bounded_visible_messages_and_exact_followup(history):
    store, client, previous, stream = history
    answer = "验证" * 450
    messages = [
        {"role": "user", "content": "[TASK INSTRUCTION]\nprivate\n[/TASK INSTRUCTION]\n上线"},
        {"role": "assistant", "content": "private", "tool_calls": [{"id": "t"}]},
        {"role": "tool", "tool_call_id": "t", "content": "private"},
        {"role": "assistant", "content": answer, "reasoning_content": "private"},
    ]
    store.save_messages(previous, messages)
    base = f"/internal/chat-history/{stream.conversation_id}"
    payload = {"conversation_id": previous, "limit": 1}
    assert client.post(base + "/page", json=payload, headers={"X-Task-Token": "wrong"}).status_code == 409
    page = client.post(base + "/page", json=payload).raise_for_status().json()
    assert page["messages"][0]["text"] == "上线" and "private" not in str(page)
    store.save_messages(previous, [*messages, {"role": "user", "content": "追加"}])
    payload["after"] = page["next_after"]
    page = client.post(base + "/page", json=payload).raise_for_status().json()
    row = page["messages"][0]
    assert row["next_offset"] == 600 and row["text"] == answer[:600]
    exact = {key: row[key] for key in ("conversation_id", "index", "anchor")}
    rest = client.post(base + "/read", json={**exact, "offset": 600})
    assert row["text"] + rest.raise_for_status().json()["text"] == answer
    assert client.post(base + "/page", json={**payload, "limit": 11}).status_code == 422
    messages[0]["content"] = "changed boundary"
    store.save_messages(previous, messages)
    assert client.post(base + "/page", json=payload).status_code == 409


def test_page_scope_and_turn_credentials(history):
    store, client, previous, stream = history
    current = stream.conversation_id
    route = f"/internal/chat-history/{current}/page"
    for cid in (current, store.create_conversation(workspace="elsewhere"),
                store.create_conversation(conv_type="subagent", parent_id=current),
                store.create_conversation(conv_type="memory_maintenance"), "missing"):
        assert client.post(route, json={"conversation_id": cid}).status_code == 404
    for connected in (True, False):
        tools = AgentTaskTools(current, stream.task_token, None, accept_turn_inputs=connected)
        assert ("read_conversation_page" in {tool["function"]["name"] for tool in tools.schemas()}) is connected
    stream.cancel_event.set()
    assert client.post(route, json={"conversation_id": previous}).status_code == 409


def test_mixed_keywords_keep_literal_and_workspace_boundaries(history):
    store, client, previous, stream = history
    current = stream.conversation_id
    for cid in (previous, current, store.create_conversation(workspace="elsewhere"),
                store.create_conversation(parent_id=previous, conv_type="subagent")):
        store.save_messages(cid, [{"role": "user", "content": "发布后检查了 Gateway 请求的 TIMEOUT。"}])
    route = f"/internal/chat-history/{current}/search"
    query = {"query": "timeout 发布"}
    assert client.post(route, json=query).json() == {"matches": []}
    matches = client.post(route, json={**query, "match": "keywords"}).json()["matches"]
    assert [m["conversation_id"] for m in matches] == [previous]
    params = {"q": query["query"], "match": "keywords"}
    desktop = client.get("/api/history/search", params=params).json()["matches"]
    assert {m["conversation_id"] for m in desktop} == {current, previous}
    assert matches[0] in desktop and matches[0]["anchor"].startswith("msg1:")
    for phrase in ("发布 missing", "time 发布", "timeout\n发布"):
        assert not client.get("/api/history/search", params={**params, "q": phrase}).json()["matches"]


def test_projection_cache_rechecks_changed_and_deleted_files(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    cid = store.create_conversation()
    store.save_messages(cid, [{"role": "user", "content": "first"}])
    loads = []
    original = store.read_messages_snapshot

    def load(key):
        loads.append(key)
        return original(key)

    monkeypatch.setattr(store, "read_messages_snapshot", load)

    def hits(word):
        return search_history(store, None, "current", HistorySearch(query=word))["matches"]

    assert hits("first") and hits("first") and loads == [cid]
    store.save_messages(cid, [{"role": "user", "content": "other"}])
    assert not hits("first") and hits("other") and len(loads) == 2
    path = tmp_path / f"{cid}.json"
    path.write_text('[{"role":"assistant","content":"third"}]', encoding="utf-8")
    assert hits("third") and not hits("other")
    store.visible_history = VisibleHistoryCache(max_chars=2)
    assert hits("third") and hits("third") and len(loads) == 5
    store.visible_history = VisibleHistoryCache(max_chats=1)
    assert hits("third")
    path.unlink()
    assert not hits("third")


@pytest.mark.parametrize("operation", ["page", "read", "batch", "search"])
def test_revoke_during_history_read_discards_late_response(history, monkeypatch, operation):
    store, client, previous, stream = history
    store.save_messages(previous, [{"role": "user", "content": "not for a new turn"}])
    hit = search_history(store, None, "current", HistorySearch(query="new turn"))["matches"][0]
    ref = {key: hit[key] for key in ("conversation_id", "index", "anchor")}
    payload = {
        "page": {"conversation_id": previous}, "read": ref,
        "batch": {"references": [ref, ref]}, "search": {"query": "new turn"},
    }[operation]
    store.visible_history = VisibleHistoryCache()
    original = store.read_messages_snapshot

    def revoke(cid):
        result = original(cid)
        stream.cancel_event.set()
        return result

    monkeypatch.setattr(store, "read_messages_snapshot", revoke)
    result = client.post(f"/internal/chat-history/{stream.conversation_id}/{operation}", json=payload)
    assert result.status_code == 409 and "not for a new turn" not in result.text
