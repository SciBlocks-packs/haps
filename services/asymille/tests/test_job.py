"""A real job: in the image, then through `haps serve` on a HAPS on this machine.

    docker build -t asymille-job services/asymille/image
    ASYMILLE_JOB_IMAGE=asymille-job uv run python -m pytest -q services/asymille/tests/test_job.py

Skipped unless ASYMILLE_JOB_IMAGE names an image a local Docker holds. The
image is started the way the runtime starts it, except that Docker stands in
for Apptainer (stand-in/apptainer): no network, a read-only root, no home, the
run directory alone mounted at its own path.

What this shows: the orchestrator, the runtime, the image and the job program
work together, and a job's outcome reaches the submitter as the XGTD says.
What it does not: that the image runs under Apptainer itself.
"""

from __future__ import annotations

import io
import json
import math
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[1]
REPO = SERVICE.parents[1]
STAND_IN = Path(__file__).resolve().parent / "stand-in"
IMAGE = os.environ.get("ASYMILLE_JOB_IMAGE", "")


def _has_image() -> bool:
    if not IMAGE or shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode == 0


pytestmark = pytest.mark.skipif(not _has_image(), reason="needs ASYMILLE_JOB_IMAGE: the job image in a local Docker")

JOB = {"data": "peaks.csv", "x": "Energy", "y": "Counts", "fit": {"model": "p1:gaussian + p2:gaussian + bg:linear"},
       "figure": {"journal": "aps-1", "format": "pdf"}}


def table() -> str:
    """Two Gaussian peaks on a sloping line, with noise."""
    rng = random.Random(0)
    lines = ["Energy (eV);Counts"]
    for i in range(400):
        x = 10 * i / 399
        y = 3 * math.exp(-(x - 4) ** 2 / (2 * 0.5 ** 2)) + 1.5 * math.exp(-(x - 6.5) ** 2 / (2 * 0.8 ** 2)) + 0.2 + 0.05 * x + rng.gauss(0, 0.05)
        lines.append(f"{x:.6f};{y:.6f}")
    return "\n".join(lines) + "\n"


def stand_in_env() -> dict:
    return {**os.environ, "PATH": f"{STAND_IN}{os.pathsep}{os.environ['PATH']}", "ASYMILLE_JOB_IMAGE": IMAGE}


def test_the_image_runs_a_job_as_the_runtime_starts_it(tmp_path, monkeypatch):
    from asymille_haps import runtime

    monkeypatch.setenv("PATH", stand_in_env()["PATH"])
    work = tmp_path / "work"
    work.mkdir()
    (work / "peaks.csv").write_text(table())
    (work / "two.json").write_text(json.dumps(JOB))
    argv = runtime.container_argv(tmp_path / "stand-in.sif", work, [runtime.PROGRAM, ".", "two"], [], 1)
    done = subprocess.run(argv, cwd=work, capture_output=True, text=True, timeout=300, env=stand_in_env())
    assert done.returncode == 0, done.stderr
    ok, summary = runtime.outcome(work, done.returncode, done.stdout, done.stderr)
    assert ok and summary.startswith("fit converged") and "figure.pdf 86 x 61.4 mm" in summary
    assert sorted(runtime.made(work)) == ["out/curve.csv", "out/figure.json", "out/figure.pdf", "out/report.txt", "out/result.json"]
    said = json.loads((work / "out" / "result.json").read_text())
    found = {p["name"]: p["value"] for p in said["fit"]["params"]}
    assert abs(found["p1_center"] - 4) < 0.02 and abs(found["p2_center"] - 6.5) < 0.05
    # a refusal is a result: exit 0, ok false, and Asymille's own sentence
    (work / "bad.json").write_text(json.dumps({**JOB, "y": "Count"}))
    shutil.rmtree(work / "out")
    argv = runtime.container_argv(tmp_path / "stand-in.sif", work, [runtime.PROGRAM, ".", "bad"], [], 1)
    done = subprocess.run(argv, cwd=work, capture_output=True, text=True, timeout=300, env=stand_in_env())
    ok, summary = runtime.outcome(work, done.returncode, done.stdout, done.stderr)
    assert done.returncode == 0 and not ok and "no column 'Count'. The file holds 1: Energy, 2: Counts" in summary


# ── through `haps serve`, on a HAPS on this machine ──────────────────────────

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for(log: Path, text: str, proc: subprocess.Popen, timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log.exists() and text in log.read_text(errors="replace"):
            return
        if proc.poll() is not None:
            pytest.fail(f"ended before {text!r}:\n{log.read_text(errors='replace')}")
        time.sleep(0.5)
    pytest.fail(f"no {text!r} after {timeout} s:\n{log.read_text(errors='replace')}")


@pytest.fixture
def served(tmp_path):
    """A local HAPS (pybigdft's local stack, services only) and `haps serve` for a pack that needs asymille."""
    pytest.importorskip("ebservice")
    pytest.importorskip("ebuffer")
    ports = _free_port(), _free_port()
    urls = {"ebservice_url": f"http://127.0.0.1:{ports[0]}/api/v1", "ebuffer_url": f"http://127.0.0.1:{ports[1]}/api/v1"}
    stack_env = {**os.environ, "HAPS_LOCAL_STATE_DIR": str(tmp_path / "state"), "HAPS_LOCAL_EBSERVICE_PORT": str(ports[0]),
                 "HAPS_LOCAL_EBUFFER_PORT": str(ports[1]), "HAPS_SERVERS_EBSERVICE_URL": urls["ebservice_url"],
                 "HAPS_SERVERS_EBUFFER_URL": urls["ebuffer_url"], "PYTHONPATH": str(REPO / "services" / "pybigdft"), "PYTHONUNBUFFERED": "1"}
    stack_log = tmp_path / "stack.out"
    with stack_log.open("w") as out:
        stack = subprocess.Popen([sys.executable, "-m", "pybigdft_haps.local_stack", "--clean", "--no-runtime", "--no-dryrun"],
                                 cwd=REPO / "services" / "pybigdft", env=stack_env, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    serving = None
    try:
        _wait_for(stack_log, "services ready", stack)
        pack = tmp_path / "packs" / "asymille"
        pack.mkdir(parents=True)
        pack.joinpath("config.yaml").write_text("pack:\n  applications:\n    - {name: asymille, mime_type: application/x-asymille, role: compute}\n")
        image = tmp_path / "stand-in.sif"
        image.write_bytes(b"not an image: stand-in/apptainer runs the Docker image instead")
        credentials = tmp_path / "local.env"
        credentials.write_text("\n".join([
            f"HAPS_SERVERS_EBSERVICE_URL={urls['ebservice_url']}", f"HAPS_SERVERS_EBUFFER_URL={urls['ebuffer_url']}",
            "HAPS_APPLICATION_INSTANCE=test",
            # the local stack's own maintainer account (services/pybigdft/haps.toml)
            "HAPS_MAINTAINER_USERNAME=maintainer", "HAPS_MAINTAINER_PASSWORD=maintainer-local-demo", "HAPS_MAINTAINER_EMAIL=maintainer@haps.localhost",
            f"HAPS_ASYMILLE_IMAGE={image}", f"HAPS_ASYMILLE_WORKDIR={tmp_path / 'runs'}",
        ]) + "\n")
        credentials.chmod(0o600)
        log = tmp_path / "serve.out"
        env = {**stand_in_env(), "HAPS_STATE_DIR": str(tmp_path / "haps-state"), "PYTHONUNBUFFERED": "1"}
        with log.open("w") as out:
            serving = subprocess.Popen([sys.executable, "-m", "sciblocks_haps", "serve", "--pack", str(pack), "--env", str(credentials)],
                                       cwd=REPO, env=env, stdout=out, stderr=subprocess.STDOUT)
        _wait_for(log, "── serving.", serving)
        yield {**urls, "log": log, "state": tmp_path / "haps-state"}
    finally:
        if serving is not None and serving.poll() is None:
            serving.send_signal(signal.SIGINT)
            serving.wait(timeout=120)
        os.killpg(stack.pid, signal.SIGINT)
        stack.wait(timeout=30)


def _archive(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _submit(client, app, name: str, files: dict[str, str]):
    """One job, as a submitter posts it: an input buffer, an output buffer, the arguments in the XGTD's order."""
    data = _archive(files)
    ebin = client.buffers.create(reserved_size=len(data), lifespan=600)
    ebin.fill(data)
    ebout = client.buffers.create(reserved_size=16 * 1024 * 1024, lifespan=600)
    job = client.mservices.create_job(app.uuid, {"arguments": [name, "120"], "ebin": [ebin.uuid], "ebout": [ebout.uuid], "tags": []})
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        job = client.mservices.get_job(app.uuid, job.uuid)
        status = job.run_status.value if job.run_status is not None else "PENDING"
        if status in ("COMPLETED", "FAILED", "CANCELLED", "STOPPED"):
            return status, job, ebout
        time.sleep(0.5)
    pytest.fail(f"job {job.uuid} still {status} after 180 s")


def test_a_job_through_haps_serve_comes_back_as_the_xgtd_says(served):
    from haps_client import HapsClient

    # the submitter: the account the local stack creates for one ([user] of services/pybigdft/haps.toml)
    client = HapsClient(ebservice_url=served["ebservice_url"], ebuffer_url=served["ebuffer_url"], username="agent", password="agent-local-demo")
    try:
        (app,) = [a for a in client.mservices.find(mime_type="application/x-asymille-test") if a.state is not None and a.state >= 0]
        assert app.name == "asymille" and list(app.argument_names) == ["name", "timeout"] and list(app.result_names) == ["exit_code", "ok", "summary"]

        status, job, ebout = _submit(client, app, "two", {"two.json": json.dumps(JOB), "peaks.csv": table()})
        assert status == "COMPLETED", (job.run_desc, served["log"].read_text())
        exit_code, ok, summary = job.results
        assert (exit_code, ok) == ("0", "true") and summary.startswith("fit converged"), job.results
        with tarfile.open(fileobj=io.BytesIO(ebout.fetch()), mode="r:gz") as tar:
            names = sorted(tar.getnames())
            said = json.loads(tar.extractfile("out/result.json").read())
        assert names == ["logs/stderr.log", "logs/stdout.log", "out/curve.csv", "out/figure.json", "out/figure.pdf", "out/report.txt", "out/result.json"]
        assert said["ok"] and said["fit"]["success"] and said["figure"]["width_mm"] == 86

        # Asymille refuses the job: COMPLETED, ok=false, and its sentence
        status, job, _ = _submit(client, app, "bad", {"bad.json": json.dumps({**JOB, "fit": {"model": "p1:gausian"}}), "peaks.csv": table()})
        assert status == "COMPLETED" and job.results[1] == "false" and "gausian" in job.results[2], job.results

        # the HAPS refuses the inputs: FAILED, before anything runs, naming the file
        status, job, _ = _submit(client, app, "two", {"two.json": json.dumps(JOB), "peaks.csv": table(), "run.sh": "echo hello"})
        assert status == "FAILED" and "run.sh not accepted" in (job.run_desc or ""), job.run_desc
    finally:
        client.close()
