#!/usr/bin/env python3
"""One Asymille job: fit a model to a table of measurements, draw the figure, or both.

    asymille-job RUNDIR NAME            reads RUNDIR/NAME.json, writes RUNDIR/out/

This is the ONE command of the `asymille` application, as its image holds it
(`asymille-job`, see the Dockerfile). The runtime runs it in the container with
the run directory alone mounted. A job brings DATA only: a description
(NAME.json) and the file of numbers it names. Nothing in either is executed: a
model names functions of Asymille's registry, a custom function is walked by
asymille/expressions.py, a figure is a list of choices.

    {"data": "spectrum.txt",                  the file of numbers, beside this one
     "x": "Frequence", "y": "Puissance",      a column by its title, or by its place ("1", "2", …)
     "yerr": null,                            the column of the errors of y, when there is one
     "range": [1500, 2500],                   the x fitted (null: no limit on that side)
     "fit":    {"model": "p1:lorentzian + bg:linear", "weights": "none"},
     "figure": {"journal": "aps-1", "format": "pdf", "x_label": "…", "y_label": "…"}}

`fit` and `figure` are each optional; a job holds one of them at least.

What comes back, under out/:

    result.json    everything said of the job, and `ok`; when a job is refused,
                   `error` says why, in words written for a person
    report.txt     the fit as a person reads it: parameters, uncertainties, statistics
    curve.csv      the fitted curve, its components and its confidence band
    figure.<fmt>   the figure, at the size asked
    figure.json    what is on the figure: curves, ranges, sizes (nobody sees the
                   picture before deciding whether it is the right one)

A refusal is a RESULT: the program exits 0, `ok` is false and the sentence says
what to change. Another exit code means the program itself failed.

Where the code is: ASYMILLE_HOME names a checkout of Asymille (the directory
that holds asymille/ and page/js/); the image sets it. The engine computes, the
page's own plot.js lays the figure out (through page.js, in Node), the engine's
figures.py draws it. This file decides nothing about a fit or a figure; it
carries a job to them.
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
JOB_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
MAX_BYTES = 50_000_000              # of the file of numbers
NODE_TIMEOUT_S = 120
FIT_TIMEOUT_S = 60.0
KNOWN = {"data", "x", "y", "yerr", "range", "fit", "figure"}
FIT_KNOWN = {"model", "weights", "method", "loss", "level", "intervals", "points"}
FIGURE_KNOWN = {"journal", "format", "dpi", "width", "height", "x_label", "y_label", "title", "style", "log_x", "log_y",
                "x_range", "y_range", "band", "components", "legend"}
STYLES = ("scatter", "line", "both", "steps", "bars", "area")


class Refused(ValueError):
    """Something the author of the job can fix; the message is the answer."""


def home() -> Path:
    path = Path(os.environ.get("ASYMILLE_HOME", "")).expanduser()
    if not (path / "asymille" / "fitting.py").is_file() or not (path / "page" / "js" / "plot.js").is_file():
        raise RuntimeError("ASYMILLE_HOME does not name a checkout of Asymille (asymille/ and page/js/)")
    return path.resolve()


def page(root: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Ask the page's own code (importer.js, plot.js, model.js), run in Node."""
    done = subprocess.run(["node", str(HERE / "page.js"), str(root)], input=json.dumps(request), capture_output=True, text=True, timeout=NODE_TIMEOUT_S)
    if done.returncode != 0:
        raise RuntimeError(f"the page's code stopped: {done.stderr.strip()[-400:]}")
    said: dict[str, Any] = json.loads(done.stdout)
    if "error" in said:
        raise Refused(said["error"])
    return said


def unknown(given: dict[str, Any], known: set[str], where: str) -> None:
    extra = sorted(set(given) - known)
    if extra:
        raise Refused(f"{where} holds {', '.join(extra)}, which is not read. It may hold: {', '.join(sorted(known))}")


def inside(rundir: Path, name: Any, what: str) -> Path:
    if not isinstance(name, str) or not name.strip():
        raise Refused(f"{what} is the name of a file beside the job")
    path = (rundir / name).resolve()
    if path.parent != rundir or not path.is_file():
        raise Refused(f"{what}: there is no file {name!r} beside the job")
    if path.stat().st_size > MAX_BYTES:
        raise Refused(f"{name} is larger than {MAX_BYTES // 1_000_000} MB")
    return path


def column(columns: list[dict[str, Any]], asked: Any, what: str) -> dict[str, Any]:
    """A column by its title (as the file writes it, case aside), or by its place, from 1."""
    titles = [c["title"] for c in columns]
    listed = ", ".join(f"{i + 1}: {t or '(no title)'}" for i, t in enumerate(titles))
    if isinstance(asked, bool) or not isinstance(asked, (str, int)) or not str(asked).strip():
        raise Refused(f"{what} names a column, by its title or by its place. The file holds {listed}")
    text = str(asked).strip()
    same = [c for c in columns if c["title"].strip().lower() == text.lower()]
    if len(same) == 1:
        return same[0]
    if len(same) > 1:
        raise Refused(f"{what}: {len(same)} columns are titled {text!r}; name it by its place. The file holds {listed}")
    if text.isdigit() and 1 <= int(text) <= len(columns):
        return columns[int(text) - 1]
    raise Refused(f"{what}: no column {text!r}. The file holds {listed}")


def numbers(col: dict[str, Any], what: str) -> list[float]:
    values = [float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else math.nan for v in col["values"]]
    if not any(math.isfinite(v) for v in values):
        raise Refused(f"{what}: the column {col['title'] or '(no title)'} holds no number")
    return values


def limits(asked: Any) -> list[float | None] | None:
    if asked is None:
        return None
    if not isinstance(asked, list) or len(asked) != 2 or any(v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))) for v in asked):
        raise Refused("range is [from, to], two numbers; null on a side that has no limit")
    return [None if v is None else float(v) for v in asked]


# ── the fit ──────────────────────────────────────────────────────────────────
def start(models: Any, fitting: Any, text: Any, x: list[float], y: list[float], lim: Any) -> tuple[dict[str, Any], dict[str, str]]:
    """The model, each starting value either as the job wrote it or read from the data."""
    if not isinstance(text, str):
        raise Refused("fit.model is the model on one line, e.g. p1:gaussian + bg:linear")
    written = models.parse(text)
    guessed = fitting.guess(x, y, written, lim)
    given = {c["id"]: c.get("params", {}) for c in written["components"]}
    spec = models.normalised(written)
    origin: dict[str, str] = {}
    for comp, seen in zip(spec["components"], guessed["components"], strict=True):
        for name, setting in comp["params"].items():
            full = f"{comp['id']}_{name}"
            if setting["expr"]:
                origin[full] = "tied"
            elif "value" in given[comp["id"]].get(name, {}):
                origin[full] = "written in the job" if setting["vary"] else "fixed by the job"
            else:
                setting["value"] = seen["params"][name]["value"]
                origin[full] = "read from the data"
    return spec, origin


def points(asked: Any, x: list[float], lim: Any) -> int:
    """How many points the fitted curve is drawn on. The engine's own 800 draw a peak narrower
    than a few of them lower than it is: by default, four per point of data fitted."""
    if asked is not None:
        if isinstance(asked, bool) or not isinstance(asked, int) or not 50 <= asked <= 20000:
            raise Refused("fit.points is a whole number between 50 and 20000")
        return asked
    lo, hi = (lim or [None, None])
    seen = sum(1 for v in x if math.isfinite(v) and (lo is None or v >= lo) and (hi is None or v <= hi))
    return max(800, min(20000, 4 * seen))


def brief(result: dict[str, Any]) -> dict[str, Any]:
    """What a fit found, without its curves: those go to curve.csv."""
    keep = ("success", "message", "method", "method_label", "weights", "absolute_sigma", "loss", "nfev", "ndata", "nvarys", "nfree", "npoints", "range",
            "chisqr", "redchi", "rsquared", "adj_rsquared", "aic", "bic", "rmse", "p_value", "errorbars", "x_errors", "params", "derived", "warnings", "equations")
    out = {k: result[k] for k in keep if k in result}
    out["correlations"] = [c for c in result.get("correlations", []) if abs(c["value"]) >= 0.9]
    return out


def write_curve(path: Path, curve: dict[str, Any]) -> list[str]:
    parts = curve.get("components") or {}
    band = curve.get("band") or {}
    heads = ["x", "fit"] + list(parts) + (["band_lower", "band_upper"] if band else [])
    columns = [curve["x"], curve["y"]] + [parts[k] for k in parts] + ([band["lower"], band["upper"]] if band else [])
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(heads)
        for row in zip(*columns, strict=True):
            w.writerow(["" if v is None else repr(float(v)) for v in row])
    return heads


def do_fit(asked: Any, x: list[float], y: list[float], sigma: list[float] | None, lim: Any, out: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    from asymille import fitting, models

    if not isinstance(asked, dict):
        raise Refused("fit is an object: {\"model\": \"p1:gaussian + bg:linear\"}")
    unknown(asked, FIT_KNOWN, "fit")
    spec, origin = start(models, fitting, asked.get("model"), x, y, lim)
    options: dict[str, Any] = {"weights": asked.get("weights") or ("instrumental" if sigma is not None else "none"), "timeout": FIT_TIMEOUT_S, "points": points(asked.get("points"), x, lim)}
    if options["weights"] not in fitting.WEIGHTS:
        raise Refused("fit.weights is one of " + ", ".join(fitting.WEIGHTS))
    if options["weights"] == "instrumental" and sigma is None:
        raise Refused("fit.weights is instrumental: name the column of the errors of y in yerr")
    for key in ("method", "loss", "level", "intervals"):
        if asked.get(key) is not None:
            options[key] = asked[key]
    result = fitting.fit(x, y, spec, sigma=sigma, limits=lim, **options)
    fitted = {"components": [{"id": c["id"], "fn": c["fn"], **({"expr": c["expr"]} if "expr" in c else {}), "params": c["params"]} for c in models.normalised(spec)["components"]]}
    by_name = {p["name"]: p for p in result["params"]}
    for comp in fitted["components"]:
        for name, setting in comp["params"].items():
            found = by_name.get(f"{comp['id']}_{name}")
            if found is not None and found.get("value") is not None and not setting["expr"]:
                setting["value"] = found["value"]
    said = brief(result)
    said["model_asked"] = asked["model"]
    said["model_started"] = models.write(spec)
    said["model_fitted"] = models.write(fitted)
    said["starting_values"] = origin
    (out / "report.txt").write_text(str(result.get("report", "")).rstrip() + "\n", encoding="utf-8")
    said["curve_columns"] = write_curve(out / "curve.csv", result["curve"])
    return said, {"model": models.normalised(spec), "limits": lim, "result": result}


# ── the figure ───────────────────────────────────────────────────────────────
def do_figure(root: Path, asked: Any, name: str, xcol: dict[str, Any], ycol: dict[str, Any], ecol: dict[str, Any] | None, fitted: dict[str, Any] | None,
              out: Path) -> dict[str, Any]:
    from asymille import figures, functions, journals

    if not isinstance(asked, dict):
        raise Refused("figure is an object: {\"journal\": \"aps-1\", \"format\": \"pdf\"}")
    unknown(asked, FIGURE_KNOWN, "figure")
    fmt = str(asked.get("format") or "pdf").lower()
    if fmt not in figures.FORMATS:
        raise Refused("figure.format is one of " + ", ".join(figures.FORMATS))
    if asked.get("style") is not None and asked["style"] not in STYLES:
        raise Refused("figure.style is one of " + ", ".join(STYLES))
    presets = {p["id"]: p for p in journals.described()["presets"]}
    preset = None
    if asked.get("journal"):
        preset = presets.get(str(asked["journal"]))
        if preset is None:
            raise Refused(f"figure.journal: no preset {asked['journal']!r}. There are: {', '.join(presets)}")
    dpi = asked.get("dpi", 600)
    if isinstance(dpi, bool) or not isinstance(dpi, int) or not 50 <= dpi <= 1200:
        raise Refused("figure.dpi is a whole number between 50 and 1200")
    options = {k: asked[k] for k in ("width", "height", "x_label", "y_label", "title", "style", "log_x", "log_y", "x_range", "y_range", "band", "components", "legend")
               if asked.get(k) is not None}
    labels = {f["name"]: f["label"] for f in functions.described()}
    laid = page(root, {"do": "figure", "name": name, "x": xcol, "y": ycol, "yerr": ecol, "fit": fitted, "options": options, "preset": preset, "labels": labels})
    target = out / f"figure.{figures.FORMATS[fmt]['extension']}"
    made = figures.render(laid["figure"], fmt, dpi)
    target.write_bytes(made.data)
    drawn = dict(laid["drawn"], file=target.name, format=fmt, font_used=made.font, notes=list(made.notes))
    if fmt in ("png", "tiff"):
        drawn["dpi"] = dpi
    if preset is not None:
        drawn["journal_preset"] = {"id": preset["id"], "publisher": preset["publisher"], "column": preset["label"], "max_height_mm": preset["max_height"], "note": preset["note"],
                                   "checked": journals.described()["checked"]}
        if drawn["height_mm"] > preset["max_height"]:
            drawn["notes"].append(f"The figure is {drawn['height_mm']} mm high: the page of this journal is {preset['max_height']} mm.")
    (out / "figure.json").write_text(json.dumps(drawn, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return drawn


# ── a job ────────────────────────────────────────────────────────────────────
def run(rundir: Path, job: str) -> dict[str, Any]:
    root = home()
    sys.path.insert(0, str(root))
    from asymille import __version__, analysis, figures, fitting, models

    refusals = (Refused, fitting.FitError, models.ModelError, analysis.AnalysisError, figures.FigureError)
    out = rundir / "out"
    out.mkdir(exist_ok=True)
    said: dict[str, Any] = {"ok": False, "job": job, "asymille": __version__}
    began = time.monotonic()
    try:
        if not JOB_NAME.match(job):
            raise Refused("the name of a job is letters, digits, _ and -")
        path = rundir / f"{job}.json"
        if not path.is_file():
            raise Refused(f"there is no {job}.json")
        try:
            asked = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise Refused(f"{job}.json is not JSON: {exc}") from None
        if not isinstance(asked, dict):
            raise Refused(f"{job}.json is an object")
        unknown(asked, KNOWN, f"{job}.json")
        if asked.get("fit") is None and asked.get("figure") is None:
            raise Refused("a job asks for a fit, a figure, or both: it holds neither")
        data = inside(rundir, asked.get("data"), "data")
        read = page(root, {"do": "read", "text": data.read_text(encoding="utf-8", errors="replace"), "name": data.name})
        if not read["columns"]:
            raise Refused(f"no column of numbers was read in {data.name}")
        xcol, ycol = column(read["columns"], asked.get("x"), "x"), column(read["columns"], asked.get("y"), "y")
        ecol = column(read["columns"], asked["yerr"], "yerr") if asked.get("yerr") is not None else None
        x, y = numbers(xcol, "x"), numbers(ycol, "y")
        sigma = numbers(ecol, "yerr") if ecol is not None else None
        lim = limits(asked.get("range"))
        said["data"] = {"file": data.name, "rows": read["rows"], "columns": [{"place": i + 1, "title": c["title"], "unit": c["unit"]} for i, c in enumerate(read["columns"])],
                        "x": xcol["title"], "y": ycol["title"], "yerr": ecol["title"] if ecol else None, "range": lim}
        fitted = None
        if asked.get("fit") is not None:
            said["fit"], fitted = do_fit(asked["fit"], x, y, sigma, lim, out)
        if asked.get("figure") is not None:
            said["figure"] = do_figure(root, asked["figure"], data.stem, xcol, ycol, ecol, fitted, out)
        said["ok"] = True
    except refusals as exc:
        said["error"] = str(exc)
    said["elapsed_s"] = round(time.monotonic() - began, 3)
    said["files"] = sorted(p.name for p in out.iterdir() if p.is_file() and p.name != "result.json") + ["result.json"]
    (out / "result.json").write_text(json.dumps(said, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return said


def summary(said: dict[str, Any]) -> str:
    """One line: what the transport gives back before anyone opens a file."""
    if not said.get("ok"):
        return "refused: " + str(said.get("error", "no reason given"))[:300]
    parts = []
    fit = said.get("fit")
    if fit:
        said_of = ["fit converged" if fit["success"] else "fit DID NOT CONVERGE"]
        # without error bars a reduced chi2 has the unit of y squared and says nothing by itself
        if fit.get("weights") == "instrumental" and fit.get("redchi") is not None:
            said_of.append(f"reduced chi2 {fit['redchi']:.4g}")
        if fit.get("rsquared") is not None:
            said_of.append(f"R2 {fit['rsquared']:.5f}")
        said_of.append(f"{len(fit['warnings'])} warning(s)")
        parts.append(", ".join(said_of))
    figure = said.get("figure")
    if figure:
        parts.append(f"{figure['file']} {figure['width_mm']:g} x {figure['height_mm']:g} mm")
    return "; ".join(parts)


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        sys.stderr.write("usage: asymille-job RUNDIR NAME\n")
        return 2
    # matplotlib keeps a list of the fonts it finds, and takes two seconds to
    # make it. In a container nothing is kept between jobs and its home is not
    # writable, so every job would pay them: the image holds the list, made when
    # it was built (ASYMILLE_FONTS), and a job starts from a copy it may write to.
    if "MPLCONFIGDIR" not in os.environ:
        made = Path(os.environ.get("ASYMILLE_FONTS", ""))
        place = Path(tempfile.mkdtemp(prefix="mpl-"))
        if made.is_dir():
            shutil.copytree(made, place, dirs_exist_ok=True)
        os.environ["MPLCONFIGDIR"] = str(place)
    said = run(Path(argv[1]).resolve(), argv[2])
    print(summary(said))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
