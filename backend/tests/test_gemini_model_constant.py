"""
One Gemini model name for the app: services.ai_generator.GEMINI_MODEL.

gemini-2.0-flash was shut down on 2026-06-01 and the app moved to gemini-3.6-flash. Every
module that sent or reported a model name had its own copy of it, so a model change meant
finding all of them. The modules below take the name from services.ai_generator and spell
none of their own. They are read as source (ast), so no module is imported, and the result
does not depend on which test files ran first.

schemas/agent_contracts/analyst.py keeps its own literal (the contracts do not import from
services/); it must stay equal to the shared constant.
"""

import ast
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]

# Modules that request or report a Gemini model.
USERS_OF_THE_SHARED_CONSTANT = [
    pytest.param("api/v1/routes/autonomous_pipeline.py", id="autonomous-health"),
    pytest.param("api/v1/routes/market_trends_visual/service.py", id="market-trends-visual-route-analyzer"),
    pytest.param("services/ai_trend_analysis/market_trends_visual.py", id="market-trends-visual-analyzer"),
    pytest.param("api/v1/routes/sentiment/analysis.py", id="sentiment-ai-status"),
]


def _source_tree(relative_path: str) -> ast.Module:
    return ast.parse((BACKEND / relative_path).read_text(encoding="utf-8"))


def _names_imported_from(tree: ast.Module, module: str) -> set[str]:
    return {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == module
        for alias in node.names
    }


@pytest.mark.parametrize("relative_path", USERS_OF_THE_SHARED_CONSTANT)
def test_takes_the_model_name_from_services_ai_generator(relative_path):
    assert "GEMINI_MODEL" in _names_imported_from(_source_tree(relative_path), "services.ai_generator")


@pytest.mark.parametrize("relative_path", USERS_OF_THE_SHARED_CONSTANT)
def test_spells_no_gemini_model_name_of_its_own(relative_path):
    tree = _source_tree(relative_path)
    model_names = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("gemini-")
    ]
    assigned = [
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign | ast.AnnAssign)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name) and target.id == "GEMINI_MODEL"
    ]
    assert (model_names, assigned) == ([], [])


def test_the_autonomous_orchestrator_leaves_the_model_to_services_ai_generator():
    """Its model calls go through generate_content_with_config (BUG-358), which sends GEMINI_MODEL."""
    tree = _source_tree("services/ai_trend_analysis/autonomous_orchestrator.py")

    model_names = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("gemini-")
    ]
    model_arguments = [node for node in ast.walk(tree) if isinstance(node, ast.keyword) and node.arg == "model"]
    assert (model_names, model_arguments) == ([], [])
    assert "generate_content_with_config" in ast.unparse(tree)


def test_the_agent_contract_literal_equals_the_shared_constant():
    from schemas.agent_contracts.analyst import GEMINI_MODEL as analyst_contract_model
    from schemas.agent_contracts.strategist import GEMINI_MODEL as strategist_contract_model
    from services.ai_generator import GEMINI_MODEL

    assert analyst_contract_model == strategist_contract_model == GEMINI_MODEL
