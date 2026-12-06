#!/usr/bin/env python3
"""
Irodori-TTS Windows-native GPU eligibility check & standalone installer.

Installs Aratako/Irodori-TTS-Server into %LOCALAPPDATA%\\LocalTTSBridge\\irodori_server
without requiring WSL2, system Python, or Git:
  - Fetches standalone uv.exe (version & SHA256 pinned)
  - Fetches commit-pinned GitHub archive ZIPs for Irodori-TTS-Server and Irodori-TTS
  - Rewrites pyproject.toml to replace git+https://... with commit-pinned ZIP URL
  - Runs `uv sync --extra cu128` and generates a VRAM-appropriate .env
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

# Pinned versions / commits for reproducibility
UV_VERSION = "0.13.13"
UV_ZIP_URL = f"https://github.com/astral-sh/uv/releases/download/{UV_VERSION}/uv-x86_64-pc-windows-msvc.zip"
UV_ZIP_SHA256 = "B656D0FEE47BFAC6D2656743C74131B248AAADCFA7359FA0B0C05B07D8ED576A"

IRODORI_SERVER_COMMIT = "b3c34e13f1c5a0c064bb8922e040c32e26dc6d1d"
IRODORI_TTS_COMMIT = "f01c08cd40c0afa62a862439a5de12f6dcf62054"
DACVAE_COMMIT = "414c20785fc3a28373073ea8ef7a1316eeeaca6e"
SILENTCIPHER_COMMIT = "d46d7d0893a583d8968ab3a6626e2289faec9152"

IRODORI_SERVER_ZIP_URL = (
    f"https://github.com/Aratako/Irodori-TTS-Server/archive/{IRODORI_SERVER_COMMIT}.zip"
)
IRODORI_TTS_ZIP_URL = (
    f"https://github.com/Aratako/Irodori-TTS/archive/{IRODORI_TTS_COMMIT}.zip"
)
DACVAE_ZIP_URL = (
    f"https://github.com/facebookresearch/dacvae/archive/{DACVAE_COMMIT}.zip"
)
SILENTCIPHER_ZIP_URL = (
    f"https://github.com/SesameAILabs/silentcipher/archive/{SILENTCIPHER_COMMIT}.zip"
)

MIN_VRAM_MIB = 4096
LOW_VRAM_THRESHOLD_MIB = 7168  # < 7 GiB uses Small-MF + CPU codec profile
MIN_DRIVER_MAJOR = 570  # PyTorch cu128 requires NVIDIA driver 570+
MIN_FREE_DISK_GB = 10.0  # ~6 GB venv/PyTorch + ~3 GB HF model download margin


@dataclasses.dataclass
class GPUInfo:
    name: str
    vram_mib: int
    driver_version: str
    compute_cap: str

    @property
    def driver_major(self) -> int:
        m = re.match(r"(\d+)", self.driver_version.strip())
        return int(m.group(1)) if m else 0


@dataclasses.dataclass
class EligibilityResult:
    eligible: bool
    gpu: GPUInfo | None
    free_disk_gb: float
    profile: str  # "low_vram_4gb" | "standard" | "unsupported"
    reasons: list[str]
    recommendation: str


def get_irodori_install_dir() -> Path:
    """Return %LOCALAPPDATA%\\LocalTTSBridge\\irodori_server (or XDG equivalent)."""
    override = os.environ.get("LOCAL_TTS_BRIDGE_IRODORI_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            return Path(local_appdata) / "LocalTTSBridge" / "irodori_server"
        return Path.home() / "AppData" / "Local" / "LocalTTSBridge" / "irodori_server"
    return Path.home() / ".local" / "share" / "LocalTTSBridge" / "irodori_server"


def get_free_disk_gb(target_dir: Path) -> float:
    probe = target_dir
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    return round(usage.free / (1024**3), 2)


def query_nvidia_gpu() -> GPUInfo | None:
    """Query the primary NVIDIA GPU via nvidia-smi. Returns None if unavailable."""
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": 10,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,driver_version,compute_cap",
                "--format=csv,noheader",
            ],
            **kwargs,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None

    if proc.returncode != 0 or not proc.stdout.strip():
        return None

    return parse_nvidia_smi_csv(proc.stdout)


def parse_nvidia_smi_csv(stdout: str) -> GPUInfo | None:
    """Parse the first valid CSV line from nvidia-smi output."""
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        name = parts[0]
        m_vram = re.search(r"(\d+)", parts[1])
        if not m_vram:
            continue
        vram_mib = int(m_vram.group(1))
        driver_version = parts[2]
        compute_cap = parts[3]
        return GPUInfo(
            name=name,
            vram_mib=vram_mib,
            driver_version=driver_version,
            compute_cap=compute_cap,
        )
    return None


def check_irodori_eligibility(
    install_dir: Path | None = None,
    *,
    gpu_override: GPUInfo | None = None,
    use_gpu_override: bool = False,
    free_disk_gb_override: float | None = None,
) -> EligibilityResult:
    """Evaluate whether this Windows PC can run Windows-native Irodori-TTS (cu128)."""
    target_dir = install_dir if install_dir is not None else get_irodori_install_dir()
    gpu = gpu_override if use_gpu_override else query_nvidia_gpu()
    free_gb = free_disk_gb_override if free_disk_gb_override is not None else get_free_disk_gb(target_dir)

    reasons: list[str] = []
    if gpu is None:
        reasons.append("NVIDIA GPU（または nvidia-smi）が検出されませんでした。")
    else:
        if gpu.vram_mib < MIN_VRAM_MIB:
            reasons.append(
                f"GPU VRAM が不足しています（検出: {gpu.vram_mib} MiB / 必要: {MIN_VRAM_MIB} MiB 以上）。"
            )
        if gpu.driver_major < MIN_DRIVER_MAJOR:
            reasons.append(
                f"NVIDIA ドライバが古いため PyTorch cu128 を実行できません"
                f"（検出: {gpu.driver_version} / 必要: {MIN_DRIVER_MAJOR}.x 以降）。"
            )

    if free_gb < MIN_FREE_DISK_GB:
        reasons.append(
            f"インストール先ドライブの空き容量が不足しています"
            f"（空き: {free_gb:.1f} GB / 必要目安: {MIN_FREE_DISK_GB:.0f} GB 以上）。"
        )

    if reasons:
        return EligibilityResult(
            eligible=False,
            gpu=gpu,
            free_disk_gb=free_gb,
            profile="unsupported",
            reasons=reasons,
            recommendation=(
                "GPU 不要で動作する VOICEVOX バックエンド、または Google Colab（L4 / T4 GPU）の"
                "リモート URL 接続をご利用ください。"
            ),
        )

    assert gpu is not None
    if gpu.vram_mib < LOW_VRAM_THRESHOLD_MIB:
        profile = "low_vram_4gb"
        rec = (
            f"導入可能です（{gpu.name} / {gpu.vram_mib} MiB）。"
            "VRAM 4〜6GB クラス向けの省メモリ設定（Small-MF + CPU Codec）を自動適用します。"
        )
    else:
        profile = "standard"
        rec = f"導入可能です（{gpu.name} / {gpu.vram_mib} MiB）。標準 CUDA 設定を適用します。"

    return EligibilityResult(
        eligible=True,
        gpu=gpu,
        free_disk_gb=free_gb,
        profile=profile,
        reasons=[],
        recommendation=rec,
    )


def build_irodori_env_content(profile: str, port: int = 8088) -> str:
    """Generate .env content for Irodori-TTS-Server based on GPU VRAM profile."""
    if profile == "low_vram_4gb":
        return "\n".join(
            [
                "IRODORI_HOST=127.0.0.1",
                f"IRODORI_PORT={port}",
                "IRODORI_HF_CHECKPOINT=Aratako/Irodori-TTS-v4.1-Small-MF",
                "IRODORI_CODEC_REPO=Aratako/Semantic-DACVAE-Japanese-32dim",
                "IRODORI_MODEL_NAME=irodori-tts",
                "IRODORI_MODEL_DEVICE=cuda",
                "IRODORI_CODEC_DEVICE=cpu",
                "IRODORI_MODEL_PRECISION=bf16",
                "IRODORI_CODEC_PRECISION=fp32",
                "IRODORI_COMPILE_MODEL=false",
                "IRODORI_PRELOAD=false",
                "IRODORI_ALLOW_NO_REF_VOICE=true",
                "IRODORI_DEFAULT_RESPONSE_FORMAT=wav",
                "IRODORI_EMPTY_CACHE_INTERVAL=5",
                "",
            ]
        )
    return "\n".join(
        [
            "IRODORI_HOST=127.0.0.1",
            f"IRODORI_PORT={port}",
            "IRODORI_HF_CHECKPOINT=Aratako/Irodori-TTS-v4.1-Small-MF",
            "IRODORI_CODEC_REPO=Aratako/Semantic-DACVAE-Japanese-32dim",
            "IRODORI_MODEL_NAME=irodori-tts",
            "IRODORI_MODEL_DEVICE=cuda",
            "IRODORI_CODEC_DEVICE=cuda",
            "IRODORI_MODEL_PRECISION=bf16",
            "IRODORI_CODEC_PRECISION=fp32",
            "IRODORI_COMPILE_MODEL=false",
            "IRODORI_PRELOAD=false",
            "IRODORI_ALLOW_NO_REF_VOICE=true",
            "IRODORI_DEFAULT_RESPONSE_FORMAT=wav",
            "IRODORI_EMPTY_CACHE_INTERVAL=5",
            "",
        ]
    )


def patch_pyproject_for_no_git(pyproject_text: str) -> str:
    """Patch Irodori-TTS-Server pyproject.toml to resolve all deps without Git on Windows."""
    pattern = r'irodori-tts\s*@\s*git\+https://github\.com/Aratako/Irodori-TTS\.git(?:\@[0-9a-fA-F]+)?'
    new_text, count = re.subn(pattern, "irodori-tts", pyproject_text)
    if count == 0:
        raise RuntimeError("Could not find git+https Irodori-TTS dependency in pyproject.toml")

    # Inject local vendor path for irodori-tts and commit-pinned ZIP URL for dacvae
    sources_inject = (
        '[tool.uv.sources]\n'
        'irodori-tts = { path = "vendor/irodori_tts" }\n'
        f'dacvae = {{ url = "{DACVAE_ZIP_URL}" }}\n'
    )
    if "[tool.uv.sources]" in new_text:
        new_text = new_text.replace("[tool.uv.sources]", sources_inject.rstrip("\n"), 1)
    else:
        new_text = new_text.rstrip() + "\n\n" + sources_inject

    # Restrict resolution environment to win32 so Linux-only extras (rocm) are skipped
    if "[tool.uv]" in new_text:
        new_text = new_text.replace(
            "[tool.uv]",
            '[tool.uv]\nenvironments = ["sys_platform == \'win32\'"]',
            1,
        )
    else:
        new_text = new_text.rstrip() + '\n\n[tool.uv]\nenvironments = ["sys_platform == \'win32\'"]\n'

    return new_text


def patch_irodori_tts_pyproject_for_no_git(pyproject_text: str) -> str:
    """Patch vendored Irodori-TTS pyproject.toml to replace git deps with commit-pinned ZIP URLs."""
    pattern = r'silentcipher\s*@\s*git\+https://github\.com/SesameAILabs/silentcipher\.git(?:\@[0-9a-fA-F]+)?'
    replacement = f"silentcipher @ {SILENTCIPHER_ZIP_URL}"
    new_text, count = re.subn(pattern, replacement, pyproject_text)
    if count == 0:
        raise RuntimeError("Could not find git+https silentcipher dependency in Irodori-TTS pyproject.toml")
    # Also replace dacvae git source in vendored pyproject.toml so git.exe is never invoked
    dacvae_pattern = r'dacvae\s*=\s*\{\s*git\s*=\s*"https://github\.com/facebookresearch/dacvae(?:\.git)?"\s*\}'
    dacvae_replacement = f'dacvae = {{ url = "{DACVAE_ZIP_URL}" }}'
    new_text, _ = re.subn(dacvae_pattern, dacvae_replacement, new_text)
    return new_text


def probe_irodori_health(base_url: str = "http://127.0.0.1:8088", timeout: float = 2.0) -> dict[str, Any] | None:
    """Check Irodori-TTS-Server /health endpoint. Returns parsed JSON or None."""
    u = base_url.rstrip("/")
    if u.endswith("/v1/audio/speech"):
        u = u[: -len("/v1/audio/speech")]
    health_url = f"{u}/health"
    try:
        req = urllib.request.Request(health_url, headers={"User-Agent": "LocalTTSBridge/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        pass
    return None


IRODORI_VOICE_EXTENSIONS = {
    ".wav",
    ".flac",
    ".mp3",
    ".m4a",
    ".ogg",
    ".opus",
    ".aac",
    ".webm",
    ".pt",
    ".pth",
}

IRODORI_VOICE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
IRODORI_RESERVED_VOICE_IDS = {"none", "no_ref", "no-ref", "null", "text-only"}
_WIN_RESERVED_DEVICE_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def get_irodori_voices_dir(install_dir: Path | None = None) -> Path:
    """Return <install_dir>/server/voices directory path."""
    root = install_dir if install_dir is not None else get_irodori_install_dir()
    return root / "server" / "voices"


def validate_irodori_voice_name(name: str) -> str:
    """Validate and normalize an Irodori reference voice ID (matching upstream VoiceRegistry)."""
    cleaned = (name or "").strip()
    if not cleaned:
        raise ValueError("参照音声の名前を入力してください。")
    if IRODORI_VOICE_ID_PATTERN.fullmatch(cleaned) is None:
        raise ValueError(
            "名前に使えるのは半角英数字・アンダースコア（_）・ハイフン（-）のみです。"
        )
    low = cleaned.lower()
    if low in IRODORI_RESERVED_VOICE_IDS:
        raise ValueError(f"'{cleaned}' は予約名のため使用できません。別の名前を指定してください。")
    if low in _WIN_RESERVED_DEVICE_NAMES:
        raise ValueError(f"'{cleaned}' は Windows の予約名のため使用できません。")
    return cleaned


def irodori_voice_exists(name: str, *, install_dir: Path | None = None) -> bool:
    """Return True if a voice file with the given stem already exists in voices/."""
    vid = validate_irodori_voice_name(name)
    voices_dir = get_irodori_voices_dir(install_dir)
    if not voices_dir.is_dir():
        return False
    for entry in voices_dir.iterdir():
        if entry.is_file() and entry.stem.lower() == vid.lower() and entry.suffix.lower() in IRODORI_VOICE_EXTENSIONS:
            return True
    return (voices_dir / f"{vid}.wav").is_file()


def save_irodori_voice(
    name: str,
    wav_bytes: bytes,
    *,
    overwrite: bool = False,
    install_dir: Path | None = None,
) -> Path:
    """Save reference voice WAV bytes into <install_dir>/server/voices/<name>.wav."""
    vid = validate_irodori_voice_name(name)
    if not wav_bytes:
        raise ValueError("保存する音声データが空です。")
    voices_dir = get_irodori_voices_dir(install_dir)
    target = voices_dir / f"{vid}.wav"
    if not overwrite and irodori_voice_exists(vid, install_dir=install_dir):
        raise FileExistsError(f"参照音声 '{vid}' は既に存在します。")
    voices_dir.mkdir(parents=True, exist_ok=True)
    target.write_bytes(wav_bytes)
    return target


def list_irodori_voices(
    base_url: str = "http://127.0.0.1:8088",
    *,
    api_key: str = "",
    timeout: float = 1.5,
    install_dir: Path | None = None,
) -> tuple[list[str], str]:
    """Discover available Irodori reference voice IDs without ever starting the server.

    1. If Irodori-TTS-Server is already running, query GET /v1/audio/voices.
    2. Otherwise scan local <install_dir>/server/voices/ for audio/latent files.
    Always includes "none" first. Returns (voice_ids, source) where source is
    "api", "local", or "none_only".
    """
    u = base_url.rstrip("/")
    if u.endswith("/v1/audio/speech"):
        u = u[: -len("/v1/audio/speech")]
    voices_url = f"{u}/v1/audio/voices"

    headers = {"User-Agent": "LocalTTSBridge/1.0"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    try:
        req = urllib.request.Request(voices_url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8"))
                raw_items = payload.get("data", []) if isinstance(payload, dict) else []
                ids: list[str] = ["none"]
                for item in raw_items:
                    if isinstance(item, dict) and item.get("id"):
                        vid = str(item["id"]).strip()
                        if vid and vid not in ids:
                            ids.append(vid)
                return ids, "api"
    except Exception:
        pass

    root = install_dir if install_dir is not None else get_irodori_install_dir()
    voices_dir = root / "server" / "voices"
    found: list[str] = ["none"]
    if voices_dir.is_dir():
        for entry in sorted(voices_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file():
                continue
            name = entry.name
            if name.endswith(".speaker.safetensors"):
                vid = name[: -len(".speaker.safetensors")]
            elif entry.suffix.lower() in IRODORI_VOICE_EXTENSIONS:
                vid = entry.stem
            else:
                continue
            if vid and re.match(r"^[A-Za-z0-9_-]+$", vid) and vid not in found:
                found.append(vid)
        if len(found) > 1:
            return found, "local"

    return found, "none_only"


def find_irodori_install(install_dir: Path | None = None) -> tuple[Path, Path] | None:
    """Return (uv_exe, server_dir) if Windows-native Irodori-TTS-Server is installed."""
    root = install_dir if install_dir is not None else get_irodori_install_dir()
    uv_exe = root / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    server_dir = root / "server"
    venv_python = server_dir / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if uv_exe.is_file() and server_dir.is_dir() and venv_python.is_file():
        return uv_exe.resolve(), server_dir.resolve()
    return None


def resolve_venv_python(server_dir: Path) -> tuple[Path, dict[str, str]]:
    """Resolve the real Python executable behind a uv .venv without invoking uv trampoline.

    Reads .venv/pyvenv.cfg `home = ...` in read-only mode (never mutates pyvenv.cfg) and
    resolves junctions via os.readlink() first (safe even under EnforceRedirectionTrust = 1,
    where os.path.realpath() fails with WinError 448).
    Returns (python_exe, extra_env). Falls back to (.venv/Scripts/python.exe, {}) on any issue.
    """
    venv_dir = server_dir / ".venv"
    scripts_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    python_name = "python.exe" if os.name == "nt" else "python"
    venv_python = scripts_dir / python_name
    cfg_path = venv_dir / "pyvenv.cfg"

    try:
        if not cfg_path.is_file():
            return venv_python, {}

        home_val: str | None = None
        for line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^\s*home\s*=\s*(.+?)\s*$", line)
            if m:
                home_val = m.group(1).strip()
                break

        if not home_val:
            return venv_python, {}

        resolved_home = home_val
        try:
            link_target = os.readlink(home_val)
            if link_target.startswith("\\\\?\\"):
                link_target = link_target[4:]
            resolved_home = link_target
        except OSError:
            try:
                resolved_home = os.path.realpath(home_val)
            except OSError:
                resolved_home = home_val

        real_python = Path(resolved_home) / python_name
        if real_python.is_file():
            cur_path = os.environ.get("PATH", "")
            new_path = f"{scripts_dir}{os.pathsep}{cur_path}" if cur_path else str(scripts_dir)
            extra_env = {
                "__PYVENV_LAUNCHER__": str(venv_python),
                "VIRTUAL_ENV": str(venv_dir),
                "PATH": new_path,
            }
            return real_python, extra_env
    except Exception:
        pass

    return venv_python, {}


def cleanup_irodori_server(install_dir: Path | None = None) -> None:
    """Remove the managed irodori_server directory (used on cancel/failure or uninstall)."""
    root = install_dir if install_dir is not None else get_irodori_install_dir()
    if root.exists():
        shutil.rmtree(root, ignore_errors=True)


def _download_file(
    url: str,
    dest: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> str:
    """Download URL to dest and return uppercase SHA256 hex digest."""
    req = urllib.request.Request(url, headers={"User-Agent": "LocalTTSBridge/1.0"})
    h = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=60) as resp, dest.open("wb") as out:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("ユーザーによりキャンセルされました。")
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
            h.update(chunk)
    return h.hexdigest().upper()


def install_irodori_server(
    install_dir: Path | None = None,
    *,
    profile: str = "low_vram_4gb",
    port: int = 8088,
    on_log: Callable[[str], None] | None = None,
    on_stage: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[Path, Path]:
    """Download standalone uv.exe + commit-pinned Irodori-TTS-Server and run `uv sync --extra cu128`.

    Returns (uv_exe_path, server_dir_path).
    """
    def _log(msg: str) -> None:
        if on_log is not None:
            on_log(msg)
        else:
            print(msg, flush=True)

    def _stage(name: str) -> None:
        if on_stage is not None:
            on_stage(name)

    def _check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("ユーザーによりキャンセルされました。")

    root = install_dir if install_dir is not None else get_irodori_install_dir()
    bin_dir = root / "bin"
    server_dir = root / "server"
    uv_exe = bin_dir / ("uv.exe" if os.name == "nt" else "uv")

    root.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="localtts_irodori_") as tmp_str:
        tmp_dir = Path(tmp_str)

        # Stage 1: Fetch & verify standalone uv.exe
        _check_cancel()
        _stage("1/4 uv.exe を取得中...")
        if not uv_exe.is_file():
            uv_zip = tmp_dir / "uv.zip"
            _log(f"[irodori-setup] Downloading uv {UV_VERSION} from {UV_ZIP_URL} ...")
            actual_sha = _download_file(UV_ZIP_URL, uv_zip, cancel_event=cancel_event)
            if actual_sha != UV_ZIP_SHA256:
                raise RuntimeError(
                    f"uv.zip SHA256 mismatch: expected={UV_ZIP_SHA256} actual={actual_sha}"
                )
            _log(f"[irodori-setup] uv.zip SHA256 verified: {actual_sha}")
            with zipfile.ZipFile(uv_zip, "r") as zf:
                zf.extractall(tmp_dir / "uv_extract")
            found_uv = next((tmp_dir / "uv_extract").rglob("uv.exe"), None)
            if found_uv is None:
                raise RuntimeError("uv.exe not found inside uv archive")
            shutil.copy2(found_uv, uv_exe)
            _log(f"[irodori-setup] Installed uv.exe: {uv_exe}")
        else:
            _log(f"[irodori-setup] Reusing existing uv.exe: {uv_exe}")

        # Stage 2: Fetch commit-pinned Irodori-TTS-Server archive
        _check_cancel()
        _stage("2/4 Irodori-TTS-Server を取得中...")
        srv_zip = tmp_dir / "irodori_server.zip"
        _log(f"[irodori-setup] Downloading Irodori-TTS-Server ({IRODORI_SERVER_COMMIT[:10]}) ...")
        _download_file(IRODORI_SERVER_ZIP_URL, srv_zip, cancel_event=cancel_event)

        extract_root = tmp_dir / "srv_extract"
        with zipfile.ZipFile(srv_zip, "r") as zf:
            zf.extractall(extract_root)
        subdirs = [d for d in extract_root.iterdir() if d.is_dir()]
        if not subdirs:
            raise RuntimeError("Unexpected Irodori-TTS-Server archive structure")
        extracted_srv = subdirs[0]

        # Preserve existing voices/ and .env if re-installing
        existing_voices = server_dir / "voices"
        voices_backup = tmp_dir / "voices_backup"
        if existing_voices.is_dir():
            shutil.copytree(existing_voices, voices_backup)
        existing_env = server_dir / ".env"
        env_backup = existing_env.read_text(encoding="utf-8") if existing_env.is_file() else None

        if server_dir.exists():
            shutil.rmtree(server_dir)
        shutil.copytree(extracted_srv, server_dir)

        if voices_backup.is_dir():
            shutil.copytree(voices_backup, server_dir / "voices", dirs_exist_ok=True)
        else:
            (server_dir / "voices").mkdir(parents=True, exist_ok=True)

        # Also fetch & vendor commit-pinned Irodori-TTS so transitive git deps can be patched
        _check_cancel()
        tts_zip = tmp_dir / "irodori_tts.zip"
        _log(f"[irodori-setup] Downloading Irodori-TTS ({IRODORI_TTS_COMMIT[:10]}) ...")
        _download_file(IRODORI_TTS_ZIP_URL, tts_zip, cancel_event=cancel_event)
        tts_extract = tmp_dir / "tts_extract"
        with zipfile.ZipFile(tts_zip, "r") as zf:
            zf.extractall(tts_extract)
        tts_subdirs = [d for d in tts_extract.iterdir() if d.is_dir()]
        if not tts_subdirs:
            raise RuntimeError("Unexpected Irodori-TTS archive structure")
        vendor_tts_dir = server_dir / "vendor" / "irodori_tts"
        vendor_tts_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(tts_subdirs[0], vendor_tts_dir)

        # Stage 3: Patch pyproject.toml (no-git ZIP URLs) and write .env
        _check_cancel()
        _stage("3/4 設定ファイルを準備中...")
        tts_pyproject_path = vendor_tts_dir / "pyproject.toml"
        tts_patched = patch_irodori_tts_pyproject_for_no_git(
            tts_pyproject_path.read_text(encoding="utf-8")
        )
        tts_pyproject_path.write_text(tts_patched, encoding="utf-8")

        pyproject_path = server_dir / "pyproject.toml"
        patched = patch_pyproject_for_no_git(pyproject_path.read_text(encoding="utf-8"))
        pyproject_path.write_text(patched, encoding="utf-8")
        # Remove uv.lock so uv resolves cleanly with the patched ZIP URLs
        uv_lock = server_dir / "uv.lock"
        if uv_lock.is_file():
            uv_lock.unlink()
        _log(
            f"[irodori-setup] Patched pyproject.toml (no-git: Irodori-TTS={IRODORI_TTS_COMMIT[:10]}, "
            f"dacvae={DACVAE_COMMIT[:10]}, silentcipher={SILENTCIPHER_COMMIT[:10]})"
        )

        env_path = server_dir / ".env"
        if env_backup is not None:
            env_path.write_text(env_backup, encoding="utf-8")
            _log(f"[irodori-setup] Preserved existing .env: {env_path}")
        else:
            env_path.write_text(build_irodori_env_content(profile, port=port), encoding="utf-8")
            _log(f"[irodori-setup] Generated .env (profile={profile}): {env_path}")

        # Stage 4: Run `uv sync --extra cu128 --no-dev`
        _check_cancel()
        _stage("4/4 PyTorch (CUDA 12.8) と依存関係をインストール中（約 6GB・数分かかります）...")
        cmd = [str(uv_exe), "sync", "--python", "3.10", "--extra", "cu128", "--no-dev"]
        _log(f"[irodori-setup] Running: {' '.join(cmd)}")

        kwargs: dict[str, Any] = {
            "cwd": str(server_dir),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        t0 = time.monotonic()
        proc = subprocess.Popen(cmd, **kwargs)
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                if cancel_event is not None and cancel_event.is_set():
                    proc.terminate()
                    raise InterruptedError("ユーザーによりキャンセルされました。")
                s = line.rstrip()
                if s:
                    _log(s)
            rc = proc.wait()
        finally:
            if proc.poll() is None:
                proc.kill()

        if rc != 0:
            raise RuntimeError(f"uv sync failed with exit code {rc}")
        elapsed = time.monotonic() - t0
        _log(f"[irodori-setup] uv sync completed in {elapsed:.1f}s")

    return uv_exe.resolve(), server_dir.resolve()
