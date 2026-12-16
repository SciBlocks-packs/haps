"""`haps publish`, `serve` and `unpublish` against a HAPS on this machine.

What is published survives `serve`: the UUIDs a platform knows stay the same
from one `serve` to the next, until `unpublish`.

Starts pybigdft's local stack (ebservice + ebuffer, no runtime) on free ports,
then `haps serve` as a separate process, as an administrator would. No BigDFT
job runs: the image is a stand-in file, which is all publishing and starting
a runtime need. Skipped when the local extra is not installed.
"""

from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("ebservice")
pytest.importorskip("ebuffer")

REPO = Path(__file__).resolve().parents[1]
SERVICE = REPO / "services" / "pybigdft"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for(log: Path, text: str, proc: subprocess.Popen, timeout: float = 90) -> None:
    """Until *text* appears in *log*; fails if *proc* ends first or time runs out."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log.exists() and text in log.read_text(errors="replace"):
            return
        if proc.poll() is not None:
            pytest.fail(f"ended before {text!r}:\n{log.read_text(errors='replace')}")
        time.sleep(0.5)
    pytest.fail(f"no {text!r} after {timeout} s:\n{log.read_text(errors='replace')}")


def _haps(*args: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "sciblocks_haps", *args], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=120)


@pytest.fixture
def stack(tmp_path):
    ports = _free_port(), _free_port()
    env = {**os.environ,
           "HAPS_LOCAL_STATE_DIR": str(tmp_path / "state"),
           "HAPS_LOCAL_EBSERVICE_PORT": str(ports[0]),
           "HAPS_LOCAL_EBUFFER_PORT": str(ports[1]),
           "HAPS_SERVERS_EBSERVICE_URL": f"http://127.0.0.1:{ports[0]}/api/v1",
           "HAPS_SERVERS_EBUFFER_URL": f"http://127.0.0.1:{ports[1]}/api/v1",
           "PYTHONPATH": str(SERVICE), "PYTHONUNBUFFERED": "1"}
    log = tmp_path / "stack.out"
    with log.open("w") as out:
        proc = subprocess.Popen([sys.executable, "-m", "pybigdft_haps.local_stack", "--clean",
                                 "--no-runtime", "--no-dryrun"], cwd=SERVICE, env=env,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        _wait_for(log, "services ready", proc)
    except BaseException:
        os.killpg(proc.pid, signal.SIGINT)
        raise
    yield ports
    os.killpg(proc.pid, signal.SIGINT)
    proc.wait(timeout=30)


UUID = re.compile(r"\(([0-9a-f-]{36})\)")


def _serve_once(common: list[str], env: dict, log: Path) -> str:
    """`haps serve` until it serves, the status meanwhile, then Ctrl-C; returns the status."""
    with log.open("w") as out:
        serving = subprocess.Popen([sys.executable, "-m", "sciblocks_haps", "serve", *common],
                                   cwd=REPO, env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        _wait_for(log, "── serving.", serving)
        status = _haps("status", *common, env=env).stdout
    finally:
        serving.send_signal(signal.SIGINT)
        serving.wait(timeout=120)
    rest = log.read_text()
    assert serving.returncode == 0, rest
    assert "unpublished" not in rest, rest
    return status


def test_publication_outlives_serve_until_unpublished(stack, tmp_path):
    image = tmp_path / "stand-in.sif"
    image.write_bytes(b"not an image: nothing is run")
    pack = tmp_path / "packs" / "pybigdft"
    pack.mkdir(parents=True)
    pack.joinpath("config.yaml").write_text(
        "pack:\n  applications:\n"
        "    - {name: bigdft, mime_type: application/x-bigdft}\n"
        "    - {name: bigdft-dryrun, mime_type: application/x-bigdft-dryrun}\n")
    credentials = tmp_path / "local.env"
    credentials.write_text("\n".join([
        f"HAPS_SERVERS_EBSERVICE_URL=http://127.0.0.1:{stack[0]}/api/v1",
        f"HAPS_SERVERS_EBUFFER_URL=http://127.0.0.1:{stack[1]}/api/v1",
        "HAPS_APPLICATION_INSTANCE=test",
        # The local stack's own maintainer account (services/pybigdft/haps.toml).
        "HAPS_MAINTAINER_USERNAME=maintainer",
        "HAPS_MAINTAINER_PASSWORD=maintainer-local-demo",
        "HAPS_MAINTAINER_EMAIL=maintainer@haps.localhost",
        f"HAPS_RUNTIME_IMAGE={image}",
        f"HAPS_RUNTIME_WORKDIR={tmp_path / 'runs'}",
        f"HAPS_DRYRUN_WORKDIR={tmp_path / 'dryruns'}",
    ]) + "\n")
    credentials.chmod(0o600)
    env = {**os.environ, "HAPS_STATE_DIR": str(tmp_path / "haps-state"), "PYTHONUNBUFFERED": "1"}
    common = ["--pack", str(pack), "--env", str(credentials)]

    published = _haps("publish", *common, env=env)
    assert published.returncode == 0, published.stdout + published.stderr
    status = _haps("status", *common, env=env).stdout
    assert "application/x-bigdft-test" in status
    assert status.count("application  ") == 2, status
    assert status.count("runtime      ") == 2, status
    uuids = UUID.findall(status)
    assert len(uuids) == 4, status

    first = _serve_once(common, env, tmp_path / "serve-1.out")
    assert UUID.findall(first) == uuids, first
    stopped = _haps("status", *common, env=env).stdout
    assert UUID.findall(stopped) == uuids, stopped      # still published, the same

    second = _serve_once(common, env, tmp_path / "serve-2.out")
    assert UUID.findall(second) == uuids, second
    republished = _haps("publish", *common, env=env)
    assert republished.returncode == 0, republished.stderr
    assert UUID.findall(_haps("status", *common, env=env).stdout) == uuids

    retired = _haps("unpublish", *common, env=env)
    assert retired.returncode == 0, retired.stderr
    assert "unpublished application" in retired.stdout
    after = _haps("status", *common, env=env).stdout
    assert after.count("not published") == 2, after
