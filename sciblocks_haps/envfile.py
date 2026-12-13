"""The credentials file: HAPS_* variables, read without a shell, never printed.

The file is the one `services/*/haps.toml` already understands through its
`HAPS_<SECTION>_<KEY>` overrides — the orchestrator only reads it and hands
the variables to the processes it starts. It never echoes a value: messages
name variables, not what they hold.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

#: Needed by every command that talks to a server.
REQUIRED = ("HAPS_SERVERS_EBSERVICE_URL", "HAPS_SERVERS_EBUFFER_URL",
            "HAPS_MAINTAINER_USERNAME", "HAPS_MAINTAINER_PASSWORD", "HAPS_MAINTAINER_EMAIL")

#: Where the file is looked for when --env is not given.
ENV_VAR = "HAPS_ENV_FILE"

_LINE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


class EnvFileError(RuntimeError):
    pass


def locate(given: str | None) -> Path:
    path = given or os.environ.get(ENV_VAR)
    if not path:
        raise EnvFileError(f"no credentials file: pass --env FILE or set {ENV_VAR} "
                           "(see haps.env.example)")
    return Path(path).expanduser()


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    # An unquoted value ends at an inline comment, as in a shell.
    return re.split(r"\s+#", value, maxsplit=1)[0].strip()


def read(path: Path) -> tuple[dict[str, str], list[str]]:
    """The variables of *path*, and warnings about the file itself."""
    if not path.is_file():
        raise EnvFileError(f"credentials file not found: {path}")
    warnings = []
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        warnings.append(f"{path} is readable by others: chmod 600 {path}")
    values: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _LINE.match(line)
        if not match:
            raise EnvFileError(f"{path}:{number}: not a KEY=VALUE line")
        values[match.group(1)] = _unquote(match.group(2))
    return values, warnings


def check(values: dict[str, str], path: Path) -> list[str]:
    """Refuse a file missing what publishing needs; warn about the instance."""
    missing = [name for name in REQUIRED if not values.get(name)]
    if missing:
        raise EnvFileError(f"{path}: empty or missing {', '.join(missing)}")
    if not values.get("HAPS_APPLICATION_INSTANCE"):
        return ["HAPS_APPLICATION_INSTANCE is empty: on a shared server the MIME types "
                "are then everybody's, and publishing fails if someone else holds them"]
    return []
