#!/usr/bin/env python3
"""Unit tests for LocalTTSBridge server.py (Windows-native MP3 & user data dir)."""

from __future__ import annotations

import io
import json
import math
import os
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import server
from text_normalizer import TextNormalizer


def _generate_sine_wav(
    duration_sec: float = 1.0,
    sample_rate: int = 24000,
    freq_hz: float = 440.0,
    channels: int = 1,
) -> bytes:
    """Generate a 16-bit PCM WAV byte string in memory (no external deps)."""
    n_frames = int(duration_sec * sample_rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_frames):
            val = int(12000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
            sample = struct.pack("<h", val)
            frames.extend(sample * channels)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


class TestMP3Conversion(unittest.TestCase):
    def test_bundled_lame_pure_mp3_frames_byte_level(self) -> None:
        encoder_name, executable = server.detect_mp3_encoder()
        if encoder_name != "bundled-lame" or executable is None:
            self.skipTest(
                "bin/lame.exe not present; run scripts/fetch_lame.ps1 to enable bundled-lame test"
            )

        wav_bytes = _generate_sine_wav(duration_sec=1.0, sample_rate=24000, channels=1)
        mp3_cfg = {"sample_rate": 16000, "channels": 1, "bitrate": "64k"}
        mp3_bytes = server.wav_to_mp3(wav_bytes, mp3_cfg)

        self.assertGreater(len(mp3_bytes), 1000, "MP3 output unexpectedly small")

        # 1. Must NOT start with ID3v2 header; must start with MP3 frame sync (11 set bits: 0xFF 0xE0)
        self.assertFalse(mp3_bytes.startswith(b"ID3"), "MP3 output must not contain ID3v2 header")
        self.assertEqual(mp3_bytes[0], 0xFF, "First byte must be MP3 frame sync 0xFF")
        self.assertEqual(
            mp3_bytes[1] & 0xE0,
            0xE0,
            f"Second byte 0x{mp3_bytes[1]:02X} does not match MP3 frame sync mask 0xE0",
        )

        # 2. Must NOT contain Xing or Info VBR header tags in the leading frames
        head = mp3_bytes[:1024]
        self.assertNotIn(b"Xing", head, "MP3 output must not contain Xing header")
        self.assertNotIn(b"Info", head, "MP3 output must not contain Info header")

        # 3. Must be decodable back to valid WAV with expected duration (~1.0s) and sample rate (16kHz)
        with tempfile.TemporaryDirectory() as tmp:
            in_mp3 = Path(tmp) / "test.mp3"
            out_wav = Path(tmp) / "test.wav"
            in_mp3.write_bytes(mp3_bytes)
            proc = subprocess.run(
                [executable, "--silent", "--decode", str(in_mp3), str(out_wav)],
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"lame --decode failed: {proc.stderr!r}")
            with wave.open(str(out_wav), "rb") as wf:
                self.assertEqual(wf.getframerate(), 16000)
                self.assertEqual(wf.getnchannels(), 1)
                decoded_sec = wf.getnframes() / float(wf.getframerate())
                self.assertGreaterEqual(decoded_sec, 0.90)
                self.assertLessEqual(decoded_sec, 1.25)

    def test_no_encoder_available(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_app_dir = Path(tmp)
            with mock.patch("shutil.which", return_value=None):
                enc, exe = server.detect_mp3_encoder(app_dir=empty_app_dir)
                self.assertIsNone(enc)
                self.assertIsNone(exe)

                wav_bytes = _generate_sine_wav(duration_sec=0.1)
                with self.assertRaises(RuntimeError) as ctx:
                    server.wav_to_mp3(wav_bytes, {}, app_dir=empty_app_dir)
                self.assertIn("fetch_lame.ps1", str(ctx.exception))


class TestConfigAndPronunciationResolution(unittest.TestCase):
    def test_config_priority_and_template_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "app"
            user_dir = Path(tmp) / "appdata"
            app_dir.mkdir()
            bundled_cfg = app_dir / "config.json"
            bundled_cfg.write_text('{"backend": "voicevox"}', encoding="utf-8")

            # First run without explicit config -> copies template to user_dir
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TTS_CONFIG", None)
                resolved, copied = server.resolve_config_path(
                    None, app_dir=app_dir, user_data_dir=user_dir, auto_copy=True
                )
                self.assertTrue(copied)
                self.assertEqual(resolved, (user_dir / "config.json").resolve())
                self.assertTrue(resolved.is_file())

                # Second run -> uses existing user_dir config without copying
                resolved2, copied2 = server.resolve_config_path(
                    None, app_dir=app_dir, user_data_dir=user_dir, auto_copy=True
                )
                self.assertFalse(copied2)
                self.assertEqual(resolved2, (user_dir / "config.json").resolve())

                # Explicit path wins over user_dir
                resolved3, copied3 = server.resolve_config_path(
                    bundled_cfg, app_dir=app_dir, user_data_dir=user_dir, auto_copy=True
                )
                self.assertFalse(copied3)
                self.assertEqual(resolved3, bundled_cfg.resolve())

    def test_pronunciation_user_dir_and_hot_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "app"
            user_dir = Path(tmp) / "appdata"
            app_dir.mkdir()
            user_dir.mkdir()

            (app_dir / "pronunciation.json").write_text(
                json.dumps({"FOO": "アプリフー"}, ensure_ascii=False),
                encoding="utf-8",
            )
            user_cfg = user_dir / "config.json"
            user_cfg.write_text("{}", encoding="utf-8")

            # Without user dict -> falls back to bundled app_dir dict
            p_fallback = server.resolve_pronunciation_path(
                "pronunciation.json", user_cfg, app_dir=app_dir, user_data_dir=user_dir
            )
            self.assertEqual(p_fallback, (app_dir / "pronunciation.json").resolve())

            # With user dict -> resolves to user_dir and hot-reloads on edit
            user_dict = user_dir / "pronunciation.json"
            user_dict.write_text(
                json.dumps({"FOO": "ユーザーフー"}, ensure_ascii=False),
                encoding="utf-8",
            )
            p_user = server.resolve_pronunciation_path(
                "pronunciation.json", user_cfg, app_dir=app_dir, user_data_dir=user_dir
            )
            self.assertEqual(p_user, user_dict.resolve())

            norm = TextNormalizer(p_user)
            self.assertEqual(norm.normalize("FOO"), "ユーザーフー")

            # Modify user_dict and bump mtime so hot-reload triggers immediately
            user_dict.write_text(
                json.dumps({"FOO": "リロードフー"}, ensure_ascii=False),
                encoding="utf-8",
            )
            future = time.time() + 5.0
            os.utime(user_dict, (future, future))
            self.assertEqual(norm.normalize("FOO"), "リロードフー")


class TestHealthEndpoint(unittest.TestCase):
    def test_health_includes_diagnostic_fields_and_null_encoder(self) -> None:
        cfg = {
            "backend": "openai_compat",
            "mp3": {"sample_rate": 16000, "channels": 1, "bitrate": "64k"},
        }
        handler_cls = server.make_handler(
            cfg,
            normalizer=None,
            config_path=Path("C:/dummy/config.json"),
            pronunciation_path=Path("C:/dummy/pronunciation.json"),
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with mock.patch("server.detect_mp3_encoder", return_value=(None, None)):
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["status"], "ok")
            self.assertEqual(data["backend"], "openai_compat")
            self.assertEqual(data["version"], server.APP_VERSION)
            self.assertIsNone(data["mp3_encoder"])
            self.assertEqual(data["config_path"], str(Path("C:/dummy/config.json")))
            self.assertEqual(data["pronunciation_path"], str(Path("C:/dummy/pronunciation.json")))
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestWavVolumeGain(unittest.TestCase):
    def _read_samples(self, wav_bytes: bytes) -> list[int]:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            raw = wf.readframes(wf.getnframes())
        count = len(raw) // 2
        return list(struct.unpack(f"<{count}h", raw))

    def test_gain_zero_unity_and_clamp(self) -> None:
        # Create a small 16-bit PCM WAV with known samples including high amplitude
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(struct.pack("<4h", 0, 10000, 25000, -25000))
        src = buf.getvalue()

        # 0.0 -> complete silence
        muted = self._read_samples(server.apply_wav_gain(src, 0.0))
        self.assertEqual(muted, [0, 0, 0, 0])

        # 1.0 -> unchanged bytes
        self.assertEqual(server.apply_wav_gain(src, 1.0), src)

        # 2.0 -> doubled and clamped to [-32768, 32767]
        boosted = self._read_samples(server.apply_wav_gain(src, 2.0))
        self.assertEqual(boosted, [0, 20000, 32767, -32768])

    def test_non_wav_input_safely_skipped(self) -> None:
        fake_mp3 = b"\xff\xfb\x90\x00not-a-wav"
        self.assertEqual(server.apply_wav_gain(fake_mp3, 0.5), fake_mp3)

    def test_effective_volume_migration_from_legacy_voicevox_key(self) -> None:
        self.assertAlmostEqual(server.get_effective_volume({"voicevox": {"volume_scale": 1.5}}), 1.5)
        self.assertAlmostEqual(
            server.get_effective_volume({"volume": 0.4, "voicevox": {"volume_scale": 1.5}}),
            0.4,
        )


if __name__ == "__main__":
    unittest.main()
