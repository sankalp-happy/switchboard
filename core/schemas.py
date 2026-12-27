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
    model: str = Field(max_length=200)  # it is stored with every request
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
    provider: Optional[str] = Field(default=None, max_length=200)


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


class RouteTrace(BaseModel):
    """
    What happened to one request while it was routed. The router fills it in as it goes, so
    it is accurate even when the request fails or the client leaves mid-stream.
    """
    provider: Optional[str] = None
    provider_model: Optional[str] = None
    key_id: Optional[int] = None
    attempts: int = 0  # upstream calls made, across keys and providers
    # In OpenAI's shape. `prompt_tokens` includes what `prompt_tokens_details` breaks out:
    # `cached_tokens` read from the provider's prompt cache, `cache_write_tokens` put there.
    usage: Dict[str, Any] = {}


class RequestRecord(BaseModel):
    """One row of the request_log table. See core/database.py for the columns."""
    created_at: str
    request_id: str
    endpoint: str
    caller_id: str
    caller_name: str
    client_key_id: Optional[int] = None
    model: str
    provider: Optional[str] = None
    provider_model: Optional[str] = None
    key_id: Optional[int] = None
    status: str
    http_status: int
    stream: bool
    cache: str
    prompt_tokens: int = 0  # including the next two
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    completion_tokens: int = 0
    usage_estimated: bool = False
    latency_ms: float
    ttft_ms: Optional[float] = None
    attempts: int = 0
    error: Optional[str] = None
