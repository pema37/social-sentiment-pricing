# backend/core/routing.py

"""
Route classes shared by the routers (APIRouter(route_class=...)).
"""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute


class NoInputInErrorsRoute(APIRoute):
    """
    A route whose 422 names the field and the reason, not the input it refused.

    FastAPI's own answer repeats that input: the value of the field, or the whole body when a
    field is missing. For the routers whose requests hold a secret (a password, a token): main.py's own
    handler leaves the input out for every route since 2026-12-24 (BUG-362), these do not depend on it.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def without_input(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as refusal:
                errors = [{key: value for key, value in error.items() if key != "input"} for error in refusal.errors()]
            raise RequestValidationError(errors)

        return without_input
