"""D18: generated JavaScript modules leave the review only when the runner proves they are data."""

import subprocess
import tomllib
from pathlib import Path

import pytest

from harness import HarnessError, repos
from harness.reviewer import DiffTooLarge, data_only, review_diff

KIT = Path(__file__).parent.parent
LISTED = "src/dictionary/fix44.js"
GOOD = 'export default {\n  "fields": {"1": {"name": "Account"}},\n  "commit": "abc"\n};\n'


def git(repo, *a):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


class Repo:
    def __init__(self, path):
        self.path = path
        subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
        git(path, "commit", "-q", "--allow-empty", "-m", "i")
        self.base = git(path, "rev-parse", "HEAD")

    def commit(self, name, content):
        f = self.path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(content if isinstance(content, bytes) else content.encode())
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", name)
        return git(self.path, "rev-parse", "HEAD")

    def plan(self, head, base=None, **review):
        cfg = {"review": {"data_modules": [LISTED], **review}}
        return review_diff(self.path, base or self.base, head, cfg)


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path / "r")


@pytest.mark.parametrize(
    "text",
    [
        GOOD,
        'export default {"a":1}',
        "\n  export default [1, 2];  \n",
        'export default {"a": "// x; f()"};',
    ],
)  # fmt: skip
def test_a_valid_data_module_is_left_out_and_listed(repo, text):
    plan = repo.plan(repo.commit(LISTED, text))
    (e,) = plan["excluded"]
    assert e["path"] == LISTED and e["data_only"] is True and e["chars"] > len(text.strip())
    assert plan["files"] == [] and plan["chunks"] == [] and plan["diff_chars"] == 0


@pytest.mark.parametrize(
    "text",
    [
        'export default {"a": 1};\nfetch("https://x.example");\n',
        'export default {"a": 1}; alert(1)',
        'export default {"a": 1};;\n',
        "export default makeData();\n",
        "export default function () { return {}; }\n",
        'export default {"a": f()};\n',
        '// generated\nexport default {"a": 1};\n',
        'export default {"a": 1};\n// end\n',
        'export default /* x */ {"a": 1};\n',
        'import "./x.js";\nexport default {"a": 1};\n',
        'export default {"a": 1}, run();\n',
        'export default "just a string";\n',
        "export default 5;\n",
        'export default {"a": NaN};\n',
        'export default {"a": Infinity};\n',
        "export default {a: 1};\n",
        'export  default {"a": 1};\n',
        'module.exports = {"a": 1};\n',
        '﻿export default {"a": 1};\n',
        # a short id: the text itself as the id is too long for an environment variable
        pytest.param("export default " + "[" * 100_000 + "]" * 100_000, id="deep-nesting"),
    ],
)  # fmt: skip
def test_anything_but_pure_data_is_reviewed(repo, text, capsys):
    plan = repo.plan(repo.commit(LISTED, text), max_diff_chars=1_000_000)
    assert plan["files"] == [LISTED] and plan["excluded"] == [] and plan["chunks"]
    assert f"data_modules: {LISTED} is reviewed like any other file" in capsys.readouterr().err


def test_bytes_that_are_not_utf8_are_reviewed_or_block(repo):
    head = repo.commit(LISTED, b'export default {"a": "\xff"};\n')
    assert data_only(repo.path, head, LISTED) == "not valid UTF-8"


def test_a_symlink_at_a_listed_path_is_reviewed(repo):
    (repo.path / "src/dictionary").mkdir(parents=True)
    (repo.path / LISTED).symlink_to("export default {}")
    git(repo.path, "add", "-A")
    git(repo.path, "commit", "-q", "-m", "link")
    head = git(repo.path, "rev-parse", "HEAD")
    assert repo.plan(head)["files"] == [LISTED]
    assert "regular" in data_only(repo.path, head, LISTED)


def test_a_listed_file_that_is_too_large_and_not_data_still_blocks(repo):
    head = repo.commit(LISTED, 'export default {"a": "' + "x" * 500 + '"}; run()\n')
    with pytest.raises(DiffTooLarge):
        repo.plan(head, max_diff_chars=100)


def test_a_large_data_module_no_longer_blocks(repo):
    head = repo.commit(LISTED, 'export default {"a": "' + "x" * 200_000 + '"};\n')
    assert repo.plan(head)["excluded"][0]["data_only"] is True


def test_a_listed_path_that_the_diff_deletes_is_a_normal_change(repo, capsys):
    first = repo.commit(LISTED, GOOD)
    (repo.path / LISTED).unlink()
    git(repo.path, "add", "-A")
    git(repo.path, "commit", "-q", "-m", "gone")
    plan = repo.plan(git(repo.path, "rev-parse", "HEAD"), base=first)
    assert plan["files"] == [LISTED] and plan["excluded"] == []
    assert "not present at the head" in capsys.readouterr().err


def test_the_content_comes_from_the_commit_not_the_worktree(repo):
    bad = repo.commit(LISTED, 'export default {"a": 1}; run()\n')
    (repo.path / LISTED).write_text(GOOD)  # the worktree looks clean
    assert repo.plan(bad)["files"] == [LISTED]
    good = repo.commit(LISTED, GOOD)
    (repo.path / LISTED).write_text("run()")  # and the other way round
    assert repo.plan(good, base=bad)["excluded"][0]["data_only"] is True


def test_a_path_that_is_not_listed_is_unaffected(repo):
    head = repo.commit("src/dictionary/other.js", GOOD)
    plan = repo.plan(head)
    assert plan["files"] == ["src/dictionary/other.js"] and plan["excluded"] == []


@pytest.mark.parametrize(
    "bad",
    [["src/dictionary/*.js"], ["src/**"], ["src/fix4?.js"], ["src/fix4[24].js"], ["/etc/x.js"],
     ["src/../x.js"], "src/dictionary/fix44.js", [""], [3]],
)  # fmt: skip
def test_globs_and_bad_values_are_refused_at_config_load(tmp_path, bad):
    with pytest.raises(HarnessError, match="data_modules"):
        repos.effective({"review": {"data_modules": bad}}, tmp_path / "x", tmp_path)


def test_fix_lens_lists_the_two_modules_and_keeps_its_excludes():
    review = tomllib.loads((KIT / "eval/fix-lens/harness.fixlens.toml").read_text())["review"]
    assert review["data_modules"] == ["src/dictionary/fix42.js", "src/dictionary/fix44.js"]
    assert review["diff_exclude"] == [
        "src/dictionary/*.json",
        "src/dictionary/LICENSE",
        "vendor/**",
    ]
    assert repos.data_modules({"review": review}) == review["data_modules"]
