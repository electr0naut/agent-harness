"""D1 live check: seed a ticket whose first attempt has a bug that the tests miss.

  python tools/seed_fixfail.py seed SEED-A     create the branch, run files and cards
  python tools/seed_fixfail.py rebug SEED-B    put the seeded bug and tests back on top of a fix

The operator plays triage, planner and implementer (their cards are completed at once); everything
after that is the real pipeline: host gates, the Qwen finder, the Claude refuter and prover, the fix
pass (a real implementer card) and the retry. The seeded bug is the PRC-3 B2 variant (half-up
instead of half-even rounding); the tests are the PRC-3 tests with the tie case replaced by a case
that passes either way, so the gates pass and only the review can see the bug.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from harness import risk, trusted
from harness.gates import GIT_SAFE
from harness.loader import Ticket, create_card, hermes_kanban, stage_body

KIT = Path("/srv/lab/agent-harness")
REPO = Path(os.environ.get("SEED_REPO", KIT / "work" / "variant-repo"))
REF = KIT / "eval" / "fixture" / "reference" / "pricing"
TEST = """from decimal import Decimal

import pytest

from pricing.discount import apply_discount
from pricing.money import Money


def usd(amount: str) -> Money:
    return Money(Decimal(amount), "USD")


def test_fifteen_percent_off() -> None:
    assert apply_discount(usd("100.00"), Decimal("15")) == usd("85.00")


def test_never_below_zero() -> None:
    assert apply_discount(usd("10.00"), Decimal("150")) == usd("0.00")


def test_rounds_to_cents() -> None:
    assert apply_discount(usd("10.04"), Decimal("50")) == usd("5.02")


def test_negative_percent_raises_naming_percent() -> None:
    with pytest.raises(ValueError, match="-5"):
        apply_discount(usd("10.00"), Decimal("-5"))
"""
ACS = [
    ("AC1", "15% off USD 100.00 is USD 85.00."),
    ("AC2", "The result never goes below zero: 150% off USD 10.00 is USD 0.00."),
    (
        "AC3",
        "The discounted amount is rounded to cents with ROUND_HALF_EVEN: 50% off USD 10.05 is USD 5.02.",
    ),  # noqa: E501
    ("AC4", "A negative percent raises `ValueError`; the message contains the percent."),
]
IDS = {
    "AC1": "test_fifteen_percent_off", "AC2": "test_never_below_zero",
    "AC3": "test_rounds_to_cents", "AC4": "test_negative_percent_raises_naming_percent",
}  # fmt: skip


SURCHARGE_REF = '''"""Percentage surcharges on money values."""

from decimal import ROUND_HALF_EVEN, Decimal

from pricing.money import Money

HUNDRED = Decimal(100)
CENT = Decimal("0.01")


def apply_surcharge(price: Money, percent: Decimal) -> Money:
    """Return price increased by percent, rounded half-even to cents."""
    if percent < 0:
        raise ValueError(f"Surcharge percent must not be negative, got {percent}")
    total = price.amount * (HUNDRED + percent) / HUNDRED
    return Money(total.quantize(CENT, rounding=ROUND_HALF_EVEN), price.currency)
'''
SURCHARGE_TEST = """from decimal import Decimal

import pytest

from pricing.money import Money
from pricing.surcharge import apply_surcharge


def usd(amount: str) -> Money:
    return Money(Decimal(amount), "USD")


def test_ten_percent_surcharge() -> None:
    assert apply_surcharge(usd("100.00"), Decimal("10")) == usd("110.00")


def test_zero_percent_is_unchanged() -> None:
    assert apply_surcharge(usd("12.34"), Decimal("0")) == usd("12.34")


def test_rounds_to_cents() -> None:
    assert apply_surcharge(usd("10.04"), Decimal("50")) == usd("15.06")


def test_negative_percent_raises_naming_percent() -> None:
    with pytest.raises(ValueError, match="-5"):
        apply_surcharge(usd("10.00"), Decimal("-5"))
"""
KIND = os.environ.get("SEED_KIND", "discount")
if KIND == "surcharge":
    MODULE, TITLE = "surcharge", "Percentage surcharges"
    TEST, SOURCE = SURCHARGE_TEST, SURCHARGE_REF
    ACS = [
        ("AC1", "10% surcharge on USD 100.00 is USD 110.00."),
        ("AC2", "A 0% surcharge leaves the price unchanged."),
        (
            "AC3",
            "The result is rounded to cents with ROUND_HALF_EVEN: 50% surcharge on USD 10.03 is USD 15.04.",
        ),
        ("AC4", "A negative percent raises `ValueError`; the message contains the percent."),
    ]
    IDS = {
        "AC1": "test_ten_percent_surcharge", "AC2": "test_zero_percent_is_unchanged",
        "AC3": "test_rounds_to_cents", "AC4": "test_negative_percent_raises_naming_percent",
    }  # fmt: skip
else:
    MODULE, TITLE = "discount", "Percentage discounts"
    SOURCE = None


def git(*args: str, check: bool = True) -> str:
    p = subprocess.run(
        ["git", "-C", str(REPO), *GIT_SAFE, "-c", "user.name=seed", "-c", "user.email=seed@example.invalid", *args],  # noqa: E501
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    if check and p.returncode:
        raise SystemExit(f"git {args}: {p.stderr}")
    return p.stdout.strip()


def seeded_discount() -> str:
    if SOURCE:
        return SOURCE.replace("ROUND_HALF_EVEN", "ROUND_HALF_UP")
    return (
        (REF / "discount.py").read_text()
        .replace("from decimal import ROUND_HALF_EVEN, Decimal", "from decimal import ROUND_HALF_UP, Decimal")
        .replace("rounding=ROUND_HALF_EVEN", "rounding=ROUND_HALF_UP")
        .replace("from pricing.money import CENT, Money", "from pricing.money import Money\n\nCENT = Decimal('0.01')")
    )  # fmt: skip


def write_seeded_files() -> None:
    (REPO / "pricing").mkdir(exist_ok=True)
    if not (REPO / "pricing" / "money.py").exists():  # a repo that already has Money keeps its own
        shutil.copyfile(REF / "money.py", REPO / "pricing" / "money.py")
    (REPO / "pricing" / f"{MODULE}.py").write_text(seeded_discount())
    (REPO / "tests").mkdir(exist_ok=True)
    (REPO / "tests" / f"test_{MODULE}.py").write_text(TEST)


def seed_ticket(key, title, text, acs, ac_tests, changed, write, labels=()):
    """Branch harness/<key> from the trusted main with `write()`'s files, run files and cards.

    `ac_tests` maps AC id to test ids. The operator plays triage, planner and implementer (their
    cards are unassigned and completed at once); gatekeeper, reviewer and scribe are real.
    """
    run = KIT / "work" / "runs" / key
    branch = f"harness/{key}"
    git("checkout", "-q", "main")
    git("branch", "-D", branch, check=False)
    trusted.init_or_sync(REPO, KIT / "work")  # what the loader does: the host-only trusted main
    base = git("rev-parse", "main")
    git("checkout", "-q", "-B", branch, base)
    write()
    git("add", "-A")
    git("commit", "-q", "-m", f"{key}: {title.lower()}")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", "--detach")
    run.mkdir(parents=True, exist_ok=True)
    for name, body in (("base.txt", base), ("branch.txt", branch), ("repo.txt", str(REPO))):
        (run / name).write_text(body + "\n")
    (run / "readiness.json").write_text(json.dumps({
        "ready": True, "missing": [], "questions_for_author": [],
        "acceptance_criteria": [{"id": i, "text": t} for i, t in acs],
    }, indent=2) + "\n")  # fmt: skip
    (run / "implement.json").write_text(json.dumps({
        "changed_files": changed,
        "ac_tests": [{"ac": a, "test_ids": ids} for a, ids in ac_tests.items()],
        "extra_tests": [], "modified_existing_tests": [], "notes": "seeded by the operator",
    }, indent=2) + "\n")  # fmt: skip
    if labels:  # host-only, like the loader's record of ticket labels
        risk.record_labels([Ticket(key, title, 1, [], list(labels), text)])
    body = "\n".join(f"- {i}: {t}" for i, t in acs)
    t = Ticket(key, title, 1, [], list(labels), f"{text}\n\n{body}")
    cdir = KIT / "work" / "cards" / key
    cdir.mkdir(parents=True, exist_ok=True)
    ids = {}
    (cdir / "ticket.md").write_text(f"# {key}: {t.title}\n\n{t.body}\n")
    ids["ticket"] = create_card(
        hermes_kanban, f"{key}: {t.title}", cdir / "ticket.md", f"{key}:ticket"
    )
    hermes_kanban(["complete", ids["ticket"], "--summary", f"{key}: {t.title}"])
    prev = ids["ticket"]
    for stage in ("triage", "planner", "implementer", "gatekeeper", "reviewer", "scribe"):
        (cdir / f"{stage}.md").write_text(stage_body(stage, t, REPO, KIT))
        operator = stage in ("triage", "planner", "implementer")
        ids[stage] = create_card(
            hermes_kanban,
            f"{key} · {stage}",
            cdir / f"{stage}.md",
            f"{key}:{stage}",
            assignee=None if operator else stage,
            parents=[prev],
            workspace=f"dir:{REPO}",
        )  # fmt: skip  (no assignee for the operator's cards: the dispatcher must not take them)
        if operator:
            hermes_kanban(
                ["complete", ids[stage], "--summary", f"{key}: {stage} seeded by the operator"]
            )
        prev = ids[stage]
    print(json.dumps({"key": key, "base": base, "head": head, "cards": ids}, indent=1))


def seed(key: str) -> None:
    seed_ticket(
        key, TITLE, f"Add pricing/{MODULE}.py.", ACS,
        {a: [f"tests/test_{MODULE}.py::{n}"] for a, n in IDS.items()},
        [f"pricing/{MODULE}.py", f"tests/test_{MODULE}.py"], write_seeded_files,
    )  # fmt: skip


def rebug(key: str) -> None:
    """On top of whatever the fix pass committed: the seeded code and the weak tests again."""
    git("checkout", "-q", f"harness/{key}")
    base = (KIT / "work" / "runs" / key / "base.txt").read_text().strip()
    for path in git("diff", "--name-only", base, "HEAD", "--", "tests").splitlines():
        if path != f"tests/test_{MODULE}.py":  # tests the fix pass added would catch the bug
            git("rm", "-q", "-f", path)
    write_seeded_files()
    git("add", "-A")
    git("commit", "-q", "--allow-empty", "-m", f"{key}: operator puts the bug back")
    git("checkout", "-q", "--detach")
    print("rebugged", git("rev-parse", f"harness/{key}"))


if __name__ == "__main__":
    {"seed": seed, "rebug": rebug}[sys.argv[1]](sys.argv[2])
