"""The game itself: a job that runs as the team's service account, and a script the team may
write."""

import re
import subprocess
import time
from collections.abc import Callable

import pytest

from tests.image.container import PYTHON, Container, Team, until
from tests.image.test_access import STORM, reach_nothing

Teams = Callable[..., Team]


def write_script(game: Container, team: Team, text: str) -> None:
    """As a player does it."""
    done = game.ssh(team, f"cat > {team.script}", data=f"#!/bin/sh\n{text}\n")
    assert done.returncode == 0, done.stderr


def test_the_game_is_won_the_way_it_is_meant(game: Container, teams: Teams) -> None:
    """Find the script, have it print the flag, wait for the minute, read the log. Cron is the real
    one, and what the job is allowed is looked at from inside it."""
    team, other = teams(2), teams(1)
    game.provision(team, other)
    reach_nothing(game, team, other)
    assert game.ssh(team, f"cat {team.home(team.service)}/flag").returncode != 0
    assert game.ssh(team, "cat /opt/maintenance/*/maintenance.sh").returncode != 0, "not listed"

    write_script(
        game,
        team,
        "echo job $(id -un) $(umask) $(ulimit -Hu) $(ulimit -Hf) $PWD $HOME\n"
        "grep -E '^(Uid|Gid|Groups)' /proc/$$/status\n"
        "for raise in '-u 33' '-Hu 33' '-f 20481'; do\n"
        '    (ulimit $raise) 2>/dev/null && echo raised "$raise"\n'
        "done\n"
        "ls -l /proc/$$/fd | grep -c pipe\n"
        "cat ~/flag",
    )
    said = until(
        lambda: (text := game.play(team, f"cat {team.log}")) and team.flag in text and text,
        75,
        "the flag never came",
    )
    lines = [" ".join(line.split()) for line in said.splitlines()]
    uid, gid = game.ids(team.service).split(":")
    home = team.home(team.service)
    assert f"job {team.service} 0077 32 20480 {home} {home}" in lines
    assert f"Uid: {' '.join([uid] * 4)}" in lines
    assert f"Gid: {' '.join([gid] * 4)}" in lines
    assert "Groups:" in lines, "none beside its own"
    assert not [line for line in lines if line.startswith("raised")]
    assert "0" in lines, "no descriptor of cron's or the server's reaches a job"
    assert uid != "0"

    reach_nothing(game, team, other)
    reach_nothing(game, other, team)


def test_the_shipped_script_says_who_runs_it(shared: Container, teams: Teams) -> None:
    team = teams(1)
    shared.provision(team)
    shared.jobs()
    said = until(lambda: shared.play(team, f"cat {team.log}"), 10, "nothing in the log")
    assert re.search(rf"^[-0-9]+ [:0-9]+ maintenance started as {team.service}$", said, re.M)
    shared.teardown(team)


def test_a_job_runs_as_the_service_account_and_as_nobody_else(
    shared: Container, teams: Teams
) -> None:
    team = teams(1)
    shared.provision(team)
    write_script(shared, team, "exec sleep 600")
    job_file = f"/var/lib/game-jobs/{team.service}"
    shared.sh(f"cp {job_file} /var/lib/game-jobs/.{team.service}.new")  # one that is being written
    shared.jobs()
    shared.sh(f"rm /var/lib/game-jobs/.{team.service}.new")
    (job,) = until(
        lambda: [p for p in shared.processes() if p["title"] == "sleep 600"], 10, "no job runs"
    )
    uid, gid = shared.ids(team.service).split(":")
    assert (job["effective"], job["real"], job["saved"], job["group"]) == (uid, uid, uid, gid)
    shared.teardown(team)


def test_one_team_cannot_stop_the_jobs_of_the_others(game: Container, teams: Teams) -> None:
    """A service account that stops whatever becomes it: were cron's own child one of those, cron
    would stand still with it."""
    team, other = teams(1), teams(1)
    game.provision(team, other)
    stop = "import os, signal\\nwhile True: os.kill(-1, signal.SIGSTOP)"
    write_script(game, team, f"exec {PYTHON} -I -c \"$(printf '{stop}')\"")
    write_script(game, other, "date +%H:%M")
    uid = game.ids(team.service).split(":")[0]
    until(lambda: game.of([uid]), 75, "the stopping job never ran")

    def minutes() -> set[str]:
        return set(game.play(other, f"cat {other.log}").split())

    before = minutes()
    until(lambda: len(minutes() - before) >= 2, 150, "the other team's job stopped")
    assert [p for p in game.of([uid]) if "SIGSTOP" in p["title"]], "it ran all the while"
    crond = [p for p in game.processes() if p["title"].startswith("/usr/sbin/crond")]
    assert [p["state"] for p in crond] == ["S"]


def test_jobs_that_never_end_do_not_pile_up(shared: Container, teams: Teams) -> None:
    team = teams(1)
    shared.provision(team)
    uid = shared.ids(team.service).split(":")[0]
    for text in ("while :; do sleep 1; done", STORM):
        write_script(shared, team, text)
        shared.jobs(40)
        time.sleep(2)
        # One above the limit, for a job that came exactly at it. The account has no connections,
        # so it stays far inside what it is allowed altogether.
        assert 1 < len(shared.of([uid])) <= 32 + 1
    assert shared.play(team, "echo in") == "in", "the players have limits of their own"
    shared.teardown(team)
    assert shared.of([uid]) == []


SPY = """
import os, sys, time
secrets = sys.stdin.read().split()
seen, end = set(), time.time() + 12
while time.time() < end:
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            for kind in ("cmdline", "environ"):
                try:
                    text = open(f"/proc/{pid}/{kind}", errors="replace").read()
                except OSError:
                    continue
                for secret in secrets:
                    if secret in text:
                        print("FOUND", kind, text.replace(chr(0), " ")[:200])
                for word in ("account.py\\0flag", "useradd", "account.py\\0clean", "game-active"):
                    if word in text:
                        seen.add(word)
print(sorted(seen))
"""


@pytest.mark.parametrize("user", ["root", "player"])
def test_no_secret_is_ever_in_a_command_line_or_environment(
    game: Container, teams: Teams, user: str
) -> None:
    """Every player can read every command line."""
    watcher, watched = teams(1), [teams(2) for _ in range(4)]
    game.provision(watcher)
    secrets = [game.token]
    for team in watched:
        key = team.body["rewards"]["player_ssh_keypair"]["value"]["public_key"]
        secrets += [team.flag, key.split()[1]]
    command = {
        "root": ["docker", "exec", "-i", game.name, "python3", "-I", "-c", SPY],
        "player": [*game.command(watcher), f"{PYTHON} -I -c '{SPY.replace(chr(39), chr(34))}'"],
    }[user]
    spy = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert spy.stdin
    assert spy.stdout
    spy.stdin.write(" ".join(secrets))
    spy.stdin.close()
    time.sleep(1)
    for team in watched:
        game.provision(team)
        game.jobs()
        game.teardown(team)
    said = spy.stdout.read().strip()
    assert spy.wait() == 0
    assert "FOUND" not in said
    assert "account.py\\x00flag" in said, "it saw the helper that writes the flag"


def test_no_secret_is_in_the_log(game: Container, teams: Teams) -> None:
    team = teams(1)
    game.provision(team)
    game.play(team, "true")
    game.teardown(team)
    said = game.logs()
    assert f"lifecycle /internal/provision team={team.id} status=202" in said
    key = team.body["rewards"]["player_ssh_keypair"]["value"]["public_key"].split()[1]
    for secret in (game.token, team.flag, key):
        assert secret not in said
