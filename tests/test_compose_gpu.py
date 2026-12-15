"""The GPU switch, read by a real ``docker compose``.

The writer tests prove the file says what we meant; only compose itself proves that
``extends`` with a name ``.env`` completes, and ``profiles: !reset``, mean what we meant.
Nothing is started: ``docker compose config`` is the whole check.

Skipped automatically when no Docker daemon is reachable.
"""

from __future__ import annotations

import subprocess

import pytest
import yaml

from core.manifest import Manifest
from core.model import BundlePlan, PlannedGpu
from render import writer
from tests.conftest import requires_docker

pytestmark = [pytest.mark.docker, requires_docker]


@pytest.fixture
def dist(tmp_path):
    gpu = Manifest.from_dict({"gpu": ["wsl"]}).gpu
    plan = BundlePlan(
        name="gputest",
        named_volumes={"state": "/var/lib/app"},
        gpu=PlannedGpu(env="GPU", default=gpu.default, modes=gpu.modes),
    )
    output = tmp_path / "dist"
    writer.render(plan, output, image_ref="gputest:latest")
    return output


def _config(dist, env: str) -> dict:
    (dist / ".env").write_text(env, encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        ["docker", "compose", "--env-file", ".env", "config", "--format", "yaml"],  # noqa: S607
        cwd=dist,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return yaml.safe_load(result.stdout)


def test_off_adds_nothing_and_starts_only_the_bundle(dist):
    services = _config(dist, "GPU=off\n")["services"]

    assert list(services) == ["gputest"]
    assert "devices" not in services["gputest"]
    assert [v["target"] for v in services["gputest"]["volumes"]] == ["/var/lib/app"]


def test_an_unset_key_falls_back_to_the_default(dist):
    assert "devices" not in _config(dist, "")["services"]["gputest"]


def test_a_mode_merges_its_device_and_mounts_into_the_bundle(dist):
    services = _config(dist, "GPU=wsl\n")["services"]

    assert list(services) == ["gputest"]
    bundle = services["gputest"]
    assert [d["source"] for d in bundle["devices"]] == ["/dev/dxg"]
    mounts = {v["target"]: v for v in bundle["volumes"]}
    assert set(mounts) == {"/var/lib/app", "/usr/lib/wsl"}
    assert mounts["/usr/lib/wsl"]["read_only"] is True
    assert bundle["container_name"] == "gputest"
    assert "profiles" not in bundle


def test_an_unknown_mode_fails_loudly(dist):
    (dist / ".env").write_text("GPU=cuda\n", encoding="utf-8")
    result = subprocess.run(  # noqa: S603
        ["docker", "compose", "--env-file", ".env", "config"],  # noqa: S607
        cwd=dist,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0
    assert "gputest-gpu-cuda" in result.stderr
