"""
What a deploy prints when a variable is missing or the database cannot be reached holds no secret.

The two commands of start.sh that read the settings run here as they do there, each in a process of its own.
"""

import os
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
PASSWORD = "first%25half-secondhalf"  # a % sign, as it stands in an address


def _output(*command: str, **variables: str | None) -> tuple[int, str]:
    env = {**os.environ, **{name: value for name, value in variables.items() if value is not None}}
    for name in (name for name, value in variables.items() if value is None):
        env.pop(name, None)
    done = subprocess.run(
        [sys.executable, *command], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=120, check=False
    )
    return done.returncode, done.stdout + done.stderr


def test_a_password_with_a_percent_sign_reaches_the_database():
    """Alembic said "invalid interpolation syntax" and printed the whole address."""
    code, printed = _output(
        "-m", "alembic", "current", DATABASE_URL=f"postgresql://merchant:{PASSWORD}@127.0.0.1:1/shop?connect_timeout=5"
    )

    assert code != 0  # nothing listens there
    assert "OperationalError" in printed and "port 1" in printed
    assert "half" not in printed


def test_a_missing_variable_is_named_without_the_values_of_the_others():
    code, printed = _output(
        "-c", "import core.config", DATABASE_URL=None, JWT_SECRET_KEY="a-very-secret-key-of-some-length"
    )

    assert code != 0
    assert "DATABASE_URL" in printed and "Field required" in printed
    assert "input_value" not in printed and "secret-key" not in printed
