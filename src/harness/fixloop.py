"""D1: one bounded automatic fix pass.

When the gates fail, or a review proves a finding, the ticket used to stop for a human. With
`[fixloop] enabled = true` the host runner sends the failure back to the implementer **once**, on
the same branch and the same base, then runs the gates and a fresh review again. A second failure
blocks as before. Findings that are only unproven never start a pass.

How: the runner creates three new cards (implementer, gatekeeper, reviewer, titled "<KEY> · stage
(fix N)"), moves the ticket's `scribe` to wait for the new reviewer card, and archives the cards the
failure made obsolete. The count of passes per ticket lives in a ledger next to the trusted repos
(`~/.local/state/agent-harness/fix-ledger.json`), where the container cannot write it, so a worker
cannot reset it. The ledger entry is written before any card is created: a crash cannot grant a
second pass.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

from . import HarnessError, keys, mutation
from .loader import create_card, ticket_rule, write_rule
from .trusted import TRUSTED_ROOT

MAX_FEEDBACK_CHARS = 12000


def _derive_base(
    entry: dict, kit: Path, trusted_root: Path | None, names: tuple[str, ...]
) -> str | None:
    """merge-base(entry head, trusted main) in the host-only trusted repo, or None if unresolvable.

    The run folder is container-writable, so only its `repo.txt` is read, and only through the same
    validation the runner uses (an allowed repository); the answer itself comes from git.
    """
    from . import trusted
    from .gates import _git
    from .reviewer import read_run_files

    head, fb = entry.get("head"), entry.get("feedback_file")
    if not head or not fb or not re.fullmatch(r"[0-9a-f]{40}", str(head)):
        return None
    run = Path(fb).parent
    try:
        repo, _branch, _base = read_run_files(
            run, entry["key"], kit, kit / "work" / "fixture-repo", names
        )
        tr = trusted.trusted_repo(repo, trusted_root)
        if not tr.exists() or not trusted.has_commit(tr, head):
            return None
        out = _git(tr, "merge-base", head, trusted.trusted_main(tr)).strip()
    except (HarnessError, OSError):
        return None
    return out if re.fullmatch(r"[0-9a-f]{40}", out) else None


def migrate_legacy_bases(
    kit: Path,
    names: tuple[str, ...] = (),
    root: Path | None = None,
    trusted_root: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Give every ledger entry written before D7 a `base` (computed, never edited by hand).

    An unresolvable entry stays as it is, which fails safe. The change is written atomically after a
    copy of the old file is kept as `fix-ledger.json.bak`. A corrupt ledger raises (fails closed).
    """
    entries = read_ledger(root)
    changed, left = [], []
    for e in entries:
        if "base" in e:
            continue
        base = _derive_base(e, kit, trusted_root, names)
        if base:
            e["base"] = base
            changed.append({"key": e["key"], "retry": e.get("retry"), "base": base})
        else:
            left.append({"key": e["key"], "retry": e.get("retry")})
    if changed and not dry_run:
        path = ledger_path(root)
        shutil.copyfile(path, path.with_name(path.name + ".bak"))
        write_ledger(entries, root)
    return {"changed": changed, "left_alone": left, "dry_run": dry_run}


class StillBroken(HarnessError):
    """A stored proof still fails (or cannot be run) on the retry's head."""


def ledger_path(root: Path | None = None) -> Path:
    return (root or TRUSTED_ROOT).parent / "fix-ledger.json"


def read_ledger(root: Path | None = None) -> list[dict]:
    """Only a missing file is an empty ledger. Anything else (unreadable, corrupt) raises, so the
    card blocks instead of every ticket getting its pass count reset."""
    path = ledger_path(root)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise HarnessError(f"fix ledger {path} is unreadable: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise HarnessError(f"fix ledger {path} is corrupt: {exc}") from exc
    if not isinstance(data, list):
        raise HarnessError(f"fix ledger {path} is corrupt: not a list")
    return data


def write_ledger(entries: list[dict], root: Path | None = None) -> None:
    path = ledger_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries, indent=1))
    os.replace(tmp, path)


def proofs_dir(key: str, n: int, root: Path | None = None) -> Path:
    """Host-only copies of the proof tests behind a review-triggered pass (never `work/runs`)."""
    return (root or TRUSTED_ROOT).parent / "proofs" / key / str(n)


def check_proofs(feedback: dict) -> None:
    """Every proven finding must carry its proof test (file, id, source), or no pass is granted."""
    items = feedback.get("proven", [])
    if not items:
        raise HarnessError("a review-triggered pass needs at least one proven finding")
    for item in items:
        t = item.get("proof_test") or {}
        if not (t.get("test_file") and t.get("test_id") and t.get("test_source") is not None):
            raise HarnessError("a proven finding has no stored proof test; refusing a fix pass")


def store_proofs(key: str, n: int, feedback: dict, root: Path | None = None) -> int:
    d = proofs_dir(key, n, root)
    d.mkdir(parents=True, exist_ok=True)
    count = 0
    for item in feedback["proven"]:
        t = item["proof_test"]
        record = {**t, "finding_id": (item["finding"] or {}).get("id")}
        (d / f"{count}.json").write_text(json.dumps(record))
        count += 1
    return count


def load_proofs(entry: dict, root: Path | None = None) -> list[dict]:
    """The stored proofs of a ledger entry; fewer than expected (or none) is an error."""
    d = proofs_dir(entry["key"], entry["retry"], root)
    want = int(entry.get("proofs_expected", 0))
    found = []
    for i in range(want):
        try:
            found.append(json.loads((d / f"{i}.json").read_text()))
        except (OSError, ValueError) as exc:
            raise StillBroken(f"stored proof {i} of {entry['key']} is missing: {exc}") from exc
    return found


# the gatekeeper's block reason, and what the block report looks for to add its evidence (D25)
BASE_TESTS_BLOCK = "the fix pass edited or deleted tests that exist on base"


def appended_only(tr: Path, first_head: str, head: str, path: str) -> bool:
    """True when `path` at `head` is its text at `first_head` with whole lines added after it."""
    from .gates import _git

    listed = _git(tr, "ls-tree", "-r", "--name-only", "-z", head, "--", path).split("\0")
    if path not in listed:  # deleted by the fix pass
        return False
    before = _git(tr, "show", f"{first_head}:{path}")
    after = _git(tr, "show", f"{head}:{path}")
    return before.endswith("\n") and len(after) > len(before) and after.startswith(before)


def base_tests_changed(
    tr: Path, base: str, first_head: str, head: str, globs: list[str]
) -> list[str]:
    """Test files that exist on `base` and that the fix pass edited or deleted.

    A test the ticket added in its first attempt is not on `base`, so it can still be fixed; a test
    that was already on `base` may not be edited or deleted by the fix pass (a person decides).
    Lines added after the end of such a file are new tests beside the old ones, which stay as they
    were and still have to pass, so that alone is not an edit (Ubay Gonzalez, 2026-12-01).
    """
    from .gates import _git, is_test_file

    on_base = set(_git(tr, "ls-tree", "-r", "--name-only", "-z", base).split("\0"))
    changed = _git(
        tr, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
        first_head, head,
    ).split("\0")  # fmt: skip
    return sorted(
        p
        for p in changed
        if p and p in on_base and is_test_file(p, globs)
        and not appended_only(tr, first_head, head, p)
    )  # fmt: skip


def fix_pass_test_violations(
    runner, key: str, base: str, head: str, root: Path | None = None
) -> list[str]:
    """Base tests a retry edited or deleted, compared with the attempt's FIRST head; empty unless
    `key` is on a fix pass in this attempt (same base)."""
    entries = [e for e in attempt_entries(key, base, root) if e.get("head")]
    if not entries:
        return []
    globs = runner.cfg.get("commands", {}).get("test_globs", ["tests/*"])
    touched = base_tests_changed(runner.tr, base, entries[0]["head"], head, globs)
    approved = approved_test_files(key, base, head, root)
    return [f for f in touched if f not in approved]


def approved_test_files(key: str, base: str, head: str, root: Path | None = None) -> set[str]:
    """Files a person approved editing for exactly (key, base, head) (D13). Nothing else matches:
    not another head, not another base, not another file."""
    out: set[str] = set()
    for e in read_ledger(root):
        if (
            is_approval(e)
            and e.get("key") == key
            and e.get("base") == base
            and e.get("head") == head
        ):
            out.update(e.get("files") or [])
    return out


def record_test_edit_approval(
    key: str,
    base: str,
    head: str,
    files: list[str],
    reason: str,
    root: Path | None = None,
    now: str | None = None,
) -> dict:
    """Append an `approved_test_edit` entry. The operator runs this after a review file approves
    the exact edit. It is not a fix pass and never counts toward a budget. Refused: no reason, no
    files, or a base or head that is not a full commit sha."""
    keys.check_key(key)
    if not reason or not reason.strip():
        raise HarnessError("an approved test edit needs a reason (--reason)")
    if not files:
        raise HarnessError("an approved test edit needs the files it covers (--files)")
    for what, sha in (("base", base), ("head", head)):
        if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
            raise HarnessError(f"an approved test edit needs the {what} as a 40-character sha")
    entry = {
        "key": key,
        "approved_test_edit": True,
        "base": base,
        "head": head,
        "files": sorted(set(files)),
        "reason": reason.strip(),
        "at": now or time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    write_ledger([*read_ledger(root), entry], root)
    return entry


def passes_used(key: str, root: Path | None = None) -> int:
    """Every pass ever recorded for `key`: used to number the cards, never to decide a budget."""
    return sum(
        1 for e in read_ledger(root) if e["key"] == key and not is_reset(e) and not is_approval(e)
    )


def is_reset(entry: dict) -> bool:
    return entry.get("reset") is True


def is_approval(entry: dict) -> bool:
    """An `approved_test_edit` entry (D13): a person's decision, not a fix pass."""
    return entry.get("approved_test_edit") is True


def attempt_entries(key: str, base: str | None, root: Path | None = None) -> list[dict]:
    """The pass entries of one attempt: same key and the same base, after the latest reset of that
    key and base. An entry written before `base` was recorded matches every base, which fails safe
    (it can only use up budget); a reset with the same base clears it too."""
    out: list[dict] = []
    for e in read_ledger(root):
        if e["key"] != key:
            continue
        if is_approval(e):
            continue
        if is_reset(e):
            if e.get("base") == base:
                out = []
        elif "base" not in e or e["base"] == base:
            out.append(e)
    return out


def record_reset(
    key: str, base: str, reason: str, root: Path | None = None, now: str | None = None
) -> dict:
    """Append a `reset` entry: passes of (key, base) written before it stop counting (D11).

    The operator runs this after a review file approves it. It is visible in the ledger; nothing is
    deleted. A missing reason, key or base is refused.
    """
    keys.check_key(key)
    if not reason or not reason.strip():
        raise HarnessError("a reset needs a reason (--reason)")
    if not re.fullmatch(r"[0-9a-f]{40}", base or ""):
        raise HarnessError(f"a reset needs the base as a 40-character commit sha, got {base!r}")
    entry = {
        "key": key,
        "reset": True,
        "base": base,
        "reason": reason.strip(),
        "at": now or time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    write_ledger([*read_ledger(root), entry], root)
    return entry


def kind_used(key: str, base: str | None, trigger: str, root: Path | None = None) -> int:
    return sum(1 for e in attempt_entries(key, base, root) if e["trigger"] == trigger)


_TITLE = re.compile(r"^(?P<key>.+?) · (?P<stage>[a-z]+)(?: \(fix (?P<n>\d+)\))?$")


def current_cards(key: str, cards: list[dict]) -> dict[str, dict]:
    """The live card of each stage: the highest-numbered `(fix N)` card, else the original."""
    best: dict[str, tuple[int, dict]] = {}
    for c in cards:
        m = _TITLE.match(c["title"])
        if not m or m["key"] != key or c["status"] == "archived":
            continue
        n = int(m["n"] or 0)
        if m["stage"] not in best or n > best[m["stage"]][0]:
            best[m["stage"]] = (n, c)
    return {stage: c for stage, (n, c) in best.items()}


def settings(cfg: dict) -> tuple[bool, int]:
    """(enabled, passes allowed per kind). A ticket attempt gets that many gate-triggered passes
    and that many review-triggered passes, so never more than two kinds of one each."""
    fl = cfg.get("fixloop", {})
    return bool(fl.get("enabled", False)), int(fl.get("max_per_kind", fl.get("max_retries", 1)))


def gate_feedback(report: dict) -> dict:
    """The failing fields of gates.json, without the passing ones."""
    ok = (True, [], {}, None, "")
    return {"failing": {k: v for k, v in report.items() if k != "passed" and v not in ok}}


def review_feedback(report: dict) -> dict:
    """The proven findings with their failing proof tests (never the unproven ones)."""
    d = report["decision"]
    ids = list(d["blocking"])
    proofs = {p["finding_id"]: p for p in report.get("proofs", [])}
    findings = {f["id"]: f for f in report.get("findings", [])}
    return {
        "proven": [
            {
                "finding": findings.get(i),
                "proof_test": {
                    k: proofs.get(i, {}).get(k) for k in ("test_file", "test_id", "test_source")
                },
            }
            for i in ids
        ]
    }


def _clip(feedback: dict) -> dict:
    text = json.dumps(feedback, indent=1)
    if len(text) <= MAX_FEEDBACK_CHARS:
        return feedback
    return {"truncated": True, "text": text[:MAX_FEEDBACK_CHARS]}


def _common(key: str, repo: Path, run: Path) -> str:
    return (
        f"Ticket {key}, fix pass. Work folder: {run}. Repository: {repo} (local only; never push, "
        f"never add a remote).\n{ticket_rule(run)}{write_rule('implementer')}\n"
        "Finish by calling kanban_complete "
        "with a short summary and the stage's JSON as metadata, or kanban_block with a reason.\n\n"
    )


def implementer_body(key: str, n: int, repo: Path, run: Path, kit: Path) -> str:
    return _common(key, repo, run) + (
        f"The first attempt failed. Read {run}/fix-{n}.json with the file tool: it lists what "
        "failed (the failing gate fields, or proven review findings with the failing test that "
        f"proves each one). Fix it on the existing branch only: run `git -C {repo} checkout "
        f"harness/{key}` (never create another branch, never change `main`, never change "
        f"{run}/base.txt). Fix the code, and the tests where the problem is a missing or wrong "
        "test; run the project's lint and the tests; commit on that branch; finally run "
        f"`git -C {repo} checkout --detach` so no branch stays checked out. This is the only fix "
        f"pass: if you cannot fix it, call kanban_block. Rewrite {run}/implement.json (schema "
        f"{kit}/schemas/implement.json) for the whole branch and pass it as metadata."
    )


RESERVED = "Reserved for the host runner: do not work this card.\n"


def request_fix(
    runner,
    key: str,
    cid: str,
    trigger: str,
    feedback: dict,
    repo: Path,
    root: Path | None = None,
    *,
    base: str,
) -> bool:
    """Set up a fix pass for `key`, if this attempt (key and base) has not used that kind's pass.

    One gate-triggered and one review-triggered pass per attempt, in either order, never two of
    the same kind. False means: block as before (the caller does that).
    """
    enabled, per_kind = settings(runner.cfg)
    if not enabled:
        return False
    try:
        used = passes_used(key, root)
        spent = kind_used(key, base, trigger, root)
    except HarnessError as exc:  # fail closed: no pass, the caller blocks as today
        print(f"fix loop refused for {key}: {exc}", file=sys.stderr)
        return False
    if spent >= per_kind:
        return False
    if not runner.cfg.get("gatekeeper", {}).get("host", False):
        return False  # the retry gates must be run by the host, not by a model
    live = current_cards(key, json.loads(runner.kanban(["list", "--json"])))
    old = {
        s: live[s]["id"] for s in ("implementer", "gatekeeper", "reviewer", "scribe") if s in live
    }
    if len(old) < 4 or cid not in old.values():
        return False
    if trigger == "review":  # validate first: a refused pass must not use up the ticket's one pass
        try:
            check_proofs(feedback)
        except HarnessError as exc:
            print(f"fix loop refused for {key}: {exc}", file=sys.stderr)
            return False
    n = used + 1
    run = runner.kit / "work" / "runs" / key
    entry = {
        "key": key,
        "retry": n,
        "base": base,
        "trigger": trigger,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "failed_card": cid,
        "head": getattr(runner, "sha", None),
        "feedback_file": str(run / f"fix-{n}.json"),
        "proofs_expected": len(feedback.get("proven", [])) if trigger == "review" else 0,
    }
    write_ledger([*read_ledger(root), entry], root)  # first: a crash cannot grant a second pass
    if trigger == "review":
        store_proofs(key, n, feedback, root)
    for name in ("gates", "review"):  # keep the first run's reports; the retry writes new ones
        src = run / f"{name}.json"
        if src.exists():
            shutil.copyfile(src, run / f"{name}-{n}.json")
            src.unlink()
    log = run / mutation.LOG_NAME  # D19: the first run's mutation output is kept as well
    if log.is_file() and not log.is_symlink():
        shutil.copyfile(log, run / f"mutation-output-{n}.log")
    (run / f"fix-{n}.json").write_text(
        json.dumps({"retry": n, "trigger": trigger, "feedback": _clip(feedback)}, indent=2) + "\n"
    )
    cdir = runner.kit / "work" / "cards" / key
    cdir.mkdir(parents=True, exist_ok=True)

    def card(stage: str, body: str, parent: str) -> str:
        name = f"{stage}-fix{n}"
        (cdir / f"{name}.md").write_text(body)
        return create_card(
            runner.kanban,
            f"{key} · {stage} (fix {n})",
            cdir / f"{name}.md",
            f"{key}:{name}",
            assignee=stage,
            parents=[parent],
            workspace=f"dir:{repo}",
        )

    impl = card("implementer", implementer_body(key, n, repo, run, runner.kit), old["implementer"])
    gate = card("gatekeeper", RESERVED, impl)
    rev = card("reviewer", RESERVED, gate)
    runner.kanban(["unlink", old["reviewer"], old["scribe"]])
    runner.kanban(["link", rev, old["scribe"]])
    entry.update(cards={"implementer": impl, "gatekeeper": gate, "reviewer": rev})
    write_ledger([*read_ledger(root)[:-1], entry], root)
    if cid != old["reviewer"]:  # a gate failure: the first reviewer card will never run
        runner.kanban(["archive", old["reviewer"]])
    try:  # the failed card is claimed by the runner; a card that is not cannot be blocked
        runner.kanban(
            ["block", cid, "--kind", "transient", f"{key}: fix pass {n} requested ({trigger})"]
        )
    except HarnessError as exc:
        print(f"could not block {cid} before archiving it: {exc}", file=sys.stderr)
    runner.kanban(["archive", cid])
    return True


__all__ = ["StillBroken", "gate_feedback", "migrate_legacy_bases", "request_fix", "review_feedback"]
