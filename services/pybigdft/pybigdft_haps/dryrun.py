"""The dry run: what the dry-run application executes, and how its outcome is read.

PyBigDFT's ``SystemCalculator(dry_run=True)`` calls
``bigdft-tool -a memory-estimation -l --name=NAME [-n NPROC]``. ``bigdft-tool``
is a Python script that builds ``memguess NPROC NAME dd l`` as a STRING and
hands it to ``os.system``: a shell and an interpreter between the submitter's
data and the binary. The HAPS runs the binary itself, as an argv —
``memguess`` parses NAME.yaml with BigDFT's own input parser, fills in the
defaults, finds the pseudopotentials, sizes the grid and estimates the memory,
and stops before the SCF.

``memguess`` exits 0 whether it accepted the input or not. What says which is
on disk: a refused input leaves ``debug/bigdft-err-*.yaml`` and a log without
its memory estimate. :func:`assess` reads that, so the job's ``valid`` result
says it plainly.

No import of haps_runtime here: the runtime and the tests both use this module.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from . import inputs

#: The simulated number of MPI processes memguess estimates for (PyBigDFT's -n).
MAX_NPROC = 4096
_PEAK = re.compile(r"Estimated Memory Peak \(MB\)\s*:\s*(\d+)")
_ERROR_HEAD = 1500


def check_nproc(raw: str | int | None) -> int:
    """The number of processes to estimate for: an integer in [1, MAX_NPROC]."""
    try:
        nproc = int(raw if raw not in (None, "") else 1)
    except (TypeError, ValueError) as exc:
        raise inputs.InputError(f"nproc {raw!r} is not an integer") from exc
    if not 1 <= nproc <= MAX_NPROC:
        raise inputs.InputError(f"nproc {nproc} is out of range [1, {MAX_NPROC}]")
    return nproc


def command(name: str, nproc: str | int | None = 1) -> list[str]:
    """The argv the dry-run runtime executes for the run *name* (see :func:`stage`)."""
    return ["memguess", str(check_nproc(nproc)), inputs.check_name(name), "dd", "l"]


# ── Names memguess takes for its own options ────────────────────────────────
#
# memguess reads its arguments as keywords first (bigdft/src/memguess.f90,
# `select case`), and only an argument that is none of them as the run's name.
# A run named `o` is "optimise the box", `y` "display the grid", `dd`/`l` the
# options themselves: memguess then reads no NAME.yaml at all and answers
# "Atomic input file not found … posinp.xyz" — seen on 2026-11-18 for the O
# atom of an atomization energy. bigdft-tool builds the same command line, so
# BigDFT itself has the trap. `bigdft -n NAME` (the calculation) has not.

#: memguess's command-line keywords that a valid run name can spell.
RESERVED = frozenset({
    "y", "o", "dd", "l", "GPUtest", "convert", "exportwf", "exportproj", "atwf",
    "convert-positions", "transform-coordinates", "pdos", "dos", "kernel-analysis",
    "extract-submatrix", "solve-eigensystem", "analyze-coeffs", "peel-matrix",
    "multiply-matrices", "matrixpower", "plot-wavefunction", "suggest-cutoff",
    "charge-analysis",
})
_ALIAS_SUFFIX = "_dryrun"
#: The files BigDFT reads by the run's name, beside NAME.yaml (no `posinp` key).
_BY_NAME = (".yaml", ".xyz", ".ascii", ".int")


def stage(work: Path, name: str) -> str:
    """The name memguess runs under: *name*, or an alias when memguess would read
    *name* as an option — its inputs then copied under the alias in *work*."""
    inputs.check_name(name)
    if name not in RESERVED:
        return name
    alias = name + _ALIAS_SUFFIX
    while any((work / f"{alias}{ext}").exists() for ext in _BY_NAME):
        alias += "_"
    for ext in _BY_NAME:
        if (work / f"{name}{ext}").is_file():
            shutil.copyfile(work / f"{name}{ext}", work / f"{alias}{ext}")
    return alias


def unstage(work: Path, name: str, alias: str) -> None:
    """Undo :func:`stage`: the alias's inputs removed, what memguess wrote under
    the alias (log-ALIAS.yaml, ALIAS_minimal.yaml…) renamed to *name*."""
    if alias == name:
        return
    for ext in _BY_NAME:
        (work / f"{alias}{ext}").unlink(missing_ok=True)
    for path in sorted(work.iterdir()):
        if alias in path.name:
            path.replace(work / path.name.replace(alias, name))


@dataclass(frozen=True)
class Outcome:
    valid: bool
    memory_peak_mb: int | None
    error: str


def _error_text(path: Path) -> str:
    """The head of a BigDFT error file: the error, its message and its details."""
    text = path.read_text(errors="replace")
    head = text.split("Calling sequence", 1)[0].rstrip()
    return head[:_ERROR_HEAD]


def assess(work: Path, name: str) -> Outcome:
    """Whether memguess accepted NAME.yaml, from what it left in *work*."""
    errors = sorted((work / "debug").glob("bigdft-err-*.yaml")) if (work / "debug").is_dir() else []
    log = work / f"log-{name}.yaml"
    text = log.read_text(errors="replace") if log.is_file() else ""
    match = _PEAK.search(text)
    peak = int(match.group(1)) if match else None
    if errors:
        return Outcome(False, peak, "\n".join(_error_text(p) for p in errors))
    if not log.is_file():
        return Outcome(False, None, f"memguess wrote no log-{name}.yaml")
    if not text.strip():
        return Outcome(False, None, f"log-{name}.yaml is empty: BigDFT crashed before writing it "
                                    "(see stderr) — typically on an input file it cannot read")
    if peak is None:
        return Outcome(False, None, f"log-{name}.yaml holds no memory estimate: the dry run "
                                    "stopped before the end")
    return Outcome(True, peak, "")
