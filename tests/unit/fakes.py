"""A machine for the unit tests: real files under a temporary root, and owners, accounts, processes
and helpers kept beside them. Every single operation can be the last one before a crash, the halves
of a command that writes two files included."""

import shutil
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from game.limits import Limits
from game.system import CommandFailed, Process, StartFailed, System


class Crash(BaseException):
    """The container stopped here. Nothing in the game catches it."""


@dataclass
class Helper:
    uid: int
    limits: Limits
    arguments: tuple[str, ...]
    data: bytes | None


@dataclass
class Faults:
    """What goes wrong with commands: by the name of the command, or of the helper's action."""

    fail: set[str] = field(default_factory=set[str])
    unstartable: bool = False


class FakeSystem(System):
    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.owners: dict[str, tuple[int, int]] = {}
        self.running: list[Process] = []
        self.immortal: set[int] = set()
        self.ipc: set[int] = set()
        self.helpers: list[Helper] = []
        self.log: list[str] = []
        self.faults = Faults()
        self.before: Callable[[str], None] = lambda operation: None
        self.pids: int | None = 1024
        self._left: int | None = None
        self._tick_lock = threading.Lock()
        if not root.joinpath("etc").exists():
            for name in (
                "etc/ssh",
                "var/lib",
                "home",
                "opt/maintenance",
                "usr/local/libexec/game",
                "dev/shm",
                "dev/mqueue",
            ):
                root.joinpath(name).mkdir(parents=True)
            root.joinpath("etc/passwd").write_text("root:x:0:0:root:/root:/bin/sh\n")
            root.joinpath("etc/shadow").write_text("root:*::0:::::\n")
            root.joinpath("etc/group").write_text("root:x:0:\ngamekeys:x:990:gamekeys\n")
            root.joinpath("usr/local/libexec/game/maintenance.sh").write_text("#!/bin/sh\n")

    def restarted(self) -> FakeSystem:
        """The same disk after the container stopped: no process is left."""
        after = FakeSystem(self._root)
        after.owners = self.owners
        after.pids = self.pids
        return after

    # --- crashing --------------------------------------------------------------------------

    def crash_after(self, operations: int | None) -> None:
        """The next `operations - 1` operations happen; nothing after them does."""
        self._left = operations

    def tick(self, operation: str) -> None:
        self.before(operation)
        with self._tick_lock:
            if self._left is not None:
                self._left -= 1
                if self._left <= 0:
                    self._left = 0
                    raise Crash(operation)
            self.log.append(operation)

    # --- files -----------------------------------------------------------------------------

    def _put(self, path: Path, data: bytes) -> None:
        self.tick(f"put half {path.name}")
        path.unlink(missing_ok=True)
        path.write_bytes(data[: len(data) // 2])
        path.chmod(0o600)
        self.owners[str(path)] = (0, 0)
        self.tick(f"put {path.name}")
        path.write_bytes(data)

    def _mkdir(self, path: Path) -> None:
        self.tick(f"mkdir {path.name}")
        super()._mkdir(path)
        self.owners[str(path)] = (0, 0)

    def _owner(self, path: Path) -> tuple[int, int]:
        path.lstat()
        return self.owners.get(str(path), (0, 0))

    def _chown(self, path: Path, uid: int, gid: int) -> None:
        self.tick(f"chown {path.name}")
        self.owners[str(path)] = (uid, gid)

    def _chmod(self, path: Path, mode: int) -> None:
        assert self._owner(path)[0] == 0, "root cannot change the mode of what is not its own"
        self.tick(f"chmod {path.name}")
        super()._chmod(path, mode)

    def _rename(self, old: Path, new: Path) -> None:
        self.tick(f"rename {new.name}")
        super()._rename(old, new)
        self.owners[str(new)] = self.owners.pop(str(old), (0, 0))

    def _sync(self, directory: Path) -> None:
        self.tick(f"sync {directory.name}")

    def _unlink(self, path: Path) -> None:
        path.lstat()
        self.tick(f"unlink {path.name}")
        super()._unlink(path)
        self.owners.pop(str(path), None)

    def _rmdir(self, path: Path) -> None:
        self.tick(f"rmdir {path.name}")
        super()._rmdir(path)
        self.owners.pop(str(path), None)

    # --- the account database ----------------------------------------------------------------

    def _line(self, file: str, name: str, line: str | None) -> None:
        """Set or (with `None`) remove the line of `name`."""
        self.tick(f"{file} {name}")
        path = self.path(f"/etc/{file}")
        kept = [old for old in path.read_text().splitlines() if old.split(":")[0] != name]
        new = path.with_name(f"{file}+")  # as the tools do it: readers see the old or the new
        new.write_text("".join(f"{entry}\n" for entry in [*kept, *([line] if line else [])]))
        new.replace(path)

    def _run(self, name: str) -> None:
        if self.faults.unstartable:
            self.startable = False
            raise StartFailed(name, "EAGAIN")
        self.startable = True
        self.tick(f"start {name}")
        if name in self.faults.fail:
            raise CommandFailed(name, "exit status 1")

    def command(self, *argv: str) -> None:
        program, name = argv[0].rsplit("/")[-1], argv[-1]
        self._run(program)
        options = dict(zip(argv[1:-1:2], argv[2:-1:2], strict=False))
        match program:
            case "groupadd":
                assert name not in self.groups()
                assert int(options["--gid"]) not in self.groups().values()
                self._line("group", name, f"{name}:x:{options['--gid']}:")
            case "groupdel":
                assert self.groups()[name] not in {login.gid for login in self.logins().values()}
                self._line("group", name, None)
            case "useradd":
                assert argv[1] == "--no-create-home"
                options = dict(zip(argv[2:-1:2], argv[3:-1:2], strict=True))
                uid, gid = int(options["--uid"]), int(options["--gid"])
                assert name not in self.logins()
                assert uid not in {other.uid for other in self.logins().values()}
                assert gid in self.groups().values()
                home, shell = options["--home-dir"], options["--shell"]
                self._line("passwd", name, f"{name}:x:{uid}:{gid}::{home}:{shell}")
                self._line("shadow", name, f"{name}:{options['--password']}::0:::::")
            case "usermod":
                if name not in self.logins():
                    raise CommandFailed(program, "exit status 6")
                self._line("shadow", name, f"{name}:{options['--password']}::0:::::")
            case "userdel":
                assert name in self.logins()
                self._line("passwd", name, None)
                self._line("shadow", name, None)
            case "ssh-keygen":
                Path(name).write_text("key")
            case _:
                assert program == "true"

    # --- helpers and processes -----------------------------------------------------------------

    def as_account(
        self,
        uid: int,
        gid: int,
        limits: Limits,
        *arguments: str,
        seconds: float,
        data: bytes | None = None,
    ) -> int:
        self._run(f"helper {arguments[0]}")
        self.helpers.append(Helper(uid, limits, arguments, data))
        if seconds <= 0:
            raise CommandFailed(f"account.py {arguments[0]}", "timed out")
        match arguments:
            case ("mode", mode, name):
                assert self._owner(self.path(name))[0] == uid
                self.path(name).chmod(int(mode, 8))
                return 0
            case ("flag", home):
                assert self._owner(self.path(home)) == (uid, gid)
                self.path(home).joinpath("flag").write_bytes(data or b"")
                return 0
            case ("clean", *homes):
                before = self.ipc.copy()
                self.ipc.discard(uid)
                changed = before != self.ipc
                for name in homes:
                    home = self.path(name)
                    if home.is_dir() and self._owner(home)[0] == uid:
                        for entry in home.iterdir():
                            self.tick(f"clean {entry.name}")
                            shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
                            changed = True
                return 3 if changed else 0
            case _:
                raise AssertionError(arguments)

    def reap(self, uids: Iterable[int]) -> None:
        self._run("reap")
        doomed = set(uids)
        self.running = [
            p for p in self.running if not p.uids & doomed or p.dead or p.pid in self.immortal
        ]

    def processes(self) -> list[Process]:
        return list(self.running)

    def end(self, pid: int) -> None:
        self.tick(f"end {pid}")
        self.running = [p for p in self.running if p.pid != pid or pid in self.immortal]

    def holds_ipc(self, uid: int) -> bool:
        return uid in self.ipc

    def pids_max(self) -> int | None:
        return self.pids
