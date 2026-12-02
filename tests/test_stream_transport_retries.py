from types import SimpleNamespace

import pytest
from httpx import ReadError

from src import main_flow
from src.task_checklist import AgentTaskTools


def chunk(content="", tool_calls=None, finish_reason="stop"):
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)], usage=None)


def fail_after(chunk_to_yield, exc):
    yield chunk_to_yield
    raise exc


def configure(monkeypatch, responses, *, request_tools=None):
    requests = []
    streams = iter(responses)

    def create(**kwargs):
        requests.append(list(kwargs["messages"]))
        if request_tools is not None:
            request_tools.append({schema["function"]["name"] for schema in kwargs.get("tools", [])})
        return next(streams)

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(main_flow.provider_manager, "get_client", lambda _provider: client)
    monkeypatch.setattr(main_flow.provider_manager, "get_config", lambda _provider: {})
    monkeypatch.setattr(main_flow.provider_manager, "get_model_limits", lambda *_: (4096, 1024))
    monkeypatch.setattr(main_flow, "prefetch_primary_tools", lambda: None)
    monkeypatch.setattr(main_flow, "load_save_training_flag", lambda: False)
    return requests


def run_turn(max_iterations):
    return main_flow.generate_chat_responses_stream_native(
        [{"role": "system", "content": "Test."}, {"role": "user", "content": "Read the file."}],
        max_iterations=max_iterations,
    )


@pytest.mark.parametrize("partial", ["reasoning", "text", "arguments", "apparently_complete_arguments"])
@pytest.mark.parametrize(("finish_reason", "expected"), [
    ("length", "completion_budget_reached"), ("model_context_window_exceeded", "context_limit_reached"),
])
def test_generation_limit_rolls_an_active_goal_without_running_an_incomplete_reply(monkeypatch, partial, finish_reason, expected):
    call = None
    if partial in {"arguments", "apparently_complete_arguments"}:
        arguments = '{"file":' if partial == "arguments" else '{"file":"fixture.md"}'
        call = SimpleNamespace(index=0, id="partial-call", function=SimpleNamespace(name="write_file", arguments=arguments))
    limited = chunk("A partial reply." if partial == "text" else "", [call] if call else None, finish_reason)
    limited.choices[0].delta.reasoning_content = "A partial model thought."
    requests = configure(monkeypatch, [iter([limited])])
    executed = []
    monkeypatch.setattr(main_flow, "execute_tool_calls", lambda *_args, **_kwargs: executed.append(True))
    task = AgentTaskTools("fixture", "fixture-token", {"status": "active"})
    history = [{"role": "system", "content": "Test."}, {"role": "user", "content": "Verify the fixture."}]
    events = list(main_flow.generate_chat_responses_stream_native(history, max_iterations=10, task_tools=task))
    assert len(requests) == 1
    assert not executed
    assert events[-1]["status"] == expected
    assert events[-1]["messages"] == history
    assert [row["role"] for row in history] == ["system", "user"]


def test_explicit_goal_blocks_work_even_in_the_same_batch_as_start(monkeypatch):
    def call(index, identifier, name):
        return SimpleNamespace(index=index, id=identifier, function=SimpleNamespace(name=name, arguments="{}"))

    schemas = []
    configure(monkeypatch, [
        iter([chunk(tool_calls=[call(0, "early", "search_conversations")])]),
        iter([chunk(tool_calls=[call(0, "start", "start_task"), call(1, "same", "search_conversations")])]),
        iter([chunk(tool_calls=[call(0, "after", "search_conversations")])]),
        iter([chunk("Finished")]),
    ], request_tools=schemas)
    monkeypatch.setattr(main_flow, "get_tool_definitions", lambda: [])
    task = AgentTaskTools("fixture", "token", None, accept_turn_inputs=True, require_goal_start=True)
    monkeypatch.setattr(task, "take_turn_inputs", lambda *_args, **_kwargs: False)
    executed = []

    def handle(name, _arguments):
        executed.append(name)
        if name == "start_task":
            task.state = {"status": "active"}
        return "Fixture operation completed."

    monkeypatch.setattr(task, "call", handle)
    history = [{"role": "system", "content": "Test."}, {"role": "user", "content": "Verify the fixture."}]
    final = list(main_flow.generate_chat_responses_stream_native(history, max_iterations=8, task_tools=task))[-1]
    assert schemas[:2] == [{"start_task"}, {"start_task"}]
    assert "search_conversations" in schemas[2]
    assert executed == ["start_task", "search_conversations"]
    assert final["status"] == "completed"
    skipped = {row["tool_call_id"] for row in final["messages"] if row["role"] == "tool" and "not available" in row["content"]}
    assert skipped == {"early", "same"}


def test_explicit_goal_start_retries_are_bounded_without_recording_unaccepted_answers(monkeypatch):
    responses = [iter([chunk("The fixture is finished.")]) for _ in range(3)]
    requests = configure(monkeypatch, responses)
    monkeypatch.setattr(main_flow, "get_tool_definitions", lambda: [])
    task = AgentTaskTools("fixture", "token", None, accept_turn_inputs=True, require_goal_start=True)
    history = [{"role": "system", "content": "Test."}, {"role": "user", "content": "Verify the fixture."}]
    final = list(main_flow.generate_chat_responses_stream_native(history, max_iterations=10, task_tools=task))[-1]
    assert len(requests) == 3
    assert final["status"] == "error" and "did not save the requested Goal" in final["error"]
    assert [row["role"] for row in final["messages"]] == ["system", "user"]


def test_retry_keeps_iteration_and_does_not_reexecute_finished_tool(monkeypatch):
    call = SimpleNamespace(index=0, id="call1",
                           function=SimpleNamespace(name="read_file", arguments="{}"))
    requests = configure(monkeypatch, [
        iter([chunk(tool_calls=[call])]),
        fail_after(chunk("Incomplete"), ReadError("socket closed")),
        iter([chunk("Finished")]),
    ])
    executed = []

    def execute(calls, messages, **_):
        executed.extend(calls)
        messages.append({"role": "tool", "tool_call_id": "call1", "content": "Read once"})
        return {}

    monkeypatch.setattr(main_flow, "execute_tool_calls", execute)
    states = list(run_turn(max_iterations=2))

    assert [call["id"] for call in executed] == ["call1"]
    assert requests[1] == requests[2]
    assert requests[2][-1]["content"] == "Read once"
    assert states[-1]["status"] == "completed"
    assert states[-1]["messages"][-1]["content"] == "Finished"
    assert all(msg["content"] != "Incomplete" for msg in states[-1]["messages"])


def test_transport_retry_is_bounded_and_closes_each_stream(monkeypatch):
    closed = []

    def interrupted(index):
        try:
            yield from fail_after(chunk("Incomplete"), ReadError("socket closed"))
        finally:
            closed.append(index)

    count = main_flow.MAX_STREAMING_RETRIES + 1
    requests = configure(monkeypatch, [interrupted(index) for index in range(count)])

    final = list(run_turn(max_iterations=1))[-1]
    assert final["status"] == "error"
    assert "Connection lost while reading the model response" in final["error"]
    assert [msg["role"] for msg in final["messages"]] == ["system", "user"]
    assert len(requests) == count
    assert closed == list(range(count))


def test_stream_protocol_error_is_reported_without_a_retry(monkeypatch):
    requests = configure(monkeypatch, [fail_after(chunk(), ValueError("invalid payload"))])
    with pytest.raises(ValueError, match="invalid payload"):
        list(run_turn(max_iterations=1))
    assert len(requests) == 1


@pytest.mark.parametrize(
    "arguments, ids, finish_reason",
    [
        ('{"file":', ("first",), "tool_calls"),
        (" ", ("first",), "tool_calls"),
        ("[]", ("first",), "tool_calls"),
        ("{}", ("first", "first"), "tool_calls"),
        ("{}", ("",), "tool_calls"),
        ("{}", ("first",), "length"),
        ("{}", ("first",), None),
    ],
)
def test_unfinished_tool_calls_are_retried_before_commit(monkeypatch, arguments, ids, finish_reason):
    calls = [
        SimpleNamespace(index=index, id=call_id, function=SimpleNamespace(name="read_file", arguments=arguments))
        for index, call_id in enumerate(ids)
    ]
    requests = configure(monkeypatch, [
        iter([chunk(tool_calls=calls, finish_reason=finish_reason)]),
        iter([chunk("Recovered")]),
    ])
    executed = []
    monkeypatch.setattr(main_flow, "execute_tool_calls", lambda *args, **kwargs: executed.append(args))

    final = list(run_turn(1))[-1]

    assert requests[0] == requests[1]
    assert not executed
    assert final["status"] == "completed"
    assert final["messages"][-1]["content"] == "Recovered"
    assert all("tool_calls" not in message for message in final["messages"])


def test_truncated_text_survives_without_marking_the_turn_completed(monkeypatch):
    configure(monkeypatch, [iter([chunk("Partial answer", finish_reason="length")])])
    final = list(run_turn(1))[-1]
    assert final["status"] == "interrupted"
    assert final["messages"][-1]["content"] == "Partial answer"


def test_sdk_close_error_preserves_stream_retry(monkeypatch):
    class Interrupted:
        def __iter__(self):
            raise ReadError("stream interrupted")

        def close(self):
            raise OSError("close failed")

    requests = configure(monkeypatch, [Interrupted(), iter([chunk("Recovered")])])
    final = list(run_turn(1))[-1]
    assert len(requests) == 2
    assert final["status"] == "completed"
