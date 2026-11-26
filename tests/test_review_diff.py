"""D9: the finder sees every file of the diff, in chunks; generated files are left out."""

import json
from pathlib import Path

import pytest
from test_reviewer import FINDING, FakeKanban, fake_claude, git, world  # noqa: F401

from harness.reviewer import DiffTooLarge, Runner, pack_diff

FILE = "diff --git a/{p} b/{p}\nnew file mode 100644\n--- /dev/null\n+++ b/{p}\n"


def hunk(n: int, size: int) -> str:
    return f"@@ -{n},1 +{n},1 @@\n+" + "x" * size + "\n"


def file_diff(path: str, hunks: list[int]) -> tuple[str, str]:
    return path, FILE.format(p=path) + "".join(hunk(i + 1, s) for i, s in enumerate(hunks))


# ---- packing ----


def test_a_first_file_over_the_limit_is_split_by_hunks_and_later_files_still_appear():
    files = [
        file_diff("a_big.json", [800] * 10),
        file_diff("b.py", [100]),
        file_diff("c_test.py", [100]),
    ]
    chunks = pack_diff(files, 3000)
    assert len(chunks) >= 3 and all(len(c) <= 3000 for c in chunks)
    text = "".join(chunks)
    assert "b.py" in text and "c_test.py" in text  # the later files are not cut off
    assert text.count("diff --git a/a_big.json") >= 3  # every piece keeps its file header
    assert text.count("x" * 800) == 10  # and every hunk of the big file is in exactly one chunk


@pytest.mark.parametrize("limit", [900, 1500, 2500, 6000, 100000])
def test_every_character_of_every_file_lands_in_exactly_one_chunk(limit):
    files = [file_diff(f"f{i}.py", [300, 200]) for i in range(8)]
    chunks = pack_diff(files, limit)
    assert "".join(chunks).count("+" + "x" * 300 + "\n") == 8
    assert "".join(chunks).count("+" + "x" * 200 + "\n") == 8
    for i in range(8):
        assert any(f"b/f{i}.py" in c for c in chunks)


def test_a_single_hunk_over_the_limit_cannot_be_reviewed_and_blocks():
    with pytest.raises(DiffTooLarge, match="diff too large to review: one hunk of big.txt is "):
        pack_diff([file_diff("big.txt", [5000])], 3000)


# ---- the review of a real branch ----


def add_files(world_, files: dict[str, str], msg="more files"):
    repo = world_[1]
    git(repo, "checkout", "-q", "harness/PRC-1")
    for rel, body in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(body)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", msg)
    git(repo, "checkout", "-q", "--detach")


class Finder:
    def __init__(self, per_call=None):
        self.prompts, self.per_call = [], per_call or (lambda n: [])

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return json.dumps({"findings": self.per_call(len(self.prompts))})


def make_runner(world_, finder):
    kit, repo, run, cfg = world_
    k = FakeKanban([{"id": "t_9", "title": "PRC-1 · reviewer"}])
    return Runner(cfg, k, finder, fake_claude(), repo, kit, kit.parent / "trusted"), k, run


def small(i):
    return "\n".join(f"line {i} {n} " + "y" * 40 for n in range(20)) + "\n"


def test_generated_files_are_left_out_listed_and_the_rest_is_reviewed_in_chunks(world):
    add_files(
        world, {"gen/big.json": "z" * 20000 + "\n", **{f"src_{i}.txt": small(i) for i in range(4)}}
    )
    world[3]["review"].update(max_diff_chars=2500, diff_exclude=["gen/*.json"])
    finder = Finder()
    r, k, run = make_runner(world, finder)
    report = r.review("PRC-1", run)
    assert report["chunks"] == len(finder.prompts) >= 2
    assert report["excluded"] == [{"path": "gen/big.json", "chars": report["excluded"][0]["chars"]}]
    assert report["excluded"][0]["chars"] > 20000
    joined = "\n".join(finder.prompts)
    assert "z" * 100 not in joined  # the generated file's content is not shown
    assert all("gen/big.json (" in p for p in finder.prompts)  # but every part says it exists
    for name in ("calc.py", *(f"src_{i}.txt" for i in range(4))):
        assert any(f"b/{name}" in p for p in finder.prompts), name  # every other file was seen
    assert all("part " in p for p in finder.prompts) and report["diff_chars"] > 0
    assert (run / "find-raw-c1-1.txt").exists() and (run / "find-raw-c2-1.txt").exists()


def test_findings_from_every_chunk_are_merged_and_renumbered(world):
    add_files(world, {f"src_{i}.txt": small(i) for i in range(6)})
    world[3]["review"]["max_diff_chars"] = 2500
    one = {**FINDING, "severity": "medium", "id": "F1"}
    finder = Finder(lambda n: [one] if n in (1, 2) else [])  # two chunks each report an "F1"
    r, k, run = make_runner(world, finder)
    report = r.review("PRC-1", run)
    assert len(finder.prompts) >= 3
    assert [f["id"] for f in report["findings"]] == ["F1", "F2"]  # no id collides across chunks


def test_a_diff_that_fits_is_one_chunk_with_no_part_note(world):
    finder = Finder()
    r, k, run = make_runner(world, finder)
    report = r.review("PRC-1", run)
    assert report["chunks"] == 1 and "part 1" not in finder.prompts[0] and report["excluded"] == []
    assert (run / "find-raw-1.txt").exists()  # the raw file name is unchanged for one chunk


def test_an_unreviewable_diff_blocks_for_a_human_and_never_calls_the_finder(world):
    add_files(world, {"big.txt": "q" * 9000 + "\n"})  # one hunk, over the limit
    world[3]["review"]["max_diff_chars"] = 3000
    finder = Finder()
    r, k, run = make_runner(world, finder)
    out = r.run_once()
    assert out == "blocked t_9" and finder.prompts == []  # nothing was reviewed, silently or not
    blk = [c for c in k.calls if c[0] == "block"][0]
    assert "needs_input" in blk and "diff too large to review" in blk[-1] and "big.txt" in blk[-1]
    assert not [c for c in k.calls if c[0] == "complete"]


def test_everything_excluded_means_no_finder_call_but_the_files_are_listed(world):
    repo = world[1]
    git(repo, "checkout", "-q", "harness/PRC-1")
    git(repo, "checkout", "-q", "--detach")
    world[3]["review"]["diff_exclude"] = ["calc.py"]
    finder = Finder()
    r, k, run = make_runner(world, finder)
    report = r.review("PRC-1", run)
    assert (
        finder.prompts == []
        and report["chunks"] == 0
        and report["excluded"][0]["path"] == "calc.py"
    )


def test_the_fix_lens_overlay_excludes_the_generated_and_vendored_files():
    import tomllib

    kit = Path(__file__).parent.parent
    ov = tomllib.loads((kit / "eval" / "fix-lens" / "harness.fixlens.toml").read_text())
    assert set(ov["review"]["diff_exclude"]) >= {
        "src/dictionary/*.json", "src/dictionary/LICENSE", "vendor/**",
    }  # fmt: skip
    from harness import risk

    assert risk.matches("src/dictionary/fix42.json", "src/dictionary/*.json")
    assert risk.matches("vendor/orchestra/OrchestraFIX44.xml", "vendor/**")
    assert not risk.matches("src/dictionary.js", "src/dictionary/*.json")
