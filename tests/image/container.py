"""The game's container as the framework runs it (the SDK README's recipe): the runtime profile, the
manifest's limits, the management token put there as root's. Players come in with the machine's own
`ssh`."""

import io
import json
import secrets
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from tests import payloads

ROOT = Path(__file__).parents[2]
PROFILE = [
    "--cap-drop=ALL",
    *(f"--cap-add={name}" for name in ("CHOWN", "SETUID", "SETGID", "SYS_CHROOT")),
    "--security-opt=no-new-privileges",
]
SSH = [
    "ssh",
    "-F/dev/null",
    "-oStrictHostKeyChecking=no",
    "-oUserKnownHostsFile=/dev/null",
    "-oIdentitiesOnly=yes",
    "-oIdentityAgent=none",
    "-oConnectTimeout=15",
    "-oLogLevel=ERROR",
]
PYTHON = "/usr/local/bin/python3"
Done = subprocess.CompletedProcess[str]


def docker(*arguments: str, data: bytes | None = None) -> str:
    done = subprocess.run(["docker", *arguments], input=data, capture_output=True)
    assert done.returncode == 0, f"docker {arguments[0]}: {done.stderr.decode()}"
    return done.stdout.decode()


def manifest() -> dict[str, Any]:
    return yaml.safe_load(ROOT.joinpath("minigame.yaml").read_text())


def until(condition: Callable[[], Any], seconds: float, what: str) -> Any:
    deadline = time.monotonic() + seconds
    while not (result := condition()):
        assert time.monotonic() < deadline, f"after {seconds} s: {what}"
        time.sleep(0.1)
    return result


@dataclass
class Team:
    """A team as the framework knows it, and the private key its players hold."""

    body: dict[str, Any]
    key: Path

    @property
    def id(self) -> str:
        return self.body["team_id"]

    @property
    def handle(self) -> str:
        return self.body["team_handle"]

    @property
    def service(self) -> str:
        return f"svc-{self.handle}"

    @property
    def players(self) -> list[str]:
        return [player["handle"] for player in self.body["players"]]

    @property
    def flag(self) -> str:
        return self.body["rewards"]["cron_flag_token"]["value"]

    @property
    def script(self) -> str:
        return f"/opt/maintenance/{self.handle}/maintenance.sh"

    @property
    def log(self) -> str:
        return f"/opt/maintenance/{self.handle}/maintenance.log"

    def home(self, name: str) -> str:
        return f"/home/{self.handle}/{name}"


def new_team(directory: Path, players: int = 1, team_id: str | None = None) -> Team:
    key = directory / f"key-{secrets.token_hex(4)}"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(key)], check=True
    )
    public = key.with_suffix(".pub").read_text().strip()
    return Team(payloads.body(players, key=public, team=team_id), key)


@dataclass
class Container:
    image: str
    files: dict[str, bytes] = field(default_factory=dict[str, bytes])  # replaced before the start
    token: str = field(default_factory=lambda: secrets.token_hex(32))
    name: str = ""
    sessions: list[subprocess.Popen[str]] = field(default_factory=list[subprocess.Popen[str]])

    def start(self) -> None:
        self.launch()
        self.wait()

    def launch(self, *options: str) -> None:
        """Started, and not waited for."""
        asked = manifest()["resources"]
        self.name = docker(
            "create",
            *PROFILE,
            f"--cpus={asked['cpu']}",
            f"--memory={asked['memory']}",
            f"--pids-limit={asked['pids']}",
            "--publish=127.0.0.1::8000",
            "--publish=127.0.0.1::22",
            *options,
            self.image,
        ).strip()
        token = {"run/gameframework/management-token": self.token.encode() + b"\n"}
        docker("cp", "-", f"{self.name}:/", data=archive(token, 0o400))
        if self.files:
            docker("cp", "-", f"{self.name}:/", data=archive(self.files, 0o644))
        docker("start", self.name)

    def wait(self) -> None:
        until(lambda: self.call("GET", "/internal/health", quiet=True)[0] == 200, 60, "no health")

    def restart(self) -> None:
        docker("restart", "-t0", self.name)
        self.wait()

    def remove(self) -> None:
        for session in self.sessions:
            session.kill()
            session.wait()
        docker("rm", "--force", "--volumes", self.name)

    def running(self) -> bool:
        return docker("inspect", "--format={{.State.Running}}", self.name).strip() == "true"

    def logs(self) -> str:
        done = subprocess.run(["docker", "logs", self.name], capture_output=True, text=True)
        return done.stdout + done.stderr

    def port(self, port: int) -> int:
        return int(docker("port", self.name, f"{port}/tcp").splitlines()[0].rpartition(":")[2])

    # --- the framework ------------------------------------------------------------------------

    def call(
        self, method: str, path: str, sent: Any = None, *, quiet: bool = False
    ) -> tuple[int, Any]:
        """`quiet`: an answer that does not come is status 0."""
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{self.port(8000)}{path}",
                method=method,
                data=None if sent is None else json.dumps(sent).encode(),
                headers={"Authorization": f"Bearer {self.token}"},
            )
            with urllib.request.urlopen(request, timeout=30) as answer:
                return answer.status, json.loads(answer.read() or b"null")
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"null")
        except (OSError, AssertionError, IndexError) as error:
            if quiet:
                return 0, error
            raise

    def state(self, team: Team) -> str | None:
        """`None` for a team the instance does not know, which is `404` and nothing else."""
        status, body = self.call("GET", f"/internal/status?team_id={team.id}")
        if status == 404:
            return None
        assert status == 200, f"status answered {status}"
        return body["state"]

    def provision(self, *teams: Team) -> None:
        for team in teams:
            assert self.call("POST", "/internal/provision", team.body)[0] == 202
        for team in teams:
            until(lambda t=team: self.state(t) != "provisioning", 60, "still provisioning")
            assert self.state(team) == "ready", self.logs()

    def teardown(self, team: Team) -> None:
        answer = self.call("POST", "/internal/teardown", {"team_id": team.id})
        assert answer == (200, {"state": "removed"}), self.logs()

    # --- inside -------------------------------------------------------------------------------

    def run(self, *argv: str, user: str = "0:0", data: str | None = None) -> Done:
        """Beside the game, with the container's own rights and not through `sshd`."""
        interactive = [] if data is None else ["--interactive"]
        command = ["docker", "exec", *interactive, f"--user={user}", self.name, *argv]
        return subprocess.run(command, capture_output=True, text=True, input=data)

    def sh(self, line: str, user: str = "0:0") -> str:
        done = self.run("sh", "-c", line, user=user)
        assert done.returncode == 0, f"{line}: {done.stdout}{done.stderr}"
        return done.stdout.strip()

    def python(self, code: str, *arguments: str, user: str = "0:0") -> str:
        done = self.run("python3", "-I", "-c", code, *arguments, user=user)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def ids(self, name: str) -> str:
        """`uid:gid` of an account."""
        return self.sh(f"echo $(id -u {name}):$(id -g {name})")

    def processes(self) -> list[dict[str, str]]:
        """Every process but this look at them."""
        listing = """
import os
for pid in os.listdir("/proc"):
    if pid.isdigit() and int(pid) != os.getpid():
        try:
            status = open(f"/proc/{pid}/status").read()
            title = open(f"/proc/{pid}/cmdline").read()
        except OSError:
            continue
        fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
        print(pid, fields["PPid"].strip(), *fields["Uid"].split()[:3], fields["Gid"].split()[0],
              fields["State"].split()[0], fields["Threads"].strip(),
              title.replace(chr(0), " ").replace(chr(10), " ").strip())
"""
        names = ("pid", "parent", "real", "effective", "saved", "group", "state", "threads")
        names += ("title",)
        lines = self.python(listing).splitlines()
        return [dict(zip(names, [*line.split(" ", 8), ""], strict=False)) for line in lines]

    def of(self, uids: Iterable[str]) -> list[dict[str, str]]:
        """The processes of these ids that are not dead."""
        wanted = set(uids)
        return [
            p
            for p in self.processes()
            if wanted & {p["real"], p["effective"], p["saved"]}
            and not (p["state"] == "Z" and p["threads"] == "1")
        ]

    # --- players ------------------------------------------------------------------------------

    def command(self, team: Team, *options: str, player: str | None = None) -> list[str]:
        name = player or team.players[0]
        port, key = str(self.port(22)), str(team.key)
        return [*SSH, "-oBatchMode=yes", "-p", port, "-i", key, *options, f"{name}@127.0.0.1"]

    def ssh(
        self, team: Team, line: str, *options: str, player: str | None = None, data: str = ""
    ) -> Done:
        command = [*self.command(team, *options, player=player), line]
        return subprocess.run(command, capture_output=True, text=True, input=data, timeout=60)

    def play(self, team: Team, line: str, player: str | None = None) -> str:
        done = self.ssh(team, line, player=player)
        assert done.returncode == 0, f"{line}: {done.stdout}{done.stderr}"
        return done.stdout.strip()

    def play_python(self, team: Team, code: str, player: str | None = None) -> str:
        """Code run by a player, in a session of theirs."""
        done = self.ssh(team, f"{PYTHON} -I -", player=player, data=code)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def open(
        self, team: Team, line: str, *options: str, player: str | None = None
    ) -> subprocess.Popen[str]:
        """A session that stays, with its input held open. It has begun once it prints a line."""
        session = subprocess.Popen(
            [*self.command(team, *options, player=player), line],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.sessions.append(session)
        return session

    def jobs(self, times: int = 1) -> None:
        """Run every team's job now: what cron does at the next minute."""
        command = f"{PYTHON} -I -S /usr/local/libexec/game/switch.py jobs"
        self.sh(f"i=0; while [ $i -lt {times} ]; do {command}; i=$((i+1)); done")


def archive(files: dict[str, bytes], mode: int) -> bytes:
    """As root's, with the directories that lead there."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        made: set[str] = set()
        for name, content in files.items():
            for parent in reversed(Path(name).parents[:-1]):
                if str(parent) not in made and str(parent).count("/") >= 1:
                    entry = tarfile.TarInfo(str(parent))
                    entry.type, entry.mode = tarfile.DIRTYPE, 0o755
                    tar.addfile(entry)
                made.add(str(parent))
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(content), mode
            tar.addfile(entry, io.BytesIO(content))
    return buffer.getvalue()
