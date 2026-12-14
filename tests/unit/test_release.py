"""The release's own check of the tag against the manifest, run as the workflow runs it."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]


def command() -> str:
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    steps = workflow["jobs"]["publish"]["steps"]
    (found,) = [s for s in steps if s.get("name") == "The tag is the manifest's version"]
    return found["run"]


@pytest.mark.parametrize(
    ("tag", "version", "passes"),
    [
        ("v1.0.0", "1.0.0", True),
        ("v1.0.1", "1.0.0", False),
        ("v1.0.0-rc.1", "1.0.0-rc.1", True),
        ("v1.0.0-rc.1", "1.0.0-rc11", False),  # a point is a point, not any character
        ("v1.0.0", "1.0.0-rc.1", False),  # the whole line, not its start
    ],
)
def test_the_tag_is_the_manifests_version(
    tmp_path: Path, tag: str, version: str, passes: bool
) -> None:
    (tmp_path / "minigame.yaml").write_text(f"version: {version}\n")
    done = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", command()],
        cwd=tmp_path,
        env={**os.environ, "GITHUB_REF_NAME": tag},
    )
    assert (done.returncode == 0) is passes
