"""
What the backend's image installs is written down, package by package (2026-12-23).

requirements.txt pinned celery but not kombu, the library through which the worker talks to
Redis, and left openai, google-genai and httpx open: each build took whatever was newest that
day. Staging's image is older than kombu 5.7.0, the first release whose worker always goes on after
Redis restarted under it, and nothing in the repository said which release an image has.
requirements-lock.txt, which looks like the answer, was used by nothing: 71 of its 106 lines were
not what a build installed.

Now every requirement has one exact version, requirements-lock.txt lists every package the image
gets (the indirect ones too), and the Dockerfile installs with it as pip's constraints file.

The three files are read as text; nothing is installed.
"""

import re
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

BACKEND = Path(__file__).resolve().parents[1]
REQUIREMENTS = BACKEND / "requirements.txt"
LOCK = BACKEND / "requirements-lock.txt"
DOCKERFILE = BACKEND / "Dockerfile"

# One package of the lock file: a name, == and a version. No extra ("uvicorn[standard]"): pip
# refuses a constraints file that has one.
LOCKED = re.compile(r"(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)==(?P<version>[A-Za-z0-9.!+_-]+)")


def lines(path: Path) -> list[str]:
    """The file's lines without comments and blank lines."""
    found = (re.sub(r"(^|\s)#.*", "", line).strip() for line in path.read_text(encoding="utf-8").splitlines())
    return [line for line in found if line]


def exact_version(requirement: Requirement) -> str | None:
    """The version of a requirement that allows only one ("name==1.2.3"), else None."""
    specifiers = list(requirement.specifier)
    if len(specifiers) != 1 or specifiers[0].operator != "==" or specifiers[0].version.endswith(".*"):
        return None
    return specifiers[0].version


@pytest.fixture(scope="module")
def requirements() -> dict[str, Requirement]:
    return {canonicalize_name(found.name): found for found in map(Requirement, lines(REQUIREMENTS))}


@pytest.fixture(scope="module")
def locked() -> dict[str, str]:
    found = [LOCKED.fullmatch(line) for line in lines(LOCK)]
    return {canonicalize_name(match["name"]): match["version"] for match in found if match}


def test_every_requirement_has_one_exact_version(requirements):
    assert len(requirements) >= 25

    assert [str(found) for found in requirements.values() if exact_version(found) is None] == []


def test_every_line_of_the_lock_file_is_a_name_and_a_version():
    found = lines(LOCK)
    names = [canonicalize_name(re.split(r"[\[=<>~!; ]", line, maxsplit=1)[0]) for line in found]

    assert [line for line in found if not LOCKED.fullmatch(line)] == []  # extras included
    assert sorted({name for name in names if names.count(name) > 1}) == []


def test_every_requirement_is_in_the_lock_file_with_its_version(requirements, locked):
    missing = [name for name in requirements if name not in locked]
    pinned = {name: version for name, found in requirements.items() if (version := exact_version(found))}

    assert missing == []
    assert {name: locked[name] for name in pinned} == pinned


def test_the_worker_gets_a_kombu_that_survives_a_redis_restart(requirements, locked):
    # 5.7.0 is the first that does. Its Redis transport imports packaging, which only its redis
    # extra declares: without the extra, the image has packaging only while something else needs it.
    assert requirements["kombu"].extras == {"redis"}
    assert Version(locked["kombu"]) >= Version("5.7.0")
    assert "packaging" in locked


def test_the_lock_files_command_names_the_images_python_in_full():
    # pip takes "3.11" for 3.11.0 and leaves out, without a word, every release that needs a later one:
    # the file listed soupsieve 2.10 while the tests ran on 4.1.6, which needs 3.11.5.
    image = re.search(r"(?m)^FROM python:(\d+\.\d+)", DOCKERFILE.read_text(encoding="utf-8"))
    command = re.search(r"--python-version (\S+)", LOCK.read_text(encoding="utf-8"))

    assert re.fullmatch(re.escape(image[1]) + r"\.\d+", command[1])


def test_the_image_installs_the_locked_versions():
    instructions = [" ".join(line.split()) for line in re.sub(r"\\\n", " ", "\n".join(lines(DOCKERFILE))).splitlines()]
    installs = [number for number, line in enumerate(instructions) if "pip install" in line]

    assert [instructions[number] for number in installs] == [
        "RUN pip install --no-cache-dir -r requirements.txt -c requirements-lock.txt"
    ]
    copied = " ".join(line for line in instructions[: installs[0]] if line.startswith("COPY ")).split()
    assert {"requirements.txt", "requirements-lock.txt"} <= set(copied)
