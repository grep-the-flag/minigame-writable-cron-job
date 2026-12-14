"""A teardown ends everything a team has, whatever the team does against it."""

import re
import subprocess
import time
from collections.abc import Callable

import pytest

from tests.image.container import PYTHON, Container, Team, docker, until
from tests.image.test_play import write_script

Teams = Callable[..., Team]
SWITCH = "/usr/local/libexec/game/switch.py"


def uids(game: Container, team: Team) -> list[str]:
    return [game.ids(name).split(":")[0] for name in (*team.players, team.service)]


def background(game: Container, user: str, code: str) -> None:
    """A process of an account's that belongs to no session."""
    docker("exec", "--detach", f"--user={user}", game.name, PYTHON, "-I", "-c", code)


HALF = """
import ctypes, platform, threading, time
threading.Thread(target=time.sleep, args=(600,)).start()
time.sleep(0.5)
ctypes.CDLL(None).syscall(93 if platform.machine() == "aarch64" else 60, 0)
"""


def test_a_teardown_ends_everything_that_runs_for_the_team(game: Container, teams: Teams) -> None:
    team, other = teams(2), teams(1)
    game.provision(team, other)
    write_script(game, team, "exec sleep 600")
    game.jobs()
    terminal = game.open(team, "echo in; sleep 600", "-tt")
    plain = game.open(team, "echo in; (sleep 601 &) ; sleep 600", player=team.players[1])
    theirs = game.open(other, "echo in; cat")
    for session in (terminal, plain, theirs):
        assert session.stdout
        assert session.stdout.readline().strip() == "in"
    background(game, game.ids(team.players[0]), HALF)
    ids = uids(game, team)
    until(
        lambda: [p for p in game.of(ids) if p["state"] == "Z"],
        10,
        "no process whose main thread has exited",
    )
    assert {p["real"] for p in game.of(ids)} == set(ids)

    game.teardown(team)
    assert game.of(ids) == []
    assert [p for p in game.processes() if any(name in p["title"] for name in team.players)] == []
    for session in (terminal, plain):
        session.wait(10)
    assert theirs.poll() is None
    assert game.ssh(team, "echo in").returncode == 255
    assert game.state(team) is None
    game.teardown(team)
    assert game.play(other, "echo in") == "in"


LOOP = """
import os, signal
while True:
    if FORK:
        try: os.fork()
        except OSError: pass
    os.kill(-1, signal.SIGKILL)
"""


def test_no_session_survives_by_killing_what_comes_to_end_it(game: Container, teams: Teams) -> None:
    """Several sessions of the account loop `kill -9 -1` through the teardown, over and over."""
    for number in range(10):
        team = teams(1)
        game.provision(team)
        (uid, service) = uids(game, team)

        def loops(uid: str = uid) -> bool:
            return any("SIGKILL" in p["title"] for p in game.of([uid]))

        def begin(team: Team = team) -> bool:
            """They end each other as well, and sometimes the last two do so at the same moment."""
            for fork in (False, False, True, True):
                code = LOOP.replace("FORK", str(fork)).replace("\n", "\\n")
                game.open(team, f"{PYTHON} -I -c \"$(printf '{code}')\"")
            time.sleep(2)
            return loops()

        until(begin, 60, "nobody loops")
        assert loops()
        game.teardown(team)
        assert game.of([uid, service]) == [], f"round {number}"
        time.sleep(0.2)
        assert game.of([uid, service]) == [], f"round {number}"


def test_a_job_started_into_a_teardown_does_not_reach_the_next_team(
    game: Container, teams: Teams
) -> None:
    """The dispatcher runs all the time while a team is removed and provisioned again under the same
    handles."""
    team = teams(1)
    docker(
        *("exec", "--detach", game.name, "sh", "-c"),
        f"while :; do {PYTHON} -I -S {SWITCH} jobs; sleep 0.1; done",
    )
    old: list[str] = []
    for _ in range(4):
        game.provision(team)
        new = uids(game, team)
        assert not set(new) & set(old), "an id is never given twice"
        write_script(game, team, "id -u; exec sleep 600")
        until(lambda n=new: game.of([n[-1]]), 10, "no job runs")
        game.teardown(team)
        old += new
        time.sleep(0.5)
        assert game.of(old) == []
    game.provision(team)
    write_script(game, team, "id -u")
    service = uids(game, team)[-1]
    assert until(lambda: set(game.play(team, f"cat {team.log}").split()), 10, "no log") >= {service}
    assert not set(game.play(team, f"cat {team.log}").split()) & set(old)


def test_an_account_that_stops_its_helpers_hangs_nobody(game: Container, teams: Teams) -> None:
    """The flag is written by a helper that runs as the service account. Here every process of that
    account is stopped the moment it exists."""
    team, other = teams(1), teams(1)
    game.provision(team)
    background(
        game, game.ids(team.service), "import os, signal\nwhile True: os.kill(-1, signal.SIGSTOP)"
    )
    uid = game.ids(team.service).split(":")[0]
    until(lambda: game.of([uid]), 10, "nothing stops them")
    assert game.call("POST", "/internal/provision", team.body)[0] == 202
    game.provision(other)
    assert game.play(other, "echo in") == "in"
    until(
        lambda: game.state(team) != "provisioning", 20, "the helper hangs, and its worker with it"
    )
    assert game.state(team) == "error"
    assert "step=flag account.py flag: timed out" in game.logs()
    game.provision(team)  # the stopping process was ended with the helper
    game.teardown(team)


# --- a login between its authentication and its account ------------------------------------------


@pytest.fixture(scope="module")
def tracing(image: str) -> str:
    """The built image for this test alone: its `sshd` is started below `strace`, because a host may
    let a process trace its own descendants only."""
    below = 'exec strace -f -qq -o /dev/null $(cat /etc/hold) /usr/sbin/sshd.real "$@"'
    recipe = f"""FROM {image}
RUN apk add --no-cache strace && mv /usr/sbin/sshd /usr/sbin/sshd.real
RUN printf '#!/bin/sh\\n{below}\\n' > /usr/sbin/sshd && chmod 755 /usr/sbin/sshd
"""
    tag = "writable-cron-job-strace:test"
    docker("build", "--quiet", f"--tag={tag}", "-", data=recipe.encode())
    return tag


# Well inside a teardown's budget: a process that was ended stays in the tracer's hands until the
# delay is over, and the teardown waits until it is gone.
HOLD_SECONDS = 4


@pytest.mark.parametrize(
    ("hold", "owner"),
    [("setgid:delay_exit", "root"), ("setuid:delay_enter", "the account")],
)
def test_a_login_caught_on_its_way_to_the_account_is_ended(
    start: Callable[..., Container], teams: Teams, tracing: str, hold: str, owner: str
) -> None:
    """A real login, held where it stops being root's. Its process first takes the account's group
    (`setgid`), then its user id, and then makes sure that it cannot go back (`setuid`). One that
    was let go would come to the team's closed shell and end with that shell's status, 1."""
    syscall = hold.partition(":")[0]
    options = f"-e trace={syscall} -e inject={hold}={HOLD_SECONDS * 1_000_000}"
    game, team = start(tracing, {"etc/hold": options.encode()}), teams(1)
    game.provision(team)
    uid, service = uids(game, team)
    gid = game.ids(team.service).split(":")[1]

    session = game.open(team, "echo in; sleep 600")
    title = f"sshd-session: {team.players[0]}"

    def caught() -> bool:
        owned = "0" if owner == "root" else uid
        return any(
            p["real"] == owned and p["group"] == gid and p["title"].startswith(title)
            for p in game.processes()
        )

    until(caught, 30, "the login never got to its account")
    game.teardown(team)
    left = [p for p in game.processes() if team.players[0] in p["title"] or p["group"] == gid]
    assert left == []
    assert session.wait(5) == 255, "the connection was not cut"
    assert session.stdout
    assert session.stdout.read() == ""
    assert game.of([uid, service]) == []


# --- what players leave behind -------------------------------------------------------------------

MESS = """
import ctypes, os, socket, struct, sys
role = sys.argv[1]
team, me, mate = sys.argv[2:5]
home = f"/home/{team}/{me}"
os.chdir(home)
EA = "system.posix_acl_"
def acl(*entries):
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
NONE = 0xffffffff
if role == "first":
    os.mkfifo("fifo"); os.mkfifo("flag"); os.symlink("/etc/passwd", "link"); os.symlink("/", "root")
    socket.socket(socket.AF_UNIX).bind("socket")
    os.mkdir("closed"); open("closed/file", "w").close(); os.chmod("closed", 0)
    open(b"not \\xff text \\n", "w").close()
    # Deeper than a path may be long: where the host confines a container by path, nothing can be
    # made or opened down there. So three trees are made and then hung below each other.
    bottoms = []
    for part in ("a", "b", "c"):
        os.mkdir(part); os.chdir(part)
        for _ in range(1000):
            os.mkdir("deep"); os.chdir("deep")
        bottoms.append(os.open(".", os.O_RDONLY))
        os.chdir(home)
    os.rename("c", "c", dst_dir_fd=bottoms[1])
    os.rename("b", "b", dst_dir_fd=bottoms[0])
    os.chmod(home, 0o770)
    os.mkdir("shared"); os.chmod("shared", 0o770)
    # A named teammate is shut out of a directory the group may use, now and in what is made there.
    uid = int(sys.argv[5])
    denied = acl((1, 7, NONE), (2, 0, uid), (4, 7, NONE), (16, 7, NONE), (32, 0, NONE))
    os.mkdir("denied"); os.chmod("denied", 0o770)
else:
    other = f"/home/{team}/{mate}"
    os.mkdir(f"{other}/shared/theirs"); open(f"{other}/shared/theirs/file", "w").close()
    os.chmod(f"{other}/shared/theirs", 0o700)
    os.mkdir(f"{other}/denied/theirs"); open(f"{other}/denied/theirs/file", "w").close()
    os.chmod(f"{other}/denied/theirs", 0o700)
if role == "shut":
    pass
libc = ctypes.CDLL(None, use_errno=True)
assert libc.shmget(0, 4096, 0o1600) >= 0
assert libc.semget(0, 1, 0o1600) >= 0
assert libc.msgget(0, 0o1600) >= 0
"""

SHUT = """
import os, struct, sys
uid = int(sys.argv[2])
os.chdir(sys.argv[1])
NONE = 0xffffffff
entries = [(1, 7, NONE), (2, 0, uid), (4, 7, NONE), (16, 7, NONE), (32, 0, NONE)]
value = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
for name in ("access", "default"):
    os.setxattr("denied", f"system.posix_acl_{name}", value)
masked = [(1, 7, NONE), (2, 7, uid), (4, 7, NONE), (16, 0, NONE), (32, 0, NONE)]
value = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in masked)
os.setxattr("shared", "system.posix_acl_access", value)
"""


def test_whatever_is_in_a_home_stops_neither_this_team_nor_another(
    game: Container, teams: Teams
) -> None:
    team, other = teams(2), teams(1)
    game.provision(team)
    first, second = team.players
    ids = {name: game.ids(name) for name in (first, second)}
    uid = {name: value.split(":")[0] for name, value in ids.items()}
    names = (team.handle, first, second, uid[second])
    game.python(MESS, "first", *names, user=ids[first])
    game.python(MESS, "second", team.handle, second, first, uid[first], user=ids[second])
    game.python(SHUT, team.home(first), uid[second], user=ids[first])
    for place in ("shared", "denied"):
        done = game.run("ls", f"{team.home(first)}/{place}/theirs", user=ids[second])
        assert done.returncode != 0, "its owner is shut out of it"
    # As the service account, which a team reaches: in the way of the flag.
    flag = f"{team.home(team.service)}/flag"
    service = game.ids(team.service)
    game.sh(f"rm {flag}; mkdir -p {flag}/in/side; mkfifo {flag}/in/pipe", user=service)
    game.sh(f"ln -s /etc/passwd {team.home(team.service)}/.flag.new", user=service)

    began = time.monotonic()
    game.provision(team)
    assert game.sh(f"cat {flag}; stat -c ' %a %U' {flag}", user=service) == (
        f"{team.flag} 400 {team.service}"
    )
    assert game.sh(f"stat -c %a {team.home(first)}", user=ids[first]) == "700"
    game.provision(other)
    assert time.monotonic() - began < 15
    game.teardown(team)
    game.teardown(other)
    assert nothing_left(game)


def nothing_left(game: Container) -> bool:
    left = game.sh("ls -A /home /opt/maintenance /var/lib/game/teams /var/lib/game-slots")
    assert re.findall(r"^[^/\n]+$", left, re.M) == []
    for kind in ("shm", "sem", "msg"):
        assert len(game.sh(f"cat /proc/sysvipc/{kind}").splitlines()) == 1
    for directory in ("/etc/ssh/game-keys", "/var/lib/game-active", "/var/lib/game-jobs"):
        user = "990:990" if directory.endswith("keys") else "0:0"
        assert game.sh(f"ls -A {directory}", user=user) == ""
    assert not re.findall(r"^(p-|svc-|team-)", game.sh("cat /etc/passwd /etc/group"), re.M)
    return True


def test_a_tree_too_large_for_one_call_is_removed_by_the_next(
    game: Container, teams: Teams
) -> None:
    team, other = teams(1), teams(1)
    game.provision(team)
    fill = (
        "import os, sys\nos.chdir(sys.argv[1])\n"
        "for d in range(240):\n os.mkdir(str(d))\n"
        " for f in range(2500): os.close(os.open(f'{d}/{f}', os.O_CREAT))\n"
    )
    player = team.players[0]
    game.python(fill, team.home(player), user=game.ids(player))
    count = "import os, sys; print(sum(len(files) for _, _, files in os.walk(sys.argv[1])))"
    left, calls, stalled = 600_000, 0, 0
    give_up = time.monotonic() + 300
    while True:
        began = time.monotonic()
        status, _ = game.call("POST", "/internal/teardown", {"team_id": team.id})
        assert time.monotonic() - began < 8 + 1.5, "a call has a budget"
        assert game.ssh(team, "true").returncode == 255
        if status == 200:
            break
        assert status == 500
        assert game.state(team) == "error"
        now = int(game.python(count, team.home(player), user=game.ids(player)))
        # A call may meet a disk that is still busy with what the one before it deleted.
        stalled = 0 if now < left else stalled + 1
        said = [line for line in game.logs().splitlines() if line.startswith("failed remove")]
        assert stalled < 3, said
        left, calls = now, calls + 1
        game.provision(other)
        game.teardown(other)
        assert time.monotonic() < give_up, said
    assert calls, "the tree was no test: one call removed it"
    assert nothing_left(game)


def test_teams_that_come_and_go_leave_nothing(game: Container, teams: Teams) -> None:
    listing = "find / -xdev -path /proc -prune -o -path /sys -prune -o -print | sort"
    first = teams(2)
    game.provision(first)
    game.play(first, "true")
    game.teardown(first)
    before = game.sh(listing), [p["title"] for p in game.processes()]
    for _ in range(6):
        team = teams(2)
        game.provision(team)
        game.jobs()
        game.play(team, "sleep 600 >/dev/null 2>&1 </dev/null & touch here")
        game.teardown(team)
    after = until(
        lambda: (
            (now := (game.sh(listing), [p["title"] for p in game.processes()])) == before and now
        ),
        5,
        "something stays",
    )
    assert after == before


def test_a_team_without_players_comes_and_goes(shared: Container, teams: Teams) -> None:
    team = teams(0)
    shared.provision(team)
    shared.jobs()
    flag = f"{team.home(team.service)}/flag"
    assert shared.sh(f"cat {flag}", user=shared.ids(team.service)) == team.flag
    shared.teardown(team)
    assert shared.state(team) is None


INHERIT = """
import os, sys
for number in (3, 7, 900):
    os.dup2(os.open("/var/lib/game/next-id", os.O_RDONLY), number, inheritable=True)
os.execv(sys.executable, [sys.executable, "-I", "-S", *sys.argv[1:]])
"""


def test_a_helper_inherits_nothing_that_is_open(shared: Container, teams: Teams) -> None:
    team = teams(1)
    shared.provision(team)
    uid, gid = shared.ids(team.players[0]).split(":")
    run = (SWITCH, "run", uid, gid, "8", "4", "/bin/ls", "/proc/self/fd")
    assert shared.python(INHERIT, *run).split() == ["0", "1", "2", "3"], "3 is ls's"
    shared.teardown(team)


COST = """
import os, resource, subprocess, sys
def cost(files):
    before = os.times()
    for _ in range(5):
        subprocess.run(
            [sys.executable, "-I", "-S", *sys.argv[1:]], check=True,
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (files, files)))
    after = os.times()
    return sum(after[2:4]) - sum(before[2:4])
few = cost(64)
many = cost(resource.getrlimit(resource.RLIMIT_NOFILE)[0])
print(few, many)
"""


def test_what_a_helper_costs_does_not_depend_on_the_descriptor_limit(
    shared: Container, teams: Teams
) -> None:
    """A container is commonly allowed a million open files. A helper that closed every number up
    to there took a second of the container's half processor, and so did every team's job."""
    team = teams(1)
    shared.provision(team)
    uid, gid = shared.ids(team.players[0]).split(":")
    run = (SWITCH, "run", uid, gid, "8", "4", "/bin/true")
    few, many = map(float, shared.python(COST, *run).split())
    assert many < 2 * few + 0.1
    shared.teardown(team)


def test_what_a_helper_is_given(shared: Container, teams: Teams) -> None:
    """Any command run as an account: nothing of root's, and the account's limits from the start."""
    team = teams(1)
    shared.provision(team)
    uid, gid = shared.ids(team.players[0]).split(":")

    def switched(*argv: str, as_uid: str = uid) -> subprocess.CompletedProcess[str]:
        command = [PYTHON, "-I", "-S", SWITCH, "run", as_uid, gid, "8", "4", *argv]
        return subprocess.run(
            ["docker", "exec", "--env=SECRET=1", "--workdir=/etc", shared.name, *command],
            capture_output=True,
            text=True,
        )

    assert switched("/usr/bin/env").stdout == ""
    assert switched("/bin/pwd").stdout == "/\n"
    assert switched("/bin/ls", "/proc/self/fd").stdout.split() == ["0", "1", "2", "3"], "3 is ls's"
    assert switched("/bin/sh", "-c", "umask").stdout == "0077\n"
    status = dict(
        line.split(":", 1) for line in switched("/bin/cat", "/proc/self/status").stdout.splitlines()
    )
    assert status["Uid"].split() == [uid] * 4
    assert status["Gid"].split() == [gid] * 4
    assert status["Groups"].split() == []
    assert {int(status[name], 16) for name in ("SigIgn", "SigBlk", "CapPrm", "CapEff")} == {0}
    held = switched("/bin/cat", "/proc/self/limits").stdout
    assert re.search(r"^Max processes +8 +8 ", held, re.M)
    assert re.search(r"^Max file size +2048 +2048 ", held, re.M)
    assert re.search(r"^Max core file size +0 +0 ", held, re.M)
    for wrong in ("0", "990", "991", "19999", "60000"):
        done = switched("/usr/bin/id", as_uid=wrong)
        assert (done.returncode, done.stdout) == (1, "")
        assert shared.run(PYTHON, "-I", "-S", SWITCH, "reap", wrong).returncode == 1
    shared.teardown(team)
