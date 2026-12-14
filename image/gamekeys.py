#!/usr/local/bin/python3 -IS
"""The key of an account, for `sshd`: `gamekeys <account> <fingerprint>` prints it when the offered
key is the account's and the account has a connection left.

`sshd` creates a connection's processes itself, outside every limit of the account's, so the number
of connections is what bounds them. A connection is its monitor, the process of root's that runs
this: it lives exactly as long as the connection does, and its start time tells it from a later
process with the same number. `sshd` asks twice for one login, when the key is offered and when it
has signed, and both times it is the same monitor.

A slot is taken when the key is offered, before anybody proved to hold it. Whoever knows an
account's public key can therefore hold its slots for as long as `sshd` keeps a connection that does
not log in (`LoginGraceTime`); the README says so.

Anything that goes wrong here prints nothing, and the login is refused.
"""

import fcntl
import os
import sys

KEYS = "/etc/ssh/game-keys"
SLOTS = "/var/lib/game-slots"
LETTERS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")


def is_account(name: str) -> bool:
    """`p-` and what the contract allows after it. The name is whatever the client sent, and nothing
    else may become part of a path."""
    return name.startswith("p-") and len(name) <= 28 and LETTERS.issuperset(name)


def started(pid: str) -> str | None:
    """When a process started, as the kernel counts; nothing once it has gone."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as file:
            content = file.read()
    except FileNotFoundError, ProcessLookupError:
        return None
    # The second field is a name in brackets and can hold anything; the start time is the 22nd.
    return content.rpartition(b")")[2].split()[19].decode("ascii")


def admit(account: str, most: int) -> bool:
    """Whether this connection is one of the account's `most`. It is written down if it is new."""
    monitor = str(os.getppid())
    since = started(monitor)
    if since is None:
        return False  # the connection has ended meanwhile
    mine = [monitor, since]
    descriptor = os.open(f"{SLOTS}/{account}", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with open(descriptor, "r+", encoding="ascii") as slots:
        fcntl.flock(slots, fcntl.LOCK_EX)
        held = [line.split() for line in slots]
        held = [slot for slot in held if started(slot[0]) == slot[1]]
        if mine in held:
            return True
        if len(held) >= most:
            return False
        slots.seek(0)
        slots.truncate()
        slots.writelines(f"{pid} {start}\n" for pid, start in [*held, mine])
        return True


def main(account: str, fingerprint: str) -> None:
    if not is_account(account):
        return
    try:
        with open(f"{KEYS}/{account}", encoding="ascii") as file:
            most, known, key = file.read().splitlines()
    except FileNotFoundError:
        return
    if fingerprint == known and admit(account, int(most)):
        print(f"restrict,pty {key}")


if __name__ == "__main__":
    main(*sys.argv[1:])
