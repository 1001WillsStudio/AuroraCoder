"""Read only the saved user-visible transcript of top-level conversations."""

from __future__ import annotations

from collections import OrderedDict
from hashlib import sha256
import json
import re
from threading import Lock
from typing import TYPE_CHECKING

from gateway.task_instruction_display import user_message_for_frontend
from src.history_reference import HistoryBatch, HistoryList, HistoryPage, HistoryReference, HistorySearch
from src.message_provenance import is_synthetic_handoff

if TYPE_CHECKING:
    from gateway.conversation_store import ConversationStore


Transcript = tuple[tuple[str, str], ...]


class VisibleHistoryCache:
    """One bounded cache per store. Always recheck chat scope before consulting it."""

    def __init__(self, max_chats: int = 512, max_chars: int = 8_000_000):
        self.max_chats = max_chats
        self.max_chars = max_chars
        self._entries: OrderedDict[str, tuple[tuple, Transcript, int]] = OrderedDict()
        self._chars = 0
        self._lock = Lock()

    def read(self, store: ConversationStore, cid: str) -> Transcript:
        signature = store.messages_signature(cid)
        with self._lock:
            previous = self._entries.get(cid)
            if previous and previous[0] == signature:
                self._entries.move_to_end(cid)
                return previous[1]
            if previous:
                self._chars -= self._entries.pop(cid)[2]
        if signature is None:
            return ()
        signature, rows = store.read_messages_snapshot(cid)
        if signature is None:
            return ()
        projected = _public_messages(rows)
        size = sum(len(text) + 64 for _, text in projected)
        if size <= self.max_chars:
            with self._lock:
                if cid in self._entries:
                    self._chars -= self._entries.pop(cid)[2]
                self._entries[cid] = signature, projected, size
                self._chars += size
                while len(self._entries) > self.max_chats or self._chars > self.max_chars:
                    _, (_, _, evicted) = self._entries.popitem(last=False)
                    self._chars -= evicted
        return projected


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


def _public_messages(rows: list[dict]) -> Transcript:
    messages = []
    for row in rows:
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
    return tuple(messages)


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


_KEYWORDS = re.compile(r"[a-z0-9]+|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+", re.I)


def _keyword_patterns(query: str) -> list[re.Pattern]:
    """Match English words and Chinese terms independently of their order."""
    terms = dict.fromkeys(_KEYWORDS.findall(query))
    return [
        re.compile(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", re.I)
        if term.isascii() else re.compile(re.escape(term))
        for term in terms
    ]


def _keyword_snippet(text: str, patterns: list[re.Pattern]) -> str | None:
    first = len(text)
    for pattern in patterns:
        match = pattern.search(text)
        if not match:
            return None
        first = min(first, match.start())
    start = max(0, first - 64)
    return text[start:start + 320]


def search_history(store: ConversationStore, source: str | None, workspace: str, request: HistorySearch) -> dict:
    query = request.query.strip().casefold()
    # Pasted multiline diagnostics must continue to match one literal span.
    patterns = _keyword_patterns(query) if request.match == "keywords" and "\n" not in query else []
    hits = []
    if query:
        chats = _recent_chats(store, source, workspace)
        for meta in chats:
            cid = meta["id"]
            messages = store.visible_history.read(store, cid)
            for index, (role, text) in enumerate(messages):
                snippet = _keyword_snippet(text, patterns) if patterns else _matching_line(text, query)
                if snippet is None:
                    continue
                hits.append({"conversation_id": cid, "index": index, "anchor": _anchor(cid, index, role, text),
                             "title": meta.get("title") or "", "role": role, "snippet": snippet})
                if len(hits) >= request.limit:
                    return {"matches": hits}
    return {"matches": hits}


def read_history_page(store: ConversationStore, source: str, workspace: str, request: HistoryPage) -> dict:
    """Return a bounded page of visible messages with exact source anchors."""
    cid = request.conversation_id
    if cid == source or not visible_chat(store, cid, workspace):
        raise HistoryUnavailable("The saved conversation is unavailable.")
    messages = store.visible_history.read(store, cid)
    start = 0
    if request.after is not None:
        cursor = request.after
        if (cursor.conversation_id != cid or cursor.index >= len(messages)
                or cursor.anchor != _anchor(cid, cursor.index, *messages[cursor.index])):
            raise HistoryChanged("The previous message changed. Start again from the first page.")
        start = cursor.index + 1

    page = []
    end = min(start + request.limit, len(messages))
    for index in range(start, end):
        role, text = messages[index]
        page.append({"conversation_id": cid, "index": index, "anchor": _anchor(cid, index, role, text),
                     "role": role, "text": text[:600], "total_chars": len(text),
                     "next_offset": 600 if len(text) > 600 else None})
    next_after = None
    if end < len(messages):
        next_after = {key: page[-1][key] for key in ("conversation_id", "index", "anchor")}
    return {"messages": page, "next_after": next_after}


def read_history(store: ConversationStore, source: str | None, workspace: str, reference: HistoryReference,
                 transcripts: dict[str, Transcript] | None = None) -> dict:
    cid = reference.conversation_id
    meta = visible_chat(store, cid, workspace) if cid != source else None
    if not meta:
        raise HistoryUnavailable("The saved conversation is unavailable.")
    if transcripts is None:
        transcripts = {}
    if cid not in transcripts:
        transcripts[cid] = store.visible_history.read(store, cid)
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


def read_history_batch(store: ConversationStore, source: str, workspace: str, request: HistoryBatch) -> dict:
    transcripts = {}
    return {"messages": [read_history(store, source, workspace, reference, transcripts)
                         for reference in request.references]}
