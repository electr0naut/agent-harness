"""No test touches the live harness (LIVE-writes-review).

The kit derives its state, kit and status paths from the home folder and from one fixed folder, and
on the harness VM those are LIVE. Twice over: `HOME` is a throwaway folder before anything from
`harness` is imported (module constants, and checks made while tests are collected), and for every
test each such path points into that test's own `tmp_path`: module constants and the defaults of
functions alike, found by looking, so a path added later is covered too. There is no way to opt
out. `tests/test_isolation.py` fails if one of them gets out.

Processes a test starts inherit `HOME`; a test that builds its own environment must pass it on.
"""

from __future__ import annotations

import importlib
import inspect
import os
import pkgutil
import pwd
import shutil
import tempfile
from pathlib import Path

import pytest

TOP = Path(__file__).resolve().parent.parent
REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
LIVE_KIT = Path("/srv/lab/agent-harness")
SESSION_HOME = Path(tempfile.mkdtemp(prefix="harness-test-home-"))
os.environ["HOME"] = str(SESSION_HOME)

import harness  # noqa: E402  (only now: its paths are built from HOME when it is imported)

MODULES = [
    importlib.import_module(f"harness.{m.name}") for m in pkgutil.iter_modules(harness.__path__)
]


def _functions(module):
    for value in vars(module).values():
        if getattr(value, "__module__", None) != module.__name__:
            continue
        if inspect.isfunction(value):
            yield value
        elif inspect.isclass(value):
            for member in vars(value).values():
                member = getattr(member, "__func__", member)
                if inspect.isfunction(member):
                    yield member


def redirect(monkeypatch, tmp_path: Path) -> None:
    home = tmp_path / "isolated-home"
    moves = ((SESSION_HOME, home), (REAL_HOME, home), (LIVE_KIT, tmp_path / "isolated-kit"))

    def moved(value):
        if not isinstance(value, Path) or value == TOP or TOP in value.parents:
            return value  # the code under test is wherever it is
        for old, new in moves:
            if value == old or old in value.parents:
                return new / value.relative_to(old)
        return value

    # not created: nothing needs it to exist, and a test may expect its folder to start empty
    monkeypatch.setenv("HOME", str(home))
    for module in MODULES:
        for name, value in list(vars(module).items()):
            if moved(value) is not value:
                monkeypatch.setattr(module, name, moved(value))
        for function in _functions(module):
            if function.__defaults__:
                new = tuple(moved(v) for v in function.__defaults__)
                if any(a is not b for a, b in zip(new, function.__defaults__, strict=True)):
                    monkeypatch.setattr(function, "__defaults__", new)
            if function.__kwdefaults__:
                new_kw = {k: moved(v) for k, v in function.__kwdefaults__.items()}
                if any(new_kw[k] is not v for k, v in function.__kwdefaults__.items()):
                    monkeypatch.setattr(function, "__kwdefaults__", new_kw)


@pytest.fixture(autouse=True)
def isolated_paths(tmp_path, monkeypatch):
    redirect(monkeypatch, tmp_path)


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(SESSION_HOME, ignore_errors=True)  # made above, by this run
