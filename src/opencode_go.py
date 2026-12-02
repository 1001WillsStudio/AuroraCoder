"""Connection details for the official OpenCode Go Chat Completions API."""

from uuid import uuid4


BASE_URL = "https://opencode.ai/inference/go/openai/v1"
MODELS_URL = "https://opencode.ai/inference/go/v1/models"
_GO_BASE_URLS = {
    BASE_URL,
    "https://opencode.ai/inference/go/v1",
    "https://opencode.ai/zen/go/v1",
}
_MODEL_REPLACEMENTS = {
    "deepseek-v4-flash": "deepseek-v4.1-flash",
    "glm-5.2": "glm-5.3",
    "grok-4.5": "grok-4.7",
}
_REASONING_MODELS = {"glm-5.3", "glm-5.3-flash"}
REASONING_EFFORTS = {"low", "high", "max"}


def is_go_url(base_url: str) -> bool:
    return base_url.strip().rstrip("/") in _GO_BASE_URLS


def chat_base_url(base_url: str) -> str:
    return BASE_URL if is_go_url(base_url) else base_url


def chat_model(base_url: str, model: str) -> str:
    return _MODEL_REPLACEMENTS.get(model, model) if is_go_url(base_url) else model


def supports_reasoning_effort(base_url: str, model: str) -> bool:
    return is_go_url(base_url) and model in _REASONING_MODELS


def chat_headers(base_url: str, session_id: str | None = None) -> dict[str, str]:
    if not is_go_url(base_url):
        return {}
    return {
        "User-Agent": "AuroraCoder",
        "x-opencode-session": session_id or uuid4().hex,
    }
