"""What the framework asks for: a team put onto the instance, its state, and its removal.

Every team has a record on the disk, written before the first step of a provision and deleted after
the last of a teardown (`records.py`). Both are lists of steps that look at what is there and do
what is missing, so either can follow a stop at any point of the other.
"""

import base64
import contextlib
import hashlib
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import replace

from game.limits import Limits, limits
from game.payload import Invalid, Provision
from game.records import FIRST_ID, LAST_ID, Account, Counter, CounterError, Record, Store
from game.system import ENDING_SECONDS, LIBEXEC, CommandFailed, Login, Process, System

HOMES = "/home"
KEYS = "/etc/ssh/game-keys"
SLOTS = "/var/lib/game-slots"
ACTIVE = "/var/lib/game-active"
JOBS = "/var/lib/game-jobs"
MAINTENANCE = "/opt/maintenance"
GAMESHELL = f"{LIBEXEC}/gameshell"

# The process limit the manifest asks for, for a container that runs without one.
PIDS = 1024
WORKERS = 4
# How long one helper of an account may take.
HELPER_SECONDS = 5.0
# `account.py clean` says with it that it changed something.
CHANGED = 3

Step = tuple[str, Callable[[], None]]


class Unfinished(Exception):
    """The call did not get to its end and can be repeated: `5xx`."""


def log(line: str) -> None:
    sys.stdout.write(f"{line}\n")  # one write: the threads' lines do not mix
    sys.stdout.flush()


def in_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True).start()


class Lifecycle:
    def __init__(
        self,
        system: System,
        budget: float = 8.0,
        start: Callable[[Callable[[], None]], None] = in_thread,
    ) -> None:
        self._system = system
        self._budget = budget
        self._start = start
        self._startable = True
        self._workers = threading.Semaphore(WORKERS)
        # Guards everything below it; a team's entry in `_busy` is that team's lock.
        self._lock = threading.Condition()
        self._busy: dict[str, Provision | None] = {}  # `None` while the team is being removed
        # Read once, and every team is sized from it. Without it the container does not start.
        limit = system.pids_max()
        self._pids = PIDS if limit is None else limit
        self._prepare()
        self._store = Store(system)
        self._records = self._store.load()
        self._counter = Counter(system)
        try:
            self._counter.start(self._held())
        except CounterError as error:
            log(f"no team can be provisioned: {error}")

    def _prepare(self) -> None:
        keepers = self._system.groups()["gamekeys"]
        self._system.directory(HOMES, 0o711)
        self._system.directory(MAINTENANCE, 0o711)
        self._system.directory(ACTIVE, 0o711)
        self._system.directory(JOBS, 0o700)
        self._system.directory(KEYS, 0o750, gid=keepers)
        self._system.directory(SLOTS, 0o770, gid=keepers)
        # No connection outlives the container, and a file a stop cut short would be read as none
        # left for its account.
        for path in self._system.path(SLOTS).iterdir():
            self._system.remove(f"{SLOTS}/{path.name}")

    # --- what the framework calls -------------------------------------------------------------

    def status(self, team: str) -> Record | None:
        with self._lock:
            return self._records.get(team)

    def records(self) -> list[Record]:
        with self._lock:
            return list(self._records.values())

    def healthy(self) -> bool:
        """Whether a provision that came now would be worked on. One team's failure is not the
        instance's."""
        with self._lock:
            counts = self._counter.valid(self._held())
            writable = counts and self._store.writable()
        return writable and self._can_work()

    def _can_work(self) -> bool:
        if not (self._startable and self._system.startable):
            try:
                self._begin(lambda: None)
                self._system.command("/bin/true")
            except Unfinished, CommandFailed:
                return False
        return True

    def provision(self, request: Provision) -> None:
        """Accept a team: its names and ids are reserved and its record is on the disk when this
        returns; the rest is done by a worker."""
        deadline = time.monotonic() + self._budget
        if not self._take(request.team_id, request, deadline):
            return
        try:
            record = self.status(request.team_id)
            if record is not None and record.intent == "remove":
                self._remove(record, deadline)
            record = self._reserve(request)
        except BaseException:
            self._release(request.team_id)
            raise
        self._hand_over(record)

    def teardown(self, team: str) -> None:
        deadline = time.monotonic() + self._budget
        self._take(team, None, deadline)
        try:
            record = self.status(team)
            if record is not None:
                self._remove(record, deadline)
        finally:
            self._release(team)

    # --- what the start does ------------------------------------------------------------------

    def close_removals(self) -> None:
        """Before anybody can log in: a removal that was interrupted may have left the team's keys
        and its job in place. If they cannot be taken away now, nothing may start."""
        for record in self.records():
            if record.intent == "remove":
                self._close(record)

    def resume(self) -> None:
        """Finish what a stop interrupted, without waiting for the framework to ask again. It is
        not heard yet: no team is being worked on."""
        for record in self.records():
            removing = record.intent == "remove"
            if removing or record.state != "ready":
                self._take(record.team_id, None if removing else _request(record), 0)
                with contextlib.suppress(Unfinished):  # recorded, and health says it
                    self._hand_over(record)

    # --- one team at a time -------------------------------------------------------------------

    def _take(self, team: str, work: Provision | None, deadline: float) -> bool:
        """Take the team's lock. `False`: the same provision is running already."""
        with self._lock:
            while team in self._busy:
                running = self._busy[team]
                if work is not None and running is not None:
                    _same_team(work, running.team_handle, set(running.players))
                    return False
                if not self._lock.wait(deadline - time.monotonic()):
                    raise Unfinished("the team is still being worked on")
            self._busy[team] = work
            return True

    def _release(self, team: str) -> None:
        with self._lock:
            del self._busy[team]
            self._lock.notify_all()

    def _begin(self, work: Callable[[], None]) -> None:
        try:
            self._start(work)
        except RuntimeError:
            self._startable = False
            raise Unfinished("no worker can be started") from None
        self._startable = True

    def _hand_over(self, record: Record) -> None:
        """Give the team's lock to a worker. It is released here or there, never by the caller."""

        def work() -> None:
            try:
                with self._workers:
                    if record.intent == "remove":
                        self._remove(record, time.monotonic() + self._budget)
                    else:
                        self._converge(record)
            except Unfinished:
                pass  # said and recorded where it happened
            finally:
                self._release(record.team_id)

        try:
            self._begin(work)
        except Unfinished:
            self._fail(record, "worker")
            self._release(record.team_id)
            raise

    def _keep(self, record: Record) -> None:
        with self._lock:
            self._store.save(record)
            self._records[record.team_id] = record

    def _run(self, record: Record, steps: Iterable[Step]) -> None:
        """The steps in order. The first that fails is recorded and ends it."""
        for step, work in steps:
            try:
                work()
            except Exception as error:
                # What a command says of itself, and of anything else only what kind it was: an
                # error's own text could quote what it was working on.
                reason = str(error) if isinstance(error, CommandFailed) else type(error).__name__
                log(f"failed {record.intent} team={record.team_id} step={step} {reason}")
                self._fail(record, step)
                raise Unfinished(step) from None

    def _fail(self, record: Record, step: str) -> None:
        """If even this cannot be written, the record on the disk stays unfinished, and a start
        takes it up."""
        failed = replace(record, state="error", step=step)
        with self._lock:
            self._records[record.team_id] = failed
            with contextlib.suppress(OSError):
                self._store.save(failed)

    # --- provision ----------------------------------------------------------------------------

    def _reserve(self, request: Provision) -> Record:
        """Names and ids, checked and recorded under one lock, so that no two teams get the same."""
        with self._lock:
            record = self._records.get(request.team_id)
            if record is not None:
                _same_team(request, record.handle, _request(record).players)
                record = replace(
                    record,
                    public_key=request.public_key,
                    flag=request.flag,
                    state="provisioning",
                    step=None,
                )
            else:
                record = self._new(request)
            try:
                self._keep(record)
            except OSError as error:
                raise Unfinished(type(error).__name__) from None
            return record

    def _new(self, request: Provision) -> Record:
        service = f"svc-{request.team_handle}"
        names = {request.team_handle, service, *(handle for _, handle in request.players)}
        taken = {*self._system.logins(), *self._system.groups()}
        if names & taken.union(*(record.names for record in self._records.values())):
            raise Invalid("a handle is the name of something this instance already has")
        try:
            gid, uid, *uids = self._counter.take(2 + len(request.players), self._held())
        except (CounterError, OSError) as error:
            log(f"no id for team={request.team_id}: {error}")
            raise Unfinished("ids") from None
        return Record(
            team_id=request.team_id,
            handle=request.team_handle,
            gid=gid,
            service=Account(service, uid),
            players=tuple(
                Account(handle, uid, user)
                for (user, handle), uid in zip(request.players, uids, strict=True)
            ),
            public_key=request.public_key,
            flag=request.flag,
        )

    def _held(self) -> set[int]:
        ids = {login.uid for login in self._system.logins().values()}
        ids.update(self._system.groups().values())
        for record in self._records.values():
            ids |= record.ids
        return {number for number in ids if FIRST_ID <= number <= LAST_ID}

    def _converge(self, record: Record) -> None:
        """Make what the record names and the machine is missing, leave what is right alone. What
        lets the team in comes last."""
        share = self._limits(record)
        steps = (
            ("group", lambda: self._make_group(record)),
            ("accounts", lambda: self._make_accounts(record)),
            ("homes", lambda: self._make_homes(record, share)),
            ("flag", lambda: self._write_flag(record, share)),
            ("maintenance", lambda: self._make_maintenance(record, share)),
            ("access", lambda: self._open(record, share)),
            ("ready", lambda: self._keep(replace(record, state="ready", step=None))),
        )
        self._run(record, steps)

    def _limits(self, record: Record) -> Limits:
        return limits(self._pids, len(record.players))

    def _make_group(self, record: Record) -> None:
        if record.handle not in self._system.groups():
            self._system.add_group(record.handle, record.gid)

    def _make_accounts(self, record: Record) -> None:
        """An account is whole or it is made again, with the id its record reserved: a stop inside
        `useradd` leaves one that is in one file and not in the other."""
        for account in record.accounts:
            login, password = _wanted(record, account)
            there = self._system.logins().get(account.name)
            if there == login and self._system.passwords().get(account.name) == password:
                continue
            if there is not None:
                self._system.remove_login(account.name)
            self._system.add_login(account.name, login, password)

    def _make_homes(self, record: Record, share: Limits) -> None:
        self._system.directory(f"{HOMES}/{record.handle}", 0o710, gid=record.gid)
        for account in record.accounts:
            home = _home(record, account)
            self._system.directory(home, 0o700, account.uid, record.gid)
            self._restore_mode(record, account, share, home, 0o700)

    def _restore_mode(
        self, record: Record, owner: Account, share: Limits, name: str, mode: int
    ) -> None:
        if self._system.mode(name) != mode:
            self._as(record, owner, share, "mode", f"{mode:o}", name)

    def _write_flag(self, record: Record, share: Limits) -> None:
        home = _home(record, record.service)
        self._as(record, record.service, share, "flag", home, data=record.flag.encode("ascii"))

    def _as(
        self,
        record: Record,
        account: Account,
        share: Limits,
        *arguments: str,
        data: bytes | None = None,
    ) -> None:
        deadline = time.monotonic() + HELPER_SECONDS + ENDING_SECONDS
        status = self._system.as_account(
            account.uid, record.gid, share, *arguments, deadline=deadline, data=data
        )
        if status != 0:
            raise CommandFailed(f"account.py {arguments[0]}", f"exit status {status}")

    def _make_maintenance(self, record: Record, share: Limits) -> None:
        """The script the game is about. One a player has changed stays as it is."""
        directory = f"{MAINTENANCE}/{record.handle}"
        script, output = f"{directory}/maintenance.sh", f"{directory}/maintenance.log"
        self._system.directory(directory, 0o750, gid=record.gid)
        if self._system.exists(script):
            self._system.settle(script, 0o777, gid=record.gid)
        else:
            template = self._system.path(f"{LIBEXEC}/maintenance.sh").read_bytes()
            self._system.write(script, template, 0o777, gid=record.gid)
        if self._system.exists(output):
            self._restore_mode(record, record.service, share, output, 0o640)
        else:
            self._system.write(output, b"", 0o640, record.service.uid, record.gid)

    def _open(self, record: Record, share: Limits) -> None:
        """What `gamekeys`, `gameshell` and the jobs' dispatcher go by: without these nobody logs
        in, no shell of the team starts and no job runs."""
        fingerprint = _fingerprint(record.public_key)
        marker = f"{share.processes} {share.blocks}\n"
        keys = f"{share.connections}\n{fingerprint}\n{record.public_key}\n"
        for account in record.accounts:
            self._system.write(_marker(account), marker.encode(), 0o440, gid=record.gid)
        for account in record.players:
            keepers = self._system.groups()["gamekeys"]
            self._system.write(f"{KEYS}/{account.name}", keys.encode(), 0o640, gid=keepers)
        job = f"{record.service.uid} {record.gid} {marker.strip()} {record.handle}\n"
        self._system.write(f"{JOBS}/{record.service.name}", job.encode(), 0o600)

    # --- teardown -----------------------------------------------------------------------------

    def _remove(self, record: Record, deadline: float) -> None:
        """Everything of the team, access first. What is not done within the deadline stays
        recorded, and the next call goes on with it.

        The intent is on the disk before anything is taken away. Where it cannot be written the team
        stays what it was, in memory too: the next call must not take a removal for recorded that a
        stop would forget."""
        if record.intent != "remove":
            record = replace(record, intent="remove", state="error", step="begun")
            try:
                self._keep(record)
            except OSError as error:
                log(f"failed remove team={record.team_id} step=record {type(error).__name__}")
                raise Unfinished("record") from None
        steps = (
            ("close", lambda: self._close(record)),
            ("lock", lambda: self._lock_logins(record, deadline)),
            ("processes", lambda: self._end_processes(record, deadline)),
            ("homes", lambda: self._empty_homes(record, deadline)),
            ("accounts", lambda: self._remove_accounts(record, deadline)),
            ("record", lambda: self._forget(record)),
        )
        self._run(record, steps)

    def _close(self, record: Record) -> None:
        """From here on no login of the team is let in, no shell of it starts and no job."""
        for account in record.players:
            self._system.remove(f"{KEYS}/{account.name}")
        for account in record.accounts:
            self._system.remove(_marker(account))
        self._system.remove(f"{JOBS}/{record.service.name}")
        self._system.remove(f"{MAINTENANCE}/{record.handle}/maintenance.sh")

    def _lock_logins(self, record: Record, deadline: float) -> None:
        logins, passwords = self._system.logins(), self._system.passwords()
        for account in record.players:
            if account.name in logins and passwords.get(account.name) != "!":
                self._system.lock_login(account.name, deadline)

    def _end_processes(self, record: Record, deadline: float) -> None:
        """Until a look finds nothing: the logins root still holds for the team, and whatever runs
        as one of its accounts. The reaper runs once even when nothing looks alive."""
        uids = {account.uid for account in record.accounts}
        players = {account.name for account in record.players}
        self._system.reap(uids, deadline)
        while True:
            processes = self._system.processes()
            logins = _logins_of(players, processes)
            alive = {uid for p in processes if not p.dead for uid in p.uids & uids}
            if not logins and not alive:
                return
            if time.monotonic() > deadline:
                raise CommandFailed("processes", "out of time")
            for pid in logins:
                self._system.end(pid)
            if alive:
                self._system.reap(alive, deadline)
            time.sleep(0.02)

    def _empty_homes(self, record: Record, deadline: float) -> None:
        """Each account empties what it owns, as itself: one player's directory in another's home is
        out of reach for everybody else. What counts is what root sees — the directory that goes,
        the shared memory that is gone — and never what a helper says."""
        share = self._limits(record)
        homes = [_home(record, account) for account in record.accounts]
        changed = True
        while True:
            homes = [home for home in homes if not self._system.remove_directory(home)]
            if not homes and not any(self._system.holds_ipc(a.uid) for a in record.accounts):
                return
            if not changed:
                raise CommandFailed("account.py clean", "something stays")
            changed = False
            # Not always the same one first: an account can leave its helper work for a whole call.
            first = secrets.randbelow(len(record.accounts))
            for account in record.accounts[first:] + record.accounts[:first]:
                status = self._system.as_account(
                    account.uid, record.gid, share, "clean", *homes, deadline=deadline
                )
                if status not in (0, CHANGED):
                    raise CommandFailed("account.py clean", f"exit status {status}")
                changed |= status == CHANGED

    def _remove_accounts(self, record: Record, deadline: float) -> None:
        for account in record.accounts:
            there = account.name in self._system.logins()
            if not there and account.name in self._system.passwords():
                # What a stop inside `userdel` leaves. No tool here removes it but `userdel`, which
                # wants the whole account.
                self._system.add_login(account.name, *_wanted(record, account), deadline)
                there = True
            if there:
                self._system.remove_login(account.name, deadline)
        for account in record.players:
            self._system.remove(f"{SLOTS}/{account.name}")
        directory = f"{MAINTENANCE}/{record.handle}"
        self._system.remove(f"{directory}/maintenance.log")
        for name in (directory, f"{HOMES}/{record.handle}"):
            if not self._system.remove_directory(name):
                raise CommandFailed("rmdir", "not empty")
        if record.handle in self._system.groups():
            self._system.remove_group(record.handle, deadline)

    def _forget(self, record: Record) -> None:
        with self._lock:
            self._store.delete(record.team_id)
            del self._records[record.team_id]


def _wanted(record: Record, account: Account) -> tuple[Login, str]:
    """An account's login and password field: `*` lets `sshd` take a key for an account without a
    password, `!` is a locked one."""
    player = account is not record.service
    shell = GAMESHELL if player else "/sbin/nologin"
    login = Login(account.uid, record.gid, _home(record, account), shell)
    return login, "*" if player else "!"


def _home(record: Record, account: Account) -> str:
    return f"{HOMES}/{record.handle}/{account.name}"


def _marker(account: Account) -> str:
    """Named by the id, which is never given again: what is left of a removed account does not find
    the marker of the one that got its name."""
    return f"{ACTIVE}/{account.uid}"


def _request(record: Record) -> Provision:
    return Provision(
        team_id=record.team_id,
        team_handle=record.handle,
        players=tuple((account.user_id or "", account.name) for account in record.players),
        public_key=record.public_key,
        flag=record.flag,
    )


def _same_team(request: Provision, handle: str, players: Iterable[tuple[str, str]]) -> None:
    if request.team_handle != handle or set(request.players) != set(players):
        raise Invalid("the team is known with another handle or roster")


def _fingerprint(public_key: str) -> str:
    digest = hashlib.sha256(base64.b64decode(public_key.split()[1])).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _logins_of(players: set[str], processes: list[Process]) -> set[int]:
    """Root's processes of these accounts' logins: `sshd-session: <account> …`, and whatever of
    root's hangs below one. A login that is authenticated and not yet running as the account is
    nowhere else to be seen."""
    roots = {p.pid: p for p in processes if 0 in p.uids and not p.dead}
    found: set[int] = set()
    for pid, process in roots.items():
        words = process.title.replace("@", " ").split()
        if len(words) > 1 and words[0] == "sshd-session:" and words[1] in players:
            found.add(pid)
    while below := {p.pid for p in roots.values() if p.parent in found} - found:
        found |= below
    return found
