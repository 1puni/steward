"""Retire an abandoned Git index lock as the owner of its worktree."""
import os
from pathlib import Path
import stat
import sys
import time


def in_use(git_dir: Path, lock: os.stat_result) -> bool:
    """Look for the lock or index among the execution user's open files on Linux."""
    objects = {(lock.st_dev, lock.st_ino)}
    try:
        index = (git_dir / "index").stat()
        objects.add((index.st_dev, index.st_ino))
    except FileNotFoundError:
        pass
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid != os.geteuid():
                continue
            for fd in (proc / "fd").iterdir():
                try:
                    opened = fd.stat()
                except FileNotFoundError:
                    continue  # Closed or the process exited.
                if (opened.st_dev, opened.st_ino) in objects:
                    return True
        except FileNotFoundError:
            continue
        except PermissionError:
            return True  # Cannot rule out a live owner.
    return False


def retire(git_dir: Path, age: float) -> None:
    path = git_dir / "index.lock"
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or time.time() - before.st_mtime < age:
            return
        if sys.platform.startswith("linux") and in_use(git_dir, before):
            return
        after = path.lstat()
        if os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns:
            path.unlink()
            print(path)
    except FileNotFoundError:
        pass


if __name__ == "__main__":
    retire(Path(sys.argv[1]), float(sys.argv[2]))
