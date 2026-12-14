"""What holds when the container stops: in the middle of something, or because a part ended."""

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.image.container import Container, Team, docker, until
from tests.image.test_access import TAKE
from tests.image.test_play import write_script
from tests.image.test_teardown import nothing_left, uids

Teams = Callable[..., Team]


@pytest.mark.parametrize(
    "name", ["/usr/local/bin/python3 -I /opt/game", "sshd: ", "/usr/sbin/crond"]
)
def test_the_container_ends_with_the_server_sshd_or_cron(
    game: Container, teams: Teams, name: str
) -> None:
    """Above all with the server: a player's process could take the port it leaves, and be handed
    the management token."""
    team = teams(1)
    game.provision(team)
    session = game.open(team, "echo in; sleep 600")
    assert session.stdout
    assert session.stdout.readline() == "in\n"
    (pid,) = [p["pid"] for p in game.processes() if p["title"].startswith(name)]
    game.run("kill", "-9", pid)
    until(lambda: not game.running(), 5, "the container lives on")


def test_ready_teams_survive_a_restart(game: Container, teams: Teams) -> None:
    team = teams(2)
    game.provision(team)
    before, key = uids(game, team), game.sh("ssh-keygen -y -f /etc/ssh/ssh_host_ed25519_key")
    write_script(game, team, f"exec /usr/local/bin/python3 -I -c '{TAKE.replace(chr(39), '')}'")
    game.restart()
    game.jobs()
    assert game.state(team) == "ready"
    assert uids(game, team) == before
    assert game.play(team, "echo in") == "in"
    assert game.sh("ssh-keygen -y -f /etc/ssh/ssh_host_ed25519_key") == key
    log = until(
        lambda: (t := game.play(team, f"cat {team.log}")) and "8001 ::ffff:0.0.0.0 2" in t and t,
        20,
        "the job that takes ports never came to its end",
    )
    taken = {line.split()[0] for line in log.splitlines() if line.endswith(" taken")}
    assert taken == {"8001"}, "the server and sshd hold their ports again"
    another = teams(1)
    game.provision(another)
    new = {int(uid) for uid in uids(game, another)}
    assert min(new) > max(map(int, before))
    assert max(new) < max(map(int, before)) + 10, "the counter goes on from where it was"


def test_a_new_container_knows_nobody(start: Callable[..., Container], teams: Teams) -> None:
    team, first = teams(1), start()
    first.provision(team)
    second = start()
    assert first.state(team) == "ready"
    assert second.state(team) is None
    assert second.call("GET", "/internal/status") == (200, {"state": "ok", "teams": []})
    key, base = "ssh-keygen -y -f /etc/ssh/ssh_host_ed25519_key", "cat /var/lib/game/next-id"
    assert first.sh(key) != second.sh(key)
    assert 20000 <= int(second.sh(base)) <= 49999
    assert abs(int(first.sh(base)) - int(second.sh(base))) > 3, "each draws a base of its own"
    second.provision(team)
    assert second.play(team, "echo in") == "in"


def plan_removal(game: Container, team: Team) -> None:
    """The record as a stop leaves it right after the intent was written: everything else of the
    team is still there."""
    game.python(
        "import json, sys\npath = sys.argv[1]\nrecord = json.load(open(path))\n"
        "record.update(intent='remove', state='error', step='begun')\n"
        "json.dump(record, open(path, 'w'))",
        f"/var/lib/game/teams/{team.id}.json",
    )


def test_a_removed_team_does_not_come_back_with_a_restart(game: Container, teams: Teams) -> None:
    """Stopped between writing the intent and taking the keys away. The removals of four other teams
    keep every worker busy after the restart, so that the rest of this one is still to come while
    its players try to log in."""
    busy = [teams(0, f"0000000{n}-0000-4000-8000-000000000000") for n in range(4)]
    team = teams(1, "ffffffff-0000-4000-8000-000000000000")
    game.provision(*busy, team)
    write_script(game, team, "exec sleep 600")
    for other in busy:
        fill = (
            f"import os\nos.chdir('{other.home(other.service)}')\n"
            "for n in range(60000): os.close(os.open(str(n), os.O_CREAT))"
        )
        game.python(fill, user=game.ids(other.service))
    ids = uids(game, team)
    assert game.play(team, "echo in") == "in"
    for removed in (*busy, team):
        plan_removal(game, removed)

    game.restart()
    for _ in range(3):
        done = game.ssh(team, "echo in")
        assert (done.returncode, done.stdout) == (255, ""), "the removed team logged in"
    game.jobs()
    assert game.of(ids) == [], "the removed team's job ran"
    assert game.state(team) == "error", "the removal was over: this showed nothing"
    until(lambda: game.state(team) is None, 60, "the start does not finish the removal")
    for other in busy:
        game.teardown(other)
    assert nothing_left(game)


def test_a_provision_cut_off_by_a_restart_is_finished_by_the_start(
    game: Container, teams: Teams
) -> None:
    for wait in (0, 0.3, 0.8):
        team = teams(12)
        assert game.call("POST", "/internal/provision", team.body)[0] == 202
        time.sleep(wait)
        game.restart()
        assert game.state(team) in ("provisioning", "ready")
        until(lambda t=team: game.state(t) == "ready", 60, "not finished")
        assert game.play(team, "echo in", team.players[-1]) == "in"
        game.teardown(team)
    assert nothing_left(game)


def test_a_teardown_cut_off_by_a_restart_is_finished(game: Container, teams: Teams) -> None:
    ends: list[str | None] = []
    for wait in (0.05, 0.2, 0.4, 0.8, 1.2):
        team = teams(4)
        game.provision(team)
        game.play(team, "touch here; sleep 600 >/dev/null 2>&1 </dev/null &")
        arguments = ("POST", "/internal/teardown", {"team_id": team.id})
        call = threading.Thread(target=game.call, args=arguments, kwargs={"quiet": True})
        call.start()
        time.sleep(wait)
        game.restart()
        call.join()
        until(lambda t=team: game.state(t) in (None, "ready"), 60, "neither removed nor whole")
        ends.append(game.state(team))
        if ends[-1] is None:
            assert game.ssh(team, "true").returncode == 255
        game.provision(team)
        assert game.play(team, "echo in") == "in"
        game.teardown(team)
    assert None in ends, "no restart fell into a teardown"
    assert nothing_left(game)


def test_what_a_dead_tool_left_in_the_account_database(game: Container, teams: Teams) -> None:
    team = teams(2)
    game.provision(team)
    before, (first, second) = uids(game, team), team.players
    # The lock of a tool that died, naming a process that exists.
    for name in ("passwd", "shadow", "group"):
        game.sh(f"printf 1 > /etc/{name}.lock")
    # One account without its line in the one file, one without its line in the other.
    cut = (
        "import sys\npath, name = sys.argv[1:]\nlines = open(path).readlines()\n"
        "open(path, 'w').writelines(line for line in lines if not line.startswith(name + ':'))"
    )
    game.python(cut, "/etc/shadow", first)
    game.python(cut, "/etc/passwd", second)
    assert game.ssh(team, "true", player=second).returncode == 255
    game.restart()
    game.provision(team)
    assert uids(game, team) == before
    for player in team.players:
        assert game.play(team, "id -un", player) == player
    game.python(cut, "/etc/shadow", first)
    game.python(cut, "/etc/passwd", second)
    game.teardown(team)
    assert first not in game.sh("cat /etc/passwd /etc/shadow /etc/group")
    late = teams(1)
    late.body["players"][0]["handle"] = second
    game.provision(late)
    assert game.play(late, "id -un") == second


def test_a_corrupt_record_stops_the_start(game: Container, teams: Teams) -> None:
    team = teams(1)
    game.provision(team)
    game.sh(f"printf '{{' > /var/lib/game/teams/{team.id}.json")
    docker("restart", "-t0", game.name)
    until(lambda: not game.running(), 20, "it came up")
    assert json.dumps(team.flag)[1:-1] not in game.logs()


def test_a_container_whose_process_limit_cannot_be_read_does_not_start(
    image: str, tmp_path: Path
) -> None:
    junk = tmp_path / "pids.max"
    junk.write_text("junk")
    container = Container(image)
    try:
        container.launch(f"--volume={junk}:/sys/fs/cgroup/pids.max:ro")
        until(lambda: not container.running(), 20, "it came up")
        assert container.logs() == (
            "no start: LimitUnknown: /sys/fs/cgroup/pids.max: neither a number nor max\n"
        )
    finally:
        container.remove()
