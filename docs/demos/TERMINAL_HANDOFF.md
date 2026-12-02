# Terminal job handoff for AuroraCoder gateway developers

The gateway saves live terminal handles across automatic Goal handoffs.
`pending_terminal_jobs(previous, messages, prior_tool_ids)` uses the saved
handles and current transcript to build the next list. It ignores tool calls
that predate this run, keeps inherited handles in order, and retains up to
the twelve most recent distinct handles.

## What the fold does

- A `run_terminal_command` result adds a handle only when its header starts
  with `Status: running` and carries exactly one `Job ID:` field with a
  lowercase 32-hex value. The header may include `Background PID:`, `Exit
  Code:` and `Output file:` lines, and ends at the first blank separator or
  free-form output line. The gateway reads both CRLF and Linux transcripts.
- A `terminal_job_status` result clears an inherited handle only when its
  header reports `Status: completed` or `Status: ended without a recorded
  exit code`. A `running` or `Status: unknown` poll keeps the handle
  available for later recovery.
- Each result applies once, to its matching unambiguous assistant call. When
  `function.arguments` is recorded, it must parse as a JSON object whose
  `job_id` equals the result's Job ID. Historical calls can omit the arguments
  field. A malformed field or a conflicting ID preserves the current list.
- Results for a tool call ID shared by multiple assistant calls are ignored.

## Read an earlier terminal result

When the same Goal moves to a new chat, `list_task_results` lists references to its most recent saved terminal results. Pass a reference to `read_original_tool_result` to read the stored output in chunks. Using the result avoids rerunning the command. To check a job that was still running, use its original Job ID with `terminal_job_status`.

The gateway retains up to 24 references for a Goal. Each reference binds the original chat, tool call and result content. The current Goal run can read the original stored text while the source chat remains available and the content matches. [Desktop example](original-terminal-result.mp4)

## Runnable example

Save the example below as `terminal_handoff_example.py` and run it with
`python terminal_handoff_example.py`. It replays the published handoff
scenario against the real module and prints the handles that survive.

```python
from gateway.task_terminal_jobs import pending_terminal_jobs


def run_job(i):
    return f"{i:032x}"


INHERITED = [run_job(1), run_job(2)]
MESSAGES = [
    {
        "role": "assistant",
        "tool_calls": [
            {
                "id": "launch",
                "function": {
                    "name": "run_terminal_command",
                    "arguments": '{"command": "python -m http.server 8900", "blocking": false}',
                },
            }
        ],
    },
    {
        "role": "tool",
        "tool_call_id": "launch",
        "content": "Status: running\r\nBackground PID: 7\r\nJob ID: "
        + run_job(3)
        + "\r\n\r\n[1] 1234",
    },
    {
        "role": "assistant",
        "tool_calls": [
            {
                "id": "poll",
                "function": {
                    "name": "terminal_job_status",
                    "arguments": '{"job_id": "' + run_job(1) + '"}',
                },
            }
        ],
    },
    {
        "role": "tool",
        "tool_call_id": "poll",
        "content": "Status: completed\nExit Code: 0\nOutput file: /tmp/job1.log\nJob ID: "
        + run_job(1)
        + "\n",
    },
    {
        "role": "assistant",
        "tool_calls": [
            {
                "id": "stale",
                "function": {
                    "name": "terminal_job_status",
                    "arguments": '{"job_id": "' + run_job(2) + '"}',
                },
            }
        ],
    },
    {
        "role": "tool",
        "tool_call_id": "stale",
        "content": "Status: completed\nExit Code: 0\nJob ID: " + run_job(2) + "\n",
    },
]

live = pending_terminal_jobs(INHERITED, MESSAGES, frozenset({"stale"}))
assert live == [run_job(2), run_job(3)], live
print("live handles:", " ".join(live))
```

Expected output: `live handles: 00000000000000000000000000000002 00000000000000000000000000000003`

The inherited handles `...01` and `...02` come first; the completed `...01`
poll clears its handle, the stale replayed poll is ignored because its call
ID pre-dates the current run, and the fresh launch `...03` is appended last.
