"""The packs, and the HAPS applications each one declares.

A pack says what it runs in the `pack:` block of its config.yaml:

    pack:
      applications:
        - {name: bigdft, mime_type: application/x-bigdft, role: compute}

and never where: the target is its user's choice. This module reads that list,
from every repository of a GitHub organisation (at its latest release, the
version a platform installs, or its default branch when it has none) or from
pack directories on this machine.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import yaml

GITHUB_API = "https://api.github.com"
GITHUB_RAW = "https://raw.githubusercontent.com"
#: Repositories of the organisation that are not packs.
NOT_PACKS = frozenset({"haps"})
_TIMEOUT_S = 20


@dataclass(frozen=True)
class Application:
    name: str
    mime_type: str
    role: str = ""


@dataclass
class Pack:
    name: str
    source: str                      # where it was read: "github:<org>/<repo>@<ref>" or a path
    applications: list[Application] = field(default_factory=list)
    problem: str = ""                # why it could not be read, when it could not


class ScanError(RuntimeError):
    pass


def applications_of(config: dict) -> list[Application]:
    declared = ((config or {}).get("pack") or {}).get("applications") or []
    found = []
    for entry in declared:
        if isinstance(entry, dict) and entry.get("name") and entry.get("mime_type"):
            found.append(Application(str(entry["name"]), str(entry["mime_type"]),
                                     str(entry.get("role") or "")))
    return found


def from_directory(path: Path) -> Pack:
    path = Path(path).expanduser().resolve()
    config = path / "config.yaml"
    if not config.is_file():
        return Pack(path.name, str(path), problem="no config.yaml: not a pack")
    try:
        parsed = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        return Pack(path.name, str(path), problem=f"config.yaml is not valid YAML: {exc}")
    return Pack(path.name, str(path), applications_of(parsed))


# ── GitHub ───────────────────────────────────────────────────────────────


def _get(url: str, *, raw: bool = False) -> bytes:
    headers = {"Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
               "User-Agent": "sciblocks-haps"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                timeout=_TIMEOUT_S) as response:
        return response.read()


def _json(url: str):
    return json.loads(_get(url))


def _repositories(org: str) -> list[dict]:
    try:
        return _json(f"{GITHUB_API}/orgs/{org}/repos?per_page=100&type=public")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        return _json(f"{GITHUB_API}/users/{org}/repos?per_page=100")


def _ref(org: str, repo: dict) -> str:
    """The latest non-draft release's tag — what a platform installs — or the default branch."""
    for release in _json(f"{GITHUB_API}/repos/{org}/{repo['name']}/releases?per_page=20"):
        if not release.get("draft") and release.get("tag_name"):
            return release["tag_name"]
    return repo.get("default_branch") or "main"


def from_github(org: str, exclude: frozenset[str] = NOT_PACKS) -> list[Pack]:
    try:
        repos = _repositories(org)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise ScanError(f"cannot list the repositories of github:{org}: {exc}") from exc
    packs = []
    for repo in sorted(repos, key=lambda r: r.get("name", "")):
        name = repo.get("name", "")
        if not name or name in exclude or repo.get("archived") or repo.get("private"):
            continue
        source = f"github:{org}/{name}"
        try:
            ref = _ref(org, repo)
            source = f"{source}@{ref}"
            text = _get(f"{GITHUB_RAW}/{org}/{name}/{ref}/config.yaml", raw=True)
        except urllib.error.HTTPError as exc:
            problem = "no config.yaml: not a pack" if exc.code == 404 else f"HTTP {exc.code}"
            packs.append(Pack(name, source, problem=problem))
            continue
        except (urllib.error.URLError, OSError) as exc:
            packs.append(Pack(name, source, problem=str(exc)))
            continue
        try:
            parsed = yaml.safe_load(text) or {}
        except yaml.YAMLError as exc:
            packs.append(Pack(name, source, problem=f"config.yaml is not valid YAML: {exc}"))
            continue
        packs.append(Pack(name, source, applications_of(parsed)))
    return packs
