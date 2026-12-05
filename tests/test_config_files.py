"""The committed config files must parse: a duplicate table once broke the live runner."""

import tomllib
from pathlib import Path

import pytest

KIT = Path(__file__).parent.parent


@pytest.mark.parametrize("name", ["harness.toml", "harness.host.toml"])
def test_committed_config_parses_and_has_one_risk_table(name):
    data = tomllib.loads((KIT / name).read_text())  # a duplicate [table] raises here
    risk = data["risk"]
    assert isinstance(risk["enabled"], bool)
    assert "low_risk_globs" in risk and "high_risk_labels" in risk
    assert {"commands", "review", "gates"} <= set(data)


def test_container_config_ships_the_risk_tiers_off():
    assert tomllib.loads((KIT / "harness.toml").read_text())["risk"]["enabled"] is False


ALLOWED_RISK_KEYS = {
    "enabled",
    "high_risk_globs",
    "high_risk_labels",
    "high_diff_lines",
    "low_risk_globs",
    "low_risk_labels",
}


@pytest.mark.parametrize("name", ["harness.toml", "harness.host.toml"])
def test_risk_table_has_no_unknown_or_dead_keys(name):
    """Old BUILD_SPEC keys (high_paths, medium_*) were silently ignored; none may come back."""
    risk = tomllib.loads((KIT / name).read_text())["risk"]
    assert set(risk) <= ALLOWED_RISK_KEYS, sorted(set(risk) - ALLOWED_RISK_KEYS)
    assert risk["high_diff_lines"] == 500
    for pattern in ("auth/*", "*/auth/*", "payments/*", "*/payments/*", "infra/*", "*/infra/*"):
        assert pattern in risk["high_risk_globs"]
    assert "risk:high" in risk["high_risk_labels"]


@pytest.mark.parametrize("name", ["harness.toml", "harness.host.toml"])
def test_mutation_table_is_known_and_off(name):
    m = tomllib.loads((KIT / name).read_text())["mutation"]
    assert set(m) == {
        *("enabled", "engine", "cmd", "js_cmd"),
        *("mutant_timeout_ms", "time_cap_s", "max_survivors_listed"),
    }
    # report-only; on in the container's harness.toml (where the gates run) since the D3 review
    assert m["enabled"] is (name == "harness.toml")


def test_trusted_dependency_folders_do_not_live_under_the_worker_writable_work_folder():
    """A worker owns work/ and its parent, so it could rename a root-owned folder in them."""
    paths = []
    for name in (
        *("harness.toml", "harness.host.toml"),
        *("eval/fixture-js/harness.js.toml", "eval/fix-lens/harness.fixlens.toml"),
    ):
        paths.append(tomllib.loads((KIT / name).read_text()).get("commands", {}).get("deps_dir"))
    paths = [p for p in paths if p]
    assert paths, "the JS overlay must name its dependency folder"
    for p in paths:
        assert "/work/" not in p and p.startswith("/srv/lab/agent-harness/deps/"), p


def test_recon_desk_runs_from_an_environment_no_worker_can_write():
    cfg = tomllib.loads((KIT / "eval/recon-desk/harness.recondesk.toml").read_text())
    env = "/srv/lab/agent-harness/deps/recon-desk"
    assert cfg["score"]["isolated_mounts"] == [env, f"{env}/passwd:/etc/passwd"]
    assert "deps_dir" not in cfg["commands"]  # nothing is linked into a worktree
    words = [
        *(cfg["commands"][k].split()[0] for k in ("lint", "test_full", "test_one", "collect")),
        cfg["score"]["isolated_cmd"][0],
        cfg["mutation"]["cmd"],
    ]
    for word in words:
        assert word.startswith(env + "/venv/bin/") and "/work/" not in word, word
    host = tomllib.loads((KIT / "harness.host.toml").read_text())
    for table in ("repos", "copies", "tickets", "evidence", "expected_hidden"):
        assert "recon-desk" in host[table], table
    assert host["copies"]["recon-desk"]["hidden_glob"] == cfg["score"]["hidden_glob"]
    assert host["decisions"]["work_repo"] == "fix-lens"  # a decision that names no repo


def test_fix_lens_review_card_budget_leaves_room_for_the_proofs():
    cfg = tomllib.loads((KIT / "eval/fix-lens/harness.fixlens.toml").read_text())
    assert cfg["review"]["max_usd_per_card"] == 5.0
    assert "spec_budget_usd" not in cfg["review"]  # the spec budget keeps its default


def test_host_config_pins_the_model_and_effort_of_refuting_and_proving():
    from harness import reviewer

    host = tomllib.loads((KIT / "harness.host.toml").read_text())
    pinned = {"model": "claude-sonnet-5-5", "effort": "high"}
    assert reviewer.step_settings(host, "refute") == pinned
    assert reviewer.step_settings(host, "prove") == pinned


def test_gates_outlast_a_mutation_run_and_its_retry_for_every_repository():
    """The host stops the gates at cmd_timeout_s; a mutation run and its one retry each take up to
    time_cap_s inside them (RCD-11 was stopped at 1500 s with a 1800 s cap)."""
    from harness import repos

    base = tomllib.loads((KIT / "harness.host.toml").read_text())
    names = [None, *base["repos"]]
    for name in names:
        cfg = repos.effective(base, Path("/x") / name, KIT) if name else base
        cap = int(cfg["mutation"]["time_cap_s"])
        assert int(cfg["gates"]["cmd_timeout_s"]) >= 2 * cap + 300, name
