"""D22: source-text tests stay out of Stryker's runs; mutation can be rerun for a landed ticket."""

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from harness import hostkit, mutation, records, repos, statefile
from harness.gates import changed_line_map, is_test_file, run_gates

TOP = Path(__file__).parent.parent
sys.path.insert(0, str(TOP / "tools"))
import rerun_mutation  # noqa: E402

PY = sys.executable
CHECK = "test/static-checks.test.js"

# A stand-in for Stryker that does the two things that broke FXL-9: it adds `new Function` to every
# file it instruments, and it runs only the tests that import a mutated file.
FAKE_STRYKER = r"""
import json, pathlib, re, shutil, sys, tempfile
here = pathlib.Path.cwd()
config = json.loads((here / "stryker.config.json").read_text())
mutated = {r.rsplit(":", 1)[0] for r in config["mutate"]}
box = pathlib.Path(tempfile.mkdtemp()) / "sandbox"
shutil.copytree(here, box, ignore=shutil.ignore_patterns("node_modules", ".git"))
for name in mutated:
    f = box / name
    f.write_text('var g = new Function("return this")();\n' + f.read_text())
selected = []
for t in sorted(box.glob("test/*.test.js")):
    imports = {str((t.parent / m).resolve().relative_to(box.resolve()))
               for m in re.findall(r"from '(\.[^']+)'", t.read_text())}
    if imports & mutated:
        selected.append(t)
print("Instrumented", len(mutated), "source file(s); tests selected:", [t.name for t in selected])
for t in selected:
    if "readdirSync('src')" in t.read_text():
        for src in sorted((box / "src").glob("*.js")):
            if re.search(r"\bnew\s+Function\b", src.read_text()):
                print("ERROR DryRunExecutor One or more tests failed in the initial test run:")
                print("  src/" + src.name + ": expected [ new Function ] to have a length of +0")
                sys.exit(1)
report = {"files": {}, "testFiles": {}}
for r in config["mutate"]:
    name, span = r.rsplit(":", 1)
    line = int(span.split("-")[0])
    mutants = report["files"].setdefault(
        name, {"source": (here / name).read_text(), "mutants": []})["mutants"]
    mutants.append({"id": str(len(mutants)), "mutatorName": "x", "status":
                    "Killed" if selected else "NoCoverage", "replacement": "y",
                    "location": {"start": {"line": line}}})
out = here / "reports/mutation/mutation.json"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(report))
print("Done")
"""

# A stand-in for Vitest: ids are `file > name`; `full` records which test files it was given.
FAKE_VITEST = r"""
import pathlib, re, sys
here = pathlib.Path.cwd()
what = sys.argv[1]
def ids(f):
    return [f"{f.relative_to(here)} > {n}" for n in re.findall(r"test\('([^']+)'", f.read_text())]
if what == "collect":
    for f in sorted(here.glob("test/*.test.js")):
        print("\n".join(ids(f)))
elif what == "one":
    f, name = here / sys.argv[2], sys.argv[3]
    ok = f.exists() and any(i.endswith("> " + name) for i in ids(f))
    sys.exit(0 if ok and "V2" in (here / "src/framing.js").read_text() else 1)
else:
    pathlib.Path(sys.argv[2]).open("a").write(
        ",".join(sorted(p.name for p in here.glob("test/*.test.js"))) + "\n")
"""

BASE_FILES = {
    "src/framing.js": "export const split = (t) => t.split('|');\n",
    "tools/audit.mjs": "export const rules = [/\\bfetch\\b/];\n",
    CHECK: (
        "import { rules } from '../tools/audit.mjs';\n"
        "const files = readdirSync('src');\n"
        "test('static', () => {});\n"
    ),
    "test/framing.test.js": (
        "import { split } from '../src/framing.js';\ntest('splits', () => {});\n"
    ),
}
# what FXL-9 did: the audit module changes (so the check is "related") and so does a source file
HEAD_FILES = {
    "src/framing.js": "// V2\nexport const split = (t) => t.split(/[|]/);\n",
    "tools/audit.mjs": "export const rules = [/\\bfetch\\b/, /\\bnew\\s+Function\\b/];\n",
    "test/framing.test.js": (
        "import { split } from '../src/framing.js';\ntest('splits', () => {});\n"
        "test('splits_v2', () => {});\n"
    ),
}


def git(repo, *a):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


def put(root, files):
    for name, text in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


class World:
    """A sample repository with its trusted copy, and a kit folder that both halves read."""

    def __init__(self, tmp_path, listed=(CHECK,)):
        self.tmp = tmp_path
        (tmp_path / "stryker.py").write_text(FAKE_STRYKER)
        (tmp_path / "vitest.py").write_text(FAKE_VITEST)
        self.ran = tmp_path / "full-runs.txt"
        self.kit = tmp_path / "kit"
        self.root = tmp_path / "state" / "trusted"
        self.repo = self.kit / "work" / "sample"
        self.repo.mkdir(parents=True)
        git(self.repo, "init", "-q", "-b", "main")
        put(self.repo, BASE_FILES)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        put(self.repo, HEAD_FILES)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "ticket")
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.tr = self.root / "sample.git"
        self.tr.parent.mkdir(parents=True)
        subprocess.run(["git", "clone", "-q", "--bare", str(self.repo), str(self.tr)], check=True)
        self.write_config(list(listed))

    def write_config(self, listed):
        py = PY
        vitest = self.tmp / "vitest.py"
        (self.kit / "eval").mkdir(parents=True, exist_ok=True)
        (self.kit / "harness.toml").write_text('[repos.sample]\noverlay = "eval/sample.toml"\n')
        (self.kit / "eval" / "sample.toml").write_text(
            "[commands]\n"
            f'collect = "{py} {vitest} collect"\n'
            "collect_regex = '^\\S+ > .+'\n"
            f'test_one = "{py} {vitest} one {{file}} {{name}}"\n'
            f'test_full = "{py} {vitest} full {self.ran}"\n'
            'test_affected = ""\nlint = ""\ntypecheck = ""\ntest_globs = ["test/*"]\n'
            'id_sep = " > "\nno_tests_exit_codes = []\n'
            '[mutation]\nenabled = true\nengine = "stryker"\n'
            f'js_cmd = "{py} {self.tmp / "stryker.py"}"\n'
            f"source_text_tests = {json.dumps(listed)}\n"
        )

    def cfg(self):
        base = tomllib.loads((self.kit / "harness.toml").read_text())
        return repos.effective(base, self.repo, self.kit)

    def tree(self):
        wt = self.tmp / f"tree-{len(list(self.tmp.glob('tree-*')))}"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(wt)], check=True)
        return wt

    def field(self, wt=None, changed=None):
        return mutation.gate_field(
            self.cfg(),
            wt or self.tree(),
            changed if changed is not None else changed_line_map(self.tr, self.base, self.head),
            {},
            ["test/*"],
            is_test_file,
        )


# --- the FXL-9 case, reduced ---


def test_without_the_list_the_reduced_fxl9_case_fails_as_it_did(tmp_path):
    field = World(tmp_path, listed=()).field()
    assert "stryker wrote no report (exit 1)" in field["error"]
    assert "errored twice" in field["error"] and field["failed"] is True  # retried, then failed
    assert "new Function" in field[mutation.OUTPUT]
    assert "initial test run" in field[mutation.OUTPUT]


def test_with_the_list_the_same_case_gets_a_report_that_names_what_it_left_out(tmp_path):
    w = World(tmp_path)
    wt = w.tree()
    field = w.field(wt)
    assert field.get("error") is None and field["ran"] and field["killed"] > 0
    assert field["source_text_tests_left_out"] == [CHECK]
    assert "static-checks" not in field[mutation.OUTPUT]
    assert (wt / CHECK).read_text() == BASE_FILES[CHECK]  # put back


def test_the_files_are_put_back_even_when_the_engine_blows_up(tmp_path):
    w = World(tmp_path)
    wt = w.tree()

    def boom(cmd, cwd, t):
        assert not (cwd / CHECK).exists()
        raise OSError("engine died")

    out = mutation.gate_field(
        w.cfg(), wt, {"src/framing.js": {1}}, {}, ["test/*"], is_test_file, boom
    )
    assert "engine died" in out["error"] and (wt / CHECK).is_file()


@pytest.mark.parametrize(
    "bad",
    [["test/gone.test.js"], ["test/*.js"], ["src/framing.js"], ["/etc/passwd"],
     ["test/../src/framing.js"], "test/static-checks.test.js", [""], [3]],
)  # fmt: skip
def test_an_entry_that_names_no_existing_test_file_is_an_error_not_a_skip(tmp_path, bad):
    w = World(tmp_path)
    w.write_config(bad)
    for changed in (None, {}):  # also when there would be nothing to mutate
        field = w.field(changed=changed)
        assert "source_text_tests" in field["error"] and field["ran"] is False


def test_a_symlink_is_not_a_test_file(tmp_path):
    w = World(tmp_path)
    wt = w.tree()
    (wt / CHECK).unlink()
    (wt / CHECK).symlink_to("framing.test.js")
    assert "names no existing test file" in w.field(wt)["error"]


def gate(w):
    implement = {"ac_tests": [{"ac": "AC1", "test_ids": ["test/framing.test.js > splits_v2"]}]}
    return run_gates(w.cfg(), w.repo, w.base, w.head, implement, ["AC1"], None)


def test_the_gates_still_run_the_listed_test(tmp_path):
    w = World(tmp_path)
    report = gate(w)
    assert report["pass_to_pass"]["passed"] and report["passed"], report
    runs = w.ran.read_text().split()
    assert runs and all("static-checks.test.js" in r for r in runs)  # the suite had it
    assert report["head_ids"] == 3  # the listed test is among the collected ids
    assert report["mutation"]["source_text_tests_left_out"] == [CHECK]  # only Stryker did not


def test_fix_lens_lists_its_source_text_tests():
    """static-checks, and filework: its worker test audits filework.js for `new Function`."""
    overlay = tomllib.loads((TOP / "eval/fix-lens/harness.fixlens.toml").read_text())
    assert overlay["mutation"]["source_text_tests"] == [CHECK, "test/filework.test.js"]


# --- the rerun tool ---


def local_docker(seen):
    """`docker exec ... python -m harness.mutation ...`, run here with the same arguments."""

    def run(argv, timeout):
        seen.append(argv)
        cwd = argv[argv.index("--workdir") + 1]
        rest = argv[argv.index("-B") :]
        p = subprocess.run(
            [PY, *rest], cwd=cwd, capture_output=True, text=True, timeout=timeout,
            env={"PYTHONPATH": str(TOP / "src"), "PATH": "/usr/bin:/bin",
                 "HOME": os.environ["HOME"]}, check=False,
        )  # fmt: skip
        return p.returncode, p.stdout + p.stderr

    return run


def board(*cards):
    return lambda args: json.dumps(list(cards))


def card(repo, status="running"):
    return {"title": "X-1 · implementer", "status": status, "assignee": "implementer",
            "workspace_path": f"/srv/lab/agent-harness/work/{repo}"}  # fmt: skip


def rerun(w, monkeypatch, *args, cards=(), seen=None):
    monkeypatch.setattr(hostkit, "code_root", lambda: w.kit)
    return rerun_mutation.main(
        ["SMP-1", "--trusted-root", str(w.root), "--kit", str(w.kit), *args],
        docker=local_docker([] if seen is None else seen),
        board=board(*cards),
    )


def explicit(w, base=None, head=None):
    return ["--repo", "sample", "--base", base or w.base, "--head", head or w.head]


def snapshot(w):
    return (
        git(w.tr, "for-each-ref"),
        git(w.repo, "status", "--porcelain"),
        git(w.repo, "for-each-ref"),
        git(w.repo, "worktree", "list"),
        sorted(str(p) for p in w.repo.rglob("*") if ".git" not in p.parts),
    )


def test_the_rerun_gives_the_gates_result_for_the_same_range(tmp_path, monkeypatch, capsys):
    w = World(tmp_path)
    from_gate = gate(w)["mutation"]
    before = snapshot(w)
    seen = []
    assert rerun(w, monkeypatch, *explicit(w), seen=seen) == 0, capsys.readouterr()
    (saved,) = records.load("SMP-1", "mutation-rerun", 0, w.root)
    again = saved["data"]["mutation"]
    keys = ("engine", "killed", "survived", "timeout", "no_tests", "unrun", "survivors",
            "survivors_by_ac", "static_not_measured",
            "source_text_tests_left_out", "incomplete")  # fmt: skip
    assert {k: again[k] for k in keys} == {k: from_gate[k] for k in keys}
    assert saved["data"]["base"] == w.base and saved["data"]["head"] == w.head
    assert snapshot(w) == before  # no repository changed
    assert list((w.kit / "work" / "mutation-rerun").iterdir()) == []  # the scratch is gone
    logs = list(records.folder("SMP-1", w.root).glob("*-mutation-rerun-*.log"))
    assert len(logs) == 1 and "Done" in logs[0].read_text()
    home = w.root.parent
    assert sorted(p.name for p in home.iterdir()) == ["records", "trusted"]  # records only
    assert "--user" in seen[0] and "hermes" in seen[0] and "harness.mutation" in seen[0]


def test_the_rerun_takes_the_range_from_the_approval_record(tmp_path, monkeypatch):
    w = World(tmp_path)
    (w.root.parent / "pipeline.json").write_text(
        json.dumps([{"key": "SMP-1", "repo": "sample", "loaded_at": 0, "dropped": False}])
    )
    assert rerun(w, monkeypatch) == 2  # no approval: it has not landed
    records.save("SMP-1", "approval", {"base": w.base, "head": w.head}, w.root)
    assert rerun(w, monkeypatch) == 0


def test_the_rerun_refuses_while_a_card_of_that_repository_runs(tmp_path, monkeypatch, capsys):
    w = World(tmp_path)
    seen = []
    assert rerun(w, monkeypatch, *explicit(w), cards=[card("sample")], seen=seen) == 2
    assert "card is running" in capsys.readouterr().err
    assert seen == [] and records.load("SMP-1", "mutation-rerun", 0, w.root) == []
    assert not (w.kit / "work" / "mutation-rerun").exists()
    for other in (card("other-repo"), card("sample", "ready")):
        assert rerun(w, monkeypatch, *explicit(w), cards=[other]) == 0


def test_the_rerun_refuses_anything_that_is_not_a_landed_range(tmp_path, monkeypatch, capsys):
    w = World(tmp_path)
    git(w.repo, "checkout", "-q", "-b", "side", w.base)
    put(w.repo, {"src/side.js": "1\n"})
    git(w.repo, "add", "-A")
    git(w.repo, "commit", "-qm", "side")
    side = git(w.repo, "rev-parse", "HEAD")
    git(w.tr, "fetch", "-q", str(w.repo), "side:refs/heads/side")
    for args in (
        explicit(w, head=side),  # never landed on main
        explicit(w, base=side),  # not an ancestor of the head
        explicit(w, base="abc"),
        ["--base", w.base],  # half a range
    ):
        assert rerun(w, monkeypatch, *args) == 2, args
    assert records.load("SMP-1", "mutation-rerun", 0, w.root) == []


def test_a_rerun_that_errors_says_so_and_exits_1(tmp_path, monkeypatch):
    w = World(tmp_path, listed=())
    assert rerun(w, monkeypatch, *explicit(w)) == 1
    (saved,) = records.load("SMP-1", "mutation-rerun", 0, w.root)
    assert "no report" in saved["data"]["mutation"]["error"]


def test_the_rerun_keeps_strykers_whole_report_beside_its_record(tmp_path, monkeypatch, capsys):
    w = World(tmp_path)
    assert rerun(w, monkeypatch, *explicit(w)) == 0
    out = json.loads(capsys.readouterr().out)
    folder = records.folder("SMP-1", w.root)
    (kept,) = folder.glob("*.stryker-report")
    assert out["raw_report"] == str(kept) and kept.stem == Path(out["record"]).stem
    raw = json.loads(kept.read_text())
    assert [m["status"] for m in raw["files"]["src/framing.js"]["mutants"]]  # the engine's own
    assert kept.read_text() == json.dumps(raw)  # byte for byte what the engine wrote
    (only,) = records.load("SMP-1", "mutation-rerun", 0, w.root)  # not read as a second record
    assert only["data"]["head"] == w.head
    assert statefile.mutation_error({"key": "SMP-1", "loaded_at": 0}, w.root) is None


def test_a_run_without_a_report_keeps_none(tmp_path, monkeypatch, capsys):
    w = World(tmp_path, listed=())  # the engine fails its first run and writes nothing
    assert rerun(w, monkeypatch, *explicit(w)) == 1
    assert json.loads(capsys.readouterr().out)["raw_report"] is None
    assert not list(records.folder("SMP-1", w.root).glob("*.stryker-report"))


@pytest.mark.parametrize("link", ["the report", "a folder above it"])
def test_a_raw_report_that_is_a_link_out_of_the_tree_is_not_copied(tmp_path, link):
    tree, outside = tmp_path / "tree", tmp_path / "outside"
    (outside / "mutation").mkdir(parents=True)
    (outside / "mutation" / "mutation.json").write_text("host-only")
    if link == "the report":
        (tree / "reports" / "mutation").mkdir(parents=True)
        (tree / rerun_mutation.RAW_REPORT).symlink_to(outside / "mutation" / "mutation.json")
    else:
        tree.mkdir()
        (tree / "reports").symlink_to(outside)
    assert (tree / rerun_mutation.RAW_REPORT).read_text() == "host-only"
    record = tmp_path / "000-mutation-rerun-abc.json"
    assert rerun_mutation.keep_raw_report(tree, record) is None
    assert not list(tmp_path.glob("*.stryker-report"))


# --- STATE.md ---


def test_a_mutation_run_that_errored_is_named_under_its_ticket(tmp_path):
    root = tmp_path / "state" / "trusted"
    entry = {"key": "SMP-1", "loaded_at": 0}
    assert statefile.mutation_error(entry, root) is None
    records.save("SMP-1", "gates", {"mutation": {"error": "stryker wrote\n no `report`"}}, root, 10)
    assert statefile.mutation_error(entry, root) == "stryker wrote no `report`"
    state = {
        "kit": "k", "blocks": [], "holds": [], "last_hidden_suite": None, "profiles": {},
        "instructions_without_report": [],
        "tickets": [{"key": "SMP-1", "finished": True, "cards": {},
                     "mutation_error": statefile.mutation_error(entry, root)}],
    }  # fmt: skip
    text = statefile.markdown(state, [], "now")
    line = next(x for x in text.splitlines() if "mutation run errored" in x)
    assert "no 'report'" in line and text.index("**SMP-1**") < text.index(line)
    records.save("SMP-1", "mutation-rerun", {"mutation": {"killed": 1}}, root, 20)
    assert statefile.mutation_error(entry, root) is None  # the later, clean rerun counts
