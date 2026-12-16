"""
Guard: every rate-limited endpoint must receive the Starlette request as ``request``.

slowapi (0.1.9) locates the request by parameter NAME. If a route names its
Pydantic body ``request`` and the real ``Request`` something else, decoration
succeeds but every call fails at runtime with::

    parameter `request` must be an instance of starlette.requests.Request

That shipped once in the public prospect-audit routes and took all three
endpoints down. This is a static scan of the source, so it needs no app,
database or settings and cannot be affected by other tests.

Limits of a scan: it recognises a rate limit and a Request by how they are spelled.
The spellings it knows are the ones exercised in TestScanner at the bottom. Not
seen at all, so a wrong signature there would pass: the limiter applied as a plain
call (`limiter.limit(...)(fn)`, `add_api_route`), through `getattr`, through a
local wrapper function, or through a decorator object that was built in another
module, in a class body or by an annotated assignment. Rejected although correct:
`import fastapi as fa` with `fa.Request`, a Request subclass, a re-exported Request.
And any unrelated decorator called `.limit(...)` is taken for a rate limit.
tests/test_all_modules_import.py therefore repeats the signature check against the
functions slowapi itself recorded, which does not depend on spelling.
"""

import ast
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
SCANNED = ["api", "core", "services", "workers", "main.py"]

LIMIT_METHODS = {"limit", "shared_limit"}  # slowapi Limiter methods used as decorators
LIMIT_HELPERS = {"rate_limit"}  # core.rate_limit.rate_limit(...)
REQUEST_SOURCES = {"fastapi", "fastapi.requests", "starlette.requests"}
ROUTE_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "api_route", "websocket"}

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


def _source_files() -> list[Path]:
    files: list[Path] = []
    for entry in SCANNED:
        path = BACKEND_DIR / entry
        files.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
    return files


def _callee(node: ast.expr) -> ast.expr:
    """`@limiter.limit("5/minute")` -> the `limiter.limit` expression."""
    return node.func if isinstance(node, ast.Call) else node


class _Module:
    """What one source file tells us about rate limiting."""

    def __init__(self, path: Path):
        self.path = path
        self.tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        self.helper_names = set(LIMIT_HELPERS)  # names that mean rate_limit(...), incl. aliases
        self.request_names: set[str] = set()  # names bound to Starlette's Request class
        self.prebuilt: set[str] = set()  # e.g. `strict = limiter.limit("5/minute")`

        for node in ast.walk(self.tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    bound = alias.asname or alias.name
                    if alias.name in LIMIT_HELPERS:
                        self.helper_names.add(bound)
                    if alias.name == "Request" and node.module in REQUEST_SOURCES:
                        self.request_names.add(bound)
        for node in self.tree.body:
            if isinstance(node, ast.Assign) and self._is_limit_call(node.value):
                self.prebuilt.update(t.id for t in node.targets if isinstance(t, ast.Name))

    def _is_limit_call(self, node: ast.expr) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Attribute):
            return func.attr in LIMIT_METHODS or func.attr in self.helper_names
        return isinstance(func, ast.Name) and func.id in self.helper_names

    def is_limit_decorator(self, node: ast.expr) -> bool:
        if self._is_limit_call(node):
            return True
        return isinstance(node, ast.Name) and node.id in self.prebuilt

    def is_request_annotation(self, node: ast.expr | None) -> bool:
        if node is None:
            return False
        if isinstance(node, ast.Constant) and isinstance(node.value, str):  # request: "Request"
            node = ast.parse(node.value, mode="eval").body
        if isinstance(node, ast.Subscript) and ast.unparse(node.value).endswith("Annotated"):
            node = node.slice.elts[0] if isinstance(node.slice, ast.Tuple) else node.slice
        if isinstance(node, ast.Name):
            return node.id in self.request_names
        return ast.unparse(node) in {f"{source}.Request" for source in REQUEST_SOURCES}

    def rate_limited_functions(self) -> list[FunctionNode]:
        return [
            node
            for node in ast.walk(self.tree)
            if isinstance(node, FunctionNode) and any(self.is_limit_decorator(d) for d in node.decorator_list)
        ]


def _collect() -> list[tuple[str, _Module, FunctionNode]]:
    found = []
    for path in _source_files():
        module = _Module(path)
        for func in module.rate_limited_functions():
            found.append((f"{path.relative_to(BACKEND_DIR)}::{func.name}", module, func))
    return found


ENDPOINTS = _collect()
IDS = [label for label, _, _ in ENDPOINTS]


def test_scan_finds_rate_limited_endpoints():
    """The checks below must not pass vacuously if routes move or the decorator is renamed."""
    assert len(ENDPOINTS) >= 50, f"expected to find the rate-limited routes, found {len(ENDPOINTS)}"


@pytest.mark.parametrize(("label", "module", "func"), ENDPOINTS, ids=IDS)
def test_rate_limited_endpoint_takes_request_by_name(label, module, func):
    args = func.args.posonlyargs + func.args.args + func.args.kwonlyargs
    by_name = {a.arg: a.annotation for a in args}
    annotation = by_name.get("request")

    assert module.is_request_annotation(annotation), (
        f"{label} is rate limited but has no `request: Request` parameter "
        f"(found request: {ast.unparse(annotation) if annotation else None!r}). "
        "slowapi looks the request up by that exact name, so name the body something else, e.g. `payload`. "
        "slowapi 0.1.9 cannot rate limit WebSocket routes at all: it passes a `websocket` parameter "
        "at decoration time and then raises on every connection."
    )


@pytest.mark.parametrize(("label", "module", "func"), ENDPOINTS, ids=IDS)
def test_rate_limit_decorator_sits_below_route_decorator(label, module, func):
    """
    Decorators apply bottom-up. The limiter must wrap the function BEFORE the
    router registers it; if the limit decorator is listed above `@router.post`,
    FastAPI registers the unwrapped function and the limit silently never applies.
    """
    decorators = func.decorator_list
    route_positions = [
        i
        for i, d in enumerate(decorators)
        if isinstance(_callee(d), ast.Attribute) and _callee(d).attr in ROUTE_METHODS
    ]
    limit_positions = [i for i, d in enumerate(decorators) if module.is_limit_decorator(d)]

    if not route_positions:
        pytest.skip("not registered through a route decorator")

    assert max(route_positions) < min(limit_positions), (
        f"{label}: put the route decorator above the rate-limit decorator, otherwise the limit is not applied."
    )


# ---------------------------------------------------------------------------
# The scanner itself: spellings the codebase does not use today but could
# ---------------------------------------------------------------------------


def _scan(tmp_path: Path, source: str) -> tuple[_Module, list[FunctionNode]]:
    path = tmp_path / "probe.py"
    path.write_text(source, encoding="utf-8")
    module = _Module(path)
    return module, module.rate_limited_functions()


def _has_request(module: _Module, func: FunctionNode) -> bool:
    by_name = {a.arg: a.annotation for a in func.args.args + func.args.kwonlyargs}
    return module.is_request_annotation(by_name.get("request"))


class TestScanner:
    @pytest.mark.parametrize(
        "decorator_block",
        [
            'from core.rate_limit import limiter\n@limiter.limit("5/minute")',
            'from core.rate_limit import limiter as rl\n@rl.limit("5/minute")',
            'import core.rate_limit as crl\n@crl.limiter.limit("5/minute")',
            'from core.rate_limit import limiter\n@limiter.shared_limit("5/minute", scope="x")',
            'from core.rate_limit import rate_limit\n@rate_limit("5/minute")',
            'from core.rate_limit import rate_limit as throttle\n@throttle("5/minute")',
            'from core.rate_limit import limiter\nstrict = limiter.limit("5/minute")\n@strict',
        ],
    )
    def test_every_decorator_spelling_is_recognised(self, tmp_path, decorator_block):
        source = f"from fastapi import Request\n{decorator_block}\nasync def endpoint(request: Request): ...\n"

        _module, functions = _scan(tmp_path, source)

        assert [f.name for f in functions] == ["endpoint"]

    @pytest.mark.parametrize(
        "imports, parameter",
        [
            ("from fastapi import Request", "request: Request"),
            ("from starlette.requests import Request", "request: Request"),
            ("from fastapi import Request as HttpRequest", "request: HttpRequest"),
            ("import fastapi", "request: fastapi.Request"),
            ("from fastapi import Request", 'request: "Request"'),
            ("from typing import Annotated\nfrom fastapi import Request", "request: Annotated[Request, 'doc']"),
        ],
    )
    def test_valid_request_parameters_are_accepted(self, tmp_path, imports, parameter):
        source = f'{imports}\nfrom core.rate_limit import limiter\n@limiter.limit("5/minute")\nasync def endpoint({parameter}): ...\n'

        module, functions = _scan(tmp_path, source)

        assert _has_request(module, functions[0])

    @pytest.mark.parametrize(
        "imports, parameters",
        [
            # the original bug: the body took the name, the real Request was called `req`
            ("from fastapi import Request\nfrom pydantic import BaseModel", "request: BaseModel, req: Request"),
            ("from fastapi import Request", "req: Request"),
            ("from fastapi import Request", "request"),  # no annotation
            ("from fastapi import WebSocket", "websocket: WebSocket"),  # slowapi raises on every connection
            ("from requests import Request", "request: Request"),  # not Starlette's Request
        ],
    )
    def test_broken_signatures_are_rejected(self, tmp_path, imports, parameters):
        source = f'{imports}\nfrom core.rate_limit import limiter\n@limiter.limit("5/minute")\nasync def endpoint({parameters}): ...\n'

        module, functions = _scan(tmp_path, source)

        assert not _has_request(module, functions[0])
