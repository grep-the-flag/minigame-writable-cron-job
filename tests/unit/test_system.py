"""The real `System`, as far as an ordinary user's machine allows: its commands are real processes,
its `/proc` is a directory the test wrote. What needs root is the image tests'."""

import os
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from game import system as module
from game.limits import Limits
from game.system import CommandFailed, LimitUnknown, Login, Process, StartFailed, System

SHARE = Limits(8, 2, 4)


@pytest.fixture
def system(tmp_path: Path) -> System:
    for name in ("etc", "proc/net", "proc/sysvipc", "sys/fs/cgroup"):
        tmp_path.joinpath(name).mkdir(parents=True)
    return System(tmp_path)


# --- files ---------------------------------------------------------------------------------------


@pytest.fixture
def mine(system: System, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, int]]:
    """Files belong to whoever runs the tests; an owner is written down instead of set."""
    owners: list[tuple[str, int, int]] = []

    def owner(path: Path) -> tuple[int, int]:
        path.lstat()
        return 0, 0

    def chown(path: Path, uid: int, gid: int) -> None:
        owners.append((path.name, uid, gid))

    monkeypatch.setattr(system, "_owner", owner)
    monkeypatch.setattr(system, "_chown", chown)
    return owners


def test_a_file_appears_whole_with_its_mode_and_owner(
    system: System, mine: list[tuple[str, int, int]]
) -> None:
    system.write("/etc/file", b"one", 0o640, 5, 6)
    system.write("/etc/file", b"two", 0o440, 5, 6)
    path = system.path("/etc/file")
    assert path.read_bytes() == b"two"
    assert system.mode("/etc/file") == 0o440
    assert mine == [(".file.new", 5, 6)] * 2
    assert os.listdir(path.parent) == ["file"]


def test_a_write_replaces_what_is_there_and_never_writes_into_it(
    system: System, mine: list[tuple[str, int, int]], tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.write_text("untouched")
    for name in ("file", ".file.new"):
        system.path(f"/etc/{name}").symlink_to(outside)
    system.write("/etc/file", b"new", 0o600)
    assert outside.read_text() == "untouched"
    assert not system.path("/etc/file").is_symlink()


def test_a_directory_is_made_once_and_settled_every_time(
    system: System, mine: list[tuple[str, int, int]]
) -> None:
    system.directory("/etc/d", 0o710, gid=7)
    system.path("/etc/d").chmod(0o777)
    system.directory("/etc/d", 0o710, gid=7)
    assert system.mode("/etc/d") == 0o710
    assert mine == [("d", 0, 7)] * 2


def test_removing_takes_what_an_interrupted_write_left_along(system: System) -> None:
    for name in ("file", ".file.new"):
        system.path(f"/etc/{name}").write_text("x")
    system.remove("/etc/file")
    system.remove("/etc/file")
    assert os.listdir(system.path("/etc")) == []


def test_a_directory_goes_only_when_it_is_empty(system: System) -> None:
    system.path("/etc/d/e").mkdir(parents=True)
    assert not system.remove_directory("/etc/d")
    assert system.remove_directory("/etc/d/e")
    assert system.remove_directory("/etc/d")
    assert system.remove_directory("/etc/d")
    system.path("/etc/f").write_text("")
    with pytest.raises(NotADirectoryError):
        system.remove_directory("/etc/f")


# --- the account database ------------------------------------------------------------------------


def test_the_database_is_read_from_its_files(system: System) -> None:
    system.path("/etc/passwd").write_text("a:x:1:2:name:/home/a:/bin/sh\nb:x:3:4::/:\n")
    system.path("/etc/shadow").write_text("a:*::0:::::\nb:!::0:::::\n")
    system.path("/etc/group").write_text("g:x:2:a,b\n")
    assert system.logins() == {"a": Login(1, 2, "/home/a", "/bin/sh"), "b": Login(3, 4, "/", "")}
    assert system.passwords() == {"a": "*", "b": "!"}
    assert system.groups() == {"g": 2}


# --- commands ------------------------------------------------------------------------------------


def shell(line: str) -> tuple[str, ...]:
    return ("/bin/sh", "-c", line)


def test_a_command_starts_clean(
    system: System, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LEAK", "1")
    out = tmp_path / "out"
    with open(tmp_path / "held", "w") as held:
        os.set_inheritable(held.fileno(), True)
        script = f"env > {out}; pwd >> {out}; (: >&{held.fileno()}) && echo held >> {out}; exit 0"
        system.command(*shell(script))
    said = out.read_text().splitlines()
    assert not [line for line in said if line.startswith("LEAK=")]
    assert "PATH=/usr/sbin:/usr/bin:/sbin:/bin" in said
    assert "/" in said
    assert "held" not in said


def test_a_command_that_fails_says_its_name_and_status_alone(system: System) -> None:
    with pytest.raises(CommandFailed) as failed:
        system.command(*shell("echo SECRET; echo SECRET >&2; exit 9"))
    assert str(failed.value) == "/bin/sh: exit status 9"


def test_a_command_that_hangs_is_ended(system: System, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "COMMAND_SECONDS", 0.2)
    with pytest.raises(CommandFailed, match="timed out"):
        system.command(*shell("exec sleep 60"))


def test_what_cannot_be_started_is_told_apart_until_something_starts(system: System) -> None:
    assert system.startable
    with pytest.raises(StartFailed):
        system.command("/nonexistent")
    assert not system.startable
    system.command("/usr/bin/true")
    assert system.startable


def test_a_command_takes_no_longer_than_its_deadline(system: System) -> None:
    began = time.monotonic()
    with pytest.raises(CommandFailed, match="timed out"):
        system.command(*shell("exec sleep 60"), deadline=began + 0.8)
    assert 0.7 < time.monotonic() - began < 1.5


def test_nothing_is_started_that_would_have_to_be_ended_in_its_middle(
    system: System, tmp_path: Path
) -> None:
    for start in (system.command, system._change):  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(CommandFailed, match="out of time"):
            start(*shell(f"touch {tmp_path}/started"), deadline=time.monotonic() + 0.3)
    assert not tmp_path.joinpath("started").exists()


def test_the_wait_for_another_command_counts(system: System) -> None:
    holder = threading.Thread(
        target=system._change,  # pyright: ignore[reportPrivateUsage]
        args=shell("exec sleep 2"),
    )
    holder.start()
    time.sleep(0.2)
    began = time.monotonic()
    with pytest.raises(CommandFailed, match="out of time"):
        system.lock_login("somebody", deadline=began + 0.7)
    assert time.monotonic() - began < 1.2
    holder.join()


def test_a_service_is_left_running(system: System) -> None:
    service = system.service(*shell("exec sleep 60"))
    assert service.poll() is None
    service.kill()
    service.wait()


# --- helpers -------------------------------------------------------------------------------------

Switch = Callable[[str], Path]


def within(seconds: float) -> float:
    """A deadline that leaves a helper this long, and the time to end it."""
    return time.monotonic() + seconds + module.ENDING_SECONDS


@pytest.fixture
def switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Switch:
    """Stands in for `switch.py`: notes its arguments, runs the helper without changing who it is,
    and `reap` does what the test says."""

    def make(reap: str) -> Path:
        calls = tmp_path / "calls"
        script = tmp_path / "switch.py"
        script.write_text(
            "import os, signal, sys\n"
            f"print(*sys.argv[1:], file=open({str(calls)!r}, 'a'))\n"
            "if sys.argv[1] == 'reap':\n"
            f"    {reap}\n"
            "else:\n"
            f"    open({str(tmp_path / 'pid')!r}, 'w').write(str(os.getpid()))\n"
            "    os.execv(sys.argv[6], sys.argv[6:])\n"
        )
        helper = tmp_path / "account.py"
        data = str(tmp_path / "data")
        helper.write_text(
            "import sys, time\n"
            "if sys.argv[1] == 'hang': time.sleep(60)\n"
            "if sys.argv[1] == 'early': sys.stdin.close()\n"
            f"if sys.argv[1] == 'read': open({data!r}, 'w').write(sys.stdin.read())\n"
            "sys.exit(int(sys.argv[2]))\n"
        )
        monkeypatch.setattr(module, "SWITCH", str(script))
        monkeypatch.setattr(module, "ACCOUNT", str(helper))
        return calls

    return make


def test_a_helper_is_started_through_the_switch_and_its_status_returned(
    system: System, switch: Switch, tmp_path: Path
) -> None:
    calls = switch("pass")
    assert (
        system.as_account(20001, 20000, SHARE, "read", "3", deadline=within(5), data=b"flag") == 3
    )
    assert tmp_path.joinpath("data").read_text() == "flag"
    said = calls.read_text().split()
    assert said[:5] == ["run", "20001", "20000", "8", "4"]
    assert "flag" not in said


def test_no_child_of_the_servers_becomes_an_account_before_it_runs_a_program(
    system: System, switch: Switch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The account could stop such a child, and `Popen` would wait for it without an end. It hangs
    every time where the account gets a processor to itself and almost never where it does not, so
    this looks at how the children are started."""
    switch("pass")
    changing = {"user", "group", "extra_groups", "preexec_fn"}
    real: Any = subprocess.Popen
    started: list[set[str]] = []

    def noted(argv: Any, **options: Any) -> Any:
        started.append(changing & options.keys())
        return real(argv, **{name: options[name] for name in options.keys() - changing})

    monkeypatch.setattr(subprocess, "Popen", noted)
    system.command("/usr/bin/true")
    system.reap([20001])
    system.as_account(20001, 20000, SHARE, "quick", "0", deadline=within(5))
    system.service("/usr/bin/true").wait()
    assert started == [set()] * 4


def test_a_helper_that_does_not_read_is_no_error(system: System, switch: Switch) -> None:
    switch("pass")
    assert system.as_account(20001, 20000, SHARE, "early", "0", deadline=within(5), data=b"x") == 0


def test_a_helper_that_hangs_is_ended_by_the_reaper(
    system: System, switch: Switch, tmp_path: Path
) -> None:
    calls = switch(f"os.kill(int(open({str(tmp_path / 'pid')!r}).read()), signal.SIGKILL)")
    began = time.monotonic()
    with pytest.raises(CommandFailed, match=r"account.py hang: timed out$"):
        system.as_account(20001, 20000, SHARE, "hang", "0", deadline=within(0.8))
    assert time.monotonic() - began < 0.8 + module.ENDING_SECONDS
    assert calls.read_text().splitlines()[1:] == ["reap 20001"]


def test_a_helper_nobody_can_end_fails_after_three_tries(
    system: System, switch: Switch, tmp_path: Path
) -> None:
    calls = switch("pass")
    with pytest.raises(CommandFailed, match="could not be ended"):
        system.as_account(20001, 20000, SHARE, "hang", "0", deadline=within(0.8))
    assert calls.read_text().splitlines()[1:] == ["reap 20001"] * 3
    os.kill(int(tmp_path.joinpath("pid").read_text()), 9)


def test_two_reapers_never_run_at_once(system: System, switch: Switch, tmp_path: Path) -> None:
    lock = tmp_path / "running"
    switch(f"import time; os.mkdir({str(lock)!r}); time.sleep(0.1); os.rmdir({str(lock)!r})")
    failed: list[CommandFailed] = []

    def reap() -> None:
        try:
            system.reap([20001, 20002])
        except CommandFailed as error:
            failed.append(error)

    threads = [threading.Thread(target=reap) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert failed == []


# --- /proc ---------------------------------------------------------------------------------------

STATUS = """Name:\t{name}
State:\t{state} (whatever)
Pid:\t{pid}
PPid:\t{parent}
Uid:\t{uids}
Threads:\t{threads}
"""


def add(
    system: System,
    pid: int,
    uids: str = "0\t0\t0\t0",
    state: str = "S",
    threads: int = 1,
    title: bytes = b"a\0b\0",
    parent: int = 1,
) -> Path:
    place = system.path(f"/proc/{pid}")
    place.mkdir()
    place.joinpath("status").write_text(
        STATUS.format(name="x", state=state, pid=pid, parent=parent, uids=uids, threads=threads)
    )
    place.joinpath("cmdline").write_bytes(title)
    return place


def test_processes_are_read_with_every_id_they_can_act_by(system: System) -> None:
    add(system, 7, "1\t2\t3\t4", "Z", 2, b"sshd-session: p-a [priv]\0\0\0", 6)
    system.path("/proc/self").mkdir()
    assert system.processes() == [
        Process(7, 6, frozenset({1, 2, 3}), "Z", 2, "sshd-session: p-a [priv]")
    ]


@pytest.mark.parametrize(
    ("state", "threads", "dead"),
    [("Z", 1, True), ("Z", 2, False), ("S", 1, False), ("D", 1, False)],
)
def test_only_a_whole_zombie_is_dead(system: System, state: str, threads: int, dead: bool) -> None:
    add(system, 7, state=state, threads=threads)
    (process,) = system.processes()
    assert process.dead is dead


def test_a_process_that_ends_meanwhile_is_left_out(system: System) -> None:
    add(system, 7).joinpath("cmdline").unlink()
    system.path("/proc/8").mkdir()
    add(system, 9)
    assert [process.pid for process in system.processes()] == [9]


def test_what_cannot_be_read_is_never_nothing(system: System) -> None:
    place = add(system, 7)
    place.joinpath("status").write_text("Name:\tx\n")
    with pytest.raises(KeyError):
        system.processes()
    place.joinpath("status").unlink()
    place.joinpath("status").mkdir()
    with pytest.raises(OSError, match="status"):
        system.processes()
    missing = System(system.path("/nowhere"))
    with pytest.raises(FileNotFoundError):
        missing.processes()


def test_a_process_is_ended_and_one_that_is_gone_is_no_error(system: System) -> None:
    child = subprocess.Popen(["/bin/sleep", "60"])
    system.end(child.pid)
    assert child.wait() == -9
    system.end(child.pid)
    if os.getuid() != 0:
        system.end(1)  # somebody else's


SHM = (
    "       key      shmid perms                  size  cpid  lpid nattch   uid   gid  cuid  cgid\n"
)
QUEUE = "       key      msqid perms      cbytes       qnum lspid lrpid   uid   gid  cuid  cgid\n"


def test_whose_shared_memory_is_left(system: System) -> None:
    def tables(shm: str = "", sem: str = "", msg: str = "") -> None:
        system.path("/proc/sysvipc/shm").write_text(SHM + shm)
        system.path("/proc/sysvipc/sem").write_text(
            "key semid perms nsems uid gid cuid cgid\n" + sem
        )
        system.path("/proc/sysvipc/msg").write_text(QUEUE + msg)

    tables()
    assert not system.holds_ipc(20001)
    tables(shm="0 0 600 4096 20001 0 0 20002 20000 20002 20000\n")
    assert system.holds_ipc(20002)
    assert not system.holds_ipc(20001), "a process id is no owner"
    tables(sem="0 0 600 1 20005 20000 20001 20000\n")
    assert system.holds_ipc(20001), "who made it may remove it"
    tables(msg="0 0 600 0 0 0 0 20001 20000 20001 20000\n")
    assert system.holds_ipc(20001)
    system.path("/proc/sysvipc/msg").unlink()
    with pytest.raises(FileNotFoundError):
        system.holds_ipc(1)


V2, V1 = "/sys/fs/cgroup/pids.max", "/sys/fs/cgroup/pids/pids.max"


def limit_file(system: System, name: str, text: str) -> None:
    system.path(name).parent.mkdir(exist_ok=True)
    system.path(name).write_text(text)


@pytest.mark.parametrize("name", [V2, V1])
@pytest.mark.parametrize(("text", "value"), [("1024\n", 1024), ("max\n", None)])
def test_the_process_limit_is_read_in_either_layout(
    system: System, name: str, text: str, value: int | None
) -> None:
    limit_file(system, name, text)
    assert system.pids_max() == value


def test_the_newer_layout_goes_first(system: System) -> None:
    limit_file(system, V2, "100\n")
    limit_file(system, V1, "200\n")
    assert system.pids_max() == 100


def test_a_process_limit_that_is_nowhere_is_told(system: System) -> None:
    with pytest.raises(LimitUnknown, match=f"{V2}.*{V1}"):
        system.pids_max()


@pytest.mark.parametrize("name", [V2, V1])
def test_a_process_limit_that_cannot_be_read_is_told(system: System, name: str) -> None:
    system.path(name).mkdir(parents=True)  # nobody reads a directory, root neither
    with pytest.raises(LimitUnknown, match=f"{name}: IsADirectoryError"):
        system.pids_max()


@pytest.mark.parametrize("text", ["", "junk", "-1", "10.5", "10 20", "MAX", "\u0661"])
def test_a_process_limit_that_is_no_number_is_told(system: System, text: str) -> None:
    limit_file(system, V2, text)
    limit_file(system, V1, "1024\n")
    with pytest.raises(LimitUnknown, match=f"{V2}: neither a number nor max"):
        system.pids_max()


HEAD = "  sl  local_address rem_address   st\n"


def row(address: str, state: str = "0A") -> str:
    return f"   0: {address} 00000000:0000 {state} 00000000:00000000\n"


def test_listening_means_every_address_of_both_families(system: System) -> None:
    four, six = system.path("/proc/net/tcp"), system.path("/proc/net/tcp6")
    everywhere = row("00000000:0016"), row(f"{'0' * 32}:0016")
    four.write_text(HEAD + everywhere[0])
    assert system.listens(22), "a machine without IPv6 has no second table"
    six.write_text(HEAD)
    assert not system.listens(22)
    six.write_text(HEAD + everywhere[1])
    assert system.listens(22)
    assert not system.listens(23)
    for other in (row("0100007F:0016"), row("00000000:0016", "06"), row("00000000:0017")):
        four.write_text(HEAD + other)
        assert not system.listens(22)
