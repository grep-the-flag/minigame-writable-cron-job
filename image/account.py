"""What has to be done as an account because root may not: in-container root has no right to write
into a home or to change the mode of what an account owns (SDK contract §4.1).

    account.py mode <mode> <path>
    account.py flag <home>            the flag on standard input
    account.py clean <home> ...       exit status 3: something was changed

Whatever lies in a home was put there by a player. Nothing in it is opened but directories, and no
link is followed. What this reports decides nothing about another team (`game/system.py`).
"""

import contextlib
import ctypes
import os
import stat
import sys
from collections.abc import Callable

CHANGED = 3
# What a directory below the team's own, which nobody else can reach, is opened to.
OPEN = 0o770
ACLS = ("system.posix_acl_access", "system.posix_acl_default")
IPC_RMID = 0


def change_mode(path: str, mode: int) -> None:
    descriptor = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    os.chmod(f"/proc/self/fd/{descriptor}", mode)
    os.close(descriptor)


def write_flag(home: str) -> None:
    """Beside its place and then moved there, over whatever has been put there meanwhile."""
    flag = sys.stdin.buffer.read()
    os.chdir(home)
    cleaner = Cleaner()
    for name in (".flag.new", "flag"):
        if os.path.isdir(name) and not os.path.islink(name):
            cleaner.empty(name)
            os.rmdir(name)
    if os.path.lexists(".flag.new"):
        os.unlink(".flag.new")
    descriptor = os.open(".flag.new", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
    with open(descriptor, "wb") as file:
        file.write(flag)
        file.flush()
        os.fsync(descriptor)
    os.rename(".flag.new", "flag")


class Cleaner:
    """Takes what it can: the rest belongs to a teammate, and is taken once each of them has been
    here and opened what is theirs.

    It never goes deep: the directories inside one are moved up beside it first. A player's tree can
    be deeper than a path may be long, by renaming one into another, and a host that confines the
    container by path (AppArmor) lets nobody open anything down there. And it keeps no list: a
    directory can hold more names than the container has memory for."""

    def __init__(self) -> None:
        self.changes = 0
        self._moved = 0

    def empty(self, directory: str) -> None:
        """Delete what is below the directory, and stay where this was called from."""
        if not self._open(directory, os.fchdir):
            return
        before = -1
        while before != self.changes:  # until a whole look finds nothing it can do
            before = self.changes
            self._sweep(self._dissolve)
        os.chdir("..")

    def _dissolve(self, name: str) -> None:
        if self._open(name, os.fchdir):
            self._sweep(self._move_up)
            os.chdir("..")
        self._try(lambda: os.rmdir(name))

    def _move_up(self, name: str) -> None:
        self._open(name)  # moving a directory writes to it
        while os.path.lexists(up := f"../{os.getpid()}.{self._moved}"):
            self._moved += 1
        self._try(lambda: os.rename(name, up))

    def _sweep(self, directory: Callable[[str], None]) -> None:
        """Delete everything in this directory but directories, and do this with those."""
        with contextlib.suppress(OSError), os.scandir(".") as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    directory(entry.name)
                else:
                    self._try(lambda name=entry.name: os.unlink(name))

    def _open(self, name: str, then: Callable[[int], None] = lambda descriptor: None) -> bool:
        """Open a directory of this account's to the team: an ACL on it could shut a teammate out of
        what is theirs in there, whatever its mode says. One of a teammate's that is not open yet is
        left alone, because nothing in it could be deleted, and trying would take the time of who
        can. Whether `then` could be done with it."""
        try:
            descriptor = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return False
        here = f"/proc/self/fd/{descriptor}"
        try:
            if os.fstat(descriptor).st_uid == os.getuid():
                for attribute in set(ACLS).intersection(os.listxattr(here)):
                    os.removexattr(here, attribute)
                    self.changes += 1
                if stat.S_IMODE(os.fstat(descriptor).st_mode) != OPEN:
                    os.chmod(here, OPEN)
                    self.changes += 1
            elif stat.S_IMODE(os.fstat(descriptor).st_mode) != OPEN:
                return False
            then(descriptor)
        except OSError:
            return False
        finally:
            os.close(descriptor)
        return True

    def _try(self, change: Callable[[], None]) -> None:
        with contextlib.suppress(OSError):
            change()
            self.changes += 1

    def remove_ipc(self) -> None:
        """System V shared memory, semaphores and queues outlive the processes that made them."""
        libc = ctypes.CDLL(None)
        removals: dict[str, tuple[str, Callable[[int], int]]] = {
            "shm": ("shmid", lambda number: libc.shmctl(number, IPC_RMID, None)),
            "sem": ("semid", lambda number: libc.semctl(number, 0, IPC_RMID)),
            "msg": ("msqid", lambda number: libc.msgctl(number, IPC_RMID, None)),
        }
        me = str(os.getuid())
        for kind, (column, remove) in removals.items():
            with open(f"/proc/sysvipc/{kind}") as table:
                columns = table.readline().split()
                for line in table:
                    entry = dict(zip(columns, line.split(), strict=True))
                    if me in (entry["uid"], entry["cuid"]) and remove(int(entry[column])) == 0:
                        self.changes += 1


def clean(homes: list[str]) -> int:
    cleaner = Cleaner()
    for home in homes:
        os.chdir("/")
        cleaner.empty(home)
    cleaner.remove_ipc()
    return CHANGED if cleaner.changes else 0


def main(command: str, *arguments: str) -> int:
    match command:
        case "mode":
            change_mode(arguments[1], int(arguments[0], 8))
        case "flag":
            write_flag(arguments[0])
        case "clean":
            return clean(list(arguments))
        case _:
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
