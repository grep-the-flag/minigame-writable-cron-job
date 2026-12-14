"""How many processes and connections an account may have.

`sshd` creates a connection's processes outside any limit of the account's, so a team is bounded by
two numbers together: what its shells may start, and how many connections it may hold. The README
states what that means for a team's size.
"""

from dataclasses import dataclass

# `MaxSessions` in `sshd_config`. A connection costs two processes — root's monitor and the
# account's own — and one for each session open in it.
CHANNELS = 2
CONNECTION = 2 + CHANNELS

# The largest file an account may write, in the 512-byte blocks `ulimit -f` counts: 10 MiB.
BLOCKS = 20480


@dataclass(frozen=True)
class Limits:
    processes: int
    connections: int
    blocks: int = BLOCKS


def limits(pids: int, players: int) -> Limits:
    """The share of an account in a team of `players`: a quarter of the instance for the whole
    team, but at least 20 processes for each account, which is the least that can be played with."""
    budget = max(20, pids // 4 // (players + 1))
    connections = max(2, min(4, budget // 10))
    processes = max(8, min(32, budget - connections * CONNECTION))
    return Limits(processes, connections)
