import copy
import json
import queue
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from game import payload, server
from game.lifecycle import Lifecycle
from game.server import Handler, Server, StartError, is_local, listen, read_token, start
from game.system import LimitUnknown
from tests.payloads import body
from tests.unit.fakes import FakeSystem

TOKEN = b"management-token-for-the-tests"
GOOD = {"Authorization": f"Bearer {TOKEN.decode()}"}
ENDPOINTS = [
    ("POST", "/internal/provision"),
    ("GET", "/internal/status"),
    ("POST", "/internal/teardown"),
]


def raw(address: tuple[str, int], data: bytes, *, then_close: bool = False) -> bytes:
    with socket.create_connection(address, timeout=5) as connection:
        connection.sendall(data)
        if then_close:
            connection.shutdown(socket.SHUT_WR)
        answer = b""
        while chunk := connection.recv(65536):
            answer += chunk
        return answer


@dataclass
class Running:
    system: FakeSystem
    game: Lifecycle
    address: tuple[str, int]
    services_run: list[bool]

    def call(
        self,
        method: str,
        path: str,
        sent: Any = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        content = b"" if sent is None else json.dumps(sent).encode()
        lines = [f"{method} {path} HTTP/1.1", "Host: game", f"Content-Length: {len(content)}"]
        lines += [f"{name}: {value}" for name, value in (headers or GOOD).items()]
        answer = raw(self.address, "\r\n".join([*lines, "", ""]).encode() + content)
        head, _, rest = answer.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(rest) if rest else None


def at_once(work: Callable[[], None]) -> None:
    work()


@pytest.fixture
def running(tmp_path: Path) -> Iterator[Running]:
    system = FakeSystem(tmp_path)
    game = Lifecycle(system, start=at_once)
    services_run = [True]
    http = Server(game, TOKEN, lambda: services_run[0])
    listeners = listen(0)
    ended: queue.SimpleQueue[str] = queue.SimpleQueue()
    http.serve(listeners, ended)
    yield Running(system, game, ("127.0.0.1", listeners[0].getsockname()[1]), services_run)
    for listener in listeners:
        listener.close()


# --- the credential ------------------------------------------------------------------------------


def faults() -> dict[str, list[str]]:
    token = TOKEN.decode()
    return {
        "none": [],
        "identity headers instead": ["X-Team-Id: 1", "X-User-Id: 2"],
        "empty": ["Authorization:"],
        "scheme alone": ["Authorization: Bearer"],
        "another scheme": [f"Authorization: Basic {token}"],
        "scheme in lower case": [f"Authorization: bearer {token}"],
        "no scheme": [f"Authorization: {token}"],
        "wrong": ["Authorization: Bearer wrong"],
        "shorter": [f"Authorization: Bearer {token[:-1]}"],
        "longer": [f"Authorization: Bearer {token}x"],
        "two spaces": [f"Authorization: Bearer  {token}"],
        "not ascii": ["Authorization: Bearer é€"],
        "right and wrong": [f"Authorization: Bearer {token}", "Authorization: Bearer wrong"],
        "wrong and right": ["Authorization: Bearer wrong", f"Authorization: Bearer {token}"],
    }


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
def test_every_credential_fault_gets_the_same_empty_401(
    running: Running, method: str, path: str
) -> None:
    content = json.dumps(body()).encode()
    answers: set[bytes] = set()
    log = list(running.system.log)
    for lines in faults().values():
        head = [f"{method} {path} HTTP/1.1", "Host: game", f"Content-Length: {len(content)}"]
        answers.add(raw(running.address, "\r\n".join([*head, *lines, "", ""]).encode() + content))
    (answer,) = answers
    head, _, rest = answer.partition(b"\r\n\r\n")
    assert head.split(b"\r\n")[0] == b"HTTP/1.0 401 Unauthorized"
    assert rest == b""
    assert running.system.log == log


def test_a_request_is_refused_before_its_body_is_read(running: Running) -> None:
    began = time.monotonic()
    with socket.create_connection(running.address, timeout=3) as connection:
        connection.sendall(b"POST /internal/provision HTTP/1.1\r\nContent-Length: 100\r\n\r\n")
        assert connection.recv(100).startswith(b"HTTP/1.0 401 ")
    assert time.monotonic() - began < 1


def test_health_asks_for_no_credential_and_says_nothing_else(running: Running) -> None:
    assert raw(running.address, b"GET /internal/health HTTP/1.1\r\n\r\n").endswith(
        b'\r\n\r\n{"status": "ok"}'
    )
    assert running.call("GET", "/internal/health", headers={"X-Team-Id": "1"}) == (
        200,
        {"status": "ok"},
    )


# --- health --------------------------------------------------------------------------------------


def test_health_needs_the_services_and_the_lifecycle(running: Running) -> None:
    running.services_run[0] = False
    assert running.call("GET", "/internal/health") == (503, None)
    running.services_run[0] = True
    assert running.call("GET", "/internal/health")[0] == 200
    running.system.path("/var/lib/game/next-id").unlink()
    assert running.call("GET", "/internal/health") == (503, None)


# --- the three calls -----------------------------------------------------------------------------


def test_a_team_is_provisioned_seen_and_removed(running: Running) -> None:
    sent = body()
    sent["team_id"] = sent["team_id"].upper()
    team, stored = sent["team_id"], sent["team_id"].lower()
    status = f"/internal/status?team_id={team}"
    assert running.call("GET", status) == (404, None)
    assert running.call("GET", "/internal/status") == (200, {"state": "ok", "teams": []})
    for _ in range(2):
        assert running.call("POST", "/internal/provision", sent) == (
            202,
            {"state": "provisioning"},
        )
        assert running.call("GET", status) == (200, {"team_id": team, "state": "ready"})
    assert running.call("GET", "/internal/status") == (
        200,
        {"state": "ok", "teams": [{"team_id": stored, "state": "ready"}]},
    )
    for _ in range(2):
        assert running.call("POST", "/internal/teardown", {"team_id": team}) == (
            200,
            {"state": "removed"},
        )
        assert running.call("GET", status) == (404, None)


def test_a_failure_is_a_state_with_the_step_it_stopped_at(running: Running) -> None:
    sent = body()
    status = f"/internal/status?team_id={sent['team_id']}"
    running.system.faults.fail = {"useradd"}
    assert running.call("POST", "/internal/provision", sent)[0] == 202
    assert running.call("GET", status) == (
        200,
        {"team_id": sent["team_id"], "state": "error", "detail": {"step": "accounts"}},
    )
    running.system.faults.fail = {"reap"}
    assert running.call("POST", "/internal/teardown", {"team_id": sent["team_id"]})[0] == 500
    assert running.call("GET", status)[1]["detail"] == {"step": "processes"}
    assert running.call("GET", "/internal/status")[1]["teams"] == [
        {"team_id": sent["team_id"], "state": "error"}
    ]


def test_a_refused_payload_names_the_field_and_touches_nothing(running: Running) -> None:
    sent = body()
    sent["players"][0]["handle"] = "root"
    log = list(running.system.log)
    assert running.call("POST", "/internal/provision", sent) == (
        400,
        {"error": "players[].handle: missing or malformed"},
    )
    assert running.system.log == log
    assert running.call("GET", "/internal/status")[1]["teams"] == []


@pytest.mark.parametrize(
    "query", ["?team_id=", "?team_id=x", "?team_id=1&team_id=2", "?team_id=..%2F..%2Fetc"]
)
def test_a_status_for_what_is_not_a_uuid_is_refused(running: Running, query: str) -> None:
    assert running.call("GET", f"/internal/status{query}")[0] == 400


@pytest.mark.parametrize("sent", [{}, {"team_id": None}, {"team_id": "x"}, [], "x", 1])
def test_a_malformed_teardown_is_refused(running: Running, sent: Any) -> None:
    assert running.call("POST", "/internal/teardown", sent)[0] == 400


def test_fields_a_teardown_does_not_know_are_ignored(running: Running) -> None:
    sent = {"team_id": body()["team_id"], "reason": "surplus"}
    assert running.call("POST", "/internal/teardown", sent) == (200, {"state": "removed"})


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/", 404),
        ("GET", "/internal", 404),
        ("GET", "/internal/health/", 404),
        ("GET", "/internal/provision", 405),
        ("POST", "/internal/status", 405),
        ("POST", "/internal/health", 405),
        ("DELETE", "/internal/teardown", 501),
    ],
)
def test_there_is_nothing_else(running: Running, method: str, path: str, status: int) -> None:
    assert running.call(method, path) == (status, None)


@dataclass
class Framing:
    headers: list[str]
    content: bytes = b""
    close: bool = field(default=False)


@pytest.mark.parametrize(
    "framing",
    [
        Framing([]),
        Framing(["Content-Length: x"]),
        Framing(["Content-Length: -1"]),
        Framing(["Content-Length: +2"], b"{}"),
        Framing(["Content-Length: 2", "Content-Length: 2"], b"{}"),
        Framing([f"Content-Length: {1024 * 1024 + 1}"]),
        Framing([f"Content-Length: {'9' * 5000}"]),
        Framing(["Transfer-Encoding: chunked"], b"2\r\n{}\r\n0\r\n\r\n"),
        Framing(["Content-Length: 2", "Transfer-Encoding: chunked"], b"{}"),
        Framing(["Content-Length: 50"], b"{", close=True),
    ],
)
def test_a_body_without_one_honest_length_is_refused(running: Running, framing: Framing) -> None:
    lines = ["POST /internal/teardown HTTP/1.1", f"Authorization: {GOOD['Authorization']}"]
    data = "\r\n".join([*lines, *framing.headers, "", ""]).encode() + framing.content
    assert raw(running.address, data, then_close=framing.close).startswith(b"HTTP/1.0 400 ")


def test_a_body_of_one_mebibyte_is_read(running: Running) -> None:
    sent = {"team_id": body()["team_id"], "filler": ""}
    sent["filler"] = "x" * (1024 * 1024 - len(json.dumps(sent)))
    assert len(json.dumps(sent)) == 1024 * 1024
    assert running.call("POST", "/internal/teardown", sent)[0] == 200


def test_a_call_that_breaks_is_a_500_and_the_server_goes_on(
    running: Running, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(team: str) -> None:
        raise RuntimeError("SECRET in an error's text")

    with monkeypatch.context() as patch:
        patch.setattr(running.game, "teardown", broken)
        sent = {"team_id": body()["team_id"]}
        assert running.call("POST", "/internal/teardown", sent)[0] == 500
    assert running.call("POST", "/internal/teardown", sent)[0] == 200
    said = capsys.readouterr().out
    assert "RuntimeError" in said
    assert "SECRET" not in said


def test_what_is_logged(running: Running, capsys: pytest.CaptureFixture[str]) -> None:
    sent = body()
    team = sent["team_id"]
    running.call("POST", "/internal/provision", sent)
    running.call("GET", f"/internal/status?team_id={team}")
    running.call("POST", "/internal/teardown", {"team_id": team})
    running.call("GET", "/internal/status", headers={"Authorization": "Bearer guess"})
    running.call("GET", "/internal/health")
    raw(running.address, b"GET /" + TOKEN + b" HTTP/1.1\r\n\r\n")
    raw(running.address, TOKEN + b"\r\n\r\n")
    said = capsys.readouterr()
    assert said.out.splitlines() == [
        f"lifecycle /internal/provision team={team} status=202",
        f"lifecycle /internal/status team={team} status=200",
        f"lifecycle /internal/teardown team={team} status=200",
        "lifecycle /internal/status team=- status=401",
    ]
    assert said.err == ""


# --- connections ---------------------------------------------------------------------------------


def test_a_silent_connection_is_closed(running: Running, monkeypatch: pytest.MonkeyPatch) -> None:
    assert Handler.timeout == 5
    monkeypatch.setattr(Handler, "timeout", 0.1)
    for said in (b"", b"GET /internal/health HTTP/1.1\r\n"):
        with socket.create_connection(running.address, timeout=3) as connection:
            connection.sendall(said)
            assert connection.recv(100) == b""


@pytest.mark.parametrize(("local", "cap"), [(True, 4), (False, 16)])
def test_players_cannot_use_up_the_frameworks_connections(
    running: Running, monkeypatch: pytest.MonkeyPatch, local: bool, cap: int
) -> None:
    def where(peer: tuple[Any, ...]) -> bool:
        return local

    monkeypatch.setattr(server, "is_local", where)
    held = [socket.create_connection(running.address, timeout=3) for _ in range(cap)]
    time.sleep(0.2)
    try:
        with socket.create_connection(running.address, timeout=3) as connection:
            assert connection.recv(1) == b"", "one more than the cap is closed at once"

        def elsewhere(peer: tuple[Any, ...]) -> bool:
            return not local

        monkeypatch.setattr(server, "is_local", elsewhere)
        assert running.call("GET", "/internal/health")[0] == 200
    finally:
        for connection in held:
            connection.close()
    time.sleep(0.2)
    monkeypatch.setattr(server, "is_local", where)
    assert running.call("GET", "/internal/health")[0] == 200


def test_who_is_local() -> None:
    assert is_local(("127.0.0.1", 1))
    assert is_local(("127.1.2.3", 1))
    assert is_local(("::1", 1, 0, 0))
    assert not is_local(("192.0.2.1", 1))
    assert not is_local(("2001:db8::1", 1, 0, 0))
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as outward:
        outward.connect(("192.0.2.1", 9))  # sends nothing: it only picks this machine's address
        assert is_local((outward.getsockname()[0], 1))


def test_the_port_is_bound_on_both_families_and_shared_with_nobody() -> None:
    listeners = listen(0)
    try:
        assert [listener.family for listener in listeners] == [socket.AF_INET, socket.AF_INET6]
        assert [listener.getsockname()[0] for listener in listeners] == ["0.0.0.0", "::"]
        for listener in listeners:
            for option in (socket.SO_REUSEADDR, socket.SO_REUSEPORT):
                assert listener.getsockopt(socket.SOL_SOCKET, option) == 0
        assert listeners[1].getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1
    finally:
        for listener in listeners:
            listener.close()


def test_a_machine_without_ipv6_listens_on_ipv4(monkeypatch: pytest.MonkeyPatch) -> None:
    real = socket.socket

    def without(family: int, kind: int) -> socket.socket:
        if family == socket.AF_INET6:
            raise OSError(server.errno.EAFNOSUPPORT, "no such family")
        return real(family, kind)

    monkeypatch.setattr(socket, "socket", without)
    (listener,) = listen(0)
    listener.close()


# --- the start -----------------------------------------------------------------------------------


@pytest.mark.parametrize("content", [None, b"", b" \n\t"])
def test_there_is_no_start_without_a_token(tmp_path: Path, content: bytes | None) -> None:
    system = FakeSystem(tmp_path)
    if content is not None:
        place_token(system, content)
    with pytest.raises(StartError):
        read_token(system)


def test_whitespace_after_the_token_is_not_part_of_it(tmp_path: Path) -> None:
    system = FakeSystem(tmp_path)
    place_token(system, TOKEN + b" \r\n")
    assert read_token(system) == TOKEN


def place_token(system: FakeSystem, content: bytes = TOKEN) -> None:
    path = system.path("/run/gameframework/management-token")
    path.parent.mkdir(parents=True)
    path.write_bytes(content)


class Service:
    def __init__(self, name: str) -> None:
        self.name, self.over = name, threading.Event()

    def poll(self) -> int | None:
        return 1 if self.over.is_set() else None

    def wait(self) -> int:
        self.over.wait()
        return 1


class Machine(FakeSystem):
    """Notes the order in which the start does things."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.services: dict[str, Service] = {}
        self.order: list[str] = []
        self.ssh_listens = [False, True]

    def service(self, *argv: str) -> Any:
        self.order.append(" ".join(argv))
        self.services[argv[0]] = Service(argv[0])
        return self.services[argv[0]]

    def listens(self, port: int) -> bool:
        self.order.append(f"listens {port}")
        return self.ssh_listens.pop(0) if self.ssh_listens else False

    def command(self, *argv: str, deadline: float | None = None) -> None:
        self.order.append(" ".join(argv))
        super().command(*argv, deadline=deadline)


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Machine]:
    system = Machine(tmp_path)
    place_token(system)
    opened: list[socket.socket] = []

    def noted(port: int) -> list[socket.socket]:
        system.order.append(f"bind {port}")
        opened.extend(listen(0))
        return opened

    monkeypatch.setattr(server, "listen", noted)
    yield system
    for service in system.services.values():
        service.over.set()
    for listener in opened:
        listener.close()


SSHD = "/usr/sbin/sshd -D -e"
CROND = "/usr/sbin/crond -f -d 8"


def test_the_order_of_the_start(machine: Machine) -> None:
    for name in ("passwd", "shadow", "group"):
        machine.path(f"/etc/{name}.lock").write_text("1")
    machine.path("/dev/shm").chmod(0o1777)
    start(machine)
    key = [entry for entry in machine.order if "ssh-keygen" in entry]
    path = machine.path("/etc/ssh/ssh_host_ed25519_key.new")
    assert key == [f"/usr/bin/ssh-keygen -q -t ed25519 -N  -C  -f {path}"]
    assert machine.order == ["bind 8000", *key, SSHD, "listens 22", "listens 22", CROND]
    assert not list(machine.path("/etc").glob("*.lock"))
    for mount in ("/dev/shm", "/dev/mqueue"):
        assert machine.mode(mount) == 0o755


def test_there_is_no_start_without_a_process_limit(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unknown() -> int | None:
        raise LimitUnknown("why")

    monkeypatch.setattr(machine, "pids_max", unknown)
    with pytest.raises(LimitUnknown):
        start(machine)
    assert SSHD not in machine.order, "nobody can log in to a container that does not start"


def test_a_host_key_is_made_once(machine: Machine) -> None:
    machine.path("/etc/ssh/ssh_host_ed25519_key").write_text("key")
    start(machine)
    assert not [entry for entry in machine.order if "ssh-keygen" in entry]


def test_an_interrupted_removal_is_closed_before_anybody_can_log_in(machine: Machine) -> None:
    game, sent = Lifecycle(machine, start=at_once), body(1)
    game.provision(payload.provision(copy.deepcopy(sent)))
    keys = machine.path(f"/etc/ssh/game-keys/{sent['players'][0]['handle']}")
    assert keys.exists()
    path = machine.path(f"/var/lib/game/teams/{sent['team_id']}.json")
    path.write_text(path.read_text().replace('"intent": "provision"', '"intent": "remove"'))
    there: list[bool] = []
    service = machine.service

    def noted(*argv: str) -> Any:
        there.append(keys.exists())
        return service(*argv)

    machine.service = noted  # type: ignore[method-assign]
    start(machine)
    assert there == [False, False]
    deadline = time.monotonic() + 5
    while path.exists():
        assert time.monotonic() < deadline, "the start finishes the removal itself"
        time.sleep(0.01)


def test_what_was_interrupted_is_taken_up_before_the_framework_is_heard(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise a call could find a team that nobody is working on yet, and both would."""

    def resume(self: Lifecycle) -> None:
        machine.order.append("resume")

    def serve(self: Server, listeners: Any, ended: Any) -> None:
        machine.order.append("serve")

    monkeypatch.setattr(Lifecycle, "resume", resume)
    monkeypatch.setattr(Server, "serve", serve)
    start(machine)
    assert machine.order[-3:] == [CROND, "resume", "serve"]


def test_an_interrupted_key_generation_is_done_again(machine: Machine) -> None:
    """What `ssh-keygen` was stopped in is no key, and `sshd` would never start with it."""
    for name in ("ssh_host_ed25519_key.new", "ssh_host_ed25519_key.new.pub"):
        machine.path(f"/etc/ssh/{name}").write_text("half")
    start(machine)
    assert machine.path("/etc/ssh/ssh_host_ed25519_key").read_text() == "key"
    assert [path.name for path in machine.path("/etc/ssh").glob("*.new*")] == []


def test_the_end_of_the_server_says_why(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ended: queue.SimpleQueue[str] = queue.SimpleQueue()
    ended.put("/usr/sbin/sshd")

    def begin(system: Any) -> queue.SimpleQueue[str]:
        return ended

    def fail(system: Any) -> queue.SimpleQueue[str]:
        raise StartError("sshd does not listen")

    def unlimited(system: Any) -> queue.SimpleQueue[str]:
        raise LimitUnknown("/sys/fs/cgroup/pids.max: neither a number nor max")

    def leave(status: int) -> None:
        raise SystemExit(status)

    monkeypatch.setattr("os._exit", leave)
    monkeypatch.setattr("os.umask", lambda mask: 0)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    for how, said in (
        (begin, "/usr/sbin/sshd ended, and the container ends with it"),
        (fail, "no start: StartError: sshd does not listen"),
        (unlimited, "no start: LimitUnknown: /sys/fs/cgroup/pids.max: neither a number nor max"),
    ):
        monkeypatch.setattr(server, "start", how)
        with pytest.raises(SystemExit) as left:
            server.main()
        assert left.value.code == 1
        assert capsys.readouterr().out == f"{said}\n"


def test_a_connection_that_cannot_be_placed_ends_nothing(
    running: Running, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:

        def broken(peer: tuple[Any, ...]) -> bool:
            raise OSError(24, "Too many open files")

        patch.setattr(server, "is_local", broken)
        with socket.create_connection(running.address, timeout=3) as connection:
            assert connection.recv(1) == b""
    assert running.call("GET", "/internal/health")[0] == 200


def test_there_is_no_start_without_sshd(machine: Machine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "SSHD_SECONDS", 0.2)
    machine.ssh_listens = []
    with pytest.raises(StartError):
        start(machine)
    assert CROND not in machine.order


def test_an_sshd_that_ends_at_once_is_not_waited_for(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = machine.service

    def ended(*argv: str) -> Any:
        result = service(*argv)
        result.over.set()
        return result

    monkeypatch.setattr(machine, "service", ended)
    began = time.monotonic()
    with pytest.raises(StartError):
        start(machine)
    assert time.monotonic() - began < 2


@pytest.mark.parametrize("name", ["/usr/sbin/sshd", "/usr/sbin/crond"])
def test_a_service_that_ends_ends_the_server(machine: Machine, name: str) -> None:
    ended = start(machine)
    with pytest.raises(queue.Empty):
        ended.get(timeout=0.1)
    machine.services[name].over.set()
    assert ended.get(timeout=2) == name
