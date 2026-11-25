"""Per-repository overlays: a JavaScript repo runs with its own commands, end to end."""

import tomllib
from pathlib import Path

import pytest
from test_reviewer import runner, world  # noqa: F401

from harness import HarnessError, loader, repos
from harness.gatekeeper import gates_command
from harness.reviewer import RunFileError, read_run_files

KIT = Path(__file__).parent.parent


def test_merge_lays_overlay_sections_over_the_base_key_by_key():
    base = {"commands": {"collect": "pytest", "lint": "ruff"}, "gates": {"x": 1}}
    out = repos.merge(
        base, {"commands": {"collect": "vitest list"}, "mutation": {"engine": "stryker"}}
    )
    assert out["commands"] == {"collect": "vitest list", "lint": "ruff"}
    assert out["gates"] == {"x": 1} and out["mutation"] == {"engine": "stryker"}
    assert base["commands"]["collect"] == "pytest"  # the base is not modified


def test_registry_overlay_path_and_effective_follow_the_repo_name(tmp_path):
    (tmp_path / "o.toml").write_text('[commands]\nid_sep = " > "\n')
    cfg = {"repos": {"jsrepo": {"overlay": "o.toml"}}, "commands": {"id_sep": "::"}}
    assert repos.registry(cfg) == {"jsrepo": "o.toml"}
    assert repos.overlay_path(cfg, tmp_path / "work" / "jsrepo", tmp_path) == tmp_path / "o.toml"
    assert (
        repos.effective(cfg, tmp_path / "work" / "jsrepo", tmp_path)["commands"]["id_sep"] == " > "
    )
    assert repos.effective(cfg, tmp_path / "work" / "other", tmp_path) is cfg  # no overlay


def test_a_missing_overlay_fails_loudly(tmp_path):
    with pytest.raises(HarnessError, match="unreadable"):
        repos.load_overlay(tmp_path / "nope.toml")


def test_the_committed_configs_register_the_js_repo_and_its_overlay_exists():
    for name in ("harness.toml", "harness.host.toml"):
        cfg = tomllib.loads((KIT / name).read_text())
        assert repos.registry(cfg)["fixture-js-repo"] == "eval/fixture-js/harness.js.toml"
        assert (KIT / repos.registry(cfg)["fixture-js-repo"]).is_file()
    assert (KIT / repos.NO_OVERLAY).is_file()
    assert tomllib.loads((KIT / repos.NO_OVERLAY).read_text()) == {}


def test_run_files_accept_a_registered_repo_and_nothing_else(tmp_path):
    kit = tmp_path / "kit"
    run = kit / "work" / "runs" / "JSN-1"
    run.mkdir(parents=True)
    (kit / "work" / "fixture-js-repo").mkdir()
    default = kit / "work" / "fixture-repo"
    default.mkdir()
    (run / "base.txt").write_text("a" * 40)
    (run / "repo.txt").write_text(f"{kit / 'work' / 'fixture-js-repo'}\n")
    with pytest.raises(RunFileError, match="allowed repository"):
        read_run_files(run, "JSN-1", kit, default)  # not registered
    repo, head, base = read_run_files(run, "JSN-1", kit, default, ("fixture-js-repo",))
    assert repo.name == "fixture-js-repo" and head == "harness/JSN-1" and base == "a" * 40
    (run / "repo.txt").write_text("/home/ubay\n")
    with pytest.raises(RunFileError, match="allowed repository"):
        read_run_files(run, "JSN-1", kit, default, ("fixture-js-repo",))


def test_attach_applies_the_repos_overlay_and_keeps_the_base(world):
    kit, repo, run, cfg = world
    (kit / "o.toml").write_text('[commands]\nid_sep = " > "\n')
    cfg["repos"] = {repo.name: {"overlay": "o.toml"}}
    r, k, _ = runner(world, [])
    r.code_root = kit  # overlays come from the code root, here the test's own folder
    r.attach(repo, "harness/PRC-1")
    assert r.cfg["commands"]["id_sep"] == " > " and r.base_cfg["commands"].get("id_sep") is None


def test_gates_command_passes_the_overlay_or_the_empty_one(tmp_path):
    cfg = {"gates": {"gates_cmd": "gates --overlay {overlay} --head {head}"}}
    assert (
        gates_command(cfg, tmp_path, "b", "h", tmp_path, "br", "/x/o.toml")
        == "gates --overlay /x/o.toml --head h"
    )
    assert gates_command(cfg, tmp_path, "b", "h", tmp_path).startswith(
        "gates --overlay eval/no-overlay.toml"
    )
    host = tomllib.loads((KIT / "harness.host.toml").read_text())["gates"]["gates_cmd"]
    assert "--overlay {overlay}" in host


def test_prompts_use_the_js_wording_only_for_the_js_repo():
    collect, example, kind = loader.test_id_text(KIT, KIT / "work" / "fixture-js-repo")
    assert collect == "vitest list" and " > " in example and "Vitest" in kind
    assert loader.test_id_text(KIT, KIT / "work" / "fixture-repo")[0] == "pytest --collect-only -q"
    assert loader.repo_config(KIT / "nowhere") == {}


def test_link_deps_links_node_modules_once_and_only_when_the_deps_exist(tmp_path):
    deps, repo = tmp_path / "deps", tmp_path / "repo"
    deps.mkdir()
    repo.mkdir()
    loader.link_deps(repo, {"commands": {"deps_dir": str(deps)}})
    assert (repo / "node_modules").is_symlink() and (repo / "node_modules").resolve() == deps
    loader.link_deps(repo, {"commands": {"deps_dir": str(deps)}})  # idempotent
    other = tmp_path / "r2"
    other.mkdir()
    loader.link_deps(other, {"commands": {"deps_dir": str(tmp_path / "missing")}})
    loader.link_deps(other, {})
    assert not (other / "node_modules").exists()


class FakeBoard:
    def __init__(self):
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        return f'{{"id": "t_{len(self.calls)}"}}' if args[0] == "create" else "[]"


def test_the_loader_writes_repo_txt_into_each_run_folder(tmp_path):
    import subprocess

    repo = tmp_path / "work" / "fixture-js-repo"
    repo.mkdir(parents=True)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.invalid"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    (repo / "a.txt").write_text("a")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)
    kit = tmp_path / "kit"
    kit.mkdir()
    loader.load(
        [loader.Ticket("JSN-1", "Slug", 1)],
        FakeBoard(),
        repo,
        kit=kit,
        trusted_root=tmp_path / "s" / "trusted",
    )
    assert (kit / "work" / "runs" / "JSN-1" / "repo.txt").read_text() == f"{repo}\n"


def test_the_gatekeeper_always_hands_the_gates_an_absolute_overlay_path(world, monkeypatch):
    import json

    from harness import gatekeeper as gk
    from harness.reviewer import Runner

    kit, repo, run, cfg = world
    cfg["gates"] = {"gates_cmd": "echo {overlay}", "cmd_timeout_s": 30}
    (run / "implement.json").write_text("{}")
    seen = {}
    monkeypatch.setattr(
        gk, "run_cmd", lambda cmd, cwd, timeout, subs=None: (seen.update(cmd=cmd), (2, ""))[1]
    )

    class Board:
        def __call__(self, args):
            return (
                json.dumps([{"id": "t_g", "title": "PRC-1 · gatekeeper"}])
                if args[0] == "list"
                else ""
            )

    gk.run_gatekeeper_once(
        Runner(cfg, Board(), lambda p: "", lambda *a: ({}, 0.0), repo, kit, kit.parent / "trusted")
    )
    assert (
        seen["cmd"] == f"echo {kit / repos.NO_OVERLAY}"
        and Path(seen["cmd"].split()[1]).is_absolute()
    )


# ---- FIX Lens registration and the loader's hold card ----


def test_fix_lens_is_registered_with_its_own_overlay_and_dependency_folder():
    for name in ("harness.toml", "harness.host.toml"):
        cfg = tomllib.loads((KIT / name).read_text())
        assert repos.registry(cfg)["fix-lens"] == "eval/fix-lens/harness.fixlens.toml"
    overlay = tomllib.loads((KIT / "eval" / "fix-lens" / "harness.fixlens.toml").read_text())
    assert overlay["commands"]["test_dir"] == "test/"
    assert overlay["commands"]["deps_dir"] == "/srv/lab/agent-harness/deps/fix-lens/node_modules"
    assert overlay["mutation"]["engine"] == "stryker"
    assert overlay["commands"]["collect"] == "node_modules/.bin/vitest list"  # same runner as D4
    # top-level test() calls: ids are `file > test name`, with no suite in between
    assert (
        overlay["commands"]["id_example"]
        == "test/framing.test.js > splits two messages on one line"
    )
    assert overlay["commands"]["id_kind"] == "Vitest test id (file > test name)"


class RecordingBoard:
    def __init__(self):
        self.calls, self.n = [], 0

    def __call__(self, args):
        self.calls.append(args)
        if args[0] == "create":
            self.n += 1
            return f'{{"id": "t_{self.n}"}}'
        return "[]"

    def creates(self):
        return [c for c in self.calls if c[0] == "create"]


def make_repo(tmp_path):
    import subprocess

    repo = tmp_path / "work" / "fix-lens"
    repo.mkdir(parents=True)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.invalid"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    (repo / "a.txt").write_text("a")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "base"], check=True)
    return repo


def test_a_hold_card_keeps_the_queue_from_starting_and_is_unassigned(tmp_path):
    board = RecordingBoard()
    repo = make_repo(tmp_path)
    tickets = [loader.Ticket("FXL-1", "One", 1), loader.Ticket("FXL-2", "Two", 2, ["FXL-1"])]
    cards = loader.load(
        tickets, board, repo, kit=tmp_path / "kit", trusted_root=tmp_path / "s" / "trusted",
        hold="until the lockdown is verified",
    )  # fmt: skip
    first = board.creates()[0]
    assert first[1].startswith("HOLD: ") and "--assignee" not in first  # nobody can work it
    hold = cards["_hold"]["hold"]
    triage1 = next(c for c in board.creates() if c[1] == "FXL-1 · triage")
    parents1 = [triage1[i + 1] for i, a in enumerate(triage1) if a == "--parent"]
    assert hold in parents1  # the first ticket cannot start until the hold card is completed
    triage2 = next(c for c in board.creates() if c[1] == "FXL-2 · triage")
    parents2 = [triage2[i + 1] for i, a in enumerate(triage2) if a == "--parent"]
    assert hold not in parents2 and cards["FXL-1"]["scribe"] in parents2  # then the usual order


def test_without_a_hold_there_is_no_extra_card(tmp_path):
    board = RecordingBoard()
    repo = make_repo(tmp_path)
    cards = loader.load(
        [loader.Ticket("FXL-1", "One", 1)], board, repo, kit=tmp_path / "kit",
        trusted_root=tmp_path / "s" / "trusted",
    )  # fmt: skip
    assert "_hold" not in cards and not any(c[1].startswith("HOLD") for c in board.creates())
