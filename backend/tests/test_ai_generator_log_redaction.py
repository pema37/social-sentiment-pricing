"""AIGeneratorService logs a provider failure by exception type and short status only, never the
provider's message: Gemini and OpenAI error text can echo the prompt or other request details.

error_summary is the public name of the same function, for modules that log a provider error
themselves (services/hybrid_sentiment_analyzer.py, BUG-475 follow-up of 2026-12-14)."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.ai_generator import GEMINI_MODEL, OPENAI_MODEL, AIGeneratorService, _error_summary, error_summary

SECRET = "SECRET-PROMPT-TEXT"


class _ProviderError(Exception):
    def __init__(self, message, code=None, status=None, status_code=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.status_code = status_code


def _service():
    svc = AIGeneratorService.__new__(AIGeneratorService)
    svc.gemini_client = MagicMock()
    svc._using_new_api = True
    svc.gemini_model_name = GEMINI_MODEL
    svc.openai_client = MagicMock()
    svc.openai_model = OPENAI_MODEL
    return svc


def test_error_summary_keeps_the_type_and_short_codes_but_not_the_message():
    summary = _error_summary(_ProviderError(f"model said: {SECRET}", code=404, status="NOT_FOUND"))

    assert summary == "_ProviderError(code=404, status=NOT_FOUND)"
    assert SECRET not in summary


def test_error_summary_ignores_long_empty_boolean_and_non_scalar_attributes():
    error = _ProviderError(SECRET, code="y" * 80, status={"detail": SECRET}, status_code=True)

    assert _error_summary(error) == "_ProviderError"
    assert _error_summary(ValueError(SECRET)) == "ValueError"


def test_the_public_name_is_the_same_function():
    """Added for other modules; the private name stays for the callers in ai_generator.py."""
    assert error_summary is _error_summary
    assert error_summary(_ProviderError(f"echo {SECRET}", status_code=400)) == "_ProviderError(status_code=400)"


async def test_a_failed_generation_logs_and_raises_without_the_providers_text(caplog):
    svc = _service()
    svc._call_gemini = AsyncMock(side_effect=_ProviderError(f"Gemini echoed {SECRET}", code=404, status="NOT_FOUND"))
    svc._call_openai = AsyncMock(side_effect=_ProviderError(f"OpenAI echoed {SECRET}", status_code=429))

    with caplog.at_level(logging.WARNING, logger="services.ai_generator"):
        with pytest.raises(ValueError) as raised:
            await svc._generate("system", f"user {SECRET}")

    assert SECRET not in caplog.text
    assert "_ProviderError(code=404, status=NOT_FOUND)" in caplog.text
    assert "_ProviderError(status_code=429)" in caplog.text
    assert SECRET not in str(raised.value)
    assert str(raised.value) == "All AI services failed: _ProviderError(status_code=429)"


async def test_a_gemini_failure_that_openai_recovers_logs_only_the_summary(caplog):
    svc = _service()
    svc._call_gemini = AsyncMock(side_effect=_ProviderError(f"echo {SECRET}", code=500))
    svc._call_openai = AsyncMock(return_value="fine")

    with caplog.at_level(logging.WARNING, logger="services.ai_generator"):
        assert await svc._generate("system", "user") == ("fine", "openai")

    assert SECRET not in caplog.text
    assert "_ProviderError(code=500)" in caplog.text
