"""Retire an abandoned Git index lock as the owner of its worktree."""
import os
from pathlib import Path
import stat
import sys
import time


def in_use(git_dir: Path) -> bool:
    """Look for the lock or index among the execution user's open files on Linux."""
    watched = {str(git_dir / name) for name in ("index", "index.lock")}
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid != os.geteuid():
                continue
            for fd in (proc / "fd").iterdir():
                try:
                    if os.readlink(fd) in watched:
                        return True
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    # It closed, exited, or Linux denies inspection of this fd.
                    continue
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            # Some same-UID services are nondumpable. They cannot veto every
            # checkout. The owner lease and twice-deadline age still apply.
            continue
    return False


def retire(git_dir: Path, age: float) -> None:
    path = git_dir / "index.lock"
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or time.time() - before.st_mtime < age:
            return
        if sys.platform.startswith("linux") and in_use(git_dir):
            return
        after = path.lstat()
        if os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns:
            path.unlink()
            print(path)
    except FileNotFoundError:
        pass


if __name__ == "__main__":
    retire(Path(sys.argv[1]), float(sys.argv[2]))
