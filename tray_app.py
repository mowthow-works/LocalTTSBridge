#!/usr/bin/env python3
"""
LocalTTSBridge Desktop Tray Application (Windows-native single-process entry point).

Runs the HTTP TTS bridge server (server.py) in a background thread inside the same
process and provides:
  - System tray icon & status menu (pystray + Pillow)
  - Simple settings dialog (tkinter): backend, VOICEVOX speaker, port, LAN toggle
  - VOICEVOX auto-detection & official download page guidance
  - Quick access to pronunciation.json (auto-copied to %APPDATA% for safe editing)
  - Headless CLI mode (--headless) for automated testing and scripting
"""

from __future__ import annotations

import argparse
import ctypes
import io
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import wave
import webbrowser
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import irodori_setup
import server
from text_normalizer import TextNormalizer


VOICEVOX_DOWNLOAD_URL = "https://voicevox.hiroshiba.jp/"
COLAB_GUIDE_URL = "https://github.com/mowthow-works/LocalTTSBridge#実験google-colabl4--t4-gpuへの一時切替"
SINGLE_INSTANCE_MUTEX_NAME = "Local\\LocalTTSBridge_SingleInstance"
IRODORI_NONE_DISPLAY = "none（なし・caption のみ）"
DEFAULT_TEST_TEXT = "こんにちは、音声テストです。私の声ははっきり聞こえていますか？今日は良い天気ですね。"
DEFAULT_REF_VOICE_TEXT = (
    "こんにちは、私は秘書のアシスタントです。"
    "今日は12月6日、日曜日ですね。"
    "明日の予定は午前10時から会議が1件入っています。"
)
REF_VOICE_TAKE_COUNT = 3
TRAY_STATUS_POLL_INTERVAL_SEC = 15.0


def acquire_single_instance_mutex() -> int | None:
    """Acquire a Windows named mutex to prevent duplicate tray instances.

    Returns a handle (int) on success, or None if another instance is already running.
    On non-Windows platforms, returns 1 (no-op).
    """
    if os.name != "nt":
        return 1
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, SINGLE_INSTANCE_MUTEX_NAME)
    if not handle:
        return 1
    ERROR_ALREADY_EXISTS = 183
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


def release_single_instance_mutex(handle: int | None) -> None:
    if os.name == "nt" and handle:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass


def find_voicevox_engine_exe(explicit_path: str | None = None) -> Path | None:
    """Find VOICEVOX engine run.exe in priority order:
    0. Explicitly configured voicevox.engine_path (if set and exists)
    1. Managed standalone engine under %LOCALAPPDATA%\\LocalTTSBridge\\voicevox_engine
    2. Standard official VOICEVOX installation (%LOCALAPPDATA%\\Programs\\VOICEVOX\\vv-engine\\run.exe)
    3. Program Files VOICEVOX installation
    """
    if explicit_path:
        p = Path(explicit_path.strip()).expanduser()
        if p.is_file():
            return p.resolve()

    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        managed_root = Path(local_appdata) / "LocalTTSBridge" / "voicevox_engine"
        direct = managed_root / "run.exe"
        if direct.is_file():
            return direct.resolve()
        if managed_root.is_dir():
            for cand in managed_root.rglob("run.exe"):
                if cand.is_file():
                    return cand.resolve()

        official_user = Path(local_appdata) / "Programs" / "VOICEVOX" / "vv-engine" / "run.exe"
        if official_user.is_file():
            return official_user.resolve()

    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        pf = os.environ.get(env_key, "").strip()
        if pf:
            cand = Path(pf) / "VOICEVOX" / "vv-engine" / "run.exe"
            if cand.is_file():
                return cand.resolve()

    return None


def probe_voicevox_speakers(base_url: str, timeout: float = 2.0) -> list[tuple[int, str]] | None:
    """Query VOICEVOX /speakers and return [(style_id, label), ...] or None if unreachable."""
    url = f"{base_url.rstrip('/')}/speakers"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        items: list[tuple[int, str]] = []
        for sp in raw:
            name = str(sp.get("name", ""))
            for st in sp.get("styles", []):
                sid = int(st["id"])
                sname = str(st.get("name", ""))
                items.append((sid, f"{sid}: {name}（{sname}）"))
        items.sort(key=lambda x: x[0])
        return items
    except Exception:
        return None


def ensure_writable_pronunciation_dict(
    config_path: Path,
    dict_name: str = "pronunciation.json",
) -> Path:
    """Ensure a user-writable pronunciation.json exists in %APPDATA% (or config dir) and return it."""
    p = Path(dict_name).expanduser()
    if p.is_absolute():
        target = p.resolve()
    else:
        target = (config_path.resolve().parent / p).resolve()

    if not target.is_file():
        bundled = server.get_app_dir() / p.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if bundled.is_file():
            shutil.copy2(bundled, target)
            print(f"[tts-bridge] copied pronunciation dictionary to {target}", flush=True)
        else:
            target.write_text("{}\n", encoding="utf-8")
    return target


class BridgeServerController:
    """Manages the embedded ThreadingHTTPServer lifecycle inside a single process."""

    def __init__(
        self,
        explicit_config: Path | None = None,
        *,
        host_override: str | None = None,
        port_override: int | None = None,
        backend_override: str | None = None,
        speaker_override: int | None = None,
        no_warmup: bool = False,
        on_status_change: Callable[[], None] | None = None,
    ) -> None:
        self._explicit_config = explicit_config
        self._host_override = host_override
        self._port_override = port_override
        self._backend_override = backend_override
        self._speaker_override = speaker_override
        self._no_warmup = no_warmup

        self._lock = threading.Lock()
        self._vv_start_lock = threading.Lock()
        self._irodori_start_lock = threading.Lock()
        self._status_cb_lock = threading.Lock()
        self._on_status_change: Callable[[], None] | None = on_status_change
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._vv_proc: subprocess.Popen | None = None
        self._vv_starting: bool = False
        self._irodori_proc: subprocess.Popen | None = None
        self._irodori_starting: bool = False

        self.config_path: Path | None = None
        self.pronunciation_path: Path | None = None
        self.cfg: dict[str, Any] = {}
        self.last_error: str | None = None

    def set_on_status_change(self, callback: Callable[[], None] | None) -> None:
        with self._status_cb_lock:
            self._on_status_change = callback

    def _notify_status_change(self) -> None:
        with self._status_cb_lock:
            cb = self._on_status_change
        if cb is None:
            return
        try:
            cb()
        except Exception as exc:
            print(f"[tts-bridge] status change callback error: {exc}", file=sys.stderr, flush=True)

    @property
    def is_voicevox_starting(self) -> bool:
        return self._vv_starting

    @property
    def is_irodori_starting(self) -> bool:
        return self._irodori_starting

    def ensure_voicevox_running(self, cfg: dict[str, Any] | None = None, wait_sec: float = 30.0) -> bool:
        """Serialized on-demand / startup launcher for VOICEVOX engine.

        - Uses _vv_start_lock so concurrent /tts requests never spawn duplicate engines.
        - Re-checks /speakers inside the lock before spawning.
        - If polling exceeds wait_sec, leaves the spawned engine alive for subsequent requests.
        """
        target_cfg = cfg if cfg is not None else self.cfg
        if target_cfg.get("backend") != "voicevox":
            return False
        vv_cfg = target_cfg.get("voicevox", {})
        if not vv_cfg.get("auto_start", True):
            return False

        vv_url = str(vv_cfg.get("url", "http://127.0.0.1:50021"))
        with self._vv_start_lock:
            if probe_voicevox_speakers(vv_url, timeout=1.0) is not None:
                self._notify_status_change()
                return True

            with self._lock:
                existing = self._vv_proc
            need_spawn = existing is None or existing.poll() is not None

            if need_spawn:
                exe = find_voicevox_engine_exe(vv_cfg.get("engine_path"))
                if exe is None:
                    return False
                kwargs: dict[str, Any] = {
                    "cwd": str(exe.parent),
                    "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL,
                }
                if os.name == "nt":
                    kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                print(f"[tts-bridge] auto-starting VOICEVOX engine: {exe}", flush=True)
                try:
                    proc = subprocess.Popen([str(exe)], **kwargs)
                except Exception as exc:
                    print(f"[tts-bridge] failed to auto-start VOICEVOX engine: {exc}", file=sys.stderr, flush=True)
                    return False
                with self._lock:
                    self._vv_proc = proc
            else:
                proc = existing

            self._vv_starting = True
            self._notify_status_change()
            try:
                deadline = time.monotonic() + wait_sec
                while time.monotonic() < deadline:
                    if proc is not None and proc.poll() is not None:
                        print(f"[tts-bridge] VOICEVOX engine exited early (rc={proc.returncode})", flush=True)
                        return False
                    if probe_voicevox_speakers(vv_url, timeout=1.0) is not None:
                        print("[tts-bridge] VOICEVOX engine is ready.", flush=True)
                        return True
                    time.sleep(1.0)
                print(
                    "[tts-bridge] VOICEVOX engine still starting after timeout; leaving process running.",
                    flush=True,
                )
                return False
            finally:
                self._vv_starting = False
                self._notify_status_change()

    def _maybe_auto_start_voicevox(self, cfg: dict[str, Any]) -> None:
        """Kick off VOICEVOX auto-start asynchronously when the bridge starts."""
        if cfg.get("backend") != "voicevox":
            return
        if not cfg.get("voicevox", {}).get("auto_start", True):
            return
        threading.Thread(
            target=self.ensure_voicevox_running,
            args=(cfg, 30.0),
            name="VoicevoxAutoStart",
            daemon=True,
        ).start()

    def _stop_managed_voicevox(self) -> None:
        """Terminate ONLY the VOICEVOX engine process spawned by this bridge."""
        with self._lock:
            proc = self._vv_proc
            self._vv_proc = None
        if proc is not None and proc.poll() is None:
            print(f"[tts-bridge] stopping managed VOICEVOX engine (pid={proc.pid})", flush=True)
            try:
                proc.terminate()
                proc.wait(timeout=5.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def ensure_irodori_running(self, cfg: dict[str, Any] | None = None, wait_sec: float = 60.0) -> bool:
        """Serialized on-demand / startup launcher for Windows-native Irodori-TTS-Server.

        - Probes /health first so an already-running server (e.g. WSL2 on port 8088) is never duplicated.
        - Spawns only if %LOCALAPPDATA%\\LocalTTSBridge\\irodori_server is installed.
        - Uses DEVNULL stdio to prevent Windows pipe buffer deadlocks during HF model downloads.
        """
        target_cfg = cfg if cfg is not None else self.cfg
        if target_cfg.get("backend") != "irodori":
            return False
        ir_cfg = target_cfg.get("irodori", {})
        if not ir_cfg.get("auto_start", True):
            return False

        health_base = str(ir_cfg.get("url", "http://127.0.0.1:8088/v1/audio/speech"))
        with self._irodori_start_lock:
            # Port conflict guard: if /health is already responding (e.g. WSL2 instance), reuse it.
            if irodori_setup.probe_irodori_health(health_base, timeout=1.5) is not None:
                self._notify_status_change()
                return True

            with self._lock:
                existing = self._irodori_proc
            need_spawn = existing is None or existing.poll() is not None

            if need_spawn:
                installed = irodori_setup.find_irodori_install()
                if installed is None:
                    return False
                _uv_exe, server_dir = installed
                python_exe, extra_env = irodori_setup.resolve_venv_python(server_dir)
                log_path = server_dir.parent / "irodori_server.log"
                log_handle = None
                try:
                    log_handle = log_path.open("w", encoding="utf-8", errors="replace")
                except OSError:
                    log_handle = None
                kwargs: dict[str, Any] = {
                    "cwd": str(server_dir),
                    "stdin": subprocess.DEVNULL,
                    "stdout": log_handle if log_handle is not None else subprocess.DEVNULL,
                    "stderr": subprocess.STDOUT if log_handle is not None else subprocess.DEVNULL,
                }
                if extra_env:
                    env = os.environ.copy()
                    env.update(extra_env)
                    kwargs["env"] = env
                if os.name == "nt":
                    kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                print(f"[tts-bridge] auto-starting Windows-native Irodori-TTS: {python_exe}", flush=True)
                try:
                    proc = subprocess.Popen(
                        [str(python_exe), "-m", "irodori_openai_tts"],
                        **kwargs,
                    )
                except Exception as exc:
                    print(f"[tts-bridge] failed to auto-start Irodori-TTS: {exc}", file=sys.stderr, flush=True)
                    return False
                finally:
                    if log_handle is not None:
                        log_handle.close()
                with self._lock:
                    self._irodori_proc = proc
            else:
                proc = existing

            self._irodori_starting = True
            self._notify_status_change()
            try:
                deadline = time.monotonic() + wait_sec
                while time.monotonic() < deadline:
                    if proc is not None and proc.poll() is not None:
                        print(f"[tts-bridge] Irodori-TTS exited early (rc={proc.returncode})", flush=True)
                        return False
                    if irodori_setup.probe_irodori_health(health_base, timeout=1.5) is not None:
                        print("[tts-bridge] Irodori-TTS server is ready.", flush=True)
                        return True
                    time.sleep(1.0)
                print(
                    "[tts-bridge] Irodori-TTS still starting after timeout; leaving process running.",
                    flush=True,
                )
                return False
            finally:
                self._irodori_starting = False
                self._notify_status_change()

    def _maybe_auto_start_irodori(self, cfg: dict[str, Any]) -> None:
        """Kick off Windows-native Irodori-TTS auto-start asynchronously when the bridge starts."""
        if cfg.get("backend") != "irodori":
            return
        if not cfg.get("irodori", {}).get("auto_start", True):
            return
        threading.Thread(
            target=self.ensure_irodori_running,
            args=(cfg, 60.0),
            name="IrodoriAutoStart",
            daemon=True,
        ).start()

    def _stop_managed_irodori(self) -> None:
        """Terminate ONLY the Irodori-TTS process spawned by this bridge."""
        with self._lock:
            proc = self._irodori_proc
            self._irodori_proc = None
        if proc is not None and proc.poll() is None:
            print(f"[tts-bridge] stopping managed Irodori-TTS server (pid={proc.pid})", flush=True)
            try:
                proc.terminate()
                proc.wait(timeout=5.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    def _load_resolved(self) -> tuple[Path, Path | None, dict[str, Any], TextNormalizer | None]:
        config_path, copied = server.resolve_config_path(self._explicit_config)
        if copied:
            print(f"[tts-bridge] initialized user config from template: {config_path}", flush=True)
        print(f"[tts-bridge] config: {config_path}", flush=True)

        cfg = server.load_config(config_path)
        if self._host_override:
            cfg["host"] = self._host_override
        if self._port_override:
            cfg["port"] = self._port_override
        if self._backend_override:
            cfg["backend"] = self._backend_override
        if self._speaker_override is not None:
            cfg.setdefault("voicevox", {})["speaker"] = self._speaker_override
        if self._no_warmup:
            cfg.setdefault("irodori", {})["warmup_on_start"] = False

        dict_name = cfg.get("pronunciation_dict") or "pronunciation.json"
        dict_path = server.resolve_pronunciation_path(dict_name, config_path)
        normalizer = TextNormalizer(dict_path) if cfg.get("normalize_text", True) else None
        return config_path, (dict_path if normalizer is not None else None), cfg, normalizer

    def start(self) -> bool:
        with self._lock:
            if self._httpd is not None:
                return True
            try:
                config_path, dict_path, cfg, normalizer = self._load_resolved()
                self.config_path = config_path
                self.pronunciation_path = dict_path
                self.cfg = cfg

                encoder_name, encoder_exec = server.detect_mp3_encoder()
                print(
                    f"[tts-bridge] mp3_encoder: {encoder_name or 'none'}"
                    + (f" ({encoder_exec})" if encoder_exec else ""),
                    flush=True,
                )

                host = str(cfg.get("host", "127.0.0.1"))
                port = int(cfg.get("port", 8080))
                handler_cls = server.make_handler(
                    cfg,
                    normalizer=normalizer,
                    config_path=config_path,
                    pronunciation_path=dict_path,
                    on_voicevox_unavailable=lambda: self.ensure_voicevox_running(cfg, wait_sec=30.0),
                    on_irodori_unavailable=lambda: self.ensure_irodori_running(cfg, wait_sec=60.0),
                )
                httpd = ThreadingHTTPServer((host, port), handler_cls)
                self._httpd = httpd
                self.last_error = None

                def _serve() -> None:
                    try:
                        httpd.serve_forever()
                    finally:
                        httpd.server_close()

                t = threading.Thread(target=_serve, name="LocalTTSBridgeHTTP", daemon=True)
                self._thread = t
                t.start()
                print(
                    f"[tts-bridge] listening on http://{host}:{port} (backend={cfg.get('backend')})",
                    flush=True,
                )
                self._maybe_auto_start_voicevox(cfg)
                self._maybe_auto_start_irodori(cfg)
                started_ok = True
            except Exception as exc:
                self.last_error = str(exc)
                print(f"[tts-bridge] failed to start server: {exc}", file=sys.stderr, flush=True)
                started_ok = False
        self._notify_status_change()
        return started_ok

    def stop(self) -> None:
        with self._lock:
            httpd = self._httpd
            thread = self._thread
            self._httpd = None
            self._thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        self._stop_managed_voicevox()
        self._stop_managed_irodori()
        self._notify_status_change()

    def restart(self) -> bool:
        self.stop()
        return self.start()

    def save_config(self, updated_cfg: dict[str, Any]) -> Path:
        """Persist updated config to the resolved config_path (%APPDATA% or explicit)."""
        if self.config_path is None:
            self.config_path, _ = server.resolve_config_path(self._explicit_config)
        target = self.config_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(updated_cfg, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return target

    def status_summary(self) -> str:
        if self.is_running:
            host = self.cfg.get("host", "127.0.0.1")
            port = self.cfg.get("port", 8080)
            backend = self.cfg.get("backend", "voicevox")
            return f"稼働中: {backend} ({host}:{port})"
        if self.last_error:
            return f"エラー: {self.last_error[:40]}"
        return "停止中"


def _load_tray_icon_image():
    from PIL import Image, ImageDraw

    candidates = [
        server.get_app_dir() / "assets" / "icon.png",
        server.get_app_dir() / "_internal" / "assets" / "icon.png",
    ]
    for path in candidates:
        if path.is_file():
            return Image.open(path).convert("RGBA")

    # Fallback simple green circle
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((4, 4, 60, 60), fill=(34, 168, 96, 255))
    return img


def irodori_voice_to_display(voice_id: str) -> str:
    vid = (voice_id or "").strip()
    if not vid or vid.lower() == "none":
        return IRODORI_NONE_DISPLAY
    return vid


def irodori_display_to_voice(display: str) -> str:
    val = (display or "").strip()
    if not val or val == IRODORI_NONE_DISPLAY or val.lower() == "none":
        return "none"
    return val


def build_settings_config(
    base_cfg: dict[str, Any],
    *,
    backend: str,
    volume: float,
    port: int | None = None,
    lan_expose: bool | None = None,
    vv_speaker: int | None = None,
    vv_auto_start: bool | None = None,
    vv_engine_path: str | None = None,
    ir_voice: str | None = None,
    ir_caption: str | None = None,
) -> dict[str, Any]:
    """Return a deep-copied config dict updated with all UI variables (including hidden groups)."""
    updated = json.loads(json.dumps(base_cfg))
    updated["backend"] = backend.strip()
    updated["volume"] = round(max(0.0, min(2.0, float(volume))), 2)
    if port is not None:
        updated["port"] = int(port)
    if lan_expose is not None:
        updated["host"] = "0.0.0.0" if lan_expose else "127.0.0.1"

    vv = updated.setdefault("voicevox", {})
    if vv_speaker is not None:
        vv["speaker"] = int(vv_speaker)
    if vv_auto_start is not None:
        vv["auto_start"] = bool(vv_auto_start)
    if vv_engine_path is not None:
        vv["engine_path"] = vv_engine_path.strip()

    ir = updated.setdefault("irodori", {})
    if ir_voice is not None:
        ir["voice"] = irodori_display_to_voice(ir_voice)
    if ir_caption is not None:
        ir["caption"] = ir_caption.strip()

    return updated


def check_test_playback_prereq(preview_cfg: dict[str, Any]) -> str | None:
    """Return a user-friendly error message if local Irodori is neither running nor installed."""
    if preview_cfg.get("backend") != "irodori":
        return None
    ir_url = str(preview_cfg.get("irodori", {}).get("url", "http://127.0.0.1:8088/v1/audio/speech"))
    is_local = "127.0.0.1" in ir_url or "localhost" in ir_url
    if not is_local:
        return None
    if irodori_setup.probe_irodori_health(ir_url, timeout=1.0) is not None:
        return None
    if irodori_setup.find_irodori_install() is None:
        return (
            "Irodori-TTS が未導入または未起動です。\n"
            "トレイメニューの「Irodori-TTS 導入ウィザード...」から導入するか、"
            "手動で Irodori-TTS-Server を起動してください。"
        )
    return None


def play_wav_bytes(wav_bytes: bytes) -> None:
    """Play PCM WAV bytes synchronously from memory using Windows winsound."""
    if os.name != "nt":
        raise RuntimeError("テスト再生は Windows 環境のみ対応しています。")
    import winsound

    winsound.PlaySound(wav_bytes, winsound.SND_MEMORY)


def stop_wav_playback() -> None:
    if os.name == "nt":
        try:
            import winsound

            winsound.PlaySound(None, 0)
        except Exception:
            pass


def build_ref_voice_take_config(
    base_cfg: dict[str, Any],
    *,
    caption: str,
    seed: int,
) -> dict[str, Any]:
    """Build a dedicated Irodori config for generating a single reference voice take.

    Forces:
      - backend = "irodori", volume = 1.0 (never bake user slider gain into reference WAV)
      - voice = "none", chunking_enabled = False (keep consistent voice identity across 2-3 sentences)
      - distinct per-take seed, trim_tail = True
    """
    cfg = json.loads(json.dumps(base_cfg))
    cfg["backend"] = "irodori"
    cfg["volume"] = 1.0
    ir = cfg.setdefault("irodori", {})
    ir.setdefault("url", "http://127.0.0.1:8088/v1/audio/speech")
    ir.setdefault("health_url", "http://127.0.0.1:8088/health")
    ir.setdefault("model", "irodori-tts")
    ir["voice"] = "none"
    ir["caption"] = caption.strip()
    ir["chunking_enabled"] = False
    ir["trim_tail"] = True
    ir["seed"] = int(seed)
    return cfg


def _wav_duration_seconds(wav_bytes: bytes) -> float | None:
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            rate = wf.getframerate()
            if rate > 0:
                return wf.getnframes() / float(rate)
    except Exception:
        pass
    return None


def open_ref_voice_creator_dialog(
    parent,
    controller: BridgeServerController,
    raw_cfg: dict[str, Any],
    *,
    on_saved=None,
) -> None:
    """Open modal dialog to generate, audition, and save a new Irodori reference voice WAV."""
    import tkinter as tk
    from tkinter import messagebox, ttk

    dlg = tk.Toplevel(parent)
    dlg.title("参照音声の作成 (Irodori-TTS)")
    dlg.resizable(False, False)
    dlg.transient(parent)
    dlg.grab_set()

    ico_candidates = [
        server.get_app_dir() / "assets" / "icon.ico",
        server.get_app_dir() / "_internal" / "assets" / "icon.ico",
    ]
    for ico in ico_candidates:
        if ico.is_file():
            try:
                dlg.iconbitmap(str(ico))
            except Exception:
                pass
            break

    frm = ttk.Frame(dlg, padding=14)
    frm.grid(row=0, column=0, sticky="nsew")
    frm.columnconfigure(1, weight=1)

    ttk.Label(
        frm,
        text="caption から新しい参照音声（複数テイク）を生成し、試聴して保存できます。",
        font=("", 9, "bold"),
        wraplength=500,
        justify="left",
    ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))

    # Caption input (empty by default + clear example below)
    ttk.Label(frm, text="作りたい声 (caption):").grid(row=1, column=0, sticky="nw", pady=4)
    cap_text = tk.Text(frm, height=3, width=48, wrap="word", font=("", 9))
    cap_text.grid(row=1, column=1, sticky="ew", pady=4, padx=(8, 0))
    ttk.Label(
        frm,
        text="例: 落ち着いた低い男性の声。アナウンサーのように明瞭で丁寧な話し方。",
        foreground="#555555",
        wraplength=390,
        justify="left",
    ).grid(row=2, column=1, sticky="w", padx=(8, 0), pady=(0, 6))

    # Material text input (2-3 sentences ~10s default, editable)
    ttk.Label(frm, text="生成用素材文:").grid(row=3, column=0, sticky="nw", pady=4)
    mat_text = tk.Text(frm, height=4, width=48, wrap="word", font=("", 9))
    mat_text.insert("1.0", DEFAULT_REF_VOICE_TEXT)
    mat_text.grid(row=3, column=1, sticky="ew", pady=4, padx=(8, 0))
    ttk.Label(
        frm,
        text="目安: 2〜3文・10秒前後（短文では声が定まりにくいため、このままか長めの文を推奨）",
        foreground="#555555",
        wraplength=390,
        justify="left",
    ).grid(row=4, column=1, sticky="w", padx=(8, 0), pady=(0, 8))

    # Generate controls
    gen_row = ttk.Frame(frm)
    gen_row.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(0, 6))
    gen_btn = ttk.Button(gen_row, text=f"{REF_VOICE_TAKE_COUNT} テイク生成", width=16)
    cancel_btn = ttk.Button(gen_row, text="キャンセル", width=10, state="disabled")
    status_var = tk.StringVar(value="caption を入力して「3 テイク生成」を押してください。")
    gen_btn.pack(side="left")
    cancel_btn.pack(side="left", padx=(6, 0))
    ttk.Label(gen_row, textvariable=status_var, foreground="#444444", wraplength=320).pack(
        side="left", padx=(10, 0)
    )

    # Takes list (3 takes)
    takes_group = ttk.LabelFrame(frm, text="生成テイク（試聴して 1 つ選択）", padding=8)
    takes_group.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(4, 8))
    takes_group.columnconfigure(1, weight=1)

    selected_take_var = tk.IntVar(value=-1)
    takes_wav: list[bytes | None] = [None] * REF_VOICE_TAKE_COUNT
    take_radios: list[ttk.Radiobutton] = []
    take_info_vars: list[tk.StringVar] = []
    take_play_btns: list[ttk.Button] = []

    playing_state = {"active": False}
    gen_state: dict[str, Any] = {"active": False, "caption": ""}
    cancel_event = threading.Event()

    def _play_take(idx: int) -> None:
        wav_data = takes_wav[idx]
        if not wav_data or playing_state["active"]:
            return
        playing_state["active"] = True
        for b in take_play_btns:
            b.configure(state="disabled")
        status_var.set(f"テイク {idx + 1} を再生中...")

        def _play_worker() -> None:
            try:
                play_wav_bytes(wav_data)
                if dlg.winfo_exists():
                    dlg.after(0, lambda: status_var.set(f"テイク {idx + 1} の再生完了"))
            except Exception as exc:
                err_msg = str(exc)
                if dlg.winfo_exists():
                    dlg.after(
                        0,
                        lambda: messagebox.showerror("試聴エラー", f"音声の再生に失敗しました:\n{err_msg}", parent=dlg),
                    )
            finally:
                def _restore() -> None:
                    playing_state["active"] = False
                    if not dlg.winfo_exists():
                        return
                    for j, btn in enumerate(take_play_btns):
                        btn.configure(state="normal" if takes_wav[j] is not None else "disabled")

                if dlg.winfo_exists():
                    dlg.after(0, _restore)

        threading.Thread(target=_play_worker, name="RefVoiceAudition", daemon=True).start()

    for i in range(REF_VOICE_TAKE_COUNT):
        rb = ttk.Radiobutton(
            takes_group,
            text=f"テイク {i + 1}",
            variable=selected_take_var,
            value=i,
            state="disabled",
        )
        rb.grid(row=i, column=0, sticky="w", pady=2)
        info_v = tk.StringVar(value="未生成")
        ttk.Label(takes_group, textvariable=info_v, foreground="#555555").grid(
            row=i, column=1, sticky="w", padx=(10, 8), pady=2
        )
        pbtn = ttk.Button(
            takes_group,
            text="試聴",
            width=8,
            state="disabled",
            command=lambda idx=i: _play_take(idx),
        )
        pbtn.grid(row=i, column=2, sticky="e", pady=2)
        take_radios.append(rb)
        take_info_vars.append(info_v)
        take_play_btns.append(pbtn)

    # Save row
    save_group = ttk.LabelFrame(frm, text="選択したテイクを参照音声として保存", padding=8)
    save_group.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(0, 8))
    save_group.columnconfigure(1, weight=1)

    ttk.Label(save_group, text="名前:").grid(row=0, column=0, sticky="w", pady=2)
    name_var = tk.StringVar(value="")
    ttk.Entry(save_group, textvariable=name_var, width=28).grid(row=0, column=1, sticky="ew", padx=(8, 8), pady=2)
    save_btn = ttk.Button(save_group, text="保存して反映", width=14, state="disabled")
    save_btn.grid(row=0, column=2, sticky="e", pady=2)
    ttk.Label(
        save_group,
        text="半角英数字・_・- のみ使用可（例: male_announcer）。voices フォルダへ WAV 保存します。",
        foreground="#555555",
    ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

    def _on_generate() -> None:
        if gen_state["active"]:
            return
        caption = cap_text.get("1.0", "end-1c").strip()
        if not caption:
            messagebox.showwarning("入力エラー", "作りたい声の caption を入力してください。", parent=dlg)
            return
        material = mat_text.get("1.0", "end-1c").strip()
        if not material:
            messagebox.showwarning("入力エラー", "生成に使う素材文を入力してください。", parent=dlg)
            return

        check_cfg = build_ref_voice_take_config(raw_cfg, caption=caption, seed=1)
        prereq_err = check_test_playback_prereq(check_cfg)
        if prereq_err is not None:
            messagebox.showwarning("生成できません", prereq_err, parent=dlg)
            return

        gen_state["active"] = True
        gen_state["caption"] = caption
        cancel_event.clear()
        gen_btn.configure(state="disabled")
        cancel_btn.configure(state="normal")
        save_btn.configure(state="disabled")
        selected_take_var.set(-1)
        for i in range(REF_VOICE_TAKE_COUNT):
            takes_wav[i] = None
            take_radios[i].configure(state="disabled")
            take_play_btns[i].configure(state="disabled")
            take_info_vars[i].set("待機中...")
        status_var.set("Irodori-TTS を確認中...")

        # Pick distinct random seeds for take diversity
        seeds = random.sample(range(1, 2**31 - 1), REF_VOICE_TAKE_COUNT)
        ir_url = str(check_cfg.get("irodori", {}).get("url", "http://127.0.0.1:8088/v1/audio/speech"))
        timeout_sec = float(check_cfg.get("irodori", {}).get("warmup_timeout_sec", 300))

        def _worker() -> None:
            try:
                if irodori_setup.probe_irodori_health(ir_url, timeout=1.0) is None:
                    if dlg.winfo_exists():
                        dlg.after(
                            0,
                            lambda: status_var.set("Irodori-TTS サーバーを起動中...（最大 60 秒）"),
                        )
                    started = controller.ensure_irodori_running(check_cfg, wait_sec=60.0)
                    if not started:
                        raise RuntimeError(
                            "Irodori-TTS サーバーを起動できませんでした。\n"
                            "導入ウィザードで導入済みか、またはサーバーが起動しているか確認してください。"
                        )

                norm = None
                if check_cfg.get("normalize_text", True):
                    cfg_path = controller.config_path
                    if cfg_path is None:
                        cfg_path, _ = server.resolve_config_path(controller._explicit_config)
                    dict_name = str(check_cfg.get("pronunciation_dict") or "pronunciation.json")
                    dict_path = controller.pronunciation_path or server.resolve_pronunciation_path(
                        dict_name, cfg_path
                    )
                    norm = TextNormalizer(dict_path)

                for i, seed in enumerate(seeds):
                    if cancel_event.is_set() or not dlg.winfo_exists():
                        break
                    if dlg.winfo_exists():
                        dlg.after(
                            0,
                            lambda idx=i: (
                                status_var.set(f"テイク {idx + 1}/{REF_VOICE_TAKE_COUNT} を生成中..."),
                                take_info_vars[idx].set("生成中..."),
                            ),
                        )
                    take_cfg = build_ref_voice_take_config(raw_cfg, caption=caption, seed=seed)
                    wav_bytes = server.synthesize_audio(
                        material,
                        take_cfg,
                        normalizer=norm,
                        output_format="wav",
                        timeout_override=timeout_sec,
                        on_irodori_unavailable=lambda tc=take_cfg: controller.ensure_irodori_running(
                            tc, wait_sec=60.0
                        ),
                    )
                    dur = _wav_duration_seconds(wav_bytes)
                    dur_label = f"生成完了（約 {dur:.1f} 秒 / seed={seed}）" if dur is not None else f"生成完了（seed={seed}）"

                    def _on_take_ready(idx: int = i, data: bytes = wav_bytes, label: str = dur_label) -> None:
                        if not dlg.winfo_exists():
                            return
                        takes_wav[idx] = data
                        take_info_vars[idx].set(label)
                        take_radios[idx].configure(state="normal")
                        if not playing_state["active"]:
                            take_play_btns[idx].configure(state="normal")
                        if selected_take_var.get() < 0:
                            selected_take_var.set(idx)
                        save_btn.configure(state="normal")

                    if dlg.winfo_exists():
                        dlg.after(0, _on_take_ready)

                def _on_done() -> None:
                    gen_state["active"] = False
                    if not dlg.winfo_exists():
                        return
                    gen_btn.configure(state="normal")
                    cancel_btn.configure(state="disabled")
                    if cancel_event.is_set():
                        status_var.set("生成をキャンセルしました。")
                    else:
                        status_var.set("生成完了！各テイクを試聴し、気に入ったものを保存してください。")

                if dlg.winfo_exists():
                    dlg.after(0, _on_done)
            except Exception as exc:
                err_msg = str(exc)

                def _on_err() -> None:
                    gen_state["active"] = False
                    if not dlg.winfo_exists():
                        return
                    gen_btn.configure(state="normal")
                    cancel_btn.configure(state="disabled")
                    status_var.set(f"エラー: {err_msg[:70]}")
                    messagebox.showerror("生成エラー", f"参照音声の生成に失敗しました:\n{err_msg}", parent=dlg)

                if dlg.winfo_exists():
                    dlg.after(0, _on_err)

        threading.Thread(target=_worker, name="RefVoiceGenerator", daemon=True).start()

    def _on_cancel_gen() -> None:
        cancel_event.set()
        cancel_btn.configure(state="disabled")
        status_var.set("現在のテイク完了後にキャンセルします...")

    def _on_save_voice() -> None:
        idx = selected_take_var.get()
        if idx < 0 or idx >= REF_VOICE_TAKE_COUNT or takes_wav[idx] is None:
            messagebox.showwarning("未選択", "保存するテイクを選択してください。", parent=dlg)
            return
        try:
            vid = irodori_setup.validate_irodori_voice_name(name_var.get())
        except ValueError as exc:
            messagebox.showerror("名前のエラー", str(exc), parent=dlg)
            return

        overwrite = False
        if irodori_setup.irodori_voice_exists(vid):
            overwrite = messagebox.askyesno(
                "上書き確認",
                f"参照音声 '{vid}' は既に存在します。\n上書きしてもよろしいですか？",
                parent=dlg,
            )
            if not overwrite:
                return

        try:
            saved_path = irodori_setup.save_irodori_voice(
                vid,
                takes_wav[idx],  # type: ignore[arg-type]
                overwrite=overwrite,
            )
        except Exception as exc:
            messagebox.showerror("保存エラー", f"参照音声の保存に失敗しました:\n{exc}", parent=dlg)
            return

        stop_wav_playback()
        saved_caption = cap_text.get("1.0", "end-1c").strip() or str(gen_state.get("caption", "")).strip()
        if on_saved is not None:
            on_saved(vid, saved_caption)
        messagebox.showinfo(
            "保存完了",
            f"参照音声 '{vid}' を保存しました。\n({saved_path})\n\n"
            "設定画面の参照音声と声質 (caption) に反映されています。",
            parent=dlg,
        )
        dlg.destroy()

    def _on_close() -> None:
        cancel_event.set()
        stop_wav_playback()
        dlg.destroy()

    gen_btn.configure(command=_on_generate)
    cancel_btn.configure(command=_on_cancel_gen)
    save_btn.configure(command=_on_save_voice)

    close_row = ttk.Frame(frm)
    close_row.grid(row=8, column=0, columnspan=2, sticky="e")
    ttk.Button(close_row, text="閉じる", command=_on_close).pack(side="right")

    dlg.protocol("WM_DELETE_WINDOW", _on_close)
    dlg.wait_window()


def open_settings_dialog(controller: BridgeServerController, on_saved=None) -> None:
    """Open the tkinter simple settings dialog."""
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    cfg_path = controller.config_path
    if cfg_path is None:
        cfg_path, _ = server.resolve_config_path(controller._explicit_config)
    raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    vv_cfg = raw_cfg.setdefault("voicevox", {})
    vv_url = str(vv_cfg.get("url", "http://127.0.0.1:50021"))
    speakers = probe_voicevox_speakers(vv_url)

    ir_cfg = raw_cfg.setdefault("irodori", {})
    ir_url = str(ir_cfg.get("url", "http://127.0.0.1:8088/v1/audio/speech"))
    ir_api_key = str(ir_cfg.get("api_key", ""))
    ir_voices, ir_voice_source = irodori_setup.list_irodori_voices(ir_url, api_key=ir_api_key)

    root = tk.Tk()
    root.title(f"LocalTTSBridge 設定 (v{server.APP_VERSION})")
    root.resizable(False, False)

    ico_candidates = [
        server.get_app_dir() / "assets" / "icon.ico",
        server.get_app_dir() / "_internal" / "assets" / "icon.ico",
    ]
    for ico in ico_candidates:
        if ico.is_file():
            try:
                root.iconbitmap(str(ico))
            except Exception:
                pass
            break

    frm = ttk.Frame(root, padding=16)
    frm.grid(row=0, column=0, sticky="nsew")
    frm.columnconfigure(1, weight=1)

    # --- Common section (always visible) ---
    ttk.Label(frm, text="TTS バックエンド:").grid(row=0, column=0, sticky="w", pady=4)
    backend_var = tk.StringVar(value=str(raw_cfg.get("backend", "voicevox")))
    backend_cb = ttk.Combobox(
        frm,
        textvariable=backend_var,
        values=("voicevox", "irodori", "openai_compat"),
        state="readonly",
        width=32,
    )
    backend_cb.grid(row=0, column=1, sticky="ew", pady=4, padx=(8, 0))

    ttk.Label(frm, text="音量:").grid(row=1, column=0, sticky="w", pady=4)
    vol_var = tk.DoubleVar(value=server.get_effective_volume(raw_cfg))
    vol_frame = ttk.Frame(frm)
    vol_frame.grid(row=1, column=1, sticky="ew", pady=4, padx=(8, 0))
    vol_val_label = ttk.Label(vol_frame, text=f"{vol_var.get():.2f}", width=5)
    vol_val_label.pack(side="right", padx=(6, 0))

    def _on_vol_change(val_str: str) -> None:
        vol_val_label.config(text=f"{float(val_str):.2f}")

    ttk.Scale(
        vol_frame,
        from_=0.0,
        to=2.0,
        orient="horizontal",
        variable=vol_var,
        command=_on_vol_change,
    ).pack(side="left", fill="x", expand=True)

    ttk.Label(frm, text="待ち受けポート:").grid(row=2, column=0, sticky="w", pady=4)
    port_var = tk.StringVar(value=str(raw_cfg.get("port", 8080)))
    ttk.Entry(frm, textvariable=port_var, width=12).grid(row=2, column=1, sticky="w", pady=4, padx=(8, 0))

    lan_var = tk.BooleanVar(value=(str(raw_cfg.get("host", "127.0.0.1")) == "0.0.0.0"))
    ttk.Checkbutton(
        frm,
        text="LAN 公開（M5Stack ガジェット等から使う場合）",
        variable=lan_var,
    ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 8))

    # --- Backend-specific group: VOICEVOX ---
    vv_group = ttk.LabelFrame(frm, text="VOICEVOX 設定", padding=10)
    vv_group.columnconfigure(1, weight=1)

    ttk.Label(vv_group, text="話者:").grid(row=0, column=0, sticky="w", pady=4)
    current_speaker = int(vv_cfg.get("speaker", 0))
    speaker_var = tk.StringVar()
    if speakers:
        labels = [label for _, label in speakers]
        id_by_label = {label: sid for sid, label in speakers}
        selected = next((label for sid, label in speakers if sid == current_speaker), labels[0])
        speaker_var.set(selected)
        speaker_widget = ttk.Combobox(
            vv_group,
            textvariable=speaker_var,
            values=labels,
            state="readonly",
            width=30,
        )
        speaker_widget.grid(row=0, column=1, sticky="ew", pady=4, padx=(8, 0))
        vv_status_text = f"VOICEVOX 検出済み ({len(speakers)} スタイル)"
    else:
        id_by_label = {}
        speaker_var.set(str(current_speaker))
        speaker_widget = ttk.Entry(vv_group, textvariable=speaker_var, width=32)
        speaker_widget.grid(row=0, column=1, sticky="ew", pady=4, padx=(8, 0))
        vv_status_text = "VOICEVOX 未起動（話者 ID を数値で入力）"

    vv_info_frame = ttk.Frame(vv_group)
    vv_info_frame.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=(0, 4))
    ttk.Label(vv_info_frame, text=vv_status_text, foreground="#555555").pack(side="left")
    if not speakers:
        ttk.Button(
            vv_info_frame,
            text="VOICEVOX を入手",
            command=lambda: webbrowser.open(VOICEVOX_DOWNLOAD_URL),
        ).pack(side="right", padx=(8, 0))

    vv_auto_var = tk.BooleanVar(value=bool(vv_cfg.get("auto_start", True)))
    ttk.Checkbutton(
        vv_group,
        text="VOICEVOX エンジンを自動起動する",
        variable=vv_auto_var,
    ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(2, 4))

    ttk.Label(vv_group, text="run.exe:").grid(row=3, column=0, sticky="w", pady=4)
    vv_path_var = tk.StringVar(value=str(vv_cfg.get("engine_path", "")))
    vv_path_frame = ttk.Frame(vv_group)
    vv_path_frame.grid(row=3, column=1, sticky="ew", pady=4, padx=(8, 0))
    ttk.Entry(vv_path_frame, textvariable=vv_path_var, width=22).pack(side="left", fill="x", expand=True)

    def _browse_vv_exe() -> None:
        chosen = filedialog.askopenfilename(
            parent=root,
            title="VOICEVOX エンジン (run.exe) を選択",
            filetypes=[("VOICEVOX Engine", "run.exe"), ("Executable", "*.exe"), ("All files", "*.*")],
        )
        if chosen:
            vv_path_var.set(chosen)

    ttk.Button(vv_path_frame, text="参照...", command=_browse_vv_exe, width=7).pack(side="right", padx=(4, 0))

    # --- Backend-specific group: Irodori-TTS ---
    ir_group = ttk.LabelFrame(frm, text="Irodori-TTS 設定", padding=10)
    ir_group.columnconfigure(1, weight=1)

    ttk.Label(ir_group, text="参照音声 (voice):").grid(row=0, column=0, sticky="w", pady=4)
    current_ir_voice = str(ir_cfg.get("voice", "none")).strip() or "none"
    ir_voice_var = tk.StringVar(value=irodori_voice_to_display(current_ir_voice))

    def _build_voice_values(voice_ids: list[str], keep_id: str) -> list[str]:
        vals: list[str] = []
        for vid in voice_ids:
            disp = irodori_voice_to_display(vid)
            if disp not in vals:
                vals.append(disp)
        cur_disp = irodori_voice_to_display(keep_id)
        if cur_disp not in vals:
            vals.append(cur_disp)
        return vals

    ir_voice_frame = ttk.Frame(ir_group)
    ir_voice_frame.grid(row=0, column=1, sticky="ew", pady=4, padx=(8, 0))
    ir_voice_cb = ttk.Combobox(
        ir_voice_frame,
        textvariable=ir_voice_var,
        values=_build_voice_values(ir_voices, current_ir_voice),
        state="normal",
        width=24,
    )
    ir_voice_cb.pack(side="left", fill="x", expand=True)

    ir_source_var = tk.StringVar()

    def _update_ir_source_label(src: str, count: int) -> None:
        if src == "api":
            ir_source_var.set(f"起動中サーバーから取得 ({max(0, count - 1)} 件の参照音声)")
        elif src == "local":
            ir_source_var.set(f"ローカル voices フォルダから取得 ({max(0, count - 1)} 件)")
        else:
            ir_source_var.set("参照音声ファイル未検出（none または手入力可）")

    _update_ir_source_label(ir_voice_source, len(ir_voices))

    def _reload_ir_voices(select_voice: str | None = None) -> None:
        ids, src = irodori_setup.list_irodori_voices(ir_url, api_key=ir_api_key)
        target_id = select_voice if select_voice is not None else irodori_display_to_voice(ir_voice_var.get())
        ir_voice_cb.configure(values=_build_voice_values(ids, target_id))
        if select_voice is not None:
            ir_voice_var.set(irodori_voice_to_display(select_voice))
        _update_ir_source_label(src, len(ids))
        _sync_ir_none_warning()

    def _open_ref_creator() -> None:
        def _on_ref_saved(saved_vid: str, saved_caption: str) -> None:
            _reload_ir_voices(select_voice=saved_vid)
            if saved_caption:
                ir_caption_text.delete("1.0", "end")
                ir_caption_text.insert("1.0", saved_caption)

        open_ref_voice_creator_dialog(
            root,
            controller,
            raw_cfg,
            on_saved=_on_ref_saved,
        )

    ttk.Button(ir_voice_frame, text="再読込", command=_reload_ir_voices, width=7).pack(side="right", padx=(4, 0))
    ttk.Button(ir_voice_frame, text="参照音声を作成...", command=_open_ref_creator).pack(side="right", padx=(4, 0))
    ttk.Label(ir_group, textvariable=ir_source_var, foreground="#555555").grid(
        row=1, column=1, sticky="w", padx=(8, 0), pady=(0, 4)
    )

    ir_none_warn_label = ttk.Label(
        ir_group,
        text=(
            "⚠ 参照音声が「なし」だと声質が不安定になり品質が大きく下がります。"
            "「参照音声を作成...」から参照音声を作ることをおすすめします。"
        ),
        foreground="#b00020",
        wraplength=390,
        justify="left",
    )

    def _sync_ir_none_warning(*_args) -> None:
        if irodori_display_to_voice(ir_voice_var.get()) == "none":
            ir_none_warn_label.grid(row=2, column=0, columnspan=2, sticky="w", pady=(0, 6))
        else:
            ir_none_warn_label.grid_remove()
        root.update_idletasks()

    ir_voice_cb.bind("<<ComboboxSelected>>", _sync_ir_none_warning)
    ir_voice_var.trace_add("write", _sync_ir_none_warning)
    _sync_ir_none_warning()

    ttk.Label(ir_group, text="声質 (caption):").grid(row=3, column=0, sticky="nw", pady=4)
    ir_caption_text = tk.Text(ir_group, height=3, width=36, wrap="word", font=("", 9))
    ir_caption_text.insert("1.0", str(ir_cfg.get("caption", "")))
    ir_caption_text.grid(row=3, column=1, sticky="ew", pady=4, padx=(8, 0))

    ttk.Label(
        ir_group,
        text=(
            "※ 声の性別・年齢は参照音声で決まります。"
            "caption は参照音声の範囲で、話し方の雰囲気を調整するためのものです。"
        ),
        foreground="#555555",
        wraplength=390,
        justify="left",
    ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(2, 0))

    # --- Dynamic backend group switching ---
    def _sync_backend_groups(*_args) -> None:
        b = backend_var.get().strip()
        vv_group.grid_remove()
        ir_group.grid_remove()
        if b == "voicevox":
            vv_group.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        elif b == "irodori":
            ir_group.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        root.update_idletasks()

    backend_cb.bind("<<ComboboxSelected>>", _sync_backend_groups)
    _sync_backend_groups()

    # --- Test Utterance & Playback (shared across all backends) ---
    test_group = ttk.LabelFrame(frm, text="テスト発話（保存前の設定で試聴）", padding=10)
    test_group.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(0, 8))
    test_group.columnconfigure(0, weight=1)

    test_text_var = tk.StringVar(value="")
    test_entry = ttk.Entry(test_group, textvariable=test_text_var, width=34)
    test_entry.grid(row=0, column=0, sticky="ew", pady=(0, 4))

    test_status_var = tk.StringVar(value=f"空欄時は「{DEFAULT_TEST_TEXT}」を再生します")
    test_btn = ttk.Button(test_group, text="テスト再生", width=12)
    test_btn.grid(row=0, column=1, sticky="e", padx=(8, 0), pady=(0, 4))
    ttk.Label(test_group, textvariable=test_status_var, foreground="#555555", wraplength=380).grid(
        row=1, column=0, columnspan=2, sticky="w"
    )

    test_state = {"active": False}

    def _collect_speaker_val(*, strict: bool) -> int | None:
        sp_raw = speaker_var.get().strip()
        if sp_raw in id_by_label:
            return id_by_label[sp_raw]
        try:
            return int(sp_raw)
        except ValueError:
            if strict:
                raise
            return int(vv_cfg.get("speaker", 0))

    def _set_test_ui(active: bool, status_text: str) -> None:
        if not root.winfo_exists():
            return
        test_state["active"] = active
        test_btn.configure(state="disabled" if active else "normal")
        test_status_var.set(status_text)

    def _on_test_play() -> None:
        if test_state["active"]:
            return
        utterance = test_text_var.get().strip() or DEFAULT_TEST_TEXT
        preview_cfg = build_settings_config(
            raw_cfg,
            backend=backend_var.get().strip(),
            volume=float(vol_var.get()),
            vv_speaker=_collect_speaker_val(strict=False),
            vv_auto_start=bool(vv_auto_var.get()),
            vv_engine_path=vv_path_var.get(),
            ir_voice=ir_voice_var.get(),
            ir_caption=ir_caption_text.get("1.0", "end-1c"),
        )

        prereq_err = check_test_playback_prereq(preview_cfg)
        if prereq_err is not None:
            messagebox.showwarning("テスト再生できません", prereq_err, parent=root)
            return

        _set_test_ui(True, "準備中...")

        def _worker() -> None:
            try:
                backend_name = preview_cfg.get("backend", "voicevox")
                if backend_name == "voicevox" and probe_voicevox_speakers(vv_url, timeout=0.8) is None:
                    root.after(0, lambda: _set_test_ui(True, "VOICEVOX エンジン起動中..."))
                elif backend_name == "irodori" and irodori_setup.probe_irodori_health(ir_url, timeout=0.8) is None:
                    root.after(
                        0,
                        lambda: _set_test_ui(
                            True,
                            "Irodori-TTS 起動中...（初回はモデル取得で数分かかる場合があります）",
                        ),
                    )

                norm = None
                if preview_cfg.get("normalize_text", True):
                    dict_name = str(preview_cfg.get("pronunciation_dict") or "pronunciation.json")
                    dict_path = controller.pronunciation_path or server.resolve_pronunciation_path(
                        dict_name, cfg_path
                    )
                    norm = TextNormalizer(dict_path)

                root.after(0, lambda: _set_test_ui(True, "音声を生成中..."))
                test_timeout = (
                    float(preview_cfg.get("irodori", {}).get("warmup_timeout_sec", 300))
                    if backend_name == "irodori"
                    else None
                )
                wav_bytes = server.synthesize_audio(
                    utterance,
                    preview_cfg,
                    normalizer=norm,
                    output_format="wav",
                    timeout_override=test_timeout,
                    on_voicevox_unavailable=lambda: controller.ensure_voicevox_running(preview_cfg, wait_sec=30.0),
                    on_irodori_unavailable=lambda: controller.ensure_irodori_running(preview_cfg, wait_sec=60.0),
                )
                root.after(0, lambda: _set_test_ui(True, "再生中..."))
                play_wav_bytes(wav_bytes)
                root.after(0, lambda: _set_test_ui(False, "再生完了"))
            except Exception as exc:
                err_msg = str(exc)
                root.after(0, lambda: _set_test_ui(False, f"エラー: {err_msg[:80]}"))
                root.after(
                    0,
                    lambda: messagebox.showerror("テスト再生エラー", f"音声の生成または再生に失敗しました:\n{err_msg}", parent=root)
                    if root.winfo_exists()
                    else None,
                )

        threading.Thread(target=_worker, name="SettingsTestPlay", daemon=True).start()

    test_btn.configure(command=_on_test_play)

    # Config path display
    ttk.Label(
        frm,
        text=f"設定ファイル: {cfg_path}",
        foreground="#666666",
        wraplength=420,
    ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(2, 8))

    def _on_close() -> None:
        stop_wav_playback()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", _on_close)

    def _on_save() -> None:
        try:
            port_val = int(port_var.get().strip())
            if not (1 <= port_val <= 65535):
                raise ValueError("ポート番号は 1〜65535 の範囲で指定してください。")
        except ValueError as exc:
            messagebox.showerror("入力エラー", str(exc), parent=root)
            return

        selected_backend = backend_var.get().strip()
        try:
            speaker_val = _collect_speaker_val(strict=(selected_backend == "voicevox"))
        except ValueError:
            messagebox.showerror("入力エラー", "VOICEVOX 話者 ID は整数で入力してください。", parent=root)
            return

        updated_cfg = build_settings_config(
            raw_cfg,
            backend=selected_backend,
            volume=float(vol_var.get()),
            port=port_val,
            lan_expose=bool(lan_var.get()),
            vv_speaker=speaker_val,
            vv_auto_start=bool(vv_auto_var.get()),
            vv_engine_path=vv_path_var.get(),
            ir_voice=ir_voice_var.get(),
            ir_caption=ir_caption_text.get("1.0", "end-1c"),
        )

        try:
            controller.save_config(updated_cfg)
        except Exception as exc:
            messagebox.showerror("保存エラー", f"設定の保存に失敗しました:\n{exc}", parent=root)
            return

        # Clear CLI overrides so saved settings take effect on restart
        controller._host_override = None
        controller._port_override = None
        controller._backend_override = None
        controller._speaker_override = None

        stop_wav_playback()
        ok = controller.restart()
        if on_saved:
            on_saved()
        if ok:
            root.destroy()
        else:
            messagebox.showerror(
                "再起動エラー",
                f"設定は保存されましたが、サーバーの再起動に失敗しました:\n{controller.last_error}",
                parent=root,
            )

    btn_frame = ttk.Frame(frm)
    btn_frame.grid(row=7, column=0, columnspan=2, sticky="e", pady=(4, 0))
    ttk.Button(btn_frame, text="キャンセル", command=_on_close).pack(side="right", padx=(8, 0))
    ttk.Button(btn_frame, text="保存して再起動", command=_on_save).pack(side="right")

    root.mainloop()


def open_irodori_wizard_dialog(
    controller: BridgeServerController,
    on_installed=None,
) -> None:
    """Open the GPU-judged Irodori-TTS Windows-native setup wizard (tkinter)."""
    import tkinter as tk
    from tkinter import messagebox, scrolledtext, ttk

    elig = irodori_setup.check_irodori_eligibility()
    already_installed = irodori_setup.find_irodori_install() is not None

    root = tk.Tk()
    root.title("Irodori-TTS 導入ウィザード (Windows ネイティブ)")
    root.resizable(True, True)
    root.geometry("620x480")

    frm = ttk.Frame(root, padding=14)
    frm.pack(fill="both", expand=True)

    ttk.Label(
        frm,
        text="Irodori-TTS (Windows ネイティブ・WSL2 不要) 導入チェック",
        font=("", 11, "bold"),
    ).pack(anchor="w", pady=(0, 8))

    info_lines: list[str] = []
    if elig.gpu is not None:
        info_lines.append(
            f"検出 GPU: {elig.gpu.name} / VRAM: {elig.gpu.vram_mib} MiB / "
            f"ドライバ: {elig.gpu.driver_version} (Compute {elig.gpu.compute_cap})"
        )
    else:
        info_lines.append("検出 GPU: なし（NVIDIA GPU / nvidia-smi 未検出）")
    info_lines.append(
        f"インストール先: {irodori_setup.get_irodori_install_dir()} "
        f"（空き容量: {elig.free_disk_gb:.1f} GB / 必要目安: {irodori_setup.MIN_FREE_DISK_GB:.0f} GB 以上）"
    )
    info_lines.append(
        "現在の導入状態: インストール済み" if already_installed else "現在の導入状態: 未インストール"
    )
    ttk.Label(frm, text="\n".join(info_lines), justify="left").pack(anchor="w", pady=(0, 8))

    if not elig.eligible:
        reason_box = ttk.LabelFrame(frm, text="この PC ではローカル導入できません", padding=10)
        reason_box.pack(fill="x", pady=(0, 10))
        ttk.Label(
            reason_box,
            text="\n".join(f"・{r}" for r in elig.reasons),
            foreground="#b00020",
            justify="left",
            wraplength=560,
        ).pack(anchor="w")

        rec_box = ttk.LabelFrame(frm, text="おすすめの代替手段", padding=10)
        rec_box.pack(fill="x", pady=(0, 10))
        ttk.Label(rec_box, text=elig.recommendation, justify="left", wraplength=560).pack(anchor="w", pady=(0, 8))

        alt_btns = ttk.Frame(rec_box)
        alt_btns.pack(anchor="w")
        ttk.Button(
            alt_btns,
            text="VOICEVOX 公式サイトを開く",
            command=lambda: webbrowser.open(VOICEVOX_DOWNLOAD_URL),
        ).pack(side="left", padx=(0, 8))
        ttk.Button(
            alt_btns,
            text="Google Colab 接続ガイドを開く",
            command=lambda: webbrowser.open(COLAB_GUIDE_URL),
        ).pack(side="left")

        ttk.Button(frm, text="閉じる", command=root.destroy).pack(anchor="e", pady=(10, 0))
        root.mainloop()
        return

    # Eligible PC UI
    ttk.Label(frm, text=elig.recommendation, foreground="#0a662a", wraplength=580, justify="left").pack(
        anchor="w", pady=(0, 4)
    )
    ttk.Label(
        frm,
        text="※ 初回導入時は約 5〜6GB のダウンロード（約 10 分）と、初回発話時に約 2〜3GB のモデル取得が行われます。",
        foreground="#555555",
        wraplength=580,
        justify="left",
    ).pack(anchor="w", pady=(0, 8))

    stage_var = tk.StringVar(
        value="「インストール開始」を押すと自動で環境を構築します。"
        if not already_installed
        else "既にインストール済みです。再インストールする場合はボタンを押してください。"
    )
    ttk.Label(frm, textvariable=stage_var, font=("", 9, "bold")).pack(anchor="w", pady=(0, 4))

    log_box = scrolledtext.ScrolledText(frm, height=13, state="disabled", font=("Consolas", 9))
    log_box.pack(fill="both", expand=True, pady=(0, 8))

    cancel_event = threading.Event()
    running_state = {"active": False}

    def _append_log(line: str) -> None:
        def _ui() -> None:
            if not root.winfo_exists():
                return
            log_box.configure(state="normal")
            log_box.insert("end", line + "\n")
            log_box.see("end")
            log_box.configure(state="disabled")

        try:
            root.after(0, _ui)
        except Exception:
            pass

    def _set_stage(text: str) -> None:
        try:
            root.after(0, lambda: stage_var.set(text) if root.winfo_exists() else None)
        except Exception:
            pass

    btn_row = ttk.Frame(frm)
    btn_row.pack(fill="x")

    install_btn = ttk.Button(
        btn_row,
        text="再インストール" if already_installed else "インストール開始",
    )
    cancel_btn = ttk.Button(btn_row, text="キャンセル", state="disabled")
    close_btn = ttk.Button(btn_row, text="閉じる", command=root.destroy)

    def _offer_cleanup(reason_title: str, detail: str) -> None:
        if not root.winfo_exists():
            return
        do_clean = messagebox.askyesno(
            reason_title,
            f"{detail}\n\n途中まで作成された irodori_server フォルダを削除してクリーンアップしますか？",
            parent=root,
        )
        if do_clean:
            irodori_setup.cleanup_irodori_server()
            _append_log("[irodori-setup] irodori_server フォルダを削除しました。")
            stage_var.set("クリーンアップ完了。いつでも最初からやり直せます。")

    def _on_start() -> None:
        if running_state["active"]:
            return
        running_state["active"] = True
        cancel_event.clear()
        install_btn.configure(state="disabled")
        cancel_btn.configure(state="normal")
        close_btn.configure(state="disabled")

        def _worker() -> None:
            try:
                irodori_setup.install_irodori_server(
                    profile=elig.profile,
                    on_log=_append_log,
                    on_stage=_set_stage,
                    cancel_event=cancel_event,
                )
            except InterruptedError as exc:
                def _on_cancel_done() -> None:
                    running_state["active"] = False
                    install_btn.configure(state="normal")
                    cancel_btn.configure(state="disabled")
                    close_btn.configure(state="normal")
                    stage_var.set("キャンセルされました。")
                    _offer_cleanup("インストールをキャンセルしました", str(exc))

                root.after(0, _on_cancel_done)
                return
            except Exception as exc:
                err_msg = str(exc)

                def _on_fail() -> None:
                    running_state["active"] = False
                    install_btn.configure(state="normal")
                    cancel_btn.configure(state="disabled")
                    close_btn.configure(state="normal")
                    stage_var.set("インストールに失敗しました。")
                    _offer_cleanup("インストールエラー", err_msg)

                root.after(0, _on_fail)
                return

            def _on_success() -> None:
                running_state["active"] = False
                install_btn.configure(state="normal", text="再インストール")
                cancel_btn.configure(state="disabled")
                close_btn.configure(state="normal")
                stage_var.set("インストール完了！初回発話時にモデルが自動ダウンロードされます。")

                switch = messagebox.askyesno(
                    "Irodori-TTS 導入完了",
                    "Irodori-TTS のインストールが完了しました。\n"
                    "バックエンドを Irodori-TTS に切り替えてサーバーを再起動しますか？\n\n"
                    "※ 初回の読み上げはモデルダウンロードのため 2〜3 分ほどかかり、"
                    "アプリ側が一度タイムアウトする場合があります。"
                    "失敗した場合は少し待ってからもう一度お試しください（2回目以降は数秒で応答します）。",
                    parent=root,
                )
                if switch:
                    new_cfg = json.loads(json.dumps(controller.cfg))
                    new_cfg["backend"] = "irodori"
                    ir_cfg = new_cfg.setdefault("irodori", {})
                    ir_cfg["auto_start"] = True
                    ir_cfg.setdefault("url", "http://127.0.0.1:8088/v1/audio/speech")
                    ir_cfg.setdefault("health_url", "http://127.0.0.1:8088/health")
                    # If no reference voice WAVs exist yet, default to "none" so VoiceDesign works immediately
                    voices_dir = irodori_setup.get_irodori_install_dir() / "server" / "voices"
                    has_voices = voices_dir.is_dir() and any(voices_dir.glob("*.wav"))
                    if not has_voices:
                        ir_cfg["voice"] = "none"
                    controller.save_config(new_cfg)
                    controller.restart()
                    if on_installed is not None:
                        on_installed()
                    root.destroy()

            root.after(0, _on_success)

        threading.Thread(target=_worker, name="IrodoriInstallWorker", daemon=True).start()

    def _on_cancel() -> None:
        cancel_event.set()
        cancel_btn.configure(state="disabled")
        stage_var.set("キャンセル処理中...")

    install_btn.configure(command=_on_start)
    cancel_btn.configure(command=_on_cancel)

    close_btn.pack(side="right")
    cancel_btn.pack(side="right", padx=(0, 8))
    install_btn.pack(side="right", padx=(0, 8))

    root.mainloop()


class TrayStatusMonitor:
    """Background status tracker for system tray menu items.

    - Caches backend health states so pystray menu text callbacks never block on HTTP I/O.
    - Responds immediately to controller lifecycle events via trigger_refresh() (wake_event).
    - Polls periodically (default 15s) to detect externally started/stopped TTS engines.
    - Calls on_menu_update() only when the status snapshot changes (or force_update=True),
      serialized under a lock and guarded against post-stop or callback exceptions.
    """

    def __init__(
        self,
        controller: BridgeServerController,
        on_menu_update: Callable[[], None] | None = None,
        *,
        poll_interval_sec: float = TRAY_STATUS_POLL_INTERVAL_SEC,
        probe_timeout_sec: float = 1.0,
        probe_irodori: Callable[[str, float], dict[str, Any] | None] | None = None,
        probe_voicevox: Callable[[str, float], list[tuple[int, str]] | None] | None = None,
    ) -> None:
        self._controller = controller
        self._on_menu_update = on_menu_update
        self._poll_interval_sec = max(0.05, float(poll_interval_sec))
        self._probe_timeout_sec = max(0.1, float(probe_timeout_sec))
        self._probe_irodori = probe_irodori or (
            lambda url, timeout: irodori_setup.probe_irodori_health(url, timeout=timeout)
        )
        self._probe_voicevox = probe_voicevox or (
            lambda url, timeout: probe_voicevox_speakers(url, timeout=timeout)
        )

        self._state_lock = threading.Lock()
        self._update_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._force_update_pending = False
        self._thread: threading.Thread | None = None

        self._vv_state: str = "stopped"
        self._ir_state: str = "stopped"
        self._last_snapshot: tuple[str, str, str, str] | None = None

    def set_menu_updater(self, on_menu_update: Callable[[], None] | None) -> None:
        with self._update_lock:
            self._on_menu_update = on_menu_update

    def irodori_status_text(self) -> str:
        if self._controller.is_irodori_starting:
            return "Irodori-TTS: 起動中..."
        with self._state_lock:
            state = self._ir_state
        if state == "starting":
            return "Irodori-TTS: 起動中..."
        if state == "ok":
            return "Irodori-TTS: 接続OK"
        return "Irodori-TTS: 未起動"

    def voicevox_status_text(self) -> str:
        if self._controller.is_voicevox_starting:
            return "VOICEVOX: 起動中..."
        with self._state_lock:
            state = self._vv_state
        if state == "starting":
            return "VOICEVOX: 起動中..."
        if state == "ok":
            return "VOICEVOX: 接続OK"
        return "VOICEVOX: 未起動"

    def _evaluate_active_states(self) -> tuple[str, str, str, str]:
        cfg = self._controller.cfg or {}
        backend = str(cfg.get("backend", "voicevox"))
        summary = self._controller.status_summary()

        with self._state_lock:
            vv_state = self._vv_state
            ir_state = self._ir_state

        if backend == "irodori":
            if self._controller.is_irodori_starting:
                ir_state = "starting"
            else:
                ir_url = str(cfg.get("irodori", {}).get("url", "http://127.0.0.1:8088/v1/audio/speech"))
                health = self._probe_irodori(ir_url, self._probe_timeout_sec)
                ir_state = "ok" if health is not None else "stopped"
        elif backend == "voicevox":
            if self._controller.is_voicevox_starting:
                vv_state = "starting"
            else:
                vv_url = str(cfg.get("voicevox", {}).get("url", "http://127.0.0.1:50021"))
                speakers = self._probe_voicevox(vv_url, self._probe_timeout_sec)
                vv_state = "ok" if speakers is not None else "stopped"

        return (summary, backend, vv_state, ir_state)

    def _invoke_menu_update(self) -> bool:
        with self._update_lock:
            if self._stop_event.is_set():
                return False
            cb = self._on_menu_update
            if cb is None:
                return False
            try:
                cb()
                return True
            except Exception as exc:
                print(f"[tts-bridge] tray menu update failed: {exc}", file=sys.stderr, flush=True)
                return False

    def refresh_once(self, *, force_update: bool = False) -> bool:
        if self._stop_event.is_set():
            return False
        snapshot = self._evaluate_active_states()
        if self._stop_event.is_set():
            return False

        with self._state_lock:
            changed = snapshot != self._last_snapshot
            self._vv_state = snapshot[2]
            self._ir_state = snapshot[3]
            self._last_snapshot = snapshot

        if changed or force_update:
            return self._invoke_menu_update()
        return False

    def trigger_refresh(self, *, force_update: bool = False) -> None:
        if self._stop_event.is_set():
            return
        if force_update:
            with self._state_lock:
                self._force_update_pending = True
        self._wake_event.set()

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            t = threading.Thread(target=self._run_loop, name="TrayStatusMonitor", daemon=True)
            self._thread = t
            t.start()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            # Clear wake_event BEFORE evaluating so any trigger_refresh() arriving
            # mid-probe is preserved and triggers an immediate follow-up cycle.
            self._wake_event.clear()
            with self._state_lock:
                force = self._force_update_pending
                self._force_update_pending = False
            try:
                self.refresh_once(force_update=force)
            except Exception as exc:
                print(f"[tts-bridge] tray status monitor error: {exc}", file=sys.stderr, flush=True)
            if self._stop_event.is_set():
                break
            self._wake_event.wait(timeout=self._poll_interval_sec)

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        with self._state_lock:
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)


def run_tray(controller: BridgeServerController) -> None:
    import pystray

    monitor = TrayStatusMonitor(controller)
    controller.set_on_status_change(monitor.trigger_refresh)
    controller.start()
    settings_lock = threading.Lock()

    def _open_settings(_icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        if not settings_lock.acquire(blocking=False):
            return

        def _worker() -> None:
            try:
                open_settings_dialog(
                    controller,
                    on_saved=lambda: monitor.trigger_refresh(force_update=True),
                )
            finally:
                settings_lock.release()

        threading.Thread(target=_worker, name="SettingsDialog", daemon=True).start()

    def _open_dict(_icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        cfg_path = controller.config_path
        if cfg_path is None:
            cfg_path, _ = server.resolve_config_path(controller._explicit_config)
        dict_name = str(controller.cfg.get("pronunciation_dict") or "pronunciation.json")
        target = ensure_writable_pronunciation_dict(cfg_path, dict_name)
        if os.name == "nt":
            os.startfile(str(target))
        else:
            webbrowser.open(target.as_uri())

    def _toggle_server(_icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        if controller.is_running:
            controller.stop()
        else:
            controller.start()
        monitor.trigger_refresh(force_update=True)

    def _restart_server(_icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        controller.restart()
        monitor.trigger_refresh(force_update=True)

    def _quit(icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        monitor.stop()
        controller.set_on_status_change(None)
        controller.stop()
        icon.stop()

    def _open_irodori_wizard(_icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        if not settings_lock.acquire(blocking=False):
            return

        def _worker() -> None:
            try:
                open_irodori_wizard_dialog(
                    controller,
                    on_installed=lambda: monitor.trigger_refresh(force_update=True),
                )
            finally:
                settings_lock.release()

        threading.Thread(target=_worker, name="IrodoriWizardDialog", daemon=True).start()

    def _irodori_status_text(_item: pystray.MenuItem) -> str:
        return monitor.irodori_status_text()

    def _voicevox_status_text(_item: pystray.MenuItem) -> str:
        return monitor.voicevox_status_text()

    menu = pystray.Menu(
        pystray.MenuItem(lambda _i: controller.status_summary(), None, enabled=False),
        pystray.MenuItem(
            _voicevox_status_text,
            None,
            enabled=False,
            visible=lambda _i: controller.cfg.get("backend") == "voicevox",
        ),
        pystray.MenuItem(
            _irodori_status_text,
            None,
            enabled=False,
            visible=lambda _i: controller.cfg.get("backend") == "irodori",
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("簡易設定を開く...", _open_settings, default=True),
        pystray.MenuItem("Irodori-TTS 導入ウィザード...", _open_irodori_wizard),
        pystray.MenuItem("読み辞書を開く (pronunciation.json)", _open_dict),
        pystray.MenuItem("VOICEVOX 公式サイトを開く", lambda _i, _m: webbrowser.open(VOICEVOX_DOWNLOAD_URL)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            lambda _i: "サーバー停止" if controller.is_running else "サーバー開始",
            _toggle_server,
        ),
        pystray.MenuItem("サーバー再起動", _restart_server),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("終了", _quit),
    )

    icon = pystray.Icon(
        "LocalTTSBridge",
        _load_tray_icon_image(),
        f"LocalTTSBridge v{server.APP_VERSION}",
        menu,
    )
    monitor.set_menu_updater(icon.update_menu)

    def _setup(tray_icon: pystray.Icon) -> None:
        tray_icon.visible = True
        monitor.start()

    try:
        icon.run(setup=_setup)
    finally:
        monitor.stop()
        controller.set_on_status_change(None)


def run_headless(controller: BridgeServerController) -> int:
    if not controller.start():
        return 1
    try:
        while controller.is_running:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n[tts-bridge] shutting down", flush=True)
    finally:
        controller.stop()
    return 0


def _ensure_stdio() -> None:
    """In PyInstaller console=False builds, sys.stdout/stderr are None.
    Redirect them to %APPDATA%\\LocalTTSBridge\\bridge.log (or os.devnull)
    so print() and BaseHTTPRequestHandler.log_message() never crash.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_dir = server.get_user_data_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = open(log_dir / "bridge.log", "a", encoding="utf-8", buffering=1)
    except OSError:
        log_file = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = log_file
    if sys.stderr is None:
        sys.stderr = log_file


def main() -> None:
    _ensure_stdio()
    parser = argparse.ArgumentParser(description="LocalTTSBridge Desktop Tray / Headless App")
    parser.add_argument("--headless", action="store_true", help="Run without system tray UI")
    parser.add_argument("--allow-multiple", action="store_true", help="Skip single-instance mutex check")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.json")
    parser.add_argument("--host", type=str, default=None, help="Bind host override")
    parser.add_argument("--port", type=int, default=None, help="Bind port override")
    parser.add_argument("--backend", type=str, default=None, help="Backend override")
    parser.add_argument("--speaker", type=int, default=None, help="VOICEVOX speaker ID override")
    parser.add_argument("--no-warmup", action="store_true", help="Skip startup warmup request")
    args = parser.parse_args()

    mutex_handle: int | None = None
    if not args.allow_multiple:
        mutex_handle = acquire_single_instance_mutex()
        if mutex_handle is None:
            msg = "LocalTTSBridge は既に起動しています（タスクトレイを確認してください）。"
            if args.headless:
                print(f"[tts-bridge] {msg}", file=sys.stderr, flush=True)
            else:
                try:
                    import tkinter as tk
                    from tkinter import messagebox

                    r = tk.Tk()
                    r.withdraw()
                    messagebox.showinfo("LocalTTSBridge", msg)
                    r.destroy()
                except Exception:
                    print(f"[tts-bridge] {msg}", file=sys.stderr, flush=True)
            sys.exit(0)

    controller = BridgeServerController(
        explicit_config=args.config,
        host_override=args.host,
        port_override=args.port,
        backend_override=args.backend,
        speaker_override=args.speaker,
        no_warmup=args.no_warmup,
    )

    try:
        if args.headless:
            sys.exit(run_headless(controller))
        else:
            run_tray(controller)
    finally:
        release_single_instance_mutex(mutex_handle)


if __name__ == "__main__":
    main()
