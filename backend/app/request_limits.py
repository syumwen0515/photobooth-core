from collections.abc import Awaitable, Callable
from typing import Any

from starlette.responses import JSONResponse


class _RequestBodyTooLarge(Exception):
    pass


def _contains_size_error(error: BaseException) -> bool:
    if isinstance(error, _RequestBodyTooLarge):
        return True
    if isinstance(error, BaseExceptionGroup):
        return any(_contains_size_error(item) for item in error.exceptions)
    return False


class RequestBodyLimitMiddleware:
    def __init__(
        self,
        app: Callable[..., Awaitable[None]],
        *,
        default_limit: int,
        route_limits: dict[tuple[str, str], int],
    ) -> None:
        self.app = app
        self.default_limit = default_limit
        self.route_limits = route_limits

    async def __call__(self, scope: dict[str, Any], receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope["method"].upper()
        limit = self.route_limits.get((method, scope["path"]), self.default_limit)
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except ValueError:
                await JSONResponse(
                    {"detail": "無效的 Content-Length"},
                    status_code=400,
                )(scope, receive, send)
                return
            if declared_length < 0:
                await JSONResponse(
                    {"detail": "無效的 Content-Length"},
                    status_code=400,
                )(scope, receive, send)
                return
            if declared_length > limit:
                await JSONResponse(
                    {"detail": "請求內容超過大小限制"},
                    status_code=413,
                )(scope, receive, send)
                return

        received = 0
        response_started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _RequestBodyTooLarge
            return message

        async def tracking_send(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except BaseException as exc:
            if not _contains_size_error(exc):
                raise
            if response_started:
                raise
            await JSONResponse(
                {"detail": "請求內容超過大小限制"},
                status_code=413,
            )(scope, receive, send)
