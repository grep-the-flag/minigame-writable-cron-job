import os
from collections.abc import Callable, Iterator

import pytest

from tests.image.container import ROOT, Container, Team, docker, new_team


@pytest.fixture(scope="session")
def image() -> str:
    """`GAME_IMAGE`, or the working tree's."""
    name = os.environ.get("GAME_IMAGE")
    if name is None:
        name = "writable-cron-job:test"
        docker("build", "--quiet", f"--tag={name}", str(ROOT))
    return name


@pytest.fixture(scope="session")
def teams(tmp_path_factory: pytest.TempPathFactory) -> Callable[..., Team]:
    directory = tmp_path_factory.mktemp("keys")

    def make(players: int = 1, team_id: str | None = None) -> Team:
        return new_team(directory, players, team_id)

    return make


@pytest.fixture
def start(image: str) -> Iterator[Callable[..., Container]]:
    """Containers of a test's own."""
    started: list[Container] = []

    def one(image: str = image, files: dict[str, bytes] | None = None) -> Container:
        container = Container(image, files or {})
        started.append(container)
        container.start()
        return container

    yield one
    for container in started:
        container.remove()


@pytest.fixture
def game(start: Callable[..., Container]) -> Container:
    return start()


@pytest.fixture(scope="module")
def shared(image: str) -> Iterator[Container]:
    """One container for the tests of a module that leave it as they found it."""
    container = Container(image)
    container.start()
    yield container
    container.remove()
