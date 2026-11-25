"""Review variants (BUILD_SPEC 7.2 `eval-review`): known-bug and clean versions of the reference solution.

For each variant: base = fixture repo + reference modules of the tickets ordered before the variant's
ticket; head = base + the variant ticket's reference module with the variant's edits. No tests are in the
diff. One `reviewer` card is created; the host runner reviews it. Nothing here touches the pipeline's
`fixture-repo` or its `main`: variants live in their own repository.
"""  # noqa: E501

from __future__ import annotations

import argparse
import difflib
import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from . import HarnessError
from .loader import KIT, hermes_kanban

# Reference module per ticket (BUILD_SPEC 7.1), in ticket order.
TICKET_FILES = {
    "PRC-1": "pricing/money.py",
    "PRC-2": "pricing/pricelist.py",
    "PRC-3": "pricing/discount.py",
    "PRC-4": "pricing/tiers.py",
    "PRC-5": "pricing/formatting.py",
}


def load_variants(kit: Path = KIT) -> dict[str, dict]:
    data = tomllib.loads((kit / "eval" / "fixture" / "variants.toml").read_text())
    return {v["id"]: v for v in data["variant"]}


def apply_edits(variant: dict, text: str) -> str:
    for i, edit in enumerate(variant.get("edit", [])):
        if text.count(edit["find"]) != 1:
            raise HarnessError(
                f"variant {variant['id']} edit {i}: find text occurs {text.count(edit['find'])} "
                f"times (need exactly 1): {edit['find'][:60]!r}"
            )
        text = text.replace(edit["find"], edit["replace"])
    return text


def bug_lines(reference: str, edited: str) -> list[int]:
    """Lines (1-based, in the edited file) that differ from the reference; a pure deletion points at
    the lines on either side of it."""
    a, b = reference.splitlines(), edited.splitlines()
    out: set[int] = set()
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, a, b).get_opcodes():
        if tag in ("replace", "insert"):
            out.update(range(j1 + 1, j2 + 1))
        elif tag == "delete":
            out.update(n for n in (j1, j1 + 1) if 1 <= n <= len(b))
    return sorted(out)


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "user.name=harness",
            "-c",
            "user.email=harness@localhost",
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if p.returncode != 0:
        raise HarnessError(f"git {' '.join(args)} failed in {repo}: {p.stderr.strip()}")
    return p.stdout.strip()


def criteria(kit: Path, ticket: str) -> list[dict]:
    text = (kit / "eval" / "fixture" / "tickets" / f"{ticket}.md").read_text()
    return [
        {"id": m.group(1), "text": m.group(2).strip()}
        for m in re.finditer(r"^- (AC\d+): (.+)$", text, re.M)
    ]


def ensure_repo(kit: Path, repo: Path) -> None:
    if (repo / ".git").exists():
        return
    # the kit may be read-only (root-owned): copy contents, not permissions, so the repo is writable
    shutil.copytree(kit / "eval" / "fixture" / "repo", repo, copy_function=shutil.copyfile)
    for d in [repo, *(p for p in repo.rglob("*") if p.is_dir())]:
        d.chmod(0o755)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fixture baseline")


def prepare(variant_id: str, kit: Path = KIT, repo: Path | None = None) -> dict:
    """Build the base/head branches and the run files. Returns the run info."""
    variants = load_variants(kit)
    if variant_id not in variants:
        raise HarnessError(f"unknown variant {variant_id!r}; known: {', '.join(sorted(variants))}")
    v = variants[variant_id]
    repo = repo or kit / "work" / "variant-repo"
    ensure_repo(kit, repo)
    ref_dir = kit / "eval" / "fixture" / "reference"
    tickets = list(TICKET_FILES)
    before = tickets[: tickets.index(v["ticket"])]
    reference = (ref_dir / v["file"]).read_text()
    edited = apply_edits(v, reference)
    _git(repo, "checkout", "-q", "main")
    for name in (f"variant-base/{variant_id}", f"variant/{variant_id}"):
        subprocess.run(
            ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "branch", "-D", name],
            capture_output=True,
            check=False,
        )
    _git(repo, "checkout", "-q", "-B", f"variant-base/{variant_id}", "main")
    for t in before:
        dest = repo / TICKET_FILES[t]
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ref_dir / TICKET_FILES[t], dest)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", f"base for {variant_id}")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-B", f"variant/{variant_id}")
    (repo / v["file"]).write_text(edited)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"variant {variant_id}")
    _git(repo, "checkout", "-q", "main")
    key = f"VAR-{variant_id}"
    run = kit / "work" / "runs" / key
    run.mkdir(parents=True, exist_ok=True)
    (run / "base.txt").write_text(base + "\n")
    (run / "branch.txt").write_text(f"variant/{variant_id}\n")
    (run / "repo.txt").write_text(str(repo) + "\n")
    (run / "readiness.json").write_text(
        json.dumps({"acceptance_criteria": criteria(kit, v["ticket"])}, indent=2) + "\n"
    )
    info = {
        "id": variant_id,
        "kind": v["kind"],
        "ticket": v["ticket"],
        "file": v["file"],
        "why": v["why"],
        "bug_lines": bug_lines(reference, edited) if v["kind"] == "bug" else [],
    }
    (run / "variant.json").write_text(json.dumps(info, indent=2) + "\n")
    return info


def create_card(variant_id: str, kit: Path = KIT, kanban=hermes_kanban) -> str:
    key = f"VAR-{variant_id}"
    body = kit / "work" / "cards" / key / "reviewer.md"
    body.parent.mkdir(parents=True, exist_ok=True)
    body.write_text(f"Review variant {variant_id}: reserved for the host reviewer runner.\n")
    out = kanban(
        ["create", f"{key} · reviewer", "--body-file", str(body), "--assignee", "reviewer",
         "--idempotency-key", f"{key}:reviewer", "--json"]
    )  # fmt: skip
    return json.loads(out)["id"]


def score(variant_id: str, kit: Path = KIT, tolerance: int = 3) -> dict:
    run = kit / "work" / "runs" / f"VAR-{variant_id}"
    info = json.loads((run / "variant.json").read_text())
    review = json.loads((run / "review.json").read_text())
    d = review["decision"]
    blocking_ids = set(d["blocking"]) | set(d["blocking_unproven"])
    blocking = [f for f in review["findings"] if f["id"] in blocking_ids]
    caught = any(
        f["file"] == info["file"]
        and any(abs(f["line"] - n) <= tolerance for n in info["bug_lines"])
        for f in blocking
    )
    return {
        "id": variant_id,
        "kind": info["kind"],
        "caught": caught if info["kind"] == "bug" else None,
        "false_block": bool(blocking) if info["kind"] == "clean" else None,
        "blocking": [
            {k: f[k] for k in ("id", "severity", "confidence", "file", "line")} for f in blocking
        ],
        "bug_lines": info["bug_lines"],
        "findings_kept": len(review["findings"]),
        "cost_usd": review["cost_usd"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness.variants")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("prepare", "score"):
        sub.add_parser(name).add_argument("variant")
    sub.add_parser("card").add_argument("variant")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "prepare":
            print(json.dumps(prepare(args.variant), indent=2))
        elif args.cmd == "card":
            print(create_card(args.variant))
        else:
            print(json.dumps(score(args.variant), indent=2))
    except (HarnessError, OSError, KeyError, ValueError) as exc:
        print(f"harness.variants error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
