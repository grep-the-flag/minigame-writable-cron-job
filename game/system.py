"""Everything the game does to the machine, behind one interface: files, the account database, the
commands it runs and what it reads of `/proc`.

In-container root holds `CHOWN`, `SETUID`, `SETGID` and `SYS_CHROOT` and nothing else (SDK contract
§4.1), so it neither writes into an account's home nor signals an account's process. Whatever
touches those runs as the account — started as root, by `switch.py`, which changes the identity
itself: a child that became the account before its `exec` could be stopped by the account, and
`Popen` would wait for that `exec` for ever.
"""

import contextlib
import errno
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from game.limits import Limits

LIBEXEC = "/usr/local/libexec/game"
SWITCH = f"{LIBEXEC}/switch.py"
ACCOUNT = f"{LIBEXEC}/account.py"
INTERPRETER = (sys.executable, "-I", "-S")
ENVIRONMENT = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}

PIDS_MAX = ("/sys/fs/cgroup/pids.max", "/sys/fs/cgroup/pids/pids.max")

# A command as root: none of them waits for a player.
COMMAND_SECONDS = 10.0
# A command is not started with less left than this: one that has to be ended in its middle leaves
# half of what it does.
START_SECONDS = 0.5
# What is kept back of a helper's time to end it, should it hang.
ENDING_SECONDS = 2.5


class CommandFailed(Exception):
    """Names the command and what became of it — never what it was fed."""

    def __init__(self, command: str, outcome: str) -> None:
        super().__init__(f"{command}: {outcome}")


class StartFailed(CommandFailed):
    """The machine would not start another process."""


class LimitUnknown(Exception):
    """The container's process limit: without it no team can be given its share."""


@dataclass(frozen=True)
class Login:
    uid: int
    gid: int
    home: str
    shell: str


@dataclass(frozen=True)
class Process:
    pid: int
    parent: int
    uids: frozenset[int]  # real, effective, saved
    state: str
    threads: int
    title: str

    @property
    def dead(self) -> bool:
        """A zombie runs nothing and waits for its parent. A process whose main thread exited
        while others run reads as one too, and is told apart by its threads."""
        return self.state == "Z" and self.threads == 1


class System:
    def __init__(self, root: Path = Path("/")) -> None:
        self._root = root
        self._database = threading.Lock()
        self._reaper = threading.Lock()
        self.startable = True

    def path(self, name: str) -> Path:
        return self._root / name.lstrip("/")

    # --- files and directories in places only root may write to -------------------------------

    def write(self, name: str, data: bytes, mode: int, uid: int = 0, gid: int = 0) -> None:
        """Whole or not at all, and on the disk when this returns."""
        path, new = self.path(name), self._unfinished(name)
        self._put(new, data)
        self._settle(new, mode, uid, gid)
        self._rename(new, path)
        self._sync(path.parent)

    def _unfinished(self, name: str) -> Path:
        path = self.path(name)
        return path.with_name(f".{path.name}.new")

    def directory(self, name: str, mode: int, uid: int = 0, gid: int = 0) -> None:
        path = self.path(name)
        if not path.is_dir():
            self._mkdir(path)
        self._settle(path, mode, uid, gid)

    def settle(self, name: str, mode: int, uid: int = 0, gid: int = 0) -> None:
        self._settle(self.path(name), mode, uid, gid)

    def _settle(self, path: Path, mode: int, uid: int, gid: int) -> None:
        """Mode before owner: root changes the mode of nothing that is not its own."""
        owner = self._owner(path)
        if owner[0] == 0 and self._mode(path) != mode:
            self._chmod(path, mode)
        if owner != (uid, gid):
            self._chown(path, uid, gid)

    def mode(self, name: str) -> int:
        return self._mode(self.path(name))

    def exists(self, name: str) -> bool:
        return os.path.lexists(self.path(name))

    def remove(self, name: str) -> None:
        """The file, and what an interrupted `write` of it left."""
        for path in (self.path(name), self._unfinished(name)):
            with contextlib.suppress(FileNotFoundError):
                self._unlink(path)

    def move(self, old: str, new: str) -> None:
        self._rename(self.path(old), self.path(new))
        self._sync(self.path(new).parent)

    def remove_directory(self, name: str) -> bool:
        """Whether it is gone: one that still holds something stays."""
        try:
            self._rmdir(self.path(name))
        except FileNotFoundError:
            return True
        except OSError as error:
            if error.errno in (errno.ENOTEMPTY, errno.EEXIST):
                return False
            raise
        return True

    def _put(self, path: Path, data: bytes) -> None:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())

    def _mkdir(self, path: Path) -> None:
        path.mkdir(mode=0o700)

    def _owner(self, path: Path) -> tuple[int, int]:
        info = path.lstat()
        return info.st_uid, info.st_gid

    def _mode(self, path: Path) -> int:
        return stat.S_IMODE(path.lstat().st_mode)

    def _chown(self, path: Path, uid: int, gid: int) -> None:
        os.chown(path, uid, gid, follow_symlinks=False)

    def _chmod(self, path: Path, mode: int) -> None:
        path.chmod(mode)

    def _rename(self, old: Path, new: Path) -> None:
        old.replace(new)

    def _sync(self, directory: Path) -> None:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _unlink(self, path: Path) -> None:
        path.unlink()

    def _rmdir(self, path: Path) -> None:
        path.rmdir()

    # --- the account database -----------------------------------------------------------------

    def _entries(self, name: str) -> Iterator[list[str]]:
        for line in self.path(name).read_text().splitlines():
            yield line.split(":")

    def logins(self) -> dict[str, Login]:
        return {
            entry[0]: Login(int(entry[2]), int(entry[3]), entry[5], entry[6])
            for entry in self._entries("/etc/passwd")
        }

    def passwords(self) -> dict[str, str]:
        return {entry[0]: entry[1] for entry in self._entries("/etc/shadow")}

    def groups(self) -> dict[str, int]:
        return {entry[0]: int(entry[2]) for entry in self._entries("/etc/group")}

    def unlock_database(self) -> None:
        """At start, when nothing else runs: a tool that died with the container leaves its lock,
        and the number in it may be another process's by now."""
        for name in ("passwd", "shadow", "group", "gshadow"):
            self.remove(f"/etc/{name}.lock")

    def add_group(self, name: str, gid: int) -> None:
        self._change("/usr/sbin/groupadd", "--gid", str(gid), name)

    def remove_group(self, name: str, deadline: float | None = None) -> None:
        self._change("/usr/sbin/groupdel", name, deadline=deadline)

    def add_login(
        self, name: str, login: Login, password: str, deadline: float | None = None
    ) -> None:
        options = {
            "--uid": str(login.uid),
            "--gid": str(login.gid),
            "--home-dir": login.home,
            "--shell": login.shell,
            "--password": password,
        }
        arguments = [part for option in options.items() for part in option]
        self._change("/usr/sbin/useradd", "--no-create-home", *arguments, name, deadline=deadline)

    def lock_login(self, name: str, deadline: float | None = None) -> None:
        self._change("/usr/sbin/usermod", "--password", "!", name, deadline=deadline)

    def remove_login(self, name: str, deadline: float | None = None) -> None:
        self._change("/usr/sbin/userdel", name, deadline=deadline)

    def _change(self, *argv: str, deadline: float | None = None) -> None:
        with self._alone(self._database, argv[0], deadline):
            self.command(*argv, deadline=deadline)

    # --- commands -----------------------------------------------------------------------------

    def _start(self, *argv: str, data: bytes | None = None) -> subprocess.Popen[bytes]:
        try:
            process = subprocess.Popen(
                argv,
                env=ENVIRONMENT,
                cwd="/",
                stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as error:
            self.startable = False
            raise StartFailed(argv[0], type(error).__name__) from None
        self.startable = True
        if process.stdin is not None:
            # What a helper is fed is far below what a pipe holds, so this never waits for it.
            with contextlib.suppress(BrokenPipeError), process.stdin as pipe:
                pipe.write(data or b"")
        return process

    def command(self, *argv: str, deadline: float | None = None) -> None:
        """Run it to its end. With a deadline, no longer than that."""
        left = _left(argv[0], deadline)
        process = self._start(*argv)
        try:
            status = process.wait(left)
        except subprocess.TimeoutExpired:
            process.kill()
            raise CommandFailed(argv[0], "timed out") from None
        if status != 0:
            raise CommandFailed(argv[0], f"exit status {status}")

    @contextlib.contextmanager
    def _alone(self, lock: threading.Lock, what: str, deadline: float | None) -> Generator[None]:
        if not lock.acquire(timeout=-1 if deadline is None else _left(what, deadline)):
            raise CommandFailed(what, "out of time")
        try:
            yield
        finally:
            lock.release()

    def service(self, *argv: str) -> subprocess.Popen[bytes]:
        """A daemon of this container: it logs where the server does."""
        return subprocess.Popen(argv, env=ENVIRONMENT, cwd="/", stdin=subprocess.DEVNULL)

    def as_account(
        self,
        uid: int,
        gid: int,
        limits: Limits,
        *arguments: str,
        deadline: float,
        data: bytes | None = None,
    ) -> int:
        """Run `account.py` as the account; its exit status. Once it runs, the account's other
        processes can stop, end and trace it: it holds the account's limits, gets nothing the
        account may not have, and its word decides nothing about another team. One that hangs is
        ended before the deadline."""
        name = f"account.py {arguments[0]}"
        left = _left(name, deadline - ENDING_SECONDS)
        process = self._start(
            *INTERPRETER,
            SWITCH,
            "run",
            *map(str, (uid, gid, limits.processes, limits.blocks)),
            *INTERPRETER,
            ACCOUNT,
            *arguments,
            data=data,
        )
        try:
            return process.wait(left)
        except subprocess.TimeoutExpired:
            pass
        for _ in range(3):
            self.reap([uid], deadline)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(ENDING_SECONDS / 5)
                raise CommandFailed(name, "timed out")
        raise CommandFailed(name, "timed out and could not be ended")

    def reap(self, uids: Iterable[int], deadline: float | None = None) -> None:
        """End every process of these accounts. One reaper at a time: two would end each other
        (`switch.py`)."""
        with self._alone(self._reaper, "reap", deadline):
            self.command(*INTERPRETER, SWITCH, "reap", *map(str, uids), deadline=deadline)

    # --- what runs here -----------------------------------------------------------------------

    def processes(self) -> list[Process]:
        """Every process. One that ends while this looks is left out; anything else that cannot be
        read is an error, never "nothing there"."""
        found: list[Process] = []
        for name in os.listdir(self.path("/proc")):
            if not name.isascii() or not name.isdigit():
                continue
            try:
                status = self.path(f"/proc/{name}/status").read_bytes()
                title = self.path(f"/proc/{name}/cmdline").read_bytes()
            except FileNotFoundError, ProcessLookupError:
                continue
            fields = dict(line.split(b":", 1) for line in status.splitlines() if b":" in line)
            found.append(
                Process(
                    pid=int(name),
                    parent=int(fields[b"PPid"]),
                    uids=frozenset(map(int, fields[b"Uid"].split()[:3])),
                    state=fields[b"State"].split()[0].decode("ascii"),
                    threads=int(fields[b"Threads"]),
                    title=title.replace(b"\0", b" ").decode("utf-8", "replace").strip(),
                )
            )
        return found

    def end(self, pid: int) -> None:
        """End a process of root's. One that has become an account's meanwhile is the reaper's."""
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)

    def holds_ipc(self, uid: int) -> bool:
        """Whether System V shared memory, a semaphore or a queue of the account is left."""
        for kind in ("shm", "sem", "msg"):
            lines = self.path(f"/proc/sysvipc/{kind}").read_text().splitlines()
            columns = lines[0].split()
            for line in lines[1:]:
                entry = dict(zip(columns, line.split(), strict=True))
                if str(uid) in (entry["uid"], entry["cuid"]):
                    return True
        return False

    def pids_max(self) -> int | None:
        """The process limit the container runs under, from cgroup v2 or else v1; `None` where it
        has none."""
        for name in PIDS_MAX:
            try:
                value = self.path(name).read_bytes().strip()
            except FileNotFoundError:
                continue
            except OSError as error:
                raise LimitUnknown(f"{name}: {type(error).__name__}") from None
            if value == b"max":
                return None
            if not value.isdigit():
                raise LimitUnknown(f"{name}: neither a number nor max")
            return int(value)
        raise LimitUnknown(f"neither {' nor '.join(PIDS_MAX)} is there")

    def listens(self, port: int) -> bool:
        """Whether the port is listened on, on every address and in every family there is."""
        wanted = [("tcp", "00000000"), ("tcp6", "0" * 32)]
        for table, address in wanted:
            path = self.path(f"/proc/net/{table}")
            if not path.exists():
                continue
            rows = [line.split() for line in path.read_text().splitlines()[1:]]
            if not any(row[1] == f"{address}:{port:04X}" and row[3] == "0A" for row in rows):
                return False
        return True


def _left(what: str, deadline: float | None) -> float:
    """How long a command may take, if there is time to start it at all."""
    if deadline is None:
        return COMMAND_SECONDS
    left = min(deadline - time.monotonic(), COMMAND_SECONDS)
    if left < START_SECONDS:
        raise CommandFailed(what, "out of time")
    return left
