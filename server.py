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
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from text_normalizer import TextNormalizer


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"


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


def wav_to_mp3(wav_bytes: bytes, mp3_cfg: dict[str, Any]) -> bytes:
    sample_rate = str(mp3_cfg.get("sample_rate", 16000))
    channels = str(mp3_cfg.get("channels", 1))
    bitrate = str(mp3_cfg.get("bitrate", "64k"))

    ffmpeg_args = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "wav",
        "-i",
        "pipe:0",
        "-ar",
        sample_rate,
        "-ac",
        channels,
        "-b:a",
        bitrate,
        "-write_xing",
        "0",
        "-id3v2_version",
        "0",
        "-f",
        "mp3",
        "pipe:1",
    ]
    if shutil.which("ffmpeg"):
        cmd = ffmpeg_args
    elif os.name == "nt" and shutil.which("wsl"):
        cmd = ["wsl", "--"] + ffmpeg_args
    else:
        raise RuntimeError("ffmpeg not found (neither native PATH nor WSL2)")

    proc = subprocess.run(cmd, input=wav_bytes, capture_output=True, timeout=30)
    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ffmpeg WAV->MP3 failed (rc={proc.returncode}): {err}")
    return proc.stdout


def synth_voicevox(text: str, cfg: dict[str, Any], speaker_override: int | None = None) -> bytes:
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
    query["volumeScale"] = float(vv.get("volume_scale", 1.0))

    s_url = f"{base_url}/synthesis?speaker={speaker}"
    body = json.dumps(query, ensure_ascii=False).encode("utf-8")
    req2 = urllib.request.Request(
        s_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req2, timeout=timeout) as resp:
        wav_bytes = resp.read()

    return wav_to_mp3(wav_bytes, cfg.get("mp3", {}))


def synth_irodori(
    text: str,
    cfg: dict[str, Any],
    timeout_override: float | None = None,
) -> bytes:
    ir = cfg["irodori"]
    url = ir["url"]
    timeout = float(timeout_override if timeout_override is not None else ir.get("timeout_sec", 60))

    payload: dict[str, Any] = {
        "model": ir.get("model", "irodori-tts"),
        "input": text,
        "voice": ir.get("voice", "none"),
        "response_format": "wav",
    }
    speed = ir.get("speed")
    if speed is not None and float(speed) != 1.0:
        payload["speed"] = float(speed)

    irodori_opts: dict[str, Any] = {}
    caption = str(ir.get("caption") or "").strip()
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
        wav_bytes = resp.read()

    return wav_to_mp3(wav_bytes, cfg.get("mp3", {}))


def synth_openai_compat(text: str, cfg: dict[str, Any]) -> bytes:
    oa = cfg["openai_compat"]
    url = oa["url"]
    timeout = float(oa.get("timeout_sec", 60))
    payload = {
        "model": oa.get("model", "irodori-tts"),
        "input": text,
        "voice": oa.get("voice", "default"),
        "response_format": "mp3",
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


def make_handler(cfg: dict[str, Any], normalizer: TextNormalizer | None = None):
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

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/health":
                self._send_json(404, {"error": "not_found"})
                return
            backend = cfg.get("backend", "voicevox")
            info: dict[str, Any] = {
                "status": "ok",
                "backend": backend,
                "mp3": cfg.get("mp3", {}),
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
            qs = urllib.parse.parse_qs(parsed.query)
            if "speaker" in qs:
                try:
                    speaker_override = int(qs["speaker"][0])
                except ValueError:
                    pass

            if "application/json" in ctype:
                try:
                    data = json.loads(raw_body.decode("utf-8"))
                    text = str(data.get("text", "")).strip()
                    if "speaker" in data and data["speaker"] is not None:
                        speaker_override = int(data["speaker"])
                except Exception as exc:
                    self._send_json(400, {"error": f"invalid_json: {exc}"})
                    return
            else:
                text = raw_body.decode("utf-8", errors="replace").strip()

            if not text:
                self._send_json(400, {"error": "empty_text"})
                return

            t0 = time.monotonic()
            backend = cfg.get("backend", "voicevox")
            synth_text = text
            if normalizer is not None and cfg.get("normalize_text", True):
                synth_text = normalizer.normalize(text)
                if synth_text != text:
                    self.log_message("TTS normalized: %r -> %r", text, synth_text)
            try:
                if backend == "voicevox":
                    mp3_bytes = synth_voicevox(synth_text, cfg, speaker_override=speaker_override)
                elif backend == "irodori":
                    mp3_bytes = synth_irodori(synth_text, cfg)
                elif backend == "openai_compat":
                    mp3_bytes = synth_openai_compat(synth_text, cfg)
                else:
                    raise ValueError(f"unsupported backend: {backend}")
            except Exception as exc:
                self.log_error("TTS error (%s): %s", backend, exc)
                self._send_json(502, {"error": str(exc)})
                return

            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self.log_message(
                "TTS ok backend=%s chars=%d mp3_bytes=%d elapsed_ms=%d",
                backend,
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
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to config.json")
    parser.add_argument("--host", type=str, default=None, help="Bind host override")
    parser.add_argument("--port", type=int, default=None, help="Bind port override")
    parser.add_argument("--backend", type=str, default=None, help="Backend override (irodori / voicevox / openai_compat)")
    parser.add_argument("--speaker", type=int, default=None, help="VOICEVOX speaker ID override")
    parser.add_argument("--irodori-url", type=str, default=None, help="Irodori server base URL or /v1/audio/speech URL override (e.g. Colab trycloudflare URL)")
    parser.add_argument("--voice", type=str, default=None, help="Irodori voice ID override")
    parser.add_argument("--caption", type=str, default=None, help="Irodori VoiceDesign caption override")
    parser.add_argument("--no-warmup", action="store_true", help="Skip startup warmup request")
    args = parser.parse_args()

    cfg = load_config(args.config)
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

    run_warmup(cfg)

    dict_name = cfg.get("pronunciation_dict") or "pronunciation.json"
    dict_path = Path(dict_name)
    if not dict_path.is_absolute():
        dict_path = args.config.resolve().parent / dict_path
    normalizer = TextNormalizer(dict_path) if cfg.get("normalize_text", True) else None

    host = cfg.get("host", "0.0.0.0")
    port = int(cfg.get("port", 8080))
    httpd = ThreadingHTTPServer((host, port), make_handler(cfg, normalizer=normalizer))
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
