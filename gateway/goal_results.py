"""Index verification results produced by the exact running Goal segment."""

from hashlib import sha256
import json
from typing import TYPE_CHECKING, get_args

from gateway.history_sources import HistoryChanged, HistoryUnavailable
from src.tool_evidence import TERMINAL_EVIDENCE
from src.goal_result import GoalResultAnchor, GoalResultList, GoalResultRead, GoalResultTool, MAX_GOAL_RESULTS

if TYPE_CHECKING:
    from gateway.conversation_store import ConversationStore
    from gateway.task_checklist import TaskChecklist

_VERIFICATION_TOOLS = frozenset(get_args(GoalResultTool))


def _results(messages: list[dict], prior_tool_ids: set[str]) -> dict[str, tuple[str, str]]:
    calls = {}
    outputs = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "assistant" and isinstance(message.get("tool_calls"), list):
            for call in message["tool_calls"]:
                if not isinstance(call, dict):
                    continue
                call_id, function = call.get("id"), call.get("function")
                if not isinstance(call_id, str) or not 1 <= len(call_id) <= 160 or call_id in prior_tool_ids:
                    continue
                name = function.get("name") if isinstance(function, dict) else None
                eligible = isinstance(name, str) and name in _VERIFICATION_TOOLS and call_id not in calls
                calls[call_id] = name if eligible else None
        elif message.get("role") == "tool":
            call_id = message.get("tool_call_id")
            if isinstance(call_id, str) and calls.get(call_id):
                content = message.get("content")
                # A completed command can have a short preview and a separate
                # saved stdout. Bind the Goal anchor to the original output.
                evidence = message.get(TERMINAL_EVIDENCE)
                if (calls[call_id] == "run_terminal_command" and isinstance(evidence, str) and evidence
                        and isinstance(content, str)):
                    prefix, marker, _ = content.partition("STDOUT:\n")
                    content = prefix + marker + evidence if marker else evidence
                outputs[call_id] = content if isinstance(content, str) and call_id not in outputs else None
    return {call_id: (calls[call_id], content) for call_id, content in outputs.items()
            if calls.get(call_id) and content}


def _reference(chat: str, call_id: str, name: str, value: str) -> GoalResultAnchor:
    digest = sha256(json.dumps([chat, call_id, name, value], ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
    return GoalResultAnchor(conversation_id=chat, tool_call_id=call_id, tool=name, anchor="result1:" + digest[:32])


def save_result_references(task: "TaskChecklist", messages: list[dict], prior_tool_ids: set[str]) -> list[GoalResultAnchor]:
    found = _results(messages, prior_tool_ids)
    if not found:
        return task.result_references
    chat = task.conversation_id
    previous = [ref for ref in task.result_references if ref.conversation_id != chat or ref.tool_call_id not in found]
    current = [_reference(chat, call_id, name, value) for call_id, (name, value) in list(found.items())[-MAX_GOAL_RESULTS:]]
    return [*previous, *current][-MAX_GOAL_RESULTS:]


def list_goal_results(store: "ConversationStore", task: "TaskChecklist", request: GoalResultList) -> dict:
    earlier_chats = set(task.conversation_ids[:-1])
    saved_chats = set()
    results = []
    for ref in reversed(task.result_references):
        cid = ref.conversation_id
        if cid not in earlier_chats or (request.tool is not None and request.tool != ref.tool):
            continue
        if cid not in saved_chats:
            meta = store.get_metadata(cid, workspace=task.workspace)
            if not meta or meta.get("type") != "user_chat" or meta.get("parent_id"):
                earlier_chats.discard(cid)
                continue
            saved_chats.add(cid)
        results.append(ref.model_dump())
        if len(results) == request.limit:
            break
    return {"results": results}


def read_goal_result(store: "ConversationStore", task: "TaskChecklist", target: GoalResultRead) -> dict:
    cid = target.conversation_id
    if cid not in task.conversation_ids[:-1]:
        raise HistoryUnavailable("The result is unavailable in this Goal.")
    meta = store.get_metadata(cid, workspace=task.workspace)
    if not meta or meta.get("type") != "user_chat" or meta.get("parent_id"):
        raise HistoryUnavailable("The earlier Goal conversation is unavailable.")
    requested = GoalResultAnchor(**target.model_dump(exclude={"offset", "max_chars"}))
    if requested not in task.result_references:
        raise HistoryChanged("Use a saved result reference from list_task_results.")
    pair = _results(store.get_messages(cid), set()).get(target.tool_call_id)
    if pair is None or _reference(cid, target.tool_call_id, *pair) != requested:
        raise HistoryChanged("The original result changed. List the saved results again.")
    value = pair[1]
    end = target.offset + target.max_chars
    if target.offset > len(value):
        raise HistoryChanged("The requested offset is beyond the original result.")
    return {**requested.model_dump(), "text": value[target.offset:end], "offset": target.offset, "total_chars": len(value),
            "next_offset": end if end < len(value) else None}
