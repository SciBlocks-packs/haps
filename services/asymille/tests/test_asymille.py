"""Offline checks of the asymille service. No server is started, no image is run."""

import io
import json
import re
import tarfile
import tomllib
from pathlib import Path

import pytest

from asymille_haps import archive, inputs, runtime, settings, xgtd

SERVICE = Path(__file__).resolve().parents[1]
REPO = SERVICE.parents[1]


# ── the application, as published ────────────────────────────────────────────

def test_xgtd_gives_the_published_signature():
    body = xgtd.read(SERVICE / "asymille.xml").request()
    assert body["name"] == "asymille" and body["mime_type"] == "application/x-asymille"
    assert body["argument_names"] == ["name", "timeout"]
    assert body["result_names"] == ["exit_code", "ok", "summary"]
    assert body["ebin_names"] == ["inputs.tar.gz"] and body["ebout_names"] == ["outputs.tar.gz"]
    assert "pack::asymille" in body["tags"]


def test_the_published_command_and_the_pulled_image_are_the_same_image():
    """What a job's record says ran is what `haps pull` fetched: one reference, in two files."""
    code = xgtd.read(SERVICE / "asymille.xml").code
    source = tomllib.loads((SERVICE / "service.toml").read_text())["image"]["source"]
    assert source.startswith("docker://ghcr.io/sciblocks-packs/asymille-job")
    assert code == f"apptainer exec --containall --cleanenv {source} asymille-job . $name"
    # by digest or not at all: a tag between the two would be a third thing to keep in step
    assert re.fullmatch(r"docker://ghcr\.io/sciblocks-packs/asymille-job(@sha256:[0-9a-f]{64})?", source), source


def test_the_command_is_an_argv_of_a_checked_name():
    job = runtime.AsymilleJob.__new__(runtime.AsymilleJob)
    job.args = {"name": "peak-1", "timeout": "60"}
    assert job.command() == ["asymille-job", ".", "peak-1"]
    for bad in ("", "../x", "a b", "a;rm", "-n", "x" * 65, "é"):
        job.args = {"name": bad}
        with pytest.raises(inputs.InputError):
            job.command()


def test_the_container_sees_the_run_directory_and_nothing_else(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.shutil, "which", lambda name: "/usr/bin/apptainer" if name == "apptainer" else None)
    work = tmp_path / "work"
    argv = runtime.container_argv(tmp_path / "a.sif", work, ["asymille-job", ".", "two"], [], 1)
    assert argv[:4] == ["/usr/bin/apptainer", "exec", "--containall", "--cleanenv"]
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--bind"] == [f"{work}:{work}"]
    assert argv[argv.index("--pwd") + 1] == str(work)
    assert argv[-4:] == [str(tmp_path / "a.sif"), "asymille-job", ".", "two"]


def test_without_apptainer_a_job_fails_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.shutil, "which", lambda name: None)
    with pytest.raises(runtime.RuntimeJobError, match="neither apptainer nor singularity"):
        runtime.container_argv(tmp_path / "a.sif", tmp_path, ["asymille-job", ".", "two"], [])


# ── what a job may bring ─────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["two", "peak-1", "run_2026", "A", "x" * 64])
def test_valid_job_names(name):
    assert inputs.check_name(name) == name


@pytest.mark.parametrize("name", ["", "-n", "_x", "a/b", "a.b", "a b", "a;b", "$(x)", "x" * 65])
def test_names_that_could_be_anything_but_a_name(name):
    with pytest.raises(inputs.InputError):
        inputs.check_name(name)


def test_inputs_are_the_description_and_tables_of_numbers():
    inputs.check(["two.json", "peaks.csv"], "two")
    inputs.check(["two.json", "NW1051-NW1.txt", "scan (2).dat", "a.TSV", "b.asc", "c.xy"], "two")


@pytest.mark.parametrize("members, said", [
    (["two.json", "run.sh"], "run.sh not accepted"),
    (["two.json", "peaks.csv", "other.json"], "other.json not accepted"),       # one description: the job's
    (["two.json", "sub/peaks.csv"], "sub/peaks.csv not accepted"),              # flat
    (["two.json", ".hidden.csv"], ".hidden.csv not accepted"),
    (["two.json", "peaks.csv.exe"], "peaks.csv.exe not accepted"),
    (["two.json", "model.py"], "model.py not accepted"),
    (["peaks.csv"], "no two.json in the inputs"),
    (["two.json"] + [f"t{i}.csv" for i in range(8)], "9 files: a job brings 8 at most"),
])
def test_anything_else_is_refused_and_named(members, said):
    with pytest.raises(inputs.InputError, match=re.escape(said)):
        inputs.check(members, "two")


def _tar(members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for info, payload in members:
            tar.addfile(info, io.BytesIO(payload) if payload is not None else None)
    return buf.getvalue()


def test_an_archive_cannot_write_outside_the_run_directory(tmp_path):
    for name in ("../escape.json", "/etc/escape.json"):
        info = tarfile.TarInfo(name)
        info.size = 1
        with pytest.raises(archive.ArchiveError):
            archive.unpack(_tar([(info, b"x")]), tmp_path / "work")
    link = tarfile.TarInfo("two.json")
    link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
    with pytest.raises(archive.ArchiveError):
        archive.unpack(_tar([(link, None)]), tmp_path / "work")


# ── what a job gave ──────────────────────────────────────────────────────────

def _ran(work: Path, result: dict | None) -> None:
    (work / "out").mkdir(parents=True)
    if result is not None:
        (work / "out" / "result.json").write_text(json.dumps(result))


def test_the_verdict_is_read_from_the_result_never_from_the_exit_code(tmp_path):
    done, refused, crashed = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    _ran(done, {"ok": True})
    _ran(refused, {"ok": False, "error": "y: no column 'Count'"})
    _ran(crashed, None)
    assert runtime.outcome(done, 0, "fit converged, R2 0.99812, 0 warning(s)\n", "") == (True, "fit converged, R2 0.99812, 0 warning(s)")
    # Asymille refused: the program exits 0 all the same
    assert runtime.outcome(refused, 0, "refused: y: no column 'Count'\n", "") == (False, "refused: y: no column 'Count'")
    # the program itself failed: said as that, with the end of what it wrote
    ok, summary = runtime.outcome(crashed, 1, "", "Traceback…\nRuntimeError: ASYMILLE_HOME does not name a checkout")
    assert not ok and summary.startswith("the job program failed (exit code 1): ") and "ASYMILLE_HOME" in summary
    assert runtime.outcome(crashed, 0, "", "")[0] is False                       # exit 0 and no result is not a success
    (done / "out" / "result.json").write_text("{not json")
    assert runtime.outcome(done, 0, "", "") == (False, "the job program wrote a result that cannot be read")
    assert len(runtime.outcome(refused, 0, "refused: " + "x" * 1000, "")[1]) == runtime.SUMMARY_CHARS


def test_only_what_asymille_wrote_travels_back(tmp_path):
    work = tmp_path / "work"
    _ran(work, {"ok": True})
    (work / "out" / "figure.pdf").write_bytes(b"%PDF")
    (work / "peaks.csv").write_text("1;2\n")                      # an input: stays
    (work / "two.json").write_text("{}")
    (work / "out" / "link").symlink_to("/etc/passwd")             # never followed
    assert sorted(runtime.made(work)) == ["out/figure.pdf", "out/result.json"]
    assert runtime.made(tmp_path / "nothing") == {}


# ── the settings ─────────────────────────────────────────────────────────────

def test_settings_env_override_keeps_type():
    s = settings.load(SERVICE / "haps.toml", environ={"HAPS_ASYMILLE_MAX_PARALLEL": "2", "HAPS_ASYMILLE_KEEP_RUNS": "yes"})
    assert s["asymille"]["max_parallel"] == 2 and s["asymille"]["keep_runs"] is True
    with pytest.raises(settings.SettingsError):
        settings.load(SERVICE / "haps.toml", environ={"HAPS_ASYMILLE_MAX_PARALLEL": "two"})


def test_settings_paths_resolve_against_the_file():
    s = settings.load(SERVICE / "haps.toml", environ={})
    assert Path(s["application"]["xgtd"]) == SERVICE / "asymille.xml"
    assert Path(s["asymille"]["workdir"]) == SERVICE / "local" / "state" / "runs"


def test_another_services_image_is_not_this_ones(tmp_path):
    """`haps serve` hands every service the same variables: BigDFT's image must not become Asymille's."""
    bigdft = tmp_path / "bigdft.sif"
    bigdft.write_bytes(b"")
    s = settings.load(SERVICE / "haps.toml", environ={"HAPS_RUNTIME_IMAGE": str(bigdft), "HAPS_RUNTIME_MAX_PARALLEL": "1"})
    assert s.path("asymille", "image") is None and s["asymille"]["max_parallel"] == 4
    mine = tmp_path / "asymille-job.sif"
    mine.write_bytes(b"")
    s = settings.load(SERVICE / "haps.toml", environ={"HAPS_ASYMILLE_IMAGE": str(mine)})
    assert runtime.resolve_image(s) == mine and runtime.job_config(s)["threads"] == 1


def test_an_instance_makes_the_mime_type_ours():
    plain = settings.application(settings.load(SERVICE / "haps.toml", environ={}))
    assert plain.mime_type == "application/x-asymille"
    mine = settings.application(settings.load(SERVICE / "haps.toml", environ={"HAPS_APPLICATION_INSTANCE": "lab-1"}))
    assert mine.mime_type == "application/x-asymille-lab-1" and "instance::lab-1" in mine.tags
    with pytest.raises(settings.SettingsError):
        settings.application(settings.load(SERVICE / "haps.toml", environ={"HAPS_APPLICATION_INSTANCE": "Lab 1"}))


def test_the_owner_is_the_maintainers_email():
    s = settings.load(SERVICE / "haps.toml", environ={"HAPS_MAINTAINER_EMAIL": "me@example.org"})
    assert settings.owner(s) == "me@example.org"
    assert settings.owner(settings.load(SERVICE / "haps.toml", environ={"HAPS_MAINTAINER_EMAIL": ""})) is None


# ── the two modules shared with the pybigdft service ─────────────────────────

@pytest.mark.parametrize("module", ["archive.py", "xgtd.py"])
def test_the_shared_modules_are_the_pybigdft_services_code(module):
    """Copies, since a service imports nothing of another's: the code below the docstring must stay the same."""
    def code(path: Path) -> str:
        return path.read_text().split('"""', 2)[2]
    assert code(SERVICE / "asymille_haps" / module) == code(REPO / "services" / "pybigdft" / "pybigdft_haps" / module)


# ── the image, as far as it can be read without building it ──────────────────

def test_the_image_is_asymille_at_one_commit_with_pinned_libraries():
    docker = (SERVICE / "image" / "Dockerfile").read_text()
    assert re.search(r"^FROM python:3\.12-slim@sha256:[0-9a-f]{64}$", docker, flags=re.M)
    assert re.search(r"^ARG ASYMILLE_COMMIT=[0-9a-f]{40}$", docker, flags=re.M)
    pinned = [line for line in (SERVICE / "image" / "requirements.txt").read_text().splitlines() if line and not line.startswith("#")]
    assert pinned and all(re.fullmatch(r"[a-z0-9-]+==[0-9.]+", line) for line in pinned), pinned
    # the job program executes nothing it is sent
    job = (SERVICE / "image" / "asymille_job.py").read_text()
    assert "shell=True" not in job and "eval(" not in job and "exec(" not in job and "os.system" not in job
    page = (SERVICE / "image" / "page.js").read_text()
    assert "eval(" not in page and "Function(" not in page and "child_process" not in page


def test_pinning_names_the_image_by_its_digest_in_both_files(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("pin", SERVICE / "image" / "pin.py")
    pin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pin)
    files = [tmp_path / "service.toml", tmp_path / "asymille.xml"]
    for copy, original in zip(files, pin.FILES):
        copy.write_text(original.read_text())
    first, second = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    assert pin.pin(first, files) == files and pin.named(files) == {f"{pin.IMAGE}@{first}"}
    assert pin.pin(first, files) == []                                    # nothing to do twice
    assert pin.pin(second, files) == files and pin.named(files) == {f"{pin.IMAGE}@{second}"}      # a new image replaces the old one
    assert xgtd.read(files[1]).code == f"apptainer exec --containall --cleanenv {pin.IMAGE}@{second} asymille-job . $name"
    with pytest.raises(ValueError):
        pin.pin("latest", files)
    assert len(pin.named()) == 1                                          # the two real files agree, pinned or not
