"""Private runtime tests use synthetic files only. Never launch a packaged executable."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import switch_runtime as runtime

FIRST = "20261201-010101"
SECOND = "20261202-020202"
EXE = "ForesightLab/ForesightLab.exe"
INTERNAL = "ForesightLab/_internal/"
WEB = INTERNAL + "predictor/web/static/"
MODELS = INTERNAL + "predictor/nextgen/"
SIDECAR = "release.files.json"
PAYLOAD = {
    EXE: b"test executable",
    WEB + "next.js": b"// dashboard\r\n",
    WEB + "next.html": b"<main></main>",
    WEB + "next.css": b"body{}",
    WEB + "next-mark.svg": b"<svg/>",
    MODELS + "event_challenger.py": b"# event\r\n",
    MODELS + "numeric_challenger.py": b"# numeric\n",
    INTERNAL + "extension/core.pyd": b"\x00\xff\x01",
    INTERNAL + "libs/example.dll": b"\x02\x03",
    INTERNAL + "other/extra.dat": b"test resource",
}
DOCTOR = {"ok": True, "packaged": True, "dashboard_identity": "home-sha256-24"}


def put(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def manifest(version):
    return {
        "schema": "foresight-runtime-files-v1",
        "version": version,
        "files": {key: hashlib.sha256(value).hexdigest() for key, value in PAYLOAD.items()},
    }


def package(data, version=FIRST, *, staged=False, legacy=False, omit=None):
    base = data / "build" / version / "dist" if staged else data / "releases" / version
    for name, content in PAYLOAD.items():
        if name != omit:
            put(base / name, content)
    if not staged:
        descriptor = {"version": version, "sha256": hashlib.sha256(PAYLOAD[EXE]).hexdigest()}
        put(base / "release.json", json.dumps(descriptor, indent=4).encode("ascii"))
        if not legacy:
            put(base / SIDECAR, json.dumps(manifest(version)).encode("ascii"))
    return base


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "ROOT", tmp_path)
    put(tmp_path / ".venv/Scripts/python.exe", b"fake interpreter")
    data = tmp_path / "test-host"
    data.mkdir()
    return data


@pytest.fixture
def doctor(monkeypatch):
    calls = []

    def run(args, **options):
        exe, role = args
        assert role == "doctor"
        assert exe.is_relative_to(runtime.ROOT)
        assert options["timeout"] > 0
        calls.append(exe)
        return SimpleNamespace(returncode=0, stdout=json.dumps(DOCTOR).encode())

    monkeypatch.setattr(runtime.subprocess, "run", run)
    return calls


def pointers(data):
    return {
        name: (data / name).read_bytes()
        for name in ("previous.version", "runtime.version")
        if (data / name).exists()
    }


def test_only_selected_can_resolve_an_already_active_legacy_release(home, doctor):
    base = package(home, legacy=True)
    put(home / "runtime.version", FIRST.encode() + b"\r\n")
    put(home / "previous.version", FIRST.encode() + b"\n")
    before = pointers(home)
    assert runtime.selected(home) == base / EXE
    for target in (FIRST, "rollback"):
        with pytest.raises(ValueError):
            runtime.select(target, home)
        assert pointers(home) == before
    assert doctor == []
    assert not (base / SIDECAR).exists()
    put(base / EXE, b"broken")
    with pytest.raises(ValueError):
        runtime.selected(home)


@pytest.mark.parametrize("resource", PAYLOAD)
def test_same_length_byte_change_stops_selection_and_rollback_before_execution(
    home, doctor, resource
):
    base = package(home)
    put(home / "runtime.version", SECOND.encode())
    put(home / "previous.version", FIRST.encode() + b"\r\n")
    before = pointers(home)
    original = PAYLOAD[resource]
    put(base / resource, bytes([original[0] ^ 1]) + original[1:])
    for target in (FIRST, "rollback"):
        with pytest.raises(ValueError):
            runtime.select(target, home)
        assert pointers(home) == before
    assert doctor == []
    put(home / "runtime.version", FIRST.encode())
    with pytest.raises(ValueError):
        runtime.selected(home)


@pytest.mark.parametrize("change", ["missing", "extra", "renamed", "sidecar", "wrong-version"])
def test_exact_inventory_required(home, doctor, change):
    extra = INTERNAL + "other/extra.dat"
    base = package(home, omit=extra if change == "missing" else None)
    if change == "extra":
        put(base / INTERNAL / "plugin.pyd", b"new")
    if change == "renamed":
        (base / extra).rename(base / INTERNAL / "moved.dat")
    if change == "sidecar":
        put(base / SIDECAR, b"{}")
    if change == "wrong-version":
        put(base / SIDECAR, json.dumps(manifest(SECOND)).encode())
    with pytest.raises(ValueError):
        runtime.select(FIRST, home)
    assert doctor == []
    assert pointers(home) == {}


def test_prepare_generates_only_portable_inventory_and_legacy_descriptor(home, doctor):
    base = package(home, staged=True)
    runtime.prepare(FIRST, home)
    assert doctor == [base / EXE]
    assert not (home / "releases").exists()
    assert pointers(home) == {}
    assert set(p.name for p in base.iterdir()) == {"ForesightLab", "release.json", SIDECAR}
    assert json.loads((base / "release.json").read_bytes()) == {
        "version": FIRST,
        "sha256": hashlib.sha256(PAYLOAD[EXE]).hexdigest(),
    }
    data = (base / SIDECAR).read_bytes()
    inventory = json.loads(data)
    assert inventory == manifest(FIRST)
    assert list(inventory["files"]) == sorted(PAYLOAD)
    assert bytes(str(home), "utf-8") not in data
    assert b"test resource" not in data
    with pytest.raises((FileExistsError, ValueError)):
        runtime.prepare(FIRST, home)
    assert (base / SIDECAR).read_bytes() == data
    assert doctor == [base / EXE]


def test_switch_rollback_and_idempotence(home, doctor):
    first = package(home)
    second = package(home, SECOND)
    assert runtime.selected(home) is None
    assert runtime.select(FIRST, home) == {"previous": "source", "current": FIRST}
    assert runtime.selected(home) == first / EXE
    assert runtime.select(SECOND, home) == {"previous": FIRST, "current": SECOND}
    assert runtime.selected(home) == second / EXE
    before = pointers(home)
    assert runtime.select(SECOND, home) == {"previous": SECOND, "current": SECOND}
    assert pointers(home) == before
    assert runtime.select("rollback", home) == {"previous": SECOND, "current": FIRST}
    assert runtime.selected(home) == first / EXE
    assert runtime.select("source", home) == {"previous": FIRST, "current": "source"}
    assert runtime.selected(home) is None
    assert runtime.select("rollback", home) == {"previous": "source", "current": FIRST}
    assert doctor == [first / EXE, second / EXE, second / EXE, first / EXE, first / EXE]


@pytest.mark.parametrize(
    "omit",
    [EXE, WEB + "next.html", MODELS + "numeric_challenger.py", INTERNAL + "extension/core.pyd"],
)
def test_incomplete_build_cannot_be_prepared_or_selected_with_a_matching_inventory(
    home, doctor, omit
):
    stage = package(home, staged=True, omit=omit)
    with pytest.raises(ValueError):
        runtime.prepare(FIRST, home)
    assert not (stage / "release.json").exists()
    assert not (stage / SIDECAR).exists()
    base = package(home, omit=omit)
    reduced = manifest(FIRST)
    reduced["files"].pop(omit)
    put(base / SIDECAR, json.dumps(reduced).encode())
    with pytest.raises(ValueError):
        runtime.select(FIRST, home)
    assert doctor == []
    assert pointers(home) == {}


@pytest.mark.parametrize(
    "status,output",
    [
        (1, DOCTOR),
        (0, []),
        (0, b"invalid response"),
        (0, {**DOCTOR, "ok": "false"}),
        (0, {**DOCTOR, "packaged": 1}),
        (0, {"ok": True, "packaged": True}),
        (0, {**DOCTOR, "dashboard_identity": "private-v2"}),
        (0, b'{"ok":false,"ok":true,"packaged":true,"dashboard_identity":"home-sha256-24"}'),
        (0, None),
    ],
)
def test_build_switch_and_rollback_refuse_failed_or_incompatible_doctor(
    home, monkeypatch, status, output
):
    stage = package(home, staged=True)
    package(home)
    put(home / "previous.version", FIRST.encode())
    put(home / "runtime.version", SECOND.encode())
    before = pointers(home)

    def run(args, **options):
        if output is None:
            raise subprocess.TimeoutExpired(args, options["timeout"])
        payload = output if isinstance(output, bytes) else json.dumps(output).encode()
        return SimpleNamespace(returncode=status, stdout=payload)

    monkeypatch.setattr(runtime.subprocess, "run", run)
    with pytest.raises(ValueError):
        runtime.prepare(FIRST, home)
    assert not (stage / "release.json").exists()
    assert not (stage / SIDECAR).exists()
    for target in (FIRST, "rollback"):
        with pytest.raises(ValueError):
            runtime.select(target, home)
        assert pointers(home) == before


def test_resource_mutation_during_doctor_does_not_become_the_baseline(home, monkeypatch):
    stage = package(home, staged=True)
    package(home)

    def run(args, **options):
        put(args[0].parent / "_internal/predictor/web/static/next.js", b"replacement")
        return SimpleNamespace(returncode=0, stdout=json.dumps(DOCTOR).encode())

    monkeypatch.setattr(runtime.subprocess, "run", run)
    with pytest.raises(ValueError):
        runtime.prepare(FIRST, home)
    with pytest.raises(ValueError):
        runtime.select(FIRST, home)
    assert not (stage / SIDECAR).exists()
    assert pointers(home) == {}


@pytest.mark.parametrize("name", ["release.json", SIDECAR])
def test_duplicate_json_key_or_foreign_entry_never_downgrades_to_legacy(home, doctor, name):
    base = package(home)
    put(home / "runtime.version", FIRST.encode())
    path = base / name
    raw = path.read_bytes()
    for prefix in (b'{"version":"old",', b'{"../outside":"untrusted",'):
        path.write_bytes(prefix + raw[1:])
        with pytest.raises(ValueError):
            runtime.selected(home)
        with pytest.raises(ValueError):
            runtime.select(FIRST, home)
    assert doctor == []


def test_hard_link_to_another_file_is_rejected_even_with_identical_bytes(home, doctor):
    resource = WEB + "next.css"
    base = package(home, omit=resource)
    put(home / "shared.css", PAYLOAD[resource])
    (base / resource).hardlink_to(home / "shared.css")
    with pytest.raises(ValueError):
        runtime.select(FIRST, home)
    assert doctor == []
    assert pointers(home) == {}


@pytest.mark.parametrize(
    "version", ["../elsewhere", "..\\elsewhere", "rollback ", "20261203-010203\n", ""]
)
def test_rejects_non_version_targets(home, doctor, version):
    with pytest.raises(ValueError):
        runtime.select(version, home)
    assert doctor == []
    assert pointers(home) == {}


@pytest.mark.parametrize("old_history", [None, b"source\r\n"])
def test_failed_commit_preserves_previous_and_current_bytes(home, doctor, monkeypatch, old_history):
    package(home)
    put(home / "runtime.version", SECOND.encode() + b"\r\n")
    if old_history:
        put(home / "previous.version", old_history)
    before = pointers(home)
    replace = Path.replace

    def fail_current(path, target):
        if target == home / "runtime.version":
            raise OSError("simulated failure")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_current)
    with pytest.raises(OSError, match="simulated failure"):
        runtime.select(FIRST, home)
    assert pointers(home) == before


def test_rollback_to_source_requires_venv_and_does_not_run_doctor(home, doctor, monkeypatch):
    put(home / "runtime.version", FIRST.encode())
    put(home / "previous.version", b"source")
    before = pointers(home)
    monkeypatch.setattr(runtime, "ROOT", home)
    with pytest.raises(ValueError):
        runtime.select("rollback", home)
    assert pointers(home) == before
    assert doctor == []


@pytest.mark.parametrize(
    "resource", [WEB + "next.js", MODELS + "event_challenger.py", INTERNAL + "extension/core.pyd"]
)
def test_empty_required_resources_cannot_be_sealed(home, doctor, resource):
    stage = package(home, staged=True)
    put(stage / resource, b"")
    with pytest.raises(ValueError):
        runtime.prepare(FIRST, home)
    assert not (stage / SIDECAR).exists()
    assert doctor == []


def test_unexpected_release_root_files_are_not_ignored(home, doctor):
    base = package(home)
    put(base / "additional.dll", b"unexpected")
    with pytest.raises(ValueError):
        runtime.select(FIRST, home)
    assert doctor == []
    assert pointers(home) == {}


def test_missing_and_invalid_rollback_marker_are_safe(home, doctor):
    put(home / "runtime.version", b"source\n")
    for value in (None, b"", b"rollback", b"../outside", b"\xff"):
        if value is not None:
            put(home / "previous.version", value)
        before = pointers(home)
        with pytest.raises(ValueError):
            runtime.select("rollback", home)
        assert pointers(home) == before
    assert doctor == []


def test_stale_selection_cannot_overwrite_a_concurrent_switch(home, monkeypatch):
    package(home)

    def run(args, **options):
        put(home / "previous.version", b"source\n")
        put(home / "runtime.version", SECOND.encode())
        return SimpleNamespace(returncode=0, stdout=json.dumps(DOCTOR).encode())

    monkeypatch.setattr(runtime.subprocess, "run", run)
    with pytest.raises(ValueError):
        runtime.select(FIRST, home)
    assert pointers(home) == {"previous.version": b"source\n", "runtime.version": SECOND.encode()}


def test_single_writer_lock_is_released_after_commit(home, doctor, monkeypatch):
    package(home)
    package(home, SECOND)
    replace = Path.replace

    def competing_writer(path, target):
        if target == home / "runtime.version":
            with pytest.raises(OSError):
                runtime.select(SECOND, home)
        return replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", competing_writer)
        runtime.select(FIRST, home)
    assert runtime.select(SECOND, home) == {"previous": FIRST, "current": SECOND}


def test_directory_link_cannot_escape_the_release_tree(home, doctor):
    base = package(home)
    original = base / INTERNAL / "predictor"
    elsewhere = home / "unrelated"
    original.rename(elsewhere)
    if os.name == "nt":
        subprocess.check_call(
            [
                shutil.which("pwsh") or "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "New-Item -ItemType Junction -Path $env:TEST_LINK -Target $env:TEST_TARGET "
                "-ErrorAction Stop | Out-Null",
            ],
            env={**os.environ, "TEST_LINK": str(original), "TEST_TARGET": str(elsewhere)},
            timeout=15,
        )
        assert original.is_junction()
    else:
        original.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError):
        runtime.select(FIRST, home)
    assert doctor == []
    assert pointers(home) == {}


def test_executable_and_manifests_changed_together_during_doctor_are_rejected(home, monkeypatch):
    base = package(home)

    def run(args, **options):
        replacement = b"another build"
        digest = hashlib.sha256(replacement).hexdigest()
        rewritten = manifest(FIRST)
        rewritten["files"][EXE] = digest
        put(base / EXE, replacement)
        put(base / SIDECAR, json.dumps(rewritten).encode())
        put(base / "release.json", json.dumps({"version": FIRST, "sha256": digest}).encode())
        return SimpleNamespace(returncode=0, stdout=json.dumps(DOCTOR).encode())

    monkeypatch.setattr(runtime.subprocess, "run", run)
    with pytest.raises(ValueError):
        runtime.select(FIRST, home)
    assert pointers(home) == {}


def test_isolated_cli_check_reads_only_the_synthetic_release(tmp_path):
    script = tmp_path / "scripts/switch_runtime.py"
    put(script, Path(runtime.__file__).read_bytes())
    data = tmp_path / "data/nextgen"
    base = package(data)
    put(data / "runtime.version", b"source\n")
    cmd = [sys.executable, "-X", "utf8", "-I", "-S", "-B", script, "--verify", FIRST]
    result = subprocess.run(cmd, cwd=tmp_path, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"version": FIRST, "ok": True}
    put(base / INTERNAL / "extension/core.pyd", b"broken")
    result = subprocess.run(cmd, cwd=tmp_path, capture_output=True, timeout=15)
    assert result.returncode != 0
    assert pointers(data) == {"runtime.version": b"source\n"}


@pytest.mark.skipif(not shutil.which("pwsh"), reason="requires PowerShell")
@pytest.mark.parametrize(
    "scenario",
    [
        "ready",
        "collision",
        "incompatible",
        "packaging-failed",
        "activate",
        "failed-activation",
        "linked-releases",
        "linked-build",
    ],
)
def test_powershell_publish_with_synthetic_packager_only(tmp_path, scenario):
    """Run a sandbox copy with fake packaging and doctor, no uv or real executable."""
    root = tmp_path / "host"
    scripts = root / "scripts"
    data = root / "data/nextgen"
    put(data / "runtime.version", b"source\n")
    sample = package(tmp_path / "sample", staged=True)
    source = Path(runtime.__file__)
    put(scripts / "tool.py", source.read_bytes())
    put(
        scripts / "switch_runtime.py",
        b"""import os, runpy, subprocess, types
def doctor(args, **options):
    assert args[1:] == ["doctor"]
    response = b'{"ok":true,"packaged":true,"dashboard_identity":"home-sha256-24"}'
    case = os.environ['TEST_CASE']
    if case == 'incompatible' or (case == 'failed-activation' and 'releases' in args[0].parts):
        response = b'{"ok":true,"packaged":true}'
    return types.SimpleNamespace(returncode=0, stdout=response)
subprocess.run = doctor
runpy.run_path('scripts/tool.py', run_name='__main__')
""",
    )
    # Redirect only the two external tools in the temporary copy. The publish code,
    # paths, release ID, packaging arguments and switch utility are exercised together.
    ps = source.with_name("build-runtime.ps1").read_text(encoding="utf-8")
    ps = ps.replace("& uv @argsBuild", "& Invoke-TestPackager @argsBuild")
    ps = ps.replace("Join-Path $root '.venv/Scripts/python.exe'", "$env:TEST_PYTHON")
    put(scripts / "build-runtime.ps1", ps.encode())
    harness = r"""
$ErrorActionPreference = 'Stop'
function Invoke-TestPackager {
    $dist = $args[[Array]::IndexOf($args, '--distpath') + 1]
    $version = Split-Path -Leaf $env:TEMP
    $published = Join-Path $PWD "data/nextgen/releases/$version"
    if (Test-Path -LiteralPath $published) { throw 'Release exposed before preparation' }
    if ($env:TEST_CASE -eq 'packaging-failed') { $global:LASTEXITCODE = 1; return }
    [IO.Directory]::CreateDirectory($dist) | Out-Null
    Copy-Item -LiteralPath $env:TEST_PAYLOAD -Destination $dist -Recurse
    if ($env:TEST_CASE -eq 'collision') {
        [IO.Directory]::CreateDirectory($published) | Out-Null
        [IO.File]::WriteAllText((Join-Path $published 'release.json'), 'already published')
    }
    $global:LASTEXITCODE = 0
}
if ($env:TEST_CASE -like 'linked-*') {
    $outside = Join-Path $PWD 'outside'
    [IO.Directory]::CreateDirectory($outside) | Out-Null
    $link = Join-Path $PWD ('data/nextgen/' + $env:TEST_CASE.Substring(7))
    $kind = if ($IsWindows) { 'Junction' } else { 'SymbolicLink' }
    New-Item -ItemType $kind -Path $link -Target $outside | Out-Null
}
& ./scripts/build-runtime.ps1 -Activate:($env:TEST_CASE -in 'activate', 'failed-activation')
"""
    result = subprocess.run(
        [shutil.which("pwsh"), "-NoProfile", "-NonInteractive", "-Command", harness],
        env={
            **os.environ,
            "PATH": str(tmp_path),
            "TEST_CASE": scenario,
            "TEST_PAYLOAD": str(sample / "ForesightLab"),
            "TEST_PYTHON": sys.executable,
        },
        cwd=root,
        capture_output=True,
        timeout=30,
    )
    published = list((data / "releases").glob("*"))
    if scenario == "activate":
        assert result.returncode == 0, result.stderr
        assert len(published) == 1
        assert runtime.selected(data) == published[0] / EXE
        assert (data / "previous.version").read_bytes() == b"source\n"
        return
    assert pointers(data) == {"runtime.version": b"source\n"}
    if scenario == "ready":
        assert result.returncode == 0, result.stderr
        assert len(published) == 1
        version = published[0].name
        assert json.loads((published[0] / SIDECAR).read_bytes()) == manifest(version)
        assert runtime.executable(version, data=data) == published[0] / EXE
    else:
        assert result.returncode != 0, result.stdout
        if scenario == "collision":
            assert len(published) == 1
            assert (published[0] / "release.json").read_bytes() == b"already published"
            assert not (published[0] / "ForesightLab").exists()
        elif scenario == "failed-activation":
            assert len(published) == 1
            assert runtime.executable(published[0].name, data=data) == published[0] / EXE
        else:
            assert published == []
            if scenario.startswith("linked-"):
                assert list((root / "outside").iterdir()) == []
