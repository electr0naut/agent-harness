"""D27 part 1: a Claude usage limit makes the review wait and retry; other faults get one retry."""

import json

import pytest
from test_reviewer import FINDING, FakeKanban, fake_claude, git, world  # noqa: F401

from harness import HarnessError, claude_wait, pipeline, reviewer, statefile, trusted
from harness.claude_wait import ClaudeFault, ClaudeLimit, interpret

T0 = 1_000_000.0
ALLOWED = {  # the shape of a real event of CLI 2.1.332 on a call that was allowed
    "type": "rate_limit_event",
    "rate_limit_info": {
        "status": "allowed", "resetsAt": 1795808400, "rateLimitType": "five_hour",
        "overageStatus": "rejected", "overageDisabledReason": "org_level_disabled",
    },
}  # fmt: skip


def rejected(resets=1795808400, kind="five_hour"):
    info = {"status": "rejected", "rateLimitType": kind}
    return {
        "type": "rate_limit_event",
        "rate_limit_info": info | ({"resetsAt": resets} if resets else {}),
    }


def stream(*events):
    return "\n".join(json.dumps(e) for e in events)


def failed(subtype="success", **more):
    return {"type": "result", "subtype": subtype, "is_error": True} | more


GOOD = {"type": "result", "subtype": "success", "is_error": False, "structured_output": {"a": 1}}


# --- telling a limit from a fault ---


def test_a_good_result_is_returned_also_when_overage_says_rejected():
    assert interpret(0, stream({"type": "system"}, ALLOWED, GOOD), "")["structured_output"] == {
        "a": 1
    }


def test_overage_rejected_on_an_allowed_window_is_not_a_limit():
    with pytest.raises(ClaudeFault):
        interpret(1, stream(ALLOWED, failed("error_during_execution")), "")


def test_a_rejected_event_is_a_limit_and_carries_the_reset():
    with pytest.raises(ClaudeLimit) as e:
        interpret(1, stream(rejected(1795808400, "seven_day"), failed()), "")
    assert e.value.resets_at == 1795808400 and "seven_day" in str(e.value)
    with pytest.raises(ClaudeLimit) as e:
        interpret(1, stream(rejected(None), failed()), "")
    assert e.value.resets_at is None


def test_a_rejected_event_that_the_call_survived_changes_nothing():
    assert interpret(0, stream(rejected(), GOOD), "")["structured_output"] == {"a": 1}


def test_a_429_on_the_result_is_a_limit():
    with pytest.raises(ClaudeLimit):
        interpret(1, stream(failed(api_error_status=429)), "")


@pytest.mark.parametrize(
    "text",
    [
        "You've hit your session limit · resets 3:45pm",
        "You’ve hit your weekly limit · resets Mon 12:00am",
        "You've hit your Opus limit · resets 3:45pm",
        "You've hit your Sonnet limit",
        "You've hit your fast limit",
        "You've hit your limit",
        "You've hit your monthly spend limit · raise it in your settings",
        "You've hit your individual spend limit · ask your admin",
        "You've hit your individual usage limit",
        "API Error: Request rejected (429) · this may be a temporary capacity issue.",
        "API Error: Server is temporarily limiting requests (not your usage limit)",
    ],
)
def test_each_documented_text_is_a_limit_in_a_failed_result_or_on_stderr(text):
    for out, err in (
        (stream(failed(result=text)), ""),
        (stream(failed("error_during_execution", errors=[text])), ""),
        ("", text),
        ("", "some warning\n" + text),
    ):
        with pytest.raises(ClaudeLimit) as e:
            interpret(1, out, err)
        assert e.value.resets_at is None  # a time in a text names no zone: not read


@pytest.mark.parametrize(
    ("out", "err"),
    [
        (stream(failed(result='The diff says "You\'ve hit your session limit" in a string')), ""),
        (
            stream(
                failed(api_error_status=529, result="API Error: Repeated 529 Overloaded errors.")
            ),
            "",
        ),
        (stream(failed(result="Not logged in")), ""),
        (stream(failed("error_during_execution", errors=["boom"])), ""),
        ("", "segmentation fault"),
        ("", ""),
        # the model's own words on a result that is not an error are never searched
        (
            stream(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "You've hit your session limit",
                }
            ),
            "",
        ),  # fmt: skip
    ],
)
def test_anything_else_is_a_fault(out, err):
    with pytest.raises(ClaudeFault):
        interpret(1, out, err)


@pytest.mark.parametrize("subtype", claude_wait.OUR_OWN_CAPS)
def test_a_stop_at_our_own_cap_is_never_a_limit(subtype):
    out = stream(
        rejected(), failed(subtype, errors=["You've hit your limit"], api_error_status=429)
    )
    with pytest.raises(ClaudeFault):
        interpret(1, out, "")


def test_a_timeout_is_a_limit_only_if_a_rejection_had_been_seen():
    with pytest.raises(ClaudeFault, match="timed out"):
        interpret(None, stream(ALLOWED), "")
    with pytest.raises(ClaudeLimit):
        interpret(None, stream(rejected()) + "\n{half a li", "")


def test_a_timed_out_call_with_a_whole_good_result_is_not_a_success():
    with pytest.raises(ClaudeFault, match="timed out"):
        interpret(None, stream(ALLOWED, GOOD), "")


# --- the real call, against a stand-in program ---


def stand_in(tmp_path, stdout="", stderr="", code=0, sleep=0):
    (tmp_path / "out").write_text(stdout)
    (tmp_path / "err").write_text(stderr)
    prog = tmp_path / "claude"
    prog.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > {tmp_path}/argv\ncat {tmp_path}/out\n'
        f"cat {tmp_path}/err >&2\nsleep {sleep}\nexit {code}\n"
    )
    prog.chmod(0o755)
    return reviewer.make_claude({"claude": {"bin": str(prog), "timeout_s": 2}})


def test_the_call_asks_for_stream_json_and_reads_it(tmp_path):
    call = stand_in(tmp_path, stream(ALLOWED, GOOD | {"total_cost_usd": 0.25}))
    assert call("p", {}, None, None) == ({"a": 1}, 0.25)
    argv = (tmp_path / "argv").read_text()
    assert "--output-format\nstream-json\n--verbose\n" in argv


@pytest.mark.parametrize(
    ("kw", "kind"),
    [
        ({"stdout": stream(rejected(), failed()), "code": 1}, ClaudeLimit),
        ({"stderr": "You've hit your session limit · resets 3pm", "code": 1}, ClaudeLimit),
        ({"stderr": "boom", "code": 1}, ClaudeFault),
        ({"stdout": stream(ALLOWED), "sleep": 6}, ClaudeFault),
    ],
)
def test_the_call_raises_the_right_kind(tmp_path, kw, kind):
    with pytest.raises(kind):
        stand_in(tmp_path, **kw)("p", {}, None, None)


def test_a_missing_program_is_a_fault(tmp_path):
    with pytest.raises(ClaudeFault, match="could not be started"):
        reviewer.make_claude({"claude": {"bin": str(tmp_path / "none")}})("p", {}, None, None)


# --- when to try again ---


def test_the_next_try_is_never_before_a_named_reset():
    s = claude_wait.after_limit(None, "K-1", T0, T0 + 7000, "w")
    assert s.started and s.wait["next_try"] == T0 + 7000 + claude_wait.RESET_MARGIN_S


def test_without_a_reset_the_gap_grows_from_15_minutes_to_an_hour():
    wait, now, gaps = None, T0, []
    for _ in range(6):
        wait = claude_wait.after_limit(wait, "K-1", now, None, "w").wait
        gaps.append((wait["next_try"] - now) / 60)
        now = wait["next_try"]
    assert gaps == [15, 30, 60, 60, 60, 60] and wait["since"] == T0 and wait["tries"] == 6


@pytest.mark.parametrize("reset", [T0 - 1, T0, T0 + 9 * 24 * 3600])
def test_a_reset_that_cannot_be_right_is_not_believed(reset):
    wait = claude_wait.after_limit(None, "K-1", T0, reset, "w").wait
    assert wait["next_try"] == T0 + 900 and not wait["named_reset"]


# --- the review runner ---


class Board(FakeKanban):
    """One reviewer card with a real status, and what the real `hermes kanban` allows from it.
    `refuse[verb] = n`: the next n such calls fail and change nothing. `deaf[verb] = n`: the
    next n take effect and then report a failure."""

    ALLOWED = {
        "claim": ("ready",), "schedule": ("ready", "running", "todo"),
        "unblock": ("scheduled", "blocked"), "block": ("ready", "running", "todo"),
    }  # fmt: skip

    def __init__(self):
        super().__init__([])
        self.refuse, self.deaf = {}, {}
        self.card = {"id": "t_9", "title": "PRC-1 · reviewer", "status": "ready"}

    def __call__(self, args):
        self.calls.append(args)
        verb = args[0]
        if verb == "list":
            wanted = args[args.index("--status") + 1] if "--status" in args else None
            return json.dumps([self.card] if wanted in (None, self.card["status"]) else [])
        change = {"claim": "running", "schedule": "scheduled", "unblock": "ready",
                  "block": "blocked", "complete": "done"}.get(verb)  # fmt: skip
        if change:
            if self.refuse.get(verb):
                self.refuse[verb] -= 1
                raise HarnessError(f"kanban {verb} failed (1): refused for the test")
            allowed = self.ALLOWED.get(verb)
            if allowed and self.card["status"] not in allowed:
                raise HarnessError(f"kanban {verb} failed (1): cannot {verb} t_9")
            self.card["status"] = change
            if self.deaf.get(verb):
                self.deaf[verb] -= 1
                raise HarnessError(f"kanban {verb} failed (1): the answer was lost")
        return ""

    def verbs(self):
        return [c[0] for c in self.calls if c[0] not in ("list", "heartbeat")]


class Clock:
    now = T0

    def __call__(self):
        return self.now


class Script:
    """A claude whose calls fail as listed, in order, and succeed after that."""

    def __init__(self, *failures):
        self.failures, self.calls = list(failures), 0

    def __call__(self, prompt, schema, cwd, tools, budget=None):
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return fake_claude(verdict="refuted")(prompt, schema, cwd, tools)


class Rig:
    def __init__(self, world, *failures):  # noqa: F811
        kit, repo, run, cfg = world
        self.world, self.board, self.clock, self.claude = world, Board(), Clock(), Script(*failures)
        self.alerts = []
        self.root = kit.parent / "trusted"
        find = lambda prompt: json.dumps({"findings": [FINDING]})  # noqa: E731
        self.new = lambda: reviewer.Runner(
            cfg, self.board, find, self.claude, repo, kit, self.root,
            send=self.alerts.append, clock=self.clock,
        )  # fmt: skip
        self.events = []
        self.main = git(trusted.trusted_repo(repo, self.root), "rev-parse", "main")

    def run(self):
        r = self.new()  # a new runner each pass, as the timer makes them
        out = r.run_once()
        self.events += r.events
        return out

    def landed(self):
        repo = self.world[1]
        return git(trusted.trusted_repo(repo, self.root), "rev-parse", "main") != self.main

    def waits(self):
        return claude_wait.read(self.root)


LIMIT = ClaudeLimit("usage limit (five_hour)", T0 + 5000)


def test_a_limit_parks_the_card_without_blocking_it_or_counting_an_attempt(world):
    rig = Rig(world, LIMIT)
    assert rig.run() == "waiting t_9"
    assert rig.board.card["status"] == "scheduled" and "block" not in rig.board.verbs()
    assert reviewer.attempts(world[0]) == {}
    wait = rig.waits()["t_9"]
    assert (wait["kind"], wait["since"], wait["next_try"]) == ("limit", T0, T0 + 5060)
    assert len(rig.alerts) == 1 and "waiting for Claude's usage limit since" in rig.alerts[0]
    assert rig.events == [rig.alerts[0]] and not rig.landed()


def test_a_waiting_card_is_not_tried_early_and_never_lands(world):
    rig = Rig(world, LIMIT)
    rig.run()
    for later in (60, 4000, 5059):
        rig.clock.now = T0 + later
        assert rig.run() == "waiting for Claude (1)"
    assert rig.claude.calls == 1 and not rig.landed()
    assert "complete" not in rig.board.verbs() and rig.board.verbs().count("unblock") == 0
    assert len(rig.alerts) == 1  # not one per pass


def test_a_card_readied_early_is_parked_again_and_not_reviewed(world):
    rig = Rig(world, LIMIT)
    rig.run()
    rig.board.card["status"] = "ready"  # something unparked it
    rig.clock.now = T0 + 100
    rig.run()
    assert rig.board.card["status"] == "scheduled" and rig.claude.calls == 1


def test_a_limit_that_clears_on_the_second_try_lands_once_reviewed(world):
    rig = Rig(world, LIMIT)
    rig.run()
    rig.clock.now = T0 + 5061
    assert rig.run() == "completed t_9"
    assert rig.landed() and rig.waits() == {} and rig.board.card["status"] == "done"
    verbs = rig.board.verbs()
    assert verbs.index("unblock") < len(verbs) - 1 and verbs[-1] == "complete"


def test_a_waiting_card_that_is_still_listed_as_ready_is_not_reviewed(world):
    """Something readies it again between the re-park and the list, or the park does not stick."""
    rig = Rig(world, LIMIT)
    rig.run()
    parked = rig.board.__class__.__call__

    class DoesNotStick(rig.board.__class__):
        def __call__(self, args):
            out = parked(self, args)
            if args[0] == "schedule":
                self.card["status"] = "ready"
            return out

    rig.board.__class__ = DoesNotStick
    rig.board.card["status"] = "ready"
    claims = rig.board.verbs().count("claim")
    assert rig.run() == "waiting for Claude (1)"
    assert rig.board.verbs().count("claim") == claims
    assert rig.claude.calls == 1 and not rig.landed()


def test_limits_without_a_reset_keep_waiting_for_as_long_as_it_takes(world):
    none = [ClaudeLimit("the API answered 429") for _ in range(9)]
    rig = Rig(world, *none)
    for n in range(9):
        assert rig.run() == "waiting t_9", n
        rig.clock.now = rig.waits()["t_9"]["next_try"] + 1
    assert rig.waits()["t_9"]["since"] == T0 and "block" not in rig.board.verbs()
    assert rig.run() == "completed t_9"


def test_every_new_next_try_reaches_state_md_but_only_the_start_alerts(world):
    rig = Rig(world, ClaudeLimit("429"), ClaudeLimit("429"))
    rig.run()
    first = rig.events[-1]
    rig.clock.now = rig.waits()["t_9"]["next_try"] + 1
    rig.run()
    assert len(rig.events) == 2 and rig.events[-1] != first and "next try" in rig.events[-1]
    assert len(rig.alerts) == 1
    rig.clock.now = rig.waits()["t_9"]["next_try"] + 1
    rig.run()
    assert rig.events[-1] == "PRC-1: the wait for Claude ended"


def test_a_wait_over_six_hours_alerts_once_more_and_only_once(world):
    rig = Rig(world, ClaudeLimit("usage limit", T0 + 30 * 3600))
    rig.run()
    for hours in (1, 5.9):
        rig.clock.now = T0 + hours * 3600
        rig.run()
    assert len(rig.alerts) == 1
    for hours in (6.1, 7, 20):
        rig.clock.now = T0 + hours * 3600
        rig.run()
    assert len(rig.alerts) == 2 and "more than 6 hours" in rig.alerts[1]
    assert not rig.landed()


def test_a_fault_gets_one_retry_after_five_minutes_and_then_blocks(world):
    rig = Rig(world, ClaudeFault("claude -p failed: x"), ClaudeFault("claude -p failed: again"))
    assert rig.run() == "waiting t_9"
    assert rig.waits()["t_9"]["next_try"] == T0 + 300 and rig.alerts == []
    assert "retrying once after a Claude fault" in rig.events[0]
    rig.clock.now = T0 + 299
    rig.run()
    assert rig.claude.calls == 1
    rig.clock.now = T0 + 301
    assert rig.run() == "failed t_9"
    blocked = [c for c in rig.board.calls if c[0] == "block"][-1]
    assert blocked[2:4] == ["--kind", "transient"] and "again" in blocked[-1]
    assert rig.waits() == {} and not rig.landed()


def test_a_fault_that_clears_on_the_retry_goes_through(world):
    rig = Rig(world, ClaudeFault("x"))
    rig.run()
    rig.clock.now = T0 + 301
    assert rig.run() == "completed t_9" and rig.landed()


def test_a_limit_between_two_faults_does_not_give_a_second_retry(world):
    rig = Rig(world, ClaudeFault("a"), ClaudeLimit("429"), ClaudeFault("b"))
    rig.run()
    rig.clock.now = T0 + 301
    assert rig.run() == "waiting t_9" and rig.waits()["t_9"]["kind"] == "limit"
    rig.clock.now = rig.waits()["t_9"]["next_try"] + 1
    assert rig.run() == "failed t_9"


def test_an_error_that_is_not_claudes_blocks_at_once_after_its_one_retry(world):
    rig = Rig(world, HarnessError("something else"), HarnessError("again"))
    assert rig.run() == "failed t_9" and rig.waits() == {} and rig.claude.calls == 2


def test_an_error_that_is_not_claudes_and_clears_on_its_retry_goes_through(world):
    rig = Rig(world, HarnessError("something else"))  # the step's own retry, without a wait
    assert rig.run() == "completed t_9" and rig.waits() == {} and rig.claude.calls == 2


@pytest.mark.parametrize("status", ["blocked", "done", "archived"])
def test_a_wait_is_forgotten_when_someone_else_moves_the_card(world, status):
    rig = Rig(world, LIMIT)
    rig.run()
    rig.board.card["status"] = status
    rig.run()
    assert rig.waits() == {} and not rig.landed()


def test_the_wait_is_recorded_before_the_card_is_parked(world):
    rig = Rig(world, LIMIT)
    real = rig.board.__class__.__call__

    def dies_at_the_park(args):
        if args[0] == "schedule":
            raise RuntimeError("the pass is killed here")
        return real(rig.board, args)

    runner = rig.new()
    runner.kanban = dies_at_the_park
    with pytest.raises(RuntimeError):
        runner.run_once()
    assert "t_9" in rig.waits() and not rig.landed()
    rig.board.card["status"] = "ready"  # the claim ran out
    rig.run()
    assert rig.board.card["status"] == "scheduled" and rig.claude.calls == 1


def test_a_corrupt_waits_file_reviews_nothing(world):
    rig = Rig(world)
    claude_wait.path(rig.root).parent.mkdir(parents=True, exist_ok=True)
    claude_wait.path(rig.root).write_text("[not json")
    with pytest.raises(HarnessError, match="corrupt"):
        rig.run()
    assert rig.claude.calls == 0 and not rig.landed()


def test_the_waits_are_kept_outside_the_work_folder(world):
    rig = Rig(world, LIMIT)
    rig.run()
    assert claude_wait.path(rig.root).parent == rig.root.parent
    assert not list((world[0] / "work").rglob("claude-waits.json"))


# --- STATE.md ---


def test_state_md_names_the_wait_under_its_ticket(tmp_path):
    root = tmp_path / "state" / "trusted"
    wait = claude_wait.after_limit(None, "K-1", T0, T0 + 5000, "w").wait
    claude_wait.write({"t_9": wait}, root)
    text = statefile.markdown(
        {
            "kit": "k",
            "blocks": [],
            "holds": [],
            "last_hidden_suite": None,
            "profiles": {},
            "instructions_without_report": [],
            "tickets": [
                {
                    "key": "K-1",
                    "repo": "r",
                    "finished": False,
                    "cards": {},
                    "claude_wait": claude_wait.describe(wait),
                }
            ],
        },  # fmt: skip
        [],
        "now",
    )
    line = next(x for x in text.splitlines() if "usage limit" in x)
    assert "waiting for Claude's usage limit since " in line and ", next try " in line
    assert text.index("**K-1**") < text.index(line)

    class Ctx:
        pass

    ctx = Ctx()
    ctx.root = root
    pipeline.write_registry([], root)
    before = statefile.fingerprint(ctx, {})
    claude_wait.write({"t_9": wait | {"next_try": wait["next_try"] + 900}}, root)
    assert statefile.fingerprint(ctx, {}) != before  # a new "next try" rewrites the state


# ---------- R2: a park or unpark the board refuses ----------


@pytest.mark.parametrize("refused", [1, 2])
def test_a_refused_park_is_tried_again_and_then_parks(world, refused):
    rig = Rig(world, LIMIT)
    rig.board.refuse["schedule"] = refused
    assert rig.run() == "park failed t_9"  # the pass ends well, so the rest of it still runs
    for _ in range(refused):
        rig.clock.now += 60
        assert rig.run() == "waiting for Claude (1)"
    assert rig.board.card["status"] == "scheduled" and "park_failures" not in rig.waits()["t_9"]
    assert "block" not in rig.board.verbs() and rig.claude.calls == 1 and not rig.landed()
    assert len(rig.alerts) == 1 and reviewer.attempts(world[0]) == {}


def test_a_park_refused_three_times_ends_as_the_old_transient_block(world):
    rig = Rig(world, LIMIT)
    rig.board.refuse["schedule"] = 99
    for _ in range(5):
        rig.run()
        rig.clock.now += 60
    blocks = [c for c in rig.board.calls if c[0] == "block"]
    assert len(blocks) == 1 and blocks[0][2:4] == ["--kind", "transient"]
    assert "could not park the card: " in blocks[0][4] and "five_hour" in blocks[0][4]
    assert rig.board.verbs().count("schedule") == 3 and rig.waits() == {}
    assert rig.board.card["status"] == "blocked" and not rig.landed()
    assert rig.claude.calls == 1 and "complete" not in rig.board.verbs()


def test_three_tries_even_when_the_wait_falls_due_between_them(world):
    rig = Rig(world, ClaudeFault("claude -p failed"))
    rig.board.refuse["schedule"] = 99
    for _ in range(3):
        rig.run()
        rig.clock.now += 3600
    assert rig.board.card["status"] == "blocked" and rig.claude.calls == 1 and not rig.landed()


def test_a_park_that_took_but_reported_a_failure_counts_as_parked(world):
    rig = Rig(world, LIMIT)
    rig.board.deaf["schedule"] = 1
    assert rig.run() == "waiting t_9"
    assert rig.board.card["status"] == "scheduled" and "park_failures" not in rig.waits()["t_9"]


def test_refusals_when_parking_a_readied_card_again_count_the_same_way(world):
    rig = Rig(world, LIMIT)
    rig.run()
    rig.board.card["status"] = "ready"
    rig.board.refuse["schedule"] = 99
    for _ in range(5):
        rig.clock.now += 60
        rig.run()
    assert rig.board.card["status"] == "blocked" and rig.board.verbs().count("block") == 1
    assert rig.board.verbs().count("schedule") == 4  # the first park, then three refused
    assert rig.claude.calls == 1 and not rig.landed()


def test_if_the_board_refuses_the_block_too_the_pass_still_ends_and_says_it_once(world):
    rig = Rig(world, LIMIT)
    rig.board.refuse.update(schedule=99, block=3)
    for _ in range(4):
        rig.run()
        rig.clock.now += 60
    assert rig.board.card["status"] == "running" and not rig.landed()
    assert sum("refuses both" in a for a in rig.alerts) == 1
    for _ in range(3):
        rig.run()
    assert rig.board.card["status"] == "blocked" and rig.waits() == {} and rig.claude.calls == 1


def test_a_refused_unpark_is_said_once_and_keeps_being_tried(world):
    rig = Rig(world, LIMIT)
    rig.run()
    rig.board.refuse["unblock"] = 10
    rig.clock.now = rig.waits()["t_9"]["next_try"] + 1
    for n in range(1, 11):
        assert rig.run() == "waiting for Claude (1)", n
        assert len(rig.alerts) == (1 if n < 3 else 2), n
        rig.clock.now += 60
    assert "refuses to unpark card t_9" in rig.alerts[1]
    assert "the board refuses to unpark" in claude_wait.describe(rig.waits()["t_9"])
    assert rig.events[-1] == rig.alerts[1] and "block" not in rig.board.verbs()
    assert rig.claude.calls == 1 and not rig.landed()
    assert rig.run() == "completed t_9" and rig.waits() == {}  # the board answers again


def test_an_unpark_that_took_but_reported_a_failure_goes_straight_on(world):
    rig = Rig(world, LIMIT)
    rig.run()
    rig.board.deaf["unblock"] = 1
    rig.clock.now = rig.waits()["t_9"]["next_try"] + 1
    assert rig.run() == "completed t_9" and len(rig.alerts) == 1


# --- what the calls used: the window each call names, and its cost ---


def use_line(at, cost, *infos):
    return json.dumps({"at": at, "cost_usd": cost, "windows": list(infos)})


FIVE = {"status": "allowed", "resetsAt": T0 + 900, "rateLimitType": "five_hour"}


def test_windows_keeps_the_last_plain_info_of_each_window():
    weekly = {"status": "allowed_warning", "resetsAt": 9, "rateLimitType": "seven_day", "x": [1]}
    late = ALLOWED["rate_limit_info"] | {"status": "allowed_warning"}
    out = stream(ALLOWED, {"type": "rate_limit_event", "rate_limit_info": weekly}, GOOD)
    out += "\n" + stream({"type": "rate_limit_event", "rate_limit_info": late})
    assert claude_wait.windows(out) == [
        late,
        {"status": "allowed_warning", "resetsAt": 9, "rateLimitType": "seven_day"},
    ]


def test_a_successful_call_is_noted_with_its_cost_and_window(tmp_path):
    stand_in(tmp_path, stream(ALLOWED, GOOD | {"total_cost_usd": 0.25}))
    log = tmp_path / "state" / "claude-use.jsonl"
    call = reviewer.make_claude({"claude": {"bin": str(tmp_path / "claude")}}, log)
    call("p", {}, None, None)
    call("p", {}, None, None)
    noted = [json.loads(x) for x in log.read_text().splitlines()]
    assert [(n["cost_usd"], n["windows"]) for n in noted] == [
        (0.25, [ALLOWED["rate_limit_info"]])
    ] * 2


def test_a_failed_call_is_not_noted(tmp_path):
    stand_in(tmp_path, stream(rejected(), failed()), code=1)
    log = tmp_path / "claude-use.jsonl"
    with pytest.raises(ClaudeLimit):
        reviewer.make_claude({"claude": {"bin": str(tmp_path / "claude")}}, log)(
            "p", {}, None, None
        )
    assert not log.exists()


def test_by_window_sums_the_window_and_the_span(tmp_path):
    log = tmp_path / "claude-use.jsonl"
    later = FIVE | {"resetsAt": T0 + 20000, "status": "allowed_warning"}
    log.write_text(
        "\n".join(
            [
                use_line(T0, 1.0, FIVE),
                use_line(T0 + 100, 0.5, FIVE),
                use_line(T0 + 200, 0.25, FIVE),
                use_line(T0 + 300, 9.0),
                use_line(T0 + 1000, 2.0, later),
            ]
        )
        + "\n"
    )
    first, second = claude_wait.by_window(log, T0 + 50, T0 + 250)
    assert first == {
        "type": "five_hour", "resets_at": T0 + 900, "calls": 3, "cost_usd": 1.75,
        "span_calls": 2, "span_cost_usd": 0.75, "last": FIVE,
    }  # fmt: skip
    assert (second["resets_at"], second["calls"], second["span_calls"]) == (T0 + 20000, 1, 0)
    assert second["last"]["status"] == "allowed_warning"


def test_by_window_without_a_log_is_empty_and_a_bad_line_is_named(tmp_path):
    log = tmp_path / "claude-use.jsonl"
    assert claude_wait.by_window(log, 0, 1) == []
    log.write_text(use_line(T0, 1.0, FIVE) + "\n{not json\n")
    with pytest.raises(HarnessError, match="claude-use.jsonl line 2"):
        claude_wait.by_window(log, 0, 1)


def test_window_line_says_the_window_its_use_and_what_else_the_cli_said():
    row = {
        "type": "five_hour", "resets_at": T0, "calls": 3, "cost_usd": 1.75,
        "last": FIVE | {"utilization": 0.8},
    }  # fmt: skip
    assert claude_wait.window_line(row) == (
        f"`five_hour`, resets {claude_wait.when(T0)}: 3 calls, $1.75 so far; "
        "last answer `allowed` (utilization 0.8)"
    )


def test_state_md_lists_the_windows_still_open(tmp_path, monkeypatch):
    root = tmp_path / "state" / "trusted"
    log = claude_wait.use_path(root)
    log.parent.mkdir(parents=True)
    log.write_text(use_line(T0, 1.0, FIVE) + "\n" + use_line(T0, 1.0, FIVE | {"resetsAt": T0 + 50}))
    monkeypatch.setattr(statefile.time, "time", lambda: T0 + 100)
    assert statefile._open_windows(root) == [
        f"`five_hour`, resets {claude_wait.when(T0 + 900)}: 1 calls, $1.00 so far; "
        "last answer `allowed`"
    ]
    state = {
        "kit": "k", "blocks": [], "holds": [], "last_hidden_suite": None, "profiles": {},
        "instructions_without_report": [], "tickets": [],
    }  # fmt: skip
    assert "## Claude's usage windows\n- none open" in statefile.markdown(state, [], "now")
    shown = statefile.markdown(state | {"claude_windows": ["`five_hour`, x"]}, [], "now")
    assert "## Claude's usage windows\n- `five_hour`, x\n" in shown
