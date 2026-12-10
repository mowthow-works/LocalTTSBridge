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


def _http_post(
    port: int,
    path: str,
    body: bytes,
    content_type: str = "application/json; charset=utf-8",
    timeout: float = 5.0,
) -> tuple[int, bytes]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=body,
        headers={"Content-Type": content_type},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


class TestMultiMascotStage1Extensions(unittest.TestCase):
    def _start_server(
        self,
        cfg: dict,
        *,
        normalizer: TextNormalizer | None = None,
        synth_queue: server.SynthesisQueue | None = None,
        lease_manager: server.PlaybackLeaseManager | None = None,
    ) -> tuple[ThreadingHTTPServer, int]:
        handler_cls = server.make_handler(
            cfg,
            normalizer=normalizer,
            synth_queue=synth_queue,
            lease_manager=lease_manager,
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        return httpd, port

    def test_health_includes_stage1_capabilities(self) -> None:
        cfg = {"backend": "openai_compat", "mp3": {}}
        httpd, port = self._start_server(cfg)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            caps = data.get("capabilities", {})
            self.assertTrue(caps.get("voice_override"))
            self.assertTrue(caps.get("caption_override"))
            self.assertTrue(caps.get("priority_queue"))
            self.assertTrue(caps.get("playback_lease"))
            self.assertTrue(caps.get("emotion_tag_strip"))
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_irodori_voice_and_caption_override_and_explicit_none(self) -> None:
        cfg = {
            "backend": "irodori",
            "irodori": {
                "url": "http://127.0.0.1:8088/v1/audio/speech",
                "model": "irodori-tts",
                "voice": "secretary",
                "caption": "既定の落ち着いた声",
            },
            "mp3": {},
        }
        captured_payloads: list[dict] = []

        class _FakeResp:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def read(self) -> bytes:
                return self._data

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        wav_dummy = _generate_sine_wav(duration_sec=0.05)

        def _fake_urlopen(req, timeout=60):
            captured_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp(wav_dummy)

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            # 1. Unspecified / empty -> config defaults
            server._synth_irodori_raw_wav("テスト1", cfg, voice_override=None, caption_override="")
            self.assertEqual(captured_payloads[-1]["voice"], "secretary")
            self.assertEqual(captured_payloads[-1]["irodori"]["caption"], "既定の落ち着いた声")

            # 2. Explicit override -> overrides both
            server._synth_irodori_raw_wav(
                "テスト2",
                cfg,
                voice_override="gemini_voice",
                caption_override="明るい声",
            )
            self.assertEqual(captured_payloads[-1]["voice"], "gemini_voice")
            self.assertEqual(captured_payloads[-1]["irodori"]["caption"], "明るい声")

            # 3. Explicit "none" -> clears both without falling back to config defaults
            server._synth_irodori_raw_wav(
                "テスト3",
                cfg,
                voice_override="none",
                caption_override="none",
            )
            self.assertEqual(captured_payloads[-1]["voice"], "none")
            self.assertNotIn("caption", captured_payloads[-1].get("irodori", {}))

    def test_legacy_text_plain_and_tag_only_204(self) -> None:
        cfg = {"backend": "voicevox", "normalize_text": True, "mp3": {}}
        norm = TextNormalizer(None)
        httpd, port = self._start_server(cfg, normalizer=norm)
        called: list[dict] = []

        def _fake_synth(text, c, **kwargs):
            called.append({"text": text, **kwargs})
            return b"\xff\xfb\x90\x00fake-mp3"

        try:
            with mock.patch("server.synthesize_audio", side_effect=_fake_synth):
                # Legacy text/plain works with defaults
                code, body = _http_post(
                    port,
                    "/tts",
                    "こんにちは".encode("utf-8"),
                    content_type="text/plain; charset=utf-8",
                )
                self.assertEqual(code, 200)
                self.assertEqual(body, b"\xff\xfb\x90\x00fake-mp3")
                self.assertEqual(len(called), 1)
                self.assertIsNone(called[0]["voice_override"])
                self.assertIsNone(called[0]["caption_override"])

                # Tag-only text returns 204 without calling backend
                code2, body2 = _http_post(
                    port,
                    "/tts",
                    json.dumps({"text": "[happy] <whisper>"}).encode("utf-8"),
                )
                self.assertEqual(code2, 204)
                self.assertEqual(body2, b"")
                self.assertEqual(len(called), 1)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_synthesis_queue_concurrent_priority_order(self) -> None:
        cfg = {"backend": "voicevox", "mp3": {}}
        httpd, port = self._start_server(cfg)

        first_started = threading.Event()
        release_first = threading.Event()
        execution_order: list[str] = []
        order_lock = threading.Lock()

        def _fake_synth(text, c, **kwargs):
            with order_lock:
                execution_order.append(text)
            if text == "blocker":
                first_started.set()
                release_first.wait(timeout=3.0)
            else:
                time.sleep(0.02)
            return b"\xff\xfb\x90\x00" + text.encode("utf-8")

        results: dict[str, int] = {}

        def _worker(label: str, priority: str) -> None:
            code, _ = _http_post(
                port,
                "/tts",
                json.dumps({"text": label, "priority": priority}).encode("utf-8"),
            )
            results[label] = code

        try:
            with mock.patch("server.synthesize_audio", side_effect=_fake_synth):
                t_blocker = threading.Thread(target=_worker, args=("blocker", "reply"))
                t_blocker.start()
                self.assertTrue(first_started.wait(timeout=2.0))

                # Enqueue lower priority first, then notice, then reply while blocker holds slot
                t_mono = threading.Thread(target=_worker, args=("mono1", "monologue"))
                t_notice = threading.Thread(target=_worker, args=("notice1", "notice"))
                t_reply = threading.Thread(target=_worker, args=("reply1", "reply"))
                t_mono.start()
                time.sleep(0.03)
                t_notice.start()
                time.sleep(0.03)
                t_reply.start()
                time.sleep(0.06)

                release_first.set()
                for th in (t_blocker, t_mono, t_notice, t_reply):
                    th.join(timeout=5.0)

            self.assertEqual(execution_order, ["blocker", "reply1", "notice1", "mono1"])
            self.assertEqual(results, {"blocker": 200, "reply1": 200, "notice1": 200, "mono1": 200})
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_synthesis_queue_monologue_204_reply_503_and_queue_full(self) -> None:
        cfg = {"backend": "voicevox", "mp3": {}}
        q = server.SynthesisQueue(max_queue_size=1)
        httpd, port = self._start_server(cfg, synth_queue=q)

        first_started = threading.Event()
        release_first = threading.Event()

        def _fake_synth(text, c, **kwargs):
            if text == "hold":
                first_started.set()
                release_first.wait(timeout=3.0)
            return b"\xff\xfb\x90\x00ok"

        try:
            with mock.patch("server.synthesize_audio", side_effect=_fake_synth):
                t_hold = threading.Thread(
                    target=lambda: _http_post(port, "/tts", json.dumps({"text": "hold"}).encode("utf-8"))
                )
                t_hold.start()
                self.assertTrue(first_started.wait(timeout=2.0))

                # 1. Monologue expires quickly -> HTTP 204
                code_mono, body_mono = _http_post(
                    port,
                    "/tts",
                    json.dumps({"text": "m", "priority": "monologue", "max_wait_sec": 0.08}).encode("utf-8"),
                )
                self.assertEqual(code_mono, 204)
                self.assertEqual(body_mono, b"")

                # 2. Reply times out -> HTTP 503
                code_rep, body_rep = _http_post(
                    port,
                    "/tts",
                    json.dumps({"text": "r", "priority": "reply", "max_wait_sec": 0.08}).encode("utf-8"),
                )
                self.assertEqual(code_rep, 503)
                self.assertEqual(json.loads(body_rep.decode("utf-8"))["error"], "queue_expired")

                # 3. Queue full (max_queue_size=1) -> second waiter gets HTTP 503 immediately
                waiter_res: list[int] = []
                t_wait = threading.Thread(
                    target=lambda: waiter_res.append(
                        _http_post(
                            port,
                            "/tts",
                            json.dumps({"text": "w1", "priority": "reply", "max_wait_sec": 2.0}).encode("utf-8"),
                        )[0]
                    )
                )
                t_wait.start()
                time.sleep(0.05)
                code_full, body_full = _http_post(
                    port,
                    "/tts",
                    json.dumps({"text": "w2", "priority": "reply", "max_wait_sec": 2.0}).encode("utf-8"),
                )
                self.assertEqual(code_full, 503)
                self.assertEqual(json.loads(body_full.decode("utf-8"))["error"], "queue_queue_full")

                release_first.set()
                t_hold.join(timeout=3.0)
                t_wait.join(timeout=3.0)
                self.assertEqual(waiter_res, [200])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_playback_lease_lifecycle_410_and_short_ttl_auto_reclaim(self) -> None:
        cfg = {"backend": "voicevox", "mp3": {}}
        lm = server.PlaybackLeaseManager(min_lease_sec=0.05, default_lease_sec=0.15)
        httpd, port = self._start_server(cfg, lease_manager=lm)
        try:
            # Acquire
            code, raw = _http_post(
                port,
                "/tts/playback/acquire",
                json.dumps({"client_id": "muse", "priority": "reply", "lease_sec": 0.12}).encode("utf-8"),
            )
            self.assertEqual(code, 200)
            lease_id = json.loads(raw.decode("utf-8"))["lease_id"]

            # Renew valid lease
            code_r, raw_r = _http_post(
                port,
                "/tts/playback/renew",
                json.dumps({"lease_id": lease_id, "extend_sec": 0.12}).encode("utf-8"),
            )
            self.assertEqual(code_r, 200)
            self.assertFalse(json.loads(raw_r.decode("utf-8"))["preempted"])

            # Renew unknown lease -> 410
            code_bad, _ = _http_post(
                port,
                "/tts/playback/renew",
                json.dumps({"lease_id": "non-existent"}).encode("utf-8"),
            )
            self.assertEqual(code_bad, 410)

            # Do NOT release: let short TTL expire -> next client auto-reclaims cleanly
            t0 = time.monotonic()
            code2, raw2 = _http_post(
                port,
                "/tts/playback/acquire",
                json.dumps({"client_id": "gemini", "priority": "reply", "lease_sec": 0.2, "max_wait_sec": 1.0}).encode("utf-8"),
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(code2, 200)
            self.assertGreaterEqual(elapsed, 0.08)
            lease_id2 = json.loads(raw2.decode("utf-8"))["lease_id"]

            # Old lease renew -> 410
            code_old, _ = _http_post(
                port,
                "/tts/playback/renew",
                json.dumps({"lease_id": lease_id}).encode("utf-8"),
            )
            self.assertEqual(code_old, 410)

            # Idempotent release
            code_rel1, raw_rel1 = _http_post(
                port, "/tts/playback/release", json.dumps({"lease_id": lease_id2}).encode("utf-8")
            )
            code_rel2, raw_rel2 = _http_post(
                port, "/tts/playback/release", json.dumps({"lease_id": lease_id2}).encode("utf-8")
            )
            self.assertEqual(code_rel1, 200)
            self.assertTrue(json.loads(raw_rel1.decode("utf-8"))["released"])
            self.assertEqual(code_rel2, 200)
            self.assertFalse(json.loads(raw_rel2.decode("utf-8"))["released"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_playback_lease_barge_in_grace_and_reply_protection(self) -> None:
        cfg = {"backend": "voicevox", "mp3": {}}
        lm = server.PlaybackLeaseManager(
            min_lease_sec=0.1,
            default_lease_sec=5.0,
            preempt_grace_sec=0.25,
        )
        httpd, port = self._start_server(cfg, lease_manager=lm)
        try:
            # 1. Monologue acquires long lease
            code_m, raw_m = _http_post(
                port,
                "/tts/playback/acquire",
                json.dumps({"client_id": "muse", "priority": "monologue", "lease_sec": 5.0}).encode("utf-8"),
            )
            self.assertEqual(code_m, 200)
            mono_lease = json.loads(raw_m.decode("utf-8"))["lease_id"]

            # 2. Reply requests barge-in in background; monologue checks renew -> sees preempted=True
            reply_out: dict = {}

            def _req_reply():
                t0 = time.monotonic()
                c, b = _http_post(
                    port,
                    "/tts/playback/acquire",
                    json.dumps({"client_id": "gemini", "priority": "reply", "lease_sec": 5.0, "max_wait_sec": 2.0}).encode("utf-8"),
                )
                reply_out["code"] = c
                reply_out["body"] = json.loads(b.decode("utf-8"))
                reply_out["elapsed"] = time.monotonic() - t0

            t_rep = threading.Thread(target=_req_reply)
            t_rep.start()
            time.sleep(0.05)

            code_rn, raw_rn = _http_post(
                port,
                "/tts/playback/renew",
                json.dumps({"lease_id": mono_lease, "extend_sec": 5.0}).encode("utf-8"),
            )
            self.assertEqual(code_rn, 200)
            self.assertTrue(json.loads(raw_rn.decode("utf-8"))["preempted"])

            # Do NOT call release from monologue -> grace period (0.25s) auto-transfers to reply
            t_rep.join(timeout=3.0)
            self.assertEqual(reply_out["code"], 200)
            self.assertGreaterEqual(reply_out["elapsed"], 0.18)
            self.assertLess(reply_out["elapsed"], 1.5)
            reply_lease = reply_out["body"]["lease_id"]

            # 3. While reply holds lease: monologue times out with 204, another reply times out with 503 + fallback_play
            code_m2, body_m2 = _http_post(
                port,
                "/tts/playback/acquire",
                json.dumps({"client_id": "muse", "priority": "monologue", "max_wait_sec": 0.08}).encode("utf-8"),
            )
            self.assertEqual(code_m2, 204)
            self.assertEqual(body_m2, b"")

            code_r2, body_r2 = _http_post(
                port,
                "/tts/playback/acquire",
                json.dumps({"client_id": "muse", "priority": "reply", "max_wait_sec": 0.08}).encode("utf-8"),
            )
            self.assertEqual(code_r2, 503)
            self.assertTrue(json.loads(body_r2.decode("utf-8"))["fallback_play"])

            # Cleanup
            _http_post(port, "/tts/playback/release", json.dumps({"lease_id": reply_lease}).encode("utf-8"))
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_clamp_wait_sec_caps_server_side(self) -> None:
        self.assertEqual(server.clamp_wait_sec("monologue", None), 30.0)
        self.assertEqual(server.clamp_wait_sec("monologue", 9999.0), 60.0)
        self.assertEqual(server.clamp_wait_sec("reply", None), 120.0)
        self.assertEqual(server.clamp_wait_sec("reply", 9999.0), 300.0)
        self.assertEqual(server.clamp_wait_sec("notice", 500.0), 300.0)
        self.assertEqual(server.clamp_wait_sec("monologue", 12.5), 12.5)


if __name__ == "__main__":
    unittest.main()
