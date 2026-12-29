# backend/core/request_body.py
"""
How large a request's body may be (BUG-362, 2026-12-24).

Nothing bounded it: every route read what a client sent, whole, before the rate limit of the route and
before the sign-in were looked at. BodyLimitMiddleware refuses a body that is larger than its route takes
(413): MAX_BODY_BYTES, or what the route says with @body_limit.
"""

from collections.abc import Callable
from typing import NamedTuple, TypeVar

from fastapi import HTTPException, status
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MIB = 1024 * 1024

# What a route takes unless it says otherwise.
MAX_BODY_BYTES = 1 * MIB

Endpoint = TypeVar("Endpoint", bound=Callable)


class _Limit(NamedTuple):
    max_bytes: int
    too_large: str


def _limit(max_bytes: int, too_large: str | None = None) -> _Limit:
    text = f"This request is too large: {max_bytes // MIB} MB is the most that can be sent here."
    return _Limit(max_bytes, too_large or text)


_DEFAULT = _limit(MAX_BODY_BYTES)
_MARK = "_body_limit"  # on a route's function


def body_limit(max_bytes: int, too_large: str | None = None) -> Callable[[Endpoint], Endpoint]:
    """
    Let a route take a body of up to `max_bytes` bytes, and refuse a larger one with the text `too_large`.
    Goes below the route's @router line. A mark on the function, so it moves and is renamed with the route.
    """

    def mark(endpoint: Endpoint) -> Endpoint:
        setattr(endpoint, _MARK, _limit(max_bytes, too_large))
        return endpoint

    return mark


def _declared_size(scope: Scope) -> int:
    """The Content-Length, or 0 without one that is a number: what arrives is counted all the same."""
    for name, value in scope["headers"]:
        if name.lower() == b"content-length":
            try:
                return int(value)
            except ValueError:
                return 0
    return 0


class BodyLimitMiddleware:
    """
    Refuses the body where a route reads it, with an HTTPException, which FastAPI passes on to the
    application's handler: the answer is that of every other refusal. A size declared over the limit is refused
    before anything is read. A body no route reads costs nothing and refuses nothing, and POST /auth/logout,
    which reads its body itself, signs out whatever is sent.

    It has to be the innermost middleware (the first one added): a middleware made of a dispatch function
    (BaseHTTPMiddleware) reads the body in a task group, which wraps what is raised in it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = _declared_size(scope)
        size = 0
        answered = False

        async def receive_up_to_the_limit() -> Message:
            nonlocal size
            if answered:  # a streaming answer listens for the client's leaving: nobody reads the body now
                return await receive()
            # Looked up here, not above: the router has found the route by now, and says so in the scope.
            limit: _Limit = getattr(scope.get("endpoint"), _MARK, _DEFAULT)
            if declared <= limit.max_bytes:
                message = await receive()
                size += len(message.get("body", b""))
                if size <= limit.max_bytes:
                    return message
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, limit.too_large)

        async def send_and_note(message: Message) -> None:
            nonlocal answered
            answered = True
            await send(message)

        await self.app(scope, receive_up_to_the_limit, send_and_note)
