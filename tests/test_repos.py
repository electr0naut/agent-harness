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
