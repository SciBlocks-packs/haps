"""XGTD (eXtended Galaxy Tool Description) → the request that publishes a HAPS.

Only the <application> block is read: it carries exactly the fields of
ebservice's HapsRequest. The application's identity — its name and mime type —
lives in the XGTD and nowhere else, so the runtime that publishes it and
publish.py that looks it up cannot disagree about which application they mean.

The same code as services/pybigdft/pybigdft_haps/xgtd.py: a service is run with
its own directory on PYTHONPATH and imports nothing of another's. A change to
one of the two is a change to make in both.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Application:
    name: str
    mime_type: str
    code: str
    argument_names: list[str]
    result_names: list[str]
    ebin_names: list[str]
    ebout_names: list[str]
    tags: list[str]
    description: str

    def request(self) -> dict:
        """The body of POST /app_service — keys spelled exactly as the server expects."""
        return {
            "name": self.name,
            "mime_type": self.mime_type,
            "code": self.code,
            "argument_names": self.argument_names,
            "result_names": self.result_names,
            "ebin_names": self.ebin_names,
            "ebout_names": self.ebout_names,
            "runtime_uuid": "",
            "policy_uid": "",
            "tags": self.tags,
        }


def _text(elem: ET.Element | None) -> str:
    return " ".join((elem.text or "").split()) if elem is not None else ""


def _names(app: ET.Element, path: str) -> list[str]:
    names = [e.get("name", "") for e in app.iterfind(path)]
    if any(not n for n in names):
        raise ValueError(f"an entry of <{path}> has no name")
    return names


def read(path: str | Path) -> Application:
    path = Path(path)
    root = ET.parse(path).getroot()
    if root.tag != "tool":
        raise ValueError(f"{path}: not an XGTD (<tool> expected, got <{root.tag}>)")
    app = root.find("application")
    if app is None:
        raise ValueError(f"{path}: no <application> block")
    name = app.get("name") or root.get("id")
    mime_type = app.get("mime_type")
    if not name or not mime_type:
        raise ValueError(f"{path}: <application> needs a name and a mime_type")
    return Application(
        name=name,
        mime_type=mime_type,
        code=_text(app.find("code")),
        argument_names=_names(app, "arguments/argument"),
        result_names=_names(app, "results/result"),
        ebin_names=_names(app, "ebins/ebin"),
        ebout_names=_names(app, "ebouts/ebout"),
        tags=[_text(t) for t in app.iterfind("tags/tag") if _text(t)],
        description=_text(root.find("description")),
    )
