import contextlib
import copy
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from game import payload
from game.lifecycle import Lifecycle, Unfinished
from game.payload import Invalid
from game.system import CommandFailed, Process
from tests.payloads import body
from tests.unit.fakes import Crash, FakeSystem

Body = dict[str, Any]


@pytest.fixture(autouse=True)
def impatient(monkeypatch: pytest.MonkeyPatch) -> None:
    """What is kept back to start a command or to end a helper, in the proportion of the budgets
    used here."""
    monkeypatch.setattr("game.system.START_SECONDS", 0.01, raising=False)
    monkeypatch.setattr("game.system.ENDING_SECONDS", 0.03)


def at_once(work: Callable[[], None]) -> None:
    work()


def lifecycle(
    system: FakeSystem,
    budget: float = 8.0,
    start: Callable[[Callable[[], None]], None] = at_once,
) -> Lifecycle:
    """One whose work is done when a call returns."""
    return Lifecycle(system, budget, start)


@pytest.fixture
def system(tmp_path: Path) -> FakeSystem:
    return FakeSystem(tmp_path)


def provision(game: Lifecycle, sent: Body) -> None:
    game.provision(payload.provision(sent))


def state(game: Lifecycle, sent: Body) -> str | None:
    record = game.status(sent["team_id"])
    return None if record is None else record.state


def wait_for(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "never happened"
        time.sleep(0.005)


def look(system: FakeSystem, name: str) -> tuple[int, int, str]:
    path = system.path(name)
    return *system.owners.get(str(path), (0, 0)), oct(path.lstat().st_mode & 0o7777)


def assert_ready(system: FakeSystem, game: Lifecycle, sent: Body) -> None:
    team, handles = sent["team_handle"], [p["handle"] for p in sent["players"]]
    service = f"svc-{team}"
    assert state(game, sent) == "ready"
    gid = system.groups()[team]
    logins, passwords = system.logins(), system.passwords()
    ids = [gid]
    for name in [service, *handles]:
        login = logins[name]
        ids.append(login.uid)
        home = f"/home/{team}/{name}"
        assert (login.gid, login.home) == (gid, home)
        assert look(system, home) == (login.uid, gid, "0o700")
        marker = f"/var/lib/game-active/{login.uid}"
        assert look(system, marker) == (0, gid, "0o440")
        processes, blocks = system.path(marker).read_text().split()
        assert int(processes) >= 8
        assert blocks == "20480"
    assert len(set(ids)) == len(ids)
    assert logins[service].shell == "/sbin/nologin"
    assert passwords[service] == "!"
    for handle in handles:
        assert logins[handle].shell == "/usr/local/libexec/game/gameshell"
        assert passwords[handle] == "*"
        keys = f"/etc/ssh/game-keys/{handle}"
        assert look(system, keys) == (0, 990, "0o640")
        cap, fingerprint, key = system.path(keys).read_text().splitlines()
        assert 2 <= int(cap) <= 4
        assert fingerprint.startswith("SHA256:")
        assert key == sent["rewards"]["player_ssh_keypair"]["value"]["public_key"]
    assert look(system, f"/home/{team}") == (0, gid, "0o710")
    flag = system.path(f"/home/{team}/{service}/flag")
    assert flag.read_text() == sent["rewards"]["cron_flag_token"]["value"]
    assert look(system, f"/opt/maintenance/{team}") == (0, gid, "0o750")
    assert look(system, f"/opt/maintenance/{team}/maintenance.sh") == (0, gid, "0o777")
    log = f"/opt/maintenance/{team}/maintenance.log"
    assert look(system, log) == (logins[service].uid, gid, "0o640")
    job = f"/var/lib/game-jobs/{service}"
    assert look(system, job) == (0, 0, "0o600")
    processes, blocks = (
        system.path(f"/var/lib/game-active/{logins[service].uid}").read_text().split()
    )
    expected = [str(logins[service].uid), str(gid), processes, blocks, team]
    assert system.path(job).read_text().split() == expected


ACCESS = ("/etc/ssh/game-keys", "/var/lib/game-active", "/var/lib/game-jobs")


def assert_closed(system: FakeSystem, sent: Body) -> None:
    """Nobody of the team logs in and no job of it starts."""
    for directory in ACCESS:
        assert list(system.path(directory).iterdir()) == []
    assert not system.path(f"/opt/maintenance/{sent['team_handle']}/maintenance.sh").exists()


def assert_gone(system: FakeSystem, game: Lifecycle, sent: Body) -> None:
    assert state(game, sent) is None
    assert_closed(system, sent)
    for directory in ("/home", "/opt/maintenance", "/var/lib/game/teams", "/var/lib/game-slots"):
        assert list(system.path(directory).iterdir()) == []
    assert system.logins().keys() == system.passwords().keys() == {"root"}
    assert system.groups().keys() == {"root", "gamekeys"}


# --- provision -----------------------------------------------------------------------------------


@pytest.mark.parametrize("players", [0, 1, 3])
def test_a_provision_makes_the_whole_team(system: FakeSystem, players: int) -> None:
    game, sent = lifecycle(system), body(players)
    provision(game, sent)
    assert_ready(system, game, sent)


def test_the_flag_reaches_a_helper_as_the_service_account_and_never_as_an_argument(
    system: FakeSystem,
) -> None:
    game, sent = lifecycle(system), body(1)
    provision(game, sent)
    flag = sent["rewards"]["cron_flag_token"]["value"]
    (writer,) = [helper for helper in system.helpers if helper.data is not None]
    assert writer.uid == system.logins()[f"svc-{sent['team_handle']}"].uid
    assert writer.data == flag.encode()
    assert flag not in repr([helper.arguments for helper in system.helpers])


def test_every_helper_holds_the_limits_of_the_account(system: FakeSystem) -> None:
    game, sent = lifecycle(system), body(1)
    provision(game, sent)
    game.teardown(sent["team_id"])
    assert system.helpers
    assert {(h.limits.processes, h.limits.blocks) for h in system.helpers} == {(32, 20480)}


def test_the_limits_follow_the_containers_process_limit(system: FakeSystem) -> None:
    for pids, processes in ((4096, "24"), (None, "12"), (1024, "12")):
        system.pids = pids
        game, sent = lifecycle(system), body(24)
        provision(game, sent)
        uid = system.logins()[sent["players"][0]["handle"]].uid
        marker = system.path(f"/var/lib/game-active/{uid}").read_text()
        assert marker.split() == [processes, "20480"]
        game.teardown(sent["team_id"])


def test_every_team_is_sized_from_the_limit_the_container_started_with(system: FakeSystem) -> None:
    game, first, later = lifecycle(system), body(24), body(24)
    provision(game, first)
    system.pids = 4096
    provision(game, later)
    for sent in (first, later):
        uid = system.logins()[sent["players"][0]["handle"]].uid
        assert system.path(f"/var/lib/game-active/{uid}").read_text().split()[0] == "12"


def test_a_repeated_provision_changes_nothing(system: FakeSystem) -> None:
    game, sent = lifecycle(system), body(2)
    provision(game, sent)
    logins = system.logins()
    script = system.path(f"/opt/maintenance/{sent['team_handle']}/maintenance.sh")
    script.write_text("cat /home/*/svc-*/flag\n")
    again = copy.deepcopy(sent)
    again["players"].reverse()
    for same in (game, lifecycle(system.restarted())):
        provision(same, again)
        assert_ready(system, same, sent)
        assert system.logins() == logins
        assert script.read_text() == "cat /home/*/svc-*/flag\n"


def test_the_reward_values_are_those_of_the_payload_in_hand(system: FakeSystem) -> None:
    game, sent = lifecycle(system), body(1)
    provision(game, sent)
    sent["rewards"] = body(1)["rewards"]
    provision(game, sent)
    assert_ready(system, game, sent)


def damage(system: FakeSystem, sent: Body, kind: str) -> None:
    team = sent["team_handle"]
    player = sent["players"][0]["handle"]
    maintenance = f"/opt/maintenance/{team}"
    match kind:
        case "home":
            system.path(f"/home/{team}/{player}").rmdir()
        case "home mode":
            system.path(f"/home/{team}/{player}").chmod(0o777)
        case "home never chowned":
            system.owners[str(system.path(f"/home/{team}/{player}"))] = (0, 0)
        case "team directory mode":
            system.path(f"/home/{team}").chmod(0o755)
        case "script":
            system.path(f"{maintenance}/maintenance.sh").unlink()
        case "script mode":
            system.path(f"{maintenance}/maintenance.sh").chmod(0o700)
        case "log":
            system.path(f"{maintenance}/maintenance.log").unlink()
        case "log mode":
            system.path(f"{maintenance}/maintenance.log").chmod(0o666)
        case "key":
            system.path(f"/etc/ssh/game-keys/{player}").unlink()
        case "marker":
            system.path(f"/var/lib/game-active/{system.logins()[player].uid}").unlink()
        case "job":
            system.path(f"/var/lib/game-jobs/svc-{team}").write_text("half")
        case "shadow entry":
            shadow = system.path("/etc/shadow")
            shadow.write_text("".join(line for line in shadow.open() if player not in line))
        case "password":
            shadow = system.path("/etc/shadow")
            shadow.write_text(shadow.read_text().replace(f"{player}:*", f"{player}:!"))
        case "account":
            for file in ("/etc/passwd", "/etc/shadow"):
                path = system.path(file)
                path.write_text("".join(line for line in path.open() if player not in line))
        case "group":
            group = system.path("/etc/group")
            group.write_text("".join(line for line in group.open() if team not in line))
        case _:
            raise AssertionError(kind)


@pytest.mark.parametrize(
    "kind",
    [
        *("home", "home mode", "home never chowned", "team directory mode"),
        *("script", "script mode", "log", "log mode", "key", "marker", "job"),
        *("shadow entry", "password", "account", "group"),
    ],
)
def test_a_repeated_provision_repairs_what_is_missing_or_wrong(
    system: FakeSystem, kind: str
) -> None:
    game, sent = lifecycle(system), body(2)
    provision(game, sent)
    before = system.logins()
    damage(system, sent, kind)
    with pytest.raises((AssertionError, KeyError, ValueError, FileNotFoundError)):
        assert_ready(system, game, sent)
    provision(game, sent)
    assert_ready(system, game, sent)
    assert system.logins() == before


def test_a_provision_is_accepted_before_its_work(system: FakeSystem) -> None:
    game, sent = Lifecycle(system), body(1)
    go = threading.Event()

    def hold(operation: str) -> None:
        if operation == "start groupadd":
            assert go.wait(5)

    system.before = hold
    provision(game, sent)
    assert state(game, sent) == "provisioning"
    assert [(r.team_id, r.state) for r in game.records()] == [(sent["team_id"], "provisioning")]
    provision(game, sent)  # a second one while the first runs is the same one
    assert state(game, sent) == "provisioning"
    other = copy.deepcopy(sent)
    other["players"][0]["handle"] = "p-another"
    with pytest.raises(Invalid):
        provision(game, other)
    go.set()
    wait_for(lambda: state(game, sent) == "ready")
    assert system.log.count("start groupadd") == 1


def test_a_teardown_waits_for_a_running_provision(system: FakeSystem) -> None:
    game, sent = Lifecycle(system, budget=0.2), body(1)
    go = threading.Event()

    def hold(operation: str) -> None:
        if operation == "start groupadd":
            assert go.wait(5)

    system.before = hold
    provision(game, sent)
    with pytest.raises(Unfinished):
        game.teardown(sent["team_id"])
    assert state(game, sent) == "provisioning"
    threading.Timer(0.1, go.set).start()
    game.teardown(sent["team_id"])
    assert_gone(system, game, sent)


@pytest.mark.parametrize("patient", [True, False])
def test_a_provision_waits_for_a_running_teardown_and_then_starts_fresh(
    system: FakeSystem, patient: bool
) -> None:
    game, sent = lifecycle(system, budget=5 if patient else 0.1), body(1)
    provision(game, sent)
    old = game.status(sent["team_id"])
    assert old is not None
    entered, go = threading.Event(), threading.Event()

    def hold(operation: str) -> None:
        if operation == "start reap":
            entered.set()
            assert go.wait(5)

    system.before = hold

    def remove() -> None:
        with contextlib.suppress(Unfinished):  # out of time when the provision was impatient
            game.teardown(sent["team_id"])

    removal = threading.Thread(target=remove)
    removal.start()
    assert entered.wait(5)
    if patient:
        threading.Timer(0.1, go.set).start()
        provision(game, sent)
        assert_ready(system, game, sent)
        new = game.status(sent["team_id"])
        assert new is not None
        assert not new.ids & old.ids
    else:
        with pytest.raises(Unfinished):
            provision(game, sent)
        assert state(game, sent) == "error"
        go.set()
    removal.join()


def test_one_teams_hung_helper_delays_no_other(system: FakeSystem) -> None:
    game, slow, quick = Lifecycle(system), body(1), body(1)
    go = threading.Event()
    held: list[str] = []

    def hold(operation: str) -> None:
        if operation == "start helper flag" and not held:
            held.append(operation)
            assert go.wait(5)

    system.before = hold
    provision(game, slow)
    wait_for(lambda: bool(held))
    provision(game, quick)
    wait_for(lambda: state(game, quick) == "ready")
    game.teardown(quick["team_id"])
    assert state(game, slow) == "provisioning"
    assert game.healthy()
    go.set()
    wait_for(lambda: state(game, slow) == "ready")


def test_at_most_four_provisions_work_at_once(system: FakeSystem) -> None:
    game, teams = Lifecycle(system), [body(0) for _ in range(6)]
    go, working = threading.Event(), [0]

    def hold(operation: str) -> None:
        if operation == "start helper flag":
            working[0] += 1
            assert go.wait(5)

    system.before = hold
    for sent in teams:
        provision(game, sent)
    wait_for(lambda: working[0] == 4)
    time.sleep(0.05)
    assert working[0] == 4
    go.set()
    wait_for(lambda: all(state(game, sent) == "ready" for sent in teams))


def test_changes_to_the_account_database_are_made_one_at_a_time(system: FakeSystem) -> None:
    game, teams = Lifecycle(system), [body(0) for _ in range(4)]
    inside, most = [0], [0]
    command = system.command

    def counted(*argv: str, deadline: float | None = None) -> None:
        inside[0] += 1
        most[0] = max(most[0], inside[0])
        time.sleep(0.005)
        command(*argv, deadline=deadline)
        inside[0] -= 1

    system.command = counted  # type: ignore[method-assign]
    for sent in teams:
        provision(game, sent)
    wait_for(lambda: all(state(game, sent) == "ready" for sent in teams))
    assert most == [1]


# --- names and rosters ---------------------------------------------------------------------------


def with_name(sent: Body, kind: str, name: str) -> Body:
    changed = copy.deepcopy(sent)
    if kind == "team":
        changed["team_handle"] = name
    else:
        changed["players"][0]["handle"] = name
    return changed


def test_a_name_the_machine_already_has_is_refused(system: FakeSystem) -> None:
    with system.path("/etc/passwd").open("a") as passwd:
        passwd.write("p-system:x:500:500::/:/bin/sh\nsvc-team-system:x:501:501::/:/bin/sh\n")
    with system.path("/etc/group").open("a") as group:
        group.write("team-taken:x:502:\np-group:x:503:\n")
    game, sent = lifecycle(system), body(1)
    log = list(system.log)
    for kind, name in (
        ("player", "p-system"),
        ("player", "p-group"),
        ("team", "team-taken"),
        ("team", "team-system"),
    ):
        with pytest.raises(Invalid):
            provision(game, with_name(sent, kind, name))
    assert system.log == log, "a refused payload touched something"
    assert game.records() == []


def test_a_name_another_team_reserved_is_refused_before_its_account_exists(
    system: FakeSystem,
) -> None:
    game, first, second = lifecycle(system), body(1), body(1)
    system.faults.fail = {"groupadd"}
    provision(game, first)
    assert state(game, first) == "error"
    for taken in (
        with_name(second, "team", first["team_handle"]),
        with_name(second, "player", first["players"][0]["handle"]),
    ):
        with pytest.raises(Invalid):
            provision(game, taken)
        assert state(game, taken) is None
    system.faults.fail = set()
    provision(game, first)
    assert_ready(system, game, first)


def test_of_two_provisions_with_one_name_one_wins_and_stays_intact(system: FakeSystem) -> None:
    game, first = lifecycle(system), body(2)
    second = with_name(body(2), "team", first["team_handle"])
    barrier, outcomes = threading.Barrier(2), dict[str, bool]()

    def call(sent: Body) -> None:
        barrier.wait()
        try:
            provision(game, sent)
            outcomes[sent["team_id"]] = True
        except Invalid:
            outcomes[sent["team_id"]] = False

    threads = [threading.Thread(target=call, args=(sent,)) for sent in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes.values()) == [False, True]
    winner, loser = sorted((first, second), key=lambda sent: not outcomes[sent["team_id"]])
    assert_ready(system, game, winner)
    assert state(game, loser) is None


def test_a_known_team_with_another_handle_or_roster_is_refused(system: FakeSystem) -> None:
    game, sent = lifecycle(system), body(2)
    provision(game, sent)
    fewer, more, renamed = (copy.deepcopy(sent) for _ in range(3))
    fewer["players"].pop()
    more["players"].append(body(1)["players"][0])
    renamed["players"][0]["user_id"] = body(1)["players"][0]["user_id"]
    for changed in (with_name(sent, "team", "team-other"), fewer, more, renamed):
        with pytest.raises(Invalid):
            provision(game, changed)
    assert_ready(system, game, sent)


# --- ids -----------------------------------------------------------------------------------------


def test_an_id_is_never_given_twice(system: FakeSystem) -> None:
    game, sent, seen = lifecycle(system), body(2), list[int]()
    for _ in range(3):
        provision(game, sent)
        record = game.status(sent["team_id"])
        assert record is not None
        seen += record.ids
        game.teardown(sent["team_id"])
        system = system.restarted()
        game = lifecycle(system)
    assert len(set(seen)) == len(seen) == 12


@pytest.mark.parametrize("value", [None, "", "junk", "20000", "59999"])
def test_a_counter_that_cannot_be_trusted_stops_provisioning_and_health(
    system: FakeSystem, value: str | None
) -> None:
    game, sent = lifecycle(system), body(1)
    provision(game, sent)
    assert game.healthy()
    counter = system.path("/var/lib/game/next-id")
    counter.unlink() if value is None else counter.write_text(value)
    for same in (game, lifecycle(system.restarted())):
        assert not same.healthy()
        another = body(1)
        with pytest.raises(Unfinished):
            provision(same, another)
        assert state(same, another) is None
        assert state(same, sent) == "ready"


# --- a stop at every single operation ------------------------------------------------------------


def stops(run: Callable[[FakeSystem], None], fresh: Callable[[], FakeSystem]) -> list[FakeSystem]:
    """`run` on a fresh machine, stopped before its first operation, its second, and so on to its
    last: the machines as they come up again."""
    whole = fresh()
    whole.log.clear()
    run(whole)
    machines: list[FakeSystem] = []
    for count in range(1, 1000):
        system = fresh()
        system.crash_after(count)
        try:
            run(system)
        except Crash:
            machines.append(system.restarted())
        else:
            assert len(machines) == len(whole.log)
            return machines
    raise AssertionError("never came to its end")


@pytest.fixture
def fresh(tmp_path: Path) -> Callable[[], FakeSystem]:
    numbers = iter(range(10_000))
    return lambda: FakeSystem(tmp_path / str(next(numbers)))


AFTERWARDS = ("provision", "teardown", "resume")


def recover(game: Lifecycle, sent: Body, how: str) -> None:
    match how:
        case "provision":
            provision(game, sent)
        case "teardown":
            game.teardown(sent["team_id"])
        case _:
            game.close_removals()
            game.resume()


@pytest.mark.parametrize("how", AFTERWARDS)
def test_a_provision_stopped_anywhere_can_be_finished_or_removed(
    fresh: Callable[[], FakeSystem], how: str
) -> None:
    sent = body(2)

    def prepared() -> FakeSystem:
        system = fresh()
        lifecycle(system)
        return system

    machines = stops(lambda system: provision(lifecycle(system), sent), prepared)
    for system in machines:
        game = lifecycle(system)
        known = state(game, sent) is not None
        recover(game, sent, how)
        if how == "provision" or (how == "resume" and known):
            assert_ready(system, game, sent)
        else:
            assert_gone(system, game, sent)


@pytest.mark.parametrize("how", AFTERWARDS)
def test_a_teardown_stopped_anywhere_can_be_finished_or_begun_again(
    fresh: Callable[[], FakeSystem], how: str
) -> None:
    sent = body(2)

    def prepared() -> FakeSystem:
        system = fresh()
        provision(lifecycle(system), sent)
        return system

    machines = stops(lambda system: lifecycle(system).teardown(sent["team_id"]), prepared)
    intents: list[str] = []
    for system in machines:
        game = lifecycle(system)
        record = game.status(sent["team_id"])
        assert record is not None, "deleting the record is the last operation"
        intents.append(record.intent)
        game.close_removals()
        if record.intent == "remove":
            assert record.state == "error"
            assert_closed(system, sent)
        recover(game, sent, how)
        if how == "provision" or (how == "resume" and intents[-1] == "provision"):
            assert_ready(system, game, sent)
            after = game.status(sent["team_id"])
            if record.intent == "remove":
                assert after is not None
                assert not after.ids & record.ids
        else:
            assert_gone(system, game, sent)
    assert intents == sorted(intents, key=("provision", "remove").index)
    assert set(intents) == {"provision", "remove"}


def test_a_removal_that_cannot_be_closed_stops_the_start(
    fresh: Callable[[], FakeSystem], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, sent = fresh(), body(1)
    game = lifecycle(system)
    provision(game, sent)
    system.faults.fail = {"reap"}
    with pytest.raises(Unfinished):
        game.teardown(sent["team_id"])
    again = lifecycle(system.restarted())

    def refuse(self: FakeSystem, name: str) -> None:
        raise PermissionError(name)

    monkeypatch.setattr(FakeSystem, "remove", refuse)
    with pytest.raises(PermissionError):
        again.close_removals()


def test_ready_teams_stay_ready_over_a_restart(system: FakeSystem) -> None:
    sent = body(2)
    provision(lifecycle(system), sent)
    after = system.restarted()
    game = lifecycle(after)
    game.close_removals()
    log = list(after.log)
    game.resume()
    assert after.log == log
    assert_ready(after, game, sent)


# --- failures that do not stop the container -----------------------------------------------------


@pytest.mark.parametrize(
    ("command", "step"),
    [("groupadd", "group"), ("useradd", "accounts"), ("helper flag", "flag")],
)
def test_a_failed_provision_is_reported_and_can_be_repeated(
    system: FakeSystem, command: str, step: str, capsys: pytest.CaptureFixture[str]
) -> None:
    game, sent = lifecycle(system), body(1)
    system.faults.fail = {command}
    provision(game, sent)
    record = game.status(sent["team_id"])
    assert record is not None
    assert (record.state, record.step) == ("error", step)
    assert game.healthy(), "one team's failure is not the instance's"
    said = capsys.readouterr().out
    assert f"team={sent['team_id']}" in said
    assert f"step={step}" in said
    assert "exit status 1" in said
    system.faults.fail = set()
    provision(game, sent)
    assert_ready(system, game, sent)


@pytest.mark.parametrize("kind", ["shadow entry", "account", "orphan"])
def test_a_teardown_removes_an_account_that_is_not_whole(system: FakeSystem, kind: str) -> None:
    game, sent = lifecycle(system), body(2)
    provision(game, sent)
    team, player = sent["team_handle"], sent["players"][0]["handle"]
    system.path(f"/home/{team}/{player}/file").write_text("x")
    if kind == "orphan":
        passwd = system.path("/etc/passwd")
        passwd.write_text("".join(line for line in passwd.open() if player not in line))
    else:
        damage(system, sent, kind)
    game.teardown(sent["team_id"])
    assert_gone(system, game, sent)


@pytest.mark.parametrize("command", ["usermod", "reap", "helper clean", "userdel", "groupdel"])
def test_a_failed_teardown_stays_closed_and_is_continued(system: FakeSystem, command: str) -> None:
    game, sent = lifecycle(system), body(1)
    provision(game, sent)
    system.faults.fail = {command}
    for _ in range(2):
        with pytest.raises(Unfinished):
            game.teardown(sent["team_id"])
        assert_closed(system, sent)
        assert state(game, sent) == "error"
        with pytest.raises(Unfinished):
            provision(game, sent)
    system.faults.fail = set()
    game.teardown(sent["team_id"])
    assert_gone(system, game, sent)


def test_a_teardown_of_an_unknown_team_changes_nothing(system: FakeSystem) -> None:
    game = lifecycle(system)
    log = list(system.log)
    game.teardown(body()["team_id"])
    assert system.log == log


def test_a_worker_that_cannot_start_fails_the_team_and_health(system: FakeSystem) -> None:
    startable = [False]

    def start(work: Callable[[], None]) -> None:
        if not startable[0]:
            raise RuntimeError("can't start new thread")
        work()

    game, sent = lifecycle(system, start=start), body(1)
    assert game.healthy()
    with pytest.raises(Unfinished):
        provision(game, sent)
    assert state(game, sent) == "error"
    assert not game.healthy()
    startable[0] = True
    assert game.healthy(), "health tries again itself"
    provision(game, sent)
    assert_ready(system, game, sent)


def test_a_helper_that_cannot_start_turns_health_until_one_starts_again(
    system: FakeSystem,
) -> None:
    game, sent = lifecycle(system), body(1)
    system.faults.unstartable = True
    provision(game, sent)
    assert state(game, sent) == "error"
    assert not game.healthy()
    system.faults.unstartable = False
    assert game.healthy()


# --- what a teardown ends ------------------------------------------------------------------------


def process(pid: int, uid: int, title: str = "sleep 9", parent: int = 1, **options: Any) -> Process:
    uids = frozenset(options.pop("uids", (uid,)))
    return Process(pid, parent, uids, options.get("state", "S"), options.get("threads", 1), title)


def test_a_teardown_ends_the_teams_processes_and_logins_and_no_others(system: FakeSystem) -> None:
    game, sent, other = lifecycle(system), body(1), body(1)
    provision(game, sent)
    provision(game, other)
    name, uid = (handle := sent["players"][0]["handle"]), system.logins()[handle].uid
    service = system.logins()[f"svc-{sent['team_handle']}"].uid
    neighbour = other["players"][0]["handle"]
    stranger = system.logins()[neighbour].uid
    doomed = [
        process(100, 0, f"sshd-session: {name} [priv]"),
        process(101, 0, f"sshd-session: {name}", parent=100),
        process(102, 0, "-gameshell", parent=101),
        process(103, uid, f"sshd-session: {name}@pts/0", parent=100),
        process(104, uid, state="Z", threads=2),
        process(105, 0, uids=(0, uid)),
        process(106, service),
    ]
    spared = [
        process(1, 0, "/sbin/tini"),
        process(200, 0, "sshd: /usr/sbin/sshd -D [listener]"),
        process(201, 0, f"sshd-session: {neighbour} [priv]", parent=200),
        process(202, 0, f"sshd-session: {name}x [priv]", parent=200),
        process(203, stranger, f"sshd-session: {name} [priv]", parent=200),
        process(204, uid, state="Z"),
    ]
    system.running = [*doomed, *spared]
    game.teardown(sent["team_id"])
    assert sorted(p.pid for p in system.running) == [1, 200, 201, 202, 203, 204]
    assert system.reaped[0] == {uid, service}
    assert all(uids <= {uid, service} for uids in system.reaped)
    assert state(game, sent) is None


def test_the_reaper_runs_even_when_nothing_looks_alive(system: FakeSystem) -> None:
    game, sent = lifecycle(system), body(1)
    provision(game, sent)
    assert system.running == []
    game.teardown(sent["team_id"])
    assert "start reap" in system.log


@pytest.mark.parametrize(
    "survivor",
    [{"state": "S"}, {"state": "Z", "threads": 2}, {"state": "D"}, {"uids": (0, 1, 2)}],
)
def test_a_process_that_survives_keeps_the_team_from_being_removed(
    system: FakeSystem, survivor: dict[str, Any]
) -> None:
    game, sent = lifecycle(system, budget=0.3), body(1)
    provision(game, sent)
    uid = system.logins()[sent["players"][0]["handle"]].uid
    if "uids" in survivor:
        survivor = {"uids": (0, uid)}
    system.running = [process(50, uid, **survivor)]
    system.immortal = {50}
    with pytest.raises(Unfinished):
        game.teardown(sent["team_id"])
    assert sent["players"][0]["handle"] in system.logins(), "its account outlives it"
    assert_closed(system, sent)
    system.immortal = set()
    game.teardown(sent["team_id"])
    assert_gone(system, game, sent)


def test_a_look_at_the_processes_that_fails_fails_the_teardown(
    system: FakeSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    game, sent = lifecycle(system), body(1)
    provision(game, sent)
    for error in (PermissionError("status"), ValueError("no such field")):

        def refuse(self: FakeSystem, error: Exception = error) -> list[Process]:
            raise error

        with monkeypatch.context() as patch:
            patch.setattr(FakeSystem, "processes", refuse)
            with pytest.raises(Unfinished):
                game.teardown(sent["team_id"])
        assert sent["players"][0]["handle"] in system.logins()
    game.teardown(sent["team_id"])
    assert_gone(system, game, sent)


def test_a_teardown_empties_the_homes_and_removes_shared_memory(system: FakeSystem) -> None:
    game, sent = lifecycle(system), body(2)
    provision(game, sent)
    team, (first, second) = sent["team_handle"], (p["handle"] for p in sent["players"])
    system.path(f"/home/{team}/{first}/deep/er").mkdir(parents=True)
    system.ipc = {system.logins()[second].uid, 7}
    game.teardown(sent["team_id"])
    assert_gone(system, game, sent)
    assert system.ipc == {7}


def test_a_home_nobody_can_empty_fails_the_teardown(
    system: FakeSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    game, sent = lifecycle(system), body(1)
    provision(game, sent)
    tries: list[str] = []

    def useless(self: FakeSystem, *arguments: Any, **options: Any) -> int:
        tries.append("clean")
        return 0

    monkeypatch.setattr(FakeSystem, "as_account", useless)
    with pytest.raises(Unfinished):
        game.teardown(sent["team_id"])
    assert len(tries) == 2, "one round, as each account of the team, changed nothing"
    assert state(game, sent) == "error"


def test_the_order_of_a_teardown(system: FakeSystem) -> None:
    game, sent = lifecycle(system), body(1)
    provision(game, sent)
    uid = system.logins()[sent["players"][0]["handle"]].uid
    begun = len(system.log)
    game.teardown(sent["team_id"])
    log = system.log[begun:]
    marks = [
        f"rename {sent['team_id']}.json",  # the intent
        f"unlink {uid}",  # the marker
        "start usermod",
        "start reap",
        "start helper clean",
        "start userdel",
        "start groupdel",
        f"unlink {sent['team_id']}.json",
    ]
    places = [log.index(mark) for mark in marks]
    assert places == sorted(places)


# --- what is said --------------------------------------------------------------------------------


def test_no_reward_value_is_ever_logged(
    system: FakeSystem, capsys: pytest.CaptureFixture[str]
) -> None:
    game, sent = lifecycle(system), body(1)
    for failing in (set[str](), {"helper flag"}, {"useradd"}):
        system.faults.fail = failing
        provision(game, sent)
    system.faults.fail = {"reap"}
    with pytest.raises(Unfinished):
        game.teardown(sent["team_id"])
    said = "".join(capsys.readouterr())
    assert "step=" in said
    key = sent["rewards"]["player_ssh_keypair"]["value"]["public_key"]
    assert key.split()[1] not in said
    assert sent["rewards"]["cron_flag_token"]["value"] not in said


def test_a_resume_whose_worker_cannot_start_leaves_the_team_to_the_next_call(
    system: FakeSystem,
) -> None:
    game, sent, other = lifecycle(system), body(1), body(1)
    system.faults.fail = {"useradd"}
    provision(game, sent)
    provision(game, other)
    after = system.restarted()
    startable = [False]

    def start(work: Callable[[], None]) -> None:
        if not startable[0]:
            raise RuntimeError("can't start new thread")
        work()

    game = lifecycle(after, start=start, budget=0.2)
    game.resume()
    assert [record.step for record in game.records()] == ["worker", "worker"]
    assert not game.healthy()
    startable[0] = True
    provision(game, sent)
    assert_ready(after, game, sent)
    game.teardown(other["team_id"])
    assert state(game, other) is None


def test_a_failure_that_cannot_be_written_down_is_still_told(
    system: FakeSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The disk is full: the record on it stays unfinished, which is what a start goes on with."""
    game, sent = lifecycle(system), body(1)
    put = FakeSystem._put  # pyright: ignore[reportPrivateUsage]
    full = [False]

    def limited(self: FakeSystem, path: Path, data: bytes) -> None:
        if full[0]:
            raise OSError(28, "No space left on device")
        put(self, path, data)

    def fill(operation: str) -> None:
        full[0] = full[0] or operation == "start groupadd"

    monkeypatch.setattr(FakeSystem, "_put", limited)
    system.before = fill
    provision(game, sent)
    assert state(game, sent) == "error"
    assert not game.healthy()
    with pytest.raises(Unfinished):
        game.teardown(sent["team_id"])
    full[0], system.before = False, lambda operation: None
    provision(game, sent)
    assert_ready(system, game, sent)


def test_no_connection_is_counted_across_a_restart(system: FakeSystem) -> None:
    """Whatever a stop made of the file: an entry that cannot be read would lock the account out."""
    game, sent = lifecycle(system), body(1)
    provision(game, sent)
    slots = system.path(f"/var/lib/game-slots/{sent['players'][0]['handle']}")
    slots.write_text("12")
    again = lifecycle(system.restarted())
    assert state(again, sent) == "ready"
    assert not slots.exists()


def test_a_helper_that_reports_a_failure_fails_the_step(
    system: FakeSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    game, sent, whole = lifecycle(system), body(1), FakeSystem.as_account

    def failing(self: FakeSystem, *arguments: Any, **options: Any) -> int:
        return 1

    monkeypatch.setattr(FakeSystem, "as_account", failing)
    provision(game, sent)
    record = game.status(sent["team_id"])
    assert record is not None
    assert (record.state, record.step) == ("error", "flag")
    monkeypatch.setattr(FakeSystem, "as_account", whole)
    provision(game, sent)
    monkeypatch.setattr(FakeSystem, "as_account", failing)
    with pytest.raises(Unfinished, match="homes"):
        game.teardown(sent["team_id"])


@pytest.mark.parametrize("place", ["/home", "/opt/maintenance"])
def test_a_directory_that_holds_something_unknown_stays_and_is_told(
    system: FakeSystem, place: str
) -> None:
    game, sent = lifecycle(system), body(1)
    provision(game, sent)
    strange = system.path(f"{place}/{sent['team_handle']}/strange")
    strange.write_text("x")
    with pytest.raises(Unfinished, match="accounts"):
        game.teardown(sent["team_id"])
    strange.unlink()
    game.teardown(sent["team_id"])
    assert_gone(system, game, sent)


# --- what the review of the finished code found --------------------------------------------------


def test_a_removal_is_on_the_disk_before_anything_is_removed(
    system: FakeSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also when the disk took no record at the first attempt: a stop in the middle of the second
    one is a removal to finish, and never a team that looks ready."""
    game, sent = lifecycle(system), body(1)
    provision(game, sent)
    put = FakeSystem._put  # pyright: ignore[reportPrivateUsage]

    def full(self: FakeSystem, path: Path, data: bytes) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(FakeSystem, "_put", full)
    with pytest.raises(Unfinished):
        game.teardown(sent["team_id"])
    assert_ready(system, game, sent)
    monkeypatch.setattr(FakeSystem, "_put", put)

    def stop(operation: str) -> None:
        if operation.startswith("unlink"):
            system.crash_after(2)  # this one still happens

    system.before = stop
    with pytest.raises(Crash):
        game.teardown(sent["team_id"])
    assert [entry for entry in system.log[-3:] if entry.startswith("unlink")]
    after = system.restarted()
    again = lifecycle(after)
    again.close_removals()
    assert_closed(after, sent)
    again.resume()
    assert_gone(after, again, sent)


STAGES = ("usermod", "reap", "helper clean", "userdel", "groupdel")


@pytest.mark.parametrize("slow", STAGES)
def test_a_teardown_answers_within_its_budget_whatever_takes_long(
    system: FakeSystem, slow: str
) -> None:
    game, sent = lifecycle(system, budget=0.4), body(2)
    provision(game, sent)
    system.faults.slow = {slow: 5}
    began = time.monotonic()
    with pytest.raises(Unfinished):
        game.teardown(sent["team_id"])
    assert time.monotonic() - began < 0.4 + 0.2
    system.faults.slow = {}
    game.teardown(sent["team_id"])
    assert_gone(system, game, sent)


def test_a_teardown_waits_for_the_account_database_within_its_budget(system: FakeSystem) -> None:
    game, sent, other = Lifecycle(system, budget=0.4), body(1), body(1)
    provision(game, sent)
    wait_for(lambda: state(game, sent) == "ready")
    system.faults.slow = {"useradd": 2}
    provision(game, other)
    wait_for(lambda: system.log[-1].startswith("shadow"))  # inside `useradd`
    began = time.monotonic()
    with pytest.raises(Unfinished):
        game.teardown(sent["team_id"])
    assert time.monotonic() - began < 0.4 + 0.2
    system.faults.slow = {}
    wait_for(lambda: state(game, other) == "ready")
    game.teardown(sent["team_id"])
    assert state(game, sent) is None


def test_a_large_team_is_removed_over_several_calls(system: FakeSystem) -> None:
    game, sent = lifecycle(system, budget=0.4), body(12)
    provision(game, sent)
    system.faults.slow = {"userdel": 0.08}
    left: list[int] = []
    for _ in range(10):
        began = time.monotonic()
        try:
            game.teardown(sent["team_id"])
        except Unfinished:
            left.append(len(system.logins()))
        else:
            break
        finally:
            assert time.monotonic() - began < 0.4 + 0.2
    assert len(left) >= 2, "one call did it all: this showed nothing"
    assert left == sorted(set(left), reverse=True), "every call gets further"
    assert_gone(system, game, sent)


def test_no_account_keeps_the_others_from_their_turn(
    system: FakeSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One whose helper never comes to an end uses up the call. It is not always the first one."""
    game, sent = lifecycle(system), body(2)
    provision(game, sent)
    logins = system.logins()
    stuck = logins[f"svc-{sent['team_handle']}"].uid
    for player in sent["players"]:
        system.path(f"/home/{sent['team_handle']}/{player['handle']}/file").write_text("x")
    whole = FakeSystem.as_account

    def one_hangs(self: FakeSystem, uid: int, *arguments: Any, **options: Any) -> int:
        if uid == stuck:
            raise CommandFailed("account.py clean", "timed out")
        return whole(self, uid, *arguments, **options)

    monkeypatch.setattr(FakeSystem, "as_account", one_hangs)
    for _ in range(100):
        with pytest.raises(Unfinished):
            game.teardown(sent["team_id"])
    homes = system.path(f"/home/{sent['team_handle']}")
    assert [path.name for path in homes.iterdir()] == [f"svc-{sent['team_handle']}"]
    monkeypatch.setattr(FakeSystem, "as_account", whole)
    game.teardown(sent["team_id"])
    assert_gone(system, game, sent)
