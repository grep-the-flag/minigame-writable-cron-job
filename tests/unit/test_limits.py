import pytest

from game.limits import CHANNELS, limits


@pytest.mark.parametrize(
    ("pids", "players", "processes", "connections"),
    [
        (1024, 0, 32, 4),  # the service account alone: B = 256
        (1024, 1, 32, 4),  # B = 128
        (1024, 5, 26, 4),  # B = 42
        (1024, 11, 13, 2),  # B = 21: the last team inside a quarter
        (1024, 12, 12, 2),  # B = 20, the floor
        (1024, 24, 12, 2),
        (1024, 60, 12, 2),
        (4096, 24, 24, 4),  # an operator's override: B = 40
        (256, 2, 13, 2),  # B = 21
    ],
)
def test_the_arithmetic(pids: int, players: int, processes: int, connections: int) -> None:
    assert (limits(pids, players).processes, limits(pids, players).connections) == (
        processes,
        connections,
    )


@pytest.mark.parametrize("pids", [64, 256, 1024, 4096, 32768])
def test_an_account_stays_within_its_budget(pids: int) -> None:
    for players in range(61):
        budget = max(20, pids // 4 // (players + 1))
        allowed = limits(pids, players)
        assert allowed.processes + allowed.connections * (2 + CHANNELS) <= budget
        assert allowed.processes >= 8
        assert allowed.connections >= 2


def test_what_the_readme_says_about_team_sizes() -> None:
    def team(players: int) -> int:
        allowed = limits(1024, players)
        return (players + 1) * (allowed.processes + allowed.connections * (2 + CHANNELS))

    assert all(team(players) <= 1024 // 4 for players in range(12))
    assert all(team(players) <= 1024 // 2 for players in range(25))
