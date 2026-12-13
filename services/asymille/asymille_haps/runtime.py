"""The asymille runtime: pulls the jobs posted to the application and runs them.

    python -m asymille_haps.runtime

This is the MAINTAINER side of the HAPS. At startup it makes sure that

  1. a runtime accepting the application's mime type is declared (reused if one
     already exists — the server binds a mime type to ONE runtime and puts a
     second one in error), and
  2. the application described by the XGTD is published, with the signature
     the XGTD declares (republished if the published one differs),

then hands the runtime to haps-runtime-executor, which polls for pending jobs
and runs each one in its own thread through :class:`AsymilleJob`.

A job runs ONE fixed command, `asymille-job . <name>`, on input data: the
archive is checked against asymille_haps.inputs (`<name>.json` and files of
numbers, flat, nothing else), unpacked in a fresh run directory, and Asymille
runs there with `apptainer exec --containall --cleanenv`, only that directory
mounted, at its own path. The command is an argv list — no shell ever sees
what the submitter sent. What Asymille wrote (`out/`) travels back in the
output buffer, with the full stdout and stderr.

Three outcomes, and the submitter is told which, because the fix differs:

  - COMPLETED, `ok=true`: Asymille did what was asked. How well a fit went is
    in `out/result.json`: its warnings, its statistics.
  - COMPLETED, `ok=false`: Asymille REFUSED the job — an unknown column, a
    model it cannot read, a preset that does not exist — and `summary` is its
    sentence, which names what to change. Not a failure of anything.
  - FAILED: the HAPS itself did not run the job, or refused its inputs.

The same shape as services/pybigdft/pybigdft_haps/runtime.py, from which
`ensure_runtime`, `ensure_application` and `refused_outputs` are taken.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

from haps_client import HapsClient as PublisherClient
from haps_runtime import HapsClient, MessageException
from haps_runtime_executor import RuntimeJob, RuntimeJobError, RuntimeService

from . import archive, inputs, xgtd
from .settings import HAPS_DIR, Settings, application, client_kwargs, load, owner

log = logging.getLogger("asymille_haps.runtime")

SUMMARY_CHARS = 400
#: What the job program is called in the image (image/Dockerfile).
PROGRAM = "asymille-job"


def refused_outputs(exc: MessageException) -> str:
    """What the submitter reads when the buffer service will not store outputs.

    The job's description is the only thing they ever see about a failure, so
    it carries the server's answer and what it usually means (see the same
    function of the pybigdft service, where it was measured).
    """
    kind = re.search(r" - (\w+):", str(exc))
    answer = f"HTTP {exc.status_code}" + (f" {kind.group(1)}" if kind else "")
    return (f"outputs refused by the buffer service ({answer}), not a verdict on the inputs. "
            "If every job fails so, the account's buffer space is likely full until "
            "older buffers are freed.")


# ── The image ───────────────────────────────────────────────────────────────

def resolve_image(settings: Settings) -> Path:
    """The configured image, or the single .sif of the service's own .images/."""
    image = settings.path("asymille", "image")
    if image is None:
        found = sorted((HAPS_DIR / ".images").glob("*.sif"))
        if len(found) != 1:
            raise SystemExit(f"[asymille] image: expected one .sif in {HAPS_DIR / '.images'}, "
                             f"found {len(found)}; run `haps pull`, or set [asymille] image "
                             f"(HAPS_ASYMILLE_IMAGE) in {settings.source}")
        image = found[0]
    if not image.exists():
        raise SystemExit(f"[asymille] image {image} does not exist")
    return image


def container_argv(image: Path, rundir: Path, command: list[str], binds: list[str],
                   threads: int = 1) -> list[str]:
    """The line that runs *command* (an argv, no shell) in the image, *rundir* alone mounted."""
    runtime = shutil.which("apptainer") or shutil.which("singularity")
    if runtime is None:
        raise RuntimeJobError("neither apptainer nor singularity is installed on the runtime host")
    argv = [runtime, "exec", "--containall", "--cleanenv",
            "--bind", f"{rundir}:{rundir}", "--pwd", str(rundir)]
    if threads > 0:
        # numpy's linear algebra would otherwise take every core, in every job at once
        argv += ["--env", f"OMP_NUM_THREADS={threads}", "--env", f"OPENBLAS_NUM_THREADS={threads}"]
    for bind in binds:
        argv += ["--bind", bind]
    return argv + [str(image), *command]


# ── One job ─────────────────────────────────────────────────────────────────

class AsymilleJob(RuntimeJob):
    """inputs.tar.gz + job name → `asymille-job . name` → exit code, ok, summary, outputs.tar.gz."""

    dry_run_supported = True
    #: At most `max_parallel` jobs compute at once: the executor gives every
    #: pending job a thread. A fit is short; this bounds a burst, not a queue.
    slots: threading.BoundedSemaphore = threading.BoundedSemaphore(1)

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.args: dict[str, str] = {}
        self.rundir = Path(self.config["workdir"]) / self.job_uuid
        self.work = self.rundir / "work"
        self.proc: subprocess.Popen | None = None
        self.exit_code: int | None = None
        self.elapsed = 0.0
        self.timed_out = False

    # inputs
    def vinput(self, index: int, name: str, value: str) -> None:
        self.args[name] = value

    def ebinput(self, index: int, name: str, buffer_uuid: str) -> None:
        self.work.mkdir(parents=True, exist_ok=True)
        data = self.client.buffers.get(buffer_uuid).fetch()
        try:
            inputs.check(archive.members(data), self.args.get("name", ""))
        except inputs.InputError as exc:
            raise RuntimeJobError(f"refused: {exc}") from exc
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise RuntimeJobError(f"input {name}: not a usable tar.gz", detail=str(exc)) from exc
        try:
            written = archive.unpack(data, self.work)
        except (archive.ArchiveError, OSError, EOFError) as exc:
            raise RuntimeJobError(f"input {name}: not a usable tar.gz", detail=str(exc)) from exc
        log.info("%s | %d input file(s) in %s", self.log_head, len(written), self.work)

    # work
    def _timeout(self) -> int:
        try:
            asked = int(self.args.get("timeout") or 120)
        except ValueError as exc:
            raise RuntimeJobError(f"timeout {self.args.get('timeout')!r} is not an integer") from exc
        return max(1, min(asked, int(self.config["max_timeout_s"])))

    def command(self) -> list[str]:
        """The argv of this job, from its checked argument. The run directory is where it runs."""
        return [PROGRAM, ".", inputs.check_name(self.args.get("name", ""))]

    def execute(self) -> None:
        try:
            command = self.command()
        except inputs.InputError as exc:
            raise RuntimeJobError(f"refused: {exc}") from exc
        shown = " ".join(command)
        timeout = self._timeout()
        self.work.mkdir(parents=True, exist_ok=True)
        queued = time.monotonic()
        slots = type(self).slots
        while not slots.acquire(timeout=0.5):                    # wait for a free slot
            if self.is_stopping:
                return
        try:
            self._compute(command, shown, timeout, time.monotonic() - queued)
        finally:
            slots.release()

    def _compute(self, command: list[str], shown: str, timeout: int, queued_s: float) -> None:
        stdout, stderr = self.rundir / "stdout.log", self.rundir / "stderr.log"
        started = time.monotonic()
        if self.dry_run:
            stdout.write_text(f"[dry-run] would run: {shown}\n")
            stderr.write_text("")
            self.exit_code = 0
        else:
            argv = container_argv(Path(self.config["image"]), self.work, command,
                                  self.config["binds"], self.config["threads"])
            log.info("%s | $ %s", self.log_head, shown)
            with stdout.open("wb") as out, stderr.open("wb") as err:
                self.proc = subprocess.Popen(argv, cwd=self.work, stdout=out, stderr=err)
                while self.proc.poll() is None:
                    if self.wait(0.2):              # stop or cancellation
                        self._kill()
                        return
                    if time.monotonic() - started > timeout:
                        self.timed_out = True
                        self._kill()
                        break
            self.exit_code = self.proc.returncode
        self.elapsed = time.monotonic() - started
        self.set_runtime_metadata({
            "command": shown,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "elapsed_s": round(self.elapsed, 2),
            "queued_s": round(queued_s, 2),
            "image": Path(self.config["image"]).name,
            "host_rundir": str(self.rundir),
        })

    def _kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()

    # outputs
    def verdict(self) -> tuple[bool, str]:
        """(ok, summary): what Asymille said of the job, read from what it wrote."""
        if self.dry_run:
            return True, "dry run: nothing was computed"
        if self.timed_out:
            return False, "the job was stopped: it ran longer than its timeout"
        if self.exit_code is None:
            return False, "the job did not run"
        return outcome(self.work, self.exit_code, _read(self.rundir / "stdout.log"),
                       _read(self.rundir / "stderr.log"))

    def voutput(self, index: int, name: str) -> str:
        if name == "exit_code":
            return "timeout" if self.timed_out else str(self.exit_code)
        if name == "ok":
            return "true" if self.verdict()[0] else "false"
        if name == "summary":
            return self.verdict()[1]
        return ""

    def eboutput(self, index: int, name: str, buffer_uuid: str) -> None:
        entries = made(self.work)
        for log_name in ("stdout.log", "stderr.log"):
            if (self.rundir / log_name).is_file():
                entries[f"logs/{log_name}"] = self.rundir / log_name
        data = archive.pack(entries)
        buffer = self.client.buffers.get(buffer_uuid)
        if buffer.free < len(data):
            raise RuntimeJobError(
                f"outputs: {len(data)} bytes do not fit in the {buffer.free} bytes left in the "
                "output buffer; reserve a larger one")
        try:
            buffer.fill(data)
        except MessageException as exc:
            raise RuntimeJobError(refused_outputs(exc), detail=str(exc)) from exc
        log.info("%s | %d file(s), %d bytes sent", self.log_head, len(entries), len(data))

    def on_stop(self) -> None:
        self._kill()

    def cleanup(self) -> None:
        if not self.config["keep_runs"]:
            shutil.rmtree(self.rundir, ignore_errors=True)


def _read(path: Path) -> str:
    return path.read_text(errors="replace") if path.is_file() else ""


def outcome(work: Path, exit_code: int, stdout: str, stderr: str) -> tuple[bool, str]:
    """(ok, summary) of a job that ran, from `out/result.json` — never from the exit code alone.

    The job program exits 0 whether Asymille did the job or refused it: its
    verdict is `ok` in the file it wrote. A non-zero exit, or no file, is the
    program itself failing, and is said as that.
    """
    result = work / "out" / "result.json"
    if exit_code != 0 or not result.is_file():
        tail = " ".join(stderr.split())[-300:]
        return False, (f"the job program failed (exit code {exit_code})" + (f": {tail}" if tail else ""))[:SUMMARY_CHARS]
    try:
        ok = json.loads(result.read_text(encoding="utf-8")).get("ok") is True
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False, "the job program wrote a result that cannot be read"
    line = (stdout.strip().splitlines() or [""])[-1].strip()
    return ok, (line or ("done" if ok else "refused, without a reason"))[:SUMMARY_CHARS]


def made(work: Path) -> dict[str, Path]:
    """What travels back: the files Asymille wrote under out/, as `out/…`. Never an input, never a link."""
    out = work / "out"
    if not out.is_dir() or out.is_symlink():
        return {}
    return {f"out/{p.relative_to(out).as_posix()}": p
            for p in sorted(out.rglob("*")) if p.is_file() and not p.is_symlink()}


# ── Startup: declare the runtime, publish the application ───────────────────

class PublishError(RuntimeError):
    pass


def ensure_runtime(client: HapsClient, app: xgtd.Application, owner: str | None = None):
    """The runtime accepting the application's mime type: reused, or declared.

    *owner* (an email) limits the reuse to that account's runtimes: on a shared
    server, never adopt — or delete — someone else's.
    """
    for runtime in client.runtimes.find(accepted_mime_type=app.mime_type, owner=owner):
        if runtime.state is not None and runtime.state >= 0:
            log.info("reusing runtime %s (%s)", runtime.name, runtime.uuid)
            return runtime
        log.warning("runtime %s is in state %s (%s): deleting it",
                    runtime.uuid, runtime.state, runtime.state_desc)
        runtime.delete()
    instance = [t for t in app.tags if t.startswith("instance::")]
    runtime = client.runtimes.create(
        {"name": f"{app.name}-runtime", "accepted_mime_type": app.mime_type,
         "tags": ["pack::asymille", "executor::apptainer", *instance]},
        blocking=True)
    if runtime.state is None or runtime.state < 0:
        desc = runtime.state_desc
        runtime.delete()                       # ours, and useless: do not leave it behind
        hint = ""
        if "MimeTypeAlreadyBinded" in str(desc) or "already binded" in str(desc).lower():
            hint = (f" — {app.mime_type} is bound to a runtime that is not yours: set "
                    "[application] instance (HAPS_APPLICATION_INSTANCE) to make the type yours")
        raise PublishError(f"the server put the new runtime in error: {desc}{hint}")
    log.info("declared runtime %s (%s)", runtime.name, runtime.uuid)
    return runtime


def ensure_application(publisher: PublisherClient, app: xgtd.Application,
                       owner: str | None = None):
    """The application as the XGTD describes it: reused if identical, else (re)published.

    Every OTHER application published on the same mime type is unpublished:
    the server binds them all to this runtime, which would then run their jobs
    through AsymilleJob. *owner* (an email) limits both the reuse and the
    unpublishing to that account's applications.
    """
    wanted = app.request()
    signature = ("argument_names", "result_names", "ebin_names", "ebout_names")
    kept = None
    for published in publisher.mservices.find(mime_type=app.mime_type, owner=owner):
        if published.state is None or published.state < 0:
            continue
        current = published.to_dict()
        if kept is None and published.name == app.name \
                and all(list(current.get(k) or []) == wanted[k] for k in signature) \
                and " ".join(str(current.get("code") or "").split()) == wanted["code"]:
            kept = published
            continue
        log.warning("unpublishing application %s (%s): not the one %s describes",
                    published.name, published.uuid, app.name)
        published.delete()
    if kept is not None:
        log.info("reusing application %s (%s)", kept.name, kept.uuid)
        return kept
    published = publisher.mservices.create(wanted, blocking=True)
    log.info("published application %s (%s), mime type %s",
             published.name, published.uuid, published.mime_type)
    return published


def job_config(settings: Settings) -> dict:
    """What a job needs: [asymille]."""
    own = settings["asymille"]
    return {
        "image": str(resolve_image(settings)),
        "workdir": own["workdir"],
        "keep_runs": bool(own.get("keep_runs", False)),
        "binds": list(own.get("binds", [])),
        "max_timeout_s": int(own.get("max_timeout_s", 300)),
        "max_parallel": max(1, int(own.get("max_parallel", 4))),
        "threads": max(1, int(own.get("threads", 1))),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = load()
    app = application(settings)
    config = job_config(settings)
    AsymilleJob.slots = threading.BoundedSemaphore(config["max_parallel"])
    Path(config["workdir"]).mkdir(parents=True, exist_ok=True)
    log.info("%s: image %s; %d job(s) at once, %d thread(s) each", app.name,
             config["image"], config["max_parallel"], config["threads"])

    kwargs = client_kwargs(settings, "maintainer")
    client = HapsClient(**kwargs)
    publisher = PublisherClient(**kwargs)
    try:
        runtime = ensure_runtime(client, app, owner(settings))
        ensure_application(publisher, app, owner(settings))
    except (MessageException, PublishError) as exc:
        log.error("cannot publish on %s: %s", kwargs["ebservice_url"], exc)
        return 1
    finally:
        publisher.close()

    service = RuntimeService(runtime, AsymilleJob, config,
                             polltime=float(settings["asymille"].get("polltime", 1.0)))

    def _stop(*_):
        log.info("stopping")
        service.stop()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    service.start()
    while service.is_alive():
        service.join(timeout=1)
    client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
