"""Start the optional, authenticated, loopback-only inference runtime. Never use a remote fallback."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import time
from pathlib import Path
from stat import S_ISREG

import httpx

from predictor.ops.lock import wait_acquire

from .common import Config, atomic, write_json

MODEL = "Qwen3.5-4B-Q4_K_M"
MODEL_SHA = "00fe7986ff5f6b463e62455821146049db6f9313603938a70800d1fb69ef11a4"
ENDPOINT = "http://127.0.0.1:58766/v1"


class LowMemory(RuntimeError):
    """Safe to defer a local request without sending it to any model."""


def key_path(config: Config) -> Path:
    return (config.local_home or config.home).resolve() / "private" / "llama.key"


def selected(config: Config) -> bool:
    return config.provider == "local" or (config.provider == "auto" and key_path(config).is_file())


def headers(config: Config) -> dict:
    try:
        token = key_path(config).read_text(encoding="ascii").strip()
    except OSError:
        raise RuntimeError("Local inference is not installed") from None
    if len(token) < 32:
        raise RuntimeError("Invalid local model credentials")
    return {"Authorization": "Bearer " + token}


def ready(config: Config) -> bool:
    try:
        with httpx.Client(timeout=3, trust_env=False) as c:
            r = c.get(ENDPOINT + "/models", headers=headers(config))
            return r.status_code == 200 and MODEL in [x["id"] for x in r.json()["data"]]
    except (httpx.HTTPError, KeyError, TypeError, ValueError, OSError):
        return False


def commit_mib() -> int | None:
    """Available commit, not just free physical memory, limits Windows Vulkan allocations."""
    if os.name != "nt":
        return None
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
            (n, ctypes.c_uint64) for n in ("total", "free", "page", "available", "v", "vf", "e")
        ]

    s = Status()
    s.size = ctypes.sizeof(s)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s)):
        return None
    return s.available // (1024 * 1024)


def _identity(model: Path) -> dict:
    info = model.lstat()
    if not S_ISREG(info.st_mode) or model.is_symlink():
        raise RuntimeError("本地模型不是常规文件")
    return dict(
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        ctime_ns=info.st_ctime_ns,
        device=info.st_dev,
        inode=info.st_ino,
    )


def _measured(config: Config) -> bool:
    home = (config.local_home or config.home).resolve()
    try:
        data = json.loads((home / "private" / "model-identity.json").read_bytes())
        return data == dict(sha256=MODEL_SHA, file=_identity(home / "runtime" / (MODEL + ".gguf")))
    except (ValueError, OSError, RecursionError):
        return False


def _measure(model: Path, private: Path) -> None:
    """Measure every cold launch. Warm requests reuse the receipt only for the same file."""
    before = _identity(model)
    with model.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    if digest != MODEL_SHA or before != _identity(model):
        raise RuntimeError("incorrect model checksum")
    write_json(private / "model-identity.json", dict(file=before, sha256=digest))


def ensure(config: Config, *, init=False, cpu=False) -> None:
    if not init and ready(config) and _measured(config):
        return
    with wait_acquire(
        key_path(config).parent / "model.lock",
        timeout_seconds=80,
        poll_seconds=0.7,
        caller="private model",
    ):
        _start(config, init=init, cpu=cpu)


def _start(config: Config, *, init=False, cpu=False) -> None:
    """Recover on demand. One process binds the port, others just observe its readiness."""
    home = (config.local_home or config.home).resolve()
    runtime = home / "runtime"
    key = key_path(config)
    model = runtime / (MODEL + ".gguf")
    binary = runtime / "llama" / ("llama-server.exe" if os.name == "nt" else "llama-server")
    if init:
        key.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _measure(model, key.parent)
        if not key.exists():
            with os.fdopen(
                os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="ascii"
            ) as file:
                file.write(secrets.token_hex(32) + "\n")
    if not key.is_file():
        raise RuntimeError("Use the private model installer first.")
    if ready(config):
        if not _measured(config):
            _measure(model, key.parent)
        return
    if not model.is_file() or not binary.is_file():
        raise RuntimeError("Local model or llama-server missing")
    available = commit_mib()
    if available is not None and available < 1750:
        raise LowMemory("Windows 可提交内存不足，暂缓本地推理，稍后重试")
    if not init:
        _measure(model, key.parent)
    cpu = cpu or (available is not None and available < 8192) or (key.parent / "cpu-only").exists()
    if cpu and (runtime / "llama-cpu" / binary.name).is_file():
        binary = runtime / "llama-cpu" / binary.name
    args = [
        str(binary),
        "-m",
        str(model),
        "--alias",
        MODEL,
        "--host",
        "127.0.0.1",
        "--port",
        "58766",
        "--api-key-file",
        str(key),
        "--no-webui",
        "--jinja",
        "--reasoning",
        "off",
        "--no-mmproj",
        "--no-cache-prompt",
        "--no-cache-idle-slots",
        "--sleep-idle-seconds",
        "90",
        "--ctx-size",
        "12288",
        "--parallel",
        "1",
        "--threads",
        "6",
        "--threads-http",
        "3",
        "--ubatch-size",
        "64",
        "--batch-size",
        "256",
        "--cache-ram",
        "0",
        "--cache-type-k",
        "q8_0",
        "--cache-type-v",
        "q8_0",
        "--flash-attn",
        "on",
        "--gpu-layers",
        "0" if cpu else "auto",
        "--no-warmup",
        "--timeout",
        "150",
    ]
    flags = (
        (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
        if os.name == "nt"
        else 0
    )
    if cpu:
        args.extend(["--device", "none", "--no-op-offload"])
        # Windows charges an extra private allocation for repacked CPU weights.
        # A sleeping server may need to reload while the host is under pressure.
        # Keep the model, context, cache precision and sampling contract unchanged.
        if available is not None and available < 6144:
            args.extend(["--no-repack", "--load-mode", "mmap"])
    # The server receives no provider keys or database passwords.
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "SYSTEMROOT",
            "WINDIR",
            "PATH",
            "PATHEXT",
            "TEMP",
            "TMP",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "HOME",
            "LD_LIBRARY_PATH",
            "XDG_RUNTIME_DIR",
            "PROGRAMDATA",
            "COMSPEC",
        }
    }
    with (key.parent / "llama.log").open("ab") as log:
        process = subprocess.Popen(
            args,
            cwd=runtime,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            env=env,
            creationflags=flags,
            start_new_session=os.name != "nt",
        )
    for _ in range(90):
        if ready(config):
            if not _measured(config):
                raise RuntimeError("本机推理启动期间模型文件发生变化")
            if process.poll() is None:
                atomic(key.parent / "llama.pid", str(process.pid).encode())
            return
        if process.poll() is not None:
            if not cpu:
                return _start(config, cpu=True)
            break
        time.sleep(0.7)
    raise RuntimeError("Local inference startup failed; see private/llama.log")


def pi_env(config: Config) -> dict:
    """Use a project-specific pi profile, leaving the user's existing provider profiles untouched."""
    ensure(config)
    profile = key_path(config).parent / "pi"
    profile.mkdir(parents=True, exist_ok=True)
    provider = {
        "baseUrl": ENDPOINT,
        "api": "openai-completions",
        "apiKey": "$FORESIGHT_LOCAL_KEY",
        "models": [
            {
                "id": MODEL,
                "name": "Foresight · " + MODEL,
                "reasoning": False,
                "input": ["text"],
                "contextWindow": 12288,
                "maxTokens": 2048,
                "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                "compat": {"supportsDeveloperRole": False, "supportsStore": False},
            }
        ],
    }
    write_json(profile / "models.json", {"providers": {"foresight-local": provider}})
    write_json(
        profile / "settings.json",
        {
            "defaultProvider": "foresight-local",
            "defaultModel": MODEL,
            "defaultThinkingLevel": "off",
            "enableSkillCommands": False,
        },
    )
    return {
        **os.environ,
        "FORESIGHT_CODING_AGENT_DIR": str(profile),
        "FORESIGHT_LOCAL_KEY": key_path(config).read_text(encoding="ascii").strip(),
    }
