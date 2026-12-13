"""Offline checks of what both sides of the HAPS rely on. No server is started."""

import io
import tarfile
from pathlib import Path

import pytest

from pybigdft_haps import archive, dryrun, inputs, settings, xgtd

HAPS = Path(__file__).resolve().parents[1]
DRYRUN_DATA = Path(__file__).resolve().parent / "data" / "dryrun"


def test_settings_env_override_keeps_type(tmp_path):
    s = settings.load(HAPS / "haps.toml", environ={"HAPS_LOCAL_EBSERVICE_PORT": "8799",
                                                   "HAPS_RUNTIME_KEEP_RUNS": "yes"})
    assert s["local"]["ebservice_port"] == 8799
    assert s["runtime"]["keep_runs"] is True


def test_settings_paths_resolve_against_the_file():
    s = settings.load(HAPS / "haps.toml", environ={})
    assert Path(s["application"]["xgtd"]) == HAPS / "pybigdft.xml"
    assert Path(s["runtime"]["workdir"]) == HAPS / "local" / "state" / "runs"


def test_settings_bad_type_is_refused():
    with pytest.raises(settings.SettingsError):
        settings.load(HAPS / "haps.toml", environ={"HAPS_LOCAL_EBSERVICE_PORT": "eighty"})


def test_xgtd_gives_the_published_signature():
    app = xgtd.read(HAPS / "pybigdft.xml")
    body = app.request()
    assert body["name"] == "bigdft"
    assert body["mime_type"] == "application/x-bigdft"
    assert body["argument_names"] == ["name", "timeout"]
    assert body["ebin_names"] == ["inputs.tar.gz"]
    assert body["ebout_names"] == ["outputs.tar.gz"]
    assert body["result_names"] == ["exit_code", "stdout_tail", "stderr_tail"]


def test_archive_round_trip_and_routing(tmp_path):
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("a")
    (src / "sub" / "b.txt").write_text("b")
    data = archive.pack({"files/a.txt": src / "a.txt", "files/sub/b.txt": src / "sub" / "b.txt",
                         "logs/stdout.log": src / "a.txt"})
    work, logs = tmp_path / "work", tmp_path / "logs"

    def route(name):
        head, rest = name.parts[0], Path(*name.parts[1:])
        return (work, rest) if head == "files" else (logs, rest)
    written = archive.unpack(data, work, route=route)
    assert (work / "sub" / "b.txt").read_text() == "b"
    assert (logs / "stdout.log").read_text() == "a"
    assert len(written) == 3


def _tar(members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for info, payload in members:
            tar.addfile(info, io.BytesIO(payload) if payload is not None else None)
    return buf.getvalue()


@pytest.mark.parametrize("name", ["../escape.txt", "/etc/escape.txt", "a/../../escape.txt"])
def test_archive_refuses_names_outside(tmp_path, name):
    info = tarfile.TarInfo(name)
    info.size = 1
    with pytest.raises(archive.ArchiveError):
        archive.unpack(_tar([(info, b"x")]), tmp_path)


def test_archive_refuses_links(tmp_path):
    info = tarfile.TarInfo("link")
    info.type = tarfile.SYMTYPE
    info.linkname = "/etc/passwd"
    with pytest.raises(archive.ArchiveError):
        archive.unpack(_tar([(info, None)]), tmp_path)


def test_archive_refuses_a_symlinked_directory(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (work / "d").symlink_to(outside)
    info = tarfile.TarInfo("d/x.txt")
    info.size = 1
    with pytest.raises(archive.ArchiveError):
        archive.unpack(_tar([(info, b"x")]), work)
    assert not (outside / "x.txt").exists()


def test_snapshot_sees_changes(tmp_path):
    (tmp_path / "f").write_text("1")
    before = archive.snapshot(tmp_path)
    (tmp_path / "f").write_text("2")
    (tmp_path / "g").write_text("new")
    after = archive.snapshot(tmp_path)
    assert {k for k, v in after.items() if before.get(k) != v} == {"f", "g"}


@pytest.mark.parametrize("name", ["N2", "HCl_atom", "Cl-1"])
def test_valid_run_names(name):
    assert inputs.check_name(name) == name


@pytest.mark.parametrize("name", ["", "-n", "a b", "x;rm -rf /", "../x", "a/b", "$(id)", "a" * 65])
def test_run_names_that_could_be_anything_but_a_name(name):
    with pytest.raises(inputs.InputError):
        inputs.check_name(name)


def test_inputs_accept_bigdft_files_only():
    inputs.check(["N2.yaml", "posinp.xyz", "psppar.N", "other.xyz"], "N2")
    for bad in (["N2.yaml", "run.py"], ["N2.yaml", "sub/N2.yaml"], ["N2.yaml", ".hidden"],
                ["N2.yaml", "other.yaml"], ["posinp.xyz"]):
        with pytest.raises(inputs.InputError):
            inputs.check(bad, "N2")


def test_select_sends_the_run_and_its_side_files(tmp_path):
    for f in ("N2.yaml", "H.yaml", "posinp.xyz", "psppar.N", "prepare.py", "log-N2.yaml"):
        (tmp_path / f).write_text("x")
    assert sorted(inputs.select(tmp_path, "N2")) == ["N2.yaml", "posinp.xyz", "psppar.N"]
    with pytest.raises(inputs.InputError):
        inputs.select(tmp_path, "CO")


def test_inputs_accept_the_wavefunctions_of_the_run_and_nothing_else_in_a_directory():
    wf = ["data-N2/wavefunction-k001-NR.bin.b000001", "data-N2/wavefunction-k001-UR.b000012",
          "data-N2/wavefunction-k002-DI.bin.b000003", "data-N2/wavefunction-rhoij.bin"]
    inputs.check(["N2.yaml", *wf], "N2")
    for bad in ("data-CO/wavefunction-k001-NR.bin.b000001",      # another run's directory
                "data-N2/run.py", "data-N2/time-N2.yaml", "data-N2/N2.yaml",
                "data-N2/sub/wavefunction-k001-NR.bin.b000001",
                "data-N2/../wavefunction-k001-NR.bin.b000001",
                "data-N2/wavefunction-k001-NR.bin.b000001.sh",
                "wavefunction-k001-NR.bin.b000001"):               # not where BigDFT reads it
        with pytest.raises(inputs.InputError):
            inputs.check(["N2.yaml", bad], "N2")


def test_select_sends_the_wavefunctions_to_restart_from(tmp_path):
    (tmp_path / "N2.yaml").write_text("x")
    for folder in ("data-N2", "data-CO"):
        (tmp_path / folder).mkdir()
        for f in ("wavefunction-k001-NR.bin.b000001", "time-N2.yaml", "notes.txt"):
            (tmp_path / folder / f).write_text("x")
    selected = inputs.select(tmp_path, "N2")
    assert sorted(selected) == ["N2.yaml", "data-N2/wavefunction-k001-NR.bin.b000001"]
    inputs.check(list(selected), "N2")


def test_a_dry_run_leaves_the_wavefunctions_behind(tmp_path):
    (tmp_path / "N2.yaml").write_text("x")
    (tmp_path / "data-N2").mkdir()
    (tmp_path / "data-N2" / "wavefunction-k001-NR.bin.b000001").write_text("x")
    assert sorted(inputs.select(tmp_path, "N2", wavefunctions=False)) == ["N2.yaml"]


def test_wavefunctions_are_not_followed_through_a_link(tmp_path):
    (tmp_path / "N2.yaml").write_text("x")
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "wavefunction-k001-NR.bin.b000001").write_text("x")
    (tmp_path / "data-N2").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    assert sorted(inputs.select(tmp_path, "N2")) == ["N2.yaml"]


def test_wavefunctions_travel_and_land_in_their_directory(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    (src / "data-N2").mkdir(parents=True)
    dst.mkdir()
    (src / "N2.yaml").write_text("x")
    (src / "data-N2" / "wavefunction-k001-NR.bin.b000001").write_bytes(b"\x00\x01")
    data = archive.pack(inputs.select(src, "N2"))
    inputs.check(archive.members(data), "N2")
    archive.unpack(data, dst)
    assert (dst / "data-N2" / "wavefunction-k001-NR.bin.b000001").read_bytes() == b"\x00\x01"


# ── The dry run ─────────────────────────────────────────────────────────────

def test_dryrun_xgtd_gives_its_own_mime_type_and_signature():
    app = xgtd.read(HAPS / "pybigdft-dryrun.xml")
    body = app.request()
    assert body["name"] == "bigdft-dryrun"
    assert body["mime_type"] == "application/x-bigdft-dryrun"
    assert body["mime_type"] != xgtd.read(HAPS / "pybigdft.xml").mime_type
    assert body["argument_names"] == ["name", "nproc", "timeout"]
    assert body["ebin_names"] == ["inputs.tar.gz"]
    assert body["ebout_names"] == ["outputs.tar.gz"]
    assert body["result_names"] == ["valid", "memory_peak_mb", "error", "exit_code", "stderr_tail"]


def test_dryrun_command_is_an_argv_of_checked_values():
    assert dryrun.command("co2") == ["memguess", "1", "co2", "dd", "l"]
    assert dryrun.command("co2", "8") == ["memguess", "8", "co2", "dd", "l"]
    assert dryrun.command("co2", "") == ["memguess", "1", "co2", "dd", "l"]


@pytest.mark.parametrize("nproc", ["0", "-1", "4097", "two", "1;id", "1 2"])
def test_dryrun_refuses_a_bad_nproc(nproc):
    with pytest.raises(inputs.InputError):
        dryrun.command("co2", nproc)


@pytest.mark.parametrize("name", ["x;id", "../x", "-n"])
def test_dryrun_refuses_a_bad_name(name):
    with pytest.raises(inputs.InputError):
        dryrun.command(name)


def test_dryrun_accepts_a_clean_input():
    outcome = dryrun.assess(DRYRUN_DATA / "co2", "co2")
    assert outcome == dryrun.Outcome(True, 190, "")


@pytest.mark.parametrize("name, expected", [
    ("typo", "invalid key (hgrid)"),
    ("badval", "Value PBEX"),
    ("atom", 'psppar.Xx" is lacking'),
])
def test_dryrun_reads_bigdfts_refusal_despite_exit_code_0(name, expected):
    outcome = dryrun.assess(DRYRUN_DATA / name, name)
    assert outcome.valid is False
    assert expected in outcome.error
    assert "Calling sequence" not in outcome.error        # the head only


def test_dryrun_without_a_log_is_invalid(tmp_path):
    assert not dryrun.assess(tmp_path, "co2").valid
    (tmp_path / "log-co2.yaml").write_text("Version Number: 1.9.1\n")
    outcome = dryrun.assess(tmp_path, "co2")
    assert not outcome.valid and "no memory estimate" in outcome.error


def test_settings_dryrun_defaults_to_the_compute_services_and_accounts():
    s = settings.load(HAPS / "haps.toml", environ={})
    assert settings.client_kwargs(s, "user", "dryrun") == settings.client_kwargs(s, "user")
    assert Path(s["application"]["dryrun_xgtd"]) == HAPS / "pybigdft-dryrun.xml"


def test_settings_dryrun_can_point_elsewhere():
    s = settings.load(HAPS / "haps.toml", environ={
        "HAPS_DRYRUN_EBSERVICE_URL": "https://small.example/api/v1",
        "HAPS_DRYRUN_USER_USERNAME": "dry", "HAPS_DRYRUN_USER_PASSWORD": "pw"})
    kw = settings.client_kwargs(s, "user", "dryrun")
    assert kw["ebservice_url"] == "https://small.example/api/v1"
    assert kw["ebuffer_url"] == s["servers"]["ebuffer_url"]
    assert (kw["username"], kw["password"]) == ("dry", "pw")
    assert settings.client_kwargs(s, "user")["username"] == s["user"]["username"]
    with pytest.raises(settings.SettingsError):
        settings.client_kwargs(s, "user", "elsewhere")


# ── A geometry named by file must travel, or be refused with the reason ─────

@pytest.mark.parametrize("text, expected", [
    ("dft: {hgrids: 0.35}\nposinp: CO2.posinp\n", "CO2.posinp"),
    ("posinp: 'posinp.xyz'  # geometry\n", "posinp.xyz"),
    ("posinp:\n  units: angstroem\n  positions:\n  - C: [0, 0, 0]\n", None),
    ("posinp: {units: angstroem, positions: [{C: [0, 0, 0]}]}\n", None),
    ("dft: {hgrids: 0.35}\n", None),
])
def test_geometry_file(text, expected):
    assert inputs.geometry_file(text) == expected


def test_select_refuses_a_geometry_that_would_not_travel(tmp_path):
    """The loop of 2026-11-18: CO2.posinp was left behind, BigDFT said 'No given atoms'."""
    (tmp_path / "CO2.yaml").write_text("dft: {hgrids: 0.35, ixc: PBE}\nposinp: CO2.posinp\n")
    (tmp_path / "CO2.posinp").write_text("C 0.0 0.0 0.0\n")
    with pytest.raises(inputs.InputError, match="never sent to the HAPS.*posinp=\\{"):
        inputs.select(tmp_path, "CO2")


def test_select_refuses_a_missing_geometry_file(tmp_path):
    (tmp_path / "CO2.yaml").write_text("posinp: CO2.xyz\n")
    with pytest.raises(inputs.InputError, match="not in"):
        inputs.select(tmp_path, "CO2")


def test_select_sends_a_named_geometry_that_travels(tmp_path):
    (tmp_path / "CO2.yaml").write_text("posinp: CO2.xyz\n")
    (tmp_path / "CO2.xyz").write_text("3 angstroem\n")
    assert sorted(inputs.select(tmp_path, "CO2")) == ["CO2.xyz", "CO2.yaml"]


def test_dryrun_reports_a_crash_without_log(tmp_path):
    (tmp_path / "log-co2.yaml").write_text("")
    outcome = dryrun.assess(tmp_path, "co2")
    assert not outcome.valid and "crashed" in outcome.error


# ── memguess's own keywords as run names ────────────────────────────────────

def test_a_reserved_name_is_dry_run_under_an_alias(tmp_path):
    (tmp_path / "o.yaml").write_text("dft: {ixc: PBE}\n")
    alias = dryrun.stage(tmp_path, "o")
    assert alias != "o" and alias not in dryrun.RESERVED
    assert dryrun.command(alias)[2] == alias
    assert (tmp_path / f"{alias}.yaml").read_text() == "dft: {ixc: PBE}\n"
    # what memguess writes under the alias
    (tmp_path / f"log-{alias}.yaml").write_text("Estimated Memory Peak (MB)  :  618\n")
    (tmp_path / f"{alias}_minimal.yaml").write_text("{}\n")
    dryrun.unstage(tmp_path, "o", alias)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["log-o.yaml", "o.yaml", "o_minimal.yaml"]
    assert dryrun.assess(tmp_path, "o") == dryrun.Outcome(True, 618, "")


def test_an_ordinary_name_is_not_aliased(tmp_path):
    (tmp_path / "O_atom.yaml").write_text("{}\n")
    assert dryrun.stage(tmp_path, "O_atom") == "O_atom"
    dryrun.unstage(tmp_path, "O_atom", "O_atom")
    assert [p.name for p in tmp_path.iterdir()] == ["O_atom.yaml"]


def test_the_alias_does_not_overwrite_a_file_of_the_submitter(tmp_path):
    (tmp_path / "y.yaml").write_text("mine\n")
    (tmp_path / "y_dryrun.yaml").write_text("also mine\n")
    alias = dryrun.stage(tmp_path, "y")
    assert alias != "y_dryrun"
    dryrun.unstage(tmp_path, "y", alias)
    assert (tmp_path / "y_dryrun.yaml").read_text() == "also mine\n"


# ── A shared server: an instance of our own, and only our own objects ───────

def test_no_instance_keeps_the_xgtd_mime_type():
    s = settings.load(HAPS / "haps.toml", environ={})
    assert settings.application(s, "dryrun") == xgtd.read(HAPS / "pybigdft-dryrun.xml")


def test_an_instance_makes_the_mime_types_ours():
    s = settings.load(HAPS / "haps.toml", environ={"HAPS_APPLICATION_INSTANCE": "lab-demo"})
    dry, comp = settings.application(s, "dryrun"), settings.application(s, "compute")
    assert dry.mime_type == "application/x-bigdft-dryrun-lab-demo"
    assert comp.mime_type == "application/x-bigdft-lab-demo"
    assert "instance::lab-demo" in dry.tags and dry.name == "bigdft-dryrun"


@pytest.mark.parametrize("instance", ["Lab", "a/b", "-x", "x" * 33, "a b"])
def test_a_bad_instance_is_refused(instance):
    s = settings.load(HAPS / "haps.toml", environ={"HAPS_APPLICATION_INSTANCE": instance})
    with pytest.raises(settings.SettingsError):
        settings.application(s, "dryrun")


def test_the_owner_is_the_maintainers_email():
    s = settings.load(HAPS / "haps.toml", environ={"HAPS_MAINTAINER_EMAIL": "me@lab.org"})
    assert settings.owner(s) == settings.owner(s, "dryrun") == "me@lab.org"
    assert settings.owner(settings.load(HAPS / "haps.toml",
                                        environ={"HAPS_MAINTAINER_EMAIL": ""})) is None


class _Obj:
    def __init__(self, owner, state=1, **kw):
        self.owner, self.state, self.deleted = owner, state, False
        self.uuid, self.name, self.state_desc = kw.get("uuid", "u"), kw.get("name", "n"), ""
        self.__dict__.update(kw)

    def delete(self):
        self.deleted = True

    def to_dict(self):
        return self.__dict__


class _Api:
    """A search that filters on the owner, as ebservice does; None: everyone's."""

    def __init__(self, objs):
        self.objs, self.created = objs, []

    def find(self, owner=None, **_):
        return [o for o in self.objs if owner is None or o.owner == owner]

    def create(self, body, blocking=False):
        obj = _Obj("me@lab.org", name=body["name"], uuid="new", mime_type=body.get("mime_type"))
        self.created.append(body)
        return obj


def test_publishing_never_touches_another_accounts_objects():
    from types import SimpleNamespace
    from pybigdft_haps import runtime
    app = settings.application(settings.load(HAPS / "haps.toml", environ={}), "dryrun")
    theirs_rt, theirs_app = _Obj("them@lab.org"), _Obj("them@lab.org", name="old")
    client = SimpleNamespace(runtimes=_Api([theirs_rt]))
    publisher = SimpleNamespace(mservices=_Api([theirs_app]))
    rt = runtime.ensure_runtime(client, app, "me@lab.org")
    runtime.ensure_application(publisher, app, "me@lab.org")
    assert rt is not theirs_rt and client.runtimes.created
    assert not theirs_rt.deleted and not theirs_app.deleted
    assert publisher.mservices.created[0]["mime_type"] == app.mime_type


def test_refused_outputs_say_what_the_server_answered():
    from haps_runtime import DESC_MAX, MessageException

    from pybigdft_haps.runtime import refused_outputs

    exc = MessageException.__new__(MessageException)
    exc.status_code = 409
    exc.args = ("HTTP 409 on https://eb.example.org/api/v1/eph_buffer/x/data - "
                "BackendWriteError: Cannot write data in buffer x.",)
    message = refused_outputs(exc)
    assert "HTTP 409 BackendWriteError" in message and "buffer space" in message
    assert len(message) <= DESC_MAX, "cut by the server otherwise"
