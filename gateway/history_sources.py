"""Read only the saved user-visible transcript of top-level conversations."""

from hashlib import sha256
import json

from gateway.conversation_store import ConversationStore
from gateway.task_instruction_display import user_message_for_frontend
from src.history_reference import HistoryList, HistoryReference, HistorySearch
from src.message_provenance import is_synthetic_handoff


class HistoryUnavailable(ValueError):
    pass


class HistoryChanged(ValueError):
    pass


def visible_chat(store: ConversationStore, conversation_id: str, workspace: str) -> dict | None:
    meta = store.get_metadata(conversation_id, workspace=workspace)
    task = store.tasks.get(conversation_id)
    if (meta and meta.get("type") == "user_chat" and not meta.get("parent_id")
            and (task is None or task.workspace == workspace)):
        return meta
    return None


def _public_messages(store: ConversationStore, conversation_id: str) -> list[tuple[str, str]]:
    messages = []
    for row in store.get_messages(conversation_id):
        if not isinstance(row, dict):
            continue
        role, content = row.get("role"), row.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        if role == "user" and not is_synthetic_handoff(content, row.get("source")):
            content = user_message_for_frontend(content)["content"]
        elif role != "assistant" or row.get("tool_calls"):
            continue
        if content.strip():
            messages.append((role, content))
    return messages


def _anchor(conversation_id: str, index: int, role: str, content: str) -> str:
    encoded = json.dumps([conversation_id, index, role, content], ensure_ascii=True, separators=(",", ":")).encode()
    return "msg1:" + sha256(encoded).hexdigest()[:32]


def _recent_chats(store: ConversationStore, source: str | None, workspace: str) -> list[dict]:
    return [meta for meta in store.list_conversations(conv_type="user_chat")
            if meta["id"] != source and visible_chat(store, meta["id"], workspace)]


def list_history(store: ConversationStore, source: str, workspace: str, request: HistoryList) -> dict:
    chats = _recent_chats(store, source, workspace)
    if request.before is not None:
        previous = next((index for index, meta in enumerate(chats) if meta["id"] == request.before), None)
        if previous is None:
            raise HistoryChanged("The history page changed. List conversations again.")
        chats = chats[previous + 1:]
    page = chats[:request.limit]
    return {"chats": [{"conversation_id": meta["id"], "title": meta.get("title") or "", "updated_at": meta["updated_at"]}
                      for meta in page],
            "next_before": page[-1]["id"] if len(chats) > request.limit else None}


def _matching_multiline(text: str, query: str) -> str | None:
    """Match a literal line break and return an excerpt of the original text."""
    needle = query.strip().replace("\r\n", "\n").casefold()
    if not needle:
        return None
    folded = text.replace("\r\n", "\n").casefold()
    start = folded.find(needle)
    if start < 0:
        return None
    end = start + len(needle)
    if len(folded) != len(text) or "\r\n" in text:
        start, end = _original_multiline_span(text, start, end)
    left = max(0, start - min(64, max(0, 320 - (end - start))))
    return text[left:left + 320]


def _original_multiline_span(text: str, folded_start: int, folded_end: int) -> tuple[int, int]:
    """Translate a matched span without retaining an offset per character."""
    folded_offset = 0
    start = None
    for index, character in enumerate(text):
        if character == "\n" and index > 0 and text[index - 1] == "\r":
            continue
        crlf = character == "\r" and text[index + 1:index + 2] == "\n"
        folded_offset += 1 if crlf else len(character.casefold())
        if start is None and folded_offset > folded_start:
            start = index
        if start is not None and folded_offset >= folded_end:
            return start, index + (2 if crlf else 1)
    raise ValueError("The matching span is outside the original message.")


def _matching_line(text: str, query: str) -> str | None:
    if "\n" in query:
        return _matching_multiline(text, query)
    for line in text.splitlines():
        folded = line.casefold()
        start = folded.find(query)
        if start < 0:
            continue
        if len(folded) != len(line):
            position = 0
            for index, character in enumerate(line):
                position += len(character.casefold())
                if position > start:
                    start = index
                    break
        left = max(0, start - min(64, max(0, 320 - len(query))))
        return line[left:left + 320]
    return None


def search_history(store: ConversationStore, source: str | None, workspace: str, request: HistorySearch) -> dict:
    query = request.query.strip().casefold()
    hits = []
    if query:
        chats = _recent_chats(store, source, workspace)
        for meta in chats:
            cid = meta["id"]
            messages = _public_messages(store, cid)
            for index, (role, text) in enumerate(messages):
                snippet = _matching_line(text, query)
                if snippet is None:
                    continue
                hits.append({"conversation_id": cid, "index": index, "anchor": _anchor(cid, index, role, text),
                             "title": meta.get("title") or "", "role": role, "snippet": snippet})
                if len(hits) >= request.limit:
                    return {"matches": hits}
    return {"matches": hits}


def read_history(store: ConversationStore, source: str | None, workspace: str, reference: HistoryReference,
                 transcripts: dict[str, list[tuple[str, str]]]) -> dict:
    cid = reference.conversation_id
    meta = visible_chat(store, cid, workspace) if cid != source else None
    if not meta:
        raise HistoryUnavailable("The saved conversation is unavailable.")
    if cid not in transcripts:
        transcripts[cid] = _public_messages(store, cid)
    messages = transcripts[cid]
    if reference.index >= len(messages):
        raise HistoryChanged("The exact message changed. Search for a new reference.")
    role, text = messages[reference.index]
    if reference.anchor != _anchor(cid, reference.index, role, text):
        raise HistoryChanged("The exact message changed. Search for a new reference.")
    if reference.offset > len(text):
        raise HistoryChanged("The offset is beyond this exact message.")
    end = min(reference.offset + reference.max_chars, len(text))
    return {"conversation_id": cid, "index": reference.index, "anchor": reference.anchor, "role": role,
            "title": meta.get("title") or "",
            "text": text[reference.offset:end], "offset": reference.offset, "total_chars": len(text),
            "next_offset": end if end < len(text) else None}
