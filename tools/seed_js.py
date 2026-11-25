"""D4 live check on the JS repo: a seeded bug that the weak tests miss, only the review sees it.

  SEED_REPO=<js fixture repo> python tools/seed_js.py JSEED-1

`pairs(items)` returns consecutive pairs; the seeded bug swaps every pair after the first. The tests
are top-level `test()` calls that only use two items, so the gates pass. The operator plays triage,
planner and implementer (seed_fixfail.seed_ticket); everything after is the real pipeline.
"""

from __future__ import annotations

import sys

import seed_fixfail as sf

REPO = sf.REPO
SRC = """export function pairs(items) {
  const out = [];
  for (let i = 0; i + 1 < items.length; i++) {
    out.push(i === 0 ? [items[i], items[i + 1]] : [items[i + 1], items[i]]);
  }
  return out;
}
"""
TEST = """import { expect, test } from "vitest";
import { pairs } from "../src/pairs.js";

test("two items", () => { expect(pairs([1, 2])).toEqual([[1, 2]]); });
test("too few", () => { expect(pairs([])).toEqual([]); expect(pairs([1])).toEqual([]); });
test("input untouched", () => { const a = [1, 2]; pairs(a); expect(a).toEqual([1, 2]); });
"""
ACS = [
    ("AC1", "`pairs([1, 2, 3])` returns `[[1, 2], [2, 3]]`."),
    ("AC2", "Fewer than two items give `[]`."),
    ("AC3", "The input array is not modified."),
]
TESTS = {
    "AC1": ["test/pairs.test.js > two items"],
    "AC2": ["test/pairs.test.js > too few"],
    "AC3": ["test/pairs.test.js > input untouched"],
}


def write() -> None:
    (REPO / "src").mkdir(exist_ok=True)
    (REPO / "src" / "pairs.js").write_text(SRC)
    (REPO / "test").mkdir(exist_ok=True)
    (REPO / "test" / "pairs.test.js").write_text(TEST)


def main(key: str) -> None:
    sf.seed_ticket(
        key, "Consecutive pairs", "Add src/pairs.js exporting `pairs(items)`.", ACS, TESTS,
        ["src/pairs.js", "test/pairs.test.js"], write,
    )  # fmt: skip


if __name__ == "__main__":
    main(sys.argv[1])
