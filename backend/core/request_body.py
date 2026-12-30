# backend/core/request_body.py
"""
How large a request's body may be (BUG-362, 2026-12-24).

Nothing bounded it: every route read what a client sent, whole, before the rate limit of the route and
before the sign-in were looked at. BodyLimitMiddleware refuses a body that is larger than its route takes
(413): MAX_BODY_BYTES, or what the route says with @body_limit.

A form needs more than that (2026-12-29). Its parsers take their time for each field and for each byte of a part's
headers, and FastAPI goes through all the fields once for each one the route does not know: 57 KB of short fields
kept the process busy for 17 seconds, without a sign-in. So a form has MAX_FORM_BYTES for all of that, and only what
its parts hold (an uploaded image) goes by the route's limit.

FastAPI goes through the parameters of the address and through the headers in the same way, once for each name it does
not know: 15 KB of parameters took over a second. A request has MAX_NAMES of each at most (414, 431).
"""

import asyncio
import re
from collections.abc import Callable
from typing import NamedTuple, TypeVar

from fastapi import HTTPException, Request, status
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MIB = 1024 * 1024

# What a route takes unless it says otherwise.
MAX_BODY_BYTES = 1 * MIB

# What a form takes besides what its parts hold: names, headers, boundaries. The largest one of the application,
# market trends with a chart, comes to less than 2.5 KB with the longest file name there is.
MAX_FORM_BYTES = 4 * 1024

# How many parameters an address may have, and how many headers a request. No route takes a list in its address: a
# page's filters or Shopify's callbacks come to about ten. A common web server's own limit for headers is a hundred.
MAX_NAMES = 200

# What browsers and every common client send with a form that has files in it.
_MULTIPART = re.compile(rb"multipart/form-data; ?boundary=(\"?)([\w'()+,./:=?-]{1,70})\1", re.IGNORECASE)

Endpoint = TypeVar("Endpoint", bound=Callable)


class _Limit(NamedTuple):
    max_bytes: int
    too_large: str


def _limit(max_bytes: int, too_large: str | None = None) -> _Limit:
    text = f"This request is too large: {max_bytes // MIB} MB is the most that can be sent here."
    return _Limit(max_bytes, too_large or text)


_DEFAULT = _limit(MAX_BODY_BYTES)
_FORM = _limit(MAX_FORM_BYTES, "This form is too large or has too many fields.")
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


def _header(scope: Scope, name: bytes) -> bytes:
    """The first header of this name, which is the one the framework takes, or nothing."""
    return next((value for key, value in scope["headers"] if key.lower() == name), b"")


def _declared_size(scope: Scope) -> int:
    """The Content-Length, or 0 without one that is a number: what arrives is counted all the same."""
    try:
        return int(_header(scope, b"content-length"))
    except ValueError:
        return 0


def _too_many_names(scope: Scope) -> HTTPException | None:
    """Why a request with this address and these headers is refused, or None."""
    if scope.get("query_string", b"").count(b"&") >= MAX_NAMES:
        return HTTPException(
            status.HTTP_414_URI_TOO_LONG, f"This address has too many parameters: {MAX_NAMES} is the most."
        )
    if len(scope["headers"]) > MAX_NAMES:
        return HTTPException(
            status.HTTP_431_REQUEST_HEADER_FIELDS_TOO_LARGE,
            f"This request has too many headers: {MAX_NAMES} is the most.",
        )
    return None


class _FormParts:
    """
    Counts what a multipart form has besides the contents of its parts.

    A part begins with a line that holds the boundary, then come its headers up to an empty line, then its contents
    up to the next such line. All that is not so is counted to its end: something before the first part or after the
    last one, a boundary with other text behind it. The parser goes through that byte by byte, too.
    """

    def __init__(self, boundary: bytes) -> None:
        self._line = b"--" + boundary
        self._begun = False
        self._in_contents = False
        self._unread = b""
        self._counted = 0

    def count(self, chunk: bytes) -> int:
        """The bytes counted so far, with this next piece of the body."""
        if not self._begun:  # some clients begin with a line break, and the parser skips those before the first part
            form = chunk.lstrip(b"\r\n")
            self._counted += len(chunk) - len(form)
            chunk, self._begun = form, bool(form)
        data = self._unread + chunk
        while self._counted <= MAX_FORM_BYTES:
            if self._in_contents:
                start = data.find(b"\r\n" + self._line)
                if start < 0:
                    self._unread = data[-len(self._line) - 1 :]  # the next one may have begun
                    return self._counted
                data = data[start + 2 :]
            end = data.find(b"\r\n\r\n") if data.startswith(self._line + b"\r\n") else -1
            self._in_contents = end >= 0
            if not self._in_contents:
                self._unread = data
                return self._counted + len(data)
            self._counted += end
            data = data[end + 4 :]
        return self._counted


class BodyLimitMiddleware:
    """
    Refuses the body where a route reads it, with an HTTPException, which FastAPI passes on to the
    application's handler: the answer is that of every other refusal. A size declared over the limit is refused
    before anything is read. A body no route reads costs nothing and refuses nothing, and POST /auth/logout,
    which reads its body itself, signs out whatever is sent.

    A form that is not _MULTIPART may have MAX_FORM_BYTES in all. Every Content-Type that is not _MULTIPART loses its
    parameters: the framework parses them for whatever is sent to a form's route, long ones as slowly as a part's
    headers, and a boundary or a character set in an odd form could tell it something else than this reads. No route
    looks at them.

    A WebSocket's address goes through the same loop as every other one. Its messages are not limited here.

    It has to be the innermost middleware (the first one added): a middleware made of a dispatch function
    (BaseHTTPMiddleware) reads the body in a task group, which wraps what is raised in it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        refusal = None if scope["type"] == "lifespan" else _too_many_names(scope)
        if refusal and scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": status.WS_1008_POLICY_VIOLATION})  # before an accept: a 403
            return
        if refusal:
            # Deferred import: tests import the routes, and this with them, on stand-in modules.
            from core.exception_handlers import http_exception_handler

            answer = await http_exception_handler(Request(scope), refusal)
            await answer(scope, receive, send)
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_type = _header(scope, b"content-type")
        multipart = _MULTIPART.fullmatch(content_type)
        parts = _FormParts(multipart[2]) if multipart else None
        form_limit = _FORM if not multipart and b"form" in content_type.lower() else None
        if not multipart and b";" in content_type:
            scope["headers"] = [
                (name, value.partition(b";")[0] if name.lower() == b"content-type" else value)
                for name, value in scope["headers"]
            ]

        declared = _declared_size(scope)
        size = 0
        answered = False

        async def receive_up_to_the_limit() -> Message:
            nonlocal size
            if answered:  # a streaming answer listens for the client's leaving: nobody reads the body now
                return await receive()
            # Looked up here, not above: the router has found the route by now, and says so in the scope.
            limit: _Limit = form_limit or getattr(scope.get("endpoint"), _MARK, _DEFAULT)
            message = None
            if declared <= limit.max_bytes:
                message = await receive()
                body = message.get("body", b"")
                size += len(body)
                if size <= limit.max_bytes:
                    if not parts or parts.count(body) <= MAX_FORM_BYTES:
                        return message
                    limit = _FORM
            # A streaming answer listens a moment before it begins, and only for the client's leaving: let it begin.
            await asyncio.sleep(0)
            if answered:
                return message or await receive()
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, limit.too_large)

        async def send_and_note(message: Message) -> None:
            nonlocal answered
            answered = True
            await send(message)

        await self.app(scope, receive_up_to_the_limit, send_and_note)
