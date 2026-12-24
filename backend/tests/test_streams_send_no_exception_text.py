"""
No event of a stream carries the text of a caught exception (BUG-499, BUG-525, BUG-607).

An exception's text can hold SQL, a host, a prompt or a provider's message. The events of the AI
streams reach the merchant's page as they are yielded, so an except block may yield a fixed text
only and logs the rest. tests/test_r2b_errors_no_exception_text.py holds the check, and runs it on
the 5xx answers of every route and on one router's streams; here it reads every value yielded in an
except block of api/ and services/, where all the streams' events are made.
"""

import ast
from pathlib import Path

from tests.test_r2b_errors_no_exception_text import BACKEND, stream_events_with_exception_text

# The name of the pipeline agent whose answer could not be read (AgentResponseError.agent), next to
# the error's public_message: one of the orchestrator's own words, never a provider's text.
ALLOWED = ("services/ai_trend_analysis/autonomous_orchestrator.py", "'failed_agent': e.agent")


def _modules() -> list[Path]:
    return sorted(
        path for top in ("api", "services") for path in (BACKEND / top).rglob("*.py") if "__pycache__" not in path.parts
    )


def test_no_stream_event_carries_the_exception_text():
    found = []
    for path in _modules():
        where = path.relative_to(BACKEND).as_posix()
        for event in stream_events_with_exception_text(path.read_text(encoding="utf-8"), where):
            if not (event.startswith(ALLOWED[0]) and ALLOWED[1] in event and "str(e)" not in event):
                found.append(event)

    assert found == [], "events that carry the exception's text:\n" + "\n".join(found)


def test_the_check_reads_the_streams():
    """It would pass on nothing at all: the modules of the known streams yield in an except block."""
    yielding = set()
    for path in _modules():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ExceptHandler) and any(
                isinstance(inner, ast.Yield | ast.YieldFrom) for inner in ast.walk(node)
            ):
                yielding.add(path.relative_to(BACKEND).as_posix())

    assert {
        "api/v1/routes/crisis_detection.py",
        "api/v1/routes/launch_detection.py",
        "api/v1/routes/market_intelligence.py",
        "api/v1/routes/market_trends_visual/router.py",
        "api/v1/routes/visual_pricing.py",
        "services/ai_trend_analysis/ai_clients.py",
        "services/ai_trend_analysis/autonomous_orchestrator.py",
    } <= yielding
