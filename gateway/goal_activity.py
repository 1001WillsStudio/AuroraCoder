"""Classify and page the activity saved alongside a Goal record."""

import base64
import json
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from gateway.task_checklist import TaskChecklist


ActivityKind = Literal[
    "created", "scope_changed", "direction_queued", "direction_applied",
    "verification_changed", "handed_off", "paused", "resumed", "completed",
]
_RETENTION = 128
_CURSOR_FORMAT = re.compile(r"[A-Za-z0-9_-]{1,512}\Z")
_STATUS_KINDS = {"paused": "paused", "active": "resumed", "completed": "completed"}


class GoalActivityEvent(BaseModel):
    revision: int = Field(ge=1, strict=True)
    conversation_id: str
    kinds: list[ActivityKind] = Field(min_length=1)
    status: Literal["active", "paused", "completed"]
    criteria_count: int = Field(ge=0, strict=True)
    verified_count: int = Field(ge=0, strict=True)
    occurred_at: str | None = None


class GoalActivity(BaseModel):
    baseline_revision: int | None = Field(default=None, ge=1, strict=True)
    dropped: int = Field(default=0, ge=0, strict=True)
    events: list[GoalActivityEvent] = Field(default_factory=list, max_length=_RETENTION)


def _delivery_states(goal: "TaskChecklist") -> dict:
    return {entry.receipt if entry.receipt is not None else index: "applied" if entry.applied_to else "queued"
            for index, entry in enumerate(goal.steering_history)}


def _verified_evidence(goal: "TaskChecklist") -> dict:
    return {item.text: (item.evidence, goal.evidence_sources.get(item.text))
            for item in goal.progress.items if item.evidence}


def record_goal_activity(previous: "TaskChecklist | None", current: "TaskChecklist") -> GoalActivity:
    verified = _verified_evidence(current)
    if previous is None:
        kinds = ["created"]
    else:
        kinds = []
        if (previous.objective, previous.criteria) != (current.objective, current.criteria):
            kinds.append("scope_changed")
        before = _delivery_states(previous)
        changed = {state for key, state in _delivery_states(current).items() if before.get(key) != state}
        for state in ("queued", "applied"):
            if state in changed:
                kinds.append("direction_" + state)
        if _verified_evidence(previous) != verified:
            kinds.append("verification_changed")
        if current.conversation_id not in previous.conversation_ids:
            kinds.append("handed_off")
        if previous.status != current.status:
            kinds.append(_STATUS_KINDS[current.status])
        if not kinds:
            return previous.activity

    activity = current.activity if previous is None else previous.activity
    event = GoalActivityEvent(
        revision=current.revision, conversation_id=current.conversation_id, kinds=kinds, status=current.status,
        criteria_count=len(current.criteria), verified_count=len(verified),
        occurred_at=datetime.now(timezone.utc).isoformat(),
    )
    events = [*activity.events, event]
    return GoalActivity(
        baseline_revision=activity.baseline_revision or event.revision,
        dropped=activity.dropped + max(0, len(events) - _RETENTION),
        events=events[-_RETENTION:],
    )


def _encode_cursor(goal_id: str, snapshot: int, boundary: int) -> str:
    data = json.dumps([1, goal_id, snapshot, boundary], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _decode_cursor(goal: "TaskChecklist", cursor: str) -> tuple[int, int]:
    if not isinstance(cursor, str) or not _CURSOR_FORMAT.fullmatch(cursor):
        raise ValueError("Invalid Goal activity cursor.")
    try:
        data = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
    except (UnicodeError, ValueError) as exc:
        raise ValueError("Invalid Goal activity cursor.") from exc
    if (not isinstance(data, list) or len(data) != 4 or type(data[0]) is not int or data[0] != 1
            or data[1] != goal.id or type(data[2]) is not int or type(data[3]) is not int):
        raise ValueError("The activity cursor does not belong to this Goal.")

    _, goal_id, snapshot, boundary = data
    activity = goal.activity
    if (activity.baseline_revision is None or not activity.baseline_revision <= boundary <= snapshot <= goal.revision
            or not activity.events or cursor != _encode_cursor(goal_id, snapshot, boundary)):
        raise ValueError("Invalid Goal activity cursor.")
    if boundary >= activity.events[0].revision:
        if not any(event.revision == boundary for event in activity.events):
            raise ValueError("The activity cursor does not name an event boundary.")
    elif not activity.dropped:
        raise ValueError("The activity cursor does not name an event boundary.")
    return snapshot, boundary


def page_goal_activity(goal: "TaskChecklist", cursor: str | None, limit: int) -> dict:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Activity page size must be an integer from 1 to 100.")
    snapshot, boundary = (goal.revision, goal.revision + 1) if cursor is None else _decode_cursor(goal, cursor)
    events = [event for event in reversed(goal.activity.events) if event.revision < boundary]
    page = events[:limit]
    return {
        "goal_id": goal.id,
        "as_of_revision": snapshot,
        "events": [event.model_dump(mode="json") for event in page],
        "next_cursor": _encode_cursor(goal.id, snapshot, page[-1].revision) if len(events) > limit else None,
        "dropped": goal.activity.dropped,
    }
