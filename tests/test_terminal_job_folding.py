"""Author regression tests for the published terminal job fold.

These tests cover the behaviour documented in TERMINAL_HANDOFF.md and
published_regression_reference.md: the legacy header format, exact status
reading, malformed arguments, duplicate call IDs with the first result
placed before the second call, results applied once, old call IDs ignored,
stable retention order under the twelve-handle bound and the runnable
developer example in the documentation.
"""

from pathlib import Path
import re

import pytest

from gateway.task_terminal_jobs import pending_terminal_jobs


def run_job(i):
    return f"{i:032x}"


def launch(call_id, job_id, output=None):
    return {
        "role": "assistant",
        "tool_calls": [{
            "id": call_id,
            "function": {
                "name": "run_terminal_command",
                "arguments": '{"command": "sleep 5", "blocking": false}',
            },
        }],
    }, {
        "role": "tool",
        "tool_call_id": call_id,
        "content": output if output is not None else (
            "Status: running\r\nBackground PID: 7\r\nJob ID: " + job_id + "\r\n\r\nsleep started"
        ),
    }


def poll(call_id, job_id, status="completed", output=None, arguments=None):
    if arguments is None:
        arguments = '{"job_id": "' + job_id + '"}'
    return {
        "role": "assistant",
        "tool_calls": [{
            "id": call_id,
            "function": {
                "name": "terminal_job_status",
                "arguments": arguments,
            },
        }],
    }, {
        "role": "tool",
        "tool_call_id": call_id,
        "content": output if output is not None else (
            "Status: " + status + "\nExit Code: 0\nJob ID: " + job_id + "\n"
        ),
    }


def test_goal_handoff_replay_keeps_exact_pending_handles_in_order():
    previous = [run_job(1), run_job(2)]
    messages = list(launch("a", run_job(3)))
    live = pending_terminal_jobs(previous, messages)
    assert live == [run_job(1), run_job(2), run_job(3)]


def test_run_result_adds_a_handle_only_at_status_running():
    messages = [
        {
            "role": "assistant",
            "tool_calls": [{
                "id": "blocked",
                "function": {
                    "name": "run_terminal_command",
                    "arguments": '{"command": "true", "blocking": true}',
                },
            }],
        },
        {
            "role": "tool",
            "tool_call_id": "blocked",
            "content": "Status: completed\nJob ID: " + run_job(9) + "\n",
        },
    ]
    live = pending_terminal_jobs([], messages)
    assert live == []


def test_crlf_and_linux_transcripts_read_identically():
    crlf = pending_terminal_jobs([], list(launch("c", run_job(4))))
    linux = pending_terminal_jobs([], [
        launch("c", run_job(4))[0],
        {
            "role": "tool",
            "tool_call_id": "c",
            "content": "Status: running\nBackground PID: 7\nJob ID: " + run_job(4) + "\n\nsleep started",
        },
    ])
    assert crlf == linux == [run_job(4)]


def test_free_form_and_post_blank_lines_are_never_headers():
    messages = [
        launch("d", run_job(5))[0],
        {
            "role": "tool",
            "tool_call_id": "d",
            "content": "Status: running\nBackground PID: 7\nJob ID: " + run_job(5)
            + "\n\nEcho: Status: completed\nReminder: Job ID: " + run_job(6),
        },
    ]
    live = pending_terminal_jobs([run_job(6)], messages)
    assert live == [run_job(6), run_job(5)]


def test_only_conclusive_matching_polls_clear_a_remembered_handle():
    previous = [run_job(2)]
    completed = poll("f", run_job(2), "completed")
    ended = poll("g", run_job(2), "ended without a recorded exit code")
    live = pending_terminal_jobs(previous, [completed[0], completed[1], ended[0], ended[1]])
    assert live == []


def test_running_and_unknown_polls_keep_the_handle_for_recovery():
    previous = [run_job(2)]
    running = poll("j", run_job(2), "running")
    unknown = poll("k", run_job(2), "unknown")
    live = pending_terminal_jobs(previous, [running[0], running[1], unknown[0], unknown[1]])
    assert live == [run_job(2)]


def test_conflicting_or_malformed_arguments_change_nothing():
    previous = [run_job(2)]
    conflicting = poll("m", run_job(2), arguments='{"job_id": "' + run_job(8) + '"}')
    malformed = poll("n", run_job(2), arguments='{"job_id": ')
    live = pending_terminal_jobs(previous, [conflicting[0], conflicting[1], malformed[0], malformed[1]])
    assert live == [run_job(2)]


def test_legacy_header_without_arguments_still_reads():
    previous = [run_job(2)]
    historical = {
        "role": "assistant",
        "tool_calls": [{"id": "poll", "function": {"name": "terminal_job_status"}}],
    }, {
        "role": "tool",
        "tool_call_id": "poll",
        "content": "Status: completed\nExit Code: 0\nJob ID: " + run_job(2) + "\n",
    }
    live = pending_terminal_jobs(previous, [historical[0], historical[1]])
    assert live == []


def test_old_call_ids_are_ignored_so_a_replay_never_applies_twice():
    previous = [run_job(2)]
    stale = poll("old", run_job(2), "completed")
    live = pending_terminal_jobs(previous, [stale[0], stale[1]], frozenset({"old"}))
    assert live == [run_job(2)]


def test_same_id_ambiguity_keeps_first_result_inert_before_the_second_call():
    previous = [run_job(1)]
    first, result = launch("dup", run_job(2))
    completed = poll("dup", run_job(1), "completed")
    second = launch("dup", run_job(4))[0]
    messages = [first, result, completed[0], completed[1], second]
    live = pending_terminal_jobs(previous, messages)
    assert live == [run_job(1)]


def test_copied_result_is_consumed_once():
    call, result = launch("e", run_job(7))
    live = pending_terminal_jobs([], [call, result, dict(result)])
    assert live == [run_job(7)]


def test_invalid_rows_are_skipped_safely():
    messy = [
        "not a dict",
        {"role": "assistant", "tool_calls": "nope"},
        {"role": "assistant", "tool_calls": [None, {"id": "z", "function": {"name": "run_terminal_command"}}]},
        {"role": "tool", "tool_call_id": None, "content": "Status: running\nJob ID: " + run_job(5) + "\n"},
        {"role": "tool", "tool_call_id": "z", "content": 7},
    ]
    live = pending_terminal_jobs([run_job(1)], messy)
    assert live == [run_job(1)]


def test_retention_order_keeps_the_last_twelve_handles_stable():
    previous = [run_job(i) for i in range(1, 11)]
    messages = []
    for i in (11, 12, 13, 14):
        messages.extend(launch(chr(96 + i), run_job(i)))
    live = pending_terminal_jobs(previous, messages)
    expected = [run_job(i) for i in range(3, 15)]
    assert live == expected
    assert len(live) == 12


def test_documentation_example_is_runnable():
    path = Path(__file__).resolve().parents[1] / "docs" / "demos" / "TERMINAL_HANDOFF.md"
    markdown = path.read_text(encoding="utf-8")
    block = re.search(r"```python\n(.*?)```", markdown, re.DOTALL).group(1)
    assert "pending_terminal_jobs" in block
    exec(compile(block, "TERMINAL_HANDOFF.md", "exec"), {})


@pytest.mark.parametrize("second_field", ["Status: running", "Job ID: malformed"])
def test_duplicate_terminal_header_fields_keep_the_pending_handle(second_field):
    job_id = run_job(2)
    call, response = poll("duplicate", job_id, output=f"Status: completed\n{second_field}\nJob ID: {job_id}\n\noutput")
    assert pending_terminal_jobs([job_id], [call, response]) == [job_id]


def test_explicit_null_arguments_are_not_legacy_omission():
    job_id = run_job(3)
    call, response = poll("null-arguments", job_id)
    call["tool_calls"][0]["function"]["arguments"] = None
    assert pending_terminal_jobs([job_id], [call, response]) == [job_id]


@pytest.mark.parametrize(
    "raw_call_id",
    [
        pytest.param(["launch"], id="nonempty-list-assistant-call-id"),
        pytest.param({"name": "run_terminal_command"}, id="dict-assistant-function-name"),
    ],
)
def test_non_string_assistant_call_metadata_does_not_break_folding(raw_call_id):
    messages = [
        {
            "role": "assistant",
            "tool_calls": [{
                "id": raw_call_id,
                "function": {
                    "name": "run_terminal_command",
                    "arguments": '{"command": "sleep 5", "blocking": false}',
                },
            }],
        },
    ]
    messages.extend(launch("good", run_job(3)))
    live = pending_terminal_jobs([run_job(1), run_job(2)], messages)
    assert live == [run_job(1), run_job(2), run_job(3)]


def test_dict_assistant_function_name_does_not_break_folding():
    messages = [{
        "role": "assistant",
        "tool_calls": [{
            "id": "warped",
            "function": {"name": {"run_terminal_command": True}},
        }],
    }]
    messages.extend(launch("good", run_job(3)))
    live = pending_terminal_jobs([run_job(1), run_job(2)], messages)
    assert live == [run_job(1), run_job(2), run_job(3)]


def test_non_string_tool_result_id_does_not_break_folding():
    messages = [
        {
            "role": "tool",
            "tool_call_id": {"poll": True},
            "content": "Status: completed\nExit Code: 0\nJob ID: " + run_job(1) + "\n",
        },
    ]
    messages.extend(launch("good", run_job(3)))
    live = pending_terminal_jobs([run_job(1), run_job(2)], messages)
    assert live == [run_job(1), run_job(2), run_job(3)]
