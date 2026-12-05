# ruff: noqa: F811
"""D19: retire hidden tests, refresh the host copies from a named commit, and verify them."""

import json
import subprocess
from pathlib import Path

import pytest
from test_d15 import HEAD, World, git
from test_fixloop import ledger_root  # noqa: F401 (fixtures)
from test_reviewer import world  # noqa: F401
from test_spec_pass import DESIGN as SPEC_TEXT
from test_spec_pass import runner as spec_runner
from test_spec_pass import setup, spec_claude

from harness import acceptance, copies, decisions, mutation

DESIGN = "docs/fix-lens/technical-design.md"
HIDDEN = "docs/fix-lens/acceptance"
ONE, TWO = "test/acc-a.test.js > one", "test/acc-a.test.js > two"
TABLE = {
    "design": DESIGN,
    "design_to": "specs/fix-lens/technical-design.md",
    "hidden": HIDDEN,
    "hidden_to": "acceptance/fix-lens",
    "hidden_glob": "*.test.js",
    "history": "acceptance-history/fix-lens.json",
    "reading_copies": ["/srv/x/technical-design.md", "/opt/y/technical-design.md"],
}
CFG = {"copies": {"fix-lens": TABLE}}


class CopyWorld(World):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.home = self.root.parent
        self.written = []

    def put(self, files: dict, remove=()):
        for name, text in files.items():
            p = self.origin / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        for name in remove:
            (self.origin / name).unlink()
        git(self.origin, "add", "-A")
        git(self.origin, "commit", "-q", "-m", "content")
        return git(self.origin, "rev-parse", "HEAD")

    def applier(self, writer=None):
        return decisions.Applier(
            self.board, self.tmp / "kit", self.s, self.cleared.append, root=self.root, cfg=CFG,
            reading_writer=writer or (lambda path, data: self.written.append((path, data))),
        )  # fmt: skip

    def run(self, writer=None):
        out = decisions.run_pass(self.applier(writer), self.posted.append, self.logged.append)
        return [line for _, line in out]

    def refresh(self, commit, did="D-20261127-1"):
        self.decide(did, "refresh_copies", key="FXL-9", commit=commit)
        return self.run()

    def design_copy(self):
        return (self.home / TABLE["design_to"]).read_text()

    def hidden_names(self):
        return sorted(p.name for p in (self.home / TABLE["hidden_to"]).iterdir())


@pytest.fixture
def w(tmp_path):
    return CopyWorld(tmp_path)


def content(design="# design v1\n"):
    return {
        DESIGN: design,
        f"{HIDDEN}/acc-a.test.js": 'test("one", () => {});\n',
        f"{HIDDEN}/acc-b.test.js": 'test("b", () => {});\n',
        f"{HIDDEN}/README.md": "not a test\n",
    }


# --- retire_hidden ---


def history(w, passed):
    acceptance.write_history(w.home / TABLE["history"], {"passed": passed, "runs": []})


def read_history(w):
    return acceptance.read_history(w.home / TABLE["history"])


def test_retire_removes_the_ids_and_logs_them(w):
    history(w, [ONE, TWO, "test/acc-b.test.js > b"])
    w.decide("D-20261127-1", "retire_hidden", key="FXL-9", tests=[ONE], reason="page changes")
    (line,) = w.run()
    assert line.startswith("applied D-20261127-1: retired 1 hidden test(s)")
    data = read_history(w)
    assert data["passed"] == [TWO, "test/acc-b.test.js > b"]
    (e,) = data["retired"]
    assert e["id"] == "D-20261127-1" and e["tests"] == [ONE] and e["reason"] == "page changes"
    assert e["at"] and w.run() == []


@pytest.mark.parametrize(
    "tests",
    [[ONE, "test/acc-a.test.js > unknown"], ["test/acc-a.test.js > *"], ["acc-a"], [ONE, ONE]],
)
def test_one_bad_id_rejects_the_whole_retirement(w, tests):
    history(w, [ONE, TWO])
    w.decide("D-20261127-1", "retire_hidden", key="FXL-9", tests=tests)
    assert w.run()[0].startswith("rejected")
    assert read_history(w) == {"passed": [ONE, TWO], "runs": []}


@pytest.mark.parametrize("tests", [[], "one", [1], [""]])
def test_retire_needs_a_list_of_ids(w, tests):
    history(w, [ONE])
    w.decide("D-20261127-1", "retire_hidden", key="FXL-9", tests=tests)
    assert w.run()[0].startswith("rejected") and read_history(w)["passed"] == [ONE]


def scored(monkeypatch, rows):
    monkeypatch.setattr(
        acceptance.score,
        "score_settings",
        lambda cfg: {"hidden_glob": "*.test.js", "sep": " > ", "count_regex": r"^test\("},
    )
    monkeypatch.setattr(
        acceptance.isolated, "score", lambda *a, **k: ("a" * 40, rows, {"acc-a.test.js"})
    )


def test_a_retirement_never_hides_another_vanished_test(tmp_path, monkeypatch):
    hidden, hist = tmp_path / "hidden", tmp_path / "h.json"
    hidden.mkdir()
    (hidden / "acc-a.test.js").write_text('test("three", () => {});\n')
    acceptance.write_history(hist, {"passed": [ONE, TWO], "runs": []})
    acceptance.retire(hist, [ONE], "D-20261127-1", "r")
    scored(monkeypatch, [("test/acc-a.test.js > three", "pass")])  # `one` and `two` vanished
    s = acceptance.run({}, tmp_path, hidden, hist, "FXL-9", tmp_path)
    assert s["regressions"] == [TWO] and s["retired"] == [ONE]
    text = acceptance.markdown(s)
    assert "Retired on purpose (not counted)" in text and "REGRESSIONS" in text
    assert read_history_file(hist)["retired"][0]["tests"] == [ONE]  # a run keeps the log


def read_history_file(path):
    return json.loads(path.read_text())


def test_a_retired_id_that_passes_again_is_simply_a_pass(tmp_path, monkeypatch):
    hidden, hist = tmp_path / "hidden", tmp_path / "h.json"
    hidden.mkdir()
    (hidden / "acc-a.test.js").write_text('test("one", () => {});\n')
    acceptance.write_history(hist, {"passed": [ONE], "runs": []})
    acceptance.retire(hist, [ONE], "D-20261127-1", "r")
    scored(monkeypatch, [(ONE, "pass")])
    s = acceptance.run({}, tmp_path, hidden, hist, "FXL-9", tmp_path)
    assert s["regressions"] == [] and s["retired"] == []
    assert ONE in read_history_file(hist)["passed"]


# --- refresh_copies ---


def test_refresh_writes_the_commits_content_not_a_worktrees(w):
    commit = w.put(content())
    (w.origin / DESIGN).write_text("# edited in the worktree, never committed\n")
    (w.origin / f"{HIDDEN}/acc-evil.test.js").write_text("x")
    (line,) = w.refresh(commit)
    assert line.startswith("applied") and "2 hidden test files" in line
    assert w.design_copy() == "# design v1\n"
    assert w.hidden_names() == ["acc-a.test.js", "acc-b.test.js"]  # README and strays are not
    assert [p for p, _ in w.written] == TABLE["reading_copies"]
    assert {d for _, d in w.written} == {b"# design v1\n"}
    rec = copies.read_state(w.root)["fix-lens"]
    assert rec["commit"] == commit and rec["decision"] == "D-20261127-1"
    assert rec["files"][TABLE["design_to"]] == copies.sha256(b"# design v1\n")
    assert copies.verify(CFG, "fix-lens", w.root)["hidden_files"] == 2


def test_an_older_ancestor_can_be_named_and_a_refresh_replaces_everything(w):
    first = w.put(content())
    w.put(content("# design v2\n"))
    git(w.origin, "rm", "-q", f"{HIDDEN}/acc-b.test.js")
    git(w.origin, "commit", "-q", "-m", "drop b")
    third = git(w.origin, "rev-parse", "HEAD")
    w.refresh(third)
    assert w.hidden_names() == ["acc-a.test.js"] and w.design_copy() == "# design v2\n"
    assert w.refresh(first, "D-20261127-2")[0].startswith("applied")
    assert w.hidden_names() == ["acc-a.test.js", "acc-b.test.js"]
    assert w.design_copy() == "# design v1\n"


def test_a_commit_that_is_not_an_ancestor_is_rejected(w):
    w.put(content())
    git(w.origin, "checkout", "-q", "-b", "side")
    side = w.put(content("# side design\n"))
    git(w.origin, "checkout", "-q", "review")
    bare = decisions.fetch(w.s, w.root)
    subprocess.run(
        ["git", "-C", str(bare), "fetch", "-q", str(w.origin), "side:refs/heads/side"], check=True
    )  # the object is in the mirror, but not behind the branch head
    assert "not an ancestor" in w.refresh(side)[0]
    assert "not in the fetched branch" in w.refresh(HEAD, "D-20261127-2")[0]
    assert w.written == [] and copies.read_state(w.root) == {}


@pytest.mark.parametrize("gone", [DESIGN, f"{HIDDEN}/"])
def test_a_file_missing_at_the_commit_rejects_and_changes_nothing(w, gone):
    good = w.put(content())
    w.refresh(good)
    before = copies.read_state(w.root)
    files = content("# new\n")
    drop = [p for p in files if p.startswith(gone) and (p == gone or p.endswith(".test.js"))]
    for p in drop:
        git(w.origin, "rm", "-q", p)
    git(w.origin, "commit", "-q", "-m", "gone")
    bad = git(w.origin, "rev-parse", "HEAD")
    w.written.clear()
    assert w.refresh(bad, "D-20261127-2")[0].startswith("rejected")
    assert w.written == [] and copies.read_state(w.root) == before
    assert w.design_copy() == "# design v1\n" and len(w.hidden_names()) == 2


def test_a_symlink_in_the_repository_is_not_a_file(w):
    w.put(content())
    (w.origin / f"{HIDDEN}/acc-link.test.js").symlink_to("/etc/passwd")
    git(w.origin, "add", "-A")
    git(w.origin, "commit", "-q", "-m", "link")
    assert "not a regular file" in w.refresh(git(w.origin, "rev-parse", "HEAD"))[0]


def test_a_failed_reading_copy_leaves_the_host_copies_alone(w):
    commit = w.put(content())
    w.decide("D-20261127-1", "refresh_copies", key="FXL-9", commit=commit)

    def fail(path, data):
        raise copies.CopyError("could not write the reading copy")

    assert w.run(writer=fail)[0].startswith("rejected")
    assert copies.read_state(w.root) == {} and not (w.home / TABLE["hidden_to"]).exists()


def running(w, path):
    w.board.cards["t_eeee5555"] = {
        "id": "t_eeee5555", "title": "FXL-9 · implementer", "status": "running",
        "workspace_path": path,
    }  # fmt: skip


def test_refresh_waits_while_a_card_of_the_repository_runs_and_keeps_the_order(w):
    commit = w.put(content())
    running(w, "/srv/lab/agent-harness/work/fix-lens")
    w.decide("D-20261127-1", "refresh_copies", key="FXL-9", commit=commit)
    history(w, [ONE])
    w.decide("D-20261127-2", "retire_hidden", key="FXL-9", tests=[ONE])
    assert w.run() == [] and w.posted == [] and w.written == []
    assert decisions.read_state(w.root) == {}  # not recorded: it will be tried again
    assert read_history(w)["passed"] == [ONE]  # the later id waits too
    assert any("deferred D-20261127-1" in x for x in w.logged)
    w.board.cards["t_eeee5555"]["status"] = "done"
    assert [x.split()[1] for x in w.run()] == ["D-20261127-1:", "D-20261127-2:"]
    assert w.design_copy() == "# design v1\n" and read_history(w)["passed"] == []


def test_a_running_card_of_another_repository_does_not_defer(w):
    commit = w.put(content())
    running(w, "/srv/lab/agent-harness/work/fixture-repo")
    assert w.refresh(commit)[0].startswith("applied")


# --- verification ---


@pytest.mark.parametrize(
    "tamper, why",
    [
        (lambda h: (h / TABLE["design_to"]).write_text("# old design\n"), "technical-design"),
        (lambda h: (h / TABLE["hidden_to"] / "acc-a.test.js").write_text("x"), "acc-a"),
        (lambda h: (h / TABLE["hidden_to"] / "acc-b.test.js").unlink(), "acc-b"),
        (lambda h: (h / TABLE["hidden_to"] / "acc-new.test.js").write_text("x"), "acc-new"),
        (lambda h: copies.state_path(h / "trusted").unlink(), "no record"),
        (lambda h: copies.state_path(h / "trusted").write_text("[oops"), "corrupt"),
    ],
)
def test_a_tampered_or_unrecorded_copy_is_refused(w, tamper, why):
    w.refresh(w.put(content()))
    tamper(w.home)
    with pytest.raises(copies.CopyError, match=why):
        copies.verify(CFG, "fix-lens", w.root)


def test_a_symlinked_copy_is_refused(w, tmp_path):
    w.refresh(w.put(content()))
    path = w.home / TABLE["design_to"]
    other = tmp_path / "same-bytes"
    other.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(other)
    with pytest.raises(copies.CopyError, match="regular file"):
        copies.verify(CFG, "fix-lens", w.root)


def test_a_repository_without_a_table_has_nothing_to_verify(tmp_path):
    assert copies.verify({}, "fixture-repo", tmp_path / "trusted") is None


def test_acceptance_checks_the_recorded_folder_and_reports_it(w, tmp_path):
    commit = w.put(content())
    w.refresh(commit)
    folder = w.home / TABLE["hidden_to"]
    used = acceptance.verify_hidden(CFG, "fix-lens", folder, w.root)
    assert used["commit"] == commit and used["hidden_files"] == 2
    assert acceptance.verify_hidden(CFG, "fix-lens", tmp_path, w.root) is None  # a scratch run
    line = acceptance.markdown(
        {"trusted_main": "a" * 40, "passed": 0, "total": 0, "files": [], "newly_passing": [],
         "regressions": [], "retired": [], "copies": used}
    )  # fmt: skip
    assert commit[:12] in line and "2 hidden test files" in line
    (folder / "acc-a.test.js").write_text("changed")
    with pytest.raises(copies.CopyError):
        acceptance.verify_hidden(CFG, "fix-lens", folder, w.root)


def test_the_reviewed_config_matches_what_the_review_reads():
    import tomllib

    top = Path(__file__).parent.parent
    host = tomllib.loads((top / "harness.host.toml").read_text())
    t = copies.table(host, "fix-lens")
    overlay = tomllib.loads((top / "eval/fix-lens/harness.fixlens.toml").read_text())
    (doc,) = overlay["review"]["spec_docs"]
    assert Path(doc).expanduser() == Path.home() / ".local/state/agent-harness" / t.design_to
    assert t.hidden_glob == overlay["score"]["hidden_glob"] and len(t.reading_copies) == 4
    assert any("profiles/implementer/home" in p for p in t.reading_copies)


# --- mutation ---


def stryker(tmp_path, changed, data_modules, output="all of the output\n" * 100, report=None):
    seen = {}

    def run(cmd, cwd, timeout):
        seen["config"] = json.loads((cwd / "stryker.config.json").read_text())
        if report is not None:
            p = cwd / "reports/mutation/mutation.json"
            p.parent.mkdir(parents=True)
            p.write_text(json.dumps(report))
        return 1, output

    cfg = {
        "mutation": {"enabled": True, "engine": "stryker", "js_cmd": "stryker"},
        "review": {"data_modules": data_modules},
    }
    field = mutation.gate_field(
        cfg, tmp_path, changed, {}, ["test/*"], lambda p, g: p.startswith("test/"), run
    )
    return field, seen


def test_data_modules_are_not_mutated_and_type_checks_stay_enabled(tmp_path):
    _, seen = stryker(tmp_path, {"src/a.js": {1}, "src/d.js": {1, 2}}, ["src/d.js"])
    assert seen["config"]["mutate"] == ["src/a.js:1-1"]
    assert seen["config"]["disableTypeChecks"] is False
    field, _ = stryker(tmp_path, {"src/d.js": {1}}, ["src/d.js"])
    assert field == {"ran": False, "skipped": "no changed source lines to mutate"}


@pytest.mark.parametrize("report", [None, {"files": {}}])
def test_the_whole_engine_output_is_kept_in_the_run_folder(tmp_path, report):
    wt, run_dir = tmp_path / "wt", tmp_path / "run"
    wt.mkdir()
    run_dir.mkdir()
    text = "FIRST LINE: the cause\n" + "stack\n" * 500
    field, _ = stryker(wt, {"src/a.js": {1}}, [], output=text, report=report)
    kept = mutation.keep_output(field, run_dir)
    assert kept["log"] == "mutation-output.log" and mutation.OUTPUT not in kept
    retried = f"{text}\n--- retry with 3 worker(s) ---\n{text}"  # no report: retried once
    assert (run_dir / "mutation-output.log").read_text() == (text if report else retried)


def test_keeping_the_output_replaces_a_planted_link(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    (tmp_path / "mutation-output.log").symlink_to(victim)
    mutation.keep_output({mutation.OUTPUT: "new"}, tmp_path)
    assert victim.read_text() == "untouched"
    assert (tmp_path / "mutation-output.log").read_text() == "new"
    assert mutation.OUTPUT not in mutation.keep_output({mutation.OUTPUT: "x"}, None)


# --- the review records and checks what it read ---


def recorded_world(world, tmp_path, tamper=False, record=True, extra_doc=False):
    """The reviewer's own test world, with a recorded host copy of the design."""
    kit, repo, _, cfg = world
    host = setup(world, tmp_path)
    root = kit.parent / "trusted"
    home = root.parent
    design = home / "specs" / "design.md"
    design.parent.mkdir(parents=True, exist_ok=True)
    design.write_text(SPEC_TEXT)
    hidden = home / "acceptance" / "r"
    hidden.mkdir(parents=True)
    (hidden / "acc-a.test.js").write_text("hidden")
    cfg["review"]["spec_docs"] = [str(design)]
    if extra_doc:
        cfg["review"]["spec_docs"].append(str(host / "design.md"))
    cfg["copies"] = {
        repo.name: TABLE | {"design_to": "specs/design.md", "hidden_to": "acceptance/r"}
    }
    if record:
        files = {
            "specs/design.md": copies.sha256(SPEC_TEXT.encode()),
            "acceptance/r/acc-a.test.js": copies.sha256(b"hidden"),
        }
        copies.state_path(root).write_text(
            json.dumps({repo.name: {"commit": "c" * 40, "files": files}})
        )
    if tamper:
        design.write_text(SPEC_TEXT + "edited\n")


def test_review_json_records_the_commit_and_the_design_sha(world, tmp_path):
    recorded_world(world, tmp_path)
    r, _, run = spec_runner(world, [], spec_claude([]))
    r.run_once()
    assert json.loads((run / "review.json").read_text())["copies"] == {
        "commit": "c" * 40,
        "design_sha256": copies.sha256(SPEC_TEXT.encode()),
        "hidden_files": 1,
    }


@pytest.mark.parametrize(
    "kw, why",
    [
        (dict(tamper=True), "does not match the recorded sha256"),
        (dict(record=False), "no record of the host copies"),
        (dict(extra_doc=True), "is not the recorded copy"),
    ],
)
def test_a_review_with_an_unverified_copy_blocks_for_a_person_and_spends_nothing(
    world, tmp_path, kw, why
):
    recorded_world(world, tmp_path, **kw)
    calls = []
    r, k, run = spec_runner(world, [], spec_claude([], calls))
    assert r.run_once() == "blocked t_9"
    assert k.calls[-1][:4] == ["block", "t_9", "--kind", "needs_input"] and why in k.calls[-1][-1]
    assert calls == [] and not (run / "review.json").exists()
