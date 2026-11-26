"""The one definition of a ticket key (D11).

Every reader of a key imports it from here: the loader, both runners, the branch checks and the
spec pass. A key the runner can't read must never get onto the board (the loader refuses it), and
a card whose title can't be read blocks that card only.
"""

from __future__ import annotations

import re

from . import HarnessError

KEY_PATTERN = r"[A-Z][A-Z0-9]*-[A-Z0-9]+"
ALLOWED = "an upper-case prefix, a dash, then upper-case letters or digits (for example FXL-1B)"
KEY_RE = re.compile(KEY_PATTERN)
TITLE_RE = re.compile(rf"({KEY_PATTERN}) ")  # "<KEY> · <stage>"; matched at the start
BRANCH_RE = re.compile(r"(harness|variant)/[A-Z0-9-]+")


def valid_key(key: str) -> bool:
    return KEY_RE.fullmatch(key) is not None


def check_key(key: str, what: str = "ticket key") -> str:
    """The key itself, or a HarnessError that names the allowed form."""
    if not isinstance(key, str) or not valid_key(key):
        raise HarnessError(f"{what} {key!r} is not allowed: use {ALLOWED}")
    return key


def key_from_title(title: str) -> str:
    """The ticket key at the start of a stage-card title."""
    m = TITLE_RE.match(title)
    if not m:
        raise HarnessError(f"cannot read the ticket key from card title {title!r}")
    return m.group(1)
