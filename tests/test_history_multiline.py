"""Tests for multiline history search in gateway.history_sources."""

from gateway.conversation_store import ConversationStore
from gateway.history_sources import (
    _matching_line,
    _matching_multiline,
    read_history,
    search_history,
)
from src.history_reference import HistoryReference, HistorySearch


def _store_with(directory, text):
    store = ConversationStore(directory)
    cid = store.create_conversation()
    store.save_messages(cid, [{"role": "assistant", "content": text}])
    return store, cid


def test_multiline_lf_phrase_found_with_original_characters():
    text = "FAILED tests/test_widget.py::test_click\nError: boom\nassert 1 == 2"
    query = "failed tests/test_widget.py::test_click\nerror: boom"
    excerpt = _matching_multiline(text, query)
    assert excerpt is not None
    assert "Error: boom" in excerpt
    assert "\n" in excerpt
    assert len(excerpt) <= 320


def test_crlf_message_matches_lf_query_and_keeps_crlf():
    text = "Traceback (most recent call last):\r\n  File \"app.py\", line 3\r\nValueError: bad"
    query = "traceback (most recent call last):\n  file \"app.py\", line 3"
    excerpt = _matching_multiline(text, query)
    assert excerpt is not None
    assert "Traceback (most recent call last):\r\n" in excerpt
    assert excerpt.startswith("Traceback")


def test_casefold_offsets_survive_strasse():
    text = "Der Weg führt über die Straße\nnach Hause und weiter"
    query = "strasse\nnach hause"
    excerpt = _matching_multiline(text, query)
    assert excerpt is not None
    assert "Straße\nnach Hause" in excerpt


def test_multiline_query_does_not_join_nonadjacent_lines():
    text = "alpha first\nmiddle line\nalpha again\ngamma tail"
    query = "alpha first\ngamma tail"
    assert _matching_multiline(text, query) is None
    assert _matching_multiline(text, "alpha again\ngamma tail") is not None


def test_single_line_matching_unchanged():
    text = "plain line one\n  OSError: nope\nplain line three"
    assert _matching_line(text, "oserror: nope") == "  OSError: nope"
    assert _matching_line(text, "missing phrase") is None


def test_excerpt_is_at_most_320_characters():
    text = "x" * 500 + "\n" + "needle line\n" + "y" * 500
    query = "needle line"
    excerpt = _matching_multiline(text, query)
    assert excerpt is not None
    assert len(excerpt) <= 320
    assert "needle line" in excerpt


def test_search_and_read_round_trip_preserves_anchor(tmp_path):
    text = "Ran 12 tests in 3.4s\nFAILED (failures=2, errors=1)\nsome closing note"
    store, cid = _store_with(tmp_path, text)
    result = search_history(store, "other", "/workspace", HistorySearch(query="ran 12 tests in 3.4s\nFAILED (failures=2", limit=5))
    assert len(result["matches"]) == 1
    hit = result["matches"][0]
    assert hit["conversation_id"] == cid
    assert hit["index"] == 0
    assert hit["anchor"].startswith("msg1:")
    assert "FAILED (failures=2, errors=1)" in hit["snippet"]

    transcripts = {}
    reference = HistoryReference(conversation_id=hit["conversation_id"], index=hit["index"],
                                anchor=hit["anchor"], offset=0, max_chars=300)
    page = read_history(store, "other", "/workspace", reference, transcripts)
    assert page["anchor"] == hit["anchor"]
    assert "Ran 12 tests in 3.4s" in page["text"]
    assert page["total_chars"] == len(text)


def test_multiline_query_cannot_span_messages(tmp_path):
    store, cid = _store_with(tmp_path, "first message ending\n")
    store.save_messages(cid, [
        {"role": "assistant", "content": "first message ending"},
        {"role": "assistant", "content": "second message start"},
    ])
    result = search_history(store, "other", "/workspace",
                            HistorySearch(query="first message ending\nsecond message start", limit=5))
    assert result["matches"] == []


def test_excerpt_retains_full_original_hit_when_line_endings_expand():
    phrase = "BEGIN\r\n" + "one\r\n" * 52 + "end marker"
    excerpt = _matching_multiline("x" * 115 + "\r\n" + phrase, phrase.replace("\r\n", "\n"))
    assert phrase in excerpt and len(excerpt) <= 320
