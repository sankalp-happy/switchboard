"""One exception for every failure a /v1 caller sees, rendered in the OpenAI error shape."""

import uuid

import httpx
from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute

from core.request_log import redact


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


class OpenAIRoute(APIRoute):
    """Renders every failure, including the auth guard's and body validation, as OpenAI does."""
    param_names: dict[str, str] = {}  # what the endpoint calls a chat parameter, if not the same

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except GatewayError as e:
                error = e
                # Providers send other things than names too.
                if isinstance(param := error.error.get("param"), str):
                    error.error["param"] = self.param_names.get(param, param)
            except HTTPException as e:
                kind = "server_error" if e.status_code >= 500 else "invalid_request_error"
                error = GatewayError(e.status_code, str(e.detail), kind, dict(e.headers or {}))
            except RequestValidationError as e:
                problem = e.errors()[0]
                where = problem["loc"][1] if len(problem["loc"]) > 1 else None
                param = where if isinstance(where, str) else None
                error = GatewayError(400, f"{param or 'body'}: {problem['msg']}",
                                     "invalid_request_error", param=param)
            error.headers.setdefault("X-Request-ID", uuid.uuid4().hex)
            return error.response()

        return handle
