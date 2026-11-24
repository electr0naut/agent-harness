"""Extract every `File: <path>` literal block from a Markdown spec into a target directory."""

import re
import sys
from pathlib import Path

FILE_LINE = re.compile(r"^File: `?([^`\s]+)`?\s*$")
FENCE = re.compile(r"^(`{3,})[\w.+-]*\s*$")


def extract(spec: Path, root: Path) -> list[Path]:
    """Write each literal block of spec below root with LF endings; return the written paths."""
    lines = spec.read_text(encoding="utf-8").splitlines()
    written: list[Path] = []
    i = 0
    while i < len(lines):
        match = FILE_LINE.match(lines[i])
        i += 1
        if match is None:
            continue
        while i < len(lines) and not lines[i].strip():
            i += 1
        fence = FENCE.match(lines[i]) if i < len(lines) else None
        if fence is None:
            raise SystemExit(f"No code fence after 'File: {match.group(1)}' (line {i + 1})")
        closing = fence.group(1)
        i += 1
        start = i
        while i < len(lines) and lines[i] != closing:
            i += 1
        if i == len(lines):
            raise SystemExit(f"Unclosed code fence for {match.group(1)}")
        target = root / match.group(1)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Force LF even on Windows hosts: the files run inside a Linux container.
        target.write_text("\n".join(lines[start:i]) + "\n", encoding="utf-8", newline="\n")
        written.append(target)
        i += 1
    return written


def main() -> None:
    """Run as: extract_literals.py SPEC.md TARGET_DIR."""
    if len(sys.argv) != 3:
        raise SystemExit("usage: extract_literals.py SPEC.md TARGET_DIR")
    for path in extract(Path(sys.argv[1]), Path(sys.argv[2])):
        print(path)


if __name__ == "__main__":
    main()
