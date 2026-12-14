"""What of `switch.py` can be looked at without being root. The rest is the image tests'."""

import errno
import os
from pathlib import Path

import pytest

from image import switch


def test_a_job_that_cannot_be_started_does_not_keep_the_next_team_from_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for number, team in enumerate(("a", "b", "c")):
        line = f"2000{number} 20009 32 20480 team-{team}\n"
        tmp_path.joinpath(f"svc-team-{team}").write_text(line)
    started: list[int] = []

    def fork() -> int:
        started.append(len(started))
        if len(started) == 2:
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        return 4711  # the parent's side of it

    monkeypatch.setattr(switch, "JOBS", str(tmp_path))
    monkeypatch.setattr(os, "fork", fork)
    switch.jobs()
    assert len(started) == 3, "one for every team"
    assert capsys.readouterr().err == "no process for the job of svc-team-b: EAGAIN\n"
