"""D12: harness-deploy, with real git repositories and fake `sudo` and `docker` commands."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

KIT = Path(__file__).parent.parent
sys.path.insert(0, str(KIT / "tools"))

import deploy as dp  # noqa: E402

from harness import HarnessError  # noqa: E402

ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "PATH": os.environ["PATH"],
    "HOME": "/nonexistent",
}


def git(repo, *args):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=ENV)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def commit(repo, name, text):
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"{name} {text}")
    return git(repo, "rev-parse", "HEAD")


def script(path: Path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


@pytest.fixture
def world(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "master")
    c1 = commit(origin, "tools/harness_notify.py", "v1")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True, env=ENV)
    ct = tmp_path / "container-kit"  # the root-owned copy, stood in for by a plain clone
    subprocess.run(["git", "clone", "-q", str(origin), str(ct)], check=True, env=ENV)
    log = tmp_path / "calls.log"
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    sudo = script(bin_ / "sudo", f'echo "sudo $*" >> {log}\n[ "$1" = "-v" ] && exit 0\nexec "$@"\n')
    inspect = json.dumps([{"Mounts": [{"Source": "/srv/lab"}]}])
    docker = script(
        bin_ / "docker",
        f'echo "docker $*" >> {log}\n[ "$1" = "inspect" ] && echo \'{inspect}\'\n'
        # the board: the next file in the queue if there is one, else board.json
        f'case "$*" in *"kanban list"*) if [ -e {tmp_path}/board.next ]; then '
        f"cat {tmp_path}/board.json; mv {tmp_path}/board.next {tmp_path}/board.json; "
        f"else cat {tmp_path}/board.json; fi;; esac\nexit 0\n",
    )
    (tmp_path / "board.json").write_text("[]")
    state = tmp_path / "state"
    state.mkdir()
    (state / "reviewed-sha").write_text(c1 + "\n")
    kit = tmp_path / "hostkit"  # a git clone made by deploy_host_kit on the first run
    subprocess.run(["git", "clone", "-q", str(origin), str(kit)], check=True, env=ENV)
    (kit / ".venv").mkdir()
    return dict(origin=origin, clone=clone, ct=ct, log=log, sudo=sudo, docker=docker,
                state=state, kit=kit, c1=c1, tmp=tmp_path)  # fmt: skip


def run(w, sha, **kw):
    lines = []
    bins = dp.Bins(git="git", sudo=w["sudo"], docker=w["docker"])
    runner = dp.make_runner(bins, kw.get("dry_run", False), lines.append)
    kw.setdefault("stamp", "20260101-000000")
    info = dp.deploy(
        sha, clone=w["clone"], kit=w["kit"], state=w["state"], runner=runner,
        say=lines.append, container_kit=w["ct"], **kw,
    )  # fmt: skip
    return info, lines


def calls(w):
    return w["log"].read_text().splitlines() if w["log"].exists() else []


def test_a_bad_sha_is_refused_before_any_command_runs(world):
    for bad in ("main", "ABCDEF" * 7, "a" * 39, "", "a" * 40 + "\n"):
        with pytest.raises(HarnessError, match="40-character"):
            run(world, bad)
    assert calls(world) == []  # not even `sudo -v`


def test_a_fast_forward_deploys_host_kit_and_container_and_prints_the_undo(world):
    w = world
    c2 = commit(w["origin"], "src/x.py", "x")
    info, lines = run(w, c2)
    assert git(w["ct"], "rev-parse", "HEAD") == c2
    assert git(w["kit"], "rev-parse", "HEAD") == c2  # the host kit is checked out at the sha
    assert (w["state"] / "reviewed-sha").read_text().strip() == c2
    assert calls(w)[0] == "sudo -v"  # one password prompt, first
    assert info["alert_script"] == "unchanged"
    assert info["undo_host"] == f"harness-deploy {w['c1']}"
    assert f"reset --hard {w['c1']}" in info["undo_container"] and "sudo" in info["undo_container"]
    assert any(l.startswith("deployed: host kit " + c2[:12]) for l in lines)  # noqa: E741
    assert not (w["tmp"] / "x").exists()


def test_a_non_fast_forward_is_refused_and_nothing_is_touched(world):
    w = world
    c2 = commit(w["origin"], "src/x.py", "x")
    run(w, c2)
    # a commit on another line of history: it does not descend from the container's HEAD
    git(w["origin"], "checkout", "-q", "-b", "other", w["c1"])
    c3 = commit(w["origin"], "src/y.py", "y")
    before = (git(w["ct"], "rev-parse", "HEAD"), git(w["kit"], "rev-parse", "HEAD"))
    with pytest.raises(HarnessError, match="not a fast-forward"):
        run(w, c3)
    assert (git(w["ct"], "rev-parse", "HEAD"), git(w["kit"], "rev-parse", "HEAD")) == before
    assert (w["state"] / "reviewed-sha").read_text().strip() == c2  # the host kit did not move
    assert not any("reset" in c for c in calls(w))  # never a reset
    assert not (w["ct"] / "src" / "y.py").exists()


def test_a_sha_the_clone_does_not_have_is_refused(world):
    with pytest.raises(HarnessError, match="cat-file"):
        run(world, "1" * 40)
    assert git(world["ct"], "rev-parse", "HEAD") == world["c1"]


def test_the_alert_script_is_copied_only_when_it_changed(world):
    w = world
    c2 = commit(w["origin"], "src/x.py", "x")
    info, _ = run(w, c2)
    assert info["alert_script"] == "unchanged"
    assert not [c for c in calls(w) if c.startswith("docker cp") or "chown" in c]
    c3 = commit(w["origin"], "tools/harness_notify.py", "v2")
    info, _ = run(w, c3)
    assert info["alert_script"] == "changed"
    docker = [
        c for c in calls(w) if c.startswith("docker ") and "inspect" not in c
        and "kanban list" not in c  # the running-card check reads the board (its own tests below)
    ]  # fmt: skip
    assert docker[0].startswith("docker exec hermes cp /opt/data/scripts/harness_notify.py")
    assert docker[0].endswith("harness_notify.py.bak-20260101-000000")  # a timestamped backup
    assert docker[1].startswith("docker cp ") and docker[1].endswith(
        "hermes:/opt/data/scripts/harness_notify.py"
    )
    assert (
        docker[2]
        == "docker exec -u root hermes chown hermes:hermes /opt/data/scripts/harness_notify.py"
    )


def test_dry_run_runs_nothing_and_prints_every_step(world):
    w = world
    c2 = commit(w["origin"], "tools/harness_notify.py", "v2")
    info, lines = run(w, c2, dry_run=True, wrapper=w["tmp"] / "wrap" / "harness-deploy")
    assert calls(w) == []  # no sudo, no docker
    assert (
        git(w["ct"], "rev-parse", "HEAD") == w["c1"]
        and git(w["kit"], "rev-parse", "HEAD") == w["c1"]
    )
    assert not (w["tmp"] / "wrap").exists()
    text = "\n".join(lines)
    for step in ("sudo -v", "fetch", "bundle create", "--ff-only", "deploy_host_kit", "wrapper"):
        assert step in text, step
    assert not any(
        r.startswith("refs/harness-deploy") for r in git(w["clone"], "for-each-ref").split()
    )


def test_the_wrapper_runs_the_host_kits_copy_and_never_lives_in_the_container_kit(tmp_path):
    kit = tmp_path / "kit"
    path = tmp_path / "bin" / "harness-deploy"
    dp.install_wrapper(kit, path)
    text = path.read_text()
    assert f"{kit}/tools/deploy.py" in text and "/srv/lab" not in text
    assert path.stat().st_mode & stat.S_IXUSR
    dp.install_wrapper(kit, path)  # a second install keeps the old one as .bak
    assert path.with_name("harness-deploy.bak").exists()
    with pytest.raises(HarnessError, match="refusing"):
        dp.install_wrapper(kit, Path("/srv/lab/agent-harness/bin/harness-deploy"))


def card(title, status, assignee="scribe", cid="t_1bf9d87b"):
    return {"id": cid, "title": title, "status": status, "assignee": assignee}


def untouched(w):
    return (
        git(w["kit"], "rev-parse", "HEAD") == w["c1"]
        and git(w["ct"], "rev-parse", "HEAD") == w["c1"]
        and (w["state"] / "reviewed-sha").read_text().strip() == w["c1"]
    )


@pytest.mark.parametrize("assignee", ["scribe", "reviewer", "gatekeeper", "implementer"])
def test_a_deploy_is_refused_while_a_card_runs_and_names_it(world, assignee):
    new = commit(world["origin"], "a.txt", "2")
    (world["tmp"] / "board.json").write_text(
        json.dumps([card("OTHER-1 · " + assignee, "running", assignee)])
    )
    with pytest.raises(HarnessError, match=rf"OTHER-1 · {assignee} \(t_1bf9d87b\)"):
        run(world, new)
    assert untouched(world)


def test_a_deploy_goes_through_when_no_card_is_running(world):
    new = commit(world["origin"], "a.txt", "2")
    idle = [card(f"FXL-1 · {s}", s) for s in ("done", "ready", "todo", "blocked")]
    idle.append(card("accept FXL-1", "running", assignee=None))  # no worker has a gate card
    (world["tmp"] / "board.json").write_text(json.dumps(idle))
    run(world, new)
    assert git(world["ct"], "rev-parse", "HEAD") == new
    assert (world["state"] / "reviewed-sha").read_text().strip() == new


def test_a_card_that_starts_before_the_switch_still_stops_it(world):
    new = commit(world["origin"], "a.txt", "2")
    # the first look finds nothing; by the second one a card has started
    (world["tmp"] / "board.next").write_text(json.dumps([card("FXL-16 · triage", "running")]))
    with pytest.raises(HarnessError, match="FXL-16 · triage"):
        run(world, new)
    assert untouched(world)
    assert world["log"].read_text().count("kanban list") == 2


@pytest.mark.parametrize("answer", ["", "not json", '{"a": 1}', '[{"title": "x"}]'])
def test_a_board_that_cannot_be_read_refuses(world, answer):
    new = commit(world["origin"], "a.txt", "2")
    (world["tmp"] / "board.json").write_text(answer)
    with pytest.raises(HarnessError, match="the board could not be read"):
        run(world, new)
    assert untouched(world)


def test_there_is_no_override_flag(capsys):
    with pytest.raises(SystemExit):
        dp.main(["--help"])
    text = capsys.readouterr().out
    assert not any(w in text for w in ("--force", "--anyway", "--override", "--skip"))
    with pytest.raises(SystemExit):
        dp.main(["7" * 40, "--force"])
