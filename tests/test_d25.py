"""D25: loading and mutation reruns as decisions, and a block that carries its own evidence."""

import json
import subprocess
from pathlib import Path

import pytest
from test_d20 import CFG, REPO, World, git
from test_d22 import World as MutationWorld
from test_d22 import board as running_board
from test_d22 import card, local_docker

from harness import decisions, fixloop, hostkit, pipeline, publish, records

BRANCH, FOLDER, TICKETS = "review", "docs/decisions", "docs/tickets"


def ticket(key, blocked_by=(), rank=0, name=None):
    deps = ", ".join(f'"{d}"' for d in blocked_by)
    return (
        f'+++\nkey = "{name or key}"\ntitle = "title {key}"\nrank = {rank}\n'
        f"blocked_by = [{deps}]\nlabels = []\n+++\nbody of {key}\n\nAcceptance criteria\n"
        "- AC0: it works\n"
    )


class Published:
    """The published branch (a real repository the runner fetches) over the D20 pipeline world."""

    def __init__(self, tmp_path):
        self.w = World(tmp_path)
        self.origin = tmp_path / "origin"
        subprocess.run(["git", "init", "-q", "-b", BRANCH, str(self.origin)], check=True)
        git(self.origin, "commit", "-q", "--allow-empty", "-m", "i")
        self.posted, self.logged, self.n = [], [], 0
        self.settings = decisions.Settings(str(self.origin), BRANCH, FOLDER, REPO, 47, "o/r")
        self.cfg = CFG | {"tickets": {REPO: {"dir": TICKETS}}, "pipeline": {"enabled": True}}
        self.docker, self.board = None, self.w.board

    def commit(self, files):
        for name, text in files.items():
            p = self.origin / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-q", "--allow-empty", "-m", "c")
        return git(self.origin, "rev-parse", "HEAD")

    def tickets(self, **texts):
        return self.commit({f"{TICKETS}/{k.replace('_', '-')}.md": v for k, v in texts.items()})

    def decide(self, action, key="FXL-14", did=None, **fields):
        self.n += 1
        did = did or f"D-20261127-{self.n}"
        body = {"id": did, "action": action, "key": key, "reason": "r", **fields}
        self.commit({f"{FOLDER}/{did}.json": json.dumps(body)})

    def run(self):
        applier = decisions.Applier(
            self.board, self.w.kit, self.settings, lambda c: None, root=self.w.root,
            cfg=self.cfg, docker=self.docker,
        )  # fmt: skip
        return [x for _, x in decisions.run_pass(applier, self.posted.append, self.logged.append)]


@pytest.fixture
def p(tmp_path):
    return Published(tmp_path)


def titles(board):
    return sorted(c["title"] for c in board.cards.values())


# --- load_tickets ---


def test_two_tickets_load_and_the_second_waits_on_the_firsts_gate(p):
    commit = p.tickets(FXL_14=ticket("FXL-14"), FXL_15=ticket("FXL-15", ["FXL-14"]))
    p.decide("load_tickets", tickets=["FXL-14", "FXL-15"], commit=commit)
    (line,) = p.run()
    assert line.startswith("applied D-20261127-1: loaded 2 ticket(s) from " + commit[:12]), line
    gate14 = p.board.find("accept FXL-14")["id"]
    assert gate14 in p.board.find("FXL-15 · triage")["parents"]
    for key in ("FXL-14", "FXL-15"):
        triage, gate = p.board.find(f"{key} · triage")["id"], p.board.find(f"accept {key}")["id"]
        assert f"{key}: triage {triage}, gate {gate}" in line
    assert "FXL-14: triage" in line and "triage waits on nothing" in line
    assert "triage waits on accept FXL-14" in line
    assert [e["key"] for e in pipeline.read_registry(p.w.root)] == ["FXL-14", "FXL-15"]
    assert p.posted == [line]  # the PR comment is that line
    assert p.board.status("FXL-15 · triage") == "todo"


def test_the_list_order_is_kept_and_a_later_load_waits_on_the_open_gate(p):
    # rank would put FXL-14 first: the list says otherwise, as "FXL-17, then FXL-14" did
    commit = p.tickets(FXL_17=ticket("FXL-17", rank=17), FXL_14=ticket("FXL-14", rank=14))
    p.decide("load_tickets", tickets=["FXL-17", "FXL-14"], commit=commit)
    (line,) = p.run()
    gate17 = p.board.find("accept FXL-17")["id"]
    assert gate17 in p.board.find("FXL-14 · triage")["parents"], line
    p.decide("load_tickets", tickets=["FXL-18"], commit=p.tickets(FXL_18=ticket("FXL-18")))
    (second,) = p.run()
    assert "triage waits on accept FXL-14" in second


def queue_of_three(p):
    """FXL-14 landed; FXL-15 is held and FXL-16 waits behind it."""
    commit = p.tickets(
        FXL_14=ticket("FXL-14"), FXL_15=ticket("FXL-15"), FXL_16=ticket("FXL-16", ["FXL-15"])
    )
    p.decide("load_tickets", tickets=["FXL-14", "FXL-15", "FXL-16"], commit=commit)
    p.decide("hold", key="FXL-15")
    p.run()
    for stage in ("triage", "planner", "implementer", "gatekeeper", "reviewer", "scribe"):
        p.board(["complete", p.board.find(f"FXL-14 · {stage}")["id"]])
    p.board(["complete", p.board.find("accept FXL-14")["id"]])


def test_a_load_before_a_waiting_ticket_runs_ahead_of_it(p):
    # RCD-6A on 2026-12-01: a fix ticket loaded at the end waited on the last ticket, which
    # waited on a held one, which waited on the fix
    queue_of_three(p)
    commit = p.tickets(FXL_14A=ticket("FXL-14A", ["FXL-14"]))
    p.decide("load_tickets", tickets=["FXL-14A"], commit=commit, before="FXL-15")
    line = p.run()[-1]
    assert "FXL-14A: triage" in line and "FXL-15 now waits on FXL-14A" in line, line
    assert "accept FXL-16" not in line
    new, old = p.board.find("FXL-14A · triage"), p.board.find("FXL-15 · triage")
    assert p.board.find("accept FXL-16")["id"] not in new["parents"]
    assert p.board.find("accept FXL-14A")["id"] in old["parents"]
    assert p.board.status("FXL-14A · triage") == "ready"
    assert p.board.status("FXL-15 · triage") == "todo"


def test_a_load_before_a_ticket_waits_on_what_that_ticket_waits_on(p):
    commit = p.tickets(FXL_14=ticket("FXL-14"), FXL_15=ticket("FXL-15"))
    p.decide("load_tickets", tickets=["FXL-14", "FXL-15"], commit=commit)
    p.run()
    commit = p.tickets(FXL_14A=ticket("FXL-14A"), FXL_14B=ticket("FXL-14B"))
    p.decide("load_tickets", tickets=["FXL-14A", "FXL-14B"], commit=commit, before="FXL-15")
    line = p.run()[-1]
    gate = {k: p.board.find(f"accept {k}")["id"] for k in ("FXL-14", "FXL-14A", "FXL-14B")}
    assert gate["FXL-14"] in p.board.find("FXL-14A · triage")["parents"], line
    assert gate["FXL-14A"] in p.board.find("FXL-14B · triage")["parents"]
    assert gate["FXL-14B"] in p.board.find("FXL-15 · triage")["parents"]
    assert p.board.status("FXL-14A · triage") == "todo"


@pytest.mark.parametrize(
    ("before", "said"),
    [("FXL-14", "its triage is done, not todo"), ("FXL-99", "FXL-99 has no triage card")],
)
def test_a_load_before_a_ticket_that_started_or_is_unknown_loads_nothing(p, before, said):
    queue_of_three(p)
    commit = p.tickets(FXL_14A=ticket("FXL-14A"))
    p.decide("load_tickets", tickets=["FXL-14A"], commit=commit, before=before)
    line = p.run()[-1]
    assert line.startswith("rejected") and said in line, line
    assert "FXL-14A · triage" not in titles(p.board)


def test_a_load_at_the_end_is_refused_while_an_inserted_ticket_is_open(p):
    queue_of_three(p)
    commit = p.tickets(FXL_14A=ticket("FXL-14A"), FXL_17=ticket("FXL-17"))
    p.decide("load_tickets", tickets=["FXL-14A"], commit=commit, before="FXL-15")
    p.decide("load_tickets", tickets=["FXL-17"], commit=commit)
    first, second = p.run()[-2:]
    assert first.startswith("applied"), first
    assert second.startswith("rejected") and "FXL-15 waits on it" in second, second
    assert "FXL-17 · triage" not in titles(p.board)


def test_before_is_a_ticket_key_and_only_a_load_takes_it():
    base = {"id": "D-20261127-1", "key": "FXL-14", "reason": "r"}
    load = {"action": "load_tickets", "tickets": ["FXL-14"], "commit": "7" * 40}
    assert decisions.parse(json.dumps(base | load | {"before": "FXL-15"}), base["id"])
    for extra in (
        load | {"before": "not a key"},
        load | {"before": 7},
        {"action": "hold", "before": "FXL-15"},
    ):
        with pytest.raises(decisions.HarnessError):
            decisions.parse(json.dumps(base | extra), base["id"])


def test_the_files_come_from_the_named_commit(p):
    old = p.tickets(FXL_14=ticket("FXL-14"))
    p.tickets(FXL_14=ticket("FXL-14").replace("title FXL-14", "changed later"))
    p.decide("load_tickets", tickets=["FXL-14"], commit=old)
    p.run()
    assert "FXL-14: title FXL-14" in titles(p.board)


def test_a_decision_applied_twice_is_applied_once(p):
    commit = p.tickets(FXL_14=ticket("FXL-14"))
    p.decide("load_tickets", tickets=["FXL-14"], commit=commit)
    p.run()
    before = titles(p.board)
    assert p.run() == [] and titles(p.board) == before
    p.decide("load_tickets", tickets=["FXL-14"], commit=commit)  # the same thing, a new id
    (line,) = p.run()
    assert line.startswith("rejected") and "already loaded" in line and titles(p.board) == before


@pytest.mark.parametrize(
    "files, wanted, said",
    [
        ({"FXL_14": ticket("FXL-14")}, ["FXL-14", "FXL-15"], "FXL-15.md is missing"),
        ({"FXL_14": ticket("FXL-14", ["FXL-13"])}, ["FXL-14"], "neither loaded nor in the list"),
        (
            {"FXL_14": ticket("FXL-14"), "FXL_15": ticket("FXL-15", ["FXL-14"])},
            ["FXL-15", "FXL-14"],
            "listed before FXL-14",
        ),
        ({"FXL_14": ticket("FXL-14", name="FXL-99")}, ["FXL-14"], "holds the ticket FXL-99"),
        ({"FXL_14": "no front matter"}, ["FXL-14"], "front matter"),
        ({"FXL_14": ticket("FXL-14")}, ["FXL-14", "FXL-14"], "listed twice"),
        ({"FXL_14": ticket("FXL-14")}, ["../FXL-14"], "ticket key"),
        # the second file is bad: the first must not be loaded either
        (
            {"FXL_14": ticket("FXL-14"), "FXL_15": ticket("FXL-15", ["FXL-9"])},
            ["FXL-14", "FXL-15"],
            "neither loaded nor in the list",
        ),
    ],
)
def test_each_refusal_loads_nothing(p, files, wanted, said):
    p.decide("load_tickets", tickets=wanted, commit=p.tickets(**files))
    (line,) = p.run()
    assert line.startswith("rejected") and said in line, line
    assert p.board.cards == {} and pipeline.read_registry(p.w.root) == []


def test_a_commit_that_is_not_on_the_published_branch_is_refused(p):
    git(p.origin, "checkout", "-q", "-b", "side")
    side = p.tickets(FXL_14=ticket("FXL-14"))
    git(p.origin, "checkout", "-q", BRANCH)
    for commit in (side, "1" * 40):
        p.decide("load_tickets", tickets=["FXL-14"], commit=commit)
    lines = p.run()
    assert all("not on the published branch" in x for x in lines) and p.board.cards == {}


def test_a_ticket_in_the_registry_is_refused_even_without_cards(p):
    pipeline.register("FXL-14", REPO, {"triage": "t", "scribe": "s", "accept": "a"}, p.w.root)
    p.decide("load_tickets", tickets=["FXL-14"], commit=p.tickets(FXL_14=ticket("FXL-14")))
    (line,) = p.run()
    assert "already loaded" in line and p.board.cards == {}


def test_without_a_configured_folder_nothing_is_loaded(p):
    p.cfg = CFG
    p.decide("load_tickets", tickets=["FXL-14"], commit=p.tickets(FXL_14=ticket("FXL-14")))
    assert "no [tickets.fix-lens] dir" in p.run()[0] and p.board.cards == {}


# --- a decision about another repository ---

OTHER = "recon-desk"


def other_repo(p):
    """A second work repository, listed in [repos], with its own ticket folder."""
    repo = p.w.kit / "work" / OTHER
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("base\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    p.cfg = p.cfg | {
        "repos": {OTHER: {"overlay": "eval/no-overlay.toml"}},
        "tickets": {REPO: {"dir": TICKETS}, OTHER: {"dir": "docs/other-tickets"}},
    }
    return repo


def test_a_decision_that_names_a_repository_loads_that_repositorys_tickets(p):
    repo = other_repo(p)
    commit = p.commit({"docs/other-tickets/RCD-1.md": ticket("RCD-1")})
    p.decide("load_tickets", key="RCD-1", tickets=["RCD-1"], commit=commit, repo=OTHER)
    (line,) = p.run()
    assert line.startswith("applied D-20261127-1: loaded 1 ticket(s)"), line
    assert [(e["key"], Path(e["repo"]).name) for e in pipeline.read_registry(p.w.root)] == [
        ("RCD-1", OTHER)
    ]
    assert (p.w.kit / "work" / "runs" / "RCD-1" / "repo.txt").read_text().strip() == str(repo)


def test_the_next_decision_without_a_repository_is_about_the_default_one_again(p):
    other_repo(p)
    first = p.commit({"docs/other-tickets/RCD-1.md": ticket("RCD-1")})
    p.decide("load_tickets", key="RCD-1", tickets=["RCD-1"], commit=first, repo=OTHER)
    second = p.tickets(FXL_14=ticket("FXL-14"))
    p.decide("load_tickets", tickets=["FXL-14"], commit=second)
    lines = p.run()
    assert all(line.startswith("applied") for line in lines), lines
    assert [(e["key"], Path(e["repo"]).name) for e in pipeline.read_registry(p.w.root)] == [
        ("RCD-1", OTHER), ("FXL-14", REPO),
    ]  # fmt: skip


def test_a_ticket_folder_is_never_shared_between_repositories(p):
    other_repo(p)
    commit = p.tickets(FXL_14=ticket("FXL-14"))  # in the default repository's folder
    p.decide("load_tickets", tickets=["FXL-14"], commit=commit, repo=OTHER)
    assert "rejected" in p.run()[0] and p.board.cards == {}


@pytest.mark.parametrize("name", ["nowhere", "../fix-lens", "Fix-Lens", "", 3, ["recon-desk"]])
def test_a_repository_that_is_not_in_the_reviewed_config_is_refused(p, name):
    other_repo(p)
    commit = p.commit({"docs/other-tickets/RCD-1.md": ticket("RCD-1")})
    p.decide("load_tickets", key="RCD-1", tickets=["RCD-1"], commit=commit, repo=name)
    (line,) = p.run()
    assert "rejected" in line and "repo" in line, line
    assert p.board.cards == {} and pipeline.read_registry(p.w.root) == []


def test_naming_the_default_repository_changes_nothing(p):
    commit = p.tickets(FXL_14=ticket("FXL-14"))
    p.decide("load_tickets", tickets=["FXL-14"], commit=commit, repo=REPO)
    assert p.run()[0].startswith("applied")


def test_a_load_that_fails_part_way_says_what_was_made(p):
    real = p.board

    class Breaks:
        cards = real.cards

        def __call__(self, args):
            if args[0] == "create" and args[1].startswith("FXL-15 · planner"):
                raise subprocess.TimeoutExpired("hermes", 60)
            return real(args)

        def __getattr__(self, name):
            return getattr(real, name)

    p.board = Breaks()
    commit = p.tickets(FXL_14=ticket("FXL-14"), FXL_15=ticket("FXL-15"))
    p.decide("load_tickets", tickets=["FXL-14", "FXL-15"], commit=commit)
    (line,) = p.run()
    assert line.startswith("rejected") and "FAILED PART-WAY" in line
    assert "loaded in full: FXL-14" in line
    assert p.run() == []  # never retried by itself


def test_a_long_result_is_not_cut_and_cannot_notify_anyone(p):
    keys = [f"FXL-{n}" for n in range(14, 22)]
    commit = p.commit({f"{TICKETS}/{k}.md": ticket(k) for k in keys})
    p.decide("load_tickets", tickets=keys, commit=commit)
    (line,) = p.run()
    assert len(line) > 400 and "FXL-21: triage" in line and "\n" not in line and "@" not in line


# --- rerun_mutation ---


def mutation_decision(tmp_path, monkeypatch, cards=(), listed=("test/static-checks.test.js",)):
    (tmp_path / "sample").mkdir()
    sample = MutationWorld(tmp_path / "sample", listed=listed)
    monkeypatch.setattr(hostkit, "code_root", lambda: sample.kit)
    records.save("SMP-1", "approval", {"base": sample.base, "head": sample.head}, sample.root)
    (sample.root.parent / "pipeline.json").write_text(
        json.dumps([{"key": "SMP-1", "repo": "sample", "loaded_at": 0, "dropped": False}])
    )
    p = Published(tmp_path / "published")
    p.w.root, p.w.kit = sample.root, sample.kit
    real_docker = local_docker([])
    p.docker, p.board = real_docker, running_board(*cards)
    p.decide("rerun_mutation", key="SMP-1")
    return sample, p


def test_a_rerun_decision_gives_the_counts_and_the_raw_report(tmp_path, monkeypatch):
    sample, p = mutation_decision(tmp_path, monkeypatch)
    (line,) = p.run()
    assert line.startswith("applied") and "mutation rerun of SMP-1 on " in line, line
    assert "killed " in line and "static (not measured) 0" in line
    (raw,) = records.folder("SMP-1", sample.root).glob("*.stryker-report")
    assert raw.name in line
    assert len(records.load("SMP-1", "mutation-rerun", 0, sample.root)) == 1
    assert p.run() == []  # once


def test_a_rerun_decision_is_refused_while_a_card_runs_and_not_retried(tmp_path, monkeypatch):
    sample, p = mutation_decision(tmp_path, monkeypatch, cards=[card("sample")])
    (line,) = p.run()
    assert line.startswith("rejected") and "card is running" in line
    p.board = running_board()  # the card is gone: still nothing, it was refused
    assert p.run() == [] and records.load("SMP-1", "mutation-rerun", 0, sample.root) == []


def test_a_rerun_that_errors_is_applied_and_says_so(tmp_path, monkeypatch):
    _, p = mutation_decision(tmp_path, monkeypatch, listed=())
    (line,) = p.run()
    assert (
        line.startswith("applied") and "the mutation run errored: stryker wrote no report" in line
    )


def test_the_new_actions_take_no_other_fields():
    base = {"id": "D-20261127-1", "key": "FXL-14", "reason": "r"}
    for extra in (
        {"action": "rerun_mutation", "head": "7" * 40},
        {"action": "load_tickets", "tickets": ["FXL-14"]},  # no commit
        {"action": "load_tickets", "tickets": "FXL-14", "commit": "7" * 40},
        {"action": "load_tickets", "tickets": [], "commit": "7" * 40},
    ):
        with pytest.raises(decisions.HarnessError):
            decisions.parse(json.dumps(base | extra), base["id"])


# --- the block that carries its own evidence ---

TEST = "test/filters.test.js"
V0 = "test('a', () => {});\ntest('old', () => {});\n"
V1 = "test('a', () => {});\ntest('replaced', () => {});\n"
# above the old text: lines after its end alone are not an edit of a base test, and do not block
ADDS = "test('added by the fix', () => {});\n" + V1
DELETES = "test('replaced', () => {});\n"


def blocked_world(tmp_path, fixed_text, first_failing=None, reason=None):
    w = World(tmp_path)
    w.load("FXL-9")
    tr = w.root / f"{REPO}.git"

    def commit(files, branch, start):
        git(w.repo, "checkout", "-q", "-B", branch, start)
        for name, text in files.items():
            (w.repo / name).parent.mkdir(exist_ok=True)
            (w.repo / name).write_text(text)
        git(w.repo, "add", "-A")
        git(w.repo, "commit", "-qm", "c")
        git(tr, "fetch", "-q", str(w.repo), f"+refs/heads/{branch}:refs/incoming/{branch}")
        return git(w.repo, "rev-parse", "HEAD")

    base = commit({TEST: V0, "src/a.js": "1\n"}, "base", "main")
    first = commit({TEST: V1, "src/a.js": "2\n"}, "work", base)
    head = commit({TEST: fixed_text, "src/b.js": "3\n"}, "work", first)
    gate = {"base": base, "lint": {"passed": True}, "pass_to_pass": {"passed": True},
            "new_ids": ["x"], "valid_tests": ["x"],
            "mutation": {"summary": "killed 6, survived 0, static (not measured) 0"}}  # fmt: skip
    records.save(
        "FXL-9",
        "gates",
        gate | {"head": first, "passed": False} | (first_failing or {"missing_acs": ["AC5"]}),
        w.root,
        w.entry("FXL-9")["loaded_at"] + 1,
    )
    records.save("FXL-9", "gates", gate | {"head": head, "passed": True, "missing_acs": []}, w.root,
                 w.entry("FXL-9")["loaded_at"] + 2)  # fmt: skip
    fixloop.write_ledger(
        [{"key": "FXL-9", "base": base, "head": first, "retry": 1, "trigger": "gates"}], w.root
    )
    why = reason or f"FXL-9: {fixloop.BASE_TESTS_BLOCK} ({TEST}); a person must decide"
    w.board.block(w.board.find("FXL-9 · gatekeeper")["id"], why)
    return w, base, first, head


def block_text(w):
    ctx = w.ctx()
    ctx.cfg = CFG | {"commands": {"test_globs": ["test/*"]}}  # as the fix-lens overlay has it
    pipeline.block_pass(ctx)
    (item,) = publish.read_outbox(w.root)
    return next(iter(item["files"].values()))


def section(text, n):
    return text.split(f"### {n}. ")[1].split("\n### ")[0]


def test_the_block_report_for_a_fix_pass_that_adds_tests(tmp_path):
    w, base, first, head = blocked_world(tmp_path, ADDS)
    text = block_text(w)
    assert f"base `{base}`, first head `{first}`, head now `{head}`" in text
    assert '`missing_acs`: ["AC5"]' in section(text, 1)
    fix, whole = section(text, 2), section(text, 3)
    assert "+test('added by the fix'" in fix and "-test(" not in fix
    assert "-test('old'" in whole and "+test('added by the fix'" in whole
    assert "src/a.js" not in whole  # the named test files only
    stat = section(text, 4)
    assert TEST in stat and "src/b.js" in stat and "2 files changed" in stat
    assert "passed **True**" in section(text, 5)
    assert "Mutation: killed 6, survived 0" in section(text, 5)


def test_the_block_report_for_a_fix_pass_that_deletes_a_test(tmp_path):
    w, *_ = blocked_world(
        tmp_path, DELETES, {"removed_ids": ["t > a"], "pass_to_pass": {"passed": False, "exit": 1}}
    )
    text = block_text(w)
    assert "-test('a', () => {});" in section(text, 2)
    assert "`removed_ids`" in section(text, 1) and "`pass_to_pass` failed (exit 1)" in text


def test_a_long_diff_is_cut_with_the_count(tmp_path):
    w, *_ = blocked_world(tmp_path, "".join(f"// line {i}\n" for i in range(600)) + V1)
    fix = section(block_text(w), 2)
    assert "**Cut:** 400 of " in fix and " left out." in fix and "line 599" not in fix


def test_the_diff_cannot_close_its_code_block(tmp_path):
    w, *_ = blocked_world(tmp_path, "````\n@someone\n" + V1)
    fix = section(block_text(w), 2)
    assert fix.split("\n", 1)[1].startswith("`````diff") and fix.rstrip().endswith("`````")


def test_another_block_gets_no_such_section_and_a_failure_does_not_stop_the_report(tmp_path):
    w, *_ = blocked_world(tmp_path / "one", ADDS, reason="needs a person")
    assert "To decide this block" not in block_text(w)
    w, *_ = blocked_world(tmp_path / "two", ADDS)
    fixloop.write_ledger([], w.root)
    text = block_text(w)
    assert "(not available: the fix ledger names no first head" in text
    assert "BLOCKED for a human" in text


def test_the_gatekeeper_and_the_report_use_the_same_words():
    src = (Path(__file__).parent.parent / "src" / "harness" / "gatekeeper.py").read_text()
    assert "fixloop.BASE_TESTS_BLOCK" in src
