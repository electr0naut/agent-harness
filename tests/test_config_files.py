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
