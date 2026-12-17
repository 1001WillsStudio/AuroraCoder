"""
REST + SSE route handlers for the Conversation Gateway.

All endpoint definitions live here and are registered on the FastAPI *app*
created in ``gateway.api``.  Because ``api.py`` imports this module at the
bottom (after ``app`` is created), the ``from gateway.api import app``
circular import works safely at import time.
"""

import asyncio
import hashlib
import io
import json
import logging
import secrets
import subprocess
import os
import shutil
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from typing import Annotated, Optional, Dict, Any, List, Literal

import httpx
from fastapi import HTTPException, Request, UploadFile, File, Form, Header, Query
from fastapi.responses import StreamingResponse, FileResponse

from pydantic import BaseModel, ConfigDict, Field

from src import opencode_go
from src.config import WORKSPACE_DIR
from src.code_sandbox import shell, WORKSPACE
from src.history_reference import HistoryBatch, HistoryList, HistoryPage, HistoryReference, HistorySearch
from src.message_provenance import TURN_INPUT_RECEIPT

try:
    from toolstore.config_manager import ConfigManager
except ImportError:
    ConfigManager = None

from gateway.conversation_store import (
    CONTINUATION_PENDING, ConversationWorkspaceMismatch, ForkConflict, store, frontend_messages_for_status,
    messages_for_retry, require_conversation_id,
)
from gateway.goal_activity import page_goal_activity
from gateway.goal_directory import page_goals
from gateway.goal_results import list_goal_results, read_goal_result
from gateway.history_sources import (
    HistoryChanged, HistoryUnavailable, list_history, read_history, read_history_batch, read_history_page,
    search_history, visible_chat,
)
from gateway.task_checklist import TaskChecklist, TaskConflict, labelled_acceptance
from src.task_checklist import TaskCheckpointUpdate, TaskEdit, TaskReopen, TaskRequestSlice, TaskResume, TaskStart
from src.goal_result import GoalResultList, GoalResultRead
from gateway.settings_store import (
    get_all_settings,
    update_settings as _store_update_settings,
    configure_github_auth,
)
from gateway.provider_registry import (
    get_available_providers,
    get_default_model_entry,
    get_max_iterations,
    sync_tool_env_vars,
)
from gateway.workspace import (
    clear_conversation_snapshots,
    get_file_diffs_for_conversation,
    get_cached_file_tree,
    list_dir_level,
    generate_workspace_tree_text,
    invalidate_tree_cache,
    count_workspace_files,
    search_workspace_files,
)
from gateway.attached_files import (
    MAX_ATTACHED_FILES, AttachedFilesError, apply_attached_files, apply_request_attachments,
    extract_attached_files, normalize_attached_paths,
)
from gateway.paths import WorkspacePathError, resolve_under_workspace
from src.backend_access import backend_auth_headers
from src.workspace_paths import workspace_mutation_target
from gateway.streaming import (
    ActiveStream,
    active_streams,
    _streams_lock,
    _turn_admission_lock,
    _cancel_active_stream,
    _fix_orphan_tool_calls,
    _proxy_backend_stream,
    _subscriber_sse,
    _format_sse,
    desktop_messages,
    _snapshotted_tool_calls,
    pause_task,
    start_task_segment,
    task_workspace,
)
from memory.settings import memory_enabled, heavy_ops_enabled
from memory.store import get_repository as get_memory_repository
from memory.schema import MemoryItem, MEMORY_PLANES, MEMORY_TYPES
from memory.stance import build_stance_block
from memory.retrieval import rank_candidates
from memory.gap_store import get_gap_ledger, GAP_PRIORITIES, GAP_STRATEGIES
from memory.ops.dispatcher import dispatch_gap_investigation, dispatch_memory_maintenance
from memory.ops.conversation_search import search_conversations

# Import app after stream deps are resolved — app already exists in api.py's
# namespace by the time api.py does ``from gateway import routes``.
from gateway.api import app

logger = logging.getLogger(__name__)

BACKEND_URL = os.environ.get("BACKEND_URL", "http://localhost:8080")


# ============================================================================
# Pydantic Models
# ============================================================================

class ConversationSave(BaseModel):
    """Payload for directly saving a conversation (PUT)."""
    messages: List[Dict[str, Any]] = Field(..., description="Full message list")
    status: str = Field("completed")
    provider_id: Optional[str] = None
    parent_id: Optional[str] = None
    session_id: Optional[str] = None
    type: str = Field("user_chat")


class ForkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    receipt: uuid.UUID = Field(default_factory=uuid.uuid4)
    before_user_message: int | None = Field(default=None, ge=0, strict=True)
    expected_message: str | None = Field(default=None, max_length=512_000)


class _SettingsUpdate(BaseModel):
    """Partial update for settings."""
    api_keys: Optional[dict] = None
    provider_overrides: Optional[dict] = None
    custom_providers: Optional[list] = None
    provider_models: Optional[dict] = None
    other: Optional[dict] = None


class DeleteRequest(BaseModel):
    """Request body for deleting a file or folder."""
    path: str = Field(..., description="Relative path within the workspace")


class RememberRequest(BaseModel):
    """Payload for the ``remember`` tool — one typed memory write."""
    content: str = Field(..., description="The memory itself, in the agent's own words")
    description: str = Field(..., description="One-liner used for relevance ranking")
    plane: str = Field("world", description="'stance' (always injected) or 'world' (retrieved)")
    type: str = Field("project", description="See MEMORY_TYPES")
    scope: str = Field("project", description="'user' (global) or 'project'")
    confidence: str = Field("medium", description="'high' | 'medium' | 'low'")
    provenance: str = Field("agent-stated", description="How this was learned")
    volatile: bool = Field(False, description="True if this fact can go stale")
    ttl_days: Optional[int] = Field(None, description="Re-verify after this many days if volatile")
    supersedes: Optional[str] = Field(None, description="ID of an existing memory this replaces/updates")
    memory_id: Optional[str] = Field(None, description="Reuse this id to update an existing memory in place")


class LogGapRequest(BaseModel):
    """Payload for the ``log_gap`` tool — flag a knowledge gap for later resolution."""
    question: str = Field(..., description="The specific thing the agent didn't know")
    scope: str = Field("project", description="'user' (global) or 'project'")
    priority: str = Field("medium", description="'low' | 'medium' | 'high'")
    strategy: str = Field("ask", description="'self' (cheap to self-investigate later) or 'ask' (needs the user)")


def _get_workspace() -> Optional[Path]:
    """Return the workspace directory (``/workspace`` in Docker, None otherwise)."""
    if WORKSPACE_DIR:
        p = Path(WORKSPACE_DIR)
        p.mkdir(parents=True, exist_ok=True)
        return p
    return None


def _require_workspace_path(work_dir: Path, path: str, *, for_mutation: bool = False) -> Path:
    """Resolve a user-supplied path inside *work_dir*, or raise HTTPException.

    Maps containment failure to 403 and unresolvable input to 400. Callers
    must not wrap this in ``except Exception`` — that would swallow the 403
    the same way the old copied ``startswith`` blocks did.
    """
    try:
        resolve = workspace_mutation_target if for_mutation else resolve_under_workspace
        return resolve(work_dir, path)
    except WorkspacePathError as exc:
        if exc.outside:
            raise HTTPException(
                status_code=403,
                detail="Access denied: path outside working directory",
            ) from exc
        raise HTTPException(status_code=400, detail="Invalid path") from exc


# ============================================================================
# Endpoints — Streaming
# ============================================================================

_REATTACHABLE_TURN_STATUSES = {"running", "completed", "continued", "max_iterations_reached"}


async def _wait_for_client_disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


@app.post("/api/chat")
async def proxy_chat(
    request: Request, turn_id: Annotated[uuid.UUID | None, Header(alias="X-Aurora-Turn-ID")] = None,
):
    """Proxy a chat request to the backend.

    Accepts the same body as the backend's ``POST /api/chat``.
    The backend connection is maintained by this server — the frontend
    can disconnect and reconnect without losing the stream.
    """
    t0 = time.perf_counter()
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid chat request JSON.") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="A chat request must be a JSON object.")
    body.pop("task_state", None)
    body.pop("task_token", None)
    body.pop("message_source", None)
    body.pop("message_receipt", None)
    body.pop("accept_turn_inputs", None)
    t1 = time.perf_counter()
    body_size = len(json.dumps(body)) if body else 0
    requested_id = body.get("conversation_id")
    conversation_id = str(uuid.uuid4()) if requested_id in (None, "") else require_conversation_id(requested_id)
    cid_tag = conversation_id[:8] if requested_id else "new"
    logger.info(f"[proxy] [{cid_tag}...] json_parse={t1-t0:.3f}s body_size={body_size}")

    # ── Inject max_iterations from settings if not already set ───
    if "max_iterations" not in body:
        body["max_iterations"] = get_max_iterations()
    body["conversation_id"] = conversation_id

    receipt = str(turn_id) if turn_id else None
    wait_for_current_turn = body.pop("wait_for_current_turn", False) is True
    disconnect = None
    try:
        while True:
            async with _turn_admission_lock(conversation_id):
                if disconnect and disconnect.done():
                    disconnect.result()
                    raise HTTPException(status_code=499, detail="Client disconnected before the follow-up was accepted.")
                owner = active_streams.get(conversation_id)
                same_receipt = (owner and receipt and owner.turn_id == receipt
                                and (body.get("retry_receipt") is not True
                                     or owner.status in _REATTACHABLE_TURN_STATUSES))
                if not wait_for_current_turn or not owner or not owner.task or owner.task.done() or same_receipt:
                    return await _start_chat_turn(request, body, t0, t1, turn_id=receipt,
                                                  after_current_turn=wait_for_current_turn)
            # Leave the admission lock free for Stop and receipt reattachment.
            if disconnect is None:
                disconnect = asyncio.create_task(_wait_for_client_disconnect(request))
            await asyncio.wait({owner.task, disconnect}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        if disconnect:
            disconnect.cancel()
            await asyncio.gather(disconnect, return_exceptions=True)


def _reject_waiting_successor(metadata: dict) -> None:
    successor = metadata.get("continued_to") if metadata.get("status") == "continued" else None
    if successor and (store.get_metadata(successor) or {}).get("status") == CONTINUATION_PENDING:
        raise HTTPException(status_code=409, detail={"code": "continuation_pending", "conversation_id": successor})


def _require_write_workspace(conversation_id: str, workspace: str) -> None:
    """Include child chats and older records whose scope lives on a Goal or pending launch."""
    seen = set()
    cid = conversation_id
    while cid and cid not in seen:
        seen.add(cid)
        task = store.tasks.get(cid)
        meta = store.get_metadata(cid)
        if ((task and task.workspace != workspace)
                or (meta and store.get_metadata(cid, workspace=workspace) is None)):
            raise ConversationWorkspaceMismatch("Reopen this conversation in its original workspace.")
        if not meta:
            return
        cid = meta.get("parent_id")


async def _start_chat_turn(request: Request, body: dict, t0: float, t1: float, *, turn_id: str | None,
                           after_current_turn: bool = False):
    conversation_id = body["conversation_id"]
    _require_write_workspace(conversation_id, task_workspace())
    body.pop("require_goal_start", None)
    cid_tag = conversation_id[:8]
    metadata = store.get_metadata(conversation_id) or {}
    if metadata.get("status") == CONTINUATION_PENDING:
        raise HTTPException(status_code=409, detail="The saved continuation is waiting to start.")
    if conversation_id not in active_streams:
        store.recover_turn_write(conversation_id)
    receipt_retry = body.pop("retry_receipt", False) is True
    if receipt_retry and (not body.get("retry") or not turn_id):
        raise HTTPException(status_code=400, detail="Retrying a turn requires its original receipt.")
    turn_state = store.turn_state(conversation_id, turn_id) if turn_id else "unaccepted"
    if turn_state == "superseded":
        raise HTTPException(status_code=409, detail="A newer turn already followed this request.")
    if turn_state == "current":
        stream = active_streams.get(conversation_id)
        status = stream.status if stream else store.get_conversation(conversation_id).get("status")
        if not receipt_retry or status in _REATTACHABLE_TURN_STATUSES:
            return _resume_conversation_stream(conversation_id, request, turn_id=turn_id)
    else:
        _reject_waiting_successor(metadata)
        if receipt_retry:
            body["retry"] = False
        # A replay or retry of an accepted turn already has its original
        # attachments in the transcript, even if those files moved since.
        try:
            apply_request_attachments(body, _get_workspace() or WORKSPACE)
        except AttachedFilesError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ── Generate workspace tree for the agent's system message ──
    # Only on the *first* turn — continuations already carry the tree
    # inside the cached system message.
    if not body.get("messages"):
        try:
            body["workspace_tree"] = generate_workspace_tree_text(WORKSPACE)
        except Exception:
            body["workspace_tree"] = ""
    else:
        body["workspace_tree"] = ""

    # ── Extract conversation-server metadata (not forwarded to backend) ─
    # Must be extracted (and the conversation created) BEFORE we try to
    # save messages below — a forked conversation has a brand-new ID that
    # does not exist in the index yet.
    conv_type = body.pop("conv_type", "user_chat")
    parent_id = body.pop("parent_id", None)
    if parent_id is not None:
        _require_write_workspace(require_conversation_id(parent_id), task_workspace())
    tool_call_id = body.pop("tool_call_id", None)

    # Subagent inherits parent's provider by default
    if not body.get("provider") and parent_id:
        parent_stream = active_streams.get(parent_id)
        if parent_stream and parent_stream.provider:
            body["provider"] = parent_stream.provider

    # Ensure the conversation record exists (idempotent) before any
    # save_messages call, so forks don't raise KeyError.
    store.create_conversation(
        conversation_id=conversation_id,
        provider_id=body.get("provider"),
        conv_type=conv_type,
        parent_id=parent_id,
        workspace=task_workspace(),
    )

    t2 = time.perf_counter()
    if not after_current_turn:
        await _cancel_active_stream(conversation_id)
        _reject_waiting_successor(store.get_metadata(conversation_id) or {})
    t3 = time.perf_counter()
    logger.info(f"[proxy] [{cid_tag}...] cancel_stream={t3-t2:.3f}s")

    # Retry: keep the current transcript (orphan tool calls are filled in
    # below) and do not append another user message.
    prefer_saved_history = body.pop("prefer_saved_history", False) is True
    retry = body.pop("retry", False)
    if retry:
        prior = store.get_messages(conversation_id) or body.get("messages")
        body["messages"] = messages_for_retry(
            prior, body.get("message") or "",
            frontend_messages=store.get_frontend_messages(conversation_id),
        )
        body["message"] = None
    elif metadata.get("forked_from_id"):
        body["messages"] = store.get_messages(conversation_id)
    elif prefer_saved_history:
        # A desktop snapshot can be stale after streaming, reconnection or
        # another tab's turn.
        saved = store.get_messages(conversation_id)
        if saved:
            body["messages"] = saved

    # ── Fix orphan tool calls before forwarding to the backend ────────────
    # If the previous stream was cancelled mid-tool-execution, the
    # conversation history may contain assistant ``tool_calls`` with no
    # matching ``tool`` responses.  The backend's LLM would choke on
    # these, so we inject synthetic "stopped by user" results now.
    if body.get("messages"):
        body["messages"] = _fix_orphan_tool_calls(body["messages"])

    stream = ActiveStream(
        conversation_id=conversation_id,
        conv_type=conv_type,
        parent_id=parent_id,
        tool_call_id=tool_call_id,
        provider=body.get("provider"),
        turn_id=turn_id,
    )
    user_message = body.get("message")
    if retry:
        user_message = next(
            (item.get("content") for item in reversed(body.get("messages") or []) if item.get("role") == "user"),
            None,
        )
    if (conv_type == "user_chat" and not parent_id and not body.get("tools")
            and isinstance(user_message, str) and user_message.strip()):
        stream.task_token = secrets.token_urlsafe(32)
        stream.task_request = user_message
        stream.task_request_is_retry = bool(retry)
        stream.task_options = TaskResume(
            provider=body.get("provider"), provider_id=body.get("provider_id"), model=body.get("model"),
        )
        task = _task_for_conversation(conversation_id)
        body["task_token"] = stream.task_token
        body["accept_turn_inputs"] = True
        if task is None or (task.status == "completed" and task.conversation_id == conversation_id and not retry):
            try:
                if labelled_acceptance(user_message):
                    body["require_goal_start"] = True
            except TaskConflict:
                # Let the model explain an incomplete or ambiguous list.
                pass
        if task:
            if (retry and task.conversation_id == conversation_id and task.status == "paused"
                    and task.reason in {"error", "interrupted"} and task.workspace == task_workspace()):
                if not stream.task_options.model_dump(exclude_none=True):
                    stream.task_options = task.options
                    body.update(task.options.model_dump(exclude_none=True))
                stream.provider = stream.task_options.selected_provider
                task = store.tasks.save(task, status="active", reason="", options=stream.task_options)
                stream.goal_id = task.id
                stream.initial_task_progress = task.progress
            state = task.prompt_state()
            if task.conversation_id != conversation_id or (retry and task.status == "paused"):
                state["status"] = "historical"
            elif task.status == "completed":
                state["can_start_new_task"] = not retry
            body["task_state"] = state
    t4 = time.perf_counter()

    # Seed frontend_messages so loading the conversation before the first
    # backend event still shows something.  For existing conversations
    # (re-send / interrupt), APPEND instead of replacing — otherwise the
    # entire history is lost if the backend never produces events.
    message = body.get("message")
    accepted = [dict(msg) for msg in body.get("messages") or []]
    queued = store.pending_turn_inputs(conversation_id) if stream.task_token else []
    if queued:
        accepted.extend(queued)
        body["messages"] = accepted.copy()
    if message:
        accepted.append({"role": "user", "content": message})
    if accepted:
        store.save_messages(conversation_id, accepted, pending_turn_id=turn_id if message else None)
    if queued:
        store.acknowledge_turn_inputs(conversation_id, queued)
        for queued_message in queued:
            store.seed_frontend_user_message(conversation_id, queued_message["content"])
    if message:
        store.seed_frontend_user_message(conversation_id, message)
    store.update_status(conversation_id, "running", accepted_turn_id=turn_id)
    t5 = time.perf_counter()
    logger.info(f"[proxy] [{cid_tag}...] store_ops={t5-t4:.3f}s")

    async with _streams_lock:
        active_streams[conversation_id] = stream

    # Notify the parent stream immediately so the subagent shows in the sidebar
    if parent_id:
        parent_stream = active_streams.get(parent_id)
        if parent_stream and not parent_stream.finished:
            evt = ("subagent_event", {
                "child_id": conversation_id,
                "tool_call_id": tool_call_id,
                "event_type": "started",
                "status": "running",
            })
            for q in list(parent_stream.subscribers):
                try:
                    q.put_nowait(evt)
                except asyncio.QueueFull:
                    pass

    stream.task = asyncio.create_task(_proxy_backend_stream(stream, body))

    t_total = time.perf_counter() - t0
    logger.info(f"[proxy] [{cid_tag}...] total_pre_backend={t_total:.3f}s json={t1-t0:.3f}s cancel={t3-t2:.3f}s store={t5-t4:.3f}s")
    return _subscribe_to_stream(stream, request)


def _subscribe_to_stream(stream: ActiveStream, request: Request, *, replay_latest: bool = False) -> StreamingResponse:
    queue: asyncio.Queue = asyncio.Queue(maxsize=256)
    stream.subscribers.append(queue)
    return StreamingResponse(
        _subscriber_sse(stream, queue, request, replay_latest=replay_latest),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Conversation-ID": stream.conversation_id,
        },
    )


@app.get("/api/conversations/{conversation_id}/stream")
async def resume_stream(conversation_id: str, request: Request, turn_id: uuid.UUID | None = None):
    """Attach to an in-progress stream (mid-stream resume)."""
    if turn_id is None:
        if (store.get_metadata(conversation_id) or {}).get("status") == CONTINUATION_PENDING:
            if store.get_metadata(conversation_id, workspace=task_workspace()) is None:
                raise ConversationWorkspaceMismatch("Reopen the saved continuation in its original workspace.")

            async def follow_pending():
                while (store.get_metadata(conversation_id) or {}).get("status") == CONTINUATION_PENDING:
                    if await request.is_disconnected():
                        return
                    yield ": waiting for the saved continuation\n\n"
                    await asyncio.sleep(0.5)
                try:
                    response = _resume_conversation_stream(conversation_id, request)
                except HTTPException:
                    yield _format_sse("done", {"conversation_id": conversation_id, "status": "interrupted"})
                    return
                async for event in response.body_iterator:
                    yield event

            return StreamingResponse(follow_pending(), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        return _resume_conversation_stream(conversation_id, request)
    async with _turn_admission_lock(conversation_id):
        return _resume_conversation_stream(conversation_id, request, turn_id=str(turn_id))


def _resume_conversation_stream(conversation_id: str, request: Request, *, turn_id: str | None = None):
    stream = active_streams.get(conversation_id)

    if stream:
        if turn_id is not None and stream.turn_id != turn_id:
            raise HTTPException(status_code=409, detail="That turn is no longer current for this conversation.")
        return _subscribe_to_stream(stream, request, replay_latest=True)

    # No active stream — serve the stored conversation as a done event
    store.recover_turn_write(conversation_id)
    try:
        conv = store.get_conversation(conversation_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="No active or stored conversation")

    if turn_id is not None and conv.get("accepted_turn_id") != turn_id:
        raise HTTPException(status_code=409, detail="That turn is no longer current for this conversation.")
    status = conv.get("status", "completed")
    frontend_msgs = frontend_messages_for_status(store.get_frontend_messages(conversation_id), conv)
    async def _replay():
        data = {
            "conversation_id": conversation_id,
            "status": status,
            "messages": frontend_msgs or conv.get("messages", []),
            "raw_messages": conv.get("messages", []),
        }
        if status == "continued":
            continuation = _saved_continuation(conversation_id)
            if continuation:
                data["new_conversation_id"] = continuation
        yield _format_sse("done", data)

    return StreamingResponse(
        _replay(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Conversation-ID": conversation_id,
        },
    )


def _saved_continuation(conversation_id: str) -> str | None:
    task = store.tasks.get(conversation_id)
    if task and task.conversation_id != conversation_id:
        return task.conversation_id
    return store.latest_continuation(conversation_id)


@app.post("/api/conversations/{conversation_id}/cancel")
async def cancel_conversation_stream(conversation_id: str):
    """Cancel an in-progress stream and return the latest persisted messages.

    After cancellation the old stream's ``finally`` block persists the
    latest ``raw_messages`` and ``frontend_messages`` to the store.  We
    return them immediately so the frontend can update its state — this
    closes the gap where content streamed via deltas was never persisted
    into the frontend's ``rawMessages`` and would be lost on interrupt.
    """
    task_cid = None
    async with _turn_admission_lock(conversation_id):
        workspace = task_workspace()
        task = store.tasks.get(conversation_id)
        _require_write_workspace(conversation_id, workspace)
        store.stop_pending_continuation(conversation_id, workspace)
        if task and (pending := store.pending_goal_continuation(task)):
            store.stop_pending_continuation(pending, workspace)
            task = store.tasks.find(task.id)
        stream = active_streams.get(conversation_id)
        if task and task.status == "active" and (not stream or stream.task_active):
            pause_task(conversation_id)
            task_cid = task.conversation_id
        if task_cid and task_cid != conversation_id:
            current_task_stream = active_streams.get(task_cid)
            async with _turn_admission_lock(task_cid):
                if active_streams.get(task_cid) is current_task_stream:
                    await _cancel_active_stream(task_cid)
        else:
            await _cancel_active_stream(conversation_id)
        raw_messages = store.get_messages(conversation_id)
        frontend_messages = store.get_frontend_messages(conversation_id)

    return {
        "cancelled": conversation_id,
        **({"task_conversation_id": task_cid} if task_cid else {}),
        "raw_messages": desktop_messages(raw_messages),
        "frontend_messages": frontend_messages,
    }


# The authenticated frontend proxies /api only. Each backend stream also
# proves ownership of its internal task routes with a per-run token.
def _task_stream(conversation_id: str, request: Request) -> ActiveStream:
    stream = active_streams.get(conversation_id)
    token = request.headers.get("X-Task-Token", "").encode()
    if (not stream or not stream.task_token or stream.new_conversation_id
            or stream.finished or stream.cancel_event.is_set()
            or not secrets.compare_digest(stream.task_token.encode(), token)):
        raise HTTPException(status_code=409, detail="This task stream is no longer active.")
    return stream


def _history_workspace(conversation_id: str, request: Request) -> str:
    stream = _task_stream(conversation_id, request)
    workspace = task_workspace()
    if stream.conv_type != "user_chat" or stream.parent_id or not visible_chat(store, conversation_id, workspace):
        raise HTTPException(status_code=404, detail="Conversation history is unavailable for this turn.")
    return workspace


def _history_lookup(operation, *args):
    try:
        return operation(*args)
    except HistoryUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except HistoryChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


async def _turn_history(operation, conversation_id: str, request: Request, body) -> dict:
    """Recheck the live credential and workspace after potentially slow disk reads."""
    workspace = _history_workspace(conversation_id, request)
    result = await asyncio.to_thread(_history_lookup, operation, store, conversation_id, workspace, body)
    if _history_workspace(conversation_id, request) != workspace:
        raise HTTPException(status_code=409, detail="The workspace changed while reading history.")
    return result


@app.post("/internal/chat-history/{conversation_id}/list")
async def list_chat_history(conversation_id: str, body: HistoryList, request: Request):
    return await _turn_history(list_history, conversation_id, request, body)


@app.post("/internal/chat-history/{conversation_id}/search")
async def search_chat_history(conversation_id: str, body: HistorySearch, request: Request):
    return await _turn_history(search_history, conversation_id, request, body)


@app.post("/internal/chat-history/{conversation_id}/page")
async def page_chat_history(conversation_id: str, body: HistoryPage, request: Request):
    return await _turn_history(read_history_page, conversation_id, request, body)


@app.post("/internal/chat-history/{conversation_id}/read")
async def read_chat_history(conversation_id: str, body: HistoryReference, request: Request):
    return await _turn_history(read_history, conversation_id, request, body)


@app.post("/internal/chat-history/{conversation_id}/batch")
async def batch_chat_history(conversation_id: str, body: HistoryBatch, request: Request):
    return await _turn_history(read_history_batch, conversation_id, request, body)


def _goal_for_results(conversation_id: str, request: Request) -> TaskChecklist:
    workspace = _history_workspace(conversation_id, request)
    goal = store.tasks.get(conversation_id)
    if (goal is None or goal.conversation_id != conversation_id or goal.workspace != workspace
            or goal.status != "active" or not active_streams[conversation_id].task_active):
        raise HTTPException(status_code=404, detail="Saved Goal results are unavailable for this turn.")
    return goal


@app.post("/internal/task-results/{conversation_id}/list")
async def list_task_results(conversation_id: str, body: GoalResultList, request: Request):
    return list_goal_results(store, _goal_for_results(conversation_id, request), body)


@app.post("/internal/task-results/{conversation_id}/read")
async def read_task_result(conversation_id: str, body: GoalResultRead, request: Request):
    task = _goal_for_results(conversation_id, request)
    result = await asyncio.to_thread(_history_lookup, read_goal_result, store, task, body)
    if _goal_for_results(conversation_id, request).id != task.id:
        raise HTTPException(status_code=409, detail="The active Goal changed while reading evidence.")
    return result


@app.get("/api/history/source")
async def read_history_source(
    conversation_id: Annotated[str, Query(min_length=1, max_length=128)],
    index: Annotated[int, Query(ge=0)],
    anchor: Annotated[str, Query(pattern=r"^msg1:[a-f0-9]{32}$")],
    offset: Annotated[int, Query(ge=0)] = 0,
    max_chars: Annotated[int, Query(ge=1, le=3000)] = 1800,
):
    reference = HistoryReference(conversation_id=conversation_id, index=index, anchor=anchor,
                                 offset=offset, max_chars=max_chars)
    workspace = task_workspace()
    result = await asyncio.to_thread(_history_lookup, read_history, store, None, workspace, reference)
    if task_workspace() != workspace:
        raise HTTPException(status_code=409, detail="The workspace changed while reading history.")
    return result


@app.get("/api/history/search")
async def search_saved_history(
    q: Annotated[str, Query(min_length=1, max_length=250)],
    limit: Annotated[int, Query(ge=1, le=24)] = 12,
    match: Literal["exact", "keywords"] = "exact",
):
    workspace = task_workspace()
    result = await asyncio.to_thread(search_history, store, None, workspace, HistorySearch(query=q, limit=limit, match=match))
    if task_workspace() != workspace:
        raise HTTPException(status_code=409, detail="The workspace changed during the search.")
    return result


class TaskSteeringSubmission(BaseModel):
    receipt: uuid.UUID
    goal_id: str | None = Field(default=None, min_length=1, max_length=100)
    expected_run_id: uuid.UUID | None = None
    message: str = Field(default="", max_length=262144)
    attached_files: list[str] = Field(default_factory=list, max_length=MAX_ATTACHED_FILES)


@app.post("/api/conversations/{conversation_id}/task/steering", status_code=202)
async def submit_task_steering(conversation_id: str, submission: TaskSteeringSubmission):
    conversation_id = require_conversation_id(conversation_id)
    workspace = task_workspace()
    tasks = [task for task in store.tasks.list_for_conversation(conversation_id) if task.workspace == workspace]
    receipt = str(submission.receipt)
    expected = str(submission.expected_run_id) if submission.expected_run_id is not None else None
    digest = hashlib.sha256(json.dumps([conversation_id, submission.message, submission.attached_files],
                                       ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
    receipt_tasks = tasks
    retired_source_task = None
    if submission.goal_id and expected and all(task.id != submission.goal_id for task in tasks):
        retired_source_task = _visible_goal(submission.goal_id)
        if retired_source_task is not None:
            receipt_tasks = [*tasks, retired_source_task]
    for saved in receipt_tasks:
        for entry in saved.steering_history:
            if entry.receipt != receipt or (saved is retired_source_task and entry.payload_digest is None):
                continue
            if ((entry.payload_digest is not None and entry.payload_digest != digest)
                    or (submission.goal_id is not None and submission.goal_id != saved.id)
                    or (expected is not None and expected != entry.accepted_run_id)):
                raise HTTPException(status_code=409, detail={"code": "receipt_conflict"})
            return {"receipt": receipt}
    if submission.goal_id is None and expected is None and store.has_turn_input(conversation_id, receipt):
        return {"receipt": receipt}
    task = tasks[0] if tasks else None
    goal_owner = active_streams.get(task.conversation_id) if task and task.status == "active" else None
    if not goal_owner or not goal_owner.task_active:
        task = None
    owner = goal_owner if task else active_streams.get(conversation_id)
    if (not owner or not owner.task_token or not owner.accept_turn_inputs
            or owner.finished or owner.new_conversation_id or owner.cancel_event.is_set()):
        raise HTTPException(status_code=409, detail={"code": "no_active_goal"})
    if submission.goal_id is not None and (task is None or task.id != submission.goal_id):
        raise HTTPException(status_code=409, detail={"code": "goal_replaced"})
    if expected is not None and expected != owner.run_id:
        raise HTTPException(status_code=409, detail={"code": "run_replaced"})
    files = submission.attached_files or extract_attached_files(submission.message) or []
    workspace = Path(task.workspace if task else task_workspace())
    if len(files) > MAX_ATTACHED_FILES:
        raise HTTPException(status_code=422, detail="Too many steering attachments.")
    normalized = [normalize_attached_paths([path], workspace) for path in files]
    if not all(normalized):
        raise HTTPException(status_code=400, detail="Every steering attachment must be an existing workspace file.")
    paths = list(dict.fromkeys(path[0] for path in normalized))
    content = apply_attached_files(submission.message, paths) if files else submission.message
    if not content or not content.strip():
        raise HTTPException(status_code=422, detail="Send steering text or a workspace attachment.")
    # This handler does not yield between owner lookup and the durable receipt.
    if task:
        store.tasks.queue_steering(task, content, receipt, accepted_conversation_id=owner.conversation_id,
                                   accepted_run_id=owner.run_id, payload_digest=digest)
    else:
        store.queue_turn_input(conversation_id, receipt, content)
    return {"receipt": receipt}


class TurnInputBoundary(BaseModel):
    messages: list[dict] | None = None
    finishing: bool = False


@app.post("/internal/turn-inputs/{conversation_id}")
async def take_turn_inputs(conversation_id: str, boundary: TurnInputBoundary, request: Request):
    stream = _task_stream(conversation_id, request)
    task = store.tasks.get(conversation_id) if stream.task_active else None
    if task and (task.conversation_id != conversation_id or task.status != "active"):
        task = None
    applied_steering, task_inputs = task.split_steering_at_pending() if task else ([], [])
    task_receipts = {entry.receipt for entry in task_inputs}
    inputs = [
        message for message in store.pending_turn_inputs(conversation_id)
        if message[TURN_INPUT_RECEIPT] not in task_receipts
    ] + [entry.as_message() for entry in task_inputs]
    if boundary.messages is None:
        if boundary.finishing and not inputs:
            stream.accept_turn_inputs = False
        return {"pending": bool(inputs)}

    if not inputs:
        return {"inputs": []}
    persisted = {msg.get(TURN_INPUT_RECEIPT) for msg in store.get_messages(conversation_id)}
    messages = list(boundary.messages)
    existing = {msg.get(TURN_INPUT_RECEIPT) for msg in messages}
    inputs = [message for message in inputs if message.get(TURN_INPUT_RECEIPT) not in existing
              or TURN_INPUT_RECEIPT not in message]
    new_messages = [*messages, *inputs]
    store.save_messages(conversation_id, new_messages)
    stream.input_message_count = len(new_messages)
    store.acknowledge_turn_inputs(conversation_id, inputs)
    for message in inputs:
        if message.get(TURN_INPUT_RECEIPT) not in persisted or TURN_INPUT_RECEIPT not in message:
            store.seed_frontend_user_message(conversation_id, message["content"])
    stream.latest_frontend_messages = store.get_frontend_messages(conversation_id)
    if task_inputs:
        applied_steering.extend(entry.model_copy(update={"applied_to": conversation_id}) for entry in task_inputs)
        task = store.tasks.save(
            task, steering_entries=applied_steering,
            progress=task.progress.model_copy(update={"blocker": ""}), stalled=0,
        )
    if inputs:
        stream.task_request = inputs[-1]["content"]
        stream.task_request_is_retry = False
    return {"inputs": inputs, "task_state": task.prompt_state() if task else None}


@app.post("/internal/task-request/{conversation_id}")
async def read_agent_task_request(conversation_id: str, extent: TaskRequestSlice, request: Request):
    _task_stream(conversation_id, request)
    task = store.tasks.get(conversation_id)
    if not task or task.conversation_id != conversation_id:
        raise HTTPException(status_code=409, detail="No task source for this stream.")
    history = task.applied_steering
    if extent.source == "steering":
        if extent.index is None or extent.index >= len(history):
            raise HTTPException(status_code=404, detail="No steering at that index.")
        source = history[extent.index].content
    elif extent.source == "latest":
        source = history[-1].content if history else ""
        if not source:
            raise HTTPException(status_code=404, detail="No later steering has been applied to this task.")
    else:
        source = task.request
    total = len(source)
    start = min(extent.offset, total)
    end = min(start + extent.max_chars, total)
    return {"text": source[start:end], "offset": start,
            "total_chars": total, "next_offset": end if end < total else None}


@app.post("/internal/task-start/{conversation_id}")
async def start_agent_task(conversation_id: str, plan: TaskStart, request: Request):
    stream = _task_stream(conversation_id, request)
    if not stream.task_request or (stream.task_request_is_retry and store.tasks.get(conversation_id)):
        raise HTTPException(status_code=409, detail="A new task needs a user request.")
    try:
        task = store.tasks.start(conversation_id, plan, task_workspace(),
                                 stream.task_request, stream.task_options)
        for message in store.pending_turn_inputs(conversation_id):
            task = store.tasks.queue_steering(task, message["content"], message[TURN_INPUT_RECEIPT])
    except TaskConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    stream.goal_id = task.id
    stream.initial_task_progress = task.progress
    return {"task_state": task.prompt_state()}


@app.post("/internal/task-reopen/{conversation_id}")
async def reopen_agent_task(conversation_id: str, reopen: TaskReopen, request: Request):
    stream = _task_stream(conversation_id, request)
    task = store.tasks.get(conversation_id)
    if (not task or task.conversation_id != conversation_id or task.status != "paused"
            or not stream.task_request or task.workspace != task_workspace()):
        raise HTTPException(status_code=409, detail="Resume a paused task in its current conversation and workspace.")
    try:
        task = store.tasks.reopen(task, stream.task_request, stream.task_options, reopen.revised_plan,
                                  receipt=stream.turn_id, criteria_change=reopen.criteria_change)
    except TaskConflict as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    stream.goal_id = task.id
    stream.initial_task_progress = task.progress
    return {"task_state": task.prompt_state()}


@app.post("/internal/task-checkpoint/{conversation_id}")
async def save_task_checkpoint(conversation_id: str, progress: TaskCheckpointUpdate, request: Request):
    stream = _task_stream(conversation_id, request)
    task = store.tasks.get(conversation_id)
    if (not stream.task_active or not task or task.conversation_id != conversation_id
            or task.status != "active"):
        raise HTTPException(status_code=409, detail="This task stream is no longer active.")
    if progress.evidence_sources:
        workspace = _history_workspace(conversation_id, request)
        transcripts = {}
        for anchor in progress.evidence_sources.values():
            source = HistoryReference(**anchor.model_dump(), max_chars=1)
            _history_lookup(read_history, store, conversation_id, workspace, source, transcripts)
    try:
        task = store.tasks.checkpoint(task, progress)
    except TaskConflict as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"saved": True, "task_state": task.prompt_state()}


def _task_for_conversation(conversation_id: str):
    task = store.tasks.get(conversation_id)
    if task and (task.workspace != task_workspace() or not _goal_chat(conversation_id)):
        return None
    if task and task.status == "active" and task.conversation_id not in active_streams:
        if store.pending_goal_continuation(task):
            return task
        return pause_task(conversation_id, "interrupted")
    return task


_GoalId = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")]


def _goal_chat(conversation_id: str) -> dict | None:
    meta = store.get_metadata(conversation_id)
    return meta if meta and meta.get("type") == "user_chat" and not meta.get("parent_id") else None


def _visible_goal(goal_id: str) -> TaskChecklist | None:
    task = store.tasks.find(goal_id)
    return task if task and task.workspace == task_workspace() and _goal_chat(task.conversation_id) else None


def _goal_snapshot(task: TaskChecklist) -> dict:
    snapshot = task.public()
    pending = store.pending_goal_continuation(task) if task.status != "completed" else None
    if pending:
        snapshot.update(conversation_id=pending, status="active", reason="")
    elif task.status == "active":
        owner = active_streams.get(task.conversation_id)
        if owner is None or owner.finished or owner.new_conversation_id:
            snapshot.update(status="paused", reason="interrupted")
        elif owner.task_active:
            snapshot["active_run_id"] = owner.run_id
    chats = [*task.conversation_ids, pending] if pending and pending not in task.conversation_ids else task.conversation_ids
    snapshot["chats"] = [{"conversation_id": cid, "title": meta.get("title") or ""}
                         for cid in chats if (meta := _goal_chat(cid))]
    return snapshot


@app.get("/api/goals")
async def list_goals(
    q: Annotated[str, Query(max_length=250)] = "",
    status: Literal["active", "paused", "completed"] | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
):
    workspace = task_workspace()
    pending = store.pending_goal_continuations(workspace)
    query = q.strip().casefold()
    goals = []
    for task in store.tasks.list_for_workspace(workspace):
        meta = _goal_chat(task.conversation_id)
        if not meta:
            continue
        waiting = task.id in pending
        display_status = task.status
        if waiting:
            display_status = "active"
        elif task.status == "active" and task.conversation_id not in active_streams:
            display_status = "paused"
        if (status is not None and status != display_status) or (query and query not in task.objective.casefold()):
            continue
        goals.append({"id": task.id, "conversation_id": pending.get(task.id, task.conversation_id) if waiting else task.conversation_id,
                      "objective": task.objective,
                      "status": display_status, "updated_at": meta["updated_at"],
                      "verified_items": sum(bool(item.evidence) for item in task.progress.items),
                      "total_items": len(task.progress.items)})
    try:
        return page_goals(goals, (workspace, query, status or ""), limit, cursor)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/goals/{goal_id}")
async def get_goal(goal_id: _GoalId):
    task = _visible_goal(goal_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Goal not found in this workspace.")
    return {"task": _goal_snapshot(task)}


class GoalPauseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1, strict=True)
    expected_run_id: uuid.UUID | None = None


@app.post("/api/goals/{goal_id}/pause")
async def pause_goal(goal_id: _GoalId, body: GoalPauseRequest):
    cid = require_conversation_id(body.conversation_id)
    async with _turn_admission_lock(cid):
        task = _visible_goal(goal_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Goal not found in this workspace.")
        snapshot = _goal_snapshot(task)
        expected_run = str(body.expected_run_id) if body.expected_run_id is not None else None
        if (snapshot["conversation_id"] != cid or snapshot["revision"] != body.revision
                or snapshot.get("active_run_id") != expected_run):
            raise HTTPException(status_code=409, detail="The Goal run changed. Reload it before pausing.")
        if snapshot["status"] == "paused":
            return {"task": snapshot}
        if snapshot["status"] != "active":
            raise HTTPException(status_code=409, detail="Only an active Goal can be paused.")
        if expected_run is None:
            if not store.stop_pending_continuation(cid, task.workspace):
                raise HTTPException(status_code=409, detail="The saved continuation changed. Reload the Goal before pausing.")
            paused = store.tasks.find(task.id)
        else:
            paused = store.tasks.save(task, status="paused", reason="paused")
            await _cancel_active_stream(cid)
        return {"task": _goal_snapshot(paused)}


@app.get("/api/goals/{goal_id}/activity")
async def get_goal_activity(goal_id: _GoalId, cursor: Annotated[str | None, Query(max_length=512)] = None,
                            limit: Annotated[int, Query(ge=1, le=100)] = 20):
    task = _visible_goal(goal_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Goal not found in this workspace.")
    try:
        return page_goal_activity(task, cursor, limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/goals/{goal_id}/directions/{receipt}")
async def get_goal_direction(goal_id: _GoalId, receipt: uuid.UUID):
    task = _visible_goal(goal_id)
    if task is not None:
        for entry in task.steering_history:
            if entry.receipt == str(receipt):
                return {"goal_id": task.id, "receipt": entry.receipt,
                        "state": "applied" if entry.applied_to is not None else "queued",
                        "accepted_conversation_id": entry.accepted_conversation_id,
                        "accepted_run_id": entry.accepted_run_id, "applied_conversation_id": entry.applied_to}
    raise HTTPException(status_code=404, detail="No matching Goal direction receipt in this workspace.")


@app.get("/api/conversations/{conversation_id}/task")
async def get_task(conversation_id: str, goal_id: _GoalId | None = None):
    if goal_id is not None:
        task = _visible_goal(goal_id)
        if not task or conversation_id not in task.conversation_ids or not _goal_chat(conversation_id):
            raise HTTPException(status_code=404, detail="Goal not found in this conversation.")
        return {"task": _goal_snapshot(task)}
    task = _task_for_conversation(conversation_id)
    completed = [saved.public() for saved in store.tasks.list_for_conversation(conversation_id)
                 if saved.status == "completed" and saved.workspace == task.workspace and saved.id != task.id] if task else []
    result = {"task": task.public() if task else None}
    if completed:
        result["completed_tasks"] = completed
    return result


@app.put("/api/conversations/{conversation_id}/task")
async def edit_task(conversation_id: str, edit: TaskEdit, create_only: bool = False):
    try:
        chat_id = uuid.UUID(conversation_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid conversation ID.") from exc
    workspace = task_workspace()
    current = store.tasks.get(conversation_id)
    if current and current.workspace != workspace:
        raise HTTPException(status_code=409, detail="Edit the task in its original workspace.")
    goal_id = str(uuid.uuid5(chat_id, "auroracoder-goal-create")) if create_only else None
    if create_only:
        if edit.revision is not None:
            raise HTTPException(status_code=422, detail="Goal creation does not accept an edit revision.")
        saved = store.tasks.find(goal_id)
        if (saved and saved.workspace == workspace and _goal_chat(saved.conversation_id)
                and saved.objective == edit.objective and saved.criteria == list(dict.fromkeys(edit.criteria))):
            return {"task": saved.public()}
        if saved or current:
            raise HTTPException(status_code=409, detail="This creation address belongs to another Goal or request.")
    if current and current.workspace == workspace and store.pending_goal_continuation(current):
        raise HTTPException(status_code=409, detail="Pause the saved Goal run before editing.")
    _task_for_conversation(conversation_id)
    if conversation_id in active_streams:
        raise HTTPException(status_code=409, detail="Wait for the conversation to stop before editing.")
    metadata = store.get_metadata(conversation_id)
    if metadata is None:
        store.create_conversation(conversation_id=conversation_id, workspace=workspace)
    elif store.get_metadata(conversation_id, workspace=workspace) is None:
        raise ConversationWorkspaceMismatch("Reopen this conversation in its original workspace.")
    elif metadata["type"] != "user_chat" or (create_only and metadata.get("parent_id")):
        raise HTTPException(status_code=409, detail="A task needs a main conversation.")
    elif create_only and store.get_messages(conversation_id):
        raise HTTPException(status_code=409, detail="Create a Goal with a new conversation address.")
    try:
        task = store.tasks.edit(conversation_id, edit, workspace, new_goal_id=goal_id)
    except TaskConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"task": task.public()}


class GoalResumeRequest(TaskResume):
    goal_id: _GoalId | None = None
    revision: int | None = Field(default=None, ge=1, strict=True)


def _check_goal_resume_model(requested: TaskResume, saved: TaskResume | None) -> None:
    fields = requested.model_fields_set
    if (saved is None or ({"provider", "provider_id"} & fields and requested.selected_provider != saved.selected_provider)
            or ("model" in fields and requested.model != saved.model)):
        raise HTTPException(
            status_code=409, detail="This Goal already has a run with different model options. Pause it before changing them.",
        )


@app.post("/api/conversations/{conversation_id}/task/resume")
async def resume_task(conversation_id: str, options: GoalResumeRequest):
    settings = options.model_dump(exclude={"goal_id", "revision"}, exclude_unset=True)
    requested_options = TaskResume(**settings) if settings else None
    current = store.tasks.get(conversation_id)
    target = _visible_goal(options.goal_id) if options.goal_id is not None else current
    if target and target.workspace == task_workspace():
        pending = store.pending_goal_continuation(target)
        if pending and conversation_id in {target.conversation_id, pending}:
            if requested_options is not None:
                _check_goal_resume_model(requested_options, store.pending_continuation_options(pending, target.workspace))
            return {"conversation_id": pending}
    if options.goal_id is not None and (target is None or current is None or current.id != target.id):
        raise HTTPException(status_code=404, detail="Goal not found in this conversation.")
    task = _task_for_conversation(conversation_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found.")
    if task.status == "active":
        if requested_options is not None:
            _check_goal_resume_model(requested_options, task.options)
        return {"conversation_id": store.pending_goal_continuation(task) or task.conversation_id}
    if (task.status != "paused" or task.conversation_id != conversation_id
            or conversation_id in active_streams):
        raise HTTPException(status_code=409, detail="Resume a paused task from its current conversation.")
    if options.revision is not None and current.revision != options.revision:
        raise HTTPException(status_code=409, detail="The checklist has changed. Reload it before resuming.")
    try:
        if task.workspace != task_workspace():
            raise TaskConflict("Reopen the task in its original workspace before resuming.")
        selected = requested_options if requested_options is not None else task.options
        if not task.started:
            progress = task.progress.model_copy(update={"blocker": ""})
            task = store.tasks.save(task, options=selected, progress=progress)
        cid = start_task_segment(task, fresh=task.started, handoff=task.handoff, resume_options=selected)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OSError as exc:
        logger.exception("Could not persist the resumed Goal %s", task.id)
        raise HTTPException(status_code=503, detail="Could not save the Goal run. Reload the Goal and retry.") from exc
    return {"conversation_id": cid}



@app.get("/api/conversations/active")
async def list_active_streams():
    """List conversation IDs that are currently streaming."""
    return {
        "active": [
            {
                "conversation_id": s.conversation_id,
                "status": s.status,
                "conv_type": s.conv_type,
                "parent_id": s.parent_id,
            }
            for s in active_streams.values()
            if not s.finished
        ]
    }


# ============================================================================
# Endpoints — Providers, Settings, ToolStore
# ============================================================================

@app.get("/api/providers")
async def list_providers():
    """Return available model providers (built-in + custom)."""
    return {"providers": get_available_providers(), "default": get_default_model_entry()}


@app.get("/api/settings")
async def get_settings():
    """Return current user settings."""
    settings = get_all_settings()
    settings.setdefault("api_keys", {})
    settings.setdefault("provider_overrides", {})
    settings.setdefault("custom_providers", [])
    settings.setdefault("other", {})
    return settings


@app.put("/api/settings")
async def update_settings(update: _SettingsUpdate):
    """Merge partial settings update and persist."""
    payload = {}
    if update.api_keys is not None:
        payload["api_keys"] = update.api_keys
    if update.provider_overrides is not None:
        payload["provider_overrides"] = update.provider_overrides
    if update.custom_providers is not None:
        payload["custom_providers"] = update.custom_providers
    if update.provider_models is not None:
        payload["provider_models"] = update.provider_models
    if update.other is not None:
        payload["other"] = update.other
    try:
        result = _store_update_settings(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    sync_tool_env_vars()

    # ── GitHub PAT: auto-configure git (only when github key provided) ─
    if "github" in (update.api_keys or {}):
        configure_github_auth()

    try:
        async with httpx.AsyncClient() as c:
            await c.post(f"{BACKEND_URL}/api/reload", headers=backend_auth_headers(), timeout=5)
    except Exception:
        logger.warning("Backend not reachable — provider reload skipped")
    return result


def _count_tools_in_dict(tools_dict: dict, by_source: dict) -> int:
    """Count tools in a {name: {source: ...}} dict, adding to by_source."""
    added = 0
    for name, t in tools_dict.items():
        if not isinstance(t, dict):
            continue
        src = t.get("source", "unknown")
        if src.startswith("mcp:"):
            src = "mcp"
        elif src.startswith("skill:"):
            src = "skill"
        elif src == "public":
            src = "registry"
        by_source[src] = by_source.get(src, 0) + 1
        added += 1
    return added


def _toolstore_home() -> str:
    if ConfigManager is not None:
        return str(ConfigManager().config_dir)
    return os.environ.get("TOOLSTORE_HOME", os.path.expanduser("~/.toolstore"))


@app.get("/api/toolstore/status")
async def get_toolstore_status():
    """Return tool counts — registry (online) + MCP/skills (local)."""

    by_source: dict = {}
    total = 0

    home = Path(_toolstore_home())

    index_path = home / "index.json"
    if index_path.exists():
        try:
            data = json.loads(index_path.read_text())
            tools = data.get("tools", {}) if isinstance(data, dict) else {}
            total += _count_tools_in_dict(tools, by_source)
        except Exception:
            pass

    config_path = home / "config.json"
    if config_path.exists():
        try:
            cfg = json.loads(config_path.read_text())
            local_tools = cfg.get("tools", {}) if isinstance(cfg, dict) else {}
            total += _count_tools_in_dict(local_tools, by_source)
        except Exception:
            pass

    return {"total": total, "by_source": by_source, "available": True}


@app.post("/api/toolstore/refresh")
async def refresh_toolstore():
    """Run `toolstore update` to rebuild the local tool index."""
    try:
        result = await asyncio.to_thread(
            subprocess.run,
            ["toolstore", "update"],
            capture_output=True, text=True, timeout=60,
            env={**os.environ, "TOOLSTORE_HOME": _toolstore_home()},
        )
        return {"ok": True, "output": result.stdout[-2000:], "errors": result.stderr[-500:] if result.returncode != 0 else None}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/discover-models")
async def discover_models(base_url: str = "", api_key: str = "", provider_id: str = ""):
    """Call {base_url}/v1/models and return the sorted list of model IDs.

    If *provider_id* is given, the gateway resolves the API key from settings
    — no need for the frontend to send it in the clear.  For custom providers
    (where the key is stored inline), pass *base_url* and *api_key* directly.
    """
    # Resolve API key server-side when provider_id is given
    if provider_id:
        from gateway.provider_registry import resolve_provider
        r = resolve_provider(provider_id)
        base_url = base_url or r.get("base_url", "")
        api_key = api_key or r.get("api_key", "")

    is_go = opencode_go.is_go_url(base_url)
    if is_go:
        url = opencode_go.MODELS_URL
        headers = {}
    else:
        url = base_url.rstrip("/")
        if not url.endswith("/v1"):
            url += "/v1"
        url += "/models"
        headers = {"Authorization": f"Bearer {api_key}"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            # Keep the real limits the provider returns (context_length /
            # max_completion_tokens) alongside each id — the frontend persists
            # them in settings.provider_models so the backend can use the
            # model's actual context window / max output instead of the
            # hardcoded defaults in src/config.py.
            models = []
            for model in data.get("data", []):
                if not isinstance(model, dict) or not model.get("id"):
                    continue
                if is_go and model.get("type", "chat") != "chat":
                    continue
                limits = (model.get("limit") or {}) if is_go else {}
                models.append({
                    "id": model["id"],
                    "context_length": limits.get("context", model.get("context_length")),
                    "max_completion_tokens": limits.get("output", model.get("max_completion_tokens")),
                })
            models.sort(key=lambda model: model["id"])
            return {"models": models, "total": len(models)}
    except httpx.HTTPStatusError as e:
        detail = e.response.text[:500] if e.response else str(e)
        raise HTTPException(status_code=502, detail=f"Upstream returned {e.response.status_code}: {detail}")
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Upstream timed out after 15 s")
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


# ============================================================================
# Endpoints — Agent Memory
# ============================================================================
# Gateway is the sole owner/writer of the memory store (files + SQLite index
# in DATA_DIR/memory), mirroring how it already exclusively owns the
# conversation store above. The backend (src/) is a thin HTTP client — see
# src/core_tools/memory_client.py — so there is never more than one process
# writing the on-disk store. See docs/code-agent-memory-design.md.

@app.get("/api/memory/stance")
async def get_memory_stance(scope: Optional[str] = None):
    """Return the always-injected Stance block for the system prompt.

    Called once per new conversation (session start) by the backend —
    NOT per turn — so this can afford to do real work without hurting
    hot-path latency. Fails open: returns an empty block on any error
    rather than blocking the agent's turn loop.
    """
    if not memory_enabled():
        return {"stance": ""}
    try:
        repo = get_memory_repository()
        return {"stance": build_stance_block(repo, scope=scope)}
    except Exception:
        logger.exception("[memory] Stance assembly failed — failing open")
        return {"stance": ""}


@app.post("/api/memory/remember")
async def remember_memory(body: RememberRequest):
    """Directly write (or update, via ``memory_id``) one typed memory —
    schema-validated, unreviewed.

    The agent's ``remember`` tool does NOT call this at runtime anymore
    (see ``src/core_tools/memory_tools.py`` — it's a purely local no-op
    that leaves a marker in the transcript for the unified end-of-session
    pass to judge with full context, alongside anything it discovers on
    its own; see ``memory/ops/extractor.py``). This route is kept as a
    plain direct-write primitive: useful for a future "add memory
    manually" UI, tests, or any other trusted caller that doesn't need
    the LLM judgment pass a live agent tool call does.
    """
    if not memory_enabled():
        return {"ok": False, "reason": "memory disabled in settings"}

    if body.plane not in MEMORY_PLANES:
        raise HTTPException(status_code=400, detail=f"invalid plane: {body.plane}")
    if body.type not in MEMORY_TYPES:
        raise HTTPException(status_code=400, detail=f"invalid type: {body.type}")

    kwargs = dict(
        content=body.content,
        description=body.description,
        plane=body.plane,
        type=body.type,
        scope=body.scope,
        confidence=body.confidence,
        provenance=body.provenance,
        volatile=body.volatile,
        ttl_days=body.ttl_days,
        supersedes=body.supersedes,
    )
    if body.memory_id:
        kwargs["id"] = body.memory_id

    try:
        item = MemoryItem(**kwargs)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    repo = get_memory_repository()
    saved = repo.upsert(item)
    return {"ok": True, "id": saved.id}


@app.get("/api/memory/recall")
async def recall_memory(query: str = "", plane: str = "world", scope: Optional[str] = None, k: int = 5):
    """Query-aware retrieval over the World Model (design doc §12)."""
    if not memory_enabled():
        return {"results": []}
    if plane not in MEMORY_PLANES:
        raise HTTPException(status_code=400, detail=f"invalid plane: {plane}")

    repo = get_memory_repository()
    results = rank_candidates(repo, query=query, plane=plane, scope=scope, k=max(1, min(k, 20)))
    if results:
        repo.bump_usage([r["id"] for r in results])
    return {"results": results}


@app.get("/api/memory")
async def list_memory(plane: Optional[str] = None, scope: Optional[str] = None, limit: int = 200):
    """List full memory items (including content) for the Memory browser in
    Settings, and for debugging.

    Deliberately NOT gated on ``memory_enabled()`` — this is a read-only
    view, useful to review what's stored even while the toggle is off
    (e.g. before deciding whether to clear it out or re-enable).
    """
    repo = get_memory_repository()
    items = repo.all_items(plane=plane, scope=scope)
    items.sort(key=lambda it: it.created, reverse=True)
    return {"memories": [it.to_dict() for it in items[:limit]]}


@app.delete("/api/memory/{memory_id}")
async def delete_memory(memory_id: str):
    """Delete a memory — used by both the Settings Memory browser and the
    agent's ``forget`` tool. Memory files are also plain markdown a user
    can hand-edit/delete directly on disk; this is the API equivalent.
    """
    if not memory_enabled():
        return {"ok": False, "reason": "memory disabled in settings"}
    repo = get_memory_repository()
    if not repo.delete(memory_id):
        raise HTTPException(status_code=404, detail="Memory not found")
    return {"ok": True, "deleted": memory_id}


# ============================================================================
# Endpoints — Gap Ledger (design doc §13, Gap Engine — "light" half only)
# ============================================================================
# Logging/listing/resolving gaps is always on (cheap, synchronous). Actively
# *investigating* an open gap is Layer 2b heavy-ops, disabled by default —
# see memory/ops/dispatcher.py.

@app.post("/api/memory/gaps")
async def log_gap(body: LogGapRequest):
    """Flag a knowledge gap. Only ever called by the agent's ``log_gap`` tool.

    Recurring gaps on the same scope (similar question already open) are
    escalated in priority rather than duplicated — see GapLedger.log_gap.
    """
    if not memory_enabled():
        return {"ok": False, "reason": "memory disabled in settings"}
    if body.priority not in GAP_PRIORITIES or body.strategy not in GAP_STRATEGIES:
        raise HTTPException(status_code=400, detail="Invalid priority or strategy")
    ledger = get_gap_ledger()
    gap = ledger.log_gap(
        question=body.question, scope=body.scope,
        priority=body.priority, detected_from="agent", strategy=body.strategy,
    )
    return {"ok": True, "gap": gap}


@app.get("/api/memory/gaps")
async def list_gaps(status: Optional[str] = None, scope: Optional[str] = None):
    """List gap ledger entries — for a future Memory/Gaps browser UI."""
    ledger = get_gap_ledger()
    return {"gaps": ledger.list(status=status, scope=scope)}


@app.get("/api/memory/gaps/{gap_id}")
async def get_gap(gap_id: str):
    ledger = get_gap_ledger()
    gap = ledger.get(gap_id)
    if gap is None:
        raise HTTPException(status_code=404, detail="Gap not found")
    return {"gap": gap}


@app.post("/api/memory/gaps/{gap_id}/defer")
async def defer_gap(gap_id: str):
    ledger = get_gap_ledger()
    if not ledger.defer(gap_id):
        raise HTTPException(status_code=404, detail="Gap not found")
    return {"ok": True}


@app.post("/api/memory/gaps/{gap_id}/investigate")
async def investigate_gap(gap_id: str):
    """Dispatch active (heavy-ops) investigation of an open gap.

    No-ops with a clear reason unless ``settings.other.memory.heavy_ops_enabled``
    is explicitly set. When it is, this can take a while — spawning a
    container, waiting for it to boot, and driving a real multi-turn
    investigation is not a sub-second operation like the rest of this
    file's routes. Run off the event loop thread (``asyncio.to_thread``,
    NOT the fire-and-forget ``_memory_ops_executor`` in
    ``gateway/streaming.py`` — this route's caller needs the actual
    result, so it awaits completion, it just must not block every other
    concurrent gateway request while doing so.
    """
    result = await asyncio.to_thread(dispatch_gap_investigation, gap_id)
    if not result.get("ok") and result.get("reason") == "gap not found":
        raise HTTPException(status_code=404, detail="Gap not found")
    return result


@app.post("/api/memory/maintenance/run")
async def run_memory_maintenance(kind: str = "consolidation"):
    """Manually trigger a memory-maintenance task through an isolated
    AuroraCoder worker container so the trace is observable.

    *kind*: ``"consolidation"`` (self-contained — reads the current corpus,
    hands it to the worker, which applies merges/deletes directly via
    ``remember``/``forget`` against the shared memory store) or
    ``"extraction"`` (requires a conversation payload; for per-session
    extraction, the in-process path via streaming.py is more natural).

    The worker mounts the main container's memory data dir (read-write), so
    its ``remember``/``forget`` calls write straight into the shared store —
    no emit tool, no plan parsing, no dispatcher-side application. The full
    transcript is persisted as a ``memory_maintenance`` conversation and IS
    the trace: open the returned ``conversation_id`` in the conversations
    list to see exactly what the worker decided and why.

    Requires both ``memory.enabled`` AND ``memory.heavy_ops_enabled`` in
    settings. Fail-open: returns ``ok=False`` with a clear reason when gated.
    """
    from datetime import datetime, timezone
    if kind not in ("extraction", "consolidation"):
        return {"ok": False, "reason": f"unknown maintenance kind: {kind!r}"}
    if not memory_enabled():
        return {"ok": False, "reason": "memory disabled (settings.other.memory.enabled)"}
    if not heavy_ops_enabled():
        return {"ok": False, "reason": "heavy_ops disabled (settings.other.memory.heavy_ops_enabled)"}

    payload: Dict[str, Any] = {}
    if kind == "consolidation":
        repo = get_memory_repository()
        corpus: List[Dict[str, Any]] = []
        for it in repo.all_items():
            corpus.append({
                "id": it.id, "plane": it.plane, "type": it.type, "scope": it.scope,
                "description": it.description, "content": it.content,
                "confidence": it.confidence, "corroboration_count": it.corroboration_count,
                "usage_count": it.usage_count, "last_used": it.last_used, "created": it.created,
            })
        payload["corpus"] = corpus
        payload["now_iso"] = datetime.now(timezone.utc).isoformat()
    # Extraction requires a fuller payload (transcript, nominated, existing
    # corpus, session_meta, etc.) — for now this is the in-process path's
    # domain; the manual trigger primarily supports the self-contained
    # consolidation pass.

    result = await asyncio.to_thread(dispatch_memory_maintenance, kind, payload)
    return result


@app.get("/api/memory/conversations/search")
async def search_other_conversations(query: str, exclude: Optional[str] = None, limit: int = 3):
    """Deterministic keyword search over past conversations (see
    ``ops/conversation_search.py``).

    Called in-process by the write-pass today. This HTTP route exists so
    Layer 2b's gap-investigation worker — which runs in its own isolated
    container, not the gateway process — can reach the SAME search
    implementation instead of growing its own separate path into
    conversation history once its investigate/report protocol is built.
    Not yet called by anything outside the write-pass and this repo's
    tests.
    """
    return {"results": search_conversations(query, exclude_conversation_id=exclude, limit=limit)}


# ============================================================================
# Endpoints — Workspace info + Conversation CRUD
# ============================================================================

@app.get("/api/workspace")
async def get_workspace_info():
    """Return basic workspace info."""
    return {
        "workspace": str(WORKSPACE),
        "shell_alive": shell.is_alive,
    }


@app.get("/health")
async def health():
    return {"status": "ok", "service": "conversation-history"}


@app.put("/api/conversations/{conversation_id}")
async def save_conversation(conversation_id: str, body: ConversationSave):
    """Create or overwrite a conversation (full replacement)."""
    if body.parent_id is not None:
        _require_write_workspace(require_conversation_id(body.parent_id), task_workspace())
    _require_write_workspace(conversation_id, task_workspace())
    metadata = store.get_metadata(conversation_id) or {}
    owner = active_streams.get(conversation_id)
    if (metadata.get("status") == CONTINUATION_PENDING or body.status == CONTINUATION_PENDING
            or (owner is not None and not owner.finished)):
        raise HTTPException(status_code=409, detail="A running or pending turn owns this conversation.")
    _reject_waiting_successor(metadata)
    store.create_conversation(
        conversation_id=conversation_id,
        parent_id=body.parent_id,
        session_id=body.session_id,
        provider_id=body.provider_id,
        conv_type=body.type,
        workspace=task_workspace(),
    )
    store.save_messages(conversation_id, body.messages)
    store.update_status(conversation_id, body.status)
    return {"id": conversation_id, "status": body.status}


@app.get("/api/conversations")
async def list_conversations(
    type: Optional[str] = None,
    session_id: Optional[str] = None,
    parent_id: Optional[str] = None,
):
    """List conversations (metadata only, no messages)."""
    items = store.list_conversations(
        conv_type=type,
        parent_id=parent_id,
        session_id=session_id,
    )
    return {"conversations": items}


@app.get("/api/conversations/{conversation_id}")
async def get_conversation(conversation_id: str):
    """Return full conversation: metadata + messages + frontend_messages."""
    try:
        if conversation_id not in active_streams:
            store.recover_turn_write(conversation_id)
        conv = store.get_conversation(conversation_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Conversation not found")
    frontend_messages = store.get_frontend_messages(conversation_id)
    frontend_messages = frontend_messages_for_status(frontend_messages, conv)
    conv["frontend_messages"] = frontend_messages
    if conv.get("status") == "continued":
        continuation = _saved_continuation(conversation_id)
        if continuation:
            conv["new_conversation_id"] = continuation
    return conv


@app.get("/api/conversations/{conversation_id}/children")
async def get_conversation_children(conversation_id: str):
    """List child conversations (subagents) spawned by this conversation."""
    children = store.get_children(conversation_id)
    return {"children": children}


@app.post("/api/conversations/{conversation_id}/fork", status_code=201)
async def fork_conversation(conversation_id: str, body: ForkRequest):
    if (body.before_user_message is None) != (body.expected_message is None):
        raise HTTPException(status_code=422, detail="Provide the selected user message and its ordinal together.")
    async with _turn_admission_lock(conversation_id):
        if conversation_id not in active_streams:
            store.recover_turn_write(conversation_id)
        try:
            fork_id = store.fork_conversation(conversation_id, fork_id=str(body.receipt), workspace=task_workspace(),
                                              before_user_message=body.before_user_message, expected_message=body.expected_message)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Conversation not found.") from exc
        except ForkConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"id": fork_id, "forked_from_id": conversation_id}


@app.delete("/api/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str):
    """Delete a conversation, its descendants, and in-memory snapshots.

    Cancels any live stream first so the agent stops, then removes the
    stored transcripts. Parent delete cascades to subagent children so
    history cannot keep orphaned rows whose parent is gone.
    """
    try:
        subtree = store.ids_in_subtree(conversation_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Conversation not found")
    workspace = task_workspace()
    for cid in subtree:
        _require_write_workspace(cid, workspace)
        # Removing a predecessor also interrupts its pending successor, even
        # if the predecessor is a legacy record with no scope of its own.
        successor = (store.get_metadata(cid) or {}).get("continued_to")
        if successor and (store.get_metadata(successor) or {}).get("status") == CONTINUATION_PENDING:
            _require_write_workspace(successor, workspace)
    for cid in subtree:
        task = store.tasks.get(cid)
        if task and task.conversation_id == cid:
            pause_task(cid)
        await _cancel_active_stream(cid)
    try:
        deleted_ids = store.delete_conversation(conversation_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Conversation not found")
    for cid in deleted_ids:
        store.tasks.remove_conversation(cid)
        clear_conversation_snapshots(cid)
        _snapshotted_tool_calls.pop(cid, None)
    return {"deleted": deleted_ids[0], "deleted_ids": deleted_ids}


# ============================================================================
# Endpoints — File Display (diff, tree, read)
# ============================================================================

@app.get("/api/files/diff")
async def get_file_diff(conversation_id: Optional[str] = None, file_path: Optional[str] = None):
    """Get diff for files modified since the start of the current conversation turn."""
    if not conversation_id:
        return {"files": [], "error": "No conversation_id specified"}

    work_dir = _get_workspace()
    result = get_file_diffs_for_conversation(conversation_id, work_dir)

    if file_path and result["files"]:
        result["files"] = [f for f in result["files"] if f["path"] == file_path]

    return result


@app.post("/api/files/snapshot")
async def create_snapshot(conversation_id: str):
    """Create a new baseline snapshot for the conversation."""
    clear_conversation_snapshots(conversation_id)
    return {"status": "success", "message": "Snapshots cleared for new turn"}


@app.get("/api/files/tree")
async def get_file_tree(max_depth: int = 5, path: str = ""):
    """Get the folder structure of the agent's working space.

    The default listing is the cached workspace tree. ``path`` lists one
    level of that folder only and is not cached (on-demand open).
    """
    work_dir = _get_workspace()
    if not work_dir or not work_dir.exists():
        return {"tree": [], "root": None, "error": "No active session"}

    if path:
        target = _require_workspace_path(work_dir, path)
        if not target.exists() or not target.is_dir():
            raise HTTPException(status_code=404, detail="Folder not found")
        return {
            "tree": list_dir_level(target, work_dir),
            "root": str(target),
            "error": None,
        }

    tree, root, _version = get_cached_file_tree(work_dir, work_dir, max_depth=max_depth)
    return {"tree": tree, "root": root, "error": None}


@app.get("/api/files/search")
async def search_workspace_file_list(q: str = "", limit: int = 24):
    """Find workspace files by name or path. Not capped at tree depth."""
    work_dir = _get_workspace() or WORKSPACE
    if not work_dir or not Path(work_dir).exists():
        return {"files": [], "error": "No active session"}
    query = (q or "").strip()
    cap = max(1, min(int(limit or 24), 50))
    return {"files": search_workspace_files(work_dir, query, limit=cap), "error": None}


@app.get("/api/files/read")
async def read_file_content(file_path: str):
    """Read content of a file from the agent's working space."""
    work_dir = _get_workspace()
    if not work_dir or not work_dir.exists():
        raise HTTPException(status_code=400, detail="No active session")

    full_path = _require_workspace_path(work_dir, file_path)

    if not full_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    if not full_path.is_file():
        raise HTTPException(status_code=400, detail="Path is not a file")

    try:
        content = full_path.read_text(encoding="utf-8", errors="replace")
        return {"path": file_path, "content": content, "size": full_path.stat().st_size}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error reading file: {str(e)}")


# ============================================================================
# Endpoints — Workspace (upload, delete, download, export, info)
# ============================================================================

@app.post("/api/workspace/upload")
async def upload_workspace(
    archive: UploadFile = File(...),
    project_name: str = Form("project"),
):
    """Upload a zip archive of a project into the agent workspace."""
    work_dir = _get_workspace()
    if not work_dir:
        raise HTTPException(status_code=400, detail="No active workspace")

    safe_name = Path(project_name).name
    if not safe_name:
        safe_name = "project"
    project_dir = _require_workspace_path(work_dir, safe_name, for_mutation=True)
    project_dir.mkdir(parents=True, exist_ok=True)

    content = await archive.read()
    count = 0

    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue

            safe_path = Path(info.filename)
            if safe_path.is_absolute() or ".." in safe_path.parts:
                logger.warning(f"[upload] Rejected unsafe path: {info.filename}")
                continue

            try:
                dest = workspace_mutation_target(project_dir, info.filename)
            except WorkspacePathError:
                logger.warning("[upload] Rejected unsafe path: %s", info.filename)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(zf.read(info))
            count += 1

    invalidate_tree_cache()
    return {
        "status": "success",
        "files_uploaded": count,
        "project": safe_name,
        "workspace": str(work_dir),
    }


@app.post("/api/files/delete")
async def delete_workspace_item(req: DeleteRequest):
    """Delete a file or folder from the agent workspace."""
    work_dir = _get_workspace()
    if not work_dir or not work_dir.exists():
        raise HTTPException(status_code=400, detail="No active session")

    full_path = _require_workspace_path(work_dir, req.path, for_mutation=True)

    if not full_path.exists() and not full_path.is_symlink():
        raise HTTPException(status_code=404, detail="Path not found")

    try:
        if full_path.is_dir() and not full_path.is_symlink():
            shutil.rmtree(full_path)
        else:
            full_path.unlink()
        invalidate_tree_cache()
        return {"status": "deleted", "path": req.path}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete: {str(e)}")


@app.get("/api/files/download")
async def download_workspace_file(file_path: str):
    """Download a file from the agent workspace."""
    work_dir = _get_workspace()
    if not work_dir or not work_dir.exists():
        raise HTTPException(status_code=400, detail="No active session")

    full_path = _require_workspace_path(work_dir, file_path)

    if not full_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    if not full_path.is_file():
        raise HTTPException(status_code=400, detail="Path is not a file (use export for folders)")

    return FileResponse(path=str(full_path), filename=full_path.name, media_type="application/octet-stream")


@app.get("/api/files/export")
async def export_workspace_folder(folder_path: str):
    """Export a folder from the workspace as a .zip archive."""
    work_dir = _get_workspace()
    if not work_dir or not work_dir.exists():
        raise HTTPException(status_code=400, detail="No active session")

    full_path = _require_workspace_path(work_dir, folder_path)

    if not full_path.exists() or not full_path.is_dir():
        raise HTTPException(status_code=404, detail="Folder not found")

    try:
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
        tmp.close()
        with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_DEFLATED) as zf:
            for file in full_path.rglob("*"):
                if file.is_file():
                    zf.write(file, file.relative_to(full_path))
        return FileResponse(path=tmp.name, filename=f"{full_path.name}.zip", media_type="application/zip", background=None)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to export: {str(e)}")


@app.get("/api/workspace/info")
async def workspace_info():
    """Return metadata about the current workspace."""
    work_dir = _get_workspace()
    file_count = count_workspace_files(work_dir)
    return {
        "workspace": str(work_dir) if work_dir else None,
        "file_count": file_count,
    }
