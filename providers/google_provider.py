from typing import Dict

from providers.openai_compat import OpenAICompatProvider
from core.config import settings


class GoogleProvider(OpenAICompatProvider):
    name = "google"
    base_url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"

    def __init__(self, api_key: str | None = None):
        super().__init__(api_key or settings.GOOGLE_API_KEY)

    async def get_cost_per_token(self) -> Dict[str, float]:
        return {
            "input": 0.0,
            "output": 0.0,
        }
