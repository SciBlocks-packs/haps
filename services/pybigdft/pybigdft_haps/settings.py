"""The settings of the HAPS side: haps.toml, overridden by HAPS_* variables.

One file, read by the runtime daemons, publish and the local stack, so that
they agree on where the services are by construction. The agent's side (the
platform's execution target) has its own settings, on the platform. An environment
variable HAPS_<SECTION>_<KEY> overrides one value and keeps its type (the file
says `port = 8790`, the variable says "8791", the code gets 8791). HAPS_CONFIG
names another file.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import tomllib
from pathlib import Path

from . import xgtd

HAPS_DIR = Path(__file__).resolve().parents[1]
DEFAULT_FILE = HAPS_DIR / "haps.toml"
CONFIG_ENV = "HAPS_CONFIG"

# Values that name a path: resolved against the directory of the settings file,
# so the result does not depend on where a process was started from.
PATH_KEYS = {
    ("application", "xgtd"),
    ("application", "dryrun_xgtd"),
    ("runtime", "image"),
    ("runtime", "workdir"),
    ("dryrun", "workdir"),
    ("local", "state_dir"),
}

#: The two applications this side serves: the computation, and the dry run
#: (input check and memory estimate, on a HAPS of its own in production).
TARGETS = ("compute", "dryrun")

#: [application] instance: what makes this deployment's mime types its own.
INSTANCE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


class SettingsError(RuntimeError):
    pass


def _coerce(raw: str, like: object, name: str) -> object:
    """Give an environment string the type the file declares for that key."""
    try:
        if isinstance(like, bool):
            if raw.lower() in ("1", "true", "yes", "on"):
                return True
            if raw.lower() in ("0", "false", "no", "off"):
                return False
            raise ValueError(raw)
        if isinstance(like, int):
            return int(raw)
        if isinstance(like, float):
            return float(raw)
        if isinstance(like, list):
            value = json.loads(raw) if raw.strip().startswith("[") else \
                [part.strip() for part in raw.split(",") if part.strip()]
            return list(value)
    except ValueError as exc:
        raise SettingsError(f"{name}={raw!r}: expected a {type(like).__name__}") from exc
    return raw


class Settings:
    def __init__(self, data: dict, source: Path) -> None:
        self.data = data
        self.source = source

    def __getitem__(self, section: str) -> dict:
        try:
            return self.data[section]
        except KeyError as exc:
            raise SettingsError(f"no [{section}] section in {self.source}") from exc

    def path(self, section: str, key: str) -> Path | None:
        """A path value, resolved; None when it is empty."""
        value = self[section].get(key) or ""
        return Path(value) if value else None


def load(path: str | Path | None = None, environ: dict[str, str] | None = None) -> Settings:
    environ = os.environ if environ is None else environ
    source = Path(path or environ.get(CONFIG_ENV) or DEFAULT_FILE).resolve()
    try:
        data = tomllib.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SettingsError(f"settings file not found: {source}") from exc

    for section, values in data.items():
        if not isinstance(values, dict):
            continue
        for key, value in values.items():
            name = f"HAPS_{section}_{key}".upper()
            if name in environ:
                values[key] = _coerce(environ[name], value, name)

    for section, key in PATH_KEYS:
        value = data.get(section, {}).get(key)
        if value:
            data[section][key] = str((source.parent / os.path.expanduser(value)).resolve())
    return Settings(data, source)


def account(settings: Settings, who: str, target: str = "compute") -> dict:
    """The account *who* ("user" or "maintainer") uses on *target*'s HAPS.

    The dry-run HAPS may have accounts of its own ([dryrun] user_username…);
    an empty value falls back to the [user] / [maintainer] one.
    """
    base = dict(settings[who])
    if target == "dryrun":
        own = settings["dryrun"]
        for key in ("username", "password", "email"):
            if own.get(f"{who}_{key}"):
                base[key] = own[f"{who}_{key}"]
    return base


def servers(settings: Settings, target: str = "compute") -> dict:
    """The service URLs of *target*: [servers], or [dryrun]'s own when it names them."""
    base = dict(settings["servers"])
    if target == "dryrun":
        own = settings["dryrun"]
        for key in ("ebservice_url", "ebuffer_url"):
            if own.get(key):
                base[key] = own[key]
    return base


def client_kwargs(settings: Settings, who: str, target: str = "compute") -> dict:
    """The keyword arguments of a haps_client / haps_runtime HapsClient."""
    if target not in TARGETS:
        raise SettingsError(f"unknown target {target!r}: one of {', '.join(TARGETS)}")
    where, acct = servers(settings, target), account(settings, who, target)
    return {
        "ebservice_url": where["ebservice_url"],
        "ebuffer_url": where["ebuffer_url"],
        "username": acct["username"],
        "password": acct["password"],
        "insecure_skip_tls_verify": bool(where.get("insecure_skip_tls_verify", False)),
    }


def application(settings: Settings, target: str = "compute") -> xgtd.Application:
    """The application *target* serves: its XGTD, with this deployment's instance.

    ebservice binds a mime type to ONE runtime for the whole server, whoever
    owns it: on a shared server, `application/x-bigdft` may already be someone
    else's. A non-empty `[application] instance` makes the mime type ours
    (`application/x-bigdft-dryrun-<instance>`) and tags the application with
    it. The runtime that publishes and publish.py that inspects both call this,
    so they cannot disagree.
    """
    if target not in TARGETS:
        raise SettingsError(f"unknown target {target!r}: one of {', '.join(TARGETS)}")
    section = settings["application"]
    key = "dryrun_xgtd" if target == "dryrun" else "xgtd"
    if not section.get(key):
        raise SettingsError(f"no [application] {key} in {settings.source}")
    app = xgtd.read(section[key])
    instance = section.get("instance") or ""
    if not instance:
        return app
    if not INSTANCE.fullmatch(instance):
        raise SettingsError(f"[application] instance={instance!r}: lower-case letters, digits "
                            "and '-', 1-32 characters, starting with a letter or a digit")
    return dataclasses.replace(app, mime_type=f"{app.mime_type}-{instance}",
                               tags=[*app.tags, f"instance::{instance}"])


def owner(settings: Settings, target: str = "compute") -> str | None:
    """Whose runtime and applications ours are: the maintainer's email, or None (anyone's).

    Searches on ebservice return every user's objects; filtered on this, the
    runtime reuses or unpublishes only its own, and a submitter told the same
    email (a platform target's `publisher`) submits only to
    an application its maintainer published.
    """
    return account(settings, "maintainer", target).get("email") or None
