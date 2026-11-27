"""D21: every module and tool can be imported as the first thing a fresh process does.

The other tests run in one process, where an earlier import can hide an import circle: D20 shipped a
loader that could not be imported. Each case here starts its own interpreter.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

TOP = Path(__file__).parent.parent
MODULES = sorted(p.stem for p in (TOP / "src" / "harness").glob("*.py") if p.stem != "__init__")

# How a fresh process reaches each tool without doing anything:
HELP = (  # `--help` exits before any work
    "approve_test_edit", "deploy", "deploy_host_kit", "load_tickets", "migrate_fix_ledger",
    "reset_attempt", "rerun_mutation", "review_variant",
)  # fmt: skip
USAGE = ("record_tickets",)  # no `--help`: with no arguments it prints its usage and stops
# no `--help` and no dry run, and some would act if run: the file is executed up to its
# `if __name__ == "__main__"` guard only, which is every import it makes
LOAD_ONLY = (
    "extract_literals", "harness_notify", "merge_config", "seed_fixfail", "seed_js", "seed_risk",
)  # fmt: skip


def fresh(tmp_path, *args):
    """A new interpreter, with an empty HOME so that nothing could touch real host state."""
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": str(TOP / "src")}
    return subprocess.run(
        [sys.executable, "-B", *args],
        capture_output=True, text=True, cwd=TOP, env=env, timeout=60, check=False,
    )  # fmt: skip


@pytest.mark.parametrize("name", MODULES)
def test_a_module_imports_first_in_a_fresh_process(tmp_path, name):
    p = fresh(tmp_path, "-c", f"import harness.{name}")
    assert p.returncode == 0, p.stderr[-1500:]


@pytest.mark.parametrize("tool", HELP)
def test_a_tool_reaches_its_help(tmp_path, tool):
    p = fresh(tmp_path, f"tools/{tool}.py", "--help")
    assert p.returncode == 0 and "usage:" in p.stdout, p.stderr[-1500:]


@pytest.mark.parametrize("tool", USAGE)
def test_a_tool_without_help_reaches_its_usage_message(tmp_path, tool):
    p = fresh(tmp_path, f"tools/{tool}.py")
    assert "ImportError" not in p.stderr and p.stderr.startswith("usage:"), p.stderr[-1500:]


@pytest.mark.parametrize("tool", LOAD_ONLY)
def test_a_tool_without_help_or_dry_run_makes_all_its_imports(tmp_path, tool):
    code = (
        "import runpy, sys; sys.path.insert(0, 'tools'); "
        f"runpy.run_path('tools/{tool}.py', run_name='load_only')"
    )
    p = fresh(tmp_path, "-c", code)
    assert p.returncode == 0, p.stderr[-1500:]
    assert list(tmp_path.iterdir()) == []  # it only loaded: nothing was written


def test_every_tool_is_in_one_of_the_lists():
    on_disk = sorted(p.stem for p in (TOP / "tools").glob("*.py"))
    assert on_disk == sorted([*HELP, *USAGE, *LOAD_ONLY])


def test_the_loader_dry_run_works_in_a_fresh_process(tmp_path):
    tickets = []
    for key, deps in (("FXL-9", ""), ("FXL-10", '"FXL-9"')):
        f = tmp_path / f"{key}.md"
        f.write_text(f'+++\nkey = "{key}"\ntitle = "t"\nblocked_by = [{deps}]\n+++\nbody\n')
        tickets.append(str(f))
    p = fresh(tmp_path, "tools/load_tickets.py", "--dry-run", *tickets)
    assert p.returncode == 0, p.stderr[-1500:]
    assert p.stdout.index("FXL-9: parent") < p.stdout.index("FXL-10: parent")


def test_the_alert_text_is_plain_words(tmp_path):
    from harness import alert

    sent = []
    alert.runner_failed(sent.append, "journal line", tmp_path / "state" / "trusted")
    assert sent and sent[0].isascii() and sent[0].startswith("harness runner failed.")
