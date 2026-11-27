"""D20: publishing evidence, from an outbox that never holds the pipeline up.

What is to be published is written to a host-only outbox first; each pass then tries to send it: one
commit to the reports branch and, for most items, one pull-request comment. A failure keeps the item
for a later pass and, after three tries, raises one alert. Nothing waits on any of this.

The commit is built with git plumbing in a host-only **bare** repository: nothing is ever checked
out, so a link or a hook on the branch cannot make the host write anywhere.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import HarnessError, trusted
from .gates import GIT_SAFE

ALERT_AFTER = 3
AUTHOR = {"name": "harness runner", "email": "harness-runner@localhost"}


@dataclass
class Target:
    remote: str
    branch: str
    folder: str  # evidence folder in the reports repository
    pr: int
    pr_repo: str


def target(cfg: dict, repo_name: str) -> Target | None:
    """`[evidence.<repo>]` in the reviewed host config; None: the repository publishes nothing."""
    t = cfg.get("evidence", {}).get(repo_name)
    if t is None:
        return None
    try:
        return Target(
            str(t["remote"]), str(t["branch"]), str(t["folder"]).strip("/"),
            int(t["pr"]), str(t["pr_repo"]),
        )  # fmt: skip
    except (KeyError, ValueError, TypeError) as exc:
        raise HarnessError(f"[evidence.{repo_name}] is incomplete: {exc!r}") from exc


def outbox_path(root: Path | None = None) -> Path:
    return (root or trusted.TRUSTED_ROOT).parent / "outbox.json"


def read_outbox(root: Path | None = None) -> list[dict]:
    try:
        return json.loads(outbox_path(root).read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise HarnessError(f"the publishing outbox is unreadable or corrupt: {exc}") from exc


def write_outbox(items: list[dict], root: Path | None = None) -> None:
    path = outbox_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".outbox-")
    with os.fdopen(fd, "w") as fh:
        json.dump(items, fh, indent=1)
    os.replace(tmp, path)


def _safe_path(p: str) -> str:
    q = PurePosixPath(p)
    if q.is_absolute() or ".." in q.parts or not q.parts or q.parts[0] == ".git":
        raise HarnessError(f"refusing to publish to {p!r}")
    return str(q)


def enqueue(
    tg: Target,
    item_id: str,
    files: dict[str, str],
    message: str,
    comment: str | None,
    root: Path | None = None,
    replace: bool = False,
) -> None:
    """Queue one publication. The same id is queued once (`replace` swaps a waiting one's content,
    for the state file, where only the newest matters)."""
    for p in files:
        _safe_path(p)
    items = read_outbox(root)
    same = [i for i in items if i["id"] == item_id]
    if same and not replace:
        return
    items = [i for i in items if i["id"] != item_id]
    items.append(
        {
            "id": item_id,
            "remote": tg.remote,
            "branch": tg.branch,
            "pr": tg.pr,
            "pr_repo": tg.pr_repo,
            "files": files,
            "message": message,
            "comment": comment,
            "tries": 0,
            "sha": None,
            "alerted": False,
        }  # fmt: skip
    )
    write_outbox(items, root)


def _git(repo: Path, *args: str, data: bytes | None = None, env: dict | None = None) -> str:
    p = subprocess.run(
        ["git", "-C", str(repo), *GIT_SAFE, "-c", "protocol.ext.allow=never", *args],
        input=data, capture_output=True, check=False, timeout=120,
        env={**os.environ, **(env or {})},
    )  # fmt: skip
    if p.returncode != 0:
        raise HarnessError(f"git {args[0]} failed: {p.stderr.decode('utf-8', 'replace')[-300:]}")
    return p.stdout.decode("utf-8", "replace").strip()


def commit_and_push(item: dict, root: Path | None = None) -> str:
    """One commit with the item's files on top of the branch, pushed. Returns its short sha. A push
    that loses a race fails, and the next pass builds again on the newer head."""
    bare = (root or trusted.TRUSTED_ROOT).parent / "publish.git"
    if not bare.exists():
        bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", *GIT_SAFE, "init", "-q", "--bare", str(bare)], check=True, capture_output=True
        )
    ref = "refs/heads/publish-base"
    _git(bare, "fetch", "-q", "--no-tags", item["remote"], f"+refs/heads/{item['branch']}:{ref}")
    parent = _git(bare, "rev-parse", ref)
    with tempfile.TemporaryDirectory(dir=bare, prefix="index-") as tmp:
        env = {
            "GIT_INDEX_FILE": str(Path(tmp) / "index"),
            "GIT_AUTHOR_NAME": AUTHOR["name"], "GIT_AUTHOR_EMAIL": AUTHOR["email"],
            "GIT_COMMITTER_NAME": AUTHOR["name"], "GIT_COMMITTER_EMAIL": AUTHOR["email"],
        }  # fmt: skip
        _git(bare, "read-tree", parent, env=env)
        for path, text in sorted(item["files"].items()):
            blob = _git(bare, "hash-object", "-w", "--stdin", data=text.encode())
            _git(
                bare, "update-index", "--add", "--cacheinfo", f"100644,{blob},{_safe_path(path)}",
                env=env,
            )  # fmt: skip
        tree = _git(bare, "write-tree", env=env)
        if tree == _git(bare, "rev-parse", f"{parent}^{{tree}}"):
            return parent[:7]  # already there (a crash between the push and the comment)
        commit = _git(bare, "commit-tree", tree, "-p", parent, "-m", item["message"], env=env)
    _git(bare, "push", "-q", item["remote"], f"{commit}:refs/heads/{item['branch']}")
    return commit[:7]


def gh_comment(item: dict, body: str) -> None:
    p = subprocess.run(
        ["gh", "pr", "comment", str(item["pr"]), "--repo", item["pr_repo"], "--body", body],
        capture_output=True, text=True, check=False, timeout=60,
    )  # fmt: skip
    if p.returncode != 0:
        raise HarnessError(f"gh failed ({p.returncode}): {p.stderr.strip()[-200:]}")


def process(
    root: Path | None = None,
    push: Callable[[dict, Path | None], str] = commit_and_push,
    comment: Callable[[dict, str], None] = gh_comment,
    alert: Callable[[str], None] = lambda text: None,
    log: Callable[[str], None] = print,
) -> list[str]:
    """Send what is waiting, oldest first; stop at the first failure so the order holds. Never
    raises: publishing never blocks or holds anything."""
    done: list[str] = []
    try:
        items = read_outbox(root)
        while items:
            item = items[0]
            try:
                if not item["sha"]:
                    item["sha"] = push(item, root)
                    write_outbox(items, root)  # a later failure does not commit it twice
                if item["comment"]:
                    comment(item, f"{item['comment']} ({item['sha']})")
            except (HarnessError, OSError, ValueError, subprocess.SubprocessError) as exc:
                item["tries"] += 1
                log(f"publishing {item['id']} failed (try {item['tries']}): {exc}")
                if item["tries"] >= ALERT_AFTER and not item["alerted"]:
                    try:
                        alert(f"publishing {item['id']} has failed {item['tries']} times: {exc}")
                        item["alerted"] = True
                    except (HarnessError, OSError, subprocess.SubprocessError) as err:
                        log(f"could not send the publishing alert: {err}")
                write_outbox(items, root)
                break
            done.append(item["id"])
            items = items[1:]
            write_outbox(items, root)
    except (HarnessError, OSError, KeyError) as exc:
        log(f"publishing skipped: {exc}")
    return done
