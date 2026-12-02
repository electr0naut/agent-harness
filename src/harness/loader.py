"""Ticket loader: turns tickets/*.md into Kanban cards (HERMES_ORCHESTRATION B3). Stdlib only.

Per ticket, in dependency order: a parent card holding the ticket text, then six stage cards chained
with --parent. The first stage card also waits on the last card of every ticket in `blocked_by`.

The roles read the ticket from `work/runs/<KEY>/ticket.md`. The parent card's result reaches a stage
card too, as "Parent task results", but Hermes cuts that field at 4 KB, so it is not the source.
"""  # noqa: E501

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import HarnessError, hostkit, keys, pipeline, queue, repos, risk, specs, trusted
from .loader_gate import gate_title

STAGES = ["triage", "planner", "implementer", "gatekeeper", "reviewer", "scribe"]
KIT = Path("/srv/lab/agent-harness")
SCHEMAS = KIT / "schemas"
Kanban = Callable[[list[str]], str]
GATE_CARD = """Acceptance gate for {key}.
The host runner completes this card after the hidden suite has run.
Nobody works it, and nobody else completes it.
"""


@dataclass
class Ticket:
    key: str
    title: str
    rank: int
    blocked_by: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    body: str = ""
    raw: str = ""  # the whole file: front matter and body


def parse_ticket(path: Path) -> Ticket:
    return parse_ticket_text(path.read_text(), str(path))


def parse_ticket_text(text: str, path: str) -> Ticket:
    """`path` only names the source in an error."""
    m = re.match(r"\A\+\+\+\n(.*?)\n\+\+\+\n(.*)\Z", text, re.S)
    if not m:
        raise HarnessError(f"{path}: missing +++ front matter")
    try:
        meta = tomllib.loads(m.group(1))
        keys.check_key(meta["key"])
        for dep in meta.get("blocked_by", []):
            keys.check_key(dep, "blocked_by key")
        return Ticket(
            key=meta["key"],
            title=meta["title"],
            rank=int(meta.get("rank", 0)),
            blocked_by=list(meta.get("blocked_by", [])),
            labels=list(meta.get("labels", [])),
            body=m.group(2).strip(),
            raw=text,
        )
    except (KeyError, tomllib.TOMLDecodeError) as exc:
        raise HarnessError(f"{path}: bad front matter ({exc!r})") from exc


def order(tickets: list[Ticket], allow_external: bool = False) -> list[Ticket]:
    """Dependency order (ties by rank, then key). A cycle stops the load and names its keys."""
    by_key = {t.key: t for t in tickets}
    if len(by_key) != len(tickets):
        raise HarnessError("duplicate ticket keys")
    for t in tickets:
        for dep in t.blocked_by:
            if dep not in by_key and not allow_external:
                raise HarnessError(f"{t.key} is blocked_by unknown ticket {dep!r}")
    done: list[Ticket] = []
    left = sorted(tickets, key=lambda t: (t.rank, t.key))
    placed: set[str] = set()
    while left:
        ready = [t for t in left if all(d in placed or d not in by_key for d in t.blocked_by)]
        if not ready:
            raise HarnessError(f"dependency cycle among: {', '.join(sorted(t.key for t in left))}")
        nxt = ready[0]
        done.append(nxt)
        placed.add(nxt.key)
        left.remove(nxt)
    return done


def repo_config(kit: Path, repo: Path | None = None) -> dict:
    """harness.toml with the repo's overlay laid over it (empty when the file is unreadable)."""
    try:
        cfg = tomllib.loads((kit / "harness.toml").read_text())
    except (OSError, ValueError):
        return {}
    return repos.effective(cfg, repo, kit) if repo else cfg


def test_id_text(kit: Path, repo: Path | None = None) -> tuple[str, str, str]:
    """How the prompts name the collect command and a sample test id, from `[commands]`
    (`collect_display`, `id_example`, `id_kind`); pytest wording when the config says nothing."""
    commands = repo_config(kit, repo).get("commands", {})
    return (
        commands.get("collect_display", "pytest --collect-only -q"),
        commands.get("id_example", "tests/test_money.py::test_add"),
        commands.get("id_kind", "pytest node id"),
    )


def link_deps(repo: Path, cfg: dict) -> None:
    """Give the work repo the installed dependencies (`commands.deps_dir`) as a gitignored
    `node_modules` link, so a worker can run the project's own tests there."""
    deps = cfg.get("commands", {}).get("deps_dir")
    link = repo / "node_modules"
    if deps and Path(deps).is_dir() and not link.exists() and not link.is_symlink():
        link.symlink_to(deps)


def write_rule(profile: str) -> str:
    """How a worker creates files: the file tool only reaches /opt/data (HERMES_WRITE_SAFE_ROOT)."""
    scratch = f"/opt/data/profiles/{profile}/cache/scratch/"
    return (
        "Writing files: `write_file` works only under /opt/data. To create or change a file under "
        f"/srv/lab/agent-harness/work, write a short Python script into {scratch} with "
        "`write_file` and run it with the terminal tool (the script writes the file). "
        "Never use `execute_code`, shell redirection or heredocs."
    )


def ticket_text(t: Ticket) -> str:
    """What `work/runs/<KEY>/ticket.md` holds: the title and the whole body."""
    return f"# {t.key}: {t.title}\n\n{t.body}\n"


def write_ticket_file(t: Ticket, kit: Path = KIT) -> Path:
    """Write the ticket where the roles read it. The run folder is writable from the container, so
    neither it nor the file may be a symlink."""
    run = kit / "work" / "runs" / t.key
    run.mkdir(parents=True, exist_ok=True)
    if run.is_symlink() or run.resolve() != (kit / "work" / "runs").resolve() / t.key:
        raise HarnessError(f"the run folder of {t.key} is a symlink; refusing to write into it")
    path = run / "ticket.md"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as fh:
        fh.write(ticket_text(t))
    return path


def ticket_rule(run: Path) -> str:
    return (
        f"The whole ticket is the file {run}/ticket.md. Read it with the file tool from its first "
        "line to its last before anything else, in several reads if one does not return all of "
        "it. The copy in the parent task results is cut short: never work from it, and never "
        "block because that copy is cut.\n"
    )


def stage_body(stage: str, t: Ticket, repo: Path, kit: Path = KIT) -> str:
    run = kit / "work" / "runs" / t.key
    sch = kit / "schemas"
    collect_text, id_example, id_kind = test_id_text(kit, repo)
    common = (
        f"Ticket {t.key}: {t.title}.\n"
        f"{ticket_rule(run)}"
        f"Work folder for this ticket's JSON files: {run} (create it if missing).\n"
        f"Fixture repository: {repo} (local only; never push, never add a remote).\n"
        f"{write_rule(stage)}\n"
        "Finish by calling kanban_complete with a short summary and the stage's JSON as metadata, "
        "or kanban_block with a reason.\n\n"
    )
    bodies = {
        "triage": (
            f"Judge readiness. Follow your role. Write {run}/readiness.json (schema {sch}/readiness.json) "  # noqa: E501
            "and pass the same JSON as metadata. If `ready` is false, call kanban_block with kind "
            "needs_input and the questions for the author."
        ),
        "planner": (
            f"Plan the ticket from {run}/readiness.json. Write {run}/plan.json (schema {sch}/plan.json) "  # noqa: E501
            f"and pass it as metadata. Name every planned test by its full {id_kind}, exactly as "  # noqa: E501
            f"`{collect_text}` prints it (for example `{id_example}`), never a bare "  # noqa: E501
            "function name. If the plan cannot cover every criterion, call kanban_block."
        ),
        "implementer": (
            f"In {repo}: run `git -C {repo} rev-parse main` and save the sha in {run}/base.txt; then run "  # noqa: E501
            f"`git -C {repo} checkout -B harness/{t.key} <that sha>` (never a bare `checkout -b`: the "  # noqa: E501
            "current HEAD may be another ticket's branch); write the planned tests, then the code; "  # noqa: E501
            "run the project's lint and the planned tests; commit on that branch; finally run "
            f"`git -C {repo} checkout --detach` so no branch stays checked out. Never check out, merge "  # noqa: E501
            "into, reset or otherwise change `main`. If you need code from another ticket, stop and "  # noqa: E501
            "call kanban_block. "
            f"Write {run}/implement.json (schema {sch}/implement.json) and pass it as metadata. In "
            f"`ac_tests` and `extra_tests` give each test as its full {id_kind}, copied from "
            f"`{collect_text}` (for example `{id_example}`), never a bare function "  # noqa: E501
            "name: the gates compare ids exactly. "
            "If lint or the planned tests still fail after 2 attempts, call kanban_block."
        ),
        "gatekeeper": (
            f"Read the base sha from {run}/base.txt with the file tool, then run exactly this one command "  # noqa: E501
            f"with the sha substituted: {kit}/.venv-container/bin/python -m harness.gates "
            f"--config {kit}/harness.toml --repo {repo} --base <sha> --head harness/{t.key} "
            f"--implement {run}/implement.json --acs {run}/readiness.json --report {run}/gates.json"  # noqa: E501
            " (the command ends at gates.json: no further argument). Make no judgment calls. Read the report file and pass its JSON as metadata. If the exit code "  # noqa: E501
            "is not 0, call kanban_block with the failing fields."
        ),
        "reviewer": ("Reserved for the host reviewer runner: do not work this card."),
        "scribe": (
            f"Write {run}/handoff.md as the handoff skill says, plus the MR description from "
            f"{kit}/template/mr_description.md filled from the JSON files in {run}. Pass the two paths "  # noqa: E501
            "as metadata. Never push."
        ),
    }
    return common + bodies[stage] + "\n"


def create_card(kanban: Kanban, title: str, body_file: Path, key: str, **opts) -> str:
    args = ["create", title, "--body-file", str(body_file), "--idempotency-key", key, "--json"]
    if opts.get("assignee"):
        args += ["--assignee", opts["assignee"]]
    for parent in opts.get("parents", []):
        args += ["--parent", parent]
    if opts.get("workspace"):
        args += ["--workspace", opts["workspace"]]
    try:
        return json.loads(kanban(args))["id"]
    except (ValueError, KeyError) as exc:
        raise HarnessError(f"could not read the new card id for {title!r}: {exc!r}") from exc


def load(
    tickets: list[Ticket],
    kanban: Kanban,
    repo: Path,
    kit: Path = KIT,
    dry_run: bool = False,
    notify_chat: str | None = None,
    trusted_root: Path | None = None,
    hold: str | None = None,
    gate: bool = False,
    as_given: bool = False,
    first_waits: list[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Create the cards. Returns {KEY: {"ticket": id, "triage": id, ..., "scribe": id}}.

    `hold` creates one unassigned card that the first ticket's triage waits for (nobody works an
    unassigned card): the tickets are on the board but nothing starts until that card is completed.
    The id comes back under `"_hold"`.

    `as_given` (D25) loads the tickets in the order of the list instead of sorting them by rank. The
    caller has checked that no ticket comes before one it is blocked by.

    `gate` (D20, `[pipeline] enabled`) puts an unassigned `accept <KEY>` card after each ticket's
    scribe. Whatever follows a ticket waits on that card, which only the runner completes, after the
    hidden suite has run. The first ticket of a load also waits on the last open gate of the
    repository, so a new load never starts beside an unfinished ticket.

    `first_waits` (D31) replaces that last open gate: the cards the first ticket waits on when the
    load goes in front of a ticket that is already in the queue.
    """
    cards: dict[str, dict[str, str]] = {}
    cdir = kit / "work" / "cards"

    def sequence() -> list[Ticket]:
        return list(tickets) if as_given else order(tickets, allow_external=True)

    if not dry_run:  # the trusted main lives on the host; the work repo's main is reset to it
        trusted.init_or_sync(repo, kit / "work", trusted_root)
        link_deps(repo, repo_config(kit, repo))
    if not dry_run:
        queue.write_queue(sequence(), trusted_root)
        risk.record_labels(tickets, trusted_root)  # host-only: the review's tier reads them
        specs.record_tickets(tickets, trusted_root)  # host-only: the spec pass reads them
    prev_scribe: str | None = None  # tickets run one at a time: each waits for the previous scribe
    if hold and not dry_run:
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "hold.md").write_text(f"Hold: {hold}\nComplete this card to let the queue start.\n")
        prev_scribe = create_card(kanban, f"HOLD: {hold}", cdir / "hold.md", f"hold:{hold}")
        cards["_hold"] = {"hold": prev_scribe}
    before: list[str] = []  # what an earlier load leaves for this load's first ticket to wait on
    if first_waits is not None:
        before = list(first_waits)
    elif gate and not dry_run:
        last = pipeline.open_gate(repo.name, pipeline.board(kanban), trusted_root)
        before = [last] if last else []
    for t in sequence():  # a blocker may already be on the board
        tdir = cdir / t.key
        ids: dict[str, str] = {}
        if dry_run:
            print(f"{t.key}: parent + {' -> '.join(STAGES)}; waits on {t.blocked_by or 'nothing'}")
            cards[t.key] = {s: f"<{t.key}:{s}>" for s in ["ticket", *STAGES]}
            continue
        tdir.mkdir(parents=True, exist_ok=True)
        rdir = kit / "work" / "runs" / t.key  # the runner reads the repository from here
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "repo.txt").write_text(f"{repo}\n")
        write_ticket_file(t, kit)
        (tdir / "ticket.md").write_text(ticket_text(t))
        ids["ticket"] = create_card(
            kanban, f"{t.key}: {t.title}", tdir / "ticket.md", f"{t.key}:ticket"
        )
        kanban(["complete", ids["ticket"], "--summary", f"{t.key}: {t.title}\n\n{t.body}"])
        prev = ids["ticket"]
        for stage in STAGES:
            (tdir / f"{stage}.md").write_text(stage_body(stage, t, repo, kit))
            parents = [prev]
            if stage == "triage":
                parents += [dep_scribe(kanban, cards, d) for d in t.blocked_by]
                for wait in (prev_scribe, *before):
                    if wait and wait not in parents:
                        parents.append(wait)
            ids[stage] = create_card(
                kanban,
                f"{t.key} · {stage}",
                tdir / f"{stage}.md",
                f"{t.key}:{stage}",
                assignee=stage,
                parents=parents,
                workspace=f"dir:{repo}",
            )
            prev = ids[stage]
            if notify_chat:  # Hermes's own notifier: passive message, no model call, no wake
                kanban(notify_args(ids[stage], notify_chat))
        if gate:
            (tdir / "accept.md").write_text(GATE_CARD.format(key=t.key))
            ids["accept"] = create_card(
                kanban,
                gate_title(t.key),
                tdir / "accept.md",
                f"{t.key}:accept",
                parents=[ids["scribe"]],
            )
            pipeline.register(t.key, repo.name, ids, trusted_root)  # host-only
        cards[t.key] = ids
        before = []
        prev_scribe = ids["accept"] if gate else ids["scribe"]
    return cards


def dep_scribe(kanban: Kanban, cards: dict[str, dict[str, str]], key: str) -> str:
    """The card that ends a blocker: its acceptance gate, or its scribe for a ticket loaded before
    gates existed. From this load, or already on the board (a partial reload)."""
    if key in cards:
        return cards[key].get("accept") or cards[key]["scribe"]
    live = {
        c["title"]: c["id"]
        for c in json.loads(kanban(["list", "--json"]))
        if c["status"] != "archived"
    }
    for title in (gate_title(key), f"{key} · scribe"):
        if title in live:
            return live[title]
    raise HarnessError(f"blocker {key} has no scribe card on the board; load it first")


def notify_args(card_id: str, chat_id: str) -> list[str]:
    chat_type = "group" if chat_id.startswith("-") else "dm"
    return ["notify-subscribe", card_id, "--platform", "telegram", "--chat-id", chat_id,
            "--chat-type", chat_type, "--delivery-mode", "notify"]  # fmt: skip


def telegram_home_chat() -> str:
    """The Telegram home channel id from the container's .env (read, never printed)."""
    p = subprocess.run(
        ["docker", "exec", "-u", "hermes", "hermes", "sh", "-c",
         "grep -m1 '^TELEGRAM_HOME_CHANNEL=' /opt/data/.env | cut -d= -f2-"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    chat = p.stdout.strip().strip("'\"")
    if not chat:
        raise HarnessError("TELEGRAM_HOME_CHANNEL is not set in the container .env")
    return chat


def hermes_kanban(args: list[str]) -> str:
    proc = subprocess.run(
        ["docker", "exec", "-u", "hermes", "hermes", "hermes", "kanban", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise HarnessError(
            f"kanban {' '.join(args[:2])} failed ({proc.returncode}): {proc.stderr.strip()}"
        )
    return proc.stdout


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness.loader")
    ap.add_argument("tickets", nargs="+", help="ticket files, e.g. eval/fixture/tickets/PRC-1.md")
    ap.add_argument("--repo", default=str(KIT / "work" / "fixture-repo"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--hold", help="load the tickets but keep them waiting on a hold card")
    ap.add_argument(
        "--notify-telegram",
        action="store_true",
        help="subscribe every stage card to the Telegram home channel (passive pings)",
    )
    args = ap.parse_args(argv)
    try:
        tickets = [parse_ticket(Path(p)) for p in args.tickets]
        chat = telegram_home_chat() if args.notify_telegram and not args.dry_run else None
        host = tomllib.loads((hostkit.code_root() / "harness.host.toml").read_text())
        cards = load(
            tickets, hermes_kanban, Path(args.repo), dry_run=args.dry_run, notify_chat=chat,
            hold=args.hold, gate=bool(host.get("pipeline", {}).get("enabled", False)),
        )  # fmt: skip
    except (HarnessError, OSError) as exc:
        print(f"harness.loader error: {exc}", file=sys.stderr)
        return 2
    if not args.dry_run:
        print(json.dumps(cards, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
