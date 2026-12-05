#!/usr/bin/env python3
"""Unit tests for irodori_setup.py and tray_app Irodori auto-start guards."""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

import irodori_setup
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


if __name__ == "__main__":
    unittest.main()
