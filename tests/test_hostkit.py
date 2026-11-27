"""D5: the host runner runs only code and config that a container worker cannot edit."""

import json
import os
import sys
from pathlib import Path

import pytest

KIT = Path(__file__).parent.parent
sys.path.insert(0, str(KIT / "tools"))

import deploy_host_kit as dk  # noqa: E402

from harness import HarnessError, hostkit, reviewer  # noqa: E402

INSPECT = json.dumps([{"Mounts": [
    {"Source": "/srv/lab", "Destination": "/srv/lab"},
    {"Source": "/srv/hermes/data", "Destination": "/opt/data"},
    {"Source": "", "Destination": "/tmp"},
]}])  # fmt: skip


def test_mounts_are_read_from_docker_inspect_output():
    assert hostkit.mounts_from_inspect(INSPECT) == ["/srv/hermes/data", "/srv/lab"]
    assert hostkit.mounts_from_inspect(json.dumps({"Mounts": []})) == []


def test_a_path_under_a_mounted_folder_is_refused_and_a_host_only_one_is_not(tmp_path):
    mount = tmp_path / "lab"
    (mount / "kit" / "src").mkdir(parents=True)
    host = tmp_path / "home" / "kit"
    host.mkdir(parents=True)
    with pytest.raises(HarnessError, match="container mounts"):
        hostkit.check_not_mounted([mount / "kit" / "src"], [str(mount)])
    with pytest.raises(HarnessError, match="container mounts"):
        hostkit.check_not_mounted([mount], [str(mount)])  # the mount itself
    hostkit.check_not_mounted([host], [str(mount)])  # starts


def test_a_symlink_into_a_mounted_folder_does_not_hide_it(tmp_path):
    mount = tmp_path / "lab"
    mount.mkdir()
    link = tmp_path / "kit-link"
    link.symlink_to(mount)
    with pytest.raises(HarnessError):
        hostkit.check_not_mounted([link], [str(mount)])


def test_the_guard_fails_closed_without_recorded_mounts(tmp_path):
    with pytest.raises(HarnessError, match="no container mounts"):
        hostkit.guard([tmp_path / "c.toml"], {}, root=tmp_path)
    with pytest.raises(HarnessError, match="no container mounts"):
        hostkit.guard([tmp_path / "c.toml"], {"host": {"container_mounts": []}}, root=tmp_path)


def test_the_guard_checks_the_package_folder_and_every_config_file(tmp_path):
    mount, home = tmp_path / "lab", tmp_path / "home"
    mount.mkdir()
    home.mkdir()
    local = {"host": {"container_mounts": [str(mount)]}}
    hostkit.guard([home / "harness.host.toml"], local, root=home)
    with pytest.raises(HarnessError):
        hostkit.guard([mount / "harness.host.toml"], local, root=home)  # config under the mount
    with pytest.raises(HarnessError):
        hostkit.guard([home / "harness.host.toml"], local, root=mount / "kit")  # code under it


def test_the_runner_refuses_to_start_from_a_mounted_kit(tmp_path, capsys):
    local = tmp_path / "local.toml"
    local.write_text(f'[host]\ncontainer_mounts = ["{KIT}"]\n')  # this very kit is "mounted"
    rc = reviewer.main(["--config", str(KIT / "harness.host.toml"), "--local", str(local)])
    assert rc == 2 and "refuses to start" in capsys.readouterr().err
    # `main` records every pass: in the test's own folder (conftest), never in the live kit
    status = reviewer.KIT / "work" / "runner-status.json"
    assert tmp_path in status.parents and "refuses to start" in status.read_text()


def test_the_runner_refuses_to_start_without_a_local_config(tmp_path, capsys):
    rc = reviewer.main(["--local", str(tmp_path / "missing.toml")])
    assert rc == 2 and "no container mounts" in capsys.readouterr().err
    # `main` records every pass: in the test's own folder (conftest), never in the live kit
    status = reviewer.KIT / "work" / "runner-status.json"
    assert tmp_path in status.parents and "no container mounts" in status.read_text()


def test_schemas_and_overlays_come_from_the_code_root_not_the_work_folder():
    assert (
        reviewer.CODE_ROOT == KIT and (reviewer.CODE_ROOT / "schemas" / "findings.json").is_file()
    )
    src = (KIT / "src" / "harness" / "reviewer.py").read_text()
    assert 'load_schema("findings", self.code_root)' in src and "load_schema(name, kit" not in src


def test_unreadable_local_config_is_an_error_and_a_missing_one_is_empty(tmp_path):
    assert hostkit.read_local(tmp_path / "none.toml") == {}
    bad = tmp_path / "bad.toml"
    bad.write_text("[host\n")
    with pytest.raises(HarnessError, match="unreadable"):
        hostkit.read_local(bad)
    assert hostkit.reviewed_sha(tmp_path / "none") == "unknown"


# ---- the deploy tool ----


class FakeRun:
    def __init__(self, dirty="", head=None):
        self.calls, self.dirty, self.head = [], dirty, head

    def __call__(self, argv, cwd=None):
        self.calls.append(argv)
        if argv[:2] == ["docker", "inspect"]:
            return INSPECT
        if "status" in argv:
            return self.dirty
        if "rev-parse" in argv:
            return (self.head or self.sha) + "\n"
        return ""


SHA = "a" * 40


def test_deploy_checks_out_exactly_the_reviewed_sha_and_records_it(tmp_path):
    fake = FakeRun()
    fake.sha = SHA
    dest = tmp_path / "home" / "kit"
    info = dk.deploy(SHA, dest, "git@example:kit.git", tmp_path / "state", fake)
    assert info["sha"] == SHA and info["mounts"] == ["/srv/hermes/data", "/srv/lab"]
    assert any(c[:2] == ["git", "clone"] for c in fake.calls)  # a first deploy clones
    assert any("checkout" in c and "--detach" in c and SHA in c for c in fake.calls)
    assert (tmp_path / "state" / "reviewed-sha").read_text() == SHA + "\n"
    assert "container_mounts" in (tmp_path / "state" / "local.toml").read_text()
    assert (
        hostkit.read_local(tmp_path / "state" / "local.toml")["host"]["container_mounts"]
        == info["mounts"]
    )


def test_deploy_refuses_bad_shas_a_dirty_tree_a_mismatch_and_a_mounted_destination(tmp_path):
    fake = FakeRun()
    fake.sha = SHA
    dest = tmp_path / "kit"
    for bad in ("main", "abc", "A" * 40, SHA[:-1]):
        with pytest.raises(HarnessError, match="40-character"):
            dk.deploy(bad, dest, "o", tmp_path / "s", fake)
    (dest / ".git").mkdir(parents=True)
    dirty = FakeRun(dirty=" M src/harness/reviewer.py\n")
    dirty.sha = SHA
    with pytest.raises(HarnessError, match="local changes"):
        dk.deploy(SHA, dest, "o", tmp_path / "s", dirty)
    other = FakeRun(head="b" * 40)
    other.sha = SHA
    with pytest.raises(HarnessError, match="not the reviewed"):
        dk.deploy(SHA, dest, "o", tmp_path / "s", other)
    mounted = FakeRun()
    mounted.sha = SHA
    with pytest.raises(HarnessError, match="container mounts"):
        dk.deploy(SHA, Path("/srv/lab/agent-harness-kit"), "o", tmp_path / "s", mounted)
    assert not (tmp_path / "s" / "reviewed-sha").exists()  # nothing recorded on a refusal


def test_the_unit_runs_from_the_host_kit_and_not_from_srv_lab(tmp_path):
    text = dk.unit_text(tmp_path / "kit")
    assert f"WorkingDirectory={tmp_path / 'kit'}" in text and "/srv/lab" not in text
    assert f"ExecStart={tmp_path / 'kit'}/.venv/bin/python -P -m harness.reviewer" in text
    shipped = (KIT / "systemd" / "harness-reviewer.service").read_text()
    assert "/srv/lab" not in shipped.replace("never from\n# /srv/lab", "")
    assert "%h/.local/share/agent-harness/kit" in shipped


def test_the_code_that_runs_is_the_tree_on_pythonpath_not_a_copy_somewhere_else(tmp_path):
    """The unit sets PYTHONPATH to the host kit and runs `python -P`: editing another copy of
    reviewer.py (such as the one in /srv/lab) changes nothing the host runs."""
    import shutil
    import subprocess

    def copy_src(dest: Path) -> None:  # contents, not permissions: the real kit may be read-only
        shutil.copytree(KIT / "src", dest / "src", copy_function=shutil.copyfile)
        for d in [dest / "src", *(dest / "src").rglob("*")]:
            if d.is_dir():
                d.chmod(0o755)

    host = tmp_path / "host-kit"
    copy_src(host)
    (host / "schemas").mkdir()
    lab = tmp_path / "lab-kit"  # stands in for /srv/lab/agent-harness, edited by a "worker"
    copy_src(lab)
    with (lab / "src" / "harness" / "reviewer.py").open("a") as fh:
        fh.write('\nMARKER = "edited-by-a-worker"\n')
    probe = "import harness.reviewer as r; print(r.CODE_ROOT, getattr(r, 'MARKER', None))"

    def what_runs(src: Path) -> list[str]:
        out = subprocess.run(
            [sys.executable, "-P", "-c", probe], capture_output=True, text=True, check=True,
            cwd=tmp_path,
            env={"PYTHONPATH": str(src), "PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"]},
        ).stdout.split()  # fmt: skip
        return out

    assert what_runs(host / "src") == [str(host), "None"]  # the host kit: unedited
    assert what_runs(lab / "src") == [str(lab), "edited-by-a-worker"]  # the edited copy only
    # so a runner started with PYTHONPATH=<host kit>/src never sees the worker's edit, and the
    # guard refuses a kit that is itself under a mounted folder
    with pytest.raises(HarnessError):
        hostkit.check_not_mounted([lab], [str(tmp_path)])
