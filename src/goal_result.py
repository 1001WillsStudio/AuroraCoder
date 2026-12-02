"""Contracts for exact reads of verification results from earlier Goal chats."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


GoalResultTool = Literal["run_terminal_command", "terminal_job_status"]
MAX_GOAL_RESULTS = 24


class GoalResultList(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: GoalResultTool | None = None
    limit: int = Field(default=8, ge=1, le=MAX_GOAL_RESULTS, strict=True)


class GoalResultAnchor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=128)
    tool_call_id: str = Field(min_length=1, max_length=160)
    tool: GoalResultTool
    anchor: str = Field(pattern=r"^result1:[a-f0-9]{32}$")


class GoalResultRead(GoalResultAnchor):
    offset: int = Field(default=0, ge=0, strict=True)
    max_chars: int = Field(default=1800, ge=1, le=3000, strict=True)


GOAL_RESULT_REQUESTS = {
    "list_task_results": ("list", GoalResultList, "List saved terminal and verification result references from earlier chats of this Goal."),
    "read_original_tool_result": ("read", GoalResultRead,
                                  "Read one exact saved result from list_task_results. Copy its reference fields and use next_offset for more."),
}

GOAL_RESULT_SCHEMAS = [
    {"type": "function", "function": {"name": name, "description": description, "parameters": model.model_json_schema()}}
    for name, (_, model, description) in GOAL_RESULT_REQUESTS.items()
]
