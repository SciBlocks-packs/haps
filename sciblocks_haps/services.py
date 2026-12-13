"""The services of this repository, and which of them the packs need.

A service is a directory of `services/` holding a `service.toml`: how to
publish its applications and how to serve each one. Its applications are read
from its own XGTDs — their names and MIME types live there and nowhere else —
and matched to what the packs declare by MIME type, before any instance
suffix: the suffix is the deployment's, not the pack's.
"""

from __future__ import annotations

import tomllib
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .packs import Pack

SERVICES_DIR = Path(__file__).resolve().parents[1] / "services"


@dataclass(frozen=True)
class Served:
    """One application a service publishes and serves."""

    target: str
    name: str
    mime_type: str
    serve: tuple[str, ...]


@dataclass(frozen=True)
class Service:
    name: str
    root: Path
    description: str
    publish: tuple[str, ...]
    image_source: str
    applications: tuple[Served, ...]
    #: The variable of the credentials file that names this service's image when
    #: it is not in its .images/. Each service has its own section for what is
    #: its own, since every service is handed the same file: an image named for
    #: one must not count as another's ([image] variable in service.toml).
    image_variable: str = "HAPS_RUNTIME_IMAGE"

    def by_mime(self) -> dict[str, Served]:
        return {app.mime_type: app for app in self.applications}


class ServiceError(RuntimeError):
    pass


def _xgtd_identity(path: Path) -> tuple[str, str]:
    root = ET.parse(path).getroot()
    app = root.find("application")
    if root.tag != "tool" or app is None:
        raise ServiceError(f"{path}: not an XGTD with an <application> block")
    name, mime = app.get("name") or root.get("id"), app.get("mime_type")
    if not name or not mime:
        raise ServiceError(f"{path}: <application> needs a name and a mime_type")
    return name, mime


def load(root: Path) -> Service:
    manifest = root / "service.toml"
    try:
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ServiceError(f"{manifest}: {exc}") from exc
    head = data.get("service") or {}
    if not head.get("publish"):
        raise ServiceError(f"{manifest}: [service] publish is required")
    served = []
    for entry in data.get("applications") or []:
        try:
            target, xgtd, serve = entry["target"], entry["xgtd"], entry["serve"]
        except KeyError as exc:
            raise ServiceError(f"{manifest}: an [[applications]] entry lacks {exc}") from exc
        name, mime = _xgtd_identity(root / xgtd)
        served.append(Served(target, name, mime, tuple(serve)))
    if not served:
        raise ServiceError(f"{manifest}: no [[applications]]")
    image = data.get("image") or {}
    return Service(root.name, root, str(head.get("description") or ""),
                   tuple(head["publish"]), str(image.get("source") or ""), tuple(served),
                   str(image.get("variable") or "HAPS_RUNTIME_IMAGE"))


def discover(directory: Path = SERVICES_DIR) -> list[Service]:
    return [load(d) for d in sorted(directory.iterdir())
            if d.is_dir() and (d / "service.toml").is_file()]


# ── What the packs need ──────────────────────────────────────────────────


@dataclass
class Plan:
    """Which applications to publish and serve, and what nothing here can serve."""

    #: service name -> the targets of it some pack needs, in the service's order
    needed: dict[str, list[str]] = field(default_factory=dict)
    #: (pack, application name, mime type, service.target or None)
    lines: list[tuple[str, str, str, str | None]] = field(default_factory=list)
    unserved: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)


def plan(packs: list[Pack], services: list[Service]) -> Plan:
    result = Plan()
    index = {mime: (service, served)
             for service in services for mime, served in service.by_mime().items()}
    wanted: dict[str, set[str]] = {}
    for pack in packs:
        if pack.problem:
            result.unreadable.append(f"{pack.name} ({pack.source}): {pack.problem}")
            continue
        for app in pack.applications:
            hit = index.get(app.mime_type)
            if hit is None:
                result.lines.append((pack.name, app.name, app.mime_type, None))
                result.unserved.append(f"{pack.name}: {app.name} ({app.mime_type})")
                continue
            service, served = hit
            wanted.setdefault(service.name, set()).add(served.target)
            result.lines.append((pack.name, app.name, app.mime_type,
                                 f"{service.name}.{served.target}"))
    for service in services:
        if service.name in wanted:
            result.needed[service.name] = [a.target for a in service.applications
                                           if a.target in wanted[service.name]]
    return result
