"""Regression coverage for combining per-chat evidence with cross-Goal references."""
import json
from types import SimpleNamespace

import pytest

from gateway import settings_store, streaming
from gateway.conversation_store import ConversationStore
from gateway.goal_results import read_goal_result, save_result_references
from gateway.history_sources import HistoryChanged
from src import main_flow, tool_evidence, tool_executor
from src.code_sandbox import terminal_output
from src.goal_result import GoalResultRead
from src.task_checklist import AgentTaskTools, TaskResume, TaskStart
from src.tool_evidence import CONTEXT_CUT, READ_RESULT, TERMINAL_EVIDENCE, TerminalResultText, tool_message


def call(name, cid, **arguments):
    return {"type": "function", "id": cid, "function": {"name": name, "arguments": json.dumps(arguments)}}


def terminal_round():
    return [
        {"role": "assistant", "tool_calls": [call("run_terminal_command", "run")]},
        tool_message("run", TerminalResultText("Status: completed\nExit Code: 3\nSTDOUT:\nshort",
                                               "first\n真实的中间证据\nlast")),
    ]


def test_goal_handoff_reads_original_stdout_and_checks_the_anchor(tmp_path):
    store = ConversationStore(tmp_path)
    origin, successor = store.create_conversation(), store.create_conversation()
    task = store.tasks.start(origin, TaskStart(objective="Review", items=["Verify"]),
                             str(tmp_path), "Review", TaskResume())
    messages = terminal_round()
    store.save_messages(origin, messages)
    references = save_result_references(task, messages, set())
    store.tasks.save(task, conversation_ids=[origin, successor], result_references=references)
    reopened = ConversationStore(tmp_path)
    task = reopened.tasks.find(task.id)
    target = GoalResultRead(**task.result_references[0].model_dump())
    result = read_goal_result(reopened, task, target)
    assert result["text"] == "Status: completed\nExit Code: 3\nSTDOUT:\nfirst\n真实的中间证据\nlast"
    messages[-1][TERMINAL_EVIDENCE] = "a changed original"
    reopened.save_messages(origin, messages)
    with pytest.raises(HistoryChanged):
        read_goal_result(reopened, task, target)


def test_current_result_and_prior_goal_requests_have_separate_dispatch():
    messages = terminal_round()
    calls = [call(READ_RESULT, "current", tool_call_id="run"),
             call("read_original_tool_result", "previous", tool_call_id="run", anchor="prior")]
    forwarded = []

    def task_tool(name, args):
        forwarded.append((name, args["anchor"]))
        return "earlier Goal transcript"

    tool_executor.execute_tool_calls(calls, messages, conversation_id="fixture", task_tool_handler=task_tool)
    assert "真实的中间证据" in messages[-2]["content"]
    assert messages[-1]["content"] == "earlier Goal transcript"
    assert forwarded == [("read_original_tool_result", "prior")]
    tool_executor.execute_tool_calls(calls[:1], messages, allowed_tools=set())
    assert "not available" in messages[-1]["content"]


def test_provider_gets_unique_schemas_and_no_raw_evidence(monkeypatch):
    requests = []

    class Captured(Exception):
        pass

    def capture(**request):
        requests.append(request)
        raise Captured

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=capture)))
    monkeypatch.setattr(main_flow.provider_manager, "get_client", lambda _: client)
    monkeypatch.setattr(main_flow.provider_manager, "get_config", lambda _: {"model": "fixture"})
    monkeypatch.setattr(main_flow.provider_manager, "get_model_limits", lambda *_: (4096, 1024))
    monkeypatch.setattr(main_flow, "get_tool_definitions", lambda: [])
    monkeypatch.setattr(main_flow, "prefetch_primary_tools", lambda: None)
    monkeypatch.setattr(main_flow, "load_save_training_flag", lambda: False)
    monkeypatch.setattr(main_flow, "record_provider_failure", lambda *_: None)
    for starting in (False, True):
        state = None if starting else {"status": "active", "earlier_terminal_results": True}
        tools = AgentTaskTools("fixture", "token", state, accept_turn_inputs=True, require_goal_start=starting)
        transcript = [{"role": "system", "content": "test"}, *terminal_round(),
                      {"role": "user", "content": "continue"}]
        with pytest.raises(Captured):
            list(main_flow.generate_chat_responses_stream_native(
                transcript, conversation_id="fixture", task_tools=tools,
            ))
        sent = requests[-1]
        names = [item["function"]["name"] for item in sent["tools"]]
        assert len(names) == len(set(names))
        if starting:
            assert names == ["start_task"]
        else:
            assert {READ_RESULT, "read_original_tool_result", "read_conversation_page"} <= set(names)
        assert "真实的中间证据" not in str(sent) and TERMINAL_EVIDENCE not in str(sent)


def test_streaming_keeps_private_fields_out_of_deltas_without_mutating_storage():
    rows = terminal_round()
    rows[-1][CONTEXT_CUT] = [1, 2, "digest"]
    event = streaming._format_sse("delta", {"raw_messages": rows, "messages": rows})
    assert "short" in event and "真实的中间证据" not in event
    assert TERMINAL_EVIDENCE not in event and CONTEXT_CUT not in event
    assert rows[-1][TERMINAL_EVIDENCE].startswith("first") and CONTEXT_CUT in rows[-1]


def test_parallel_execution_does_not_alias_duplicate_ids(monkeypatch):
    def execute(_name, args, **_kwargs):
        return args, args["file"]

    monkeypatch.setattr(tool_executor, "execute_tool_call", execute)
    calls = [call("read_file", "duplicate", file=path) for path in ("one", "two")]
    messages = []
    tool_executor.execute_tool_calls(calls, messages)
    assert [row["content"] for row in messages] == ["one", "two"]
    incomplete = terminal_round()
    incomplete.append(incomplete[0])
    assert "multiple" in tool_evidence.read_result(incomplete, {"tool_call_id": "run"})


def test_settings_select_compaction_modes_and_reject_invalid_values(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(settings_store, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings_store, "SETTINGS_PATH", path)
    monkeypatch.setattr(tool_evidence, "DATA_DIR", tmp_path)
    assert tool_evidence.load_mode() == "balanced"
    for mode in ("conservative", "balanced", "compact", "off"):
        settings_store.update_settings({"other": {"agent": {"context_compaction": mode}}})
        assert tool_evidence.load_mode() == mode
    with pytest.raises(ValueError, match="compaction mode"):
        settings_store.update_settings({"other": {"agent": {"context_compaction": "invalid"}}})
    assert tool_evidence.load_mode() == "off"


def test_terminal_capture_skips_small_and_oversized_files(tmp_path, monkeypatch):
    monkeypatch.setattr(terminal_output, "MAX_SAVED_OUTPUT_BYTES", 20)
    log = tmp_path / "job.log"
    log.write_bytes(b"small")
    assert terminal_output.read_saved_terminal_output(log, 5) is None
    log.write_bytes(b"123456\r\nabcdef")
    assert terminal_output.read_saved_terminal_output(log, 5) == "123456\nabcdef"
    log.write_bytes(b"x" * 21)
    assert terminal_output.read_saved_terminal_output(log, 5) is None
