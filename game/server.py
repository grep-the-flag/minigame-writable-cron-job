"""The four endpoints the framework calls (SDK contract §4), and the order in which the container
comes up.

Players hold shells in this container, and a process of theirs that listened on this port would be
handed the management token by the next call. So the port is bound in both families before anything
a player could log in to runs, nothing may share it, and the container ends with this process."""

import contextlib
import errno
import hmac
import ipaddress
import json
import os
import queue
import socket
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler
from typing import Any, NoReturn, cast
from urllib.parse import parse_qs

from game import payload
from game.lifecycle import Lifecycle, Unfinished, log
from game.payload import Invalid
from game.records import Record
from game.system import System

PORT = 8000
SSH_PORT = 22
TOKEN = "/run/gameframework/management-token"  # noqa: S105 - where it is, not what it is
HOST_KEY = "/etc/ssh/ssh_host_ed25519_key"
SSHD = ("/usr/sbin/sshd", "-D", "-e")
CROND = ("/usr/sbin/crond", "-f", "-d", "8")
SSHD_SECONDS = 10.0

HEALTH = "/internal/health"
PROVISION = "/internal/provision"
STATUS = "/internal/status"
TEARDOWN = "/internal/teardown"
METHODS = {HEALTH: "GET", PROVISION: "POST", STATUS: "GET", TEARDOWN: "POST"}

# A body of 1 MiB is a roster of about 10,000 players.
BODY_BYTES = 1024 * 1024
# How many connections are served at once. Players reach this port from inside the container and
# only from there, so what they can use up is kept apart from what the framework needs.
LOCAL_CONNECTIONS = 4
OTHER_CONNECTIONS = 16
# How long a closed call may go on sending, so that its answer is not lost to a reset.
DRAIN_SECONDS = 1.0

Answer = tuple[int, dict[str, Any] | None]


class StartError(Exception):
    """The container must not run like this."""


class Handler(BaseHTTPRequestHandler):
    timeout = 5  # seconds without a byte

    def __init__(self, connection: socket.socket, peer: tuple[Any, ...], server: Server) -> None:
        self._game = server
        super().__init__(connection, peer, cast(Any, None))

    def do_GET(self) -> None:
        self._call()

    def do_POST(self) -> None:
        self._call()

    def _call(self) -> None:
        path, _, query = self.path.partition("?")
        if path not in METHODS:
            return self._answer(404)
        if self.command != METHODS[path]:
            return self._answer(405)
        if path == HEALTH:
            healthy = self._game.healthy()
            return self._answer(200, {"status": "ok"}) if healthy else self._answer(503)
        team = "-"
        if not self._authorized():
            status, body = 401, None
        else:
            try:
                team, work = self._read(path, query)
                status, body = work()
            except Invalid as refusal:
                status, body = 400, {"error": str(refusal)}
            except Unfinished as failure:
                status, body = 500, {"error": str(failure)}
            except TimeoutError:
                raise  # the connection's, while its body was read: it is closed
            except Exception as error:
                # Its text could quote the request.
                log(f"failed {path} team={team} {type(error).__name__}")
                status, body = 500, None
        log(f"lifecycle {path} team={team} status={status}")
        return self._answer(status, body)

    def _authorized(self) -> bool:
        """The whole value is compared, in constant time. Nothing else in the request counts."""
        presented = self.headers.get_all("Authorization", [])
        value = presented[0].encode("utf-8", "replace") if len(presented) == 1 else b""
        return hmac.compare_digest(value, self._game.credential)

    def _read(self, path: str, query: str) -> tuple[str, Callable[[], Answer]]:
        """What is asked for, checked; the team it is about, and the work."""
        if path == STATUS:
            asked = parse_qs(query, keep_blank_values=True).get("team_id")
            if asked is None:
                return "-", self._game.summary
            team = payload.team_id(asked[0] if len(asked) == 1 else None)
            return team, lambda: self._game.status(team, asked[0])
        body = payload.parse(self._body())
        if path == TEARDOWN:
            team = payload.team_id(body.get("team_id"))
            return team, lambda: self._game.teardown(team)
        request = payload.provision(body)
        return request.team_id, lambda: self._game.provision(request)

    def _body(self) -> bytes:
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or "Transfer-Encoding" in self.headers:
            raise Invalid("body: exactly one Content-Length")
        length = lengths[0].strip()
        if not (length.isascii() and length.isdigit() and len(length) <= len(str(BODY_BYTES))):
            raise Invalid("body: no such length")
        if int(length) > BODY_BYTES:
            raise Invalid("body: too large")
        body = self.rfile.read(int(length))
        if len(body) != int(length):
            raise Invalid("body: ended early")
        return body

    def _answer(self, status: int, body: dict[str, Any] | None = None) -> None:
        """Every `401` is this same one: nothing in it varies."""
        content = b"" if body is None else json.dumps(body).encode()
        self.send_response_only(status)
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        if content:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """The base class refuses what is not HTTP, and would quote it."""
        self.close_connection = True
        self._answer(code)

    def log_message(self, format: str, *args: Any) -> None:
        """The base class logs requests and their faults, and quotes them too."""


class Server:
    def __init__(self, game: Lifecycle, token: bytes, services_run: Callable[[], bool]) -> None:
        self.credential = b"Bearer " + token
        self._game = game
        self._services_run = services_run
        self._local = threading.Semaphore(LOCAL_CONNECTIONS)
        self._others = threading.Semaphore(OTHER_CONNECTIONS)

    def healthy(self) -> bool:
        return self._services_run() and self._game.healthy()

    def provision(self, request: payload.Provision) -> Answer:
        self._game.provision(request)
        return 202, {"state": "provisioning"}

    def teardown(self, team: str) -> Answer:
        self._game.teardown(team)
        return 200, {"state": "removed"}

    def status(self, team: str, asked: str) -> Answer:
        record = self._game.status(team)
        if record is None:
            return 404, None
        answer = {"team_id": asked, "state": record.state}
        return 200, answer | _detail(record)

    def summary(self) -> Answer:
        teams = [{"team_id": r.team_id, "state": r.state} for r in self._game.records()]
        return 200, {"state": "ok", "teams": teams}

    def serve(self, listeners: list[socket.socket], ended: queue.SimpleQueue[str]) -> None:
        for listener in listeners:
            threading.Thread(target=self._listen, args=(listener, ended), daemon=True).start()

    def _listen(self, listener: socket.socket, ended: queue.SimpleQueue[str]) -> None:
        try:
            while listener.fileno() != -1:
                try:
                    self._admit(*listener.accept())
                except OSError:
                    time.sleep(0.05)  # out of descriptors, or a connection that is gone already
        finally:
            ended.put("the HTTP server")

    def _admit(self, connection: socket.socket, peer: tuple[Any, ...]) -> None:
        places = self._local if is_local(peer) else self._others
        if not places.acquire(blocking=False):
            connection.close()
            return
        try:
            threading.Thread(
                target=self._handle, args=(connection, peer, places), daemon=True
            ).start()
        except RuntimeError:
            connection.close()
            places.release()

    def _handle(
        self, connection: socket.socket, peer: tuple[Any, ...], places: threading.Semaphore
    ) -> None:
        try:
            with connection, contextlib.suppress(OSError):
                Handler(connection, peer, self)
                _drain(connection)
        finally:
            places.release()


def _detail(record: Record) -> dict[str, Any]:
    return {"detail": {"step": record.step}} if record.state == "error" else {}


def _drain(connection: socket.socket) -> None:
    """Read what the caller is still sending — a refused call's body — without looking at it."""
    connection.shutdown(socket.SHUT_WR)
    deadline = time.monotonic() + DRAIN_SECONDS
    while (left := deadline - time.monotonic()) > 0:
        connection.settimeout(left)
        if not connection.recv(65536):
            return


def is_local(peer: tuple[Any, ...]) -> bool:
    """Whether a connection comes from inside the container: from loopback, or from an address one
    can bind here."""
    if ipaddress.ip_address(peer[0].partition("%")[0]).is_loopback:
        return True
    family = socket.AF_INET6 if ":" in peer[0] else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((peer[0], 0, *peer[2:]))
        except OSError:
            return False
    return True


def listen(port: int) -> list[socket.socket]:
    """The port, on every address of both families, shared with nobody: neither `SO_REUSEADDR` nor
    `SO_REUSEPORT` is set."""
    listeners: list[socket.socket] = []
    for family, address in ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")):  # noqa: S104
        try:
            listener = socket.socket(family, socket.SOCK_STREAM)
        except OSError as error:
            if family == socket.AF_INET6 and error.errno == errno.EAFNOSUPPORT:
                continue  # the machine has no IPv6, for a player neither
            raise
        if family == socket.AF_INET6:
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        listener.bind((address, port))
        listener.listen(64)
        listeners.append(listener)
    return listeners


def read_token(system: System) -> bytes:
    try:
        token = system.path(TOKEN).read_bytes().rstrip()
    except OSError as error:
        raise StartError(f"no management token: {type(error).__name__}") from None
    if not token:
        raise StartError("the management token is empty")
    return token


def start(system: System) -> queue.SimpleQueue[str]:
    """Bring the container up. What is put into the queue has ended, and the container with it."""
    token = read_token(system)
    listeners = listen(PORT)
    system.unlock_database()
    for mount in ("/dev/shm", "/dev/mqueue"):  # noqa: S108 - closed here, not used
        system.settle(mount, 0o755)
    if not system.exists(HOST_KEY):
        _make_host_key(system)
    game = Lifecycle(system)
    game.close_removals()

    sshd = system.service(*SSHD)
    deadline = time.monotonic() + SSHD_SECONDS
    while not system.listens(SSH_PORT):
        if sshd.poll() is not None or time.monotonic() > deadline:
            raise StartError("sshd does not listen")
        time.sleep(0.05)
    crond = system.service(*CROND)

    ended: queue.SimpleQueue[str] = queue.SimpleQueue()
    services = {SSHD[0]: sshd, CROND[0]: crond}

    def watch(name: str) -> None:
        services[name].wait()
        ended.put(name)

    for name in services:
        threading.Thread(target=watch, args=(name,), daemon=True).start()
    game.resume()
    http = Server(game, token, lambda: all(s.poll() is None for s in services.values()))
    http.serve(listeners, ended)
    return ended


def _make_host_key(system: System) -> None:
    """Beside its place: `sshd` would never start with a key that `ssh-keygen` was stopped in."""
    new = f"{HOST_KEY}.new"
    for left in (new, f"{new}.pub"):
        system.remove(left)
    options = ("-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(system.path(new)))
    system.command("/usr/bin/ssh-keygen", *options)
    system.remove(f"{new}.pub")
    system.move(new, HOST_KEY)


def main() -> NoReturn:
    os.umask(0o077)
    try:
        log(f"{start(System()).get()} ended, and the container ends with it")
    except Exception as error:
        log(f"no start: {type(error).__name__}: {error}")
    finally:
        os._exit(1)
