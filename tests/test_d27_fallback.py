"""D27 part 2: while Claude is at its usage limit, a second model may review; never silently."""

import json
import subprocess

import pytest
from test_d27 import T0, Board, Clock, Script
from test_reviewer import FINDING, git, world  # noqa: F401

from harness import HarnessError, claude_wait, evidence, fallback, pipeline, reviewer, trusted
from harness.claude_wait import ClaudeLimit
from harness.fallback import FallbackFault

MODEL = "qwen4-max"
ON = {"enabled": True, "model": MODEL}
S = fallback.settings({"review": {"fallback": ON}})
FAR = ClaudeLimit("usage limit (five_hour)", T0 + 3 * 3600)
NEAR = ClaudeLimit("usage limit (five_hour)", T0 + 3600)
SCHEMA = {
    "type": "object",
    "properties": {"a": {"type": "integer"}},
    "required": ["a"],
    "additionalProperties": False,
}
SEEN = {"models": [MODEL], "tool_calls": 0, "sessions": 1}


# --- when to switch ---


def test_settings_are_off_unless_enabled():
    assert not fallback.settings({}).enabled and fallback.settings({}).switch_after_s == 3600


@pytest.mark.parametrize(
    ("resets_at", "switch"),
    [(None, True), (T0 + 3601, True), (T0 + 3600, False), (T0 + 60, False), (T0 - 5, False)],
)
def test_switch_only_when_the_reset_is_far_or_unreadable(resets_at, switch):
    assert fallback.should_switch(resets_at, T0, S) is switch


@pytest.mark.parametrize(
    ("profile", "word"),
    [
        ({"default": MODEL, "fallbacks": []}, None),
        ({"default": "qwen3.7-plus", "fallbacks": []}, "runs 'qwen3.7-plus'"),
        ({"default": MODEL, "fallbacks": ["deepseek (x)"]}, "fallbacks of its own"),
        ({"error": "config get failed"}, "could not be read"),
    ],
)
def test_the_profile_must_be_the_one_model_with_no_fallback(profile, word):
    why = fallback.profile_refusal(S, {S.profile: profile})
    assert why is None if word is None else word in why


def test_a_profile_that_was_not_read_is_refused():
    assert "could not be read" in fallback.profile_refusal(S, {})


@pytest.mark.parametrize(
    ("used", "word"),
    [
        ({"models": ["gpt-6.2-sol", "qwen3.7-plus"], "unknown": []}, None),
        ({"models": ["gpt-6.2-sol", MODEL], "unknown": []}, "planned, implemented or found"),
        ({"models": [], "unknown": ["implementer"]}, "names no model"),
        (None, "could not be established"),
    ],
)
def test_the_second_model_must_not_be_an_author_of_the_ticket(used, word):
    why = fallback.independence_refusal(S, used)
    assert why is None if word is None else word in why


# --- the sources in the prompt ---


def repo_git(repo):
    return lambda *a: reviewer._git(repo, *a)


def test_the_pack_holds_every_text_file_and_names_what_it_left_out(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.py").write_text("A = 1\n")
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "big.js").write_text("x" * 50)
    (tmp_path / "logo.bin").write_bytes(b"\x00\xff\x00")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "a")
    pack = fallback.source_pack(repo_git(tmp_path), "HEAD", lambda n: n.startswith("vendor/"), 1000)
    assert "--- File: a.py ---\nA = 1\n" in pack and "x" * 50 not in pack
    assert "Left out (generated, vendored or not text): logo.bin, vendor/big.js." in pack


def test_sources_too_large_for_one_prompt_are_a_fault(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.py").write_text("y" * 500)
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "a")
    with pytest.raises(FallbackFault, match="too large for one prompt"):
        fallback.source_pack(repo_git(tmp_path), "HEAD", lambda n: False, 499)


# --- one call ---


class Model:
    """A stand-in profile: replies in order; `seen` is what its sessions then show."""

    def __init__(self, *replies, seen=SEEN, code=0):
        self.replies, self.seen, self.code, self.asked = list(replies), seen, code, []

    def ask(self, text):
        self.asked.append(text)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return self.code, reply, "stderr words"

    def call(self, s=S):
        return fallback.make_call(
            s, self.ask, lambda start: self.seen, reviewer.parse_json_objects, reviewer.validate
        )


def test_a_valid_reply_is_returned_and_the_schema_is_in_the_question():
    m = Model('Sure:\n{"a": 1}')
    assert m.call()("question", SCHEMA) == {"a": 1}
    assert m.asked[0].startswith("question") and json.dumps(SCHEMA) in m.asked[0]


def test_a_wrong_shape_is_asked_again_once_with_the_reason():
    m = Model('{"a": "one"}', '{"a": 2}')
    assert m.call()("q", SCHEMA) == {"a": 2}
    assert "Your previous reply was rejected" in m.asked[1] and len(m.asked) == 2


def test_two_wrong_replies_are_a_fault():
    with pytest.raises(FallbackFault, match="invalid after one re-ask"):
        Model("no json here", '{"b": 1}').call()("q", SCHEMA)


@pytest.mark.parametrize(
    ("seen", "word"),
    [
        ({"models": [MODEL], "tool_calls": 1, "sessions": 1}, "1 tool call"),
        ({"models": ["qwen3.7-plus"], "tool_calls": 0, "sessions": 1}, "not on qwen4-max alone"),
        ({"models": [MODEL, "x"], "tool_calls": 0, "sessions": 2}, "not on qwen4-max alone"),
        ({"models": [""], "tool_calls": 0, "sessions": 1}, "not on qwen4-max alone"),
    ],
)
def test_a_tool_call_or_another_model_discards_a_good_answer(seen, word):
    with pytest.raises(FallbackFault, match=word):
        Model('{"a": 1}', seen=seen).call()("q", SCHEMA)


def test_a_failed_call_is_a_fault_and_is_not_asked_again():
    m = Model('{"a": 1}', '{"a": 1}', code=1)
    with pytest.raises(FallbackFault, match=r"failed \(1\): stderr words"):
        m.call()("q", SCHEMA)
    assert len(m.asked) == 1


@pytest.mark.parametrize(
    ("error", "word"),
    [(subprocess.TimeoutExpired("hermes", 900), "timed out"), (OSError("no docker"), "started")],
)
def test_a_time_out_or_a_missing_program_is_a_fault(error, word):
    with pytest.raises(FallbackFault, match=word):
        Model(error).call()("q", SCHEMA)


def test_the_calls_of_one_card_are_capped():
    s = fallback.settings({"review": {"fallback": {**ON, "max_calls_per_card": 2}}})
    call = Model('{"a": 1}', '{"a": 1}', '{"a": 1}').call(s)
    call("q", SCHEMA)
    call("q", SCHEMA)
    with pytest.raises(FallbackFault, match="2 calls for this card, the limit"):
        call("q", SCHEMA)


def test_the_proof_answer_of_the_second_model_carries_the_test_source():
    base = json.loads((reviewer.CODE_ROOT / "schemas" / "proof.json").read_text())
    wide = fallback.proof_schema(base)
    assert "test_source" in wide["required"] and "test_source" not in base["required"]
    assert wide["additionalProperties"] is False


def test_a_review_by_claude_says_nothing_and_one_by_the_second_model_names_it():
    assert fallback.said({"cost_usd": 1}) == ""
    who = {"fallback_model": MODEL, "claude_limited_since": T0, "authors_models": ["a", "b"]}
    said = fallback.said({"reviewer": who})
    assert "reviewed on the fallback model qwen4-max" in said and "authors ran on: a, b" in said


# --- the runner ---

PROFILE_OK = {"default": MODEL, "fallbacks": []}
AUTHORS = {"models": ["gpt-6.2-sol", "qwen3.7-plus"], "unknown": []}
TEST = "def test_half():\n    assert False\n"


class SecondModel:
    """Answers the review's steps as the second model would: text in, an object out."""

    def __init__(self, verdict="refuted", fail=None, proof=None):
        self.verdict, self.fail, self.proof, self.asked = verdict, fail, proof or {}, []

    def __call__(self, prompt, schema):
        self.asked.append(prompt)
        if self.fail:
            raise self.fail
        if "refutations" in schema["properties"]:
            return {
                "refutations": [
                    {"finding_id": "F1", "verdict": self.verdict, "reason": "r",
                     "counter_evidence": "c"}
                ]
            }  # fmt: skip
        return {
            "finding_id": "F1", "test_id": "tests/test_proof.py::test_half",
            "test_file": "tests/test_proof.py", "could_not_prove_because": "",
            "test_source": TEST, **self.proof,
        }  # fmt: skip


class Rig2:
    def __init__(self, world, *failures, second=None, on=ON, profile=PROFILE_OK, used=AUTHORS):
        kit, repo, run, cfg = world
        self.world, self.board, self.clock = world, Board(), Clock()
        self.claude, self.model = Script(*failures), second or SecondModel()
        self.root = kit.parent / "trusted"
        self.cfg = {**cfg, "review": {**cfg["review"], "fallback": on}}
        self.asked_profiles, self.asked_used = [], []
        self.profile, self.used = profile, used
        self.alerts, self.events = [], []
        pipeline.registry_path(self.root).write_text(
            json.dumps([{"key": "PRC-1", "loaded_at": T0 - 500}])
        )
        self.main = git(trusted.trusted_repo(repo, self.root), "rev-parse", "main")

    def profiles(self, names):
        self.asked_profiles.append(names)
        return {n: self.profile for n in names}

    def authors(self, t0):
        self.asked_used.append(t0)
        return self.used

    def run(self):
        kit, repo, run, _ = self.world
        find = lambda prompt: json.dumps({"findings": [FINDING]})  # noqa: E731
        s = fallback.settings(self.cfg)
        r = reviewer.Runner(
            self.cfg, self.board, find, self.claude, repo, kit, self.root,
            send=self.alerts.append, clock=self.clock,
            second=fallback.Second(s, self.model, self.authors, self.profiles),
        )  # fmt: skip
        out = r.run_once()
        self.events, self.last = self.events + r.events, r
        return out

    def landed(self):
        repo = self.world[1]
        return git(trusted.trusted_repo(repo, self.root), "rev-parse", "main") != self.main

    def review(self):
        return json.loads((self.world[2] / "review.json").read_text())

    def wait(self):
        return claude_wait.read(self.root).get("t_9")


def test_a_far_limit_moves_the_whole_review_to_the_second_model_and_says_so(world):
    rig = Rig2(world, FAR)
    assert rig.run() == "completed t_9"
    assert rig.landed() and rig.wait() is None and rig.claude.calls == 1
    who = rig.review()["reviewer"]
    assert who == {
        "fallback_model": MODEL, "claude_limited_since": T0,
        "authors_models": ["gpt-6.2-sol", "qwen3.7-plus"],
    }  # fmt: skip
    assert rig.review()["cost_usd"] == 0
    assert rig.asked_used == [T0 - 500] and rig.asked_profiles == [["reviewer-fallback"]]
    words = "reviewed on the fallback model qwen4-max, Claude at its usage limit since"
    assert len(rig.events) == 1 and words in rig.events[0]
    complete = next(c for c in rig.board.calls if c[0] == "complete")
    assert words in complete[complete.index("--summary") + 1]
    assert "schedule" not in rig.board.verbs() and rig.alerts == []


def test_the_second_model_is_told_it_has_no_tools_and_gets_the_sources(world):
    rig = Rig2(world, FAR)
    rig.run()
    (asked,) = rig.model.asked
    assert asked.startswith(fallback.NO_TOOLS)
    assert "--- File: calc.py ---\ndef div(a, b):" in asked and "def half(a):" in asked


def test_the_evidence_names_the_second_model():
    who = {"fallback_model": MODEL, "claude_limited_since": T0, "authors_models": []}
    assert "fallback model qwen4-max" in evidence.fallback.said({"reviewer": who})


def test_a_near_reset_waits_for_claude(world):
    rig = Rig2(world, NEAR)
    assert rig.run() == "waiting t_9"
    assert rig.model.asked == [] and rig.asked_profiles == [] and not rig.landed()
    assert rig.wait()["next_try"] == T0 + 3660 and "second_tried" not in rig.wait()
    assert any("resets within 60 minutes" in e for e in rig.events)


def test_a_limit_without_a_reset_time_switches(world):
    rig = Rig2(world, ClaudeLimit("the API answered 429"))
    assert rig.run() == "completed t_9" and "reviewer" in rig.review()


def test_switched_off_nothing_is_asked_and_the_card_waits_as_before(world):
    rig = Rig2(world, FAR, on={"enabled": False, "model": MODEL})
    assert rig.run() == "waiting t_9"
    assert rig.model.asked == [] and rig.asked_profiles == [] and rig.asked_used == []
    assert len(rig.events) == 1 and "waiting for Claude's usage limit" in rig.events[0]


def test_a_high_tier_ticket_waits_for_claude(world):
    rig = Rig2(world, FAR)
    rig.cfg = {**rig.cfg, "risk": {"high_risk_globs": ["calc.py"]}}
    assert rig.run() == "waiting t_9"
    assert rig.model.asked == [] and not rig.landed()
    assert any("a high-tier ticket waits for Claude" in e for e in rig.events)


@pytest.mark.parametrize(
    ("used", "word"),
    [
        ({"models": [MODEL], "unknown": []}, "planned, implemented or found in this ticket"),
        ({"models": [], "unknown": ["planner"]}, "names no model"),
        (None, "could not be established"),
    ],
)
def test_an_author_model_or_unknown_authors_wait_for_claude(world, used, word):
    rig = Rig2(world, FAR, used=used)
    assert rig.run() == "waiting t_9"
    assert rig.model.asked == [] and not rig.landed() and any(word in e for e in rig.events)


def test_a_ticket_the_pipeline_does_not_know_waits_for_claude(world):
    rig = Rig2(world, FAR)
    pipeline.registry_path(rig.root).write_text("[]")
    assert rig.run() == "waiting t_9" and rig.model.asked == [] and rig.asked_used == []


@pytest.mark.parametrize(
    "profile",
    [{"default": "other", "fallbacks": []}, {"default": MODEL, "fallbacks": ["x (y)"]},
     {"error": "gone"}],
)  # fmt: skip
def test_a_profile_that_could_switch_silently_is_not_used(world, profile):
    rig = Rig2(world, FAR, profile=profile)
    assert rig.run() == "waiting t_9" and rig.model.asked == [] and rig.asked_used == []


def test_a_failing_check_before_the_switch_waits_for_claude(world):
    rig = Rig2(world, FAR)
    rig.profiles = lambda names: (_ for _ in ()).throw(HarnessError("docker is down"))
    assert rig.run() == "waiting t_9" and rig.model.asked == []
    assert any("the checks before the switch failed: docker is down" in e for e in rig.events)


def test_a_fault_of_the_second_model_lands_nothing_and_is_tried_once_per_wait(world):
    rig = Rig2(world, FAR, FAR, second=SecondModel(fail=FallbackFault("1 tool call(s)")))
    assert rig.run() == "waiting t_9"
    assert not rig.landed() and "block" not in rig.board.verbs() and len(rig.model.asked) == 1
    assert rig.last.second_since is None and rig.last.second_pack == ""
    assert rig.wait()["second_tried"] is True and rig.wait()["next_try"] == T0 + 3 * 3600 + 60
    assert any("the fallback review failed: 1 tool call(s)" in e for e in rig.events)
    rig.clock.now = rig.wait()["next_try"] + 1
    rig.model.fail = None
    assert rig.run() == "waiting t_9"  # Claude is limited again: the second model is not asked
    assert len(rig.model.asked) == 1 and not rig.landed()
    assert any("already tried during this wait" in e for e in rig.events)
    rig.clock.now = rig.wait()["next_try"] + 1
    assert rig.run() == "completed t_9" and "reviewer" not in rig.review()  # by Claude


def test_after_a_review_by_claude_a_new_wait_may_use_the_second_model_again(world):
    rig = Rig2(world, FAR, second=SecondModel(fail=FallbackFault("x")))
    rig.run()
    rig.clock.now = rig.wait()["next_try"] + 1
    assert rig.run() == "completed t_9" and rig.wait() is None


def test_the_host_writes_the_second_models_test_and_proves_with_it(world):
    rig = Rig2(world, FAR, second=SecondModel(verdict="stands"))
    rig.run()
    (proof,) = rig.review()["proofs"]
    assert proof["proven"] is True and proof["test_source"] == TEST
    assert rig.review()["decision"]["blocking"] == ["F1"] and not rig.landed()
    assert "Put the whole source of that file in test_source" in rig.model.asked[-1]


@pytest.mark.parametrize(
    ("proof", "note"),
    [
        ({"test_file": "calc.py", "test_id": "calc.py::test_half"}, "not one new file"),
        ({"test_file": "../x/test_p.py", "test_id": "../x/test_p.py::test_half"}, "not one new"),
        ({"test_source": "  \n"}, "is empty"),
        ({"could_not_prove_because": "no test can show it"}, "could not write a failing test"),
    ],
)
def test_a_test_outside_one_new_test_file_proves_nothing(world, proof, note):
    rig = Rig2(world, FAR, second=SecondModel(verdict="stands", proof=proof))
    rig.run()
    (got,) = rig.review()["proofs"]
    assert got["proven"] is None and note in got["note"] and not rig.landed()


def test_the_second_model_cannot_overwrite_an_existing_test(world):
    kit, repo, run, cfg = world
    (repo / "tests").mkdir()
    (repo / "tests" / "test_proof.py").write_text("def test_half():\n    assert True\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a test")
    rig = Rig2(world, FAR, second=SecondModel(verdict="stands"))
    assert rig.run() == "blocked t_9"
    (got,) = rig.review()["proofs"]
    assert "reviewer" in rig.review() and got["proven"] is None
    assert "not one new file" in got["note"]
