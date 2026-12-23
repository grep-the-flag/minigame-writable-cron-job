"""What the image is made of."""

import json
from collections.abc import Callable

import pytest

from tests.image.container import Container, Team, docker, manifest

Teams = Callable[..., Team]


@pytest.fixture(scope="module")
def inside(image: str) -> Callable[[str], str]:
    """The image as it was built: nothing of the game has run."""
    return lambda line: docker("run", "--rm", "--entrypoint=sh", image, "-c", line).strip()


def test_no_program_lends_its_owners_rights(inside: Callable[[str], str]) -> None:
    look = "find / -xdev \\( -perm -4000 -o -perm -2000 \\) ! -type l 2>/dev/null"
    assert inside(f"{look} | wc -l") == "0"
    assert inside("command -v sudo doas || echo none") == "none"


def test_what_sshd_needs_and_what_it_must_not_have(inside: Callable[[str], str]) -> None:
    assert inside("grep -c ^tty: /etc/group") == "1"
    assert inside("/usr/sbin/sshd -V 2>&1").startswith("OpenSSH_10.")
    assert "pam" not in inside(
        "ldd /usr/sbin/sshd /usr/lib/ssh/sshd-session /usr/lib/ssh/sshd-auth"
    )
    assert inside("busybox | head -n 1").startswith("BusyBox v1.38.")


def test_nothing_that_belongs_to_one_container_is_in_the_image(
    inside: Callable[[str], str],
) -> None:
    assert inside("ls /etc/ssh/ssh_host_* /var/lib/game* 2>/dev/null | wc -l") == "0"
    assert "* * * * * exec" in inside("cat /etc/crontabs/*")
    assert inside("cat /etc/crontabs/* | wc -l") == "1", "the distribution's jobs are gone"


def test_the_shells_interpreter_can_be_run_and_not_read(inside: Callable[[str], str]) -> None:
    assert inside("stat -c '%a %u %g' /usr/local/libexec/game/sh") == "711 0 0"
    assert inside("head -n 1 /usr/local/libexec/game/gameshell") == "#!/usr/local/libexec/game/sh"
    for name in ("gameshell", "switch.py", "account.py"):
        assert inside(f"stat -c '%u %g' /usr/local/libexec/game/{name}") == "0 0"


def test_the_accounts_the_image_brings(inside: Callable[[str], str]) -> None:
    for name, uid in (("gamekeys", "990"), ("reaper", "991")):
        assert inside(f"id -u {name}") == uid
        assert inside(f"grep -c '^{name}:!:' /etc/shadow") == "1"
        assert inside(f"grep ^{name}: /etc/passwd").endswith(":/sbin/nologin")


def test_how_the_image_is_started(image: str) -> None:
    config = json.loads(docker("inspect", "--format={{json .Config}}", image))
    assert config["Entrypoint"] == ["/sbin/tini", "--"]
    assert "Healthcheck" not in config
    assert config.get("User", "") == ""
    asked = {f"{port['port']}/tcp" for port in manifest()["tcp_ports"]}
    assert set(config["ExposedPorts"]) == asked | {f"{manifest()['http']['port']}/tcp"}


WRITABLE = """
import os
found = set()
for top, directories, files in os.walk("/"):
    if top == "/":
        directories[:] = [d for d in directories if d not in ("proc", "sys")]
    if os.access(top, os.W_OK):
        found.add(top)
    for name in files:
        path = os.path.join(top, name)
        if not os.path.islink(path) and os.access(path, os.W_OK):
            found.add(path)
for extra in EXTRA:
    if os.access(extra, os.W_OK):
        found.add(extra)
print("\\n".join(sorted(found)))
"""
DEVICES = {f"/dev/{name}" for name in ("full", "null", "random", "tty", "urandom", "zero")}


def test_where_players_and_the_service_account_may_write(shared: Container, teams: Teams) -> None:
    """The directories of a team cannot be listed, so those are named; everything else is found."""
    team, other = teams(2), teams(1)
    shared.provision(team, other)
    extra = [
        place
        for t in (team, other)
        for place in (
            *(t.home(name) for name in (*t.players, t.service)),
            f"/home/{t.handle}",
            f"/opt/maintenance/{t.handle}",
            t.script,
            t.log,
            f"{t.home(t.service)}/flag",
        )
    ]
    code = WRITABLE.replace("EXTRA", repr(extra))
    player = set(shared.python(code, user=shared.ids(team.players[0])).splitlines())
    terminals = {"/dev/ptmx", "/dev/pts/ptmx"}
    assert player - DEVICES - terminals == {team.home(team.players[0]), team.script}
    service = set(shared.python(code, user=shared.ids(team.service)).splitlines())
    assert service - DEVICES - terminals == {team.home(team.service), team.script, team.log}
    script = f"/usr/local/bin/python3 -I -c 'exec(bytes.fromhex(\"{code.encode().hex()}\"))'"
    in_session = set(shared.ssh(team, script, "-tt").stdout.split())
    (terminal,) = in_session - player
    assert terminal.startswith("/dev/pts/")
    for directory in ("/tmp", "/var/tmp", "/dev/shm", "/dev/mqueue", "/run"):
        assert shared.run("touch", f"{directory}/x", user=shared.ids(team.players[0])).returncode
    queue = "import ctypes; print(ctypes.CDLL(None).mq_open(b'/q', 0o102, 0o600, None))"
    assert shared.python(queue, user=shared.ids(team.players[0])) == "-1"


def test_the_image_carries_no_installer(inside: Callable[[str], str]) -> None:
    """The game installs nothing at run time, and a player has one tool less. `ensurepip` holds a
    copy of `pip` of its own."""
    names = "-name pip -o -name 'pip3*' -o -name 'pip-*' -o -name '*.whl' -o -name ensurepip"
    found = f"find / -xdev \\( {names} \\) 2>/dev/null"
    assert inside(found) == ""
    assert inside("command -v pip pip3 pip3.15 || echo none") == "none"
    for module in ("pip", "ensurepip"):
        said = inside(f"python3 -c 'import {module}' 2>&1 || true").splitlines()[-1]
        assert said.startswith("ModuleNotFoundError:"), said
        assert f"'{module}'" in said
