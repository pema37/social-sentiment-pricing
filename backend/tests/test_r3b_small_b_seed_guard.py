"""
backend/scripts/seed_sentiment_data.py writes only to a local database, and its rows are marked
as made up (round 3b, step small-b, 2026-12-21).

The script fills social_mentions and sentiments with made-up posts for demos. Its rows carried no
mark, and it used whatever DATABASE_URL the settings give: run from backend/, whose .env names the
staging database, it would write made-up mentions there that nothing could tell from real ones.
Now:
  * it refuses to run unless DATABASE_URL names a PostgreSQL database on this machine: a host of
    localhost, 127.0.0.1 or ::1, and no query parameter that could send the connection elsewhere
    (host, hostaddr, service, dsn, ...). The refusal names no part of the URL. SQLite is refused
    too: it cannot hold the application's tables, and db/session.py cannot open one;
  * its rows carry the marks of BUG-541's clean-up: source_id starts with "mock_", raw_data has
    "mock": true, and the mention's and its sentiment's url start with
    "https://reddit.com/r/test/comments/mock_";
  * importing it touches no database (the guard is importable on its own).

The script is never run here: the guard is called with made-up URLs, and the function that builds
one mention and its sentiment is called with a stand-in product (it builds objects, nothing more).
"""

import ast
import importlib.util
import random
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from psycopg2.extensions import make_dsn, parse_dsn
from sqlalchemy.engine import make_url

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "seed_sentiment_data.py"

MOCK_URL_PREFIX = "https://reddit.com/r/test/comments/mock_"


class _RecordingModule(types.ModuleType):
    """Stands in for db.session: it has no names, and records each one asked of it (importing one fails)."""

    def __init__(self, name):
        super().__init__(name)
        self.asked: list[str] = []

    def __getattr__(self, name):
        if not name.startswith("__"):
            self.asked.append(name)
        raise AttributeError(name)


@pytest.fixture
def seed(monkeypatch):
    """The script, loaded from its file while db.session is a stand-in that records any use."""
    monkeypatch.setitem(sys.modules, "db.session", _RecordingModule("db.session"))
    spec = importlib.util.spec_from_file_location("r3b_small_b_seed_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------

LOCAL = [
    "postgresql://seed:pw@localhost:5432/ssp",
    "postgresql://seed:pw@LOCALHOST/ssp",
    "postgresql+asyncpg://seed:pw@127.0.0.1/ssp",
    "postgres://seed:pw@[::1]:5432/ssp",
    "postgresql://seed:pw@localhost/ssp?sslmode=disable",
    "postgresql://seed@localhost/ssp?connect_timeout=5&application_name=seed",
]

# The URL's host is this machine, but the query string sends the connection to another one: psycopg2
# gives libpq every parameter, in a text where a key is not escaped.
SENT_ELSEWHERE = [
    "postgresql://seed:pw@localhost/ssp?host=db.example.com",
    "postgresql://seed:pw@localhost/ssp?hostaddr=10.0.0.5",
    "postgresql://seed:pw@localhost/ssp?service=staging",
    "postgresql://seed:pw@localhost/ssp?dsn=hostaddr%3D10.0.0.5",
    "postgresql://seed:pw@localhost/ssp?dsn=service%3Dstaging",
    "postgresql://seed:pw@localhost/ssp? hostaddr=10.0.0.5",
    "postgresql://seed:pw@localhost/ssp?sslmode%3Ddisable%20hostaddr=10.0.0.5",
]

NOT_LOCAL = [
    "postgresql://owner:pw@ep-quiet-sky-123456.us-east-2.aws.neon.tech/neondb?sslmode=require",
    "postgresql://seed:pw@db.example.com:5432/ssp",
    "postgresql://seed:pw@10.0.0.5/ssp",
    "postgresql://seed:pw@192.168.1.20/ssp",
    "postgresql://seed:pw@127.0.0.2/ssp",
    "postgresql://seed:pw@localhost.example.com/ssp",
    "postgresql://seed:pw@localhost@db.example.com/ssp",
    "postgresql://seed:pw@localhost/ssp?HOST=db.example.com",
    "postgresql:///ssp",
    "postgresql://seed@/ssp?host=/var/run/postgresql",
    "mysql://seed:pw@db.example.com/ssp",
    # On this machine, but not a database this application can use.
    "sqlite://",
    "sqlite:///./seed.db",
    "sqlite+aiosqlite:///:memory:",
    "mysql://seed:pw@localhost/ssp",
    "",
    "not a url",
    None,
    42,
]


def connects_to(url: str) -> dict:
    """What psycopg2 would give libpq for `url` (db/session.py's sync engine). Nothing is connected to."""
    parsed = make_url(url.replace("postgres://", "postgresql://", 1).replace("+asyncpg", "", 1))
    args, kwargs = parsed.get_dialect()().create_connect_args(parsed)
    return parse_dsn(make_dsn(*args, **kwargs))


@pytest.mark.parametrize("url", LOCAL)
def test_a_local_database_is_local(seed, url):
    assert seed.database_is_local(url) is True

    target = connects_to(url)
    assert target["host"].lower() in {"localhost", "127.0.0.1", "::1"}
    assert not {"hostaddr", "service"} & target.keys()


@pytest.mark.parametrize("url", SENT_ELSEWHERE)
def test_a_query_string_that_sends_the_connection_elsewhere_is_refused(seed, url):
    target = connects_to(url)
    assert target["host"] != "localhost" or {"hostaddr", "service"} & target.keys(), "the URL does what it says"

    assert seed.database_is_local(url) is False


@pytest.mark.parametrize("url", NOT_LOCAL)
def test_any_other_database_is_not(seed, url):
    assert seed.database_is_local(url) is False


def test_the_refusal_says_what_the_script_accepts(seed):
    """It offers nothing the script cannot use (it named SQLite, which passed the guard and then failed)."""
    assert "sqlite" not in seed.REFUSAL.lower()
    for accepted in ("PostgreSQL", "localhost", "127.0.0.1", "::1", "application_name", "connect_timeout", "sslmode"):
        assert accepted in seed.REFUSAL


STAGING_LIKE = "postgresql://seed_owner:pw-SECRET-41@db-staging-7f3a.example.com:6543/ssp_staging?sslmode=require"


def test_the_script_refuses_a_database_that_is_not_local(seed, mock_core_config, capsys):
    mock_core_config.settings.DATABASE_URL = STAGING_LIKE

    with pytest.raises(SystemExit) as refused:
        seed.require_local_database()

    message = str(refused.value.code)
    assert message == seed.REFUSAL
    printed = capsys.readouterr()
    for part in ("seed_owner", "SECRET", "db-staging-7f3a", "6543", "ssp_staging", "example.com"):
        assert part not in message and part not in printed.out and part not in printed.err


def test_the_script_goes_on_with_a_local_database(seed, mock_core_config):
    mock_core_config.settings.DATABASE_URL = "postgresql://seed:pw@localhost:5432/ssp"

    assert seed.require_local_database() is None


def _calls(function: ast.FunctionDef) -> list[str]:
    """The names of the functions `function` calls, in the order its statements come."""
    names = []
    for statement in function.body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Call):
                func = node.func
                names.append(
                    func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
                )
    return names


def test_the_guard_comes_before_the_database():
    """seed_sentiment_data and main ask the guard before anything else they do with the database."""
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}

    seeding = functions["seed_sentiment_data"]
    docstring = isinstance(seeding.body[0], ast.Expr) and isinstance(seeding.body[0].value, ast.Constant)
    first = seeding.body[1] if docstring else seeding.body[0]
    assert ast.unparse(first) == "require_local_database()"

    main = _calls(functions["main"])
    assert main.index("require_local_database") < main.index("seed_sentiment_data")

    top_level_imports = [
        alias.name if isinstance(node, ast.Import) else node.module
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [None])
    ]
    assert not [name for name in top_level_imports if (name or "").split(".")[0] in {"db", "models", "core"}]


def test_importing_the_script_touches_no_database(seed):
    assert sys.modules["db.session"].asked == []
    assert not hasattr(seed, "engine")


# ---------------------------------------------------------------------------
# The marks
# ---------------------------------------------------------------------------


@pytest.fixture
def fixed_random():
    """The script's random choices, repeatable (the generator's state is put back afterwards)."""
    state = random.getstate()
    random.seed(20261221)
    yield
    random.setstate(state)


def test_every_row_carries_the_made_up_marks(seed, fixed_random):
    product = SimpleNamespace(id=uuid4(), name="Blue Widget")
    user_id = uuid4()
    published_at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    rows = [
        seed.create_mention_and_sentiment(session=None, user_id=user_id, product=product, published_at=published_at)
        for _ in range(60)
    ]

    for mention, sentiment in rows:
        assert mention.source_id.startswith("mock_"), mention.source_id
        assert mention.raw_data["mock"] is True
        assert mention.url.startswith(MOCK_URL_PREFIX), mention.url
        assert sentiment.url == mention.url
        assert (mention.user_id, mention.product_id, sentiment.product_id) == (user_id, product.id, product.id)
        assert len(mention.source_id) <= 255 and len(mention.url) <= 500
    assert len({mention.source_id for mention, _ in rows}) == len(rows)
    # Every source the script makes posts for is marked the same way.
    assert {mention.source for mention, _ in rows} == set(seed.SOURCES)
