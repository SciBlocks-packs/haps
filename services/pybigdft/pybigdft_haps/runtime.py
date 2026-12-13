"""The bigdft runtime: pulls the jobs posted to the application and runs them.

    python -m pybigdft_haps.runtime              # the computation: bigdft -n NAME
    python -m pybigdft_haps.runtime --dryrun     # the dry run: memguess NPROC NAME dd l

This is the MAINTAINER side of the HAPS. One process serves one application;
the dry run is the same machinery with another XGTD, another job class
(:class:`MemguessJob`) and the settings of [dryrun]. At startup it makes sure
that

  1. a runtime accepting the application's mime type is declared (reused if one
     already exists — the server binds a mime type to ONE runtime and puts a
     second one in error), and
  2. the application described by the XGTD is published, with the signature
     the XGTD declares (republished if the published one differs),

then hands the runtime to haps-runtime-executor, which polls for pending jobs
and runs each one in its own thread through :class:`BigDFTJob`.

A job runs ONE fixed command, `bigdft -n <name>`, on input data: the archive
is checked against pybigdft_haps.inputs (BigDFT's input files, flat, nothing
else), unpacked in a fresh run directory, and BigDFT runs there with
`apptainer exec --containall --cleanenv`, only that directory mounted, at its
own path. The command is an argv list — no shell ever sees what the submitter
sent. What the run created or changed travels back in the output buffer, with
the full stdout and stderr.

A run that exits non-zero is a COMPLETED job with a non-zero exit_code: the
HAPS did its work, BigDFT refused the input. FAILED is reserved for the HAPS
itself not managing to run the job — or refusing it — so the agent can tell
"fix your input" from "the service is broken".
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import signal
import subprocess
import sys
import re
import tarfile
import threading
import time
from pathlib import Path

from haps_client import HapsClient as PublisherClient
from haps_runtime import HapsClient, MessageException
from haps_runtime_executor import RuntimeJob, RuntimeJobError, RuntimeService

from . import archive, dryrun, inputs, xgtd
from .settings import HAPS_DIR, Settings, application, client_kwargs, load, owner

log = logging.getLogger("pybigdft_haps.runtime")

TAIL_CHARS = 4000


def refused_outputs(exc: MessageException) -> str:
    """What the submitter reads when the buffer service will not store outputs.

    The job's description is the only thing they ever see about a failure, so
    it carries the server's answer and what it usually means. Measured on a
    shared test server: once the account held ~1.8 GB of live buffers, every
    write was refused with HTTP 409 BackendWriteError, 11 KB included; a
    message reading only "the buffer refused the archive" gave the agent that
    submitted the jobs nothing to act on.
    """
    kind = re.search(r" - (\w+):", str(exc))
    answer = f"HTTP {exc.status_code}" + (f" {kind.group(1)}" if kind else "")
    return (f"outputs refused by the buffer service ({answer}), not a verdict on the inputs. "
            "If every job fails so, the account's buffer space is likely full until "
            "older buffers are freed.")


# ── The image ───────────────────────────────────────────────────────────────

def resolve_image(settings: Settings) -> Path:
    """The configured image, or the single .sif of the HAPS's own .images/."""
    image = settings.path("runtime", "image")
    if image is None:
        found = sorted((HAPS_DIR / ".images").glob("*.sif"))
        if len(found) != 1:
            raise SystemExit(f"[runtime] image: expected one .sif in {HAPS_DIR / '.images'}, "
                             f"found {len(found)}; set [runtime] image in {settings.source}")
        image = found[0]
    if not image.exists():
        raise SystemExit(f"[runtime] image {image} does not exist")
    return image


def container_argv(image: Path, rundir: Path, command: list[str], binds: list[str],
                   omp_threads: int = 0) -> list[str]:
    """The line that runs *command* (an argv, no shell) in the image, *rundir* alone mounted."""
    runtime = shutil.which("apptainer") or shutil.which("singularity")
    if runtime is None:
        raise RuntimeJobError("neither apptainer nor singularity is installed on the runtime host")
    argv = [runtime, "exec", "--containall", "--cleanenv",
            "--bind", f"{rundir}:{rundir}", "--pwd", str(rundir)]
    if omp_threads > 0:
        argv += ["--env", f"OMP_NUM_THREADS={omp_threads}"]
    for bind in binds:
        argv += ["--bind", bind]
    return argv + [str(image), *command]


# ── One job ─────────────────────────────────────────────────────────────────

class BigDFTJob(RuntimeJob):
    """inputs.tar.gz + run name → `bigdft -n name` → exit code, log tails, outputs.tar.gz."""

    dry_run_supported = True
    #: At most `max_parallel` runs compute at once: the executor gives every
    #: pending job a thread, and BigDFT's OpenMP threads do not share. Two runs
    #: of 32 threads each on 32 cores were measured 30x slower than one.
    slots: threading.BoundedSemaphore = threading.BoundedSemaphore(1)

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.args: dict[str, str] = {}
        self.rundir = Path(self.config["workdir"]) / self.job_uuid
        self.work = self.rundir / "work"
        self.before: dict[str, str] = {}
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
            archive.unpack(data, self.work)
        except (archive.ArchiveError, OSError, EOFError) as exc:
            raise RuntimeJobError(f"input {name}: not a usable tar.gz", detail=str(exc)) from exc
        self.before = archive.snapshot(self.work)
        log.info("%s | %d input file(s) in %s", self.log_head, len(self.before), self.work)

    # work
    def _timeout(self) -> int:
        try:
            asked = int(self.args.get("timeout") or 300)
        except ValueError as exc:
            raise RuntimeJobError(f"timeout {self.args.get('timeout')!r} is not an integer") from exc
        return max(1, min(asked, int(self.config["max_timeout_s"])))

    def command(self) -> list[str]:
        """The argv of this job, from its checked arguments."""
        return ["bigdft", "-n", inputs.check_name(self.args.get("name", ""))]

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
                                  self.config["binds"], self.config["omp_threads"])
            log.info("%s | $ %s", self.log_head, shown)
            with stdout.open("wb") as out, stderr.open("wb") as err:
                self.proc = subprocess.Popen(argv, cwd=self.work, stdout=out, stderr=err)
                while self.proc.poll() is None:
                    if self.wait(0.5):              # stop or cancellation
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
            "omp_threads": self.config["omp_threads"],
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
    def _tail(self, name: str, limit: int) -> str:
        path = self.rundir / name
        text = path.read_text(errors="replace") if path.exists() else ""
        return text[-limit:]

    def voutput(self, index: int, name: str) -> str:
        if name == "exit_code":
            return "timeout" if self.timed_out else str(self.exit_code)
        if name == "stdout_tail":
            return self._tail("stdout.log", TAIL_CHARS)
        if name == "stderr_tail":
            return self._tail("stderr.log", 1500)
        return ""

    def eboutput(self, index: int, name: str, buffer_uuid: str) -> None:
        after = archive.snapshot(self.work)
        changed = {rel for rel, digest in after.items() if self.before.get(rel) != digest}
        entries = {f"files/{rel}": self.work / rel for rel in sorted(changed)}
        for log_name in ("stdout.log", "stderr.log"):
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
        log.info("%s | %d file(s) created or changed, %d bytes sent",
                 self.log_head, len(changed), len(data))

    def on_stop(self) -> None:
        self._kill()

    def cleanup(self) -> None:
        if not self.config["keep_runs"]:
            shutil.rmtree(self.rundir, ignore_errors=True)


class MemguessJob(BigDFTJob):
    """inputs.tar.gz + run name → `memguess NPROC name dd l` → valid, memory peak, error.

    The dry run of the agent's inputs: BigDFT's input parser and memory
    estimate, no SCF. Its own slots, so that dry runs never wait behind
    computations (in production they are not even on the same machine).
    """

    slots: threading.BoundedSemaphore = threading.BoundedSemaphore(1)

    def execute(self) -> None:
        # memguess reads some names (`o`, `y`, `dos`…) as its own options: such a
        # run is dry-run under an alias, its outputs renamed back (dryrun.stage).
        name = self.args.get("name", "")
        try:
            self.alias = dryrun.stage(self.work, name)
        except (inputs.InputError, OSError) as exc:
            raise RuntimeJobError(f"refused: {exc}") from exc
        try:
            super().execute()
        finally:
            dryrun.unstage(self.work, name, self.alias)

    def command(self) -> list[str]:
        return dryrun.command(getattr(self, "alias", self.args.get("name", "")),
                              self.args.get("nproc"))

    def voutput(self, index: int, name: str) -> str:
        if name in ("valid", "memory_peak_mb", "error"):
            if self.exit_code is None and not self.timed_out:
                outcome = dryrun.Outcome(False, None, "the dry run did not run")
            elif self.timed_out:
                outcome = dryrun.Outcome(False, None, "the dry run timed out")
            else:
                outcome = dryrun.assess(self.work, self.args.get("name", ""))
            if name == "valid":
                return "true" if outcome.valid else "false"
            if name == "memory_peak_mb":
                return "" if outcome.memory_peak_mb is None else str(outcome.memory_peak_mb)
            return outcome.error
        return super().voutput(index, name)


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
         "tags": ["pack::pybigdft", "executor::apptainer", *instance]},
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
    through BigDFTJob — an older signature taking a shell command among them.
    *owner* (an email) limits both the reuse and the unpublishing to that
    account's applications.
    """
    wanted = app.request()
    signature = ("argument_names", "result_names", "ebin_names", "ebout_names")
    kept = None
    for published in publisher.mservices.find(mime_type=app.mime_type, owner=owner):
        if published.state is None or published.state < 0:
            continue
        current = published.to_dict()
        if kept is None and published.name == app.name \
                and all(list(current.get(k) or []) == wanted[k] for k in signature):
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


def job_config(settings: Settings, target: str) -> dict:
    """What a job of *target* needs: [runtime], with [dryrun]'s own values for a dry run."""
    rt = settings["runtime"]
    config = {
        "image": str(resolve_image(settings)),
        "workdir": rt["workdir"],
        "keep_runs": bool(rt.get("keep_runs", False)),
        "binds": list(rt.get("binds", [])),
        "max_timeout_s": int(rt.get("max_timeout_s", 3600)),
        "max_parallel": max(1, int(rt.get("max_parallel", 2))),
        "omp_threads": int(rt.get("omp_threads", 0)),
    }
    if target == "dryrun":
        dry = settings["dryrun"]
        config.update({
            "workdir": dry["workdir"],
            "max_timeout_s": int(dry.get("max_timeout_s", 120)),
            "max_parallel": max(1, int(dry.get("max_parallel", 4))),
            "omp_threads": 1,                  # memguess has nothing to parallelise
        })
    elif config["omp_threads"] <= 0:          # share the cores between the parallel runs
        config["omp_threads"] = max(1, (os.cpu_count() or 1) // config["max_parallel"])
    return config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dryrun", action="store_true",
                        help="serve the dry-run application ([application] dryrun_xgtd)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = load()
    rt = settings["runtime"]
    target = "dryrun" if args.dryrun else "compute"
    app = application(settings, target)
    job_class = MemguessJob if args.dryrun else BigDFTJob
    config = job_config(settings, target)
    job_class.slots = threading.BoundedSemaphore(config["max_parallel"])
    Path(config["workdir"]).mkdir(parents=True, exist_ok=True)
    log.info("%s: image %s; %d run(s) at once, %d OpenMP thread(s) each", app.name,
             config["image"], config["max_parallel"], config["omp_threads"])

    kwargs = client_kwargs(settings, "maintainer", target)
    client = HapsClient(**kwargs)
    publisher = PublisherClient(**kwargs)
    try:
        runtime = ensure_runtime(client, app, owner(settings, target))
        ensure_application(publisher, app, owner(settings, target))
    except (MessageException, PublishError) as exc:
        log.error("cannot publish on %s: %s", kwargs["ebservice_url"], exc)
        return 1
    finally:
        publisher.close()

    service = RuntimeService(runtime, job_class, config, polltime=float(rt.get("polltime", 2.0)))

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
