"""
Tool execution engine.

Handles tool call partitioning, parallel/sequential execution, and
same-turn edit guards.  Separated from main_flow.py to keep the agent
loop focused.
"""

import contextvars
from functools import partial
import json
import os
from typing import Callable, Dict, List, Optional, Tuple
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from .tool_evidence import READ_RESULT, read_result, tool_message
from .tool_definitions import execute_tool_call, PARALLEL_SAFE_TOOLS
from .code_tools.panel_manager import triggered_by
from .task_checklist import TASK_TOOL_NAMES
from .config import MAX_TOOL_CONCURRENCY


def _get_max_tool_concurrency() -> int:
    """Resolve tool concurrency: env var (set by _sync_tool_env_vars) → config constant."""
    try:
        val = int(os.environ.get("MAX_TOOL_CONCURRENCY", ""))
        if val > 0:
            return val
    except (ValueError, TypeError):
        pass
    return MAX_TOOL_CONCURRENCY


# Lazily-created executor for parallel read-only tool execution.
# Use _get_executor() — it re-evaluates MAX_TOOL_CONCURRENCY from the
# environment, so settings changes via _sync_tool_env_vars take effect
# immediately without a process restart.
_executor: ThreadPoolExecutor | None = None


def _get_executor() -> ThreadPoolExecutor:
    """Return (and cache) a ThreadPoolExecutor sized to the current
    MAX_TOOL_CONCURRENCY env var.

    When the env var changes (after a provider_manager.reload()), discard
    the old executor by calling reload_concurrency() or simply re-use — the
    env var is checked on first creation.  New executors are cheap (no
    threads spawned until tasks are submitted), so we create a fresh one
    whenever the desired concurrency differs from the current executor's
    max_workers.
    """
    global _executor
    desired = _get_max_tool_concurrency()
    if _executor is None or getattr(_executor, "_max_workers", -1) != desired:
        _executor = ThreadPoolExecutor(max_workers=desired)
    return _executor


def reload_concurrency() -> None:
    """Force recreation of the shared executor on next _get_executor() call.
    Called by provider_manager.reload() after syncing env vars."""
    global _executor
    _executor = None


def partition_tool_calls(tool_calls: List[Dict]) -> List[Tuple[bool, List[Dict]]]:
    """
    Group consecutive tool calls by concurrency safety.

    Returns a list of (is_safe, [tool_call, ...]) batches.
    Consecutive safe tools are grouped together for parallel execution;
    unsafe tools are kept in their own sequential batches.
    """
    if not tool_calls:
        return []

    batches: List[Tuple[bool, List[Dict]]] = []
    current_safe: Optional[bool] = None
    current_batch: List[Dict] = []

    for tc in tool_calls:
        is_safe = tc["function"]["name"] in PARALLEL_SAFE_TOOLS
        if current_safe is not None and is_safe != current_safe:
            batches.append((current_safe, current_batch))
            current_batch = []
        current_safe = is_safe
        current_batch.append(tc)

    if current_batch and current_safe is not None:
        batches.append((current_safe, current_batch))

    return batches


def _execute_single_tool(tool_call: Dict, conversation_id: str | None = None,
                         task_tool_handler=None) -> Tuple[Dict, str, str]:
    """Execute one tool call and return (tool_call, tool_name, result).

    Every tool execution yields the applied argument dict plus the result
    string. The tool call is rebuilt from those arguments so conversation
    history always reflects the parameters that actually ran (notably
    edit_file's resolved line numbers).

    Any exception during tool execution is caught and returned as an error
    result string, so a single misbehaving tool call cannot crash the entire
    agent workflow.
    """
    tool_name = tool_call["function"]["name"]
    try:
        arguments = json.loads(tool_call["function"]["arguments"])
    except (json.JSONDecodeError, TypeError) as e:
        return (tool_call, tool_name,
                f"Error: failed to parse tool call arguments: {str(e)}")
    try:
        if tool_name in TASK_TOOL_NAMES:
            result = (task_tool_handler(tool_name, arguments) if task_tool_handler
                      else "Task tools are unavailable for this turn.")
            return tool_call, tool_name, result
        arguments, result = execute_tool_call(
            tool_name, arguments, tool_call_id=tool_call.get("id"),
            conversation_id=conversation_id)
        tool_call["function"]["arguments"] = json.dumps(
            arguments, ensure_ascii=False)
        return (tool_call, tool_name, result)
    except Exception as e:
        return (tool_call, tool_name,
                f"Error executing tool '{tool_name}': {str(e)}")


def _check_same_file_edit_guard(
    tool_call: Dict,
    files_edited_this_turn: set,
) -> Optional[str]:
    """
    If this tool call is an edit_file targeting a file already edited in this
    turn, return an error message.  Otherwise return None and register the file.

    The agent cannot see the updated code interpreter between tool calls in
    the same turn, so a second edit to the same file would use stale line
    numbers.  Force it to wait for the next turn.
    """
    tool_name = tool_call["function"]["name"]
    if tool_name != "edit_file":
        return None
    try:
        args = json.loads(tool_call["function"]["arguments"])
    except (json.JSONDecodeError, TypeError):
        # Malformed arguments — let _execute_single_tool surface the
        # parse error rather than crashing the agent loop (this guard
        # runs before the tool-execution try boundary).
        return None
    target = args.get("file") if isinstance(args, dict) else None
    if not isinstance(target, str) or not target:
        return None
    if target in files_edited_this_turn:
        return (f"Error: '{target}' was already edited earlier in this turn. "
                f"You cannot edit the same file twice in one turn because the "
                f"code interpreter has not refreshed yet — your line numbers "
                f"are stale. Wait for the next turn and use the updated code "
                f"interpreter display for correct line numbers.")
    files_edited_this_turn.add(target)
    return None


def execute_tool_calls(
    current_tool_calls: List[Dict],
    messages: List[Dict],
    conversation_id: str | None = None,
    allowed_tools: set[str] | None = None,
    *,
    stop_requested: Callable[[], bool] | None = None,
    task_tool_handler=None,
) -> Dict[str, int]:
    """
    Execute tool calls, running concurrent-safe tools in parallel.
    Appends tool response messages to `messages` in place.

    Returns:
        Dict mapping Panel name → message index of the tool response
        that triggered it (last one wins if multiple).
    """
    triggered: Dict[str, int] = {}
    files_edited_this_turn: set = set()

    def allowed(name: str) -> bool:
        return allowed_tools is None or name in allowed_tools

    def stopped() -> bool:
        return stop_requested is not None and stop_requested()

    def run_tool(call: Dict) -> Tuple[Dict, str, str] | None:
        if stopped():
            return None
        name = call["function"]["name"]
        if not allowed(name):
            return call, name, f"Error: tool '{name}' is not available in this session."
        if name == READ_RESULT:
            try:
                arguments = json.loads(call["function"]["arguments"])
                if not isinstance(arguments, dict):
                    raise ValueError("expected an argument object")
                return call, name, read_result(messages, arguments)
            except (TypeError, ValueError):
                return call, name, "Error: invalid tool result read arguments."
        if name in TASK_TOOL_NAMES:
            return _execute_single_tool(call, conversation_id, task_tool_handler)
        return _execute_single_tool(call, conversation_id)

    def _mark(tool_name: str):
        if not allowed(tool_name):
            return
        for panel_name in triggered_by(tool_name):
            triggered[panel_name] = len(messages) - 1  # index just appended

    for is_safe, batch in partition_tool_calls(current_tool_calls):
        if stopped():
            break
        if is_safe and len(batch) > 1:
            # Providers may reuse an ID. Track each call by position and keep
            # late workers from rewriting a transcript after cancellation.
            executor = _get_executor()
            futures = {}
            for position, tc in enumerate(batch):
                call = {**tc, "function": tc["function"].copy()}
                future = executor.submit(partial(contextvars.copy_context().run, run_tool), call)
                futures[future] = position
            pending = set(futures)
            results = {}
            while pending:
                done, pending = wait(
                    pending, timeout=0.05 if stop_requested is not None else None,
                    return_when=FIRST_COMPLETED,
                )
                if stopped():
                    for future in pending:
                        if not future.cancel() and future.done():
                            done.add(future)
                    pending.clear()
                for future in done:
                    outcome = future.result()
                    if outcome is not None:
                        results[futures[future]] = outcome
            for position, tc in enumerate(batch):
                outcome = results.get(position)
                if outcome is None:
                    continue
                tc_out, tool_name, result = outcome
                tc["function"]["arguments"] = tc_out["function"]["arguments"]
                messages.append(tool_message(tc_out["id"], result))
                _mark(tool_name)
        else:
            for tc in batch:
                if stopped():
                    break
                guard_err = None
                if allowed(tc["function"]["name"]):
                    guard_err = _check_same_file_edit_guard(tc, files_edited_this_turn)
                if guard_err:
                    tool_name = tc["function"]["name"]
                    messages.append(tool_message(tc["id"], guard_err))
                    _mark(tool_name)
                    continue
                outcome = run_tool(tc)
                if outcome is None:
                    break
                tc_out, tool_name, result = outcome
                messages.append(tool_message(tc_out["id"], result))
                _mark(tool_name)

    return triggered
