"""The paths a suite run could write or read on the harness VM stay inside the test's folder."""

import os
from pathlib import Path

import pytest
from conftest import LIVE_KIT, MODULES, REAL_HOME, TOP, _functions

from harness import (
    alert,
    claude_wait,
    copies,
    decisions,
    fixloop,
    hostkit,
    isolated,
    jobs,
    pipeline,
    publish,
    queue,
    records,
    reviewer,
    risk,
    signing,
    specs,
    statefile,
    trusted,
)

PATHS = {
    "trusted root": lambda: trusted.TRUSTED_ROOT,
    "runner status": lambda: reviewer.KIT / "work" / "runner-status.json",
    "alert state": alert.state_path,
    "fix ledger": fixloop.ledger_path,
    "reviewed sha": lambda: hostkit.REVIEWED_SHA,
    "local config": lambda: hostkit.LOCAL_CONFIG,
    "pipeline": pipeline.registry_path,
    "copies home": copies.home,
    "decisions ledger": decisions.state_path,
    "copies record": copies.state_path,
    "state file": statefile.state_path,
    "outbox": publish.outbox_path,
    "records": lambda: records.folder("SMP-1"),
    "queue": queue.queue_path,
    "labels": risk.labels_path,
    "ticket texts": specs.tickets_dir,
    "scoring": isolated.scratch_root,
    "signing switch": lambda: signing.SETTING,
    "allowed signers": lambda: signing.SIGNERS,
    "jobs state": jobs.state_path,
    "claude waits": claude_wait.path,
}  # fmt: skip


@pytest.mark.parametrize("name", PATHS)
def test_a_live_path_resolves_inside_this_tests_folder(name, tmp_path):
    path = Path(PATHS[name]()).resolve()
    assert tmp_path.resolve() in path.parents, f"{name} is outside the test's folder: {path}"


def test_no_harness_constant_or_default_still_points_at_the_live_harness():
    def live(value):
        return isinstance(value, Path) and TOP not in (value, *value.parents) and any(
            root in (value, *value.parents)
            for root in (LIVE_KIT, REAL_HOME / ".local")
        )  # fmt: skip

    left = [f"{m.__name__}.{n}" for m in MODULES for n, v in vars(m).items() if live(v)]
    for module in MODULES:
        for fn in _functions(module):
            values = [*(fn.__defaults__ or ()), *(fn.__kwdefaults__ or {}).values()]
            left += [f"{module.__name__}.{fn.__qualname__}()" for v in values if live(v)]
    assert left == []


def test_home_is_inside_this_tests_folder(tmp_path):
    assert Path(os.environ["HOME"]).parent == tmp_path and Path.home().parent == tmp_path


def test_the_mutmut_check_looks_at_nothing_live_outside_the_hermes_container(monkeypatch):
    import test_mutation

    ran = []
    monkeypatch.setattr(test_mutation.subprocess, "run", lambda *a, **k: ran.append(a))
    monkeypatch.setattr(test_mutation, "IN_HERMES", Path("/nonexistent"))
    assert test_mutation.mutmut_usable() is False and ran == []
