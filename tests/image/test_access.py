"""Who gets in, what they may do there, and how much of the instance one account can take."""

import contextlib
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Generator
from pathlib import Path

import pytest

from game.limits import CONNECTION, limits
from tests.image.container import PYTHON, ROOT, SSH, Container, Team, until

Teams = Callable[..., Team]
Pair = tuple[Team, Team]


@pytest.fixture(scope="module")
def pair(shared: Container, teams: Teams) -> Pair:
    one, other = teams(2), teams(1)
    shared.provision(one, other)
    return one, other


# --- logging in ----------------------------------------------------------------------------------


def test_a_player_logs_in_with_and_without_a_terminal(shared: Container, pair: Pair) -> None:
    team, _ = pair
    look = "id -un; pwd; umask; tty; grep -E 'id:|Groups' /proc/$$/status"
    for player in team.players:
        uid, gid = shared.ids(player).split(":")
        said = shared.play(team, look, player).splitlines()
        lines = [" ".join(line.split()) for line in said]
        assert lines[:4] == [player, team.home(player), "0077", "not a tty"]
        assert f"Uid: {' '.join([uid] * 4)}" in lines  # real, effective, saved, filesystem
        assert f"Gid: {' '.join([gid] * 4)}" in lines
        assert f"Groups: {gid}" in lines
    done = shared.ssh(team, "tty; umask; ulimit -Hu", "-tt")
    assert done.stdout.split()[0].startswith("/dev/pts/")
    assert done.stdout.split()[1:3] == ["0077", "32"]


def test_an_interactive_login_is_a_shell_with_the_limits(shared: Container, pair: Pair) -> None:
    team, _ = pair
    command = [*shared.command(team, "-tt")]
    typed = "umask; ulimit -Hu; ulimit -Hf; readlink /proc/$$/exe; exit 7\n"
    done = subprocess.run(command, input=typed, capture_output=True, text=True, timeout=60)
    assert done.returncode == 7
    words = done.stdout.split()
    for expected in ("0077", "32", "20480", "/bin/busybox"):
        assert expected in words


def test_nobody_else_is_let_in(shared: Container, pair: Pair) -> None:
    team, other = pair
    assert shared.ssh(team, "true").returncode == 0
    for name in ("root", "gamekeys", "reaper", "nobody", team.service, "p-nobody"):
        done = shared.ssh(team, "echo in", player=name)
        assert (done.returncode, done.stdout) == (255, ""), name
        assert "Permission denied (publickey)" in done.stderr
    for holder, player in ((team, other.players[0]), (other, team.players[0])):
        done = shared.ssh(holder, "echo in", player=player)
        assert (done.returncode, done.stdout) == (255, "")
    done = shared.ssh(
        team,
        "echo in",
        "-oPubkeyAuthentication=no",
        "-oPreferredAuthentications=password,keyboard-interactive",
    )
    assert done.returncode == 255
    assert "Permission denied (publickey)" in done.stderr, "no other method is offered"


def test_a_key_of_a_players_own_opens_nothing(shared: Container, teams: Teams, pair: Pair) -> None:
    team, stranger = pair[0], teams(1)
    player = team.players[0]
    public = stranger.body["rewards"]["player_ssh_keypair"]["value"]["public_key"]
    shared.play(team, f"mkdir -p .ssh; echo '{public}' > .ssh/authorized_keys; chmod 700 .ssh")
    assert shared.ssh(stranger, "echo in", player=player).returncode == 255
    shared.play(team, "rm -r .ssh")


def test_a_session_is_no_way_to_anywhere_else(
    shared: Container, pair: Pair, tmp_path: Path
) -> None:
    team, _ = pair
    through = shared.ssh(team, "true", "-W127.0.0.1:8000")
    assert through.returncode == 255
    assert "open failed" in through.stderr or "forwarding failed" in through.stderr
    back = shared.ssh(team, "true", "-R0:127.0.0.1:9", "-oExitOnForwardFailure=yes")
    assert back.returncode == 255
    assert shared.ssh(team, "sftp", "-s").returncode != 0
    with tempfile.TemporaryDirectory() as directory:
        socket = f"{directory}/agent"
        agent = subprocess.Popen(["ssh-agent", "-D", "-a", socket], stdout=subprocess.DEVNULL)
        until(lambda: os.path.exists(socket), 5, "no agent")
        options = ("-oForwardAgent=yes", f"-oIdentityAgent={socket}")
        command = [part for part in shared.command(team, *options) if part != SSH[5]]
        done = subprocess.run(
            [*command, 'echo "agent=$SSH_AUTH_SOCK"'], capture_output=True, text=True
        )
        agent.kill()
        agent.wait()
    assert done.stdout.strip() == "agent="


def test_the_server_configuration_in_effect(shared: Container) -> None:
    options: dict[str, str] = {}
    for line in shared.sh("/usr/sbin/sshd -T").splitlines():
        name, _, value = line.partition(" ")
        # Keywords are case-insensitive: OpenSSH writes them in lower case before 10.4, mixed after.
        options[name.lower()] = value
    expected = {
        "port": "22",
        "authorizedkeyscommand": "/usr/local/bin/gamekeys %u %f",
        "authorizedkeyscommanduser": "gamekeys",
        "passwordauthentication": "no",
        "kbdinteractiveauthentication": "no",
        "permitrootlogin": "no",
        "denyusers": "svc-*",
        "disableforwarding": "yes",
        "allowtcpforwarding": "no",
        "allowstreamlocalforwarding": "no",
        "allowagentforwarding": "no",
        "permittunnel": "no",
        "gatewayports": "no",
        "x11forwarding": "no",
        "permituserrc": "no",
        "permituserenvironment": "no",
        "persourcepenalties": "no",
        "logingracetime": "20",
        "maxstartups": "30:30:60",
        "maxsessions": "2",
        "unusedconnectiontimeout": "30",
        "clientaliveinterval": "60",
    }
    assert {name: options.get(name) for name in expected} == expected
    assert "subsystem" not in options
    assert "authorizedkeysfile" not in options, "`none`: no file of a player's is looked at"


# --- what a key lookup trusts --------------------------------------------------------------------


def look_up(game: Container, name: str, fingerprint: str) -> str:
    """`gamekeys` as `sshd` runs it: as its own user, below a process that stands for the
    connection."""
    done = game.run(
        "sh", "-c", 'gamekeys "$1" "$2"; true', "connection", name, fingerprint, user="990:990"
    )
    assert done.returncode == 0
    return done.stdout


def test_a_key_lookup_trusts_nothing_it_is_handed(shared: Container, pair: Pair) -> None:
    team, other = pair
    name = team.players[0]
    fingerprint = shared.sh(f"sed -n 2p /etc/ssh/game-keys/{name}", user="990:990")
    key = team.body["rewards"]["player_ssh_keypair"]["value"]["public_key"]
    assert look_up(shared, name, fingerprint) == f"restrict,pty {key}\n"
    slots = shared.sh("ls -a /var/lib/game-slots")
    shared.sh(f"cp /etc/ssh/game-keys/{name} /etc/ssh/game-keys/q-{name[2:]}")
    shared.sh(f"chgrp gamekeys /etc/ssh/game-keys/q-{name[2:]}")
    for wrong in (
        f"../game-keys/{name}",
        f"./{name}",
        f"p-/../{name}",
        f"/etc/ssh/game-keys/{name}",
        f"q-{name[2:]}",
        name.upper(),
        f"{name}\n",
        f" {name}",
        "p-" + "a" * 27,
        "p-é",
        "",
        "root",
        "-",
    ):
        assert look_up(shared, wrong, fingerprint) == "", repr(wrong)
    shared.sh(f"rm /etc/ssh/game-keys/q-{name[2:]}")
    assert shared.sh("ls -a /var/lib/game-slots") == slots
    stranger = shared.sh(f"sed -n 2p /etc/ssh/game-keys/{other.players[0]}", user="990:990")
    for wrong in (stranger, "", "SHA256:", fingerprint.lower()):
        assert look_up(shared, name, wrong) == "", repr(wrong)


def test_keys_markers_and_records_are_closed_to_players(shared: Container, pair: Pair) -> None:
    team, other = pair
    theirs = shared.ids(other.players[0]).split(":")[0]
    own = shared.ids(team.players[0]).split(":")[0]
    for user in (shared.ids(team.players[0]), shared.ids(team.service)):
        for place in (
            f"/etc/ssh/game-keys/{team.players[0]}",
            f"/etc/ssh/game-keys/{other.players[0]}",
            f"/var/lib/game-active/{theirs}",
            f"/var/lib/game/teams/{team.id}.json",
            "/var/lib/game/next-id",
            f"/var/lib/game-jobs/{team.service}",
            f"/var/lib/game-slots/{team.players[0]}",
            "/run/gameframework/management-token",
            "/etc/ssh/ssh_host_ed25519_key",
            "/usr/local/libexec/game/sh",
        ):
            shared.sh(f"test -e {place}")
            done = shared.run("cat", place, user=user)
            assert (done.returncode, done.stdout) == (1, ""), place
            assert "Permission denied" in done.stderr
        for directory in ("/etc/ssh/game-keys", "/var/lib/game", "/var/lib/game-active", "/home"):
            assert shared.run("ls", directory, user=user).returncode != 0
        assert shared.sh(f"cat /var/lib/game-active/{own}", user=user) == "32 20480"


# --- ports ---------------------------------------------------------------------------------------

TAKE = """
import itertools, os, socket
own = socket.gethostbyname(socket.gethostname())
addresses = [(socket.AF_INET, a) for a in ("0.0.0.0", "127.0.0.1", "127.9.9.9", own)]
addresses += [(socket.AF_INET6, a) for a in ("::", "::1", "::ffff:0.0.0.0", f"::ffff:{own}")]
if os.path.exists("/proc/net/if_inet6"):
    for line in open("/proc/net/if_inet6"):
        word = line.split()[0]
        a = ":".join(word[i:i + 4] for i in range(0, 32, 4))
        addresses.append((socket.AF_INET6, a))
options = [(), (socket.SO_REUSEADDR,), (socket.SO_REUSEPORT,),
           (socket.SO_REUSEADDR, socket.SO_REUSEPORT)]
for port, (family, address), chosen in itertools.product((8000, 22, 8001), addresses, options):
    with socket.socket(family, socket.SOCK_STREAM) as taker:
        for option in chosen:
            taker.setsockopt(socket.SOL_SOCKET, option, 1)
        try:
            taker.bind((address, port))
            taker.listen()
        except OSError as error:
            result = error.strerror.replace(" ", "-")
        else:
            result = "taken"
        print(port, address, len(chosen), result)
"""


def test_a_player_cannot_listen_where_the_framework_or_a_player_connects(
    shared: Container, pair: Pair
) -> None:
    said = [line.split() for line in shared.play_python(pair[0], TAKE).splitlines()]
    own = shared.sh("hostname -i").split()[0]
    results = {(int(port), address): set[str]() for port, address, _, _ in said}
    for port, address, _, result in said:
        results[int(port), address].add(result)
    for port in (8000, 22):
        for address in ("0.0.0.0", "127.0.0.1", "127.9.9.9", own, "::", "::ffff:0.0.0.0"):
            assert results[port, address] == {"Address-in-use"}, (port, address)
    assert not [key for key, seen in results.items() if key[0] != 8001 and "taken" in seen]
    for address in ("0.0.0.0", own, "::"):
        assert results[8001, address] == {"taken"}, "this would have told a port that is free"


ASK = """
import json, urllib.error, urllib.request
for host in ("127.0.0.1", "[::1]", None):
    host = host or __import__("socket").gethostbyname(__import__("socket").gethostname())
    for path in ("provision", "status", "teardown"):
        for headers in ({}, {"Authorization": "Bearer guess", "X-Team-Id": "TEAM"}):
            data = None if path == "status" else json.dumps({"team_id": "TEAM"}).encode()
            request = urllib.request.Request(
                f"http://{host}:8000/internal/{path}", data=data, headers=headers)
            try:
                print(urllib.request.urlopen(request, timeout=10).status)
            except urllib.error.HTTPError as error:
                print(error.code, error.read().decode())
            except urllib.error.URLError as error:
                print("unreachable", host)
"""


def test_players_and_the_service_account_get_no_answer_from_the_lifecycle(
    shared: Container, pair: Pair
) -> None:
    team, _ = pair
    code = ASK.replace("TEAM", team.id)
    for said in (
        shared.play_python(team, code),
        shared.python(code, user=shared.ids(team.service)),
    ):
        answers = [line.strip() for line in said.splitlines()]
        assert set(answers) <= {"401", "unreachable [::1]"}
        assert answers.count("401") >= 12
    assert shared.state(team) == "ready"


# --- one team and another ------------------------------------------------------------------------


def test_a_team_reaches_nothing_of_another(shared: Container, pair: Pair) -> None:
    team, other = pair
    reach_nothing(shared, team, other)
    reach_nothing(shared, other, team)


def reach_nothing(game: Container, team: Team, other: Team) -> None:
    """As a player and as the service account, which is what a team has once it has solved this."""
    for user in (game.ids(team.players[0]), game.ids(team.service)):
        for place in (
            other.home(other.players[0]),
            other.home(other.service),
            f"{other.home(other.service)}/flag",
            f"/home/{other.handle}",
            other.script,
            other.log,
        ):
            for attempt in (f"cat {place}", f"ls {place}", f"echo x >> {place}", f"rm -rf {place}"):
                done = game.run("sh", "-c", attempt, user=user)
                assert done.returncode != 0, attempt
                assert done.stdout == ""
        alive = game.of([game.ids(other.service).split(":")[0]])
        assert game.run("kill", "-9", *[p["pid"] for p in alive] or ["1"], user=user).returncode


# --- limits --------------------------------------------------------------------------------------


def test_a_session_has_its_limits_and_cannot_raise_them(shared: Container, pair: Pair) -> None:
    team, _ = pair
    share = limits(1024, len(team.players))
    said = shared.play(
        team,
        "echo $(ulimit -Hu) $(ulimit -Su) $(ulimit -Hf) $(ulimit -Hc);"
        "for raise in '-u 33' '-Hu 33' '-Hu unlimited' '-f 20481' '-Hf unlimited';"
        "do (ulimit $raise) 2>/dev/null && echo raised $raise; done; true",
    )
    assert said == f"{share.processes} {share.processes} {share.blocks} 0"


def test_the_limits_bite(shared: Container, pair: Pair) -> None:
    team, _ = pair
    forks = """
import os, time
made = 0
try:
    while made < 100:
        if os.fork() == 0:
            time.sleep(5)
            os._exit(0)
        made += 1
except BlockingIOError:
    print(made)
"""
    made = int(shared.play_python(team, forks))
    assert 20 <= made < 32
    size = shared.play(
        team, "dd if=/dev/zero of=big bs=1M count=20 2>/dev/null; stat -c %s big; rm big"
    )
    assert int(size) == 10 * 1024 * 1024


HOLD = """
import ctypes, os, sys, time
program = sys.argv[1]
child = os.fork()
if child == 0:
    os.execv(program, [program, "-c", "echo limits $(ulimit -Hu) $(ulimit -Hf) $(umask)"])
time.sleep(1.5)
libc = ctypes.CDLL(None, use_errno=True)
print("trace", "refused" if libc.ptrace(0x4206, child, None, None) else "succeeded", flush=True)
try:
    open(f"/proc/{child}/mem", "r+b").close()
    print("memory succeeded", flush=True)
except PermissionError:
    print("memory refused", flush=True)
os.waitpid(child, 0x40000000)
"""


def test_nothing_of_the_account_can_touch_a_shell_before_it_has_its_limits(
    shared: Container, pair: Pair
) -> None:
    """The real `gameshell`, held before its limits, looked at by its own parent: the one process
    that may trace it on a host that lets a process trace its descendants only. The same script in
    the ordinary shell shows that the look would have succeeded."""
    team, _ = pair
    script = shared.sh("cat /usr/local/libexec/game/gameshell")
    assert "umask 077\n" in script
    held = script.replace("umask 077\n", "sleep 3\numask 077\n")
    interpreter = script.splitlines()[0]
    for name, content in (("held", held), ("open", held.replace(interpreter, "#!/bin/sh"))):
        shared.run("sh", "-c", f"cat > /opt/{name}; chmod 755 /opt/{name}", data=content)
    user = shared.ids(team.players[0])
    said = {name: shared.python(HOLD, f"/opt/{name}", user=user) for name in ("held", "open")}
    shared.sh("rm /opt/held /opt/open")
    end = "limits 32 20480 0077"
    assert said["open"].splitlines() == ["trace succeeded", "memory succeeded", end]
    assert said["held"].splitlines() == ["trace refused", "memory refused", end]


def test_what_runs_without_limits_is_closed_to_its_account(shared: Container, pair: Pair) -> None:
    """`sshd` runs a part of every session as the account, outside the account's limits. The kernel
    gives root the files of a process that nobody else may look into."""
    team, _ = pair
    player = team.players[0]
    sessions = [shared.open(team, "echo in; cat", *terminal) for terminal in ((), ("-tt",))]
    for session in sessions:
        assert session.stdout
        assert session.stdout.readline().strip() == "in"
    uid = shared.ids(player).split(":")[0]
    look = "stat -c %u /proc/{0}/mem; grep 'Max processes' /proc/{0}/limits"
    seen = {True: 0, False: 0}
    for process in shared.of([uid]):
        owner, limit = shared.sh(look.format(process["pid"])).splitlines()
        limited = limit.split()[3] == "32"
        seen[limited] += 1
        assert limited or owner == "0", process["title"]
    assert seen[False] == 2, "one for each connection"
    assert seen[True] >= 2
    for session in sessions:
        session.kill()


def test_a_shell_starts_for_an_open_account_alone(shared: Container, teams: Teams) -> None:
    """What a login meets that was let in and gets to its shell after the team was closed."""
    team = teams(1)
    shared.provision(team)
    assert shared.play(team, "echo in") == "in"
    uid = shared.ids(team.players[0]).split(":")[0]
    shared.sh(f"rm /var/lib/game-active/{uid}")
    for line in ("echo in", "touch /opt/maintenance/*/x; echo in"):
        done = shared.ssh(team, line)
        assert (done.returncode, done.stdout, done.stderr) == (1, "", "")
    shared.teardown(team)


# --- connections ---------------------------------------------------------------------------------


def slots(game: Container, name: str) -> int:
    return int(game.sh(f"cat /var/lib/game-slots/{name} 2>/dev/null | wc -l", user="990:990"))


def test_an_account_has_so_many_connections_and_no_more(game: Container, teams: Teams) -> None:
    team = teams(2)
    game.provision(team)
    first, second = team.players
    sessions = [game.open(team, "echo in; cat", player=first) for _ in range(8)]
    said = [session.stdout.readline() for session in sessions if session.stdout]
    assert sorted(said) == [""] * 4 + ["in\n"] * 4
    assert game.ssh(team, "echo in", player=first).returncode == 255
    assert game.play(team, "echo in", player=second) == "in"
    for session, line in zip(sessions, said, strict=True):
        if line:
            session.kill()
            break
    until(lambda: game.ssh(team, "true", player=first).returncode == 0, 10, "no slot came free")


@contextlib.contextmanager
def offers(game: Container, team: Team, player: str, count: int) -> Generator[None]:
    """Connections that offer the account's public key and never sign: the private half is locked,
    and the question for its passphrase is not answered."""
    with tempfile.TemporaryDirectory() as name:
        directory = Path(name)
        key, ask = directory / "key", directory / "ask"
        key.write_bytes(team.key.read_bytes())
        key.chmod(0o600)
        subprocess.run(
            ["ssh-keygen", "-q", "-p", "-P", "", "-N", "locked", "-f", str(key)], check=True
        )
        key.with_suffix(".pub").write_bytes(team.key.with_suffix(".pub").read_bytes())
        ask.write_text("#!/bin/sh\nexec sleep 90\n")
        ask.chmod(0o700)
        command = [*SSH, "-p", str(game.port(22)), "-i", str(key), f"{player}@127.0.0.1", "true"]
        asking = {"SSH_ASKPASS": str(ask), "SSH_ASKPASS_REQUIRE": "force", "DISPLAY": "none"}
        environment = os.environ | asking
        waiting = [
            subprocess.Popen(
                command,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            for _ in range(count)
        ]
        try:
            yield
        finally:
            for process in waiting:
                with contextlib.suppress(ProcessLookupError, PermissionError):  # it has ended
                    os.killpg(process.pid, 9)
                process.wait()


def test_slots_held_by_an_offered_key_are_free_within_the_grace_time(
    game: Container, teams: Teams
) -> None:
    team = teams(1)
    game.provision(team)
    player = team.players[0]
    with offers(game, team, player, 6):
        until(lambda: slots(game, player) == 4, 15, "the offers took no slots")
        began = time.monotonic()
        assert game.ssh(team, "true").returncode == 255
        until(lambda: game.ssh(team, "true").returncode == 0, 25, "the slots never came free")
        assert time.monotonic() - began <= 20 + 5


STORM = (
    f"{PYTHON} -I -c 'import os,time\nwhile True:\n try: os.fork()\n except OSError: time.sleep(1)'"
)


def test_a_whole_team_at_its_most_leaves_the_others_theirs(game: Container, teams: Teams) -> None:
    team, neighbour = teams(2), teams(1)
    game.provision(team, neighbour)
    game.run("sh", "-c", f"cat > {team.script}", data=f"#!/bin/sh\n{STORM}\n")
    game.jobs(3)
    share = limits(1024, 2)
    bound = share.processes + share.connections * CONNECTION
    with tempfile.TemporaryDirectory() as directory:
        for player in team.players:
            for number in range(share.connections + 3):
                master = ("-M", f"-S{directory}/{player}{number}")
                game.open(team, STORM, *master, player=player)
        until(lambda: len(os.listdir(directory)) >= 2 * share.connections, 30, "not connected")
        for path in Path(directory).iterdir():
            for _ in range(3):
                game.open(team, STORM, f"-S{path}", player=path.name[:-1])
        time.sleep(5)
        for player in team.players:
            with offers(game, team, player, 4):
                time.sleep(2)
                uid = game.ids(player).split(":")[0]
                processes = game.processes()
                own = [p for p in processes if uid in (p["real"], p["effective"], p["saved"])]
                monitors = [
                    p
                    for p in processes
                    if p["real"] == "0" and p["title"].startswith(f"sshd-session: {player}")
                ]
                assert share.processes <= len(own) + len(monitors) <= bound
                assert len(monitors) <= share.connections
        service = game.of([game.ids(team.service).split(":")[0]])
        assert 1 < len(service) <= share.processes + 1  # a job that came exactly at the limit
        late = teams(1)
        game.provision(late)
        for other in (neighbour, late):
            assert game.play(other, "echo in") == "in"
        game.teardown(late)
    uids = [game.ids(name).split(":")[0] for name in (*team.players, team.service)]
    game.teardown(team)
    assert game.of(uids) == []


def fail_six_times(game: Container, team: Team, stranger: Team) -> None:
    for _ in range(6):
        done = game.ssh(stranger, "true", player=team.players[0])
        assert done.returncode == 255


def test_failed_logins_lock_nobody_out(start: Callable[..., Container], teams: Teams) -> None:
    team, stranger = teams(1), teams(1)
    config = ROOT.joinpath("image/sshd_config").read_bytes()
    penalties = config.replace(b"PerSourcePenalties no", b"PerSourcePenalties yes")
    shipped, changed = start(), start(files={"etc/ssh/sshd_config": penalties})
    for game in (shipped, changed):
        game.provision(team)
        assert game.ssh(team, "true").returncode == 0
        fail_six_times(game, team, stranger)
    assert shipped.ssh(team, "true").returncode == 0, "one team's failures lock the others out"
    assert changed.ssh(team, "true").returncode == 255, "the failures would have been penalized"
