"""D26: signed decisions (and signed job files).

Off until the person who owns this machine switches it on, by writing a host-only file that no
deploy touches: `<host kit state>/signing.toml` with `require_signed = true`, beside an
`allowed_signers` file (the format of `ssh-keygen -Y`). With the file absent, nothing changes.
With it present but unreadable, or on with no list of keys, nothing is applied at all.

What must be signed is **the commit that gave the file its current content**: the last commit on
the published branch that changed it, which must hold the same bytes as the head and differ from
every one of its parents. Only an SSH signature by a listed key counts.

A signature says which key made a commit. It says no more than who holds that key.
"""

from __future__ import annotations

import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import HarnessError, hostkit
from .gates import GIT_SAFE

SETTING = hostkit.STATE / "signing.toml"
SIGNERS = hostkit.STATE / "allowed_signers"


@dataclass(frozen=True)
class Required:
    signers: Path


def required(setting: Path | None = None, signers: Path | None = None) -> Required | None:
    """None while the switch is off. Anything unclear raises: then nothing is applied."""
    setting, signers = setting or SETTING, signers or SIGNERS
    try:
        data = tomllib.loads(setting.read_text())
    except FileNotFoundError:
        if setting.is_symlink():
            raise HarnessError(f"{setting} is a link to nothing") from None
        return None
    except (OSError, ValueError) as exc:
        raise HarnessError(f"{setting} is unreadable: {exc}") from exc
    value = data.get("require_signed")
    if set(data) != {"require_signed"} or not isinstance(value, bool):
        raise HarnessError(f"{setting} must hold only require_signed = true or false")
    if not value:
        return None
    if not signers.is_file() or not signers.read_text().strip():
        raise HarnessError(f"signing is on, but {signers} holds no key: nothing is applied")
    return Required(signers)


def _git(bare: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(bare), *GIT_SAFE, *args], capture_output=True, check=False, timeout=60
    )


def _blob_id(bare: Path, rev: str, path: str) -> bytes | None:
    p = _git(bare, "rev-parse", "-q", "--verify", f"{rev}:{path}")
    return p.stdout.strip() if p.returncode == 0 else None


def describe(bare: Path, ref: str, path: str, signers: Path | None = None) -> dict:
    """Which commit gave `path` its content, when, and what its signature is. For the record and
    the comment, whether or not signing is required: a decision nobody expected should stand out."""
    signers = signers or SIGNERS
    found = _git(bare, "rev-list", "-1", ref, "--", f":(literal){path}")
    commit = found.stdout.decode().strip()
    if found.returncode != 0 or not commit:
        return {"commit": "unknown", "committed_at": "unknown", "signature": "unknown"}
    when = _git(bare, "log", "-1", "--format=%cI", commit).stdout.decode().strip()
    header = _git(bare, "cat-file", "commit", commit).stdout.split(b"\n\n", 1)[0]
    if b"\ngpgsig" not in header:
        signature = "none"
    elif not signers.is_file() or not signers.read_text().strip():
        signature = "present, not checked (no key list)"
    elif why_not_signed(bare, ref, path, Required(signers)) is None:
        signature = "by a listed key"
    else:
        signature = "NOT by a listed key"
    return {"commit": commit, "committed_at": when, "signature": signature}


def why_not_signed(bare: Path, ref: str, path: str, need: Required) -> str | None:
    """None when the commit that gave `path` its content at `ref` carries a listed key's SSH
    signature; else why not, in words."""
    found = _git(bare, "rev-list", "-1", ref, "--", f":(literal){path}")
    commit = found.stdout.decode().strip()
    now = _blob_id(bare, ref, path)
    if found.returncode != 0 or not commit or now is None:
        return "the commit that wrote the file cannot be found"
    if _blob_id(bare, commit, path) != now:
        return f"commit {commit[:12]} does not hold the content the branch has now"
    raw = _git(bare, "cat-file", "commit", commit)
    header = raw.stdout.split(b"\n\n", 1)[0]
    parents = [x.split()[1].decode() for x in header.split(b"\n") if x.startswith(b"parent ")]
    if any(_blob_id(bare, p, path) == now for p in parents):
        return f"commit {commit[:12]} is not the one that gave the file this content"
    if b"\ngpgsig -----BEGIN SSH SIGNATURE-----" not in header:
        return f"commit {commit[:12]}, which wrote the file, has no SSH signature"
    checked = _git(
        bare,
        "-c", "gpg.format=ssh",
        "-c", f"gpg.ssh.allowedSignersFile={need.signers}",
        "-c", "gpg.ssh.program=/usr/bin/ssh-keygen",
        "-c", "gpg.ssh.revocationFile=",
        "-c", "gpg.program=/bin/false",
        "-c", "gpg.x509.program=/bin/false",
        "verify-commit", commit,
    )  # fmt: skip
    if checked.returncode != 0:
        return f"commit {commit[:12]} is not signed by a key in the allowed list"
    return None
