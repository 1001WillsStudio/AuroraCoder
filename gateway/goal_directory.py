"""Page workspace Goals without reading their conversation transcripts."""

import base64
import hashlib
import json
import re


_CURSOR = re.compile(r"[A-Za-z0-9_-]{1,512}\Z")


def _key(entry: dict) -> tuple[str, str]:
    return entry["updated_at"], entry["id"]


def _encode(scope: str, updated_at: str, goal_id: str) -> str:
    value = json.dumps([scope, updated_at, goal_id], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def page_goals(goals: list[dict], scope: tuple[str, ...], limit: int, cursor: str | None) -> dict:
    fingerprint = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    if cursor is not None:
        if not _CURSOR.fullmatch(cursor):
            raise ValueError("Invalid Goal cursor.")
        try:
            value = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
        except (UnicodeError, ValueError) as exc:
            raise ValueError("Invalid Goal cursor.") from exc
        if (not isinstance(value, list) or len(value) != 3 or any(not isinstance(field, str) for field in value)
                or value[0] != fingerprint or cursor != _encode(*value)):
            raise ValueError("The Goal cursor does not match these filters.")
        boundary = value[1], value[2]
        goals = [goal for goal in goals if _key(goal) < boundary]
    ordered = sorted(goals, key=_key, reverse=True)
    selected = ordered[:limit]
    return {"goals": selected, "next_cursor": _encode(fingerprint, *_key(selected[-1])) if len(ordered) > limit else None}
