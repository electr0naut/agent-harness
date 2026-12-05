"""Host-side reviewer runner (option c). Stdlib only.

One pass: lock, take one ready `reviewer` card, claim it, find defects with Qwen (Hermes `reviewer`
profile), filter, refute and prove with `claude -p` on the host (BUILD_SPEC 6.2, medium-risk path), decide,
then complete or block the card. Credentials stay on the host: nothing here writes into the container
except through `kanban` commands. Never pushes.
"""  # noqa: E501

from __future__ import annotations

import argparse
import fcntl
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from . import (
    HarnessError,
    alert,
    claude_wait,
    copies,
    decisions,
    fallback,
    fixloop,
    hostkit,
    jobs,
    keys,
    pipeline,
    publish,
    queue,
    records,
    repos,
    risk,
    runner_status,
    signing,
    specs,
    statefile,
    trusted,
)
from .gates import GIT_SAFE, deps_dir, id_substitutions, run_cmd, worktree

KIT = Path("/srv/lab/agent-harness")  # the work folder lives here; the CODE does not have to
CODE_ROOT = (
    hostkit.code_root()
)  # where this package was loaded from: schemas and config come from here
Kanban = Callable[[list[str]], str]
Find = Callable[[str], str]
Claude = Callable[[str, dict, Path | None, list[str] | None], tuple[dict, float]]
T = TypeVar("T")


class RunFileError(HarnessError):
    """A run-folder file (written by a container worker) is not trusted: a human must look."""


class BudgetError(HarnessError):
    """The next paid call would push the card over its spending cap."""


# A reviewer step that fails with one of these (the finder's process errored or timed out, a
# model's output does not validate) is run once more at once (`Runner.retry_once`). A limit, the
# budget and an untrusted input are not failures of the step and are never retried here. A
# `claude -p` fault already has its own retry, the whole review after five minutes (D27), and the
# second model its own re-ask and call limit (D27 part 2): those keep their policy.
STEP_FAILURES = (HarnessError, OSError, ValueError, KeyError, subprocess.SubprocessError)
NOT_RETRIED = (
    claude_wait.ClaudeLimit,
    claude_wait.ClaudeFault,
    fallback.FallbackFault,
    BudgetError,
    RunFileError,
    specs.SpecInputError,
    copies.CopyError,
    fixloop.StillBroken,
)


# ---------- small helpers ----------


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *GIT_SAFE, *args], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise HarnessError(f"git {' '.join(args)} failed in {repo}: {proc.stderr.strip()}")
    return proc.stdout


def changed_lines(repo: Path, base: str, head: str) -> dict[str, set[int]]:
    """{file: lines added or changed in head}, from `git diff -U0` hunk headers."""
    out: dict[str, set[int]] = {}
    current = None
    for line in _git(
        repo, "diff", "--no-ext-diff", "--no-textconv", "-U0", base, head
    ).splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
            out.setdefault(current, set())
        elif line.startswith("@@") and current:
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", line)
            if m:
                start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
                out[current].update(range(start, start + count))
    return out


class DiffTooLarge(RunFileError):
    """A part of the diff cannot be shown to the finder in one piece: block, never review half."""


def _split_hunks(path: str, text: str, limit: int) -> list[str]:
    """One file's diff as pieces of at most `limit` characters: whole hunks, each with a header."""
    if len(text) <= limit:
        return [text]
    head, sep, rest = text.partition("\n@@ ")
    pieces = [f"{head}\n@@ {h}" for h in rest.split("\n@@ ")] if sep else [text]
    for piece in pieces:
        if len(piece) > limit:
            raise DiffTooLarge(
                f"diff too large to review: one hunk of {path} is {len(piece)} characters "
                f"(limit {limit})"
            )
    return pieces


def pack_diff(files: list[tuple[str, str]], limit: int) -> list[str]:
    """Pack per-file diffs into chunks of at most `limit` characters, in order; a file that does
    not fit is split by hunks. Every character of every file lands in exactly one chunk."""
    chunks: list[str] = []
    cur = ""
    for path, text in files:
        for piece in _split_hunks(path, text, limit):
            if cur and len(cur) + len(piece) > limit:
                chunks.append(cur)
                cur = ""
            cur += piece
    if cur:
        chunks.append(cur)
    return chunks


_EXPORT = "export default "


def _not_json(constant: str):
    raise ValueError(f"{constant} is not JSON")


def data_only(repo: Path, head: str, path: str) -> str | None:
    """None when `path` AT THE COMMIT `head` is a module that holds only data; else why not (D18).

    Data only: a regular file whose whole text, stripped, is `export default `, then one JSON
    object or array, then at most one `;`. Read as bytes from the commit, never from a worktree.
    """

    def run(*args: str) -> bytes:
        proc = subprocess.run(
            ["git", "-C", str(repo), *GIT_SAFE, *args], capture_output=True, check=False
        )
        if proc.returncode != 0:
            raise HarnessError(f"git {args[0]} failed in {repo}")
        return proc.stdout

    entry = run("ls-tree", "-z", head, "--", f":(literal){path}")
    if not entry:
        return "not present at the head"
    if not entry.startswith(b"100644 blob "):  # a symlink's text is not the code a page loads
        return "not a regular, non-executable file"
    try:
        text = run("show", "--no-textconv", f"{head}:{path}").decode("utf-8").strip()
    except UnicodeDecodeError:
        return "not valid UTF-8"
    if not text.startswith(_EXPORT):
        return "does not start with `export default `"
    literal = text[len(_EXPORT) :].removesuffix(";")
    try:
        value = json.loads(literal, parse_constant=_not_json)
    except (ValueError, RecursionError) as exc:
        return f"what follows `export default ` is not one JSON value: {str(exc)[:120]}"
    if not isinstance(value, dict | list):
        return "the exported value is not an object or an array"
    return None


def review_diff(repo: Path, base: str, head: str, cfg: dict) -> dict:
    """The diff the finder reviews, in chunks, and what was left out.

    `[review] diff_exclude` globs (generated or vendored files) are left out and listed with their
    sizes; `[review] max_diff_chars` is the size of one chunk. Nothing is ever cut silently.
    """
    review = cfg.get("review", {})
    limit = int(review.get("max_diff_chars", 60000))
    globs = list(review.get("diff_exclude", []))
    modules = set(repos.data_modules(cfg))
    names = _git(
        repo,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--name-only",
        "-z",
        base,
        head,
    ).split("\0")
    kept, excluded = [], []
    for name in filter(None, names):
        one = _git(
            repo,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "-U5",
            base,
            head,
            "--",
            f":(literal){name}",
        )
        if name in modules:
            why = data_only(repo, head, name)
            if why is None:
                excluded.append({"path": name, "chars": len(one), "data_only": True})
                continue
            print(f"data_modules: {name} is reviewed like any other file: {why}", file=sys.stderr)
        if any(risk.matches(name, g) for g in globs):
            excluded.append({"path": name, "chars": len(one)})
        else:
            kept.append((name, one))
    return {
        "files": [n for n, _ in kept],
        "chunks": pack_diff(kept, limit),
        "excluded": excluded,
        "diff_chars": sum(len(t) for _, t in kept),
    }


def changed_paths(repo: Path, base: str, head: str) -> list[str]:
    """Every path the diff touches, on both sides: a deleted file is listed, and a rename shows up
    as the old name plus the new one (`--no-renames`). `changed_lines` only sees added lines."""
    out = _git(
        repo,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--name-only",
        "--no-renames",
        "-z",
        base,
        head,
    )
    return [p for p in out.split("\0") if p]


def changed_line_count(repo: Path, base: str, head: str) -> int:
    """Lines added plus deleted by the diff (binary files count 0; their paths still classify)."""
    out = _git(
        repo, "diff", "--no-ext-diff", "--no-textconv", "--numstat", "--no-renames", base, head
    )
    total = 0
    for line in out.splitlines():
        added, deleted, _ = (line.split("\t", 2) + ["", "", ""])[:3]
        total += (int(added) if added.isdigit() else 0) + (int(deleted) if deleted.isdigit() else 0)
    return total


def touched_base_tests(repo: Path, base: str, head: str, globs: list[str]) -> list[str]:
    """Test files that exist on `base` and were modified or deleted by the branch."""
    from .gates import is_test_file

    out = _git(
        repo,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--name-status",
        "-z",
        base,
        head,
    )
    parts = [p for p in out.split("\0") if p]
    pairs = zip(parts[::2], parts[1::2], strict=False)
    return sorted(p for st, p in pairs if st in ("M", "D") and is_test_file(p, globs))


def parse_json_objects(text: str) -> list[dict]:
    """Every top-level balanced {...} object in `text`, in order (prose around them is ignored)."""
    out: list[dict] = []
    pos = text.find("{")
    while pos != -1:
        depth, in_str, esc, end = 0, False, False, None
        for i in range(pos, len(text)):
            ch = text[i]
            if in_str:
                esc = (ch == "\\") and not esc
                if ch == '"' and not esc:
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        obj = None
        if end is not None:
            try:
                obj = json.loads(text[pos : end + 1])
            except ValueError:
                obj = None
        if isinstance(obj, dict):
            out.append(obj)
            pos = text.find("{", end + 1)
        else:
            pos = text.find("{", pos + 1)
    return out


def parse_json_object(text: str) -> dict:
    """First balanced {...} object in `text` (model output may carry prose around it)."""
    objs = parse_json_objects(text)
    if not objs:
        raise HarnessError(f"no JSON object in model output: {text[:200]!r}")
    return objs[0]


def validate(value, schema: dict, path: str = "$") -> None:
    """Minimal JSON Schema check for the kit's schemas (type, required, enum, range, additionalProperties, pattern)."""  # noqa: E501
    t = schema.get("type")
    if isinstance(t, list):  # a nullable field: ["string", "null"]
        if value is None and "null" in t:
            return
        t = next((k for k in t if k != "null"), None)
    kinds = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}
    if t in kinds and (
        not isinstance(value, kinds[t]) or (t == "integer" and isinstance(value, bool))
    ):
        raise HarnessError(f"{path}: expected {t}, got {type(value).__name__}")
    if "enum" in schema and value not in schema["enum"]:
        raise HarnessError(f"{path}: {value!r} not in {schema['enum']}")
    if t == "string" and "pattern" in schema and not re.search(schema["pattern"], value):
        raise HarnessError(f"{path}: {value!r} does not match {schema['pattern']}")
    if t == "integer":
        if "minimum" in schema and value < schema["minimum"]:
            raise HarnessError(f"{path}: {value} below {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise HarnessError(f"{path}: {value} above {schema['maximum']}")
    if t == "object":
        for k in schema.get("required", []):
            if k not in value:
                raise HarnessError(f"{path}: missing {k!r}")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(props)
            if extra:
                raise HarnessError(f"{path}: unexpected {sorted(extra)}")
        for k, sub in props.items():
            if k in value:
                validate(value[k], sub, f"{path}.{k}")
    if t == "array":
        for i, item in enumerate(value):
            validate(item, schema.get("items", {}), f"{path}[{i}]")


_BRANCH = keys.BRANCH_RE
_SHA = re.compile(r"[0-9a-f]{40}")


def pick_card(runner, cards: list[dict], who: str) -> tuple[dict | None, str, list[str]]:
    """(first card whose title names a readable ticket key, that key, ids of cards blocked here).

    A card the runner can't read blocks that card (`needs_input`, with the reason) and the pass
    goes on to the next one: a single bad card must never stop the runner (D11).
    """
    blocked: list[str] = []
    for card in cards:
        try:
            return card, keys.key_from_title(card["title"]), blocked
        except HarnessError as exc:
            runner.kanban(["block", card["id"], "--kind", "needs_input", f"{who}: {exc}"])
            blocked.append(f"blocked {card['id']}")
    return None, "", blocked


def read_run_files(
    run_dir: Path, key: str, kit: Path, default_repo: Path, extra_repos: tuple[str, ...] = ()
) -> tuple[Path, str, str]:
    """(repo, head branch, base sha) from files a container worker could have written.

    Nothing from them reaches git or the filesystem until it passes these checks.
    """
    names = ("fixture-repo", "variant-repo", *extra_repos)
    candidates = [kit / "work" / n for n in dict.fromkeys(names)] + [default_repo]
    for c in candidates:  # work/ is writable from the container: a symlink could redirect us
        if c.is_symlink():
            raise RunFileError(f"{c.name} is a symlink; refusing to use it as a repository")
    allowed = {c.resolve() for c in candidates}
    repo = default_repo
    repo_file = run_dir / "repo.txt"
    if repo_file.exists():
        raw = repo_file.read_text().strip()
        if not raw or Path(raw).resolve() not in allowed:
            raise RunFileError("repo.txt does not name an allowed repository")
        repo = Path(raw).resolve()
    branch_file = run_dir / "branch.txt"
    head = branch_file.read_text().strip() if branch_file.exists() else f"harness/{key}"
    if not _BRANCH.fullmatch(head):
        raise RunFileError("branch.txt is not a harness/ or variant/ branch name")
    base = (run_dir / "base.txt").read_text().strip()
    if not _SHA.fullmatch(base):
        raise RunFileError("base.txt is not a 40-character commit sha")
    return repo, head, base


def read_criteria(run_dir: Path, key: str, root: Path | None) -> list[dict]:
    """The acceptance criteria a gate or a review checks the work against, as {id, text} items.

    From the host's own text of the ticket when it has `- ACn:` items: readiness.json is written by
    triage, a model, in a folder a worker can write. Without them (a fixture run) from
    readiness.json, whose shape is checked first.
    """
    try:
        own = specs.ticket_criteria(specs.read_ticket(key, root))
    except specs.SpecInputError:
        own = []
    if own:
        return own
    try:
        data = json.loads((run_dir / "readiness.json").read_text())
    except (OSError, ValueError) as exc:
        raise RunFileError(f"readiness.json cannot be read: {exc}") from exc
    acs = data.get("acceptance_criteria") if isinstance(data, dict) else None
    if not isinstance(acs, list) or not all(
        isinstance(a, dict) and isinstance(a.get("id"), str) and isinstance(a.get("text"), str)
        for a in acs
    ):
        raise RunFileError(
            "readiness.json does not give acceptance_criteria as a list of {id, text} objects"
        )
    return acs


def load_schema(name: str, code_root: Path = CODE_ROOT) -> dict:
    return json.loads((code_root / "schemas" / f"{name}.json").read_text())


def safe_rel_path(root: Path, rel: str, globs: list[str]) -> Path | None:
    """`rel` (model output) as a path inside `root` that matches the test globs, else None."""
    if not rel or rel.startswith("-") or Path(rel).is_absolute() or ".." in Path(rel).parts:
        return None
    if not any(fnmatch.fnmatch(rel, g) for g in globs):
        return None
    p = (root / rel).resolve()
    return p if p.is_relative_to(root.resolve()) else None


def copy_nofollow(src_root: Path, dest_root: Path, rel: str) -> None:
    """Copy one file between two container-writable trees without ever following a symlink.

    Each path component is opened relative to its parent with O_NOFOLLOW, so a worker cannot swap a
    directory for a symlink between a check and the copy.
    """
    parts = Path(rel).parts
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    sfd = os.open(src_root, os.O_RDONLY | os.O_DIRECTORY)
    dfd = os.open(dest_root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            nfd = os.open(part, flags, dir_fd=sfd)
            os.close(sfd)
            sfd = nfd
            try:
                os.mkdir(part, 0o755, dir_fd=dfd)
            except FileExistsError:
                pass
            nfd = os.open(part, flags, dir_fd=dfd)
            os.close(dfd)
            dfd = nfd
        src = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=sfd)
        try:
            dst = os.open(
                parts[-1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644, dir_fd=dfd
            )
            try:
                while chunk := os.read(src, 65536):
                    os.write(dst, chunk)
            finally:
                os.close(dst)
        finally:
            os.close(src)
    finally:
        os.close(sfd)
        os.close(dfd)


def write_nofollow(root: Path, rel: str, text: str) -> None:
    """Write one file under `root` without ever following a symlink (see copy_nofollow)."""
    parts = Path(rel).parts
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            try:
                os.mkdir(part, 0o755, dir_fd=dfd)
            except FileExistsError:
                pass
            nfd = os.open(part, flags, dir_fd=dfd)
            os.close(dfd)
            dfd = nfd
        fd = os.open(
            parts[-1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644, dir_fd=dfd
        )
        try:
            os.write(fd, text.encode())
        finally:
            os.close(fd)
    finally:
        os.close(dfd)


_FIRST_E = re.compile(r"^E\s+(\S.*)$", re.M)


def proof_outcome(
    xml_path: Path, finding_failure: str, failure_types: tuple[str, ...] = ()
) -> tuple[bool | None, str]:
    """True only for a real assertion failure (or an exception the finding itself names).

    Errors (setup problems), NameError/ImportError in the test and the like give None.
    `failure_types` are JUnit `type` values that are assertion failures for the runner in use
    (`review.proof_failure_types`; Vitest reports `AssertionError`). Syntax errors, import errors
    and timeouts have other types, so they never count.
    """
    try:
        root = ET.parse(xml_path).getroot()
    except (OSError, ET.ParseError) as exc:
        return None, f"no readable junit report: {exc}"
    cases = list(root.iter("testcase"))
    if len(cases) > 1:  # runners that filter by name list the other tests as skipped
        cases = [c for c in cases if c.find("skipped") is None]
    if len(cases) != 1:
        return None, f"expected one test case, saw {len(cases)}"
    case = cases[0]
    if case.find("error") is not None:
        return None, "test errored (setup or collection), not a failed assertion"
    failure = case.find("failure")
    if failure is None:
        return False, "test passed"
    text = (failure.get("message") or "") + "\n" + (failure.text or "")
    m = _FIRST_E.search(text)
    first = m.group(1) if m else (failure.get("message") or "")
    if failure.get("type") in failure_types:
        return True, f"{failure.get('type')}: assertion failed"
    if re.match(r"(assert\b|AssertionError)", first):
        return True, "assertion failed"
    if re.match(r"(Failed:\s*)?DID NOT RAISE\b", first):
        return True, "expected exception not raised"
    # the name may carry its module: Python prints `_csv.Error` where a finding says `csv.Error`
    exc = re.match(r"(?:(?:[A-Za-z_]\w*\.)+\w*|[A-Za-z_]\w*)(Error|Exception)\b", first)
    if exc and (exc.group(0) in finding_failure or exc.group(0).lstrip("_") in finding_failure):
        return True, f"{exc.group(0)} named in the finding"
    return None, f"test failed with {first[:80]!r}, not an assertion"


def advance_main(
    repo: Path, key: str, base: str, work_dir: Path, trusted_root: Path | None = None
) -> None:
    """Approve `harness/<KEY>`: move the host-only trusted `main`, then mirror it into the work repo."""  # noqa: E501
    trusted.approve(repo, work_dir, key, base, trusted_root)


def keep_record(runner, key: str, kind: str, data: dict) -> None:
    """D20: the host's own copy of what it decided on, for evidence. A failure here never changes
    the decision: the card goes on as it would have."""
    try:
        records.save(key, kind, data, runner.trusted_root)
    except (HarnessError, OSError, TypeError, ValueError) as exc:
        print(f"could not keep the {kind} record of {key}: {exc}", file=sys.stderr)


CARD_METADATA_BYTES = 60_000  # Linux refuses one argument over 131,072 bytes


def card_metadata(report: dict, limit: int = CARD_METADATA_BYTES) -> str:
    """The report as the card's metadata, cut to fit one command-line argument. The whole report
    stays in the run folder and the host record; the card names what was left out."""
    text = json.dumps(report)
    if len(text.encode()) <= limit:
        return text
    left_out: dict[str, int] = {}
    mutation = report.get("mutation")
    if isinstance(mutation, dict) and isinstance(mutation.get("survivors"), list):
        # the tests that cover each survivor are most of a large gate report
        slim = [{k: v for k, v in s.items() if k != "tests"} for s in mutation["survivors"]]
        left_out["mutation.survivors[].tests"] = len(
            json.dumps([s.get("tests") for s in mutation["survivors"]]).encode()
        )
        report = {**report, "mutation": {**mutation, "survivors": slim}}
    sizes = {k: len(json.dumps(v).encode()) for k, v in report.items()}
    for k in sorted(sizes, key=lambda k: sizes[k], reverse=True):
        if sum(sizes[j] for j in sizes if j not in left_out) <= limit - 2_000:
            break
        left_out[k] = sizes[k]
    kept = {k: v for k, v in report.items() if k not in left_out}
    return json.dumps({**kept, "left_out_of_card_bytes": left_out})


def complete_card(kanban, cid: str, summary: str, report: dict) -> str:
    """Complete the card, or block it with the reason when the board refuses the call. A pass
    that only fails here leaves the card reading "running" with nobody at work on it."""
    try:
        kanban(["complete", cid, "--summary", summary, "--metadata", card_metadata(report)])
    except (HarnessError, OSError, subprocess.SubprocessError) as exc:
        kanban(
            ["block", cid, "--kind", "needs_input",
             f"{summary}, but the card could not be completed: {str(exc)[:300]}; "
             "the result is in the run folder and the host record"]
        )  # fmt: skip
        return f"blocked {cid}"
    return f"completed {cid}"


def _attempts_path(kit: Path) -> Path:
    return kit / "work" / "reviewer-attempts.json"


def attempts(kit: Path) -> dict:
    try:
        return json.loads(_attempts_path(kit).read_text())
    except (OSError, ValueError):
        return {}


def save_attempts(kit: Path, data: dict) -> None:
    p = _attempts_path(kit)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(p)


# ---------- pipeline steps ----------


def filter_findings(findings: list[dict], cfg: dict, changed: dict[str, set[int]]):
    """6.2 step 2: drop low confidence, files outside the diff, lines too far from a changed line."""  # noqa: E501
    rev = cfg.get("review", {})
    min_conf = int(rev.get("min_confidence", 50))
    tol = int(rev.get("line_tolerance", 3))
    kept, dropped = [], []
    for f in findings:
        if f["confidence"] < min_conf:
            dropped.append({"id": f["id"], "why": "low confidence"})
        elif f["file"] not in changed:
            dropped.append({"id": f["id"], "why": "file not in diff"})
        elif not any(abs(f["line"] - ln) <= tol for ln in changed[f["file"]]):
            dropped.append({"id": f["id"], "why": "line not near a changed line"})
        else:
            kept.append(f)
    return kept, dropped


SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2}


def over_limit(kept: list[dict], cfg: dict) -> list[str]:
    """`[review] max_findings`: the ids of the findings beyond the limit, least serious first out.

    The limit bounds what one ticket's review can cost. A finding beyond it is not refuted or
    proved, and is then treated like one the budget skipped: a serious one blocks, it is never
    approved unreviewed."""
    limit = cfg.get("review", {}).get("max_findings")
    if limit is None:
        return []
    if type(limit) is not int or limit < 1:
        raise HarnessError(f"[review] max_findings must be a whole number above 0: {limit!r}")

    def rank(f: dict) -> tuple[int, int]:  # a contradicted criterion ranks as high at least
        order = SEVERITY_ORDER.get(f["severity"], 3)
        return (min(order, 1) if f.get("contradicts_ac") else order, -f["confidence"])

    ranked = sorted(kept, key=rank)
    return [f["id"] for f in ranked[limit:]]


EFFORTS = ("low", "medium", "high", "xhigh", "max")


def step_settings(cfg: dict, step: str | None) -> dict:
    """The model and effort of `[claude.steps.<step>]`, as keyword arguments for the Claude call."""
    table = cfg.get("claude", {}).get("steps", {}).get(step, {}) if step else {}
    out = {}
    for name in ("model", "effort"):
        value = table.get(name)
        if value is None:
            continue
        if not isinstance(value, str) or not value or value.startswith("-"):
            raise HarnessError(f"[claude.steps.{step}] {name} must be a name: {value!r}")
        if name == "effort" and value not in EFFORTS:
            raise HarnessError(
                f"[claude.steps.{step}] effort must be one of {', '.join(EFFORTS)}: {value!r}"
            )
        out[name] = value
    return out


def excerpt(repo: Path, head: str, file: str, line: int, radius: int = 20) -> str:
    lines = _git(repo, "show", "--no-textconv", f"{head}:{file}").splitlines()
    lo, hi = max(0, line - 1 - radius), min(len(lines), line + radius)
    return "\n".join(f"{n + 1}: {lines[n]}" for n in range(lo, hi))


def decide(findings, refutations, proofs, cfg) -> dict:
    """6.2 step 5. `proofs` maps finding id -> {"proven": bool|None}; None = no test was written.
    A finding that names a contradicted acceptance criterion is decided like a high one, whatever
    its severity (`risk.serious`)."""
    block_conf = int(cfg.get("review", {}).get("confidence_block", 80))
    out = {"blocking": [], "blocking_unproven": [], "notes": []}
    for f in findings:
        ref = refutations.get(f["id"], {}).get("verdict", "unsure")
        proof = proofs.get(f["id"], {}).get("proven")
        if not risk.serious(f):
            out["notes"].append(f["id"])
        elif proof is True:
            out["blocking"].append(f["id"])
        elif proof is False or ref == "refuted":
            out["notes"].append(f["id"])
        elif ref == "stands" and f["confidence"] >= block_conf:
            out["blocking_unproven"].append(f["id"])
        else:
            out["notes"].append(f["id"])
    return out


class Runner:
    def __init__(
        self,
        cfg: dict,
        kanban: Kanban,
        find: Find,
        claude: Claude,
        repo: Path,
        kit: Path = KIT,
        trusted_root: Path | None = None,
        code_root: Path | None = None,
        send: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.time,
        second: fallback.Second | None = None,
    ):
        self.trusted_root = trusted_root
        # D27 part 2: `second` reviews when Claude is at its limit; `second_since` is set while
        # it does (the time Claude's limit began), and `second_pack` holds the sources it reads
        self.second, self.second_since, self.second_pack = second, None, ""
        self.second_tried, self.second_authors = False, []
        self.send, self.clock = send, clock
        self.events: list[str] = []  # D27: what STATE.md's "what changed" should say
        self.cfg, self.kanban, self.find, self.claude = cfg, kanban, find, claude
        self.base_cfg = cfg  # `cfg` becomes base plus the repo's overlay once a run is attached
        self.repo, self.default_repo, self.kit = repo, repo, kit
        self.code_root = code_root or CODE_ROOT  # schemas and overlays: never from the work folder
        self.cost = 0.0
        self.retries: list[dict] = []  # this review run's retried steps (`retry_once`)

    def retry_once(self, step: str, call: Callable[..., T], *args) -> T:
        """Run one reviewer step; when it fails, run it once more before the failure counts. One
        retry per step per review run, never a loop: a second failure of the same step is final.
        Each retry is recorded in `self.retries`, which the review report carries."""
        try:
            return call(*args)
        except NOT_RETRIED:
            raise
        except STEP_FAILURES as exc:
            if self.second_since is not None or any(r["step"] == step for r in self.retries):
                raise
            entry = {"step": step, "error": " ".join(str(exc).split())[:300]}
            self.retries.append(entry)
            print(f"reviewer step {step} failed, retrying once: {entry['error']}", file=sys.stderr)
        try:
            out = call(*args)
        except Exception as again:
            entry.update(outcome="failed", retry_error=" ".join(str(again).split())[:300])
            raise
        entry["outcome"] = "succeeded"
        return out

    def retry_note(self) -> str:
        """For a block message: the steps that failed again after their retry."""
        failed = [r for r in self.retries if r.get("outcome") == "failed"]
        return "".join(f" (step {r['step']} failed twice; first: {r['error']})" for r in failed)

    # --- claude steps ---
    def _claude(
        self,
        prompt: str,
        schema: dict,
        cwd: Path | None = None,
        tools: list[str] | None = None,
        budget: float | None = None,
        step: str | None = None,
    ):
        """One Claude call. `budget` (the spec pass only) replaces the per-call limit for this call;
        the card's overall budget still applies. `step` names the `[claude.steps.<step>]` table
        whose model and effort this call uses; a step with no table runs on `[claude] model`. On
        the fallback (D27 part 2) the same question goes to the second model, with the sources in
        place of the file tool, and costs nothing."""
        if self.second_since is not None:
            return self.second.call(fallback.NO_TOOLS + prompt + self.second_pack, schema)
        cap = float(self.cfg.get("review", {}).get("max_usd_per_card", 3.0))
        per_call = budget or float(self.cfg.get("claude", {}).get("max_usd_per_call", 0.75))
        if self.cost + per_call > cap:
            raise BudgetError(
                f"review budget of ${cap:.2f} per card would be exceeded (spent ${self.cost:.2f})"
            )
        extra = step_settings(self.cfg, step)
        if budget:
            extra["budget"] = budget
        result, cost = self.claude(prompt, schema, cwd, tools, **extra)
        self.cost += cost
        return result

    def refute(self, f: dict, criteria: str) -> dict:
        schema = load_schema("refutations", self.code_root)
        prompt = (
            "You are a different reviewer. Try to REFUTE this finding. The repository is your working "  # noqa: E501
            "directory: read the files the finding's file imports before you decide (a rule may be "  # noqa: E501
            "enforced elsewhere). You can only read. Verdict: refuted, stands or unsure."
            "\n\nAcceptance criteria:\n"
            + criteria
            + (
                "\n\nThis finding quotes the ticket or design in `spec_ref`. Judge it against "
                "that quote, not only against the acceptance criteria above."
                if f.get("spec_ref")
                else ""
            )
            + f"\n\nFinding: {json.dumps(f)}\n\nCode around the finding (head):\n"
            + excerpt(self.tr, self.sha, f["file"], f["line"])
        )
        with worktree(self.tr, self.sha, self.kit / "work" / "prove") as wt:
            res = self._claude(
                prompt, schema, wt, ["Read"], step="refute"
            )  # reading executes nothing
        validate(res, schema)
        for r in res["refutations"]:
            if r["finding_id"] == f["id"]:
                return r
        return {
            "finding_id": f["id"],
            "verdict": "unsure",
            "reason": "no verdict returned",
            "counter_evidence": "",
        }

    def spec_pass(self, ticket: str, docs: list[tuple[str, str]], plan: dict) -> tuple[list, list]:
        """D10: one Claude call that reads the diff against the full ticket and the spec documents
        (all host-only) and returns deviations, each with a verbatim `spec_ref`. Findings whose
        quote is not in those texts are dropped. Over budget raises BudgetError (a transient
        block): a ticket is never passed without this pass."""
        rev = self.cfg.get("review", {})
        diff = "\n".join(plan["chunks"])
        if len(diff) > int(rev.get("spec_max_chars", 400000)):
            raise specs.SpecInputError(
                f"the diff is {len(diff)} chars, too large for one spec pass; "
                "raise [review] spec_max_chars or split the ticket"
            )
        schema = load_schema("spec_findings", self.code_root)
        listed = "".join(f"\n\n--- Design document: {name} ---\n{text}" for name, text in docs)
        note = ""
        if plan["excluded"]:
            names = ", ".join(e["path"] for e in plan["excluded"])
            note = f"\n\nNot shown (generated or vendored, left out by configuration): {names}."
        prompt = (
            "You check a code change against the SPECIFICATION it must follow, not against style. "
            "Report only deviations from the quoted text below: interfaces and names, the rules "
            "in the design, and reference values or examples in the ticket (work the reference "
            "inputs through the code and compare with the stated outputs). Never report style, "
            "naming taste or things the text does not say. The repository at the change is your "
            "working directory; you can only read. For every finding, `spec_ref` must be one "
            "sentence or clause copied word for word from the ticket or a design document, the "
            "text the code deviates from; give the file and the changed line nearest the "
            "deviation, and a concrete input and the wrong output in `failure`. If there is no "
            "deviation, return an empty list.\n\n--- Ticket (full text) ---\n"
            + ticket
            + listed
            + f"\n\n--- The change (diff) ---\n{diff}{note}"
        )
        with worktree(self.tr, self.sha, self.kit / "work" / "prove") as wt:
            res = self._claude(
                prompt, schema, wt, ["Read"], budget=float(rev.get("spec_budget_usd", 2.0))
            )  # reading executes nothing
        validate(res, schema)
        kept, dropped = specs.filter_spec_findings(
            res["findings"], [ticket, *(text for _, text in docs)]
        )
        for f in kept:
            f["source"] = "spec"
        return kept, dropped

    def find_findings(self, prompt: str, schema: dict, run_dir: Path, tag: str = "") -> dict:
        """Ask the finder; take the first object in the reply that validates. One re-ask, no more.

        A malformed reply never means "no findings": if both replies fail, the card blocks.
        Every raw reply is kept in the run folder.
        """
        error = ""
        for n in (1, 2):
            ask = prompt
            if n == 2:
                ask = (
                    f"{prompt}\n\nYour previous reply was rejected: {error}. Reply with only the "
                    "JSON object with the findings, no schema, no prose."
                )
            raw = self.retry_once("find", self.find, ask)
            (run_dir / f"find-raw-{tag}{n}.txt").write_text(raw)
            error = "no JSON object in the reply"
            for obj in parse_json_objects(raw):
                try:
                    validate(obj, schema)
                except HarnessError as exc:
                    error = str(exc)
                    continue
                return obj
        raise HarnessError(f"the finder's reply is invalid after one re-ask: {error}")

    def attach(self, repo: Path, head: str) -> None:
        """Copy `head` into the trusted repo: the host never runs git in the work repo."""
        self.repo, self.head = repo, head
        self.cfg = repos.effective(self.base_cfg, repo, self.code_root)
        self.tr = trusted.ensure(repo, self.trusted_root)
        self.sha = trusted.fetch_branch(self.tr, repo, head)

    def proof_command(self, cwd: Path, xml: Path) -> str:
        """The proving test runs inside the container (as `hermes`), never on the host."""
        review = self.cfg.get("review", {})
        template = review.get("prove_cmd")
        if not template:
            raise HarnessError("review.prove_cmd is not set; refusing to run a proof on the host")
        return template.format(cwd=cwd, xml=xml)

    def prove(self, f: dict) -> dict:
        """Write a failing test in a scratch worktree, then re-run it in a clean one.

        Everything in the model's answer (paths, test id) is untrusted: paths must stay inside the
        worktrees and match the test globs; the outcome must be a real assertion failure.
        """
        schema = load_schema("proof", self.code_root)
        globs = self.cfg["commands"].get("test_globs", ["tests/*"])
        tools = ["Read", "Write", "Edit"]  # no Bash: the test runs later, in the container
        prove_dir = self.kit / "work" / "prove"
        timeout = int(self.cfg.get("gates", {}).get("cmd_timeout_s", 600))

        def none(res: dict, why: str) -> dict:
            return {"finding_id": f["id"], "proven": None, "note": why, **res}

        with worktree(
            self.tr, self.sha, prove_dir
        ) as scratch:  # no deps link: the prover can write here
            c = self.cfg.get("commands", {})
            prompt = (
                "Write the smallest test that FAILS on this code if the finding is true, in the project's "  # noqa: E501
                f"test style, in one new file under {c.get('test_dir', 'tests/')}. You cannot run it; "  # noqa: E501
                "it will be run for you. Answer with test_file (the new file's path) and test_id: "  # noqa: E501
                f"the full {c.get('id_kind', 'pytest node id')} of your test, exactly as "  # noqa: E501
                f"`{c.get('collect_display', 'pytest --collect-only -q')}` would print it (for "  # noqa: E501
                f"example `{c.get('id_example', 'tests/test_money.py::test_add')}`), not just its "  # noqa: E501
                f"title. Finding: {json.dumps(f)}"
            )
            written = self.second_since is not None  # the host writes the second model's test
            if written:
                schema = fallback.proof_schema(schema)
                prompt += fallback.PROVE_NOTE
            res = self._claude(prompt, schema, scratch, tools, step="prove")
            validate(res, schema)
            test_source = res.pop("test_source", "")
            if res["could_not_prove_because"] or not res["test_id"]:
                return none(res, "the prover could not write a failing test")
            tid, tfile = res["test_id"], res["test_file"]
            sep = self.cfg["commands"].get("id_sep", "::")
            if tid.startswith("-") or tid.split(sep)[0] != tfile:
                return none(res, "test_id does not belong to test_file")
            if written:
                new = safe_rel_path(scratch, tfile, globs)
                if new is None or new.exists() or new.is_symlink() or not test_source.strip():
                    return none(res, "test_file is not one new file on a test path, or is empty")
                try:
                    write_nofollow(scratch, tfile, test_source)
                except OSError as exc:
                    return none(res, f"could not write the test safely: {exc.strerror}")
            with worktree(self.tr, self.sha, prove_dir, deps_dir(self.cfg)) as clean:
                src = safe_rel_path(scratch, tfile, globs)
                dest = safe_rel_path(clean, tfile, globs)
                if src is None or dest is None or not src.is_file():
                    return none(res, "test_file is outside the worktree or not a test path")
                try:
                    copy_nofollow(scratch, clean, tfile)
                    source = (clean / tfile).read_text(errors="replace")[:20000]
                except OSError as exc:  # a symlink or a vanished file: not a proof
                    return none(res, f"could not copy the test safely: {exc.strerror}")
                xml = Path(tempfile.mkdtemp(prefix="harness-junit-", dir=prove_dir)) / "r.xml"
                try:
                    subs = id_substitutions(self.cfg["commands"], tid)
                    run_cmd(self.proof_command(clean, xml), clean, timeout, subs)
                    types = tuple(self.cfg.get("review", {}).get("proof_failure_types", []))
                    proven, why = proof_outcome(xml, f["failure"], types)
                finally:
                    shutil.rmtree(xml.parent, ignore_errors=True)
        return {"finding_id": f["id"], "proven": proven, "note": why, "test_source": source, **res}

    def recheck_stored_proofs(self, key: str) -> None:
        """After a review-triggered fix pass, run the proof tests stored on the host against the new
        head before the finder looks at it. Still failing, or not runnable, blocks: the finder is
        not deterministic and the implementer may edit tests, so "found nothing" is not "fixed"."""
        entries = [
            e for e in fixloop.attempt_entries(key, self.base) if e["trigger"] == "review"
        ]  # this attempt's review passes; an old attempt's proofs belong to an old base
        schema_globs = self.cfg["commands"].get("test_globs", ["tests/*"])
        timeout = int(self.cfg.get("gates", {}).get("cmd_timeout_s", 600))
        prove_dir = self.kit / "work" / "prove"
        types = tuple(self.cfg.get("review", {}).get("proof_failure_types", []))
        for entry in entries:
            for proof in fixloop.load_proofs(entry):
                with worktree(self.tr, self.sha, prove_dir, deps_dir(self.cfg)) as clean:
                    dest = safe_rel_path(clean, proof["test_file"], schema_globs)
                    if dest is None:
                        raise fixloop.StillBroken(f"stored proof {proof['test_id']}: bad path")
                    try:  # the worktree is container-writable: never follow a swapped symlink
                        write_nofollow(clean, proof["test_file"], proof["test_source"])
                    except OSError as exc:
                        raise fixloop.StillBroken(
                            f"stored proof {proof['test_id']}: could not write it safely "
                            f"({exc.strerror})"
                        ) from exc
                    xml = Path(tempfile.mkdtemp(prefix="harness-junit-", dir=prove_dir)) / "r.xml"
                    try:
                        subs = id_substitutions(self.cfg["commands"], proof["test_id"])
                        run_cmd(self.proof_command(clean, xml), clean, timeout, subs)
                        proven, why = proof_outcome(xml, "", types)
                    finally:
                        shutil.rmtree(xml.parent, ignore_errors=True)
                if proven is not False:  # True: still failing; None: cannot tell
                    state = "still fails" if proven else f"could not be run ({why})"
                    raise fixloop.StillBroken(
                        f"{key}: the proof test {proof['test_id']} for finding "
                        f"{proof.get('finding_id')} {state} after the fix pass"
                    )

    def verify_copies(self, spec_on: bool) -> dict | None:
        """What this review reads from the host copies (commit and design sha256), checked against
        the record. A mismatch blocks `needs_input`. With the spec pass on, every spec document
        must be the recorded copy: an unrecorded one would be unverified."""
        name = self.repo.name
        used = copies.verify(self.cfg, name, self.trusted_root)
        if used is None:
            return None
        if spec_on:
            for raw in self.cfg.get("review", {}).get("spec_docs", []):
                if Path(raw).expanduser().resolve() != Path(used["design"]).resolve():
                    raise copies.CopyError(f"spec document {raw!r} is not the recorded copy")
        return {k: used[k] for k in ("commit", "design_sha256", "hidden_files")}

    # --- the whole review of one card ---
    def tier(self, key: str) -> dict:
        base = self.base
        return risk.classify(
            self.cfg,
            changed_paths(self.tr, base, self.sha),
            risk.read_labels(self.trusted_root).get(key, []),
            changed_line_count(self.tr, base, self.sha),
            touched_base_tests(
                self.tr, base, self.sha, self.cfg.get("commands", {}).get("test_globs", ["tests/*"])
            ),
        )

    def review(self, key: str, run_dir: Path) -> dict:
        self.retries = []
        self.repo, self.head, base = read_run_files(
            run_dir, key, self.kit, self.default_repo, tuple(repos.registry(self.base_cfg))
        )
        self.base = base
        self.attach(self.repo, self.head)
        if not trusted.has_commit(self.tr, base):
            raise RunFileError("base.txt names a commit that is not in the repository")
        acs = read_criteria(run_dir, key, self.trusted_root)
        criteria = "\n".join(f"{a['id']}: {a['text']}" for a in acs)
        plan = review_diff(self.tr, base, self.sha, self.cfg)  # raises DiffTooLarge: a block
        spec_on = bool(self.cfg.get("review", {}).get("spec_pass", False))
        # D19: the host copies this review reads must match their record; checked before any spend
        used_copies = self.verify_copies(spec_on)
        ticket_text, spec_docs = "", []
        if spec_on:  # host-only inputs, read before anything is spent; missing means a block
            ticket_text = specs.read_ticket(key, self.trusted_root)
            spec_docs = specs.read_spec_docs(
                list(self.cfg.get("review", {}).get("spec_docs", [])), self.kit
            )
        find_schema = load_schema("findings", self.code_root)
        self.recheck_stored_proofs(key)  # a proven bug stays proven until its test passes
        note = ""
        if plan["excluded"]:
            listed = ", ".join(f"{e['path']} ({e['chars']} chars)" for e in plan["excluded"])
            note = (
                f"\n\nNot shown (generated or vendored files, left out by configuration): {listed}."
            )
        merged: list[dict] = []
        n_chunks = len(plan["chunks"])
        for i, chunk in enumerate(plan["chunks"], 1):
            part = (
                f" (part {i} of {n_chunks}; the other parts hold the other files)"
                if n_chunks > 1
                else ""
            )
            prompt = (
                f"Review this diff against the acceptance criteria.\n\n{criteria}\n\n"
                f"Diff{part}:\n{chunk}{note}\n\n"
                "When a finding means the code contradicts a numbered acceptance criterion, a "
                "ticket criterion such as AC3 or a PRD criterion such as AC-054 named above, put "
                "that id in `contradicts_ac`; otherwise set it to null.\n\n"
                f"Output ONLY one JSON object that matches this schema:\n{json.dumps(find_schema)}"
            )
            tag = f"c{i}-" if n_chunks > 1 else ""
            merged += self.find_findings(prompt, find_schema, run_dir, tag)["findings"]
        spec_dropped: list[dict] = []
        if spec_on:
            spec_found, spec_dropped = self.retry_once(
                "spec", self.spec_pass, ticket_text, spec_docs, plan
            )
            merged += spec_found
        for n, f in enumerate(merged, 1):  # ids are per reply: renumber across the chunks
            f["id"] = f"F{n}"
        found = {"findings": merged}
        kept, dropped = filter_findings(
            found["findings"], self.cfg, changed_lines(self.tr, base, self.sha)
        )
        refutations, proofs, skipped = {}, {}, []
        tier = self.tier(key)
        skip_refute = risk.skip_refuter(tier["tier"], kept, risk.enabled(self.cfg))
        beyond = [] if skip_refute else over_limit(kept, self.cfg)
        for f in [] if skip_refute else kept:
            if f["id"] in beyond:
                skipped.append(f["id"])
                continue
            try:
                refutations[f["id"]] = self.retry_once("refute", self.refute, f, criteria)
            except BudgetError:
                skipped.append(f["id"])  # degrade: no more paid calls for this finding
        for f in kept:
            r = refutations.get(f["id"])
            if r and risk.serious(f) and r["verdict"] != "refuted":
                try:
                    proofs[f["id"]] = self.retry_once("prove", self.prove, f)
                except BudgetError:
                    proofs[f["id"]] = {"finding_id": f["id"], "proven": None, "note": "budget"}
        kept_ok = [f for f in kept if f["id"] not in skipped]
        decision = decide(kept_ok, refutations, proofs, self.cfg)
        by_id = {f["id"]: f for f in kept}
        for fid in skipped:  # budget degradation never approves a serious finding unreviewed
            if risk.serious(by_id[fid]):
                decision["blocking_unproven"].append(fid)
            else:
                decision["notes"].append(fid)
        report = {
            "findings": kept,
            "dropped": dropped,
            "refutations": list(refutations.values()),
            "proofs": list(proofs.values()),
            "decision": decision,
            "skipped_budget": [i for i in skipped if i not in beyond],
            "skipped_limit": beyond,
            "risk": {**tier, "refuter_skipped": skip_refute},
            "diff_chars": plan["diff_chars"],
            "excluded": plan["excluded"],
            "chunks": n_chunks,
            "copies": used_copies,
            "spec_pass": {
                "ran": spec_on,
                "docs": [name for name, _ in spec_docs],
                "dropped": spec_dropped,
            },
            "cost_usd": round(self.cost, 4),
            "retries": self.retries,
        }
        if self.second_since is not None:  # D27 part 2: said wherever the review is shown
            report["reviewer"] = {
                "fallback_model": self.second.settings.model,
                "claude_limited_since": self.second_since,
                "authors_models": self.second_authors,
            }
        for name in ("findings", "refutations", "proofs"):
            (run_dir / f"{name}.json").write_text(json.dumps({name: report[name]}, indent=2) + "\n")
        (run_dir / "review.json").write_text(json.dumps(report, indent=2) + "\n")
        return report

    # --- D27 part 2: the review on the second model ---

    def second_refusal(self, cid: str, key: str, limit: claude_wait.ClaudeLimit) -> str | None:
        """Why this limit does not move the review to the second model, or None when it does."""
        if self.second is None or not self.second.settings.enabled:
            return "off"
        s = self.second.settings
        if (claude_wait.read(self.trusted_root).get(cid) or {}).get("second_tried"):
            return "a fallback review was already tried during this wait"
        if not fallback.should_switch(limit.resets_at, self.clock(), s):
            return f"Claude's limit resets within {int(s.switch_after_s // 60)} minutes"
        tier = self.tier(key)
        if tier["tier"] == "high":
            return f"a high-tier ticket waits for Claude ({tier['reason']})"
        why = fallback.profile_refusal(s, self.second.profiles([s.profile]))
        if why:
            return why
        mine = [e for e in pipeline.read_registry(self.trusted_root) if e["key"] == key]
        used = self.second.used(float(mine[-1]["loaded_at"])) if mine else None
        self.second_authors = sorted((used or {}).get("models", []))
        return fallback.independence_refusal(s, used)

    def review_on_second(self, cid: str, key: str, limit: claude_wait.ClaudeLimit) -> dict:
        """The whole review again, every Claude step on the second model. Raises `limit` again
        when the switch is refused or the second model fails: the card then waits as in part 1."""
        try:
            why = self.second_refusal(cid, key, limit)
        except (HarnessError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            why = f"the checks before the switch failed: {exc}"
        if why == "off":
            raise limit
        if why is None:
            self.second_tried = True
            old = claude_wait.read(self.trusted_root).get(cid) or {}
            # what Claude was paid before it stopped stays in the review's cost
            self.second_since = float(old.get("since", self.clock()))
            try:
                self.second_pack = fallback.source_pack(
                    lambda *a: _git(self.tr, *a),
                    self.sha,
                    lambda n: any(
                        risk.matches(n, g)
                        for g in self.cfg.get("review", {}).get("diff_exclude", [])
                    ),
                    self.second.settings.pack_max_chars,
                )
                return self.review(key, self.kit / "work" / "runs" / key)
            except (HarnessError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                why = f"the fallback review failed: {exc}"
            finally:
                self.second_since, self.second_pack = None, ""
        self.events.append(f"{key}: not reviewed on the fallback model: {why}")
        raise limit

    # --- D27: waiting for Claude ---

    def _alert(self, text: str) -> None:
        if self.send is None:
            return
        try:
            self.send(alert.redact(text))
        except (HarnessError, OSError, subprocess.SubprocessError) as exc:
            print(f"could not send an alert: {exc}", file=sys.stderr)

    def tend_waits(self) -> dict:
        """Every pass: forget waits whose card moved on by other hands, unpark the ones that are
        due, park again any that something readied early, and say once when a wait is long.
        Returns the waits that are still not due."""
        waits = claude_wait.read(self.trusted_root)
        if not waits:
            return {}
        board = {
            c.get("id"): c.get("status")
            for c in json.loads(self.kanban(["list", "--assignee", "reviewer", "--json"]))
        }
        now, changed, blocked_until = self.clock(), False, {}
        for cid, wait in list(waits.items()):
            status = board.get(cid)
            if status not in ("scheduled", "ready", "running"):
                del waits[cid]  # archived, blocked or completed by someone else
                self.events.append(f"{wait['key']}: the wait for Claude ended (card {status})")
                changed = True
                continue
            if wait.get("park_failures"):  # an earlier park was refused: that comes first
                changed = True
                error = None if status == "scheduled" else self._try_park(cid, wait)
                if error is None:
                    del wait["park_failures"]
                    self.events.append(f"{wait['key']}: the review is {claude_wait.describe(wait)}")
                    status = "scheduled"
                else:
                    if self._park_failed(cid, wait, error):
                        del waits[cid]
                    else:
                        blocked_until[cid] = wait
                    continue
            if (
                wait["kind"] == "limit"
                and not wait["alerted_long"]
                and now - wait["since"] > claude_wait.LONG_WAIT_S
            ):
                wait["alerted_long"] = changed = True
                self._alert(
                    f"{wait['key']}: the review has waited more than 6 hours for Claude's usage "
                    f"limit (since {claude_wait.when(wait['since'])}); next try "
                    f"{claude_wait.when(wait['next_try'])}"
                )
            if now < wait["next_try"]:
                blocked_until[cid] = wait
                if status == "ready":
                    error = self._try_park(cid, wait)
                    if error is not None:
                        changed = True
                        self._park_failed(cid, wait, error)  # the first of its tries
            elif status == "scheduled" and not self._unpark(cid, wait):
                blocked_until[cid] = wait
                changed = True
        if changed:
            claude_wait.write(waits, self.trusted_root)
        return blocked_until

    def _status(self, cid: str) -> str | None:
        """The card's status now, or None when the board cannot say."""
        try:
            cards = json.loads(self.kanban(["list", "--assignee", "reviewer", "--json"]))
        except (HarnessError, OSError, ValueError):
            return None
        return next((c.get("status") for c in cards if c.get("id") == cid), None)

    def _try_park(self, cid: str, wait: dict) -> str | None:
        """None when the card is parked, else the board's error."""
        try:
            self.kanban(["schedule", cid, f"{wait['key']}: {claude_wait.describe(wait)}"])
        except (HarnessError, OSError) as exc:
            # it may have taken and only the answer failed; a second `schedule` is refused
            return None if self._status(cid) == "scheduled" else str(exc)
        return None

    def _park_failed(self, cid: str, wait: dict, error: str) -> bool:
        """Count a refused park. After the last try: the transient block of old. True when the
        card is blocked and the wait is over. Never raises, so the rest of the pass still runs."""
        wait["park_failures"] = wait.get("park_failures", 0) + 1
        print(f"{wait['key']}: park {wait['park_failures']} failed: {error}", file=sys.stderr)
        if wait["park_failures"] < claude_wait.BOARD_TRIES:
            return False
        reason = f"reviewer runner failed: could not park the card: {error} ({wait['why']})"
        try:
            self.kanban(["block", cid, "--kind", "transient", reason])
        except (HarnessError, OSError) as exc:
            if self._status(cid) != "blocked":
                if not wait.get("block_alerted"):
                    wait["block_alerted"] = True
                    self._alert(
                        f"{wait['key']}: the board refuses both to park and to block the review "
                        f"card {cid}: {exc}"
                    )
                return False
        self.events.append(f"{wait['key']}: blocked, because the card could not be parked")
        return True

    def _unpark(self, cid: str, wait: dict) -> bool:
        """True when the due card is ready again. A scheduled card cannot be blocked, so a
        refused unpark is said once and tried again on every pass."""
        try:
            self.kanban(["unblock", cid])
        except (HarnessError, OSError) as exc:
            if self._status(cid) != "ready":
                wait["unpark_failures"] = wait.get("unpark_failures", 0) + 1
                print(f"{wait['key']}: unpark failed: {exc}", file=sys.stderr)
                due = wait["unpark_failures"] >= claude_wait.BOARD_TRIES
                if due and not wait.get("unpark_alerted"):
                    wait["unpark_alerted"] = True
                    said = (
                        f"{wait['key']}: the review is due, but the board refuses to unpark card "
                        f"{cid}, which stays scheduled: {exc}"
                    )
                    self.events.append(said)
                    self._alert(said)
                return False
        wait.pop("unpark_failures", None)
        wait.pop("unpark_alerted", None)
        return True

    def _forget_wait(self, cid: str) -> None:
        waits = claude_wait.read(self.trusted_root)
        wait = waits.pop(cid, None)
        if wait is not None:
            claude_wait.write(waits, self.trusted_root)
            self.events.append(f"{wait['key']}: the wait for Claude ended")

    def _park(self, cid: str, key: str, step: claude_wait.Step) -> str:
        """Record the wait, take the card off the ready list without blocking it, and give it its
        attempt back. Recorded first: if this pass dies in between, the claim runs out, the card is
        ready again, and the next pass parks it."""
        waits = claude_wait.read(self.trusted_root)
        waits[cid] = step.wait
        claude_wait.write(waits, self.trusted_root)
        seen = attempts(self.kit)
        seen.pop(cid, None)  # waiting is not a failed attempt
        save_attempts(self.kit, seen)
        said = f"{key}: the review is {claude_wait.describe(step.wait)}"
        step.wait.pop("park_failures", None)
        error = self._try_park(cid, step.wait)
        if error is not None:
            self._park_failed(cid, step.wait, error)
            claude_wait.write(waits, self.trusted_root)
        # every time, so that STATE.md never shows a "next try" that has passed
        self.events.append(said)
        if step.started and step.wait["kind"] == "limit":
            self._alert(said)  # one when a wait starts, not one per try
        print(f"{said} ({step.wait['why']})")
        return f"waiting {cid}" if error is None else f"park failed {cid}"

    def run_once(self) -> str:
        waiting = self.tend_waits()
        cards = json.loads(
            self.kanban(["list", "--assignee", "reviewer", "--status", "ready", "--json"])
        )
        cards = [c for c in cards if c.get("id") not in waiting]
        card, key, bad = pick_card(self, cards, "reviewer runner")
        if card is None:
            idle = f"waiting for Claude ({len(waiting)})" if waiting else "idle"
            return "; ".join(bad) or idle
        cid = card["id"]
        seen = attempts(self.kit)
        if (
            seen.get(cid, 0) >= 1
        ):  # one failed or interrupted attempt per card, then a human decides
            self.kanban(
                [
                    "block",
                    cid,
                    "--kind",
                    "needs_input",
                    "reviewer runner: this card was already attempted once and did not finish; "
                    "not reviewing it again automatically",
                ]
            )
            return f"gave up {cid}"
        seen[cid] = seen.get(cid, 0) + 1
        save_attempts(self.kit, seen)
        self.kanban(
            ["claim", cid, "--ttl", str(self.cfg.get("review", {}).get("claim_ttl_s", 1800))]
        )
        stop = threading.Event()

        def beat():
            while not stop.wait(60):
                try:
                    self.kanban(["heartbeat", cid, "--note", "review running"])
                except HarnessError as exc:
                    print(f"heartbeat for {cid} failed: {exc}", file=sys.stderr)

        threading.Thread(target=beat, daemon=True).start()
        started = time.monotonic()
        try:
            try:
                report = self.review(key, self.kit / "work" / "runs" / key)
            except claude_wait.ClaudeLimit as exc:
                report = self.review_on_second(cid, key, exc)  # or the same limit again
        except (RunFileError, specs.SpecInputError, copies.CopyError, fixloop.StillBroken) as exc:
            stop.set()
            self._forget_wait(cid)
            self.kanban(["block", cid, "--kind", "needs_input", f"reviewer runner: {exc}"])
            return f"blocked {cid}"
        except claude_wait.ClaudeLimit as exc:
            stop.set()
            old = claude_wait.read(self.trusted_root).get(cid)
            step = claude_wait.after_limit(old, key, self.clock(), exc.resets_at, str(exc))
            if self.second_tried:
                step.wait["second_tried"] = True  # one fallback review per wait, no more
            return self._park(cid, key, step)
        except claude_wait.ClaudeFault as exc:
            stop.set()
            old = claude_wait.read(self.trusted_root).get(cid)
            step = claude_wait.after_fault(old, key, self.clock(), str(exc))
            if step is not None:
                return self._park(cid, key, step)
            self._forget_wait(cid)
            self.kanban(
                ["block", cid, "--kind", "transient",
                 f"reviewer runner failed: {exc}{self.retry_note()}"]
            )  # fmt: skip
            return f"failed {cid}"
        except (HarnessError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            stop.set()
            self._forget_wait(cid)
            self.kanban(
                ["block", cid, "--kind", "transient",
                 f"reviewer runner failed: {exc}{self.retry_note()}"]
            )  # fmt: skip
            return f"failed {cid}"
        stop.set()
        self._forget_wait(cid)
        seconds = round(time.monotonic() - started, 1)
        keep_record(self, key, "review", {**report, "seconds": seconds})
        seen = attempts(self.kit)
        seen.pop(cid, None)  # a finished review is not a failed attempt
        save_attempts(self.kit, seen)
        d = report["decision"]
        summary = (
            f"{key}: {len(d['blocking'])} proven, {len(d['blocking_unproven'])} blocking-unproven, "
            f"{len(d['notes'])} notes, {len(report['skipped_budget'])} skipped for budget; "
            f"${report['cost_usd']}"
        ) + fallback.said(report)
        if report["skipped_limit"]:
            summary += f"; {len(report['skipped_limit'])} beyond the findings limit, not reviewed"
        if report["retries"]:
            summary += f"; retried once: {', '.join(r['step'] for r in report['retries'])}"
        if "reviewer" in report:
            self.events.append(f"{key}:{fallback.said(report)}")
        if (
            d["blocking"]
            and not d["blocking_unproven"]
            and fixloop.request_fix(
                self, key, cid, "review", fixloop.review_feedback(report), self.repo, base=self.base
            )
        ):
            return f"fix requested for {cid}"  # proven findings only; unproven never retry
        if d["blocking"] or d["blocking_unproven"]:
            self.kanban(["block", cid, "--kind", "needs_input", summary + " (see review.json)"])
            return f"blocked {cid}"
        try:
            if self.head.startswith("harness/"):  # only pipeline branches may move main
                advance_main(self.repo, key, self.base, self.kit / "work", self.trusted_root)
                approved = {"base": self.base, "head": self.sha}
                keep_record(self, key, "approval", approved)
        except HarnessError as exc:
            self.kanban(
                ["block", cid, "--kind", "needs_input", f"{summary}; could not advance main: {exc}"]
            )
            return f"blocked {cid}"
        return complete_card(self.kanban, cid, summary, report)


# ---------- real backends ----------


def hermes_kanban(args: list[str]) -> str:
    p = subprocess.run(
        ["docker", "exec", "-u", "hermes", "hermes", "hermes", "kanban", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if p.returncode != 0:
        raise HarnessError(
            f"kanban {' '.join(args[:2])} failed ({p.returncode}): {p.stderr.strip()}"
        )
    return p.stdout


def qwen_find(prompt: str) -> str:
    p = subprocess.run(
        [
            "docker",
            "exec",
            "-u",
            "hermes",
            "hermes",
            "hermes",
            "-p",
            "reviewer",
            "chat",
            "-q",
            prompt,
            "--oneshot",
            "-Q",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=900,
    )
    if p.returncode != 0:
        raise HarnessError(
            f"reviewer profile call failed ({p.returncode}): {p.stderr.strip()[-300:]}"
        )
    return p.stdout


def make_claude(cfg: dict, use_log: Path | None = None) -> Claude:
    """`use_log`: where each successful call's cost and window are noted; None notes nothing."""
    cl = cfg.get("claude", {})

    def call(prompt, schema, cwd, tools, budget=None, model=None, effort=None):
        argv = [
            cl.get("bin", "claude"),
            "-p",
            "--model",
            model or cl.get("model", "sonnet"),
            *(["--effort", effort] if effort else []),
            "--max-budget-usd",
            str(budget or cl.get("max_usd_per_call", 0.75)),
            "--output-format",
            "stream-json",  # D27: carries `rate_limit_event`, which plain json does not
            "--verbose",  # the CLI requires it with stream-json
            "--json-schema",
            json.dumps(schema),
            "--no-session-persistence",
        ]
        if tools:
            argv += [
                "--tools",
                ",".join(t.split("(")[0] for t in tools),
                "--allowedTools",
                *tools,
                "--permission-mode",
                "acceptEdits",
            ]
        else:
            argv += ["--tools", ""]
        try:
            p = subprocess.run(
                argv,
                input=prompt,
                capture_output=True,
                text=True,
                cwd=cwd,
                check=False,
                timeout=int(cl.get("timeout_s", 900)),
            )
        except subprocess.TimeoutExpired as exc:
            partial = exc.stdout or ""
            if isinstance(partial, bytes):
                partial = partial.decode("utf-8", "replace")
            data = claude_wait.interpret(None, partial, "")  # always raises: limit or fault
        except OSError as exc:
            raise claude_wait.ClaudeFault(f"claude -p could not be started: {exc}") from exc
        else:
            data = claude_wait.interpret(p.returncode, p.stdout, p.stderr)
        cost = float(data.get("total_cost_usd", 0.0))
        if use_log is not None:
            claude_wait.note_use(use_log, time.time(), cost, p.stdout)
        return data["structured_output"], cost

    return call


def make_second(cfg: dict) -> fallback.Second | None:
    s = fallback.settings(cfg)
    if not s.enabled:
        return None
    call = fallback.make_call(
        s, fallback.hermes_ask(s), fallback.hermes_check(s), parse_json_objects, validate
    )
    return fallback.Second(s, call, fallback.hermes_used(s), statefile.profile_models)


def apply_decisions(cfg: dict) -> list[str]:
    """D15: apply the reviewer's decision files. Never lets a problem here stop the pass. Returns
    one line per decision applied or rejected (for the state file)."""

    def clear_attempt(cid: str) -> None:
        seen = attempts(KIT)
        if seen.pop(cid, None) is not None:
            save_attempts(KIT, seen)

    try:
        s = decisions.settings(cfg)
        if s is None:
            return []
        applier = decisions.Applier(hermes_kanban, KIT, s, clear_attempt, cfg=cfg)
        done = [line for _, line in decisions.run_pass(applier, decisions.gh_poster(s))]
        queue_jobs(cfg, s, applier.bare)  # D26: after the decisions, from the same fetch
        return done
    except (HarnessError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"decisions skipped: {exc}", file=sys.stderr)
        return []


def queue_jobs(cfg: dict, s: decisions.Settings, bare: Path) -> None:
    """D26: queue new job files and post what the launcher recorded. Off until the spool exists.
    A problem here never stops the pass or loses a decision."""
    try:
        wanted = jobs.settings(cfg)
        if wanted is None:
            return
        jobs.check_out_of_reach(wanted, cfg.get("host", {}).get("container_mounts") or [])
        target = publish.Target(s.remote, s.branch, wanted.reports, s.pr, s.pr_repo)
        jobs.queue_pass(
            wanted, bare, decisions.REF, jobs.git_reader(bare), decisions.gh_poster(s),
            signing.required(), target,
        )  # fmt: skip
    except (HarnessError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"jobs skipped: {exc}", file=sys.stderr)


_PASS_ERRORS = (HarnessError, OSError, ValueError, KeyError, subprocess.SubprocessError)


def pipeline_context(cfg: dict) -> pipeline.Context:
    def send(text: str) -> None:
        alert.configured_send(cfg)(alert.redact(text))

    return pipeline.Context(
        cfg, hermes_kanban, KIT, CODE_ROOT, send, log=lambda t: print(t, flush=True)
    )


def finish_tickets(ctx: pipeline.Context) -> str | None:
    """D20: acceptance, hold or gate, evidence. A failure keeps the gates closed and fails the pass
    (so the alert fires), but never stops the gate and review work."""
    try:
        pipeline.finish_pass(ctx)
    except _PASS_ERRORS as exc:
        print(f"pipeline finish failed: {exc}", file=sys.stderr)
        return f"pipeline finish failed: {exc}"
    return None


def report_pass(ctx: pipeline.Context) -> None:
    """D20: block reports, the state file, then whatever waits to be published. Reports only:
    nothing here holds or fails the pipeline."""
    for step in (
        lambda: pipeline.block_pass(ctx),
        lambda: statefile.update(ctx, pipeline.board(ctx.kanban), ctx.events),
    ):
        try:
            step()
        except _PASS_ERRORS as exc:
            print(f"report step skipped: {exc}", file=sys.stderr)
    publish.process(ctx.root, alert=ctx.alert)


def main(argv: list[str] | None = None) -> int:
    """One pass. Its outcome is recorded for the stall alert (a skipped pass records nothing)."""
    code, why = _pass(argv)
    if why != "skipped":
        if code == 0:
            try:
                alert.runner_recovered()  # a good pass re-arms the alert
            except OSError as exc:
                print(f"could not re-arm the alert: {exc}", file=sys.stderr)
        try:
            runner_status.record(KIT / "work", code == 0, why)
        except OSError as exc:  # a report only: never let it change the pass's result
            print(f"could not write runner-status.json: {exc}", file=sys.stderr)
    return code


def _pass(argv: list[str] | None) -> tuple[int, str]:
    ap = argparse.ArgumentParser(prog="harness.reviewer")
    ap.add_argument("--config", default=str(CODE_ROOT / "harness.host.toml"))
    ap.add_argument("--repo", default=str(KIT / "work" / "fixture-repo"))
    ap.add_argument("--local", default=str(hostkit.LOCAL_CONFIG), help="host-only overrides")
    args = ap.parse_args(argv)
    try:  # the host runner must run only code and config that a container worker cannot edit
        local = hostkit.read_local(Path(args.local))
        hostkit.guard([Path(args.config)], local)
    except HarnessError as exc:
        print(f"harness.reviewer refuses to start: {exc}", file=sys.stderr)
        return 2, f"refuses to start: {exc}"
    print(f"harness.reviewer: kit {CODE_ROOT} @ {hostkit.reviewed_sha()}")
    lock = open(KIT / "work" / "reviewer.lock", "a+")  # noqa: SIM115 (held for the process lifetime)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another reviewer pass is running")
        return 0, "skipped"
    ctx, failed = None, None
    try:
        cfg = tomllib.loads(Path(args.config).read_text())
        cfg.setdefault("host", {}).update(local.get("host", {}))
        try:  # a bounced ticket must not hold the queue; never let this stop the review
            for line in queue.relink_bounced(hermes_kanban):
                print(line)
        except (HarnessError, OSError, ValueError, KeyError) as exc:
            print(f"queue relink skipped: {exc}", file=sys.stderr)
        applied = apply_decisions(cfg)  # D15: before the review, to act on this same pass
        if cfg.get("pipeline", {}).get("enabled", False):
            ctx = pipeline_context(cfg)
            ctx.events += [f"decision {x}" for x in applied if x.startswith("applied ")]
            # D20: first, so a finished ticket's gate opens before any more work is done
            failed = finish_tickets(ctx)
        from .gatekeeper import main_pass  # late import: gatekeeper builds on this module

        runner = Runner(
            cfg,
            hermes_kanban,
            qwen_find,
            make_claude(cfg, claude_wait.use_path()),
            Path(args.repo),
            code_root=CODE_ROOT,
            send=alert.configured_send(cfg),
            second=make_second(cfg),
        )
        out = main_pass(runner)
        if ctx is not None:
            ctx.events += runner.events
    except (HarnessError, OSError, KeyError, subprocess.TimeoutExpired) as exc:
        print(f"harness.reviewer error: {exc}", file=sys.stderr)
        if ctx is not None:
            report_pass(ctx)  # blocks and publishing go on when the gate or review work fails
        return 2, f"error: {exc}"
    print(out)
    if ctx is not None:
        failed = finish_tickets(ctx) or failed  # a review may just have ended a ticket
        report_pass(ctx)
    if failed:
        return 2, failed
    return 0, ""


if __name__ == "__main__":
    raise SystemExit(main())
