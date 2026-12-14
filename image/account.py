"""What has to be done as an account because root may not: in-container root has no right to write
into a home or to change the mode of what an account owns (SDK contract §4.1).

    account.py mode <mode> <path>
    account.py flag <home>            the flag on standard input
    account.py clean <home> ...       exit status 3: something was changed

Whatever lies in a home was put there by a player. Nothing in it is opened but directories, and no
link is followed. What this reports decides nothing about another team (`game/system.py`).
"""

import ctypes
import os
import stat
import sys
from collections.abc import Callable

CHANGED = 3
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
    here and opened what is theirs."""

    def __init__(self) -> None:
        self.changed = False

    def empty(self, directory: str) -> None:
        """Delete what is below the directory, the deepest first, and stay where this was called
        from. It moves with `chdir`, one level at a time: a path to the bottom of a deep tree would
        be longer than the kernel takes, and so would the list of open directories."""
        if not self._enter(directory):
            return
        names: list[str] = []
        waiting = [self._sweep()]
        while waiting:
            if not waiting[-1]:
                waiting.pop()
                os.chdir("..")
                if names:
                    self._try(lambda: os.rmdir(names[-1]))
                    names.pop()
            elif self._enter(name := waiting[-1].pop()):
                names.append(name)
                waiting.append(self._sweep())
            else:
                self._try(lambda name=name: os.rmdir(name))

    def _enter(self, name: str) -> bool:
        """Go into a directory. One that is this account's is opened to the team first: an ACL on it
        could shut a teammate out of what is theirs in there, whatever its mode says."""
        try:
            descriptor = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return False
        here = f"/proc/self/fd/{descriptor}"
        try:
            if os.fstat(descriptor).st_uid == os.getuid():
                for attribute in set(ACLS).intersection(os.listxattr(here)):
                    os.removexattr(here, attribute)
                    self.changed = True
                if stat.S_IMODE(os.fstat(descriptor).st_mode) != 0o770:
                    os.chmod(here, 0o770)  # noqa: S103 - below the team's directory
                    self.changed = True
            os.fchdir(descriptor)
        except OSError:
            return False
        finally:
            os.close(descriptor)
        return True

    def _sweep(self) -> list[str]:
        """Delete everything in this directory but directories, and name those."""
        directories: list[str] = []
        try:
            with os.scandir(".") as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(entry.name)
                    else:
                        self._try(lambda name=entry.name: os.unlink(name))
        except OSError:
            pass  # a teammate's, closed
        return directories

    def _try(self, removal: Callable[[], None]) -> None:
        try:
            removal()
        except OSError:
            return
        self.changed = True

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
                        self.changed = True


def clean(homes: list[str]) -> int:
    cleaner = Cleaner()
    for home in homes:
        os.chdir("/")
        cleaner.empty(home)
    cleaner.remove_ipc()
    return CHANGED if cleaner.changed else 0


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
