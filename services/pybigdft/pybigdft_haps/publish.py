"""Publish, inspect and unpublish this deployment's HAPS on an ebservice.

    python -m pybigdft_haps.publish status    [dryrun|compute ...]
    python -m pybigdft_haps.publish publish   [dryrun|compute ...]
    python -m pybigdft_haps.publish unpublish [dryrun|compute ...]

No target: both. The MAINTAINER account of haps.toml (or HAPS_* variables)
does all three, and touches only what it owns ([maintainer] email) on this
deployment's mime types ([application] instance) — never someone else's
objects on a shared server.

`publish` declares the runtime and publishes the application, then stops:
jobs posted from then on wait (PENDING) until a runtime process serves them,
`python -m pybigdft_haps.runtime [--dryrun]`, which reuses both. `unpublish`
deletes the application, then the runtime: jobs can no longer be posted.
"""

from __future__ import annotations

import argparse
import logging
import sys

from haps_client import HapsClient as PublisherClient
from haps_runtime import HapsClient, MessageException

from .runtime import PublishError, ensure_application, ensure_runtime
from .settings import TARGETS, Settings, SettingsError, application, client_kwargs, load, owner

ACTIONS = ("status", "publish", "unpublish")


def _state(obj) -> str:
    state = getattr(obj, "state", None)
    return getattr(state, "name", None) or str(state)


def _alive(obj) -> bool:
    return obj.state is not None and obj.state >= 0


class Target:
    """One application of this deployment, and the maintainer's clients for it."""

    def __init__(self, settings: Settings, target: str) -> None:
        self.target = target
        self.app = application(settings, target)
        self.owner = owner(settings, target)
        kwargs = client_kwargs(settings, "maintainer", target)
        self.url = kwargs["ebservice_url"]
        self.client = HapsClient(**kwargs)
        self.publisher = PublisherClient(**kwargs)

    def close(self) -> None:
        self.publisher.close()
        self.client.close()

    def runtimes(self, mine: bool = True) -> list:
        return [r for r in self.client.runtimes.find(accepted_mime_type=self.app.mime_type,
                                                     owner=self.owner if mine else None)
                if _alive(r)]

    def applications(self, mine: bool = True) -> list:
        return [a for a in self.publisher.mservices.find(mime_type=self.app.mime_type,
                                                         owner=self.owner if mine else None)
                if _alive(a)]

    # ── actions ─────────────────────────────────────────────────────────────
    def status(self) -> list[str]:
        runtimes, apps = self.runtimes(), self.applications()
        lines = [f"{self.target}: {self.app.name}, type {self.app.mime_type}, on {self.url}",
                 f"  owner filter: {self.owner or '(none: every account)'}"]
        for r in runtimes:
            lines.append(f"  runtime      {r.name} ({r.uuid}), state {_state(r)}, "
                         f"{len(r.jobs_uuid or [])} job(s)")
        for a in apps:
            lines.append(f"  application  {a.name} ({a.uuid}), state {_state(a)}, "
                         f"runtime {a.runtime_uuid or '-'}")
        if not runtimes and not apps:
            lines.append("  not published")
        if self.owner:
            foreign = {r.uuid for r in self.runtimes(mine=False)} - {r.uuid for r in runtimes}
            if foreign:
                lines.append(f"  WARNING: {len(foreign)} runtime(s) of another account accept "
                             f"{self.app.mime_type}: publishing will fail — set "
                             "[application] instance")
        return lines

    def publish(self) -> list[str]:
        runtime = ensure_runtime(self.client, self.app, self.owner)
        app = ensure_application(self.publisher, self.app, self.owner)
        serve = "runtime --dryrun" if self.target == "dryrun" else "runtime"
        return [f"{self.target}: published {app.name} ({app.uuid}), type {app.mime_type}",
                f"  runtime {runtime.name} ({runtime.uuid}), state {_state(runtime)}",
                f"  jobs wait until `python -m pybigdft_haps.{serve}` serves them"]

    def unpublish(self) -> list[str]:
        if not self.owner:
            raise PublishError("no [maintainer] email: unpublishing would touch every "
                               "account's objects on this mime type — refused")
        lines = [f"{self.target}: {self.app.mime_type}"]
        for a in self.applications():
            a.delete()
            lines.append(f"  unpublished application {a.name} ({a.uuid})")
        for r in self.runtimes():
            r.delete()
            lines.append(f"  deleted runtime {r.name} ({r.uuid})")
        if len(lines) == 1:
            lines.append("  nothing of yours was published")
        return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("targets", nargs="*", metavar="target",
                        help=f"{', '.join(TARGETS)} (default: both)")
    args = parser.parse_args(argv)
    if unknown := set(args.targets) - set(TARGETS):
        parser.error(f"unknown target(s) {', '.join(sorted(unknown))}: {', '.join(TARGETS)}")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    try:
        settings = load()
        targets = args.targets or [t for t in TARGETS
                                   if t == "compute" or settings["application"].get("dryrun_xgtd")]
        failed = False
        for name in targets:
            target = Target(settings, name)
            try:
                print("\n".join(getattr(target, args.action)()))
            except (MessageException, PublishError) as exc:
                print(f"{name}: [ERROR] {exc}", file=sys.stderr)
                failed = True
            finally:
                target.close()
    except SettingsError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
