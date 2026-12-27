import json
import hashlib
import logging
from typing import Optional, Dict, Any, Tuple
from core.schemas import ChatCompletionRequest, ChatCompletionResponse
from core.config import settings
from google import genai
import numpy as np

# Since we use async, typical redis library needs to be aware or we use aioredis (now part of redis-py 4.2+)
import redis.asyncio as redis

logger = logging.getLogger("switchboard.cache")

class RedisCache:
    def __init__(self):
        self.redis_client = redis.from_url(settings.REDIS_URL, decode_responses=True)
        # Default TTL of 1 hour for MVP
        self.ttl = 3600
        
        # Initialize Google GenAI client for embeddings.
        # Without a key, genai.Client() raises on construction — and since this runs at
        # import time it would take the whole gateway down. Semantic caching is optional,
        # so degrade to "no cache" and keep serving requests instead.
        if settings.GOOGLE_API_KEY:
            self.genai_client = genai.Client(api_key=settings.GOOGLE_API_KEY)
        else:
            self.genai_client = None
            logger.warning("GOOGLE_API_KEY is not set; semantic cache disabled (requests still served).")
        self.embedding_model = "gemini-embedding-001"
# Increased threshold to 0.9 to avoid false positive matches between distinct semantic statements
        self.similarity_threshold = 0.9

    def _get_embedding(self, text: str) -> np.ndarray:
        """Helper to generate an embedding for the given text using Gemini."""
        # Callers already treat None as "skip the cache" on both the read and write paths.
        if self.genai_client is None:
            return None
        try:
            result = self.genai_client.models.embed_content(
                model=self.embedding_model,
                contents=text
            )
            # embeddings[0].values contains the list of floats
            return np.array(result.embeddings[0].values)
        except Exception as e:
            logger.error("Error generating embedding: %s", e)
            return None

    def _cache_text(self, request: ChatCompletionRequest) -> str:
        """
        The prompt as one string to embed, or "" when the request must bypass the cache.
        A tool call depends on state outside the prompt, and only text can be embedded.
        """
        if request.tools or request.model_extra.get("functions"):
            return ""
        if any(m.role == "tool" or m.tool_calls or not isinstance(m.content, str)
               for m in request.messages):
            return ""
        return " ".join(m.content for m in request.messages if m.content)

    def _scope(self, request: ChatCompletionRequest) -> Dict[str, Any]:
        """
        Everything besides the messages that can change the output. A cached entry
        only answers a request whose scope is identical: model, provider, and every
        parameter the caller set. Parameters are not listed by name, so a new one is
        never ignored by accident. The gateway resolves the default provider first.
        """
        return request.model_dump(
            mode="json", exclude={"messages", "stream"}, exclude_unset=True, exclude_none=True
        )

    def _generate_key(self, request: ChatCompletionRequest) -> str:
        """Exact-match hash of scope and messages, so identical requests share one entry."""
        messages = [m.model_dump(mode="json") for m in request.messages]
        combined = json.dumps([self._scope(request), messages], sort_keys=True)
        return f"nexus:cache:{hashlib.sha256(combined.encode()).hexdigest()}"

    async def get_cached_response(self, request: ChatCompletionRequest) -> Tuple[Optional[ChatCompletionResponse], float]:
        """Fetch a cached response if available using semantic caching, and return the highest similarity."""
        # 1. Combine messages into a single text for embedding
        messages_text = self._cache_text(request)
        if not messages_text:
            return None, -1.0
            
        request_embedding = self._get_embedding(messages_text)
        if request_embedding is None:
            return None, -1.0

        # 2. Fetch all keys in the cache
        # For a full production system, vector dbs (Redis Stack) or dedicated indices should be used.
        # This is an MVP implementation manually iterating over keys.
        keys = await self.redis_client.keys("nexus:cache:*")
        
        scope = self._scope(request)
        best_match = None
        highest_similarity = -1.0
        
        for key in keys:
            cached_data = await self.redis_client.get(key)
            if not cached_data:
                continue
                
            try:
                data_dict = json.loads(cached_data)

                # Entries written before scopes existed have none, so they never match.
                if data_dict.get("scope") != scope:
                    continue

                # Extract embedding and calculation similarity
                if "embedding" in data_dict:
                    cached_embedding = np.array(data_dict["embedding"])
                    
                    # Cosine similarity formula: dot(a, b) / (norm(a) * norm(b))
                    similarity = np.dot(request_embedding, cached_embedding) / (np.linalg.norm(request_embedding) * np.linalg.norm(cached_embedding))
                    
                    if similarity > highest_similarity:
                        highest_similarity = float(similarity)
                        best_match = data_dict
            except Exception as e:
                logger.warning("Error reading cache for key %s: %s", key, e)
                continue
                
        # 3. If the highest similarity exceeds the threshold, return the cached result
        if best_match and highest_similarity >= self.similarity_threshold:
            logger.debug("Cache hit! Semantic similarity: %.4f", highest_similarity)
            # The cached item is a specialized format containing "response", "embedding", and "scope"
            try:
                # We expect the payload stored inside the "response" key to map to ChatCompletionResponse
                if "response" in best_match:
                     return ChatCompletionResponse(**best_match["response"]), highest_similarity
            except Exception as e:
                 logger.warning("Failed to parse cached response: %s", e)
                 
        return None, highest_similarity

    async def set_cached_response(self, request: ChatCompletionRequest, response: ChatCompletionResponse):
        """Store a response in the cache along with its embedding."""
        
        messages_text = self._cache_text(request)
        if not messages_text:
            return

        request_embedding = self._get_embedding(messages_text)
        
        if request_embedding is None:
             logger.warning("Failed to generate embedding; bypassing cache storage.")
             return
             
        key = self._generate_key(request)
        
        # Package embedding together with response mapping for semantic retrieval
        cache_payload = {
            "embedding": request_embedding.tolist(), # list for JSON serialization
            "response": response.model_dump(exclude_unset=True),
            "scope": self._scope(request)
        }
        
        # Exclude unset to avoid bloated JSON
        await self.redis_client.setex(
            key,
            self.ttl,
            json.dumps(cache_payload)
        )
