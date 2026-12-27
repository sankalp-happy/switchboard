from pydantic import BaseModel, ConfigDict, Field
from typing import List, Optional, Dict, Any, Union


class _OpenAIModel(BaseModel):
    """
    Fields declared below are the ones SwitchBoard itself reads. Anything else is
    kept, not dropped, so it reaches the provider (or the caller) unchanged.
    """
    model_config = ConfigDict(extra="allow")


class ChatMessage(_OpenAIModel):
    role: str
    # Null on assistant messages that only call tools; a list for content parts.
    content: Union[str, List[Dict[str, Any]], None] = None
    # Raw dicts: vendors attach extra fields that must survive the round trip.
    tool_calls: Optional[List[Dict[str, Any]]] = None
    tool_call_id: Optional[str] = None


class ChatCompletionRequest(_OpenAIModel):
    model: str
    messages: List[ChatMessage]
    # No default: current Claude models reject any temperature below 1, so one the
    # caller did not ask for must not be invented here.
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    max_completion_tokens: Optional[int] = None
    n: Optional[int] = Field(default=None, ge=1, le=128)
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Union[str, Dict[str, Any], None] = None
    parallel_tool_calls: Optional[bool] = None
    stream: Optional[bool] = False
    stream_options: Optional[Dict[str, Any]] = None
    provider: Optional[str] = None


class Usage(_OpenAIModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChatChoice(_OpenAIModel):
    index: int
    message: ChatMessage
    finish_reason: Optional[str] = None


class ChatCompletionResponse(_OpenAIModel):
    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: List[ChatChoice]
    usage: Usage


class ProviderResult(BaseModel):
    """Wraps a provider response with metadata for the router."""
    response: ChatCompletionResponse
    provider: str = ""
    key_id: int = 0
    latency_ms: float = 0.0
    rate_limit_headers: Dict[str, str] = {}
