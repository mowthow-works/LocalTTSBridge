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
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import server
from text_normalizer import TextNormalizer


VOICEVOX_DOWNLOAD_URL = "https://voicevox.hiroshiba.jp/"
SINGLE_INSTANCE_MUTEX_NAME = "Local\\LocalTTSBridge_SingleInstance"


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
    ) -> None:
        self._explicit_config = explicit_config
        self._host_override = host_override
        self._port_override = port_override
        self._backend_override = backend_override
        self._speaker_override = speaker_override
        self._no_warmup = no_warmup

        self._lock = threading.Lock()
        self._vv_start_lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._vv_proc: subprocess.Popen | None = None
        self._vv_starting: bool = False

        self.config_path: Path | None = None
        self.pronunciation_path: Path | None = None
        self.cfg: dict[str, Any] = {}
        self.last_error: str | None = None

    @property
    def is_voicevox_starting(self) -> bool:
        return self._vv_starting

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
                return True
            except Exception as exc:
                self.last_error = str(exc)
                print(f"[tts-bridge] failed to start server: {exc}", file=sys.stderr, flush=True)
                return False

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

    # Backend
    ttk.Label(frm, text="TTS バックエンド:").grid(row=0, column=0, sticky="w", pady=4)
    backend_var = tk.StringVar(value=str(raw_cfg.get("backend", "voicevox")))
    backend_cb = ttk.Combobox(
        frm,
        textvariable=backend_var,
        values=("voicevox", "irodori", "openai_compat"),
        state="readonly",
        width=28,
    )
    backend_cb.grid(row=0, column=1, sticky="ew", pady=4, padx=(8, 0))

    # VOICEVOX Speaker
    ttk.Label(frm, text="VOICEVOX 話者:").grid(row=1, column=0, sticky="w", pady=4)
    current_speaker = int(vv_cfg.get("speaker", 0))
    speaker_var = tk.StringVar()

    if speakers:
        labels = [label for _, label in speakers]
        id_by_label = {label: sid for sid, label in speakers}
        selected = next((label for sid, label in speakers if sid == current_speaker), labels[0])
        speaker_var.set(selected)
        speaker_widget = ttk.Combobox(
            frm,
            textvariable=speaker_var,
            values=labels,
            state="readonly",
            width=28,
        )
        speaker_widget.grid(row=1, column=1, sticky="ew", pady=4, padx=(8, 0))
        vv_status_text = f"VOICEVOX 検出済み ({len(speakers)} スタイル)"
    else:
        id_by_label = {}
        speaker_var.set(str(current_speaker))
        speaker_widget = ttk.Entry(frm, textvariable=speaker_var, width=30)
        speaker_widget.grid(row=1, column=1, sticky="ew", pady=4, padx=(8, 0))
        vv_status_text = "VOICEVOX 未起動（話者 ID を数値で入力）"

    vv_info_frame = ttk.Frame(frm)
    vv_info_frame.grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=(0, 6))
    ttk.Label(vv_info_frame, text=vv_status_text, foreground="#555555").pack(side="left")
    if not speakers:
        ttk.Button(
            vv_info_frame,
            text="VOICEVOX を入手",
            command=lambda: webbrowser.open(VOICEVOX_DOWNLOAD_URL),
        ).pack(side="right", padx=(8, 0))

    # Unified Volume slider (0.0 - 2.0, applied to all WAV-based backends)
    ttk.Label(frm, text="音量:").grid(row=3, column=0, sticky="w", pady=4)
    vol_var = tk.DoubleVar(value=server.get_effective_volume(raw_cfg))
    vol_frame = ttk.Frame(frm)
    vol_frame.grid(row=3, column=1, sticky="ew", pady=4, padx=(8, 0))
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

    # Port
    ttk.Label(frm, text="待ち受けポート:").grid(row=4, column=0, sticky="w", pady=4)
    port_var = tk.StringVar(value=str(raw_cfg.get("port", 8080)))
    ttk.Entry(frm, textvariable=port_var, width=12).grid(row=4, column=1, sticky="w", pady=4, padx=(8, 0))

    # LAN Expose toggle
    lan_var = tk.BooleanVar(value=(str(raw_cfg.get("host", "127.0.0.1")) == "0.0.0.0"))
    ttk.Checkbutton(
        frm,
        text="LAN 公開（M5Stack ガジェット等から使う場合）",
        variable=lan_var,
    ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(8, 4))

    # VOICEVOX auto-start toggle
    vv_auto_var = tk.BooleanVar(value=bool(vv_cfg.get("auto_start", True)))
    vv_auto_cb = ttk.Checkbutton(
        frm,
        text="VOICEVOX エンジンを自動起動する",
        variable=vv_auto_var,
    )
    vv_auto_cb.grid(row=6, column=0, columnspan=2, sticky="w", pady=(2, 4))

    # VOICEVOX engine_path (optional, for portable installs)
    ttk.Label(frm, text="VOICEVOX run.exe:").grid(row=7, column=0, sticky="w", pady=4)
    vv_path_var = tk.StringVar(value=str(vv_cfg.get("engine_path", "")))
    vv_path_frame = ttk.Frame(frm)
    vv_path_frame.grid(row=7, column=1, sticky="ew", pady=4, padx=(8, 0))
    vv_path_entry = ttk.Entry(vv_path_frame, textvariable=vv_path_var, width=22)
    vv_path_entry.pack(side="left", fill="x", expand=True)

    def _browse_vv_exe() -> None:
        chosen = filedialog.askopenfilename(
            parent=root,
            title="VOICEVOX エンジン (run.exe) を選択",
            filetypes=[("VOICEVOX Engine", "run.exe"), ("Executable", "*.exe"), ("All files", "*.*")],
        )
        if chosen:
            vv_path_var.set(chosen)

    vv_browse_btn = ttk.Button(vv_path_frame, text="参照...", command=_browse_vv_exe, width=7)
    vv_browse_btn.pack(side="right", padx=(4, 0))

    def _sync_backend_widgets(*_args) -> None:
        is_vv = backend_var.get().strip() == "voicevox"
        if is_vv:
            speaker_widget.config(state="readonly" if speakers else "normal")
            vv_auto_cb.config(state="normal")
            vv_path_entry.config(state="normal")
            vv_browse_btn.config(state="normal")
        else:
            speaker_widget.config(state="disabled")
            vv_auto_cb.config(state="disabled")
            vv_path_entry.config(state="disabled")
            vv_browse_btn.config(state="disabled")

    backend_cb.bind("<<ComboboxSelected>>", _sync_backend_widgets)
    _sync_backend_widgets()

    # Config path display
    ttk.Label(
        frm,
        text=f"設定ファイル: {cfg_path}",
        foreground="#666666",
        wraplength=380,
    ).grid(row=8, column=0, columnspan=2, sticky="w", pady=(8, 8))

    def _on_save() -> None:
        try:
            port_val = int(port_var.get().strip())
            if not (1 <= port_val <= 65535):
                raise ValueError("ポート番号は 1〜65535 の範囲で指定してください。")
        except ValueError as exc:
            messagebox.showerror("入力エラー", str(exc), parent=root)
            return

        sp_raw = speaker_var.get().strip()
        if sp_raw in id_by_label:
            speaker_val = id_by_label[sp_raw]
        else:
            try:
                speaker_val = int(sp_raw)
            except ValueError:
                messagebox.showerror("入力エラー", "VOICEVOX 話者 ID は整数で入力してください。", parent=root)
                return

        raw_cfg["backend"] = backend_var.get().strip()
        raw_cfg["port"] = port_val
        raw_cfg["host"] = "0.0.0.0" if lan_var.get() else "127.0.0.1"
        raw_cfg["volume"] = round(float(vol_var.get()), 2)
        raw_cfg.setdefault("voicevox", {})["speaker"] = speaker_val
        raw_cfg["voicevox"]["auto_start"] = bool(vv_auto_var.get())
        raw_cfg["voicevox"]["engine_path"] = vv_path_var.get().strip()

        try:
            saved_path = controller.save_config(raw_cfg)
        except Exception as exc:
            messagebox.showerror("保存エラー", f"設定の保存に失敗しました:\n{exc}", parent=root)
            return

        # Clear CLI overrides so saved settings take effect on restart
        controller._host_override = None
        controller._port_override = None
        controller._backend_override = None
        controller._speaker_override = None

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
    btn_frame.grid(row=9, column=0, columnspan=2, sticky="e", pady=(8, 0))
    ttk.Button(btn_frame, text="キャンセル", command=root.destroy).pack(side="right", padx=(8, 0))
    ttk.Button(btn_frame, text="保存して再起動", command=_on_save).pack(side="right")

    root.mainloop()


def run_tray(controller: BridgeServerController) -> None:
    import pystray

    controller.start()
    settings_lock = threading.Lock()

    def _open_settings(icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        if not settings_lock.acquire(blocking=False):
            return

        def _worker() -> None:
            try:
                open_settings_dialog(controller, on_saved=lambda: icon.update_menu())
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

    def _toggle_server(icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        if controller.is_running:
            controller.stop()
        else:
            controller.start()
        icon.update_menu()

    def _restart_server(icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        controller.restart()
        icon.update_menu()

    def _quit(icon: pystray.Icon, _item: pystray.MenuItem) -> None:
        controller.stop()
        icon.stop()

    def _voicevox_status_text(_item: pystray.MenuItem) -> str:
        if controller.is_voicevox_starting:
            return "VOICEVOX: 起動中..."
        vv_url = str(controller.cfg.get("voicevox", {}).get("url", "http://127.0.0.1:50021"))
        speakers = probe_voicevox_speakers(vv_url, timeout=1.0)
        return "VOICEVOX: 接続OK" if speakers is not None else "VOICEVOX: 未起動"

    menu = pystray.Menu(
        pystray.MenuItem(lambda _i: controller.status_summary(), None, enabled=False),
        pystray.MenuItem(
            _voicevox_status_text,
            None,
            enabled=False,
            visible=lambda _i: controller.cfg.get("backend") == "voicevox",
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("簡易設定を開く...", _open_settings, default=True),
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
    icon.run()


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
