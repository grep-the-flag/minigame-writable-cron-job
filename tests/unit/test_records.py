import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from game.records import FIRST_ID, LAST_ID, Account, Counter, CounterError, Record, Store
from tests.unit.fakes import Crash, FakeSystem

TEAM = "3f1a0000-0000-4000-8000-00000000000a"


def record(team: str = TEAM, first: int = 30000) -> Record:
    return Record(
        team_id=team,
        handle="team-a",
        gid=first,
        service=Account("svc-team-a", first + 1),
        players=(Account("p-a", first + 2, "u-1"), Account("p-b", first + 3, "u-2")),
        public_key="ssh-ed25519 AAAA",
        flag="A" * 32,
    )


@pytest.fixture
def system(tmp_path: Path) -> FakeSystem:
    return FakeSystem(tmp_path)


@pytest.fixture
def store(system: FakeSystem) -> Store:
    return Store(system)


def test_a_record_survives_a_restart(system: FakeSystem, store: Store) -> None:
    store.save(record())
    assert Store(system).load() == {TEAM: record()}


def test_records_are_readable_by_root_alone(system: FakeSystem, store: Store) -> None:
    store.save(record())
    (file,) = system.path("/var/lib/game/teams").iterdir()
    assert file.name == f"{TEAM}.json"
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert stat.S_IMODE(file.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(file.parent.parent.stat().st_mode) == 0o700


def test_deleting_a_record_twice_is_fine(system: FakeSystem, store: Store) -> None:
    store.save(record())
    store.delete(TEAM)
    store.delete(TEAM)
    assert Store(system).load() == {}


def test_an_interrupted_write_leaves_the_record_before_it(system: FakeSystem, store: Store) -> None:
    store.save(record())
    changed = replace(record(), state="ready")
    for step in range(1, 100):
        system.crash_after(step)
        try:
            store.save(changed)
        except Crash:
            assert Store(system.restarted()).load()[TEAM].state in ("provisioning", "ready")
        else:
            break
    else:
        raise AssertionError("the write never came to its end")
    assert step > 2, "the write has no step it can be interrupted at"
    assert Store(system).load()[TEAM].state == "ready"
    assert len(list(system.path("/var/lib/game/teams").iterdir())) == 1


def test_a_record_that_cannot_be_read_stops_the_start(system: FakeSystem, store: Store) -> None:
    store.save(record())
    system.path(f"/var/lib/game/teams/{TEAM}.json").write_text("{")
    with pytest.raises(ValueError, match=TEAM):
        Store(system).load()


def test_whether_the_state_directory_takes_a_write(system: FakeSystem, store: Store) -> None:
    assert store.writable()
    if os.getuid() == 0:
        pytest.skip("root writes anywhere")
    system.path("/var/lib/game").chmod(0o500)
    try:
        assert not store.writable()
    finally:
        system.path("/var/lib/game").chmod(0o700)
    assert store.writable()


@pytest.fixture
def counter(system: FakeSystem, store: Store) -> Counter:
    return Counter(system)


def test_the_base_is_drawn_at_the_first_start_and_kept(
    system: FakeSystem, counter: Counter
) -> None:
    counter.start(set())
    (base,) = counter.take(1, set())
    Counter(system).start({base})
    assert counter.take(2, {base}) == [base + 1, base + 2]


def test_the_base_is_random_and_leaves_ten_thousand_ids(tmp_path: Path) -> None:
    drawn: list[int] = []
    for place in range(50):
        system = FakeSystem(tmp_path / str(place))
        Store(system)
        counter = Counter(system)
        counter.start(set())
        drawn += counter.take(1, set())
    assert len(set(drawn)) > 40
    assert min(drawn) >= FIRST_ID == 20000
    assert max(drawn) <= LAST_ID - 10000 == 49999


@pytest.mark.parametrize(("top", "base"), [(False, 20000), (True, 49999)])
def test_both_ends_of_the_range_the_base_is_drawn_from(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, top: bool, base: int
) -> None:
    def pick(below: int) -> int:
        return below - 1 if top else 0

    monkeypatch.setattr("secrets.randbelow", pick)
    system = FakeSystem(tmp_path)
    Store(system)
    counter = Counter(system)
    counter.start(set())
    assert counter.take(1, set()) == [base]


def test_an_id_is_recorded_as_used_before_it_is_handed_out(
    system: FakeSystem, counter: Counter
) -> None:
    counter.start(set())
    ids = counter.take(3, set())
    assert int(system.path("/var/lib/game/next-id").read_text()) == ids[-1] + 1


def at(system: FakeSystem, value: str) -> None:
    system.path("/var/lib/game/next-id").write_text(value)


@pytest.mark.parametrize(
    "value",
    ["", "x", "-1", "30000.5", "19999", "60001", "999999999", "30005", " 30006", "30006x"],
)
def test_a_counter_that_cannot_be_right_refuses(
    system: FakeSystem, counter: Counter, value: str
) -> None:
    at(system, value)
    for refuse in (lambda: counter.start({30005}), lambda: counter.take(1, {30005})):
        with pytest.raises(CounterError):
            refuse()
    assert not counter.valid({30005})


def test_a_missing_counter_refuses_while_an_id_is_held(counter: Counter) -> None:
    with pytest.raises(CounterError):
        counter.start({30005})
    with pytest.raises(CounterError):
        counter.take(1, set())
    assert not counter.valid(set())


def test_an_exhausted_counter_refuses(system: FakeSystem, counter: Counter) -> None:
    at(system, "59998")
    assert counter.valid(set())
    with pytest.raises(CounterError):
        counter.take(3, set())
    assert counter.take(2, set()) == [59998, 59999]
    assert not counter.valid({59999})
    with pytest.raises(CounterError):
        counter.take(1, {59999})


def test_a_counter_above_every_id_is_valid(system: FakeSystem, counter: Counter) -> None:
    at(system, "30006")
    counter.start({30005})
    assert counter.valid({30005})
    assert counter.take(1, {30005}) == [30006]
