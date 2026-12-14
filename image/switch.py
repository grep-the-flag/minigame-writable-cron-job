"""Everything that stops being root starts here, as root.

    switch.py run <uid> <gid> <processes> <blocks> <program> [<argument> ...]
    switch.py reap <uid> ...
    switch.py jobs

An account can stop, end and — once it has run a program — trace every process that is wholly its
own. So nothing of root's ever waits for a child of its own that has become an account and not yet
run a program: `run` is a program of its own before it changes, and `jobs` waits for nobody.
"""

import contextlib
import errno
import os
import resource
import signal
import sys

# The game's ids (`game/records.py`).
IDS = range(20000, 60000)
# The account `reaper`: no process runs as it, and nobody logs in as it.
REAPER = 991

JOBS = "/var/lib/game-jobs"
GAMESHELL = "/usr/local/libexec/game/gameshell"
PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def check(*ids: int) -> None:
    if not all(number in IDS for number in ids):
        sys.exit("not an id of the game's")


def run(
    uid: int,
    gid: int,
    processes: int,
    blocks: int,
    program: list[str],
    home: str | None = None,
) -> None:
    """Become the account and run the program, with the account's limits from the first moment: the
    account may take it over as soon as it runs. The kernel looks at the limit before it counts the
    newcomer, so an account at its limit gets this one process more, and the next is refused its
    program."""
    check(uid, gid)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NPROC, (processes, processes))
    resource.setrlimit(resource.RLIMIT_FSIZE, (blocks * 512, blocks * 512))
    for ignored in (signal.SIGPIPE, signal.SIGXFSZ):  # by this interpreter, and then by the program
        signal.signal(ignored, signal.SIG_DFL)
    os.umask(0o077)
    _close_inherited()
    os.setgroups([])
    os.setresgid(gid, gid, gid)
    os.setresuid(uid, uid, uid)
    os.chdir(home or "/")
    os.execve(program[0], program, _environment(home) if home else {})  # noqa: S606


def _close_inherited() -> None:
    """Every descriptor but the first three. The ones that are open, not every number there could
    be: that is a million calls in a container."""
    for name in os.listdir("/proc/self/fd"):
        if int(name) > 2:
            with contextlib.suppress(OSError):  # the one the listing itself was read from
                os.close(int(name))


def _environment(home: str) -> dict[str, str]:
    """What cron gives a job."""
    name = home.rpartition("/")[2]
    return {"HOME": home, "LOGNAME": name, "USER": name, "SHELL": "/bin/sh", "PATH": PATH}


def reap(uids: list[int]) -> None:
    """End every process of these accounts, with one call for each that nothing of theirs can
    prevent.

    The kernel lets a process signal another when the sender's real or effective id is the target's
    real or saved one. The child below acts with the account's id and is somebody else by the other
    two: it reaches every process of the account and nothing of anybody else's, and no process of
    the account can signal or trace it. Two of these at once would end each other, so this waits for
    one before it starts the next, and the server runs one `reap` at a time."""
    check(*uids)
    failed = False
    for uid in uids:
        child = os.fork()
        if child == 0:
            status = 1
            try:
                os.setgroups([])
                os.setresgid(REAPER, REAPER, REAPER)
                os.setresuid(REAPER, uid, REAPER)
                os.kill(-1, signal.SIGKILL)
                status = 0
            finally:
                os._exit(status)
        failed |= os.waitpid(child, 0)[1] != 0
    sys.exit(failed)


def jobs() -> None:
    """Start every team's job: what cron runs each minute.

    Not cron itself: busybox `crond` starts a user's job in a child that shares its memory, becomes
    the user and only then runs the program, while `crond` stands still. A team whose service
    account stopped that child would stop every other team's jobs with it."""
    for name in sorted(os.listdir(JOBS)):
        if name.startswith("."):
            continue  # being written
        try:
            with open(f"{JOBS}/{name}") as file:
                *numbers, team = file.read().split()
            uid, gid, processes, blocks = map(int, numbers)
        except OSError, ValueError:
            continue  # being removed
        try:
            child = os.fork()
        except OSError as error:
            # No process to be had just now. The next team may get one, and this one in a minute.
            reason = errno.errorcode.get(error.errno or 0, "unknown")
            print(f"no process for the job of {name}: {reason}", file=sys.stderr)
            continue
        if child == 0:
            try:
                _job(uid, gid, processes, blocks, team)
            finally:
                os._exit(127)


def _job(uid: int, gid: int, processes: int, blocks: int, team: str) -> None:
    os.setsid()
    nothing = os.open("/dev/null", os.O_RDWR)
    for descriptor in range(3):
        os.dup2(nothing, descriptor)
    place = f"/opt/maintenance/{team}/maintenance"
    line = f"exec /bin/sh {place}.sh >> {place}.log 2>&1"
    home = f"/home/{team}/svc-{team}"
    run(uid, gid, processes, blocks, [GAMESHELL, "-c", line], home)


def main(command: str, *arguments: str) -> None:
    match command:
        case "run":
            uid, gid, processes, blocks = map(int, arguments[:4])
            run(uid, gid, processes, blocks, list(arguments[4:]))
        case "reap":
            reap([int(uid) for uid in arguments])
        case "jobs":
            jobs()
        case _:
            sys.exit("run, reap or jobs")


if __name__ == "__main__":
    main(*sys.argv[1:])
