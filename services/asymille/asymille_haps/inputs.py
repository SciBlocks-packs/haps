"""What an Asymille job may receive: the rule the runtime applies.

The HAPS runs ONE fixed command, `asymille-job . <name>`, on input DATA.
Nothing the submitter sends is executed as code: the name is checked against a
strict pattern and passed as an argv element (never through a shell), and the
input archive may only hold the job's description, `<name>.json`, and files of
numbers beside it — flat, a few of them, by their names. What remains
reachable is Asymille's own readers: of a JSON whose every key is known, of a
model walked by `asymille/expressions.py`, of columns of numbers.

The runtime uses :func:`check` to refuse what does not belong — it is the
authority: a submitter (execution-kit's run_submit) sends the files the agent
names, and learns of a refusal from the job. The pack's `prepare_job` builds a
directory that holds exactly what is accepted here.
"""

from __future__ import annotations

import re

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

#: A file of numbers: columns of text or CSV, as an instrument or a spreadsheet
#: writes them. By its name alone: what is in it is read as numbers or refused
#: by Asymille's importer, never interpreted.
_DATA = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ +()-]{0,127}\.(txt|csv|tsv|dat|asc|xy)$", re.IGNORECASE)

#: A job is one description and the table it names; a few more leave room for
#: an agent that copied two tables beside one job.
MAX_FILES = 8

#: What a job may receive, in words: said by `check` when it refuses, so that
#: the submitter's agent knows what to send again.
ACCEPTED = "NAME.json and files of numbers (.txt .csv .tsv .dat .asc .xy), flat, 8 files at most"


class InputError(ValueError):
    pass


def check_name(name: str) -> str:
    if not NAME_RE.match(name or ""):
        raise InputError(f"{name!r} is not a valid job name: letters, digits, '_' and '-' "
                         "only, as in NAME.json")
    return name


def allowed(member: str, name: str) -> bool:
    """Whether an archive member may be an input of the job *name*."""
    if "/" in member or member.startswith("."):
        return False
    return member == f"{name}.json" or bool(_DATA.match(member))


def check(members: list[str], name: str) -> None:
    """Refuse an input archive that holds anything but the job *name* and its tables."""
    check_name(name)
    refused = sorted(m for m in members if not allowed(m, name))
    if refused:
        shown = ", ".join(refused[:5]) + (", …" if len(refused) > 5 else "")
        raise InputError(f"{shown} not accepted. A job brings {ACCEPTED}")
    if f"{name}.json" not in members:
        raise InputError(f"no {name}.json in the inputs: a job named {name} is described by {name}.json")
    if len(members) > MAX_FILES:
        raise InputError(f"{len(members)} files: a job brings {MAX_FILES} at most")
