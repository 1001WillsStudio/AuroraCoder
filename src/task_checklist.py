"""The task checklist protocol shared by the gateway and the agent backend."""

import json
import os
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, Field, StringConstraints

from src.goal_result import GOAL_RESULT_REQUESTS, GOAL_RESULT_SCHEMAS
from src.history_reference import HISTORY_REQUESTS, HISTORY_SCHEMAS, HistoryAnchor

TaskText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)]
ItemText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=3000)]


class TaskItem(BaseModel):
    text: ItemText
    evidence: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] = ""


class TaskProgress(BaseModel):
    items: list[TaskItem] = Field(min_length=1, max_length=20)
    checkpoint: Note = ""
    blocker: Note = ""

    @property
    def verified(self) -> bool:
        return not self.blocker and all(item.evidence for item in self.items)


class TaskCriterionWithdrawal(BaseModel):
    criterion: ItemText
    subject: ItemText = Field(description="A name or phrase appearing verbatim in both the criterion and the user's withdrawal.")


class TaskCriteriaChange(BaseModel):
    quote: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)] = Field(
        description="The saved user's exact words explicitly changing or withdrawing acceptance requirements."
    )
    steering_index: int | None = Field(default=None, ge=0, description="Index of the saved direction. Defaults to the latest.")
    withdraw: list[TaskCriterionWithdrawal] = Field(default_factory=list, max_length=20)
    add: list[ItemText] = Field(default_factory=list, max_length=20, description="New criteria quoted verbatim in quote.")
    replace: bool = Field(default=False, description="Replace the full criteria set only for an explicit scope replacement.")
    objective: TaskText | None = Field(default=None, description="An explicitly replaced objective quoted verbatim in quote.")


class TaskCheckpointUpdate(BaseModel):
    items: list[TaskItem] = Field(
        default_factory=list, max_length=20, description="Checklist entries to add or update."
    )
    evidence_sources: dict[ItemText, HistoryAnchor] = Field(
        default_factory=dict, max_length=20,
        description="For evidence from a prior chat, map the exact item text to its conversation_id, index and anchor from a history read.",
    )
    checkpoint: Note | None = None
    blocker: Note | None = None
    replace_items: bool = Field(
        default=False, description="Deliberately replace the plan with the supplied entries. Keep every user criterion."
    )
    reopen_items: list[ItemText] = Field(
        default_factory=list, max_length=20, description="Labels whose saved evidence is invalid and must be cleared."
    )
    criteria_change: TaskCriteriaChange | None = None


class TaskEdit(BaseModel):
    objective: TaskText
    criteria: list[ItemText] = Field(default_factory=list, max_length=20)
    revision: int | None = None


class TaskResume(BaseModel):
    provider: str | None = None
    provider_id: str | None = None
    model: str | None = None

    @property
    def selected_provider(self) -> str | None:
        return self.provider_id or self.provider


class TaskStart(BaseModel):
    objective: TaskText
    items: list[ItemText] = Field(min_length=1, max_length=20)
    criteria: list[ItemText] = Field(
        default_factory=list, max_length=20,
        description="Every explicit user acceptance condition, quoted separately and verbatim from the task request.",
    )


class TaskReopen(BaseModel):
    revised_plan: TaskStart | None = None
    criteria_change: TaskCriteriaChange | None = None


class TaskRequestSlice(BaseModel):
    source: Literal["original", "latest", "steering"] = Field(
        default="original", description="Read the first request, latest direction, or an indexed direction."
    )
    index: int | None = Field(default=None, ge=0, description="Zero-based position for source=steering.")
    offset: int = Field(default=0, ge=0, description="Starting character, counted from zero.")
    max_chars: int = Field(default=3000, ge=1, le=3000)


START_TASK = "start_task"
RESUME_TASK = "resume_task"
CHECKPOINT_TOOL = "update_task_checklist"
READ_TASK_REQUEST = "read_task_request"
TASK_TOOL_NAMES = {START_TASK, RESUME_TASK, CHECKPOINT_TOOL, READ_TASK_REQUEST, *HISTORY_REQUESTS, *GOAL_RESULT_REQUESTS}
START_SCHEMA = {
    "type": "function",
    "function": {
        "name": START_TASK,
        "description": (
            "Record the objective and initial checklist for a multi-step or long-running task "
            "the user asked you to carry out. Decompose the user's request into a few verifiable "
            "outcomes and keep their acceptance conditions. Continue working after the checklist is saved."
        ),
        "parameters": TaskStart.model_json_schema(),
    },
}
RESUME_SCHEMA = {
    "type": "function",
    "function": {
        "name": RESUME_TASK,
        "description": (
            "Resume the saved task when the user asks to continue or steers ongoing work. "
            "Supply a revised plan only when the user explicitly changes the objective. "
            "Keep the saved checklist for an ordinary continuation. To remove or change acceptance "
            "criteria, include criteria_change with the exact words from the user's saved direction."
        ),
        "parameters": TaskReopen.model_json_schema(),
    },
}
CHECKPOINT_SCHEMA = {
    "type": "function",
    "function": {
        "name": CHECKPOINT_TOOL,
        "description": (
            "Save changed checklist entries and a checkpoint. Omitted entries and their evidence are kept. "
            "Keep user criteria verbatim and explicitly reopen an item if its prior evidence no longer applies. "
            "Use criteria_change only when the user explicitly changes acceptance requirements. Cite the exact saved direction. "
            "An item is pending until its evidence records an actual check and observed result. "
            "Save a short checkpoint after material progress and before any context handoff. "
            "Use blocker only when work needs external input or cannot progress."
        ),
        "parameters": TaskCheckpointUpdate.model_json_schema(),
    },
}
REQUEST_SCHEMA = {
    "type": "function",
    "function": {
        "name": READ_TASK_REQUEST,
        "description": "Read the original request or ordered user steering by character range.",
        "parameters": TaskRequestSlice.model_json_schema(),
    },
}


def _gateway_error(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, str) and detail:
        return detail[:400]
    if isinstance(detail, list):
        fields = []
        for issue in detail[:5]:
            if not isinstance(issue, dict):
                continue
            location, problem = issue.get("loc"), issue.get("type")
            if isinstance(location, list) and isinstance(problem, str):
                path = ".".join(str(part)[:70] for part in location[1:6]) or "arguments"
                fields.append(f"{path} ({problem[:70]})")
        if fields:
            return "Check these tool argument fields. " + ", ".join(fields)
    return f"HTTP {response.status_code}"


class AgentTaskTools:
    """Expose the task tools for the current turn and refresh state after each saved call."""

    def __init__(self, conversation_id: str, token: str, state: dict | None, *, accept_turn_inputs: bool = False,
                 require_goal_start: bool = False):
        self.conversation_id = conversation_id
        self.token = token
        self.state = state
        self.accept_turn_inputs = accept_turn_inputs
        self.require_goal_start = require_goal_start and accept_turn_inputs

    def take_turn_inputs(self, messages: list[dict], *, finishing: bool = False) -> bool:
        """Insert admitted user input at a completed model/tool exchange."""
        if not self.accept_turn_inputs or self.needs_goal_start:
            return False
        base = os.environ.get("GATEWAY_URL", "http://localhost:8081")
        url = f"{base}/internal/turn-inputs/{self.conversation_id}"
        headers = {"X-Task-Token": self.token}
        response = httpx.post(url, headers=headers, json={"finishing": finishing}, timeout=5, trust_env=False)
        response.raise_for_status()
        if not response.json()["pending"]:
            return False
        response = httpx.post(url, headers=headers, json={"messages": messages}, timeout=10, trust_env=False)
        response.raise_for_status()
        data = response.json()
        if data.get("task_state") is not None:
            self.state = data["task_state"]
        elif data["inputs"] and self.state and self.state["status"] == "conversation_handoff":
            self.state = None
        messages.extend(data["inputs"])
        return bool(data["inputs"])

    @property
    def active(self) -> bool:
        return self.state is not None and self.state["status"] == "active"

    @property
    def needs_goal_start(self) -> bool:
        return self.require_goal_start and not self.active

    def schemas(self) -> list[dict]:
        if self.needs_goal_start:
            return [START_SCHEMA]
        tools = list(HISTORY_SCHEMAS) if self.accept_turn_inputs else []
        if self.state is None or self.state.get("can_start_new_task"):
            return [START_SCHEMA, *tools]
        if not self.active and self.state["status"] != "paused":
            return tools
        tools.insert(0, CHECKPOINT_SCHEMA if self.active else RESUME_SCHEMA)
        if self.accept_turn_inputs and self.active and self.state.get("earlier_terminal_results"):
            tools.extend(GOAL_RESULT_SCHEMAS)
        if self.state.get("request_length") or self.state.get("latest_steering_length") or self.state.get("steering_count"):
            tools.append(REQUEST_SCHEMA)
        return tools

    def prompt(self) -> str:
        if self.needs_goal_start:
            return ("Start the explicitly requested Goal now with start_task. Copy the user's labelled acceptance "
                    "criteria in their original wording and order. Save this Goal before any work or evidence collection.")
        if self.state is None:
            return (
                "When the user requests an implementation or verification and supplies a labelled acceptance list, "
                "call start_task with that list before inspecting files or collecting evidence. "
                "When the user asks you to carry out a long-running task, a task likely to span context "
                "windows, or work with several distinct verifiable outcomes, call start_task early. "
                "Infer the objective and write the initial checklist yourself from the user's request. "
                "Put every explicit acceptance condition in criteria, quoted separately and verbatim. "
                "Keep each item tied to an outcome you can verify. Preserve explicit user constraints "
                "and keep the checklist as small as the work allows. Then proceed without waiting. "
                "For questions and small, self-contained requests, respond normally."
            )
        if self.active:
            instruction = (
                "Carry out the user's current task in the configured workspace. Respect the original "
                "request and the latest user direction. Continue from the first unverified item. "
                "Refine your checklist as you learn and use update_task_checklist to save progress "
                "before handing off context. Save the entries that changed and mark an item done only "
                "after observing concrete evidence. Once the objective and all items are "
                "verified, save the evidence and summarize. If work requires external input, record the blocker."
            )
        elif self.state["status"] == "paused":
            instruction = (
                "A task is paused. Call resume_task when the latest user message asks you to continue "
                "or provides direction for ongoing work. If the user asks a question or tells you to stop, "
                "respond without resuming the task. Use revised_plan only for an explicit change of goal."
            )
        elif self.state["status"] == "completed":
            instruction = "Use the completed task state as background for the user's current message."
            if self.state.get("can_start_new_task"):
                instruction += (
                    " If the user asks for a new, substantial task with distinct outcomes, call start_task"
                    " with a fresh objective and checklist. Quote its explicit acceptance conditions"
                    " separately and verbatim from the new request. Respond normally to questions, small"
                    " requests, or discussion of the completed work."
                )
        elif self.state["status"] == "conversation_handoff":
            instruction = "Continue from the conversation handoff and preserve the user's scope."
        else:
            instruction = "This is an earlier segment of a task. Use the saved state only as background."
        if self.state["status"] in {"active", "paused"}:
            if self.state.get("request_length"):
                instruction += " The original request is excerpted. Use read_task_request for omitted details."
            if self.state.get("latest_steering_length"):
                instruction += ' The latest steering is excerpted. Use read_task_request with source="latest".'
            if self.state.get("steering_count"):
                instruction += ' Recover earlier directions with read_task_request, source="steering" and a zero-based index.'
        if self.active and self.state.get("terminal_jobs"):
            instruction += (
                " Check relevant terminal_jobs with terminal_job_status. They were already started in this task."
            )
        if self.active and self.state.get("earlier_terminal_results"):
            instruction += " Use list_task_results to recover prior terminal evidence before repeating a check."
        return instruction + "\n\n" + json.dumps(self.state, ensure_ascii=False)

    def call(self, name: str, arguments: dict) -> str:
        if self.needs_goal_start and name != START_TASK:
            return "Save the user's explicit Goal with start_task before using other tools."
        url = os.environ.get("GATEWAY_URL", "http://localhost:8081")
        if name in HISTORY_REQUESTS or name in GOAL_RESULT_REQUESTS:
            result_lookup = name in GOAL_RESULT_REQUESTS
            area = "task-results" if result_lookup else "chat-history"
            description = "Goal result" if result_lookup else "conversation history"
            if not self.accept_turn_inputs or (result_lookup and not self.active):
                return f"{description.capitalize()} is unavailable for this turn."
            operation = (GOAL_RESULT_REQUESTS if result_lookup else HISTORY_REQUESTS)[name][0]
            response = httpx.post(
                f"{url}/internal/{area}/{self.conversation_id}/{operation}",
                headers={"X-Task-Token": self.token}, json=arguments, timeout=15, trust_env=False,
            )
            if response.is_error:
                return f"Error reading {description} ({response.status_code}). {_gateway_error(response)}"
            data_name = "Goal result" if result_lookup else "conversation data"
            return f"Saved {data_name} for reference only.\n" + json.dumps(response.json(), ensure_ascii=False)
        path = {
            START_TASK: "task-start",
            RESUME_TASK: "task-reopen",
            CHECKPOINT_TOOL: "task-checkpoint",
            READ_TASK_REQUEST: "task-request",
        }[name]
        response = httpx.post(
            f"{url}/internal/{path}/{self.conversation_id}",
            headers={"X-Task-Token": self.token},
            json=arguments,
            timeout=10,
            trust_env=False,
        )
        if response.is_error:
            return f"Task operation failed: {_gateway_error(response)}"
        result = response.json()
        if name == READ_TASK_REQUEST:
            text = result["text"]
            end = result["offset"] + len(text)
            source = {"latest": "Latest steering", "steering": "User steering"}.get(
                arguments.get("source"), "Original request",
            )
            output = f"{source} characters [{result['offset']}, {end}) of {result['total_chars']}.\n\n{text}"
            if result["next_offset"] is not None:
                output += f"\n\nRead from offset {result['next_offset']} to continue."
            return output
        self.state = result["task_state"]
        if name == START_TASK:
            self.require_goal_start = False
        return {
            START_TASK: "Task and checklist saved. Proceed with the first item.",
            RESUME_TASK: "Task resumed. Proceed with the first unverified item.",
            CHECKPOINT_TOOL: "Task checklist saved.",
        }[name]
