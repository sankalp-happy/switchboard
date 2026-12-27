from providers.openai_compat import OpenAICompatProvider
from core.config import settings


class GroqProvider(OpenAICompatProvider):
    name = "groq"
    base_url = "https://api.groq.com/openai/v1/chat/completions"

    def __init__(self, api_key: str | None = None):
        super().__init__(api_key or settings.GROQ_API_KEY)
