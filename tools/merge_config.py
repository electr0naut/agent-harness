"""Merge a runner overlay (e.g. eval/fixture-js/harness.js.toml) over a base harness.toml.

Usage: python tools/merge_config.py BASE.toml OVERLAY.toml OUT.toml [key=value ...]
`key=value` pairs are `section.key=<json>` overrides. Tables nested one level (like [stages]) are
written as sub-tables. Used to try a runner overlay before committing it to a project's own config.
"""

import json
import sys
import tomllib


def scalar(v):
    return json.dumps(v)


def write(d: dict) -> str:
    out = []
    for sec, vals in d.items():
        flat = {k: v for k, v in vals.items() if not isinstance(v, dict)}
        out.append(f"[{sec}]")
        out += [f"{k} = {scalar(v)}" for k, v in flat.items()]
        out.append("")
        for k, v in vals.items():
            if isinstance(v, dict):
                out.append(f"[{sec}.{k}]")
                out += [f"{a} = {scalar(b)}" for a, b in v.items()]
                out.append("")
    return "\n".join(out)


def main(argv: list[str]) -> int:
    base_p, overlay_p, out_p, *overrides = argv
    with open(base_p, "rb") as fh:
        base = tomllib.load(fh)
    with open(overlay_p, "rb") as fh:
        overlay = tomllib.load(fh)
    for sec, vals in overlay.items():
        base.setdefault(sec, {}).update(vals)
    for item in overrides:
        path, _, raw = item.partition("=")
        sec, _, key = path.partition(".")
        base.setdefault(sec, {})[key] = json.loads(raw)
    with open(out_p, "w") as fh:
        fh.write(write(base))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
