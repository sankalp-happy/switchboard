"""One exception for every failure a /v1 caller sees, rendered in the OpenAI error shape."""

import httpx
from core.request_log import redact
from fastapi.responses import JSONResponse


class GatewayError(Exception):
    def __init__(self, status: int, message: str, type: str, headers: dict | None = None, **extra):
        super().__init__(message)
        self.status = status
        self.headers = headers or {}
        # Clients read error.message / error.type / error.param / error.code.
        self.error = {"message": message, "type": type, **extra}

    def response(self) -> JSONResponse:
        return JSONResponse({"error": self.error}, self.status, headers=self.headers)

    @classmethod
    def from_upstream(cls, response: httpx.Response) -> "GatewayError":
        """
        Pass on a provider's 4xx with its own message. Parameters are forwarded without
        checking them, so this is how a caller learns that the provider refused one.
        """
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, list) and body:  # Google wraps some errors in a list
            body = body[0]
        error = body.get("error") if isinstance(body, dict) else None
        if not isinstance(error, dict):
            error = {"message": response.text[:500] or f"Provider returned {response.status_code}"}
        # It may quote the key that was refused.
        message = redact(str(error.get("message") or ""))
        result = cls(response.status_code, message, "upstream_error")
        if retry_after := response.headers.get("retry-after"):
            result.headers["Retry-After"] = retry_after
        result.error |= error | {"message": message}
        return result
