from providers.openai_compat import OpenAICompatProvider
from core.config import settings


class GoogleProvider(OpenAICompatProvider):
    name = "google"
    base_url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"

    def __init__(self, api_key: str | None = None):
        super().__init__(api_key or settings.GOOGLE_API_KEY)
