"""
The container's worker runs without gossip and mingle, and the documented commands are the ones
the container runs (2026-12-23).

With kombu 5.6, a worker whose Redis restarts while its jobs run can die inside mingle, the step in
which a worker that (re)connects asks the other workers what they do: its process stays alive and
takes no job again, as on staging from 2026-09-05. docker-compose.yml and the docstring of
workers/celery_app.py had --without-gossip --without-mingle since March; start.sh, which is what
the container runs, had not: the docstring showed commands that nothing ran.

Since step worker-b start.sh starts workers/supervisor.py, and that starts the two: the commands are its
COMMANDS. (tests/test_start_script.py runs start.sh.)

Read as text, nothing is started.
"""

import ast
import re
import shlex
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
START_SH = BACKEND / "start.sh"
SUPERVISOR = BACKEND / "workers" / "supervisor.py"
CELERY_APP = BACKEND / "workers" / "celery_app.py"


def celery_commands(text: str) -> dict[str, list[str]]:
    """The words of the "celery ... worker" and "celery ... beat" commands in a script or a docstring."""
    found = {}
    for line in re.sub(r"\\\n", " ", text).splitlines():
        if not line.lstrip().startswith("celery -A "):
            continue
        words = [word for word in shlex.split(line) if word != "&"]
        role = words[3]
        assert role not in found, f"two commands start a {role}"
        found[role] = words
    return found


def container_commands() -> dict[str, list[str]]:
    """The commands the supervisor starts."""
    for node in ast.parse(SUPERVISOR.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "COMMANDS":
            return ast.literal_eval(node.value)
    raise AssertionError("workers/supervisor.py has no COMMANDS")


def test_the_commands_are_read_whole():
    script = 'echo "x"\n    celery -A workers.celery_app worker \\\n        --loglevel=info \\\n        -Q a,b \\\n        &\nPID=$!\n'

    assert celery_commands(script) == {
        "worker": ["celery", "-A", "workers.celery_app", "worker", "--loglevel=info", "-Q", "a,b"]
    }


def test_the_container_s_worker_runs_without_gossip_and_mingle():
    assert {"--without-gossip", "--without-mingle"} <= set(container_commands()["worker"])


def test_start_sh_leaves_both_to_the_supervisor():
    text = START_SH.read_text(encoding="utf-8")

    assert "python -m workers.supervisor &" in text
    assert celery_commands(text) == {}


def test_the_documented_commands_are_the_ones_the_container_runs():
    documented = celery_commands(ast.get_docstring(ast.parse(CELERY_APP.read_text(encoding="utf-8"))))

    assert documented == container_commands()
