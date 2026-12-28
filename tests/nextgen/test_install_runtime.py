"""All downloads are in-memory fixtures. Every install/check uses an isolated tmp_path."""

import ast
import hashlib
import io
import stat
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest

from scripts import install_runtime as rt

PG = {
    "bin/pg_ctl.exe": b"ctl",
    "bin/postgres.exe": b"pg",
    "bin/initdb.exe": b"init",
    "lib/plpgsql.dll": b"pl",
    "share/postgres.bki": b"catalog",
}
CPU = {"llama-server.exe": b"cpu", "llama.dll": b"cpu-lib"}
VULKAN = {"llama-server.exe": b"gpu", "llama.dll": b"gpu-lib", "ggml-vulkan.dll": b"vk"}


def archive(files):
    buf = io.BytesIO()
    with ZipFile(buf, "w", ZIP_DEFLATED) as bundle:
        for name, data in files.items():
            bundle.writestr(name, data)
    return buf.getvalue()


def pin(monkeypatch, name, payload, files=None):
    digest = hashlib.sha256()
    for path, data in sorted((files or {}).items()):
        digest.update(path.encode() + b"\0" + hashlib.sha256(data).digest())
    package = replace(
        rt.PACKAGES[name],
        size=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
        tree=digest.hexdigest() if files else "",
    )
    monkeypatch.setitem(rt.PACKAGES, name, package)
    return package


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    if rt.sysconfig.get_platform() != "win-amd64":
        monkeypatch.setattr(rt.sysconfig, "get_platform", lambda: "win-amd64")
    monkeypatch.setattr(
        rt.urllib.request, "build_opener", lambda *_: pytest.fail("unexpected network")
    )


@pytest.fixture
def packages(monkeypatch):
    files = {f"pgsql/{name}": data for name, data in PG.items()}
    files["pgsql/pgAdmin 4/unrelated.exe"] = b"do not install"
    files["pgsql/doc/readme"] = b"do not install"
    data = {
        "postgres": archive(files),
        "llama-cpu": archive(CPU),
        "llama-vulkan": archive(VULKAN),
        "model": b"GGUF-test-model",
    }
    for name, members in zip(data, [PG, CPU, VULKAN, None], strict=True):
        pin(monkeypatch, name, data[name], members)
    return data


@pytest.fixture
def remote(packages, monkeypatch):
    calls = []

    def request(url, *, timeout):
        assert timeout > 0
        name = next(key for key, package in rt.PACKAGES.items() if package.url == url)
        calls.append(name)
        data = packages[name]
        if isinstance(data, Exception):
            raise data
        return io.BytesIO(data)

    monkeypatch.setattr(rt.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=request))
    return calls


@pytest.fixture
def runtime(tmp_path):
    return tmp_path / "测试 home" / "runtime"


def run(runtime, *args):
    return rt.main(["--home", str(runtime.parent), *args])


def test_pins_match_local_runtime_and_release_names():
    # Reading source constants avoids importing application settings or constructing Config.
    source = Path(__file__).resolve().parents[2] / "src/predictor/nextgen/local.py"
    constants = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in ast.parse(source.read_text(encoding="utf-8")).body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in ("MODEL", "MODEL_SHA")
    }
    model = rt.PACKAGES["model"]
    assert model.target == model.filename == constants["MODEL"] + ".gguf"
    assert model.sha256 == constants["MODEL_SHA"]
    assert "/resolve/e87f176479d0855a907a41277aca2f8ee7a09523/" in model.url
    assert rt.PACKAGES["postgres"].filename == "postgresql-18.7-4-windows-x64-binaries.zip"
    for variant in ("cpu", "vulkan"):
        package = rt.PACKAGES["llama-" + variant]
        assert package.url.endswith(f"/b13729/llama-b13729-bin-win-{variant}-x64.zip")
    assert rt.PACKAGES["llama-cpu"].sha256 == (
        "3b6294cce190079e62d8d331557991d0ce88108451f1d34b4b187679eb6e1f4a"
    )
    docs = (source.parents[3] / "docs/runtime-v2.md").read_text(encoding="utf-8")
    for package in rt.PACKAGES.values():
        assert package.filename in docs
        assert package.sha256 in docs
        assert package.url.startswith("https://")


@pytest.mark.parametrize(
    "args",
    [
        ["--install"],
        ["--install", "--download"],
        ["--download", "--model"],
        ["--install", "--check", "--model"],
        ["--check-downloads", "--download"],
        ["--install", "--all", "--source-dir", "unused", "--download"],
        ["--check", "--source-dir", "unused"],
        ["--install", "--model", "--down"],
    ],
)
def test_cli_requires_explicit_consent(runtime, args):
    with pytest.raises(SystemExit) as exc:
        run(runtime, *args)
    assert exc.value.code == 2
    assert not runtime.parent.exists()


def test_checks_are_read_only_and_install_defaults_to_offline(runtime):
    assert run(runtime) == 1
    assert run(runtime, "--check-downloads") == 1
    assert not runtime.parent.exists()
    assert run(runtime, "--install", "--postgres") == 1
    assert not list(runtime.iterdir())


def test_unsupported_host_can_verify_but_never_install(runtime, packages, monkeypatch):
    monkeypatch.setattr(rt.sysconfig, "get_platform", lambda: "linux-x86_64")
    runtime.mkdir(parents=True)
    (runtime / rt.MODEL).write_bytes(packages["model"])
    assert run(runtime, "--check", "--model") == 0
    assert run(runtime, "--install", "--download", "--postgres") == 1
    assert list(runtime.iterdir()) == [runtime / rt.MODEL]


def test_redirect_cannot_downgrade_to_http():
    with pytest.raises(ValueError, match="HTTPS"):
        rt._HTTPSOnly().redirect_request(None, None, 302, "", {}, "http://example.invalid/file")


def test_install_all_is_reproducible_and_idempotent(runtime, packages, remote):
    runtime.mkdir(parents=True)
    ledger = runtime.parent / "ledger.sqlite3"
    ledger.write_bytes(b"untouched")
    extra = runtime / "keep.txt"
    extra.write_bytes(b"mine")
    assert run(runtime, "--install", "--download", "--all") == 0
    assert remote == list(packages)
    assert {p.name for p in (runtime / "pgsql").iterdir()} == {"bin", "lib", "share"}
    assert (runtime / "pgsql/bin/pg_ctl.exe").read_bytes() == b"ctl"
    assert (runtime / "llama/llama-server.exe").read_bytes() == b"gpu"
    assert (runtime / "llama-cpu/llama-server.exe").read_bytes() == b"cpu"
    assert (runtime / rt.MODEL).read_bytes() == packages["model"]
    assert run(runtime) == run(runtime, "--check-downloads") == 0
    before = {p: p.stat().st_mtime_ns for p in runtime.rglob("*")}
    assert run(runtime, "--install", "--download", "--all") == 0
    assert before == {p: p.stat().st_mtime_ns for p in runtime.rglob("*")}
    assert remote == list(packages)
    assert ledger.read_bytes() == b"untouched"
    assert extra.read_bytes() == b"mine"


@pytest.mark.parametrize("code", [5, 32, 33])
@pytest.mark.parametrize("after", ["released", "occupied", "changed", "permanent"])
def test_runtime_rename_rechecks_staged_contents_and_destination(
    runtime, remote, monkeypatch, code, after
):
    target = runtime / "pgsql"
    rename = Path.rename
    attempts = []

    def busy(path, dest):
        if dest == target:
            attempts.append(path)
            if len(attempts) == 1 or after == "permanent":
                if after == "occupied":
                    target.mkdir()
                    (target / "other").write_bytes(b"not ours")
                if after == "changed":
                    (path / "bin/pg_ctl.exe").write_bytes(b"no longer validated")
                error = PermissionError("Windows sharing conflict")
                error.winerror = code
                raise error
        return rename(path, dest)

    monkeypatch.setattr(Path, "rename", busy)
    rc = run(runtime, "--install", "--download", "--postgres")
    assert remote == ["postgres"]
    if after == "released":
        assert rc == 0 and len(attempts) == 2
        assert (target / "bin/pg_ctl.exe").read_bytes() == b"ctl"
    else:
        assert rc == 1
        if after == "occupied":
            assert (target / "other").read_bytes() == b"not ours"
            assert len(attempts) == 1
        else:
            assert not target.exists()
            assert len(attempts) == (6 if after == "permanent" else 1)


def test_cpu_only_needs_one_download_and_both_entry_points(runtime, remote):
    assert run(runtime, "--install", "--download", "--llama-cpu") == 0
    assert remote == ["llama-cpu"]
    for folder in ("llama", "llama-cpu"):
        assert (runtime / folder / "llama-server.exe").read_bytes() == b"cpu"
    assert run(runtime, "--check", "--llama-cpu") == 0
    assert run(runtime, "--install", "--download", "--llama-vulkan") == 1
    assert remote == ["llama-cpu"]
    assert (runtime / "llama/llama-server.exe").read_bytes() == b"cpu"


def test_cpu_can_be_added_without_replacing_vulkan(runtime, remote):
    assert run(runtime, "--install", "--download", "--llama-vulkan") == 0
    assert run(runtime, "--install", "--download", "--llama-cpu") == 0
    assert remote == ["llama-vulkan", "llama-cpu"]
    assert run(runtime, "--check", "--llama-cpu") == 0
    assert (runtime / "llama/llama-server.exe").read_bytes() == b"gpu"
    assert not (runtime / rt.MODEL).exists()


def test_missing_primary_recovers_from_verified_cpu_without_a_zip(runtime, packages):
    cpu = runtime / "llama-cpu"
    cpu.mkdir(parents=True)
    for name, data in CPU.items():
        (cpu / name).write_bytes(data)
    assert run(runtime, "--check", "--llama-cpu") == 1
    assert run(runtime, "--install", "--llama-cpu") == 0
    assert run(runtime, "--check", "--llama-cpu") == 0
    assert (runtime / "llama/llama.dll").read_bytes() == CPU["llama.dll"]


def test_offline_bundle_with_legacy_postgres_name(runtime, packages, tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    for key, data in packages.items():
        name = "postgres-18.7.zip" if key == "postgres" else rt.PACKAGES[key].filename
        (cache / name).write_bytes(data)
    options = ["--source-dir", str(cache), "--all"]
    assert run(runtime, "--check-downloads", *options) == 0
    assert not runtime.exists()
    assert run(runtime, "--install", *options) == 0
    assert run(runtime, "--check") == 0
    assert not list(runtime.glob("*.zip"))
    assert run(runtime, "--check-downloads", *options) == 0


def test_checks_distinguish_corrupt_cache_and_tampered_install(runtime, remote, packages):
    assert run(runtime, "--install", "--postgres", "--download") == 0
    cache = runtime / rt.PACKAGES["postgres"].filename
    cache.write_bytes(b"x" * len(packages["postgres"]))
    assert run(runtime, "--check-downloads", "--postgres") == 1
    assert run(runtime, "--check", "--postgres") == 0
    cache.write_bytes(packages["postgres"])
    library = runtime / "pgsql/lib/plpgsql.dll"
    library.write_bytes(b"zz")
    assert run(runtime, "--check-downloads", "--postgres") == 0
    assert run(runtime, "--check", "--postgres") == 1
    assert run(runtime, "--install", "--download", "--postgres", "--model") == 1
    assert remote == ["postgres"]
    assert library.read_bytes() == b"zz"
    library.unlink()
    assert run(runtime, "--check", "--postgres") == 1


def test_unverified_existing_files_are_never_replaced(runtime, packages, remote):
    runtime.mkdir(parents=True)
    cache = runtime / rt.PACKAGES["postgres"].filename
    cache.write_bytes(b"damaged cache")
    model = runtime / rt.MODEL
    model.write_bytes(b"?" * len(packages["model"]))
    for name in ("--postgres", "--model"):
        assert run(runtime, "--install", "--download", name) == 1
    assert not remote
    assert cache.read_bytes() == b"damaged cache"
    assert model.read_bytes() == b"?" * len(packages["model"])
    assert set(runtime.iterdir()) == {cache, model}


@pytest.mark.parametrize("failure", ["truncated", "overlong", "mismatch", "timeout"])
def test_late_download_failure_publishes_nothing(runtime, packages, remote, failure, capsys):
    payload = packages["model"]
    packages["model"] = {
        "truncated": payload[:-1],
        "overlong": payload + b"!",
        "mismatch": b"?" * len(payload),
        "timeout": TimeoutError("sensitive-redirect-data"),
    }[failure]
    assert run(runtime, "--install", "--postgres", "--model", "--download") == 1
    assert remote == ["postgres", "model"]
    assert "sensitive-redirect-data" not in capsys.readouterr().err
    assert not list(runtime.iterdir())


def test_digest_precedes_zip_parser(runtime, packages, remote, monkeypatch):
    packages["llama-cpu"] = b"x" * len(packages["llama-cpu"])
    monkeypatch.setattr(rt, "ZipFile", lambda *_: pytest.fail("opened unverified ZIP"))
    assert run(runtime, "--install", "--download", "--llama-cpu") == 1
    assert not list(runtime.iterdir())


def test_zip_verification_and_unpacking_use_one_open_file(runtime, packages, monkeypatch):
    runtime.mkdir(parents=True)
    source = runtime / rt.PACKAGES["postgres"].filename
    source.write_bytes(packages["postgres"])
    original = hashlib.file_digest
    checked = []

    def observe(stream, algorithm):
        digest = original(stream, algorithm)
        if digest.hexdigest() == rt.PACKAGES["postgres"].sha256:
            checked.append(stream)
        return digest

    def open_verified(stream):
        assert checked == [stream]
        return ZipFile(stream)

    monkeypatch.setattr(hashlib, "file_digest", observe)
    monkeypatch.setattr(rt, "ZipFile", open_verified)
    assert run(runtime, "--install", "--postgres") == 0
    assert len(checked) == 1 and checked[0].closed
    assert (runtime / "pgsql/bin/postgres.exe").read_bytes() == b"pg"


@pytest.mark.parametrize(
    "bad_entry",
    [
        "../outside",
        r"..\outside",
        "C:/escape",
        "/absolute",
        "llama.dll:stream",
        "NUL.txt",
        "foo.",
        "LLAMA.DLL",
        "subdir/unexpected.dll",
        "symlink",
    ],
)
def test_invalid_zip_member_fails_even_with_matching_package_hash(
    runtime, packages, monkeypatch, bad_entry
):
    if bad_entry == "symlink":
        bad_entry = ZipInfo("link")
        bad_entry.create_system = 3
        bad_entry.external_attr = (stat.S_IFLNK | 0o777) << 16
    payload = archive({**CPU, bad_entry: b"outside"})
    package = pin(monkeypatch, "llama-cpu", payload, CPU)
    runtime.mkdir(parents=True)
    cache = runtime / package.filename
    cache.write_bytes(payload)
    assert run(runtime, "--install", "--llama-cpu") == 1
    assert list(runtime.iterdir()) == [cache]
    assert not (runtime.parent / "outside").exists()


@pytest.mark.parametrize("payload", [b"not a zip", archive({"llama-server.exe": b"cpu"})])
def test_invalid_or_incomplete_archive_never_publishes(runtime, monkeypatch, payload):
    package = pin(monkeypatch, "llama-cpu", payload, CPU)
    runtime.mkdir(parents=True)
    cache = runtime / package.filename
    cache.write_bytes(payload)
    assert run(runtime, "--check-downloads", "--llama-cpu") == 1
    assert run(runtime, "--install", "--llama-cpu") == 1
    assert list(runtime.iterdir()) == [cache]


def test_second_installer_cannot_clean_first_installers_stage(runtime, remote):
    stage = runtime / ".install-runtime.tmp"
    stage.mkdir(parents=True)
    partial = stage / "partial"
    partial.write_bytes(b"another run")
    assert run(runtime, "--install", "--download", "--model") == 1
    assert not remote
    assert partial.read_bytes() == b"another run"


@pytest.mark.parametrize("interference", ["locked", "concurrent", "modified", "replaced"])
def test_publish_failure_rolls_back_only_this_runs_intact_additions(
    runtime, packages, remote, monkeypatch, interference, capsys
):
    runtime.mkdir(parents=True)
    cache = runtime / rt.PACKAGES["postgres"].filename
    cache.write_bytes(packages["postgres"])
    original = Path.rename
    last = runtime / rt.MODEL
    modified = runtime / "pgsql/bin/pg_ctl.exe"

    def interrupt(source, target):
        if target == last:
            assert modified.read_bytes() == b"ctl"
            if interference == "concurrent":
                last.write_bytes(b"created by someone else")
                if rt.os.name != "nt":
                    raise FileExistsError()
                return original(source, target)
            if interference == "modified":
                modified.write_bytes(b"changed by someone else")
            if interference == "replaced":
                previous = runtime.parent / "previous"
                original(runtime / "pgsql", previous)
                rt.shutil.copytree(previous, runtime / "pgsql")
            raise PermissionError("locked")
        return original(source, target)

    monkeypatch.setattr(Path, "rename", interrupt)
    assert run(runtime, "--install", "--all", "--download") == 1
    kept = {cache}
    if interference in ("modified", "replaced"):
        assert "回滚不完整" in capsys.readouterr().err
        expected = b"changed by someone else" if interference == "modified" else b"ctl"
        assert modified.read_bytes() == expected
        kept.add(runtime / "pgsql")
    if interference == "concurrent":
        assert last.read_bytes() == b"created by someone else"
        kept.add(last)
    assert set(runtime.iterdir()) == kept
    assert cache.read_bytes() == packages["postgres"]


def test_reject_reserved_or_redirected_root(runtime, remote, monkeypatch):
    assert run(runtime.parent / "private/runtime", "--install", "--model", "--download") == 1
    runtime.mkdir(parents=True)
    original = Path.lstat

    def junction(path):
        if path == runtime:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        return original(path)

    monkeypatch.setattr(Path, "lstat", junction)
    assert run(runtime, "--install", "--download", "--all") == 1
    assert not remote
    assert not list(runtime.iterdir())
