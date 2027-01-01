"""
backend/start.sh prints nothing secret (fixed 2026-12-10).

What the container's start script prints goes to the deploy logs. Until 2026-12-10 its
second command was

    env | grep -E "^(PORT|DATABASE|REDIS|ENVIRONMENT)" | head -10

which printed DATABASE_URL and REDIS_URL, passwords included, on every deploy. The
script reports only whether each is set.

Read as text, nothing is run: no line of the script may print the environment (env,
printenv, export -p, declare -p, set with no arguments), trace commands with their values
(set -x), or expand a connection string or a credential anywhere but as the operand of a
[ -n ... ] / [ -z ... ] test or of a required-variable check given to the no-op command
(`: "${DATABASE_URL:?must be set}"`). The rules are checked against known good and bad lines
first, so a rule that stopped matching would show.

The container runs `sh start.sh` (Dockerfile CMD, railway.toml startCommand): the #!/bin/bash
line is not used, and on the Debian image sh is dash. So the script is checked for dash too
(2026-12-11; narrowed in round 2b, workers-r2-4). `dash -n` only parses: it stops on what dash
cannot parse (arrays, here-strings, the `function` keyword, process substitution), but bash's
commands and expansions ([[ ]], source, ${VAR//a/b}, ${VAR:0:4}, == in [ ], &>, echo -e, let,
$RANDOM, set -o pipefail) parse in dash and fail, or do something else, only when the line
runs. Those are found in the text (BASHISMS), with rules checked against known lines like the
ones above. Where dash is not installed the parse check falls back to sh, which on macOS is
bash and accepts all of it.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

START_SH = Path(__file__).resolve().parents[1] / "start.sh"

# Variables whose value is a secret: the connection strings, and any credential.
SECRET_NAME = r"(?:DATABASE\w*|REDIS\w*|\w*(?:PASSWORD|SECRET|TOKEN|_KEY)\w*)"

# Where a command starts: the line's start, after ; & | ( or a backquote, or in $( ... ).
COMMAND_START = r"(?:^|[;&|(`]|\$\()\s*"

PRINTS_VALUES = {
    "env or printenv prints the environment": re.compile(COMMAND_START + r"(?:env|printenv)\b(?!\s+\w+=)"),
    "export -p / declare -p / typeset -p print variables with their values": re.compile(
        COMMAND_START + r"(?:export|declare|typeset|readonly)\s+-\w*p"
    ),
    "set with no arguments prints every variable": re.compile(COMMAND_START + r"set\s*(?:$|[;&|)])"),
    "xtrace prints each command with its values expanded": re.compile(r"\bset\s+(?:-\w*x|-o\s+xtrace)|\bbash\s+-\w*x"),
}

SECRET_EXPANSION = re.compile(r"\$\{?!?" + SECRET_NAME + r"\b")
# The allowed uses of a secret: whether it is set,
IS_SET_TEST = re.compile(r'\[\s+-[nz]\s+"?\$\{?' + SECRET_NAME + r'\}?"?\s+\]')
# and a line that only requires it: the no-op command `:` given ${NAME:?message} checks. When
# the variable is unset or empty the shell stops with the message; otherwise its value goes to
# `:`, which ignores it. Nothing is printed either way (`echo "${NAME:?message}"` would print it).
REQUIRED_CHECKS_ONLY = re.compile(r'^\s*:(?:\s+"?\$\{' + SECRET_NAME + r':?\?[^}"]*\}"?)+\s*$')


# What dash, the container's sh, does not do as bash does, although `dash -n` accepts most of it
# (round 2b, 2026-12-11): each stops the script, or changes what a line does, when it runs.
BASHISMS = {
    "[[ ]] is bash's test: dash runs '[[' as a command, which is not found": re.compile(r"(?:^|[\s;&|(!])\[\[(?:\s|$)"),
    "source is bash's: dash only has '.'": re.compile(COMMAND_START + r"source\s"),
    "substring, replacement, case and indirect expansions are bash's: dash stops, 'Bad substitution'": re.compile(
        r"\$\{(?:!\w|\w+(?::(?![-=?+])|/|\^|,))"
    ),
    "== in [ ] or test is bash's: dash's test wants =": re.compile(r"(?:\[|\btest)\s[^\]]*\s==\s"),
    "&> and |& are bash's: dash runs 'cmd &> file' as 'cmd &' then '> file'": re.compile(r"&>|\|&"),
    "echo -e is bash's: dash's echo prints the -e": re.compile(COMMAND_START + r"echo\s+-[a-zA-Z]*e"),
    "let is bash's: not found in dash": re.compile(COMMAND_START + r"let\s"),
    "RANDOM, BASH* and PIPESTATUS are bash's variables: empty in dash": re.compile(
        r"\$\{?(?:RANDOM|BASH\w*|PIPESTATUS)\b"
    ),
    "pipefail: a dash without it (the one tested here) stops, 'Illegal option -o pipefail'": re.compile(
        r"\bpipefail\b"
    ),
    "arrays are bash's": re.compile(r"(?:^|[\s;&|])\w+=\("),
    "here-strings are bash's": re.compile(r"<<<"),
    "the function keyword is bash's: dash wants name() { ... }": re.compile(COMMAND_START + r"function\s"),
}


def code(line: str) -> str:
    """The line without its comment (a # at the start of the line or after a blank)."""
    if line.lstrip().startswith("#"):
        return ""
    return re.split(r"\s#", line, maxsplit=1)[0]


def bashisms(line: str) -> list[str]:
    """What in one line of the script only bash does, if anything."""
    text = code(line)
    return [reason for reason, rule in BASHISMS.items() if rule.search(text)]


def problems(line: str) -> list[str]:
    """What is wrong with one line of the script, if anything."""
    text = code(line)
    found = [reason for reason, rule in PRINTS_VALUES.items() if rule.search(text)]
    used = "" if REQUIRED_CHECKS_ONLY.match(text) else IS_SET_TEST.sub("", text)
    if SECRET_EXPANSION.search(used):
        found.append("a secret's value is used")
    return found


@pytest.mark.parametrize(
    "line",
    [
        'env | grep -E "^(PORT|DATABASE|REDIS|ENVIRONMENT)" | head -10',  # the line removed on 2026-12-10
        "printenv DATABASE_URL",
        'echo "$(env)"',
        "export -p",
        "declare -p",
        "set",
        "set -x",
        "set -euxo pipefail",
        "set -o xtrace",
        'echo "DATABASE_URL: $DATABASE_URL"',
        'echo "Redis at ${REDIS_URL}"',
        'echo "${DATABASE_URL:0:20}"',
        'curl -H "Authorization: Bearer $SHOPIFY_API_TOKEN" https://example.com',
        'echo "$ENCRYPTION_KEY"',
        'echo "${DATABASE_URL:?is not set}"',  # when it is set, this prints it
        ': "${DATABASE_URL:?must be set}" && echo "$DATABASE_URL"',
        ': "${REDIS_URL:?must be set}"; echo "$REDIS_URL"',
    ],
)
def test_the_rules_catch_a_line_that_prints_a_secret(line):
    assert problems(line)


@pytest.mark.parametrize(
    "line",
    [
        "set -e",
        "echo \"DATABASE_URL set: $([ -n \"$DATABASE_URL\" ] && echo 'yes' || echo 'NO')\"",
        'if [ -n "$REDIS_URL" ]; then',
        'if [ -z "$PORT" ]; then',
        'echo "PORT: ${PORT:-NOT SET}"',
        'echo "ENVIRONMENT: ${ENVIRONMENT:-NOT SET}"',
        "env PYTHONUNBUFFERED=1 celery -A workers.celery_app worker",
        "# env | grep DATABASE   (a comment)",
        'echo "Celery supervisor PID: $CELERY_SUPERVISOR_PID"',
        ': "${DATABASE_URL:?DATABASE_URL must be set}"',
        ': "${REDIS_URL:?}" "${JWT_SECRET_KEY:?must be set}"',
    ],
)
def test_the_rules_let_a_harmless_line_through(line):
    assert problems(line) == []


def test_no_line_of_start_sh_prints_a_secret():
    lines = START_SH.read_text(encoding="utf-8").splitlines()

    found = {number: problems(line) for number, line in enumerate(lines, start=1) if problems(line)}

    assert found == {}


def test_start_sh_still_reports_whether_the_connection_strings_are_set():
    text = START_SH.read_text(encoding="utf-8")

    assert "DATABASE_URL set:" in text
    assert "REDIS_URL set:" in text
    assert "uvicorn main:app" in text


@pytest.mark.parametrize(
    "line",
    [
        'if [[ -n "$REDIS_URL" ]]; then',
        "source ./env.sh",
        'echo "${PORT//0/1}"',
        'echo "${ENVIRONMENT:0:4}"',
        'echo "${ENVIRONMENT: -4}"',
        'echo "${ENVIRONMENT^^}"',
        'echo "${!NAME}"',
        'if [ "$ENVIRONMENT" == "production" ]; then',
        "celery -A workers.celery_app worker &> /dev/null &",
        'echo -e "a\\tb"',
        "let n=n+1",
        'echo "$RANDOM"',
        "set -o pipefail",
        "ports=(8000 8001)",
        'cat <<< "x"',
        "function start_worker {",
    ],
)
def test_the_rules_catch_a_line_only_bash_runs(line):
    assert bashisms(line)


@pytest.mark.parametrize(
    "line",
    [
        "set -e",
        'echo "PORT: ${PORT:-NOT SET}"',
        ': "${DATABASE_URL:?DATABASE_URL must be set}"',
        'if [ -n "$REDIS_URL" ]; then',
        'if [ "$ENVIRONMENT" = "production" ]; then',
        "celery -A workers.celery_app worker --loglevel=info > /dev/null 2>&1 &",
        "CELERY_WORKER_PID=$!",
        'cd /app && python -m alembic upgrade head || echo "WARNING: Migration failed"',
        ". ./env.sh",
        'echo "Count: $((1 + 1))"',
        'echo "Length: ${#PORT}"',
        'exec uvicorn main:app --host 0.0.0.0 --port "${PORT:-8000}"',
        "VERSION=$(python --version 2>&1)",
        '[ -z "$PORT" ] && PORT=8080',
        'echo "to stderr" >&2',
        'kill -0 "$CELERY_WORKER_PID" 2>/dev/null || true',
        "# source ./env.sh   (a comment)",
    ],
)
def test_the_rules_let_a_line_dash_runs_through(line):
    assert bashisms(line) == []


def test_no_line_of_start_sh_needs_bash():
    lines = START_SH.read_text(encoding="utf-8").splitlines()

    found = {number: bashisms(line) for number, line in enumerate(lines, start=1) if bashisms(line)}

    assert found == {}


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_start_sh_is_valid_bash():
    # -n: read the script and check its syntax, run nothing.
    checked = subprocess.run(["bash", "-n", str(START_SH)], capture_output=True, text=True, timeout=30)

    assert checked.returncode == 0, checked.stderr


# dash where installed (Debian, Ubuntu, macOS's /bin/dash): the container's sh
SH = shutil.which("dash") or shutil.which("sh")


@pytest.mark.skipif(SH is None, reason="needs sh")
def test_start_sh_is_valid_sh():
    """What the container runs it with (`sh start.sh`; dash on the Debian image) can parse it.

    Parsing only: dash -n stops on arrays, here-strings, the function keyword and process
    substitution, not on bash's commands and expansions (test_no_line_of_start_sh_needs_bash).
    """
    checked = subprocess.run([SH, "-n", str(START_SH)], capture_output=True, text=True, timeout=30)

    assert checked.returncode == 0, checked.stderr


# The script run for real (2026-12-23), as the container runs it, in a folder that takes the place of
# /app. Every command it starts is a stand-in that notes how it was called.


@pytest.fixture
def run(tmp_path):
    """run(**environment): the script's output, and the commands it started."""
    commands, calls = tmp_path / "bin", tmp_path / "calls"
    commands.mkdir()
    for name in ("python", "celery", "uvicorn", "sleep"):
        (commands / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{calls}"\n')
        (commands / name).chmod(0o755)
    script = tmp_path / "start.sh"
    script.write_text(START_SH.read_text(encoding="utf-8").replace("/app", str(tmp_path)), encoding="utf-8")

    def run(**environment):
        # The output ends when the last command that holds it has ended, those in the background included
        done = subprocess.run(
            [SH, "start.sh"],
            cwd=tmp_path,
            env={"PATH": f"{commands}:/usr/bin:/bin", **environment},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=50,
        )
        assert done.returncode == 0, done.stdout
        return done.stdout, calls.read_text().splitlines()

    return run


@pytest.mark.skipif(SH is None, reason="needs sh")
def test_the_container_runs_the_supervisor_next_to_the_api(run):
    # The supervisor starts the worker and beat (workers/supervisor.py). Started here as well, there
    # would be two of each, and beat would send every job twice.
    output, calls = run(REDIS_URL="redis://:s3cret@cache.internal:6379/0", PORT="8123")

    assert calls[:2] == ["python init_db.py", "python -m alembic upgrade head"]
    assert sorted(calls[2:]) == [
        "python -m workers.supervisor",
        "sleep 2",
        "uvicorn main:app --host 0.0.0.0 --port 8123 --workers 1 --timeout-graceful-shutdown 30 --log-level info",
    ]
    assert re.search(r"^Celery supervisor PID: \d+$", output, re.MULTILINE)
    assert "s3cret" not in output


@pytest.mark.skipif(SH is None, reason="needs sh")
def test_without_redis_the_api_runs_alone(run):
    output, calls = run(PORT="8123")

    assert [call.split()[0] for call in calls] == ["python", "python", "uvicorn"]
    assert calls[:2] == ["python init_db.py", "python -m alembic upgrade head"]
    assert "WARNING: REDIS_URL not set" in output


@pytest.mark.skipif(SH is None, reason="needs sh")
def test_the_api_starts_although_the_database_does_not_answer(run, tmp_path):
    (tmp_path / "bin" / "python").write_text(f'#!/bin/sh\necho "python $*" >> "{tmp_path / "calls"}"\nexit 1\n')

    output, calls = run(PORT="8123")

    # The check of the database, and the migrations, which it tries three times (BUG-1116)
    assert [call.split()[0] for call in calls] == ["python", *["python", "sleep"] * 2, "python", "uvicorn"]
    assert output.count("WARNING: ") == 6  # the check, each attempt, the migrations, no Redis


def test_docker_compose_sets_up_a_new_volume_and_starts_the_api_alone():
    """The worker and beat are services of their own there, so not the image's start.sh (BUG-994). The
    tables of an empty volume come from init_db.py: the migrations cannot make them (BUG-995)."""
    compose = START_SH.parents[1] / "docker-compose.yml"
    if not compose.exists():
        pytest.skip("only backend/ is here")
    backend = compose.read_text(encoding="utf-8").split("\n  backend:\n", 1)[1].split("\n  celery_worker:\n", 1)[0]

    [command] = re.findall(r'^    command: sh -c "(.+)"$', backend, re.MULTILINE)

    assert command.split(" && ") == [
        "python init_db.py",
        "python -m alembic upgrade head",
        "exec uvicorn main:app --host 0.0.0.0 --port 8000",
    ]


def test_docker_compose_takes_the_keys_from_backend_env():
    """That is where the documents put them. A line under `environment` wins, and is blank without the variable."""
    compose = START_SH.parents[1] / "docker-compose.yml"
    if not compose.exists():
        pytest.skip("only backend/ is here")
    text = compose.read_text(encoding="utf-8")

    assert text.count("    env_file:\n      - ./backend/.env\n") == 3  # the API, the worker and beat
    assert re.findall(r"^ +- \w+=\$.*$", text, re.MULTILINE) == []
