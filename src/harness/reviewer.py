"""Host-side reviewer runner (option c). Stdlib only.

One pass: lock, take one ready `reviewer` card, claim it, find defects with Qwen (Hermes `reviewer`
profile), filter, refute and prove with `claude -p` on the host (BUILD_SPEC 6.2, medium-risk path), decide,
then complete or block the card. Credentials stay on the host: nothing here writes into the container
except through `kanban` commands. Never pushes.
"""  # noqa: E501

from __future__ import annotations

import argparse
import fcntl
import json
import re
import shlex
import shutil
import subprocess
import sys
import threading
import tomllib
from collections.abc import Callable
from pathlib import Path

from . import HarnessError
from .gates import run_cmd, worktree

KIT = Path("/srv/lab/agent-harness")
SCHEMA_DIR = KIT / "schemas"
Kanban = Callable[[list[str]], str]
Find = Callable[[str], str]
Claude = Callable[[str, dict, Path | None, list[str] | None], tuple[dict, float]]


# ---------- small helpers ----------


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise HarnessError(f"git {' '.join(args)} failed in {repo}: {proc.stderr.strip()}")
    return proc.stdout


def changed_lines(repo: Path, base: str, head: str) -> dict[str, set[int]]:
    """{file: lines added or changed in head}, from `git diff -U0` hunk headers."""
    out: dict[str, set[int]] = {}
    current = None
    for line in _git(repo, "diff", "-U0", base, head).splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
            out.setdefault(current, set())
        elif line.startswith("@@") and current:
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", line)
            if m:
                start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
                out[current].update(range(start, start + count))
    return out


def parse_json_object(text: str) -> dict:
    """First balanced {...} object in `text` (model output may carry prose around it)."""
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                esc = (ch == "\\") and not esc
                if ch == '"' and not esc:
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start : i + 1])
                    except ValueError:
                        break
        start = text.find("{", start + 1)
    raise HarnessError(f"no JSON object in model output: {text[:200]!r}")


def validate(value, schema: dict, path: str = "$") -> None:
    """Minimal JSON Schema check for the kit's schemas (type, required, enum, range, additionalProperties)."""  # noqa: E501
    t = schema.get("type")
    kinds = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}
    if t in kinds and (
        not isinstance(value, kinds[t]) or (t == "integer" and isinstance(value, bool))
    ):
        raise HarnessError(f"{path}: expected {t}, got {type(value).__name__}")
    if "enum" in schema and value not in schema["enum"]:
        raise HarnessError(f"{path}: {value!r} not in {schema['enum']}")
    if t == "integer":
        if "minimum" in schema and value < schema["minimum"]:
            raise HarnessError(f"{path}: {value} below {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise HarnessError(f"{path}: {value} above {schema['maximum']}")
    if t == "object":
        for k in schema.get("required", []):
            if k not in value:
                raise HarnessError(f"{path}: missing {k!r}")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(props)
            if extra:
                raise HarnessError(f"{path}: unexpected {sorted(extra)}")
        for k, sub in props.items():
            if k in value:
                validate(value[k], sub, f"{path}.{k}")
    if t == "array":
        for i, item in enumerate(value):
            validate(item, schema.get("items", {}), f"{path}[{i}]")


def load_schema(name: str, kit: Path = KIT) -> dict:
    return json.loads((kit / "schemas" / f"{name}.json").read_text())


# ---------- pipeline steps ----------


def filter_findings(findings: list[dict], cfg: dict, changed: dict[str, set[int]]):
    """6.2 step 2: drop low confidence, files outside the diff, lines too far from a changed line."""  # noqa: E501
    rev = cfg.get("review", {})
    min_conf = int(rev.get("min_confidence", 50))
    tol = int(rev.get("line_tolerance", 3))
    kept, dropped = [], []
    for f in findings:
        if f["confidence"] < min_conf:
            dropped.append({"id": f["id"], "why": "low confidence"})
        elif f["file"] not in changed:
            dropped.append({"id": f["id"], "why": "file not in diff"})
        elif not any(abs(f["line"] - ln) <= tol for ln in changed[f["file"]]):
            dropped.append({"id": f["id"], "why": "line not near a changed line"})
        else:
            kept.append(f)
    return kept, dropped


def excerpt(repo: Path, head: str, file: str, line: int, radius: int = 20) -> str:
    lines = _git(repo, "show", f"{head}:{file}").splitlines()
    lo, hi = max(0, line - 1 - radius), min(len(lines), line + radius)
    return "\n".join(f"{n + 1}: {lines[n]}" for n in range(lo, hi))


def decide(findings, refutations, proofs, cfg) -> dict:
    """6.2 step 5. `proofs` maps finding id -> {"proven": bool|None}; None = no test was written."""
    block_conf = int(cfg.get("review", {}).get("confidence_block", 80))
    out = {"blocking": [], "blocking_unproven": [], "notes": []}
    for f in findings:
        ref = refutations.get(f["id"], {}).get("verdict", "unsure")
        proof = proofs.get(f["id"], {}).get("proven")
        if f["severity"] == "medium":
            out["notes"].append(f["id"])
        elif proof is True:
            out["blocking"].append(f["id"])
        elif proof is False or ref == "refuted":
            out["notes"].append(f["id"])
        elif ref == "stands" and f["confidence"] >= block_conf:
            out["blocking_unproven"].append(f["id"])
        else:
            out["notes"].append(f["id"])
    return out


class Runner:
    def __init__(
        self, cfg: dict, kanban: Kanban, find: Find, claude: Claude, repo: Path, kit: Path = KIT
    ):
        self.cfg, self.kanban, self.find, self.claude = cfg, kanban, find, claude
        self.repo, self.kit = repo, kit
        self.cost = 0.0

    # --- claude steps ---
    def _claude(
        self, prompt: str, schema: dict, cwd: Path | None = None, tools: list[str] | None = None
    ):
        cap = float(self.cfg.get("review", {}).get("max_usd_per_card", 3.0))
        if self.cost > cap:
            raise HarnessError(
                f"review budget of ${cap:.2f} per card exceeded (spent ${self.cost:.2f})"
            )
        result, cost = self.claude(prompt, schema, cwd, tools)
        self.cost += cost
        return result

    def refute(self, f: dict, criteria: str) -> dict:
        schema = load_schema("refutations", self.kit)
        prompt = (
            "You are a different reviewer. Try to REFUTE this finding using only the code shown. "
            "Verdict: refuted, stands or unsure.\n\nAcceptance criteria:\n"
            + criteria
            + f"\n\nFinding: {json.dumps(f)}\n\nCode around the finding (head):\n"
            + excerpt(self.repo, self.head, f["file"], f["line"])
        )
        res = self._claude(prompt, schema)
        validate(res, schema)
        for r in res["refutations"]:
            if r["finding_id"] == f["id"]:
                return r
        return {
            "finding_id": f["id"],
            "verdict": "unsure",
            "reason": "no verdict returned",
            "counter_evidence": "",
        }

    def prove(self, f: dict) -> dict:
        """Write a failing test in a scratch worktree, then re-run it in a clean one."""
        schema = load_schema("proof", self.kit)
        test_one = self.cfg["commands"]["test_one"]
        py = shlex.split(test_one)[0]
        tools = ["Read", "Write", "Edit", f"Bash({py} -m pytest *)"]
        timeout = int(self.cfg.get("gates", {}).get("cmd_timeout_s", 600))
        with worktree(self.repo, self.head) as scratch:
            prompt = (
                "Write the smallest test that FAILS on this code if the finding is true, in the project's "  # noqa: E501
                f"test style. Run only that test with `{test_one}`. If it passes, do not weaken it. "  # noqa: E501
                f"Finding: {json.dumps(f)}"
            )
            res = self._claude(prompt, schema, scratch, tools)
            validate(res, schema)
            if res["could_not_prove_because"] or not res["test_id"]:
                return {"finding_id": f["id"], "proven": None, **res}
            src = scratch / res["test_file"]
            if not src.is_file():
                return {"finding_id": f["id"], "proven": None, **res}
            with worktree(self.repo, self.head) as clean:
                dest = clean / res["test_file"]
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)
                code, _ = run_cmd(test_one, clean, timeout, {"id": res["test_id"]})
        # pytest exit 1 = the test ran and failed. Other codes (2 usage/collection, 5 none) prove nothing.  # noqa: E501
        return {
            "finding_id": f["id"],
            "proven": True if code == 1 else (False if code == 0 else None),
            **res,
        }

    # --- the whole review of one card ---
    def review(self, key: str, run_dir: Path) -> dict:
        base = (run_dir / "base.txt").read_text().strip()
        self.head = f"harness/{key}"
        acs = json.loads((run_dir / "readiness.json").read_text())["acceptance_criteria"]
        criteria = "\n".join(f"{a['id']}: {a['text']}" for a in acs)
        diff = _git(self.repo, "diff", "-U5", base, self.head)[:60000]
        find_schema = load_schema("findings", self.kit)
        prompt = (
            f"Review this diff against the acceptance criteria.\n\n{criteria}\n\nDiff:\n{diff}\n\n"
            f"Output ONLY one JSON object that matches this schema:\n{json.dumps(find_schema)}"
        )
        found = parse_json_object(self.find(prompt))
        validate(found, find_schema)
        kept, dropped = filter_findings(
            found["findings"], self.cfg, changed_lines(self.repo, base, self.head)
        )
        refutations = {f["id"]: self.refute(f, criteria) for f in kept}
        proofs = {}
        for f in kept:
            if (
                f["severity"] in ("critical", "high")
                and refutations[f["id"]]["verdict"] != "refuted"
            ):
                proofs[f["id"]] = self.prove(f)
        decision = decide(kept, refutations, proofs, self.cfg)
        report = {
            "findings": kept,
            "dropped": dropped,
            "refutations": list(refutations.values()),
            "proofs": list(proofs.values()),
            "decision": decision,
            "cost_usd": round(self.cost, 4),
        }
        for name in ("findings", "refutations", "proofs"):
            (run_dir / f"{name}.json").write_text(json.dumps({name: report[name]}, indent=2) + "\n")
        (run_dir / "review.json").write_text(json.dumps(report, indent=2) + "\n")
        return report

    def run_once(self) -> str:
        cards = json.loads(
            self.kanban(["list", "--assignee", "reviewer", "--status", "ready", "--json"])
        )
        if not cards:
            return "idle"
        card = cards[0]
        m = re.match(r"([A-Z][A-Z0-9]*-\d+) ", card["title"])
        if not m:
            raise HarnessError(f"cannot read the ticket key from card title {card['title']!r}")
        key, cid = m.group(1), card["id"]
        self.kanban(
            ["claim", cid, "--ttl", str(self.cfg.get("review", {}).get("claim_ttl_s", 1800))]
        )
        stop = threading.Event()

        def beat():
            while not stop.wait(60):
                try:
                    self.kanban(["heartbeat", cid, "--note", "review running"])
                except HarnessError:
                    pass

        threading.Thread(target=beat, daemon=True).start()
        try:
            report = self.review(key, self.kit / "work" / "runs" / key)
        except (HarnessError, OSError, ValueError, KeyError) as exc:
            stop.set()
            self.kanban(["block", cid, "--kind", "transient", f"reviewer runner failed: {exc}"])
            return f"failed {cid}"
        stop.set()
        d = report["decision"]
        summary = (
            f"{key}: {len(d['blocking'])} proven, {len(d['blocking_unproven'])} blocking-unproven, "
            f"{len(d['notes'])} notes; ${report['cost_usd']}"
        )
        if d["blocking"] or d["blocking_unproven"]:
            self.kanban(["block", cid, "--kind", "needs_input", summary + " (see review.json)"])
            return f"blocked {cid}"
        self.kanban(["complete", cid, "--summary", summary, "--metadata", json.dumps(report)])
        return f"completed {cid}"


# ---------- real backends ----------


def hermes_kanban(args: list[str]) -> str:
    p = subprocess.run(
        ["docker", "exec", "-u", "hermes", "hermes", "hermes", "kanban", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if p.returncode != 0:
        raise HarnessError(
            f"kanban {' '.join(args[:2])} failed ({p.returncode}): {p.stderr.strip()}"
        )
    return p.stdout


def qwen_find(prompt: str) -> str:
    p = subprocess.run(
        [
            "docker",
            "exec",
            "-u",
            "hermes",
            "hermes",
            "hermes",
            "-p",
            "reviewer",
            "chat",
            "-q",
            prompt,
            "--oneshot",
            "-Q",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=900,
    )
    if p.returncode != 0:
        raise HarnessError(
            f"reviewer profile call failed ({p.returncode}): {p.stderr.strip()[-300:]}"
        )
    return p.stdout


def make_claude(cfg: dict) -> Claude:
    cl = cfg.get("claude", {})

    def call(prompt, schema, cwd, tools):
        argv = [
            cl.get("bin", "claude"),
            "-p",
            "--model",
            cl.get("model", "sonnet"),
            "--max-budget-usd",
            str(cl.get("max_usd_per_call", 0.75)),
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(schema),
            "--no-session-persistence",
        ]
        if tools:
            argv += [
                "--tools",
                ",".join(t.split("(")[0] for t in tools),
                "--allowedTools",
                *tools,
                "--permission-mode",
                "acceptEdits",
            ]
        else:
            argv += ["--tools", ""]
        p = subprocess.run(
            argv,
            input=prompt,
            capture_output=True,
            text=True,
            cwd=cwd,
            check=False,
            timeout=int(cl.get("timeout_s", 900)),
        )
        try:
            data = json.loads(p.stdout)
        except ValueError as exc:
            raise HarnessError(
                f"claude -p returned no JSON (exit {p.returncode}): {p.stderr.strip()[-200:]}"
            ) from exc
        if data.get("is_error") or "structured_output" not in data:
            raise HarnessError(
                f"claude -p failed: subtype={data.get('subtype')} error={data.get('is_error')}"
            )
        return data["structured_output"], float(data.get("total_cost_usd", 0.0))

    return call


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="harness.reviewer")
    ap.add_argument("--config", default=str(KIT / "harness.host.toml"))
    ap.add_argument("--repo", default=str(KIT / "work" / "fixture-repo"))
    args = ap.parse_args(argv)
    lock = open(KIT / "work" / "reviewer.lock", "a+")  # noqa: SIM115 (held for the process lifetime)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another reviewer pass is running")
        return 0
    try:
        cfg = tomllib.loads(Path(args.config).read_text())
        out = Runner(cfg, hermes_kanban, qwen_find, make_claude(cfg), Path(args.repo)).run_once()
    except (HarnessError, OSError, KeyError, subprocess.TimeoutExpired) as exc:
        print(f"harness.reviewer error: {exc}", file=sys.stderr)
        return 2
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
