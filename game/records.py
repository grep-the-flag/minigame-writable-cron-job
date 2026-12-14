"""What survives a stop: a record for every team, and the number of the next id.

A record is written before the first step of a provision and deleted after the last of a teardown,
so that a stop between any two steps leaves a team that can still be provisioned or removed."""

import json
import secrets
from dataclasses import asdict, dataclass
from typing import Any

from game.system import System

STATE = "/var/lib/game"
TEAMS = f"{STATE}/teams"
COUNTER = f"{STATE}/next-id"

# User and group ids the game hands out: above the system's, below `nobody`, and inside a default
# user-namespace remap.
FIRST_ID = 20000
LAST_ID = 59999
# What a base drawn at random leaves above itself.
ROOM = 10000


class CounterError(Exception):
    """The id counter cannot be trusted, and an id given twice would hand an account's processes
    and files to the next one: nothing is provisioned."""


@dataclass(frozen=True)
class Account:
    name: str
    uid: int
    user_id: str | None = None  # `None` for the team's service account


@dataclass(frozen=True)
class Record:
    team_id: str
    handle: str
    gid: int
    service: Account
    players: tuple[Account, ...]
    public_key: str
    flag: str
    intent: str = "provision"  # or `remove`, which never changes back
    state: str = "provisioning"  # or `ready`, `error`
    step: str | None = None  # the one that failed

    @property
    def accounts(self) -> tuple[Account, ...]:
        return (self.service, *self.players)

    @property
    def names(self) -> set[str]:
        return {self.handle, *(account.name for account in self.accounts)}

    @property
    def ids(self) -> set[int]:
        return {self.gid, *(account.uid for account in self.accounts)}


class Store:
    def __init__(self, system: System) -> None:
        self._system = system
        for directory in (STATE, TEAMS):
            system.directory(directory, 0o700)

    def load(self) -> dict[str, Record]:
        """Every record. One that cannot be read stops the start: it names accounts that may still
        be open."""
        records: dict[str, Record] = {}
        for path in sorted(self._system.path(TEAMS).iterdir()):
            if path.suffix != ".json":  # what a write was interrupted at
                self._system.remove(f"{TEAMS}/{path.name}")
                continue
            try:
                records[path.stem] = _record(json.loads(path.read_bytes()))
            except (ValueError, KeyError, TypeError) as error:
                raise ValueError(f"record {path.name}: {type(error).__name__}") from None
        return records

    def save(self, record: Record) -> None:
        self._system.write(_file(record.team_id), json.dumps(asdict(record)).encode(), 0o600)

    def delete(self, team: str) -> None:
        self._system.remove(_file(team))

    def writable(self) -> bool:
        try:
            self._system.write(f"{STATE}/health", b"ok", 0o600)
        except OSError:
            return False
        return True


def _file(team: str) -> str:
    return f"{TEAMS}/{team}.json"


def _record(fields: dict[str, Any]) -> Record:
    service = Account(**fields.pop("service"))
    players = tuple(Account(**player) for player in fields.pop("players"))
    return Record(service=service, players=players, **fields)


class Counter:
    """The next id that was never handed out. `held` is every id in the game's range that a record,
    an account or a group holds now."""

    def __init__(self, system: System) -> None:
        self._system = system

    def start(self, held: set[int]) -> None:
        """The container's first start draws the base: the kernel counts an account's processes by
        number for the whole host, so two games counting from the same base would spend each other's
        limits."""
        if self._system.exists(COUNTER) or held:
            self._next(held)
        else:
            self._write(FIRST_ID + secrets.randbelow(LAST_ID - ROOM - FIRST_ID + 1))

    def take(self, count: int, held: set[int]) -> list[int]:
        first = self._next(held)
        if first + count - 1 > LAST_ID:
            raise CounterError("not enough ids left")
        self._write(first + count)
        return list(range(first, first + count))

    def valid(self, held: set[int]) -> bool:
        """Whether the smallest team there is still gets its two ids."""
        try:
            return self._next(held) < LAST_ID
        except CounterError:
            return False

    def _next(self, held: set[int]) -> int:
        try:
            text = self._system.path(COUNTER).read_text("ascii")
        except OSError, UnicodeDecodeError:
            raise CounterError("the id counter cannot be read") from None
        if not text.isdigit() or not FIRST_ID <= int(text) <= LAST_ID + 1:
            raise CounterError("the id counter holds no id")
        if held and int(text) <= max(held):
            raise CounterError("the id counter is behind an id in use")
        return int(text)

    def _write(self, value: int) -> None:
        self._system.write(COUNTER, str(value).encode("ascii"), 0o600)
