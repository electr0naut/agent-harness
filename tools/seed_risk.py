"""D2 live check: three fixture tickets, one per risk tier, run through the real pipeline.

  SEED_REPO=<fixture repo> python tools/seed_risk.py RISK-1 | RISK-2 | RISK-3

RISK-1  label `chore`, a small new module with tests        -> expect tier low
RISK-2  appends to pyproject.toml and adds conftest.py       -> expect tier high (runner config)
RISK-3  edits README.md and deletes conftest.py              -> expect tier high (a deleted path)
"""

from __future__ import annotations

import sys

import seed_fixfail as sf

REPO = sf.REPO


def w(rel: str, text: str) -> None:
    p = REPO / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def risk1() -> None:
    w(
        "pricing/bounds.py",
        '''"""Bounds helpers."""


def clamp(x: int, lo: int, hi: int) -> int:
    """Return x limited to the range lo..hi."""
    if lo > hi:
        raise ValueError(f"lo {lo} is above hi {hi}")
    return max(lo, min(x, hi))
''',
    )
    w(
        "tests/test_bounds.py",
        """import pytest

from pricing.bounds import clamp


def test_inside_is_unchanged() -> None:
    assert clamp(5, 0, 10) == 5


def test_both_ends_clamp() -> None:
    assert clamp(-1, 0, 10) == 0
    assert clamp(11, 0, 10) == 10


def test_inverted_range_raises() -> None:
    with pytest.raises(ValueError, match="above"):
        clamp(1, 5, 0)
""",
    )


def risk2() -> None:
    p = REPO / "pyproject.toml"
    p.write_text(p.read_text().rstrip("\n") + "\n# harness marker: risk-2\n")
    w("conftest.py", '"""Shared test configuration."""\n')
    w(
        "tests/test_marker.py",
        """from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_pyproject_has_the_marker() -> None:
    assert "risk-2" in (ROOT / "pyproject.toml").read_text()


def test_conftest_exists() -> None:
    assert (ROOT / "conftest.py").is_file()
""",
    )


def risk3() -> None:
    w("README.md", "# Pricing fixture\n\nSmall pricing helpers used to exercise the harness.\n")
    (REPO / "conftest.py").unlink()
    w(
        "tests/test_readme.py",
        """from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_readme_mentions_pricing() -> None:
    assert "pricing" in (ROOT / "README.md").read_text().lower()


def test_conftest_is_gone() -> None:
    assert not (ROOT / "conftest.py").exists()
""",
    )


def risk4() -> None:
    w(
        "pricing/ratio.py",
        '''"""Ratios."""


def ratio(a: int, b: int) -> float:
    """Return a divided by b; a zero divisor raises ValueError naming the numerator."""
    if b == 0:
        raise ValueError(f"cannot divide {a} by zero")
    return a / b
''',
    )
    w(
        "tests/test_ratio.py",
        """import pytest

from pricing.ratio import ratio


def test_plain_division() -> None:
    assert ratio(6, 3) == 2


def test_zero_divisor_raises_naming_the_numerator() -> None:
    with pytest.raises(ValueError, match="7"):
        ratio(7, 0)
""",
    )


TICKETS = {
    "RISK-1": dict(
        title="Clamp helper", text="Add pricing/bounds.py.", labels=["chore"], write=risk1,
        changed=["pricing/bounds.py", "tests/test_bounds.py"],
        acs=[("AC1", "clamp(5, 0, 10) is 5."), ("AC2", "Values outside the range are limited: clamp(-1, 0, 10) is 0 and clamp(11, 0, 10) is 10."), ("AC3", "An inverted range raises ValueError.")],  # noqa: E501
        tests={"AC1": ["test_inside_is_unchanged"], "AC2": ["test_both_ends_clamp"], "AC3": ["test_inverted_range_raises"]},  # noqa: E501
        file="tests/test_bounds.py",
    ),
    "RISK-4": dict(
        title="Ratio helper", text="Add pricing/ratio.py.", labels=[], write=risk4,
        changed=["pricing/ratio.py", "tests/test_ratio.py"],
        acs=[("AC1", "ratio(6, 3) is 2."), ("AC2", "A zero divisor raises ValueError whose message contains the numerator.")],  # noqa: E501
        tests={"AC1": ["test_plain_division"], "AC2": ["test_zero_divisor_raises_naming_the_numerator"]},  # noqa: E501
        file="tests/test_ratio.py",
    ),
    "RISK-2": dict(
        title="Marker and shared test config", text="Mark pyproject.toml and add conftest.py.", labels=[],
        write=risk2, changed=["pyproject.toml", "conftest.py", "tests/test_marker.py"],
        acs=[("AC1", "pyproject.toml carries the marker comment risk-2."), ("AC2", "A shared conftest.py exists.")],  # noqa: E501
        tests={"AC1": ["test_pyproject_has_the_marker"], "AC2": ["test_conftest_exists"]},
        file="tests/test_marker.py",
    ),
    "RISK-3": dict(
        title="Readme and no shared test config", text="Add README.md and remove conftest.py.", labels=[],
        write=risk3, changed=["README.md", "conftest.py", "tests/test_readme.py"],
        acs=[("AC1", "README.md mentions pricing."), ("AC2", "conftest.py is removed.")],
        tests={"AC1": ["test_readme_mentions_pricing"], "AC2": ["test_conftest_is_gone"]},
        file="tests/test_readme.py",
    ),
}  # fmt: skip


def main(key: str) -> None:
    t = TICKETS[key]
    sf.seed_ticket(
        key, t["title"], t["text"], t["acs"],
        {a: [f"{t['file']}::{n}" for n in names] for a, names in t["tests"].items()},
        t["changed"], t["write"], t["labels"],
    )  # fmt: skip


if __name__ == "__main__":
    main(sys.argv[1])
