"""
Every task name workers/celery_app.py routes or schedules is a task some worker module defines.

TASK_ROUTES routed "workers.tasks.sync_tasks.sync_all_integrations", which no module ever
defined (removed 2026-12-10). A route or a beat entry for a name nobody registers fails
silently: the route is never used, the beat entry sends messages no worker accepts.

Read from the source with ast, so nothing is imported: the decorators
@celery_app.task(...) / @app.task(...) / @shared_task(...) give each task's name
(name="..." or else module.function), and celery_app.py's TASK_ROUTES and beat_schedule
literals give the names in use. Since 2026-12-10 the beat entries
register_ie_beat_schedule() merges in at import are read too (IE_BEAT_SCHEDULE, in
workers/tasks/intelligence_tasks.py), and every module that defines a task must be in the
Celery app's include list: a worker registers no task of a module it does not import.

Since 2026-12-11 every product sync task must be routed to the "sync" queue, and the broker
URL must come from core.config's settings (BUG-008).
"""

import ast
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
CELERY_APP = BACKEND / "workers" / "celery_app.py"
TASKS_DIR = BACKEND / "workers" / "tasks"
INTELLIGENCE_TASKS = TASKS_DIR / "intelligence_tasks.py"


def _is_task_decorator(target: ast.expr) -> bool:
    return (isinstance(target, ast.Attribute) and target.attr == "task") or (
        isinstance(target, ast.Name) and target.id == "shared_task"
    )


def _task_names_by_module() -> dict[str, set[str]]:
    """The task names each module of workers/tasks defines, by module name (workers.tasks.<file>)."""
    by_module = {}
    for path in sorted(TASKS_DIR.glob("*.py")):
        names = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for decorator in node.decorator_list:
                call = decorator if isinstance(decorator, ast.Call) else None
                if not _is_task_decorator(call.func if call else decorator):
                    continue
                explicit = [
                    keyword.value.value
                    for keyword in (call.keywords if call else [])
                    if keyword.arg == "name" and isinstance(keyword.value, ast.Constant)
                ]
                names.add(explicit[0] if explicit else f"workers.tasks.{path.stem}.{node.name}")
        by_module[f"workers.tasks.{path.stem}"] = names
    return by_module


def _defined_task_names() -> set[str]:
    return set().union(*_task_names_by_module().values())


def _celery_app_tree() -> ast.Module:
    return ast.parse(CELERY_APP.read_text(encoding="utf-8"))


def _routed_task_names() -> set[str]:
    for node in ast.walk(_celery_app_tree()):
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "TASK_ROUTES" for target in node.targets
        ):
            return set(ast.literal_eval(node.value))
    raise AssertionError("TASK_ROUTES not found in workers/celery_app.py")


def _scheduled_task_names() -> set[str]:
    names = set()
    for node in ast.walk(_celery_app_tree()):
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Attribute) and target.attr == "beat_schedule" for target in node.targets
        ):
            for entry in ast.walk(node.value):
                if isinstance(entry, ast.Dict):
                    for key, value in zip(entry.keys, entry.values, strict=True):
                        if isinstance(key, ast.Constant) and key.value == "task" and isinstance(value, ast.Constant):
                            names.add(value.value)
    assert names, "no beat_schedule entries found in workers/celery_app.py"
    return names


def _ie_scheduled_task_names() -> set[str]:
    """The task names of IE_BEAT_SCHEDULE, which register_ie_beat_schedule() merges into the beat schedule."""
    for node in ast.parse(INTELLIGENCE_TASKS.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "IE_BEAT_SCHEDULE" for target in node.targets
        ):
            return {entry["task"] for entry in ast.literal_eval(node.value).values()}
    raise AssertionError("IE_BEAT_SCHEDULE not found in workers/tasks/intelligence_tasks.py")


def _included_modules() -> list[str]:
    """The include=[...] list of the Celery(...) call in workers/celery_app.py."""
    for node in ast.walk(_celery_app_tree()):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Celery":
            for keyword in node.keywords:
                if keyword.arg == "include":
                    return ast.literal_eval(keyword.value)
    raise AssertionError("no Celery(..., include=[...]) call in workers/celery_app.py")


def _calls(tree: ast.Module, function_name: str) -> bool:
    return any(
        isinstance(node, ast.Call) and getattr(node.func, "id", None) == function_name for node in ast.walk(tree)
    )


def test_the_task_name_reader_sees_the_tasks():
    names = _defined_task_names()

    assert "workers.tasks.sync_tasks.sync_integration_products" in names
    assert "ingestion.fetch_all_mentions" in names


def test_every_routed_task_is_defined():
    assert _routed_task_names() - _defined_task_names() == set()


def test_every_scheduled_task_is_defined():
    assert _scheduled_task_names() - _defined_task_names() == set()


def test_the_ie_schedule_reader_sees_the_entries():
    names = _ie_scheduled_task_names()

    assert "ie.weekly_calibration" in names
    assert len(names) >= 10


def test_the_ie_schedule_is_merged_into_the_beat_schedule():
    assert _calls(_celery_app_tree(), "register_ie_beat_schedule")


def test_every_ie_scheduled_task_is_defined():
    assert _ie_scheduled_task_names() - _defined_task_names() == set()


def test_every_module_that_defines_a_task_is_included():
    defining = {module for module, names in _task_names_by_module().items() if names}

    assert "workers.tasks.intelligence_tasks" in defining
    assert defining - set(_included_modules()) == set()


def test_every_included_module_exists():
    missing = [module for module in _included_modules() if not (BACKEND / (module.replace(".", "/") + ".py")).is_file()]

    assert missing == []


def _task_routes() -> dict[str, dict]:
    for node in ast.walk(_celery_app_tree()):
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "TASK_ROUTES" for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("TASK_ROUTES not found in workers/celery_app.py")


def test_every_product_sync_task_runs_on_the_sync_queue():
    """
    The orchestrator, the chunks and the chord's handlers all go to the "sync" queue. Since
    2026-12-11 the chord's errback only queues workers.tasks.sync_tasks.mark_sync_failed,
    which does the database work in a worker process.
    """
    sync_tasks = _task_names_by_module()["workers.tasks.sync_tasks"]
    routes = _task_routes()

    assert "workers.tasks.sync_tasks.mark_sync_failed" in sync_tasks
    assert {name: routes.get(name, {}).get("queue") for name in sync_tasks} == dict.fromkeys(sync_tasks, "sync")


def _getenv_names(tree: ast.Module) -> set[str]:
    """The variable names read with os.getenv(...) / os.environ.get(...) in `tree`."""
    names = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("getenv", "get")
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and (node.func.attr == "getenv" or getattr(node.func.value, "attr", None) == "environ")
        ):
            names.add(node.args[0].value)
    return names


def test_the_broker_url_comes_from_the_settings():
    """
    BUG-008 (2026-12-11): REDIS_URL is read through core.config's settings, as every other
    setting is (CLAUDE.md: no os.getenv outside core/config.py). With os.getenv the worker
    saw a different value than the API whenever the variable was empty (settings ignore an
    empty variable and use the default) or set only in backend/.env.
    """
    tree = _celery_app_tree()

    assert "REDIS_URL" not in _getenv_names(tree)
    assert any(
        isinstance(node, ast.Attribute) and node.attr == "REDIS_URL" and getattr(node.value, "id", None) == "settings"
        for node in ast.walk(tree)
    )


def test_the_time_limits_come_from_the_settings():
    """
    BUG-008 (2026-12-11): the three Celery limits are settings fields too (core/config.py,
    defaults in tests/test_config.py::TestCeleryLimits), so celery_app.py reads no
    environment variable at all.
    """
    tree = _celery_app_tree()
    read = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and getattr(node.value, "id", None) == "settings"
    }

    assert _getenv_names(tree) == set()
    assert {"CELERY_TASK_TIME_LIMIT", "CELERY_TASK_SOFT_TIME_LIMIT", "CELERY_VISIBILITY_TIMEOUT"} <= read
