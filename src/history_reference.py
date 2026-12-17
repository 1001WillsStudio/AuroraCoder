"""Shared contracts for bounded, exact reads of prior user conversations."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class HistoryList(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: int = Field(default=12, ge=1, le=30, strict=True)
    before: str | None = Field(default=None, max_length=128)


class HistorySearch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=250)
    limit: int = Field(default=8, ge=1, le=24, strict=True)
    match: Literal["exact", "keywords"] = "exact"


class HistoryAnchor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=128)
    index: int = Field(ge=0, strict=True)
    anchor: str = Field(pattern=r"^msg1:[a-f0-9]{32}$")


class HistoryPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=128)
    after: HistoryAnchor | None = None
    limit: int = Field(default=6, ge=1, le=10, strict=True)


class HistoryReference(HistoryAnchor):
    offset: int = Field(default=0, ge=0, strict=True)
    max_chars: int = Field(default=1800, ge=1, le=3000, strict=True)


class HistoryBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    references: list[HistoryReference] = Field(min_length=1, max_length=8)


HISTORY_REQUESTS = {
    "list_conversations": ("list", HistoryList, "List recent saved conversations with their IDs and titles."),
    "search_conversations": ("search", HistorySearch,
                             "Find exact phrases in earlier user chats or use match=keywords for separated terms. "
                             "Copy the conversation_id, index, and anchor from a hit."),
    "read_conversation_page": ("page", HistoryPage,
                               "Browse visible messages by conversation_id from list_conversations. "
                               "Use next_after as after for more, or read_conversation for an exact message."),
    "read_conversation": ("read", HistoryReference,
                          "Read the exact visible message from a search hit. Use its next_offset to read a longer message."),
    "read_conversation_batch": ("batch", HistoryBatch,
                                "Read up to eight exact message references in the supplied order, including different chats."),
}

HISTORY_SCHEMAS = [
    {"type": "function", "function": {"name": name, "description": description, "parameters": model.model_json_schema()}}
    for name, (_, model, description) in HISTORY_REQUESTS.items()
]
