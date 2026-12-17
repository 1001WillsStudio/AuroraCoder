"""Retain live job references independently of the model's last checkpoint."""

import json
import re
from collections.abc import Set


_JOB_ID = re.compile(r"Job ID: ([a-f0-9]{32})")
_MAX_JOBS = 12
_FINISHED = {"completed", "ended without a recorded exit code"}
_TOOLS = {"run_terminal_command", "terminal_job_status"}
_INVALID_ARGUMENTS = object()
_FIELD = re.compile(r"^(?:Background PID|Exit Code|Output file): .+$")


def _read_header(output: str) -> list[str]:
    """Return the header block of a transcript result.

    Header fields are line-based, so both CRLF and Linux separators read
    the same. The block ends at the first blank separator line or at the
    first free-form output line; text beyond it is command output and is
    not searched for status or Job ID fields.
    """
    header = []
    for line in output.split("\n"):
        text = line.rstrip("\r")
        if not text:
            break
        if not (text.startswith(("Status:", "Job ID:")) or _FIELD.match(text)):
            break
        header.append(text)
    return header


def _terminal_result(output: str) -> tuple[str, str] | None:
    header = _read_header(output)
    statuses = [line for line in header if line.startswith("Status:")]
    markers = [line for line in header if line.startswith("Job ID:")]
    if len(statuses) != 1 or len(markers) != 1 or header[0] != statuses[0] or not statuses[0].startswith("Status: "):
        return None
    marker = _JOB_ID.fullmatch(markers[0])
    return (statuses[0].removeprefix("Status: "), marker[1]) if marker else None


def _recorded_argument(function: dict):
    """Return the function arguments recorded on an assistant call.

    The historical raw call format can omit arguments. A present field must
    contain an object.
    """
    if "arguments" not in function:
        return None
    arguments = function["arguments"]
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except ValueError:
            return _INVALID_ARGUMENTS
        if isinstance(parsed, dict):
            return parsed
    return _INVALID_ARGUMENTS


def _duplicate_call_ids(messages: list[dict]) -> set[str]:
    """Call IDs used by more than one actual assistant tool call.

    The whole raw snapshot is scanned first, so a later assistant call
    reusing an ID disqualifies the ID even when the first result already
    appeared earlier in the transcript. Any actual tool call counts,
    including otherwise untracked tools sharing the ID.
    """
    counts: dict[str, int] = {}
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict):
                continue
            call_id = call.get("id")
            if isinstance(call_id, str) and call_id:
                counts[call_id] = counts.get(call_id, 0) + 1
    return {call_id for call_id, total in counts.items() if total > 1}


def pending_terminal_jobs(
    previous: list[str], messages: list[dict], prior_tool_ids: Set[str] = frozenset(),
) -> list[str]:
    jobs = dict.fromkeys(previous)
    pending: dict[str, tuple[str, dict | None]] = {}
    ambiguous = _duplicate_call_ids(messages)
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "assistant":
            calls = message.get("tool_calls")
            if not isinstance(calls, list):
                continue
            for call in calls:
                if not isinstance(call, dict):
                    continue
                function = call.get("function")
                name = function.get("name") if isinstance(function, dict) else None
                call_id = call.get("id")
                if not isinstance(name, str) or name not in _TOOLS:
                    continue
                if (
                    not isinstance(call_id, str)
                    or not call_id
                    or call_id in prior_tool_ids
                ):
                    continue
                if call_id in ambiguous:
                    continue
                arguments = _recorded_argument(function)
                if arguments is _INVALID_ARGUMENTS:
                    continue
                pending[call_id] = name, arguments
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id or call_id in ambiguous:
                continue
            recorded = pending.pop(call_id, None)
            if not recorded:
                continue
            name, arguments = recorded
            output = message.get("content")
            if not isinstance(output, str):
                continue
            parsed = _terminal_result(output)
            if parsed is None:
                continue
            status, job_id = parsed
            if name == "terminal_job_status":
                if arguments is not None and arguments.get("job_id") != job_id:
                    continue
            if name == "run_terminal_command":
                if status == "running":
                    jobs[job_id] = None
            elif name == "terminal_job_status":
                if status in _FINISHED:
                    jobs.pop(job_id, None)
    return list(jobs)[-_MAX_JOBS:]
