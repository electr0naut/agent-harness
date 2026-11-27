"""Log (never block) every in-process access to the live paths. For the throwaway container only."""

import os
import sys

LIVE = (
    "/srv/lab/agent-harness",
    "/home/ubay/.local/state/agent-harness",
    "/home/ubay/.local/share/agent-harness",
)
LOG = "/out/access.log"
seen = set()


def live(p):
    if not isinstance(p, (str, bytes, os.PathLike)):
        return None
    s = os.path.abspath(os.fsdecode(p))
    return s if any(s == r or s.startswith(r + "/") for r in LIVE) else None


def note(kind, what):
    test = os.environ.get("PYTEST_CURRENT_TEST", "(collection)").split(" ")[0]
    line = f"{kind}\t{test}\t{what}\n"
    if line in seen:
        return
    seen.add(line)
    fd = os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    os.write(fd, line.encode())
    os.close(fd)


def hook(event, args):
    if event == "open" and live(args[0]) and args[0] != LOG:
        flags = args[2]
        w = isinstance(flags, int) and flags & (
            os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        )
        note("WRITE" if w else "READ", live(args[0]))
    elif event in (
        "os.remove",
        "os.rmdir",
        "os.mkdir",
        "os.chmod",
        "os.truncate",
        "shutil.rmtree",
    ) and live(args[0]):
        note("WRITE", f"{event} {live(args[0])}")
    elif event in ("os.rename", "os.link", "os.symlink") and (
        live(args[1]) or (event == "os.rename" and live(args[0]))
    ):
        note("WRITE", f"{event} {args[0]} -> {args[1]}")
    elif event == "subprocess.Popen":
        argv = args[1] if isinstance(args[1], (list, tuple)) else [args[1]]
        hit = [str(a) for a in argv if any(r in str(a) for r in LIVE)]
        if hit:
            note("PROC", " ".join(str(a) for a in argv)[:300])


sys.addaudithook(hook)
fd = os.open("/out/processes.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
home = "NOHOME" if "HOME" not in os.environ else "home"
argv = " ".join(sys.orig_argv)[:120]
os.write(fd, f"{home}\t{os.environ.get('HOME', '')}\t{argv!r}\n".encode())
os.close(fd)
