import json
import sys
from uuid import uuid4

import pytest

from gateway.conversation_store import ConversationStore
from src.providers import messages_for_provider
from src.tool_evidence import (
    CONTEXT_CUT,
    TERMINAL_EVIDENCE,
    compact_provider_view,
    read_result,
)
from src.tool_executor import execute_tool_calls


def _call(call_id, name, arguments="{}"):
    return {
        "id": call_id, "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _batch(call_id, body):
    return [
        {"role": "assistant", "tool_calls": [_call(call_id, "read_file")]},
        {"role": "tool", "tool_call_id": call_id, "content": body},
    ]


def test_reused_call_id_cannot_return_a_different_original_result():
    transcript = _batch("reused", "first preview") + _batch("reused", "second preview")
    transcript[1][TERMINAL_EVIDENCE] = "first evidence"
    transcript[3][TERMINAL_EVIDENCE] = "second evidence"
    assert read_result(transcript, {"tool_call_id": "reused"}).startswith("Error:")


def test_duplicate_result_ids_are_not_compacted_into_unreadable_references():
    messages = _batch("reused", "abc def\n" * 3600) + _batch("reused", "second result")
    for index in range(24):
        messages.extend(_batch(str(index), "recent result"))
    outgoing = messages_for_provider(messages)
    compact_provider_view(messages, outgoing, "balanced", 10000, 1000, known_window=False)
    assert CONTEXT_CUT not in messages[1]
    assert outgoing[1]["content"] == messages[1]["content"]
    messages[2:] = messages[4:]
    outgoing = messages_for_provider(messages)
    compact_provider_view(messages, outgoing, "balanced", 10000, 1000, known_window=False)
    assert CONTEXT_CUT in messages[1]


def test_compaction_reuses_saved_cut_and_keeps_original():
    content = ("line text with several words\n" * 1500)
    diagnostics = "FAILED tests/test_checkout.py::test_expected"
    original = content[:18000] + "\n" + diagnostics + "\n" + content[18000:]
    messages = [{"role": "user", "content": "Keep the original request."}]
    messages.extend(_batch("old", original))
    for index in range(24):
        messages.extend(_batch(str(index), "recent evidence"))

    outgoing = messages_for_provider(messages)
    compact_provider_view(messages, outgoing, "balanced", 10000, 1000, known_window=False)
    saved_cut = messages[2][CONTEXT_CUT]
    assert "Omitted" in outgoing[2]["content"]
    assert diagnostics in outgoing[2]["content"]
    assert messages[2]["content"] == original
    assert outgoing[-1]["content"] == "recent evidence"

    outgoing_again = messages_for_provider(messages)
    compact_provider_view(messages, outgoing_again, "compact", 10000, 1000, known_window=False)
    assert messages[2][CONTEXT_CUT] == saved_cut
    assert outgoing_again[2]["content"] == outgoing[2]["content"]
    assert CONTEXT_CUT not in outgoing_again[2]
    assert "line text" in read_result(messages, {"tool_call_id": "old", "offset": saved_cut[0]})


def test_single_line_compaction_preserves_diagnostics_and_can_be_disabled():
    content = ("x" * 22_000) + " ERROR /workspace/failed.py " + ("y" * 22_000)
    messages = _batch("long", content)
    for index in range(24):
        messages.extend(_batch(str(index), "recent"))
    outgoing = messages_for_provider(messages)
    compact_provider_view(messages, outgoing, "compact", 10000, 1000, known_window=True)
    assert "ERROR /workspace/failed.py" in outgoing[1]["content"]
    assert "read_current_tool_result" in outgoing[1]["content"]
    assert len(outgoing[1]["content"]) < len(content)
    unclipped = messages_for_provider(messages)
    compact_provider_view(messages, unclipped, "off", 10000, 1000, known_window=True)
    assert unclipped[1]["content"] == content and CONTEXT_CUT not in unclipped[1]


@pytest.mark.skipif(sys.platform == "win32", reason="Requires AuroraCoder's Linux shell")
def test_fork_keeps_omitted_terminal_evidence_after_source_deletion(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMINAL_MAX_OUTPUT_CHARS", "120")
    store = ConversationStore(tmp_path)
    source = store.create_conversation()
    unrelated = store.create_conversation()
    calls = [_call(
        "terminal-evidence", "run_terminal_command",
        json.dumps({"command": """python3 -c 'print("a" * 250 + "unique omitted proof" + "b" * 250)'"""}),
    )]
    transcript = [
        {"role": "user", "content": "Run one check"},
        {"role": "assistant", "tool_calls": calls},
    ]
    execute_tool_calls(calls, transcript, conversation_id=source)
    assert "unique omitted proof" not in transcript[-1]["content"]
    assert "unique omitted proof" in transcript[-1][TERMINAL_EVIDENCE]
    assert TERMINAL_EVIDENCE not in messages_for_provider(transcript)[-1]
    store.save_messages(source, transcript)
    store.update_status(source, "completed")

    fork = store.fork_conversation(
        source, fork_id=str(uuid4()), workspace=str(tmp_path), before_user_message=None, expected_message=None,
    )
    store.delete_conversation(source)
    reopened = ConversationStore(tmp_path)
    fork_messages = reopened.get_messages(fork)
    read_calls = [_call(
        "recover", "read_current_tool_result", '{"tool_call_id": "terminal-evidence"}',
    )]
    execute_tool_calls(read_calls, fork_messages, conversation_id=fork)
    assert "unique omitted proof" in fork_messages[-1]["content"]
    assert "no saved omitted output" in read_result(
        reopened.get_messages(unrelated), {"tool_call_id": "terminal-evidence"},
    )
