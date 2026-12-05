"""Nox sessions: multi-interpreter tests plus lint/typecheck/build gates.

Local use:
    python -m pip install nox
    nox -l
    nox -s tests-3.13          # one interpreter
    nox                        # every interpreter installed on this machine

CI runs ``nox -s lint typecheck`` in the ``quality`` job and the native
``test`` matrix for full interpreter coverage. Keep both paths in sync.
"""

from __future__ import annotations

from pathlib import Path

import nox

nox.options.sessions = ["lint", "typecheck", "tests"]
nox.options.reuse_existing_virtualenvs = False

PYTHONS = ["3.10", "3.11", "3.12", "3.13"]
RUFF = "ruff==0.17.6"
MYPY = "mypy==2.4.1"


def _sources() -> list[str]:
    """Lint the shipped packages plus the tests, whichever layout is used."""
    roots = [d for d in ("src", "tests") if Path(d).is_dir()]
    for parent in (Path("src"), Path(".")):
        if not parent.is_dir():
            continue
        for child in sorted(parent.iterdir()):
            if child.is_dir() and (child / "__init__.py").is_file():
                name = child.as_posix()
                if name not in roots:
                    roots.append(name)
    return roots or ["."]


@nox.session(python=PYTHONS)
def tests(session: nox.Session) -> None:
    """Run the test suite on one interpreter."""
    session.install("-e", ".")
    session.run("python", "-m", "pytest", "tests", "-q", *session.posargs)


@nox.session
def lint(session: nox.Session) -> None:
    """Ruff lint gate, identical to the pre-commit hook."""
    session.install(RUFF)
    session.run("ruff", "check", ".")


@nox.session
def typecheck(session: nox.Session) -> None:
    """Mypy gate over the shipped package."""
    session.install(MYPY)
    session.install("-e", ".")
    session.run("mypy", "--config-file=pyproject.toml")


@nox.session
def build(session: nox.Session) -> None:
    """Build sdist and wheel."""
    session.install("build")
    session.run("python", "-m", "build")
