"""The image tests' own helper: what it makes of an answer decides what they show."""

from pathlib import Path
from typing import Any

import pytest

from tests.image.container import Container, Team


@pytest.mark.parametrize(
    ("answer", "state"),
    [
        ((200, {"state": "ready"}), "ready"),
        ((200, {"state": "error"}), "error"),
        ((404, None), None),
    ],
)
def test_the_state_of_a_team(
    monkeypatch: pytest.MonkeyPatch, answer: tuple[int, Any], state: str | None
) -> None:
    assert asked(monkeypatch, answer) == state


@pytest.mark.parametrize("status", [202, 400, 401, 405, 500, 503])
def test_no_other_answer_passes_for_a_team_that_is_not_there(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    with pytest.raises(AssertionError, match=str(status)):
        asked(monkeypatch, (status, None))


def asked(monkeypatch: pytest.MonkeyPatch, answer: tuple[int, Any]) -> str | None:
    def call(self: Container, method: str, path: str) -> tuple[int, Any]:
        return answer

    monkeypatch.setattr(Container, "call", call)
    return Container("none").state(Team({"team_id": "t"}, Path("none")))
