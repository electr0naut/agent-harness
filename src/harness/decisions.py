"""D15: the host runner applies the reviewer's decisions, written as typed JSON files.

One file per decision, `<dir>/D-<yyyymmdd>-<n>.json`, on one branch of the review repository. Each
pass fetches that branch into a **host-only bare** repository (nothing is checked out), reads the
files with `git show`, and applies each new one **once, in id order**. What was applied or rejected
is kept in host-only state. The actions use the functions that already existed for a person (the
D11 reset, the D13 approval, the runner's attempt file, `kanban`), so nothing here widens what is
allowed; only the delivery changes. A decision never stops the runner.

Trust: whoever can push to that branch can write a decision. See the D15 report.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from . import (
    HarnessError,
    acceptance,
    copies,
    fixloop,
    isolated,
    keys,
    loader,
    pipeline,
    queue,
    repos,
    rerun,
    signing,
    specs,
    trusted,
)
from .gates import GIT_SAFE
from .loader_gate import gate_title, hold_title

Kanban = Callable[[list[str]], str]
Poster = Callable[[str], None]

ID_RE = re.compile(r"D-(\d{8})-([1-9]\d{0,3})")
REPO_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
CARD_RE = re.compile(r"t_[0-9a-f]{4,32}")
MAX_BYTES = 64_000
REF = "refs/heads/decisions"
# action -> the fields it needs beyond id, action, key and reason (and no others are accepted)
ACTIONS: dict[str, tuple[str, ...]] = {
    "unblock_once": ("card",),
    "approve_test_edit": ("head", "files"),
    "reset_attempt": (),
    "hold": (),
    "release": (),
    "retire_hidden": ("tests",),
    "refresh_copies": ("commit",),
    "load_tickets": ("tickets", "commit"),  # D25
    "rerun_mutation": (),  # D25
    "refresh_cards": (),
}
# D31: `before` puts a load in front of a ticket that waits in the queue, instead of at its end
OPTIONAL = {"load_tickets": ("before",)}
LISTS = ("files", "tests", "tickets")  # the fields that are lists of strings
MAX_LINE = 400
LONG_LINE = {"load_tickets": 3000}  # its result names cards for every ticket


@dataclass
class Settings:
    remote: str
    branch: str
    folder: str
    work_repo: str  # whose trusted `main` is the base of an approval or a reset
    pr: int
    pr_repo: str


def settings(cfg: dict) -> Settings | None:
    """From the host-only config; None when the table is absent or switched off."""
    d = cfg.get("decisions", {})
    if not d.get("enabled", False):
        return None
    try:
        return Settings(
            remote=str(d["remote"]),
            branch=str(d["branch"]),
            folder=str(d["dir"]).strip("/"),
            work_repo=str(d["work_repo"]),
            pr=int(d["pr"]),
            pr_repo=str(d["pr_repo"]),
        )
    except (KeyError, ValueError) as exc:
        raise HarnessError(f"[decisions] config is incomplete: {exc!r}") from exc


def state_path(root: Path | None = None) -> Path:
    return (root or trusted.TRUSTED_ROOT).parent / "decisions-state.json"


def read_state(root: Path | None = None) -> dict:
    """Only a missing file is an empty state. A corrupt one raises: else everything would replay."""
    path = state_path(root)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise HarnessError(f"decision state {path} is unreadable or corrupt: {exc}") from exc
    if not isinstance(data, dict):
        raise HarnessError(f"decision state {path} is corrupt: not an object")
    return data


def write_state(state: dict, root: Path | None = None) -> None:
    path = state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".decisions-")
    with os.fdopen(fd, "w") as fh:
        json.dump(state, fh, indent=1)
    os.replace(tmp, path)


def _git(repo: Path, *args: str) -> str:
    cmd = ["git", "-C", str(repo), *GIT_SAFE, "-c", "protocol.ext.allow=never", *args]
    p = subprocess.run(cmd, capture_output=True, check=False, timeout=60)
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace").strip()
        raise HarnessError(f"git {args[0]} failed: {err[-300:]}")
    return p.stdout.decode("utf-8", "replace")


def fetch(s: Settings, root: Path | None = None) -> Path:
    """The decision branch, fetched into a host-only bare repository."""
    bare = (root or trusted.TRUSTED_ROOT).parent / "decisions.git"
    if not bare.exists():
        bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", *GIT_SAFE, "init", "-q", "--bare", str(bare)], check=True, capture_output=True
        )
    _git(bare, "fetch", "-q", "--no-tags", s.remote, f"+refs/heads/{s.branch}:{REF}")
    return bare


def list_files(bare: Path, s: Settings) -> list[tuple[str, str, int]]:
    """(id, path, size) of every `<id>.json` in the folder, in id order. Other names are ignored."""
    out = []
    for entry in _git(bare, "ls-tree", "-l", "-z", REF, f"{s.folder}/").split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, kind, _sha, size = meta.split()
        name = path.rsplit("/", 1)[-1]
        stem = name.removesuffix(".json")
        if kind == "blob" and mode == "100644" and name.endswith(".json") and ID_RE.fullmatch(stem):
            out.append((stem, path, int(size)))

    def order(item):
        m = ID_RE.fullmatch(item[0])
        return m.group(1), int(m.group(2))

    return sorted(out, key=order)


def parse(text: str, decision_id: str) -> dict:
    """A validated decision. Anything unexpected is refused; nothing is guessed."""
    try:
        d = json.loads(text)
    except ValueError as exc:
        raise HarnessError(f"not valid JSON: {exc}") from exc
    if not isinstance(d, dict):
        raise HarnessError("not a JSON object")
    action = d.get("action")
    if not isinstance(action, str) or action not in ACTIONS:
        raise HarnessError(f"unknown action {str(action)[:40]!r}")
    need = ("id", "action", "key", "reason", *ACTIONS[action])
    missing = [f for f in need if not d.get(f)]
    if missing:
        raise HarnessError(f"missing field(s): {', '.join(missing)}")
    # optional: the repository the decision is about, when it is not [decisions] work_repo
    extra = sorted(set(d) - set(need) - {"repo", *OPTIONAL.get(action, ())})
    if extra:
        raise HarnessError(f"unexpected field(s) for {action}: {', '.join(extra)[:80]}")
    for f in need:
        if f not in LISTS and not (isinstance(d[f], str) and d[f].strip()):
            raise HarnessError(f"{f} must be a non-empty string")
    if d["id"] != decision_id:
        raise HarnessError(f"id {d['id'][:40]!r} does not match the file name")
    keys.check_key(d["key"])
    if "before" in d:
        if not isinstance(d["before"], str):
            raise HarnessError("before must be a ticket key")
        keys.check_key(d["before"], "ticket key")
    if "repo" in d and not (isinstance(d["repo"], str) and REPO_RE.fullmatch(d["repo"])):
        raise HarnessError("repo must be the name of a configured repository")
    if "card" in d and not CARD_RE.fullmatch(d["card"]):
        raise HarnessError("card is not a card id")
    if "head" in d and not re.fullmatch(r"[0-9a-f]{40}", d["head"]):
        raise HarnessError("head must be a 40-character commit sha")
    for f in LISTS:
        if f in d and not (isinstance(d[f], list) and all(isinstance(x, str) and x for x in d[f])):
            raise HarnessError(f"{f} must be a list of strings")
    if "commit" in d and not re.fullmatch(r"[0-9a-f]{40}", d["commit"]):
        raise HarnessError("commit must be a 40-character commit sha")
    return d


def _hold_card(cards: list[dict], key: str) -> dict | None:
    """The hold before a ticket: the one still holding, else the last one released.
    A ticket held, released and held again has a released card under the same title."""
    mine = [c for c in cards if c.get("title") == hold_title(key)]
    return _one([c for c in mine if c.get("status") != "done"] or mine[-1:], hold_title(key))


def _cards(kanban: Kanban) -> list[dict]:
    return [c for c in json.loads(kanban(["list", "--json"])) if c.get("status") != "archived"]


def _one(cards: list[dict], title: str) -> dict | None:
    mine = [c for c in cards if c.get("title") == title]
    if len(mine) > 1:
        raise HarnessError(f"more than one card is titled {title!r}")
    return mine[0] if mine else None


class Applier:
    def __init__(
        self,
        kanban: Kanban,
        kit: Path,
        s: Settings,
        clear_attempt: Callable[[str], None],
        root: Path | None = None,
        cfg: dict | None = None,
        reading_writer: copies.ReadingWriter | None = None,
        docker: rerun.Docker | None = None,
    ):
        self.kanban, self.kit, self.s, self.root = kanban, kit, s, root
        self.default = s  # `s` is replaced for the length of a decision that names a repository
        self.clear_attempt = clear_attempt
        self.cfg, self.reading_writer = cfg or {}, reading_writer
        self.docker = docker or isolated.docker_run
        self.bare: Path | None = None  # the fetched mirror of the review branch, set by run_pass

    def _base(self) -> str:
        return trusted.trusted_main(trusted.trusted_repo(Path(self.s.work_repo), self.root))

    def _for(self, d: dict) -> Settings:
        """The settings with the decision's repository. A name that is not in [repos] is refused:
        a decision can never point the runner at a folder the reviewed config does not list."""
        name = d.get("repo")
        if name is None or name == self.default.work_repo:
            return self.default
        if name not in repos.registry(self.cfg):
            raise HarnessError(f"repo {name!r} is not in [repos] of the reviewed config")
        return replace(self.default, work_repo=name)

    def apply(self, d: dict) -> str:
        self.s = self._for(d)
        try:
            return getattr(self, "_" + d["action"])(d)
        finally:
            self.s = self.default

    def deferred(self, d: dict) -> str | None:
        """Why `d` cannot be applied yet (it stays unrecorded and is tried on a later pass)."""
        if d["action"] != "refresh_copies":
            return None
        try:
            name = self._for(d).work_repo
        except HarnessError:
            return None  # `apply` refuses it, with the reason
        busy = [
            c["title"]
            for c in _cards(self.kanban)
            if c.get("status") == "running"
            and str(c.get("workspace_path") or "").rstrip("/").endswith(f"/work/{name}")
        ]
        return f"a {name} card is running ({busy[0]})" if busy else None

    def _table(self) -> copies.Table:
        t = copies.table(self.cfg, self.s.work_repo)
        if t is None:
            raise HarnessError(f"no [copies.{self.s.work_repo}] table in the reviewed config")
        return t

    def _retire_hidden(self, d: dict) -> str:
        path = copies.home(self.root) / self._table().history
        n = acceptance.retire(path, d["tests"], d["id"], d["reason"])
        return f"retired {n} hidden test(s) from the {self.s.work_repo} history"

    def _refresh_copies(self, d: dict) -> str:
        t = self._table()
        writer = self.reading_writer or copies.docker_writer(t.reading_container)
        out = copies.refresh(
            t, self.s.work_repo, self.bare, REF, d["commit"], d["id"], writer, root=self.root
        )
        return (
            f"refreshed the {self.s.work_repo} copies from {out['commit'][:12]}: design "
            f"sha256 {out['design_sha256'][:12]}, {out['hidden_files']} hidden test files"
        )

    # --- D25: loading tickets and rerunning mutation ---

    def _ticket_folder(self) -> str:
        t = self.cfg.get("tickets", {}).get(self.s.work_repo, {})
        folder = str(t.get("dir", "")).strip("/")
        if not folder or ".." in folder.split("/"):
            raise HarnessError(f"no [tickets.{self.s.work_repo}] dir in the reviewed config")
        return folder

    def _read_tickets(self, d: dict) -> list:
        """Every ticket file of the decision, from that commit of the published branch. All the
        refusals happen here, before a single card is made."""
        wanted, commit = d["tickets"], d["commit"]
        for k in wanted:
            keys.check_key(k, "ticket key")
        if len(set(wanted)) != len(wanted):
            raise HarnessError("a ticket is listed twice")
        if copies.is_ancestor(self.bare, commit, REF) is not True:
            raise HarnessError(f"commit {commit[:12]} is not on the published branch")
        loaded = {e["key"] for e in pipeline.read_registry(self.root) if not e["dropped"]}
        titles = {str(c.get("title", "")) for c in _cards(self.kanban)}
        again = [k for k in wanted if k in loaded or f"{k} · triage" in titles]
        if again:
            raise HarnessError(f"already loaded, so nothing was loaded: {', '.join(again)}")
        folder, out = self._ticket_folder(), []
        for k in wanted:
            raw = copies.blob(self.bare, commit, f"{folder}/{k}.md")
            ticket = loader.parse_ticket_text(raw.decode("utf-8"), f"{k}.md at {commit[:12]}")
            if ticket.key != k:
                raise HarnessError(f"{k}.md holds the ticket {ticket.key}")
            for dep in ticket.blocked_by:
                if dep in wanted[: len(out)]:
                    continue
                if dep in wanted:
                    raise HarnessError(f"{k} is listed before {dep}, which blocks it")
                # on the board: what the loader itself would wait on
                if not {gate_title(dep), f"{dep} · scribe"} & titles:
                    raise HarnessError(
                        f"{k} is blocked_by {dep}, which is neither loaded nor in the list"
                    )
            out.append(ticket)
        return out

    def _open_parents(self, card: dict, cards: list[dict], prefix: str) -> list[dict]:
        """The parents of `card` that are not done and whose title starts with `prefix`."""
        parents = json.loads(self.kanban(["show", card["id"], "--json"])).get("parents", [])
        return [
            c
            for c in cards
            if c["id"] in parents
            and c.get("status") != "done"
            and str(c.get("title", "")).startswith(prefix)
        ]

    def _load_place(self, d: dict, gated: bool) -> tuple[dict | None, list[str] | None]:
        """Where the load goes. With `before`: that ticket's triage card, which must not have
        started, and the open gates it waits on, which the load's first ticket waits on in its
        place. Without: the end of the queue, refused when the newest open ticket is not the end
        (a load was put in front of another), since the load would then start out of turn."""
        cards = _cards(self.kanban)
        if "before" in d:
            triage = _one(cards, f"{d['before']} · triage")
            if triage is None:
                raise HarnessError(f"{d['before']} has no triage card on the board")
            if triage.get("status") != "todo":
                raise HarnessError(
                    f"nothing can be loaded before {d['before']}: its triage is "
                    f"{triage.get('status')}, not todo (hold the ticket first)"
                )
            return triage, [c["id"] for c in self._open_parents(triage, cards, "accept ")]
        if gated:
            last = pipeline.open_gate(self.s.work_repo, {c["id"]: c for c in cards}, self.root)
            for c in cards:
                title = str(c.get("title", ""))
                if last and title.endswith(" · triage") and c.get("status") == "todo":
                    if any(g["id"] == last for g in self._open_parents(c, cards, "accept ")):
                        raise HarnessError(
                            f"the newest open ticket is not the last in the queue: "
                            f"{title.split(' · ')[0]} waits on it. Name `before`, or load when "
                            "that ticket has landed"
                        )
        return None, None

    def _load_tickets(self, d: dict) -> str:
        tickets = self._read_tickets(d)
        repo = self.kit / "work" / self.s.work_repo
        before = len(pipeline.read_registry(self.root))
        gated = bool(self.cfg.get("pipeline", {}).get("enabled", False))
        ahead_of, first_waits = self._load_place(d, gated)
        try:
            cards = loader.load(
                tickets, self.kanban, repo, self.kit, trusted_root=self.root,
                gate=gated, as_given=True, first_waits=first_waits,
            )  # fmt: skip
            if ahead_of:
                last = cards[tickets[-1].key]
                self.kanban(["link", last.get("accept", last["scribe"]), ahead_of["id"]])
        except (HarnessError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            done = [e["key"] for e in pipeline.read_registry(self.root)[before:]]
            raise HarnessError(
                f"THE LOAD FAILED PART-WAY: loaded in full: {', '.join(done) or 'none'}; cards of "
                f"another ticket may be on the board, check it. Cause: {exc}"
            ) from exc
        names = {c["id"]: str(c.get("title", "")).split(": ")[0] for c in _cards(self.kanban)}
        out = []
        for t in tickets:
            ids = cards[t.key]
            parents = json.loads(self.kanban(["show", ids["triage"], "--json"])).get("parents", [])
            waits = sorted(
                names.get(p, p)
                for p in parents
                if names.get(p, p) != t.key  # not its own card
            )
            gate = f", gate {ids['accept']}" if "accept" in ids else ""
            out.append(
                f"{t.key}: triage {ids['triage']}{gate}, triage waits on "
                f"{', '.join(waits) or 'nothing'}"
            )
        if ahead_of:
            out.append(f"{d['before']} now waits on {tickets[-1].key}")
        return f"loaded {len(tickets)} ticket(s) from {d['commit'][:12]}. " + ". ".join(out)

    def _rerun_mutation(self, d: dict) -> str:
        """Refused (not retried) while a card of the repository runs: `rerun` checks that."""
        args = rerun.request(d["key"], self.kit, self.root)
        out = rerun.rerun(args, self.docker, self.kanban)
        m = out["mutation"]
        if m.get("error"):
            counts = f"the mutation run errored: {m['error']}"
        else:
            counts = m.get("summary") or m.get("skipped") or "no counts"
        raw = Path(out["raw_report"]).name if out["raw_report"] else "none"
        return (
            f"mutation rerun of {d['key']} on {out['base'][:12]}..{out['head'][:12]}: {counts}. "
            f"Raw report in the host records: {raw}"
        )

    def _unblock_once(self, d: dict) -> str:
        card = next((c for c in _cards(self.kanban) if c.get("id") == d["card"]), None)
        if card is None:
            raise HarnessError(f"card {d['card']} is not on the board")
        if not str(card.get("title", "")).startswith(f"{d['key']} · "):
            raise HarnessError(f"card {d['card']} is not a {d['key']} stage card")
        if card.get("status") != "blocked":
            raise HarnessError(f"card {d['card']} is {card.get('status')}, not blocked")
        self.clear_attempt(d["card"])
        self.kanban(["unblock", d["card"]])
        return f"unblocked {d['card']} ({card['title']})"

    def _refresh_cards(self, d: dict) -> str:
        """For a ticket loaded before the roles read `ticket.md`: write that file from the host's
        copy of the ticket, give every stage card that has not run to its end the card text of
        today, and put the ticket back behind the one before it in the queue (a ticket blocked at
        triage is skipped by the queue, which is how it lost that link)."""
        key = d["key"]
        cards = _cards(self.kanban)
        mine = [c for c in cards if str(c.get("title", "")).startswith(f"{key} · ")]
        if not mine:
            raise HarnessError(f"{key} has no stage card on the board")
        busy = [c["title"] for c in mine if c.get("status") == "running"]
        if busy:
            raise HarnessError(f"a card of {key} is running: {', '.join(busy)}")
        ticket = loader.parse_ticket_text(specs.read_ticket(key, self.root), f"the host's {key}.md")
        run = self.kit / "work" / "runs" / key
        try:
            repo = Path((run / "repo.txt").read_text().strip())
        except OSError as exc:
            raise HarnessError(f"{key} has no repo.txt in its run folder: {exc}") from exc
        loader.write_ticket_file(ticket, self.kit)
        edited = []
        for stage in loader.STAGES:
            card = _one(mine, f"{key} · {stage}")
            if card is None or card.get("status") not in ("todo", "ready", "blocked"):
                continue
            body = loader.stage_body(stage, ticket, repo, self.kit)
            self.kanban(["edit", card["id"], "--body", body])
            edited.append(stage)
        out = f"ticket.md written for {key}; card text replaced on: {', '.join(edited) or 'none'}"
        triage = _one(mine, f"{key} · triage")
        before = self._queue_predecessor(key, cards)
        if triage and before and triage.get("status") in ("todo", "blocked"):
            parents = json.loads(self.kanban(["show", triage["id"], "--json"])).get("parents", [])
            if before["id"] not in parents:
                self.kanban(["link", before["id"], triage["id"]])
                out += f"; triage waits on '{before['title']}' again"
        return out

    def _queue_predecessor(self, key: str, cards: list[dict]) -> dict | None:
        """The open card that ends the ticket before `key` in the queue, if there is one."""
        path = queue.queue_path(self.root)
        if not path.exists():
            return None
        order = [t["key"] for t in json.loads(path.read_text())]
        if key not in order or order.index(key) == 0:
            return None
        prev = order[order.index(key) - 1]
        card = _one(cards, gate_title(prev)) or _one(cards, f"{prev} · scribe")
        return card if card and card.get("status") != "done" else None

    def _approve_test_edit(self, d: dict) -> str:
        e = fixloop.record_test_edit_approval(
            d["key"], self._base(), d["head"], d["files"], d["reason"], root=self.root
        )
        return f"approved {', '.join(e['files'])} at {e['head'][:12]} for {d['key']}"

    def _reset_attempt(self, d: dict) -> str:
        e = fixloop.record_reset(d["key"], self._base(), d["reason"], root=self.root)
        return f"reset {d['key']} on base {e['base'][:12]}"

    def _hold(self, d: dict) -> str:
        cards = _cards(self.kanban)
        triage = _one(cards, f"{d['key']} · triage")
        if triage is None:
            raise HarnessError(f"{d['key']} has no triage card")
        if triage["status"] != "todo":
            raise HarnessError(f"{d['key']} triage is {triage['status']}: only a waiting one")
        old = _hold_card(cards, d["key"])
        if old is not None and old["status"] != "done":
            raise HarnessError(f"{d['key']} already has a hold ({old['id']})")
        folder = self.kit / "work" / "cards" / d["key"]
        folder.mkdir(parents=True, exist_ok=True)
        body = folder / "hold.md"
        body.write_text(f"Hold before {d['key']} ({d['id']}). Nobody works this card.\n")
        hid = loader.create_card(
            self.kanban, hold_title(d["key"]), body, f"{d['key']}:hold:{d['id']}"
        )
        self.kanban(["link", hid, triage["id"]])
        return f"hold {hid} placed before {d['key']} triage"

    def _release(self, d: dict) -> str:
        cards = _cards(self.kanban)
        card = _hold_card(cards, d["key"])
        if card is None or card["status"] == "done":
            held = self._release_gate(d, cards)
            if held:
                return held
        if card is None:
            raise HarnessError(f"{d['key']} has no hold card")
        if card["status"] == "done":
            raise HarnessError(f"the hold {card['id']} before {d['key']} is already released")
        self.kanban(["complete", card["id"], "--summary", f"released by {d['id']}"])
        return f"released hold {card['id']} before {d['key']}"

    def _release_gate(self, d: dict, cards: list[dict]) -> str | None:
        """D20, D24: when the runner holds a ticket (a hidden regression, or its expected hidden
        tests not passing) its own gate is the hold. Only a gate the runner is holding can be
        released; one still waiting for its acceptance run cannot."""
        entry = pipeline.held_entry(d["key"], self.root)
        if entry is None:
            return None
        gate = next((c for c in cards if c.get("id") == entry["gate"]), None)
        if gate is None or gate["status"] == "done":
            return None
        self.kanban(["complete", gate["id"], "--summary", f"released by {d['id']}"])
        why = acceptance.hold_reason(entry["result"] or {})
        held = "after a hidden regression" if why == "hidden regression" else f"for: {why}"
        return f"released {gate_title(d['key'])} ({gate['id']}), held {held}"


def _safe(text: str, limit: int = MAX_LINE) -> str:
    """One line, with nothing that would notify a GitHub user."""
    return re.sub(r"\s+", " ", text).replace("@", "(at)").replace("`", "'")[:limit]


def run_pass(
    applier: Applier, post: Poster, log: Callable[[str], None] = print
) -> list[tuple[str, str]]:
    """Fetch, then apply every decision not yet recorded. Returns [(id, line)]."""
    s, root = applier.s, applier.root
    state = read_state(root)  # corrupt: raises, nothing is applied
    need = signing.required()  # D26: read before anything; unclear raises, nothing is applied
    bare = applier.bare = fetch(s, root)
    done: list[tuple[str, str]] = []
    for did, path, size in list_files(bare, s):
        if did in state:
            continue
        wrote = signing.describe(bare, REF, path)  # D26: shown with every decision
        try:
            # before the file is even parsed, so that an unsigned one can neither act nor
            # (by being deferred) hold the later ones back
            unsigned = need and signing.why_not_signed(bare, REF, path, need)
            if unsigned:
                raise HarnessError(f"not signed: {unsigned}")
            if size > MAX_BYTES:
                raise HarnessError(f"file is larger than {MAX_BYTES} bytes")
            decision = parse(_git(bare, "show", f"{REF}:{path}"), did)
        except HarnessError as exc:
            status, text, limit = "rejected", str(exc), MAX_LINE
        else:
            limit = LONG_LINE.get(decision["action"], MAX_LINE)
            why = applier.deferred(decision)
            if why:  # later ids wait too: decisions are applied in order
                log(f"decision deferred {did}: {why}; it and any later one wait")
                break
            # recorded before acting: a crash may lose a decision, but never applies it twice
            state[did] = {"status": "applying", "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
            write_state(state, root)
            try:
                status, text = "applied", applier.apply(decision)
            except (HarnessError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                status, text = "rejected", str(exc)
        state[did] = {
            "status": status, "result": text, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **wrote,
        }  # fmt: skip
        write_state(state, root)
        line = (
            f"{status} {did}: {_safe(text, limit)} [commit {wrote['commit'][:12]}, "
            f"{wrote['committed_at']}, signature: {wrote['signature']}]"
        )
        log(f"decision {line}")
        done.append((did, line))
        try:
            post(line)
        except (HarnessError, OSError, subprocess.SubprocessError) as exc:
            log(f"decision {did}: could not post the PR comment: {exc}")
    return done


def gh_poster(s: Settings) -> Poster:
    def post(line: str) -> None:
        p = subprocess.run(
            ["gh", "pr", "comment", str(s.pr), "--repo", s.pr_repo, "--body", line],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if p.returncode != 0:
            raise HarnessError(f"gh failed ({p.returncode}): {p.stderr.strip()[-200:]}")

    return post
