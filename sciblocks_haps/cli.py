"""haps — publish, serve and unpublish the HAPS applications the packs need.

    haps scan                       what the packs declare, and which service serves it
    haps pull                       fetch each needed service's image into its .images/
    haps status    --env FILE       what is published on the server, per service
    haps publish   --env FILE       publish the needed applications, and stop
    haps serve     --env FILE       run their runtimes here, until Ctrl-C
    haps unpublish --env FILE       remove them (applications, then runtimes)

The packs are read from the repositories of a GitHub organisation
(`--org`, SciBlocks-packs by default, this repository excluded) or from
directories on this machine (`--pack DIR`, repeatable). The credentials file
holds the HAPS_* variables every service's haps.toml understands; see
haps.env.example. Run before the platform: a job submitted while no runtime
serves its application waits, and its inputs expire with their buffer.

Publishing and serving are separate, so that what the platform knows of an
application — its UUID and its runtime's — stays the same from one `serve` to
the next. `publish` once; `serve` as often as needed: it reuses what is
published (and publishes what is missing), starts the runtimes, and on the way
out — Ctrl-C, a crash, a runtime that stops — stops them and leaves everything
published. `unpublish` only to retire the applications: the next publication
gets new UUIDs.
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import envfile, packs, services

REPO = Path(__file__).resolve().parents[1]
STATE_DIR = Path(os.environ.get("HAPS_STATE_DIR") or REPO / "state")


# ── Reading what is needed ───────────────────────────────────────────────


def _packs(args) -> list[packs.Pack]:
    if args.pack:
        return [packs.from_directory(Path(p)) for p in args.pack]
    return packs.from_github(args.org)


def _plan(args) -> tuple[services.Plan, dict[str, services.Service]]:
    found = {s.name: s for s in services.discover()}
    if args.only:
        unknown = set(args.only) - set(found)
        if unknown:
            raise SystemExit(f"[ERROR] no service named {', '.join(sorted(unknown))} "
                             f"(services: {', '.join(found) or 'none'})")
        found = {n: s for n, s in found.items() if n in args.only}
    return services.plan(_packs(args), list(found.values())), found


def _print_plan(plan: services.Plan) -> None:
    for pack, app, mime, served in plan.lines:
        where = served or "NO SERVICE here"
        print(f"  {pack:20s} {app:16s} {mime:34s} -> {where}")
    for line in plan.unreadable:
        print(f"  skipped: {line}")
    if not plan.lines:
        print("  no pack declares a HAPS application")


def _env(args) -> dict[str, str]:
    path = envfile.locate(args.env)
    values, warnings = envfile.read(path)
    warnings += envfile.check(values, path)
    for warning in warnings:
        print(f"[WARNING] {warning}", file=sys.stderr)
    return values


def _child_env(service: services.Service, values: dict[str, str]) -> dict[str, str]:
    env = {**os.environ, **values}
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(service.root), env.get("PYTHONPATH")) if p)
    env.pop("HAPS_CONFIG", None)          # each service reads its own haps.toml
    return env


def _publish(service: services.Service, values: dict[str, str], action: str,
             targets: list[str]) -> int:
    argv = [sys.executable, *service.publish, action, *targets]
    return subprocess.call(argv, cwd=service.root, env=_child_env(service, values))


def _has_image(service: services.Service, values: dict[str, str]) -> bool:
    if values.get("HAPS_RUNTIME_IMAGE"):
        return True
    return len(list((service.root / ".images").glob("*.sif"))) == 1


# ── Commands ─────────────────────────────────────────────────────────────


def cmd_scan(args) -> int:
    plan, found = _plan(args)
    print(f"services here: {', '.join(found) or 'none'}")
    print(f"packs ({'directories' if args.pack else 'github:' + args.org}):")
    _print_plan(plan)
    for name, targets in plan.needed.items():
        print(f"needed: {name} ({', '.join(targets)})")
    return 1 if plan.unserved else 0


def cmd_pull(args) -> int:
    plan, found = _plan(args)
    failed = 0
    for name in plan.needed:
        service = found[name]
        images = service.root / ".images"
        if list(images.glob("*.sif")):
            print(f"{name}: image already in {images}")
            continue
        if not service.image_source:
            print(f"{name}: [ERROR] no [image] source in service.toml", file=sys.stderr)
            failed += 1
            continue
        tool = shutil.which("apptainer") or shutil.which("singularity")
        if tool is None:
            print("[ERROR] apptainer is not installed", file=sys.stderr)
            return 1
        images.mkdir(parents=True, exist_ok=True)
        target = images / f"{name}.sif"
        print(f"{name}: {tool} pull {target} {service.image_source}")
        failed += subprocess.call([tool, "pull", str(target), service.image_source]) != 0
    return 1 if failed else 0


def _each(args, action: str) -> int:
    values = _env(args)
    plan, found = _plan(args)
    if not plan.needed:
        print("nothing to do: no pack needs an application served here")
        return 0
    failed = 0
    for name, targets in plan.needed.items():
        print(f"── {name}: {action} {' '.join(targets)}")
        failed += _publish(found[name], values, action, targets) != 0
    return 1 if failed else 0


def cmd_status(args) -> int:
    return _each(args, "status")


def cmd_publish(args) -> int:
    return _each(args, "publish")


def cmd_unpublish(args) -> int:
    return _each(args, "unpublish")


def cmd_serve(args) -> int:
    values = _env(args)
    plan, found = _plan(args)
    _print_plan(plan)
    if not plan.needed:
        print("nothing to serve: no pack needs an application served here")
        return 0
    missing = [n for n in plan.needed if not _has_image(found[n], values)]
    if missing:
        print(f"[ERROR] no image for {', '.join(missing)}: run `haps pull`, or put the "
              "service's .sif in its .images/ directory", file=sys.stderr)
        return 2

    logs = STATE_DIR / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    running: list[tuple[str, subprocess.Popen, Path]] = []
    stopping = {"why": ""}

    def _stop(signum, _frame):
        stopping["why"] = signal.Signals(signum).name

    def cleanup() -> None:
        signal.signal(signal.SIGINT, signal.SIG_IGN)   # a second Ctrl-C must not cut it short
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print("\n── stopping the runtimes")
        for _, proc, _ in running:
            if proc.poll() is None:
                proc.terminate()
        deadline = time.monotonic() + 30
        for label, proc, _ in running:
            try:
                proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                print(f"  {label} did not stop: killed", file=sys.stderr)
                proc.kill()
        print("── stopped. The applications stay published: jobs posted from now on wait "
              "for the next `haps serve` (`haps unpublish` retires them).")

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    code = 0
    try:
        for name, targets in plan.needed.items():
            # Reuses what is already published, identical: same UUIDs as before.
            print(f"── {name}: checking {' '.join(targets)} is published on "
                  f"{values['HAPS_SERVERS_EBSERVICE_URL']}")
            if _publish(found[name], values, "publish", targets) != 0:
                print(f"[ERROR] {name}: publishing failed", file=sys.stderr)
                return 1
        for name, targets in plan.needed.items():
            service = found[name]
            for served in service.applications:
                if served.target not in targets:
                    continue
                label = f"{name}-{served.target}"
                log = logs / f"{label}.log"
                with log.open("ab") as out:
                    proc = subprocess.Popen([sys.executable, *served.serve], cwd=service.root,
                                            env=_child_env(service, values),
                                            stdout=out, stderr=subprocess.STDOUT,
                                            start_new_session=True)  # Ctrl-C is ours to relay
                running.append((label, proc, log))
                print(f"── {label}: runtime started (log {log})")
        print("── serving. Ctrl-C stops the runtimes; the applications stay published.")
        while not stopping["why"]:
            for label, proc, log in running:
                if proc.poll() is not None:
                    print(f"[WARNING] {label} stopped (exit {proc.returncode}): see {log}",
                          file=sys.stderr)
                    stopping["why"] = label
                    code = 1
                    break
            time.sleep(1)
    finally:
        cleanup()
    return code


# ── Entry point ──────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="haps", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    commands = {"scan": cmd_scan, "pull": cmd_pull, "status": cmd_status,
                "publish": cmd_publish, "unpublish": cmd_unpublish, "serve": cmd_serve}
    for name, func in commands.items():
        p = sub.add_parser(name, help=func.__doc__)
        p.set_defaults(func=func)
        p.add_argument("--org", default="SciBlocks-packs",
                       help="GitHub organisation whose repositories are the packs")
        p.add_argument("--pack", action="append", metavar="DIR",
                       help="a pack directory on this machine, instead of GitHub (repeatable)")
        p.add_argument("--only", action="append", metavar="SERVICE",
                       help="restrict to this service of services/ (repeatable)")
        if name not in ("scan", "pull"):
            p.add_argument("--env", metavar="FILE",
                           help=f"credentials file (default: ${envfile.ENV_VAR})")
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (envfile.EnvFileError, packs.ScanError, services.ServiceError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
