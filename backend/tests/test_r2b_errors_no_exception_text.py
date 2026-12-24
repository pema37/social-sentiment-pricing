"""
No 5xx answer of the API carries the text of the exception behind it (2026-12-11, auth-rv-2 = FE-R2-4).

Round 2 made the body of every HTTPException carry `detail` (core/exception_handlers.py), and
the frontend shows it (parseErrorMessage in frontend/lib/api/client.ts). Routes that raised a
5xx with detail=str(e) or f"...{e!s}" therefore put the exception's own text in front of
merchants: SQLAlchemy's statement and parameters on a failed product delete, the AI providers'
and SDKs' messages on the analysis routes. Those routes now log the exception
(logger.exception, on the server) and answer a fixed text that says what failed.

This file reads every module under backend/api/ as text (nothing is imported) and fails when an
HTTPException with a 5xx status, a number or status.HTTP_5xx_..., is built in an
`except ... as <name>:` block with a detail that uses <name>: directly, or through a variable
assigned from it in that block. The one use allowed is an attribute named public_message, a
fixed text the exception carries by design (autonomous_pipeline.py's 502 answers
e.public_message).

The streams under api/ (crisis and launch detection, market intelligence, market trends
visual, visual pricing) answer 200 and report a failure in an event of the stream
({"error": ...}); test_the_api_streams_send_no_exception_text holds the error events of every
module under api/ to the same rule (BUG-525). Until 2026-12-21 it read
market_trends_visual/router.py only. No module is left out: the four others were fixed before
the check was widened (crisis and launch detection and market intelligence on 2026-12-15, visual
pricing on 2026-12-16, BUG-499).
"""

from __future__ import annotations

import ast
import re
import textwrap
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
API = BACKEND / "api"
TRENDS_VISUAL_ROUTER = API / "v1" / "routes" / "market_trends_visual" / "router.py"

# An attribute that holds a fixed text by design: the one use of the exception allowed.
PUBLIC_ATTRIBUTES = frozenset({"public_message"})


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------


def _status(call: ast.Call) -> int | None:
    """The status code of an HTTPException(...) call when it is written out; None otherwise."""
    node = next((kw.value for kw in call.keywords if kw.arg == "status_code"), None)
    if node is None and call.args:
        node = call.args[0]
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return node.value
    name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""
    match = re.fullmatch(r"HTTP_(\d{3})(?:_\w+)?", name)
    return int(match.group(1)) if match else None


def _detail(call: ast.Call) -> ast.expr | None:
    """The detail of an HTTPException(status_code, detail=None, headers=None) call."""
    node = next((kw.value for kw in call.keywords if kw.arg == "detail"), None)
    if node is None and len(call.args) > 1:
        node = call.args[1]
    return node


def _uses(expression: ast.AST | None, names: set[str]) -> bool:
    """Whether `expression` reads one of `names`, other than through a public attribute."""
    if expression is None:
        return False
    pending = [expression]
    while pending:
        node = pending.pop()
        if (
            isinstance(node, ast.Attribute)
            and node.attr in PUBLIC_ATTRIBUTES
            and isinstance(node.value, ast.Name)
            and node.value.id in names
        ):
            continue
        if isinstance(node, ast.Name) and node.id in names:
            return True
        pending.extend(ast.iter_child_nodes(node))
    return False


def _block(handler: ast.ExceptHandler):
    """Every node of an except block, not those of functions or classes defined in it."""
    pending = list(handler.body)
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            pending.extend(ast.iter_child_nodes(node))


def _exception_names(handler: ast.ExceptHandler) -> set[str]:
    """The name the block gives the exception, and every variable it assigns from it."""
    names = {handler.name}
    grew = True
    while grew:
        grew = False
        for node in _block(handler):
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                targets, value = [node.target], node.value
            else:
                continue
            if not _uses(value, names):
                continue
            for target in targets:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name) and name.id not in names:
                        names.add(name.id)
                        grew = True
    return names


def _is_http_exception(call: ast.Call) -> bool:
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    return name.endswith("HTTPException")


def _handlers(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.name:
            yield node


def server_errors_with_exception_text(source: str, where: str = "<source>") -> list[str]:
    """`where:line` of each HTTPException with a 5xx status whose detail uses the caught exception."""
    found = []
    for handler in _handlers(ast.parse(source)):
        names = _exception_names(handler)
        for node in _block(handler):
            if not (isinstance(node, ast.Call) and _is_http_exception(node)):
                continue
            status = _status(node)
            if status is not None and 500 <= status <= 599 and _uses(_detail(node), names):
                found.append(f"{where}:{node.lineno}: {status} detail={ast.unparse(_detail(node))}")
    return found


def stream_events_with_exception_text(source: str, where: str = "<source>") -> list[str]:
    """`where:line` of each value yielded in an except block that uses the caught exception."""
    found = []
    for handler in _handlers(ast.parse(source)):
        names = _exception_names(handler)
        for node in _block(handler):
            if isinstance(node, (ast.Yield, ast.YieldFrom)) and _uses(node.value, names):
                found.append(f"{where}:{node.lineno}: {ast.unparse(node)}")
    return found


def _api_modules() -> list[Path]:
    return sorted(path for path in API.rglob("*.py") if "__pycache__" not in path.parts)


# ---------------------------------------------------------------------------
# The API
# ---------------------------------------------------------------------------


def test_no_server_error_of_the_api_carries_the_exception_text():
    found = []
    for path in _api_modules():
        found += server_errors_with_exception_text(path.read_text(encoding="utf-8"), str(path.relative_to(BACKEND)))

    assert found == [], (
        "5xx answers whose detail carries the caught exception's text (log it with logger.exception "
        "and answer a fixed text):\n" + "\n".join(found)
    )


def test_the_check_reads_the_routes():
    """The check above found the API's modules and the 5xx answers they raise from except blocks."""
    modules = _api_modules()
    raised = 0
    for path in modules:
        for handler in _handlers(ast.parse(path.read_text(encoding="utf-8"))):
            raised += sum(
                1
                for node in _block(handler)
                if isinstance(node, ast.Call) and _is_http_exception(node) and (_status(node) or 0) >= 500
            )
    assert len(modules) > 50
    assert raised >= 20


# The streams BUG-525 named: the check must read them (a move would otherwise drop one unseen).
KNOWN_STREAMS = frozenset(
    {
        "api/v1/routes/crisis_detection.py",
        "api/v1/routes/launch_detection.py",
        "api/v1/routes/market_intelligence.py",
        str(TRENDS_VISUAL_ROUTER.relative_to(BACKEND)),
        "api/v1/routes/visual_pricing.py",
    }
)


def test_the_api_streams_send_no_exception_text():
    """Every module under api/ (tests/test_streams_send_no_exception_text.py also reads services/)."""
    modules = {str(path.relative_to(BACKEND)): path for path in _api_modules()}
    assert KNOWN_STREAMS <= modules.keys(), sorted(KNOWN_STREAMS - modules.keys())

    found = []
    for name, path in modules.items():
        found += stream_events_with_exception_text(path.read_text(encoding="utf-8"), name)

    assert found == [], "stream error events that carry the exception's text:\n" + "\n".join(found)


# ---------------------------------------------------------------------------
# The check itself
# ---------------------------------------------------------------------------


def _wrapped(body: str) -> str:
    """`body` as the except block of a route."""
    return "async def route():\n    try:\n        await work()\n" + textwrap.indent(textwrap.dedent(body), "    ")


@pytest.mark.parametrize(
    "block",
    [
        "except Exception as e:\n    raise HTTPException(status_code=500, detail=str(e)) from e\n",
        'except Exception as e:\n    raise HTTPException(500, f"Search failed: {e!s}")\n',
        'except Exception as exc:\n    raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"{exc}")\n',
        "except Exception as e:\n    raise fastapi.HTTPException(status_code=HTTP_503_SERVICE_UNAVAILABLE, detail=e.args[0])\n",
        'except ValueError as e:\n    message = f"Failed: {e}"\n    raise HTTPException(status_code=500, detail=message)\n',
        'except ValueError as e:\n    text = str(e)\n    body = {"message": text}\n    raise HTTPException(status_code=500, detail=body)\n',
        "except Exception as e:\n    if True:\n        raise HTTPException(status_code=500, detail=repr(e))\n",
    ],
    ids=["str", "f-string-positional", "status-constant", "imported-constant", "variable", "variable-chain", "nested"],
)
def test_the_check_finds_exception_text(block):
    assert len(server_errors_with_exception_text(_wrapped(block))) == 1


@pytest.mark.parametrize(
    "block",
    [
        'except Exception as e:\n    logger.exception("Search failed")\n    raise HTTPException(status_code=500, detail="Failed to search.") from e\n',
        "except Exception as e:\n    raise HTTPException(status_code=502, detail=e.public_message) from e\n",
        "except ValueError as e:\n    raise HTTPException(status_code=400, detail=str(e)) from e\n",
        "except ValueError as e:\n    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e\n",
        'except Exception:\n    raise HTTPException(status_code=500, detail="Failed.")\n',
        'except Exception as e:\n    logger.error(f"failed: {e}")\n    raise HTTPException(status_code=500, detail=GENERIC)\n',
        "except Exception as e:\n    raise HTTPException(status_code=code, detail=str(e))\n",
    ],
    ids=["fixed-text", "public-message", "400", "404-constant", "no-name", "logged-only", "unknown-status"],
)
def test_the_check_lets_fixed_texts_and_client_errors_pass(block):
    assert server_errors_with_exception_text(_wrapped(block)) == []


def test_the_stream_check_finds_an_error_event_with_exception_text():
    leaking = _wrapped("except Exception as e:\n    yield f\"data: {json.dumps({'error': str(e)})}\\n\\n\"\n")
    fixed = _wrapped("except Exception:\n    yield f\"data: {json.dumps({'error': FAILED})}\\n\\n\"\n")

    assert len(stream_events_with_exception_text(leaking)) == 1
    assert stream_events_with_exception_text(fixed) == []
