#!/usr/bin/env python3
"""
LocalTTSBridge: Local common TTS bridge HTTP server.

Accepts UTF-8 text (text/plain or JSON {"text": "...", "speaker": ...})
at POST /tts and returns an MP3 audio stream (16 kHz, mono, 64 kbps by default)
for embedded gadgets, desktop apps, and scripts.

Backends:
  - irodori       : Local or remote Irodori-TTS-Server (default http://127.0.0.1:8088)
  - voicevox      : Local VOICEVOX engine (default http://127.0.0.1:50021)
  - openai_compat : Generic OpenAI-compatible TTS API
"""

from __future__ import annotations

import argparse
import array
import heapq
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from text_normalizer import TextNormalizer


APP_VERSION = "0.3.1"
APP_NAME = "LocalTTSBridge"

PRIORITY_RANK: dict[str, int] = {
    "reply": 0,
    "notice": 1,
    "monologue": 2,
}
DEFAULT_MONOLOGUE_MAX_WAIT_SEC = 30.0
MAX_MONOLOGUE_WAIT_CAP_SEC = 60.0
DEFAULT_PRIORITY_MAX_WAIT_SEC = 120.0
MAX_PRIORITY_WAIT_CAP_SEC = 300.0
DEFAULT_SYNTH_QUEUE_MAX_SIZE = 32
DEFAULT_PLAYBACK_LEASE_SEC = 15.0
MIN_PLAYBACK_LEASE_SEC = 1.0
MAX_PLAYBACK_LEASE_SEC = 30.0
DEFAULT_PREEMPT_GRACE_SEC = 1.0


def clamp_wait_sec(priority: str, requested_wait_sec: float | None, *, monologue_default: float = DEFAULT_MONOLOGUE_MAX_WAIT_SEC, priority_default: float = DEFAULT_PRIORITY_MAX_WAIT_SEC) -> float:
    """Resolve and cap wait timeout server-side (monologue<=60s, reply/notice<=300s)."""
    prio = normalize_priority(priority)
    cap = MAX_MONOLOGUE_WAIT_CAP_SEC if prio == "monologue" else MAX_PRIORITY_WAIT_CAP_SEC
    if requested_wait_sec is not None and requested_wait_sec > 0:
        return min(float(requested_wait_sec), cap)
    default_val = monologue_default if prio == "monologue" else priority_default
    return min(float(default_val), cap)


def normalize_priority(raw: Any) -> str:
    """Normalize priority label to 'reply' | 'notice' | 'monologue' (default 'reply')."""
    if isinstance(raw, str):
        val = raw.strip().lower()
        if val in PRIORITY_RANK:
            return val
    return "reply"


def _parse_optional_positive_float(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
        if val > 0:
            return val
    except (TypeError, ValueError):
        pass
    return None


class _QueueTicket:
    __slots__ = ("priority", "rank", "seq", "cancelled")

    def __init__(self, priority: str, rank: int, seq: int) -> None:
        self.priority = priority
        self.rank = rank
        self.seq = seq
        self.cancelled = False


class SynthesisQueue:
    """Priority-aware serial synthesis gate (reply > notice > monologue, FIFO within tier)."""

    def __init__(
        self,
        *,
        max_queue_size: int = DEFAULT_SYNTH_QUEUE_MAX_SIZE,
        monologue_default_wait_sec: float = DEFAULT_MONOLOGUE_MAX_WAIT_SEC,
        priority_default_wait_sec: float = DEFAULT_PRIORITY_MAX_WAIT_SEC,
    ) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._busy = False
        self._seq = 0
        self._waiters: list[tuple[int, int, _QueueTicket]] = []
        self.max_queue_size = max(1, int(max_queue_size))
        self.monologue_default_wait_sec = float(monologue_default_wait_sec)
        self.priority_default_wait_sec = float(priority_default_wait_sec)

    def _prune_cancelled_locked(self) -> None:
        while self._waiters and self._waiters[0][2].cancelled:
            heapq.heappop(self._waiters)

    def _live_waiter_count_locked(self) -> int:
        return sum(1 for _, _, t in self._waiters if not t.cancelled)

    def acquire_slot(self, priority: str, max_wait_sec: float | None = None) -> tuple[bool, str]:
        prio = normalize_priority(priority)
        rank = PRIORITY_RANK[prio]
        wait_limit = clamp_wait_sec(
            prio,
            max_wait_sec,
            monologue_default=self.monologue_default_wait_sec,
            priority_default=self.priority_default_wait_sec,
        )

        deadline = time.monotonic() + wait_limit

        with self._cond:
            self._prune_cancelled_locked()
            if not self._busy and not self._waiters:
                self._busy = True
                return True, "ok"

            if self._live_waiter_count_locked() >= self.max_queue_size:
                return False, "queue_full"

            self._seq += 1
            ticket = _QueueTicket(prio, rank, self._seq)
            heapq.heappush(self._waiters, (rank, ticket.seq, ticket))

            while True:
                self._prune_cancelled_locked()
                if not self._busy and self._waiters and self._waiters[0][2] is ticket:
                    heapq.heappop(self._waiters)
                    self._busy = True
                    return True, "ok"

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    ticket.cancelled = True
                    self._prune_cancelled_locked()
                    self._cond.notify_all()
                    return False, "expired"

                self._cond.wait(timeout=remaining)

    def release_slot(self) -> None:
        with self._cond:
            self._busy = False
            self._prune_cancelled_locked()
            self._cond.notify_all()


class PlaybackLeaseManager:
    """Cross-process playback turn coordinator with TTL auto-reclaim and reply->monologue barge-in."""

    def __init__(
        self,
        *,
        default_lease_sec: float = DEFAULT_PLAYBACK_LEASE_SEC,
        min_lease_sec: float = MIN_PLAYBACK_LEASE_SEC,
        max_lease_sec: float = MAX_PLAYBACK_LEASE_SEC,
        preempt_grace_sec: float = DEFAULT_PREEMPT_GRACE_SEC,
        monologue_default_wait_sec: float = DEFAULT_MONOLOGUE_MAX_WAIT_SEC,
        priority_default_wait_sec: float = DEFAULT_PRIORITY_MAX_WAIT_SEC,
    ) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._active: dict[str, Any] | None = None
        self._seq = 0
        self._waiters: list[tuple[int, int, _QueueTicket]] = []
        self.default_lease_sec = float(default_lease_sec)
        self.min_lease_sec = float(min_lease_sec)
        self.max_lease_sec = float(max_lease_sec)
        self.preempt_grace_sec = float(preempt_grace_sec)
        self.monologue_default_wait_sec = float(monologue_default_wait_sec)
        self.priority_default_wait_sec = float(priority_default_wait_sec)

    def _clamp_lease_sec(self, raw: float | None) -> float:
        val = self.default_lease_sec if raw is None else float(raw)
        return max(self.min_lease_sec, min(self.max_lease_sec, val))

    def _prune_cancelled_locked(self) -> None:
        while self._waiters and self._waiters[0][2].cancelled:
            heapq.heappop(self._waiters)

    def _prune_expired_locked(self, now: float) -> None:
        if self._active is None:
            return
        if now >= self._active["expires_at"]:
            self._active = None
            return
        preempt_deadline = self._active.get("preempt_deadline")
        if self._active.get("preempted") and preempt_deadline is not None and now >= preempt_deadline:
            self._active = None

    def _maybe_trigger_barge_in_locked(self, req_priority: str, now: float) -> None:
        if (
            req_priority == "reply"
            and self._active is not None
            and self._active["priority"] == "monologue"
            and not self._active["preempted"]
        ):
            self._active["preempted"] = True
            self._active["preempt_deadline"] = min(
                self._active["expires_at"],
                now + self.preempt_grace_sec,
            )
            self._cond.notify_all()

    def _grant_locked(self, client_id: str, priority: str, lease_sec: float, now: float) -> dict[str, Any]:
        lease_id = uuid.uuid4().hex
        self._active = {
            "lease_id": lease_id,
            "client_id": client_id,
            "priority": priority,
            "expires_at": now + lease_sec,
            "preempted": False,
            "preempt_deadline": None,
        }
        return {
            "ok": True,
            "lease_id": lease_id,
            "client_id": client_id,
            "priority": priority,
            "expires_in_sec": round(lease_sec, 3),
            "preempted": False,
        }

    def acquire(
        self,
        *,
        client_id: str = "default",
        priority: str = "reply",
        lease_sec: float | None = None,
        max_wait_sec: float | None = None,
    ) -> tuple[int, dict[str, Any] | None]:
        prio = normalize_priority(priority)
        rank = PRIORITY_RANK[prio]
        clamped_lease = self._clamp_lease_sec(lease_sec)
        wait_limit = clamp_wait_sec(
            prio,
            max_wait_sec,
            monologue_default=self.monologue_default_wait_sec,
            priority_default=self.priority_default_wait_sec,
        )

        deadline = time.monotonic() + wait_limit
        clean_client = str(client_id or "default").strip() or "default"

        with self._cond:
            now = time.monotonic()
            self._prune_expired_locked(now)
            self._prune_cancelled_locked()
            if self._active is None and not self._waiters:
                return 200, self._grant_locked(clean_client, prio, clamped_lease, now)

            self._maybe_trigger_barge_in_locked(prio, now)

            self._seq += 1
            ticket = _QueueTicket(prio, rank, self._seq)
            heapq.heappush(self._waiters, (rank, ticket.seq, ticket))

            while True:
                now = time.monotonic()
                self._prune_expired_locked(now)
                self._prune_cancelled_locked()

                if self._active is None and self._waiters and self._waiters[0][2] is ticket:
                    heapq.heappop(self._waiters)
                    return 200, self._grant_locked(clean_client, prio, clamped_lease, now)

                self._maybe_trigger_barge_in_locked(prio, now)

                remaining = deadline - now
                if remaining <= 0:
                    ticket.cancelled = True
                    self._prune_cancelled_locked()
                    self._cond.notify_all()
                    if prio == "monologue":
                        return 204, None
                    return 503, {"error": "playback_busy_timeout", "fallback_play": True}

                next_wake = remaining
                if self._active is not None:
                    active_until = self._active["expires_at"]
                    p_dl = self._active.get("preempt_deadline")
                    if self._active.get("preempted") and p_dl is not None:
                        active_until = min(active_until, p_dl)
                    next_wake = min(next_wake, max(0.005, active_until - now))

                self._cond.wait(timeout=next_wake)

    def renew(self, *, lease_id: str, extend_sec: float | None = None) -> tuple[int, dict[str, Any]]:
        clamped_ext = self._clamp_lease_sec(extend_sec)
        with self._cond:
            now = time.monotonic()
            self._prune_expired_locked(now)
            if self._active is None or self._active["lease_id"] != lease_id:
                return 410, {
                    "ok": False,
                    "preempted": True,
                    "error": "lease_expired_or_invalid",
                }
            if self._active["preempted"]:
                rem = max(0.0, (self._active.get("preempt_deadline") or now) - now)
                return 200, {
                    "ok": True,
                    "lease_id": lease_id,
                    "expires_in_sec": round(rem, 3),
                    "preempted": True,
                }
            self._active["expires_at"] = now + clamped_ext
            return 200, {
                "ok": True,
                "lease_id": lease_id,
                "expires_in_sec": round(clamped_ext, 3),
                "preempted": False,
            }

    def release(self, *, lease_id: str) -> tuple[int, dict[str, Any]]:
        with self._cond:
            now = time.monotonic()
            self._prune_expired_locked(now)
            if self._active is not None and self._active["lease_id"] == lease_id:
                self._active = None
                self._cond.notify_all()
                return 200, {"ok": True, "released": True}
            return 200, {"ok": True, "released": False}


def get_app_dir() -> Path:
    """Return the application directory (supports both source checkout and frozen exe)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_user_data_dir() -> Path:
    """Return the per-user writable data directory (e.g. %APPDATA%\\LocalTTSBridge)."""
    override = os.environ.get("LOCAL_TTS_BRIDGE_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / APP_NAME
        return Path.home() / "AppData" / "Roaming" / APP_NAME
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg) / APP_NAME
    return Path.home() / ".config" / APP_NAME


DEFAULT_CONFIG_PATH = get_app_dir() / "config.json"


def resolve_config_path(
    explicit_path: Path | None = None,
    *,
    app_dir: Path | None = None,
    user_data_dir: Path | None = None,
    auto_copy: bool = True,
) -> tuple[Path, bool]:
    """Resolve config.json path with priority:
    1. Explicit --config argument or TTS_CONFIG env var
    2. User data directory (%APPDATA%\\LocalTTSBridge\\config.json)
    3. Bundled/local config.json next to server.py (auto-copied to user data dir if enabled)

    Returns (resolved_path, copied_from_template).
    """
    if explicit_path is not None:
        return explicit_path.expanduser().resolve(), False

    env_cfg = os.environ.get("TTS_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg).expanduser().resolve(), False

    base_app_dir = app_dir if app_dir is not None else get_app_dir()
    base_user_dir = user_data_dir if user_data_dir is not None else get_user_data_dir()

    user_cfg = base_user_dir / "config.json"
    if user_cfg.is_file():
        return user_cfg.resolve(), False

    bundled_cfg = base_app_dir / "config.json"
    if bundled_cfg.is_file() and auto_copy:
        try:
            base_user_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bundled_cfg, user_cfg)
            return user_cfg.resolve(), True
        except OSError as exc:
            print(
                f"[tts-bridge] warning: could not copy config template to {user_cfg} ({exc}); "
                f"falling back to {bundled_cfg}",
                file=sys.stderr,
                flush=True,
            )
            return bundled_cfg.resolve(), False

    return bundled_cfg.resolve(), False


def resolve_pronunciation_path(
    dict_name: str,
    config_path: Path,
    *,
    app_dir: Path | None = None,
    user_data_dir: Path | None = None,
) -> Path:
    """Resolve pronunciation.json path with priority:
    1. Absolute path if dict_name is absolute
    2. Sibling of resolved config_path
    3. User data directory (%APPDATA%\\LocalTTSBridge\\<dict_name>)
    4. Bundled/local dictionary next to server.py
    """
    p = Path(dict_name).expanduser()
    if p.is_absolute():
        return p.resolve()

    base_app_dir = app_dir if app_dir is not None else get_app_dir()
    base_user_dir = user_data_dir if user_data_dir is not None else get_user_data_dir()

    candidates = [
        config_path.resolve().parent / p,
        base_user_dir / p,
        base_app_dir / p,
    ]
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return candidates[0].resolve()


def _apply_irodori_url(cfg: dict[str, Any], raw_url: str) -> None:
    """Apply either a base URL (e.g. https://xxx.trycloudflare.com) or full speech endpoint URL."""
    u = raw_url.strip().rstrip("/")
    if not u:
        return
    ir = cfg.setdefault("irodori", {})
    if u.endswith("/v1/audio/speech"):
        ir["url"] = u
        ir["health_url"] = urllib.parse.urljoin(u, "/health")
    else:
        ir["url"] = f"{u}/v1/audio/speech"
        ir["health_url"] = f"{u}/health"


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        cfg = json.load(f)
    if os.environ.get("TTS_HOST"):
        cfg["host"] = os.environ["TTS_HOST"]
    if os.environ.get("TTS_PORT"):
        cfg["port"] = int(os.environ["TTS_PORT"])
    if os.environ.get("TTS_BACKEND"):
        cfg["backend"] = os.environ["TTS_BACKEND"]
    if os.environ.get("TTS_SPEAKER"):
        cfg.setdefault("voicevox", {})["speaker"] = int(os.environ["TTS_SPEAKER"])
    if os.environ.get("VOICEVOX_ENGINE_URL"):
        cfg.setdefault("voicevox", {})["url"] = os.environ["VOICEVOX_ENGINE_URL"].rstrip("/")
    if os.environ.get("IRODORI_BASE_URL"):
        _apply_irodori_url(cfg, os.environ["IRODORI_BASE_URL"])
    if os.environ.get("IRODORI_TTS_URL"):
        _apply_irodori_url(cfg, os.environ["IRODORI_TTS_URL"])
    if os.environ.get("IRODORI_CAPTION"):
        cfg.setdefault("irodori", {})["caption"] = os.environ["IRODORI_CAPTION"]
    if os.environ.get("IRODORI_VOICE"):
        cfg.setdefault("irodori", {})["voice"] = os.environ["IRODORI_VOICE"]
    return cfg


def _parse_bitrate_kbps(raw_bitrate: Any) -> str:
    s = str(raw_bitrate or "64k").strip().lower()
    if s.endswith("kbps"):
        s = s[:-4]
    elif s.endswith("k"):
        s = s[:-1]
    val = int(float(s))
    return str(val)


def _format_lame_resample_khz(sample_rate: int) -> str:
    return f"{sample_rate / 1000.0:g}"


def detect_mp3_encoder(app_dir: Path | None = None) -> tuple[str | None, str | None]:
    """Detect available MP3 encoder in priority order:
    1. Bundled lame.exe (bin/lame.exe or lame.exe next to server.py)
    2. System lame on PATH
    3. System ffmpeg on PATH
    4. WSL2 ffmpeg (Windows fallback)

    Returns (encoder_name, executable_path_or_marker).
    """
    base_app_dir = app_dir if app_dir is not None else get_app_dir()
    exe_names = ("lame.exe", "lame") if os.name == "nt" else ("lame",)
    for sub in ("bin", ""):
        for name in exe_names:
            cand = (base_app_dir / sub / name) if sub else (base_app_dir / name)
            if cand.is_file():
                return "bundled-lame", str(cand.resolve())

    sys_lame = shutil.which("lame")
    if sys_lame:
        return "lame", sys_lame

    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        return "ffmpeg", sys_ffmpeg

    if os.name == "nt" and shutil.which("wsl"):
        return "wsl-ffmpeg", "wsl"

    return None, None


def _build_encoder_command(
    encoder_name: str,
    executable: str,
    mp3_cfg: dict[str, Any],
) -> list[str]:
    sample_rate = int(mp3_cfg.get("sample_rate", 16000))
    channels = int(mp3_cfg.get("channels", 1))
    bitrate_raw = str(mp3_cfg.get("bitrate", "64k"))

    if encoder_name in ("bundled-lame", "lame"):
        bitrate_kbps = _parse_bitrate_kbps(bitrate_raw)
        mode = "m" if channels == 1 else "j"
        return [
            executable,
            "--silent",
            "-t",
            "--cbr",
            "-b",
            bitrate_kbps,
            "--resample",
            _format_lame_resample_khz(sample_rate),
            "-m",
            mode,
            "-",
            "-",
        ]

    ffmpeg_args = [
        executable if encoder_name == "ffmpeg" else "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "wav",
        "-i",
        "pipe:0",
        "-ar",
        str(sample_rate),
        "-ac",
        str(channels),
        "-b:a",
        bitrate_raw,
        "-write_xing",
        "0",
        "-id3v2_version",
        "0",
        "-f",
        "mp3",
        "pipe:1",
    ]
    if encoder_name == "wsl-ffmpeg":
        return ["wsl", "--"] + ffmpeg_args
    return ffmpeg_args


def get_effective_volume(cfg: dict[str, Any]) -> float:
    """Resolve unified output volume (0.0 - 2.0), falling back to legacy voicevox.volume_scale."""
    raw = cfg.get("volume")
    if raw is None:
        raw = cfg.get("voicevox", {}).get("volume_scale", 1.0)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 1.0
    return max(0.0, min(2.0, val))


def apply_wav_gain(wav_bytes: bytes, gain: float) -> bytes:
    """Apply linear gain to 16-bit PCM WAV bytes with [-32768, 32767] clamping.

    Safely returns the input unchanged if gain is ~1.0, input is not a valid WAV,
    or sample width is not 16-bit PCM.
    """
    if abs(gain - 1.0) < 1e-6:
        return wav_bytes
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            params = wf.getparams()
            if params.sampwidth != 2:
                return wav_bytes
            raw_frames = wf.readframes(params.nframes)
    except Exception:
        return wav_bytes

    samples = array.array("h")
    samples.frombytes(raw_frames)
    if sys.byteorder == "big":
        samples.byteswap()

    if gain <= 0.0:
        scaled = array.array("h", [0] * len(samples))
    else:
        scaled = array.array(
            "h",
            (
                32767 if (v := int(round(s * gain))) > 32767 else (-32768 if v < -32768 else v)
                for s in samples
            ),
        )

    if sys.byteorder == "big":
        scaled.byteswap()

    out = io.BytesIO()
    with wave.open(out, "wb") as wf:
        wf.setparams(params)
        wf.writeframes(scaled.tobytes())
    return out.getvalue()


def wav_to_mp3(
    wav_bytes: bytes,
    mp3_cfg: dict[str, Any],
    *,
    volume: float = 1.0,
    app_dir: Path | None = None,
) -> bytes:
    encoder_name, executable = detect_mp3_encoder(app_dir=app_dir)
    if encoder_name is None or executable is None:
        raise RuntimeError(
            "MP3 encoder not found (checked bundled bin/lame.exe, PATH lame, PATH ffmpeg, WSL2 ffmpeg). "
            "Run 'powershell -ExecutionPolicy Bypass -File scripts/fetch_lame.ps1' to install bin/lame.exe."
        )

    wav_in = apply_wav_gain(wav_bytes, volume)
    cmd = _build_encoder_command(encoder_name, executable, mp3_cfg)
    run_kwargs: dict[str, Any] = {
        "input": wav_in,
        "capture_output": True,
        "timeout": 30,
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run(cmd, **run_kwargs)
    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"{encoder_name} WAV->MP3 failed (rc={proc.returncode}): {err}")
    return proc.stdout


def _synth_voicevox_raw_wav(
    text: str,
    cfg: dict[str, Any],
    speaker_override: int | None = None,
) -> bytes:
    vv = cfg["voicevox"]
    base_url = vv["url"].rstrip("/")
    speaker = speaker_override if speaker_override is not None else int(vv.get("speaker", 3))
    timeout = float(vv.get("timeout_sec", 30))

    q_url = f"{base_url}/audio_query?text={urllib.parse.quote(text)}&speaker={speaker}"
    req1 = urllib.request.Request(q_url, data=b"", method="POST")
    with urllib.request.urlopen(req1, timeout=timeout) as resp:
        query = json.loads(resp.read().decode("utf-8"))

    query["speedScale"] = float(vv.get("speed_scale", 1.0))
    query["pitchScale"] = float(vv.get("pitch_scale", 0.0))
    query["intonationScale"] = float(vv.get("intonation_scale", 1.0))
    # Keep engine-side volumeScale at 1.0 to avoid double-applying gain with post-WAV gain
    query["volumeScale"] = 1.0

    s_url = f"{base_url}/synthesis?speaker={speaker}"
    body = json.dumps(query, ensure_ascii=False).encode("utf-8")
    req2 = urllib.request.Request(
        s_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req2, timeout=timeout) as resp:
        return resp.read()


def synth_voicevox(text: str, cfg: dict[str, Any], speaker_override: int | None = None) -> bytes:
    wav_bytes = _synth_voicevox_raw_wav(text, cfg, speaker_override=speaker_override)
    return wav_to_mp3(wav_bytes, cfg.get("mp3", {}), volume=get_effective_volume(cfg))


def _resolve_irodori_voice(cfg_voice: Any, voice_override: str | None) -> str:
    """Resolve effective Irodori voice: empty/None -> config default; 'none' -> explicit 'none'."""
    if voice_override is not None:
        trimmed = voice_override.strip()
        if trimmed:
            return "none" if trimmed.lower() == "none" else trimmed
    default_v = str(cfg_voice or "none").strip()
    return default_v or "none"


def _resolve_irodori_caption(cfg_caption: Any, caption_override: str | None) -> str:
    """Resolve effective Irodori caption: empty/None -> config default; 'none' -> explicit clear."""
    if caption_override is not None:
        trimmed = caption_override.strip()
        if trimmed:
            return "" if trimmed.lower() == "none" else trimmed
    return str(cfg_caption or "").strip()


def _synth_irodori_raw_wav(
    text: str,
    cfg: dict[str, Any],
    timeout_override: float | None = None,
    voice_override: str | None = None,
    caption_override: str | None = None,
) -> bytes:
    ir = cfg["irodori"]
    url = ir["url"]
    timeout = float(timeout_override if timeout_override is not None else ir.get("timeout_sec", 60))

    effective_voice = _resolve_irodori_voice(ir.get("voice", "none"), voice_override)
    payload: dict[str, Any] = {
        "model": ir.get("model", "irodori-tts"),
        "input": text,
        "voice": effective_voice,
        "response_format": "wav",
    }
    speed = ir.get("speed")
    if speed is not None and float(speed) != 1.0:
        payload["speed"] = float(speed)

    irodori_opts: dict[str, Any] = {}
    caption = _resolve_irodori_caption(ir.get("caption"), caption_override)
    if caption:
        irodori_opts["caption"] = caption
    if ir.get("seed") is not None:
        irodori_opts["seed"] = int(ir["seed"])
    if ir.get("num_steps") is not None:
        irodori_opts["num_steps"] = int(ir["num_steps"])
    if ir.get("chunking_enabled") is not None:
        irodori_opts["chunking_enabled"] = bool(ir["chunking_enabled"])
    if ir.get("trim_tail") is not None:
        irodori_opts["trim_tail"] = bool(ir["trim_tail"])
    if ir.get("duration_scale") is not None:
        irodori_opts["duration_scale"] = float(ir["duration_scale"])
    if irodori_opts:
        payload["irodori"] = irodori_opts

    headers = {
        "Content-Type": "application/json",
        "User-Agent": "LocalTTSBridge/1.0",
    }
    if ir.get("api_key"):
        headers["Authorization"] = f"Bearer {ir['api_key']}"

    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def synth_irodori(
    text: str,
    cfg: dict[str, Any],
    timeout_override: float | None = None,
    voice_override: str | None = None,
    caption_override: str | None = None,
) -> bytes:
    wav_bytes = _synth_irodori_raw_wav(
        text,
        cfg,
        timeout_override=timeout_override,
        voice_override=voice_override,
        caption_override=caption_override,
    )
    return wav_to_mp3(wav_bytes, cfg.get("mp3", {}), volume=get_effective_volume(cfg))


def _decode_mp3_to_wav(mp3_bytes: bytes, app_dir: Path | None = None) -> bytes:
    encoder_name, executable = detect_mp3_encoder(app_dir=app_dir)
    if encoder_name is None or executable is None:
        raise RuntimeError("MP3 decoder not found (lame/ffmpeg).")

    if encoder_name in ("bundled-lame", "lame"):
        cmd = [executable, "--silent", "--decode", "-", "-"]
    elif encoder_name == "wsl-ffmpeg":
        cmd = ["wsl", "--", "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "mp3", "-i", "pipe:0", "-f", "wav", "pipe:1"]
    else:
        cmd = [executable, "-hide_banner", "-loglevel", "error", "-f", "mp3", "-i", "pipe:0", "-f", "wav", "pipe:1"]

    run_kwargs: dict[str, Any] = {
        "input": mp3_bytes,
        "capture_output": True,
        "timeout": 30,
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run(cmd, **run_kwargs)
    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"MP3->WAV decode failed (rc={proc.returncode}): {err}")
    return proc.stdout


def synth_openai_compat(
    text: str,
    cfg: dict[str, Any],
    *,
    response_format: str = "mp3",
    voice_override: str | None = None,
) -> bytes:
    oa = cfg["openai_compat"]
    url = oa["url"]
    timeout = float(oa.get("timeout_sec", 60))
    effective_voice = _resolve_irodori_voice(oa.get("voice", "default"), voice_override)
    payload = {
        "model": oa.get("model", "irodori-tts"),
        "input": text,
        "voice": effective_voice,
        "response_format": response_format,
    }
    headers = {"Content-Type": "application/json"}
    if oa.get("api_key"):
        headers["Authorization"] = f"Bearer {oa['api_key']}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def synthesize_audio(
    text: str,
    cfg: dict[str, Any],
    *,
    normalizer: TextNormalizer | None = None,
    speaker_override: int | None = None,
    voice_override: str | None = None,
    caption_override: str | None = None,
    output_format: str = "mp3",
    timeout_override: float | None = None,
    on_voicevox_unavailable=None,
    on_irodori_unavailable=None,
) -> bytes:
    """Unified TTS synthesis pipeline shared by HTTP /tts and Settings preview playback."""
    synth_text = normalizer.normalize(text) if (normalizer is not None and cfg.get("normalize_text", True)) else text
    backend = cfg.get("backend", "voicevox")
    vol = get_effective_volume(cfg)

    if backend == "voicevox":
        try:
            raw_wav = _synth_voicevox_raw_wav(synth_text, cfg, speaker_override=speaker_override)
        except urllib.error.URLError:
            if on_voicevox_unavailable is not None and on_voicevox_unavailable():
                raw_wav = _synth_voicevox_raw_wav(synth_text, cfg, speaker_override=speaker_override)
            else:
                raise
        if output_format == "wav":
            return apply_wav_gain(raw_wav, vol)
        return wav_to_mp3(raw_wav, cfg.get("mp3", {}), volume=vol)

    if backend == "irodori":
        try:
            raw_wav = _synth_irodori_raw_wav(
                synth_text,
                cfg,
                timeout_override=timeout_override,
                voice_override=voice_override,
                caption_override=caption_override,
            )
        except urllib.error.URLError:
            if on_irodori_unavailable is not None and on_irodori_unavailable():
                raw_wav = _synth_irodori_raw_wav(
                    synth_text,
                    cfg,
                    timeout_override=timeout_override,
                    voice_override=voice_override,
                    caption_override=caption_override,
                )
            else:
                raise
        if output_format == "wav":
            return apply_wav_gain(raw_wav, vol)
        return wav_to_mp3(raw_wav, cfg.get("mp3", {}), volume=vol)

    if backend == "openai_compat":
        if output_format == "wav":
            try:
                data = synth_openai_compat(
                    synth_text,
                    cfg,
                    response_format="wav",
                    voice_override=voice_override,
                )
                if data[:4] == b"RIFF":
                    return apply_wav_gain(data, vol)
                return apply_wav_gain(_decode_mp3_to_wav(data), vol)
            except Exception:
                mp3_data = synth_openai_compat(
                    synth_text,
                    cfg,
                    response_format="mp3",
                    voice_override=voice_override,
                )
                return apply_wav_gain(_decode_mp3_to_wav(mp3_data), vol)
        return synth_openai_compat(
            synth_text,
            cfg,
            response_format="mp3",
            voice_override=voice_override,
        )

    raise ValueError(f"unsupported backend: {backend}")


def run_warmup(cfg: dict[str, Any]) -> None:
    backend = cfg.get("backend", "voicevox")
    if backend != "irodori":
        return
    ir = cfg.get("irodori", {})
    if not ir.get("warmup_on_start", True):
        return
    warmup_text = str(ir.get("warmup_text") or "こんにちは。").strip()
    warmup_timeout = float(ir.get("warmup_timeout_sec", 300))
    print(f"[tts-bridge] warming up irodori backend ({warmup_text})...", flush=True)
    t0 = time.monotonic()
    try:
        mp3_bytes = synth_irodori(warmup_text, cfg, timeout_override=warmup_timeout)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        print(
            f"[tts-bridge] warmup ok (mp3_bytes={len(mp3_bytes)}, elapsed_ms={elapsed_ms})",
            flush=True,
        )
    except Exception as exc:
        print(f"[tts-bridge] warmup failed (continuing): {exc}", file=sys.stderr, flush=True)


def make_handler(
    cfg: dict[str, Any],
    normalizer: TextNormalizer | None = None,
    *,
    config_path: Path | None = None,
    pronunciation_path: Path | None = None,
    on_voicevox_unavailable=None,
    on_irodori_unavailable=None,
    synth_queue: SynthesisQueue | None = None,
    lease_manager: PlaybackLeaseManager | None = None,
):
    active_synth_queue = synth_queue if synth_queue is not None else SynthesisQueue()
    active_lease_manager = lease_manager if lease_manager is not None else PlaybackLeaseManager()

    class TTSHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _send_no_content(self) -> None:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

        def _read_json_body(self) -> tuple[dict[str, Any] | None, str | None]:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 65536:
                return None, "invalid_content_length"
            if length == 0:
                return {}, None
            raw_body = self.rfile.read(length)
            try:
                data = json.loads(raw_body.decode("utf-8"))
                if not isinstance(data, dict):
                    return None, "json_body_must_be_object"
                return data, None
            except Exception as exc:
                return None, f"invalid_json: {exc}"

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/health":
                self._send_json(404, {"error": "not_found"})
                return
            backend = cfg.get("backend", "voicevox")
            encoder_name, _ = detect_mp3_encoder()
            info: dict[str, Any] = {
                "status": "ok",
                "version": APP_VERSION,
                "backend": backend,
                "mp3": cfg.get("mp3", {}),
                "mp3_encoder": encoder_name,
                "config_path": str(config_path) if config_path is not None else None,
                "pronunciation_path": str(pronunciation_path) if pronunciation_path is not None else None,
                "capabilities": {
                    "voice_override": True,
                    "caption_override": True,
                    "priority_queue": True,
                    "playback_lease": True,
                    "emotion_tag_strip": True,
                },
            }
            if backend == "voicevox":
                vv = cfg["voicevox"]
                info["speaker"] = vv.get("speaker", 3)
                try:
                    with urllib.request.urlopen(f"{vv['url'].rstrip('/')}/version", timeout=2) as r:
                        info["voicevox_version"] = json.loads(r.read().decode("utf-8"))
                        info["backend_ready"] = True
                except Exception as exc:
                    info["backend_ready"] = False
                    info["backend_error"] = str(exc)
            elif backend == "irodori":
                ir = cfg["irodori"]
                info["voice"] = ir.get("voice", "none")
                info["caption"] = ir.get("caption", "")
                health_url = ir.get("health_url") or urllib.parse.urljoin(ir["url"], "/health")
                try:
                    h_req = urllib.request.Request(health_url, headers={"User-Agent": "LocalTTSBridge/1.0"})
                    with urllib.request.urlopen(h_req, timeout=5) as r:
                        ir_health = json.loads(r.read().decode("utf-8"))
                        info["backend_ready"] = ir_health.get("status") == "ok"
                        info["irodori_url"] = ir.get("url")
                        info["irodori_model"] = ir_health.get("model", {}).get("hf_checkpoint")
                        info["irodori_loaded"] = ir_health.get("runtime", {}).get("loaded")
                except Exception as exc:
                    info["backend_ready"] = False
                    info["backend_error"] = str(exc)
            self._send_json(200, info)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)

            if parsed.path == "/tts/playback/acquire":
                data, err = self._read_json_body()
                if err is not None or data is None:
                    self._send_json(400, {"error": err or "invalid_json"})
                    return
                code, res = active_lease_manager.acquire(
                    client_id=str(data.get("client_id") or "default"),
                    priority=normalize_priority(data.get("priority")),
                    lease_sec=_parse_optional_positive_float(data.get("lease_sec")),
                    max_wait_sec=_parse_optional_positive_float(data.get("max_wait_sec")),
                )
                if code == 204:
                    self._send_no_content()
                else:
                    self._send_json(code, res or {})
                return

            if parsed.path == "/tts/playback/renew":
                data, err = self._read_json_body()
                if err is not None or data is None:
                    self._send_json(400, {"error": err or "invalid_json"})
                    return
                lease_id = str(data.get("lease_id") or "").strip()
                if not lease_id:
                    self._send_json(400, {"error": "missing_lease_id"})
                    return
                code, res = active_lease_manager.renew(
                    lease_id=lease_id,
                    extend_sec=_parse_optional_positive_float(data.get("extend_sec")),
                )
                self._send_json(code, res)
                return

            if parsed.path == "/tts/playback/release":
                data, err = self._read_json_body()
                if err is not None or data is None:
                    self._send_json(400, {"error": err or "invalid_json"})
                    return
                lease_id = str(data.get("lease_id") or "").strip()
                if not lease_id:
                    self._send_json(400, {"error": "missing_lease_id"})
                    return
                code, res = active_lease_manager.release(lease_id=lease_id)
                self._send_json(code, res)
                return

            if parsed.path != "/tts":
                self._send_json(404, {"error": "not_found"})
                return

            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 65536:
                self._send_json(400, {"error": "invalid_content_length"})
                return

            raw_body = self.rfile.read(length)
            ctype = (self.headers.get("Content-Type") or "").lower()
            speaker_override: int | None = None
            voice_override: str | None = None
            caption_override: str | None = None
            priority: str = "reply"
            max_wait_sec: float | None = None
            client_id: str = "default"

            qs = urllib.parse.parse_qs(parsed.query)
            if "speaker" in qs:
                try:
                    speaker_override = int(qs["speaker"][0])
                except ValueError:
                    pass
            if "voice" in qs:
                voice_override = qs["voice"][0]
            if "caption" in qs:
                caption_override = qs["caption"][0]
            if "priority" in qs:
                priority = normalize_priority(qs["priority"][0])
            if "max_wait_sec" in qs:
                max_wait_sec = _parse_optional_positive_float(qs["max_wait_sec"][0])
            if "client_id" in qs and qs["client_id"][0].strip():
                client_id = qs["client_id"][0].strip()

            if "application/json" in ctype:
                try:
                    data = json.loads(raw_body.decode("utf-8"))
                    if not isinstance(data, dict):
                        raise ValueError("JSON body must be an object")
                    text = str(data.get("text", "")).strip()
                    if "speaker" in data and data["speaker"] is not None:
                        speaker_override = int(data["speaker"])
                    if "voice" in data and data["voice"] is not None:
                        voice_override = str(data["voice"])
                    if "caption" in data and data["caption"] is not None:
                        caption_override = str(data["caption"])
                    if "priority" in data and data["priority"] is not None:
                        priority = normalize_priority(data["priority"])
                    if "max_wait_sec" in data and data["max_wait_sec"] is not None:
                        max_wait_sec = _parse_optional_positive_float(data["max_wait_sec"])
                    if "client_id" in data and data["client_id"] is not None:
                        cid = str(data["client_id"]).strip()
                        if cid:
                            client_id = cid
                except Exception as exc:
                    self._send_json(400, {"error": f"invalid_json: {exc}"})
                    return
            else:
                text = raw_body.decode("utf-8", errors="replace").strip()

            if not text:
                self._send_json(400, {"error": "empty_text"})
                return

            if normalizer is not None and cfg.get("normalize_text", True):
                if not normalizer.normalize(text).strip():
                    self._send_no_content()
                    return

            acquired, reason = active_synth_queue.acquire_slot(priority, max_wait_sec=max_wait_sec)
            if not acquired:
                if priority == "monologue" and reason == "expired":
                    self._send_no_content()
                else:
                    self._send_json(503, {"error": f"queue_{reason}"})
                return

            t0 = time.monotonic()
            backend = cfg.get("backend", "voicevox")
            try:
                mp3_bytes = synthesize_audio(
                    text,
                    cfg,
                    normalizer=normalizer,
                    speaker_override=speaker_override,
                    voice_override=voice_override,
                    caption_override=caption_override,
                    output_format="mp3",
                    on_voicevox_unavailable=on_voicevox_unavailable,
                    on_irodori_unavailable=on_irodori_unavailable,
                )
            except Exception as exc:
                self.log_error("TTS error (%s): %s", backend, exc)
                self._send_json(502, {"error": str(exc)})
                return
            finally:
                active_synth_queue.release_slot()

            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self.log_message(
                "TTS ok backend=%s client=%s priority=%s chars=%d mp3_bytes=%d elapsed_ms=%d",
                backend,
                client_id,
                priority,
                len(text),
                len(mp3_bytes),
                elapsed_ms,
            )
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(mp3_bytes)))
            self.send_header("X-TTS-Elapsed-Ms", str(elapsed_ms))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(mp3_bytes)

    return TTSHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="LocalTTSBridge: local common TTS bridge server")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to config.json (default: %APPDATA%\\LocalTTSBridge\\config.json or bundled config.json)",
    )
    parser.add_argument("--host", type=str, default=None, help="Bind host override")
    parser.add_argument("--port", type=int, default=None, help="Bind port override")
    parser.add_argument("--backend", type=str, default=None, help="Backend override (irodori / voicevox / openai_compat)")
    parser.add_argument("--speaker", type=int, default=None, help="VOICEVOX speaker ID override")
    parser.add_argument("--irodori-url", type=str, default=None, help="Irodori server base URL or /v1/audio/speech URL override (e.g. Colab trycloudflare URL)")
    parser.add_argument("--voice", type=str, default=None, help="Irodori voice ID override")
    parser.add_argument("--caption", type=str, default=None, help="Irodori VoiceDesign caption override")
    parser.add_argument("--no-warmup", action="store_true", help="Skip startup warmup request")
    args = parser.parse_args()

    config_path, copied_template = resolve_config_path(args.config)
    if copied_template:
        print(
            f"[tts-bridge] initialized user config from template: {config_path}",
            flush=True,
        )
    print(f"[tts-bridge] config: {config_path}", flush=True)

    cfg = load_config(config_path)
    if args.host:
        cfg["host"] = args.host
    if args.port:
        cfg["port"] = args.port
    if args.backend:
        cfg["backend"] = args.backend
    if args.speaker is not None:
        cfg.setdefault("voicevox", {})["speaker"] = args.speaker
    if args.irodori_url:
        _apply_irodori_url(cfg, args.irodori_url)
    if args.voice is not None:
        cfg.setdefault("irodori", {})["voice"] = args.voice
    if args.caption is not None:
        cfg.setdefault("irodori", {})["caption"] = args.caption
    if args.no_warmup:
        cfg.setdefault("irodori", {})["warmup_on_start"] = False

    encoder_name, encoder_exec = detect_mp3_encoder()
    print(
        f"[tts-bridge] mp3_encoder: {encoder_name or 'none'}"
        + (f" ({encoder_exec})" if encoder_exec else ""),
        flush=True,
    )

    run_warmup(cfg)

    dict_name = cfg.get("pronunciation_dict") or "pronunciation.json"
    dict_path = resolve_pronunciation_path(dict_name, config_path)
    normalizer = TextNormalizer(dict_path) if cfg.get("normalize_text", True) else None
    if normalizer is not None:
        print(f"[tts-bridge] pronunciation_dict: {dict_path}", flush=True)

    host = cfg.get("host", "0.0.0.0")
    port = int(cfg.get("port", 8080))
    httpd = ThreadingHTTPServer(
        (host, port),
        make_handler(
            cfg,
            normalizer=normalizer,
            config_path=config_path,
            pronunciation_path=dict_path if normalizer is not None else None,
        ),
    )
    backend = cfg.get("backend")
    if backend == "irodori":
        detail = f"voice={cfg.get('irodori', {}).get('voice')}, caption={cfg.get('irodori', {}).get('caption', '')[:24]}"
    else:
        detail = f"speaker={cfg.get('voicevox', {}).get('speaker')}"
    print(
        f"[tts-bridge] listening on http://{host}:{port} (backend={backend}, {detail})",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[tts-bridge] shutting down", flush=True)
        httpd.server_close()


if __name__ == "__main__":
    main()
