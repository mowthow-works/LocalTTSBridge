#!/usr/bin/env python3
"""Unit tests for irodori_setup.py and tray_app Irodori auto-start guards."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

import irodori_setup
import server
import tray_app


class TestIrodoriSetup(unittest.TestCase):
    def test_parse_nvidia_smi_csv_valid(self) -> None:
        csv_out = "NVIDIA GeForce GTX 1650, 4096 MiB, 572.16, 7.5\n"
        gpu = irodori_setup.parse_nvidia_smi_csv(csv_out)
        self.assertIsNotNone(gpu)
        assert gpu is not None
        self.assertEqual(gpu.name, "NVIDIA GeForce GTX 1650")
        self.assertEqual(gpu.vram_mib, 4096)
        self.assertEqual(gpu.driver_version, "572.16")
        self.assertEqual(gpu.driver_major, 572)
        self.assertEqual(gpu.compute_cap, "7.5")

    def test_parse_nvidia_smi_csv_empty(self) -> None:
        self.assertIsNone(irodori_setup.parse_nvidia_smi_csv(""))
        self.assertIsNone(irodori_setup.parse_nvidia_smi_csv("invalid line"))

    def test_eligibility_no_gpu(self) -> None:
        res = irodori_setup.check_irodori_eligibility(
            gpu_override=None,
            use_gpu_override=True,
            free_disk_gb_override=50.0,
        )
        self.assertFalse(res.eligible)
        self.assertEqual(res.profile, "unsupported")
        self.assertTrue(any("NVIDIA GPU" in r for r in res.reasons))

    def test_eligibility_low_vram_rejected(self) -> None:
        gpu = irodori_setup.GPUInfo("GeForce MX250", 2048, "572.16", "6.1")
        res = irodori_setup.check_irodori_eligibility(
            gpu_override=gpu,
            use_gpu_override=True,
            free_disk_gb_override=50.0,
        )
        self.assertFalse(res.eligible)
        self.assertTrue(any("VRAM" in r for r in res.reasons))

    def test_eligibility_old_driver_rejected(self) -> None:
        gpu = irodori_setup.GPUInfo("NVIDIA GeForce RTX 3060", 12288, "551.86", "8.6")
        res = irodori_setup.check_irodori_eligibility(
            gpu_override=gpu,
            use_gpu_override=True,
            free_disk_gb_override=50.0,
        )
        self.assertFalse(res.eligible)
        self.assertTrue(any("ドライバ" in r for r in res.reasons))

    def test_eligibility_low_disk_rejected(self) -> None:
        gpu = irodori_setup.GPUInfo("NVIDIA GeForce GTX 1650", 4096, "572.16", "7.5")
        res = irodori_setup.check_irodori_eligibility(
            gpu_override=gpu,
            use_gpu_override=True,
            free_disk_gb_override=7.5,
        )
        self.assertFalse(res.eligible)
        self.assertTrue(any("空き容量" in r for r in res.reasons))

    def test_eligibility_4gb_low_vram_profile(self) -> None:
        gpu = irodori_setup.GPUInfo("NVIDIA GeForce GTX 1650", 4096, "572.16", "7.5")
        res = irodori_setup.check_irodori_eligibility(
            gpu_override=gpu,
            use_gpu_override=True,
            free_disk_gb_override=50.0,
        )
        self.assertTrue(res.eligible)
        self.assertEqual(res.profile, "low_vram_4gb")
        self.assertEqual(res.reasons, [])

    def test_eligibility_8gb_standard_profile(self) -> None:
        gpu = irodori_setup.GPUInfo("NVIDIA GeForce RTX 4070", 12288, "572.16", "8.9")
        res = irodori_setup.check_irodori_eligibility(
            gpu_override=gpu,
            use_gpu_override=True,
            free_disk_gb_override=50.0,
        )
        self.assertTrue(res.eligible)
        self.assertEqual(res.profile, "standard")

    def test_build_env_content_profiles(self) -> None:
        low = irodori_setup.build_irodori_env_content("low_vram_4gb")
        std = irodori_setup.build_irodori_env_content("standard")
        self.assertIn("IRODORI_CODEC_DEVICE=cpu", low)
        self.assertIn("IRODORI_CODEC_DEVICE=cuda", std)
        self.assertIn("IRODORI_ALLOW_NO_REF_VOICE=true", low)

    def test_patch_pyproject_for_no_git(self) -> None:
        sample = (
            '[project]\n'
            'dependencies = [\n'
            '    "irodori-tts @ git+https://github.com/Aratako/Irodori-TTS.git",\n'
            ']\n\n'
            '[tool.uv]\n'
            'conflicts = []\n\n'
            '[tool.uv.sources]\n'
            'torch = []\n'
        )
        patched = irodori_setup.patch_pyproject_for_no_git(sample)
        self.assertNotIn("git+https://", patched)
        self.assertIn('irodori-tts = { path = "vendor/irodori_tts" }', patched)
        self.assertIn(irodori_setup.DACVAE_ZIP_URL, patched)
        self.assertIn("sys_platform == 'win32'", patched)

    def test_patch_irodori_tts_pyproject_for_no_git(self) -> None:
        sample = (
            '[project]\n'
            'dependencies = [\n'
            '    "silentcipher @ git+https://github.com/SesameAILabs/silentcipher.git@d46d7d0893a583d8968ab3a6626e2289faec9152",\n'
            ']\n\n'
            '[tool.uv.sources]\n'
            'dacvae = { git = "https://github.com/facebookresearch/dacvae" }\n'
        )
        patched = irodori_setup.patch_irodori_tts_pyproject_for_no_git(sample)
        self.assertNotIn("git+https://", patched)
        self.assertNotIn('git = "https://github.com/facebookresearch/dacvae"', patched)
        self.assertIn(irodori_setup.SILENTCIPHER_ZIP_URL, patched)
        self.assertIn(irodori_setup.DACVAE_ZIP_URL, patched)

    def test_ensure_irodori_running_skips_spawn_when_port_already_healthy(self) -> None:
        ctrl = tray_app.BridgeServerController()
        cfg = {
            "backend": "irodori",
            "irodori": {
                "url": "http://127.0.0.1:8088/v1/audio/speech",
                "auto_start": True,
            },
        }
        with mock.patch.object(
            irodori_setup, "probe_irodori_health", return_value={"status": "ok"}
        ), mock.patch("subprocess.Popen") as mock_popen:
            ok = ctrl.ensure_irodori_running(cfg, wait_sec=2.0)
            self.assertTrue(ok)
            mock_popen.assert_not_called()

    def test_list_irodori_voices_local_fallback_without_spawning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            voices_dir = root / "server" / "voices"
            voices_dir.mkdir(parents=True)
            (voices_dir / "secretary.wav").write_bytes(b"RIFF")
            (voices_dir / "hero.mp3").write_bytes(b"ID3")
            (voices_dir / ".gitkeep").write_bytes(b"")

            with mock.patch("urllib.request.urlopen", side_effect=OSError("not running")):
                ids, src = irodori_setup.list_irodori_voices(install_dir=root)
            self.assertEqual(src, "local")
            self.assertEqual(ids, ["none", "hero", "secretary"])

    def test_list_irodori_voices_from_running_api(self) -> None:
        payload = json.dumps(
            {"object": "list", "data": [{"id": "secretary"}, {"id": "none"}, {"id": "narrator"}]}
        ).encode("utf-8")

        class _FakeResp:
            status = 200

            def read(self) -> bytes:
                return payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with mock.patch("urllib.request.urlopen", return_value=_FakeResp()):
            ids, src = irodori_setup.list_irodori_voices("http://127.0.0.1:8088")
        self.assertEqual(src, "api")
        self.assertEqual(ids, ["none", "secretary", "narrator"])

    def test_build_settings_config_preserves_hidden_backend_and_maps_none(self) -> None:
        base = {
            "host": "127.0.0.1",
            "port": 8080,
            "backend": "voicevox",
            "volume": 1.0,
            "voicevox": {"speaker": 8, "auto_start": True, "engine_path": "C:/vv/run.exe"},
            "irodori": {"voice": "secretary", "caption": "old"},
        }
        updated = tray_app.build_settings_config(
            base,
            backend="irodori",
            volume=1.35,
            port=8081,
            lan_expose=True,
            vv_speaker=8,
            vv_auto_start=True,
            vv_engine_path="C:/vv/run.exe",
            ir_voice=tray_app.IRODORI_NONE_DISPLAY,
            ir_caption="新しい声質プロンプト",
        )
        self.assertEqual(updated["backend"], "irodori")
        self.assertEqual(updated["port"], 8081)
        self.assertEqual(updated["host"], "0.0.0.0")
        self.assertEqual(updated["volume"], 1.35)
        self.assertEqual(updated["irodori"]["voice"], "none")
        self.assertEqual(updated["irodori"]["caption"], "新しい声質プロンプト")
        # Hidden VOICEVOX fields remain intact
        self.assertEqual(updated["voicevox"]["speaker"], 8)
        self.assertEqual(updated["voicevox"]["engine_path"], "C:/vv/run.exe")

    def test_check_test_playback_prereq_uninstalled_local_irodori(self) -> None:
        cfg = {"backend": "irodori", "irodori": {"url": "http://127.0.0.1:8088/v1/audio/speech"}}
        with mock.patch.object(irodori_setup, "probe_irodori_health", return_value=None), mock.patch.object(
            irodori_setup, "find_irodori_install", return_value=None
        ):
            msg = tray_app.check_test_playback_prereq(cfg)
        self.assertIsNotNone(msg)
        assert msg is not None
        self.assertIn("未導入", msg)

    def test_synthesize_audio_wav_applies_caption_and_volume(self) -> None:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(b"\x10\x00" * 100)
        sample_wav = buf.getvalue()

        captured_payload: dict = {}

        class _FakeResp:
            def read(self) -> bytes:
                return sample_wav

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def _fake_urlopen(req, timeout=60):
            captured_payload.update(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        cfg = {
            "backend": "irodori",
            "volume": 1.5,
            "normalize_text": False,
            "irodori": {
                "url": "http://127.0.0.1:8088/v1/audio/speech",
                "voice": "none",
                "caption": "テスト用の明るい声",
            },
        }
        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            out_wav = server.synthesize_audio("テスト", cfg, output_format="wav")

        self.assertTrue(out_wav.startswith(b"RIFF"))
        self.assertEqual(captured_payload["voice"], "none")
        self.assertEqual(captured_payload["irodori"]["caption"], "テスト用の明るい声")

    def test_resolve_venv_python_via_readlink_without_mutating_cfg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srv_dir = root / "server"
            venv_dir = srv_dir / ".venv"
            venv_dir.mkdir(parents=True)
            real_py_dir = root / "cpython-3.10.22"
            real_py_dir.mkdir()
            py_name = "python.exe" if irodori_setup.os.name == "nt" else "python"
            (real_py_dir / py_name).write_bytes(b"")

            junction_path = str(root / "cpython-3.10-none")
            cfg_path = venv_dir / "pyvenv.cfg"
            original = f"home = {junction_path}\r\nversion_info = 3.10.22\r\n"
            cfg_path.write_bytes(original.encode("utf-8"))

            with mock.patch("os.readlink", return_value=f"\\\\?\\{real_py_dir}"), mock.patch(
                "os.path.realpath", side_effect=OSError("WinError 448")
            ):
                py_exe, extra_env = irodori_setup.resolve_venv_python(srv_dir)

            self.assertEqual(py_exe, real_py_dir / py_name)
            self.assertIn("__PYVENV_LAUNCHER__", extra_env)
            self.assertEqual(extra_env["VIRTUAL_ENV"], str(venv_dir))
            # pyvenv.cfg must remain untouched (read-only resolution)
            self.assertEqual(cfg_path.read_bytes().decode("utf-8"), original)

    def test_resolve_venv_python_falls_back_when_target_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srv_dir = root / "server"
            venv_dir = srv_dir / ".venv"
            venv_dir.mkdir(parents=True)
            missing_py_dir = root / "no-python-here"
            missing_py_dir.mkdir()

            cfg_path = venv_dir / "pyvenv.cfg"
            cfg_path.write_text(f"home = {missing_py_dir}\n", encoding="utf-8")

            with mock.patch("os.readlink", side_effect=OSError("not a link")):
                py_exe, extra_env = irodori_setup.resolve_venv_python(srv_dir)

            scripts_name = "Scripts" if irodori_setup.os.name == "nt" else "bin"
            py_name = "python.exe" if irodori_setup.os.name == "nt" else "python"
            self.assertEqual(py_exe, venv_dir / scripts_name / py_name)
            self.assertEqual(extra_env, {})

    def test_validate_irodori_voice_name(self) -> None:
        self.assertEqual(irodori_setup.validate_irodori_voice_name("  secretary_v2-1 "), "secretary_v2-1")
        for bad in ["", "   ", "日本語", "my voice", "a/b", "a\\b", "foo*bar", "none", "NO_REF", "null", "CON"]:
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                irodori_setup.validate_irodori_voice_name(bad)

    def test_save_irodori_voice_and_reflected_in_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(irodori_setup.irodori_voice_exists("announcer", install_dir=root))

            saved = irodori_setup.save_irodori_voice("announcer", b"RIFFfakewav", install_dir=root)
            self.assertTrue(saved.is_file())
            self.assertEqual(saved.name, "announcer.wav")
            self.assertTrue(irodori_setup.irodori_voice_exists("announcer", install_dir=root))

            # Duplicate without overwrite raises FileExistsError
            with self.assertRaises(FileExistsError):
                irodori_setup.save_irodori_voice("announcer", b"RIFFnew", overwrite=False, install_dir=root)

            # Overwrite succeeds
            irodori_setup.save_irodori_voice("announcer", b"RIFFnew", overwrite=True, install_dir=root)
            self.assertEqual(saved.read_bytes(), b"RIFFnew")

            # Reflected immediately in list_irodori_voices (local fallback)
            with mock.patch("urllib.request.urlopen", side_effect=OSError("offline")):
                ids, src = irodori_setup.list_irodori_voices(install_dir=root)
            self.assertEqual(src, "local")
            self.assertIn("announcer", ids)

    def test_build_ref_voice_take_config_forces_none_no_chunk_seed_and_unity_volume(self) -> None:
        base = {
            "backend": "voicevox",
            "volume": 1.8,
            "irodori": {
                "url": "http://127.0.0.1:8088/v1/audio/speech",
                "voice": "secretary",
                "caption": "old",
                "seed": 42,
                "chunking_enabled": True,
            },
        }
        take_cfg = tray_app.build_ref_voice_take_config(base, caption="落ち着いた男性の声", seed=123456)
        self.assertEqual(take_cfg["backend"], "irodori")
        self.assertEqual(take_cfg["volume"], 1.0)
        self.assertEqual(take_cfg["irodori"]["voice"], "none")
        self.assertEqual(take_cfg["irodori"]["caption"], "落ち着いた男性の声")
        self.assertFalse(take_cfg["irodori"]["chunking_enabled"])
        self.assertEqual(take_cfg["irodori"]["seed"], 123456)
        # Base config must remain unmodified
        self.assertEqual(base["irodori"]["voice"], "secretary")
        self.assertEqual(base["irodori"]["seed"], 42)

        # Verify actual payload sent by server.synthesize_audio includes seed & chunking_enabled=False
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(b"\x10\x00" * 50)
        sample_wav = buf.getvalue()
        captured: dict = {}

        class _FakeResp:
            def read(self) -> bytes:
                return sample_wav

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def _fake_open(req, timeout=60):
            captured.update(json.loads(req.data.decode("utf-8")))
            return _FakeResp()

        with mock.patch("urllib.request.urlopen", side_effect=_fake_open):
            server.synthesize_audio(tray_app.DEFAULT_REF_VOICE_TEXT, take_cfg, output_format="wav")

        self.assertEqual(captured["voice"], "none")
        self.assertEqual(captured["irodori"]["seed"], 123456)
        self.assertIs(captured["irodori"]["chunking_enabled"], False)


if __name__ == "__main__":
    unittest.main()
