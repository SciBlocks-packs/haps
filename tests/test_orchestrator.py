"""The orchestrator offline: the credentials file, the packs, the plan, the CLI."""

from __future__ import annotations

import json
import os
import urllib.error
from pathlib import Path

import pytest

from sciblocks_haps import cli, envfile, packs, services

PYBIGDFT_APPS = """
pack:
  applications:
    - {name: bigdft, mime_type: application/x-bigdft, role: compute}
    - {name: bigdft-dryrun, mime_type: application/x-bigdft-dryrun, role: check}
agents: {}
"""


def _pack(root: Path, name: str, body: str) -> Path:
    (root / name).mkdir(parents=True)
    (root / name / "config.yaml").write_text(body)
    return root / name


# ── The credentials file ─────────────────────────────────────────────────


def _env(tmp_path: Path, text: str, mode: int = 0o600) -> Path:
    path = tmp_path / "haps.env"
    path.write_text(text)
    path.chmod(mode)
    return path


FULL = """# comment
HAPS_SERVERS_EBSERVICE_URL=https://s.example.org/api/v1
export HAPS_SERVERS_EBUFFER_URL="https://b.example.org/api/v1"
HAPS_APPLICATION_INSTANCE=lab   # inline comment
HAPS_MAINTAINER_USERNAME=m
HAPS_MAINTAINER_PASSWORD='p#ss word'
HAPS_MAINTAINER_EMAIL=m@example.org
"""


def test_a_credentials_file_is_read_without_a_shell(tmp_path):
    values, warnings = envfile.read(_env(tmp_path, FULL))

    assert values["HAPS_SERVERS_EBUFFER_URL"] == "https://b.example.org/api/v1"
    assert values["HAPS_APPLICATION_INSTANCE"] == "lab"
    assert values["HAPS_MAINTAINER_PASSWORD"] == "p#ss word"
    assert warnings == []


def test_a_file_others_can_read_is_said(tmp_path):
    _, warnings = envfile.read(_env(tmp_path, FULL, mode=0o644))
    assert warnings and "chmod 600" in warnings[0]


def test_a_missing_variable_is_named_and_no_value_is_printed(tmp_path):
    path = _env(tmp_path, FULL.replace("HAPS_MAINTAINER_EMAIL=m@example.org", ""))
    values, _ = envfile.read(path)
    with pytest.raises(envfile.EnvFileError) as exc:
        envfile.check(values, path)
    assert "HAPS_MAINTAINER_EMAIL" in str(exc.value)
    assert "p#ss" not in str(exc.value)


def test_no_instance_is_a_warning_not_a_refusal(tmp_path):
    path = _env(tmp_path, FULL.replace("HAPS_APPLICATION_INSTANCE=lab   # inline comment", ""))
    values, _ = envfile.read(path)
    assert "shared server" in envfile.check(values, path)[0]


def test_without_a_file_the_message_says_where_to_put_one(monkeypatch):
    monkeypatch.delenv(envfile.ENV_VAR, raising=False)
    with pytest.raises(envfile.EnvFileError, match="--env FILE"):
        envfile.locate(None)


# ── The packs ────────────────────────────────────────────────────────────


def test_a_pack_directory_gives_its_applications(tmp_path):
    pack = packs.from_directory(_pack(tmp_path, "pybigdft", PYBIGDFT_APPS))
    assert [a.mime_type for a in pack.applications] == ["application/x-bigdft",
                                                        "application/x-bigdft-dryrun"]


def test_a_directory_without_config_is_not_a_pack(tmp_path):
    (tmp_path / "x").mkdir()
    assert "not a pack" in packs.from_directory(tmp_path / "x").problem


class _Response:
    def __init__(self, body: bytes):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def test_github_reads_each_pack_at_its_latest_release_and_skips_haps(monkeypatch):
    repos = [{"name": "haps", "default_branch": "main"},
             {"name": "pybigdft", "default_branch": "main"},
             {"name": "docs", "default_branch": "main"},
             {"name": "old", "archived": True}]
    releases = {"pybigdft": [{"tag_name": "v0.2.0", "draft": True},
                             {"tag_name": "v0.1.0-rc1"}], "docs": []}
    asked = []

    def fake_urlopen(request, timeout):
        url = request.full_url
        asked.append(url)
        if url.endswith("/orgs/O/repos?per_page=100&type=public"):
            return _Response(json.dumps(repos).encode())
        if "/releases" in url:
            return _Response(json.dumps(releases[url.split("/")[5]]).encode())
        if url == f"{packs.GITHUB_RAW}/O/pybigdft/v0.1.0-rc1/config.yaml":
            return _Response(PYBIGDFT_APPS.encode())
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(packs.urllib.request, "urlopen", fake_urlopen)
    found = {p.name: p for p in packs.from_github("O")}

    assert set(found) == {"pybigdft", "docs"}, "haps and archived repositories are not packs"
    assert found["pybigdft"].source == "github:O/pybigdft@v0.1.0-rc1"
    assert len(found["pybigdft"].applications) == 2
    assert found["docs"].problem == "no config.yaml: not a pack"
    assert not any("/haps/" in url for url in asked)


# ── The services and the plan ────────────────────────────────────────────


def test_the_pybigdft_service_serves_what_its_xgtds_say():
    (service,) = [s for s in services.discover() if s.name == "pybigdft"]
    assert {a.target: (a.name, a.mime_type) for a in service.applications} == {
        "compute": ("bigdft", "application/x-bigdft"),
        "dryrun": ("bigdft-dryrun", "application/x-bigdft-dryrun"),
    }
    assert service.image_source.startswith("docker://bigdft/runtime@sha256:")


def test_the_asymille_service_serves_what_its_xgtd_says_from_its_own_image():
    (service,) = [s for s in services.discover() if s.name == "asymille"]
    assert {a.target: (a.name, a.mime_type) for a in service.applications} == {
        "compute": ("asymille", "application/x-asymille")}
    assert service.image_source.startswith("docker://ghcr.io/sciblocks-packs/asymille-job")
    assert service.image_variable == "HAPS_ASYMILLE_IMAGE"


def test_an_image_named_for_one_service_is_not_another_s(tmp_path):
    """Every service gets the same credentials file: BigDFT's image must not start Asymille."""
    found = {s.name: s for s in services.discover()}
    assert found["pybigdft"].image_variable == "HAPS_RUNTIME_IMAGE"       # what it always was
    bigdft_only = {"HAPS_RUNTIME_IMAGE": "/images/bigdft.sif"}
    assert cli._has_image(found["pybigdft"], bigdft_only)
    assert cli._has_image(found["asymille"], bigdft_only) == bool(
        len(list((found["asymille"].root / ".images").glob("*.sif"))) == 1)
    assert cli._has_image(found["asymille"], {"HAPS_ASYMILLE_IMAGE": "/images/asymille-job.sif"})


def test_scan_of_the_asymille_pack(tmp_path, capsys):
    pack = _pack(tmp_path, "asymille", "pack: {applications: [{name: asymille, mime_type: application/x-asymille, role: compute}]}\n")
    assert cli.main(["scan", "--pack", str(pack)]) == 0
    out = capsys.readouterr().out
    assert "-> asymille.compute" in out and "needed: asymille (compute)" in out and "pybigdft (" not in out


def test_only_what_a_pack_needs_is_served_and_the_rest_is_reported(tmp_path):
    needs_compute = _pack(tmp_path, "a", """
pack: {applications: [{name: bigdft, mime_type: application/x-bigdft}]}
""")
    unknown = _pack(tmp_path, "b", """
pack: {applications: [{name: cp2k, mime_type: application/x-cp2k}]}
""")
    plan = services.plan([packs.from_directory(needs_compute), packs.from_directory(unknown)],
                         services.discover())

    assert plan.needed == {"pybigdft": ["compute"]}
    assert plan.unserved == ["b: cp2k (application/x-cp2k)"]


def test_scan_exits_non_zero_when_an_application_has_no_service(tmp_path, capsys):
    _pack(tmp_path, "b", "pack: {applications: [{name: x, mime_type: application/x-x}]}\n")
    assert cli.main(["scan", "--pack", str(tmp_path / "b")]) == 1
    assert "NO SERVICE here" in capsys.readouterr().out


def test_scan_of_the_pybigdft_pack(tmp_path, capsys):
    pack = _pack(tmp_path, "pybigdft", PYBIGDFT_APPS)
    assert cli.main(["scan", "--pack", str(pack)]) == 0
    out = capsys.readouterr().out
    assert "-> pybigdft.compute" in out and "-> pybigdft.dryrun" in out
    assert "needed: pybigdft (compute, dryrun)" in out


def test_serve_refuses_to_start_without_an_image(tmp_path, monkeypatch, capsys):
    pack = _pack(tmp_path, "pybigdft", PYBIGDFT_APPS)
    monkeypatch.setattr(cli, "_has_image", lambda service, values: False)
    code = cli.main(["serve", "--pack", str(pack), "--env", str(_env(tmp_path, FULL))])
    assert code == 2 and "haps pull" in capsys.readouterr().err


def test_a_child_reads_its_own_haps_toml_with_the_file_s_overrides(monkeypatch):
    monkeypatch.setenv("HAPS_CONFIG", "/elsewhere.toml")
    (service,) = [s for s in services.discover() if s.name == "pybigdft"]
    env = cli._child_env(service, {"HAPS_APPLICATION_INSTANCE": "lab"})
    assert env["HAPS_APPLICATION_INSTANCE"] == "lab"
    assert "HAPS_CONFIG" not in env
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(service.root)
