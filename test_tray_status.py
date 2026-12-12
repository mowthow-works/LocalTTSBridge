#!/usr/bin/env python3
"""Unit tests for Issue #19: tray menu status callbacks and background monitor."""

from __future__ import annotations

import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import irodori_setup
import tray_app


class _DummyProc:
    def __init__(self, pid: int = 12345) -> None:
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = 0
        return 0


class TestControllerStatusCallbacks(unittest.TestCase):
    def test_ensure_irodori_running_notifies_on_start_and_ready(self) -> None:
        events: list[bool] = []
        ctrl = tray_app.BridgeServerController()
        ctrl.set_on_status_change(lambda: events.append(ctrl.is_irodori_starting))

        cfg = {
            "backend": "irodori",
            "irodori": {
                "url": "http://127.0.0.1:8088/v1/audio/speech",
                "auto_start": True,
            },
        }
        probe_results = [None, {"status": "ok"}]

        with mock.patch.object(
            irodori_setup, "probe_irodori_health", side_effect=probe_results
        ), mock.patch.object(
            irodori_setup,
            "find_irodori_install",
            return_value=(Path("uv.exe"), Path("C:/fake/irodori/server")),
        ), mock.patch.object(
            irodori_setup,
            "resolve_venv_python",
            return_value=(Path("C:/fake/python.exe"), {}),
        ), mock.patch("subprocess.Popen", return_value=_DummyProc()):
            ok = ctrl.ensure_irodori_running(cfg, wait_sec=5.0)

        self.assertTrue(ok)
        self.assertFalse(ctrl.is_irodori_starting)
        self.assertEqual(events, [True, False])

    def test_ensure_irodori_running_notifies_when_already_healthy(self) -> None:
        called = []
        ctrl = tray_app.BridgeServerController(on_status_change=lambda: called.append(True))
        cfg = {
            "backend": "irodori",
            "irodori": {
                "url": "http://127.0.0.1:8088/v1/audio/speech",
                "auto_start": True,
            },
        }
        with mock.patch.object(irodori_setup, "probe_irodori_health", return_value={"status": "ok"}):
            ok = ctrl.ensure_irodori_running(cfg, wait_sec=2.0)
        self.assertTrue(ok)
        self.assertEqual(len(called), 1)

    def test_ensure_voicevox_running_notifies_and_isolates_callback_exception(self) -> None:
        events: list[bool] = []
        ctrl = tray_app.BridgeServerController()

        def _flaky_cb() -> None:
            events.append(ctrl.is_voicevox_starting)
            raise RuntimeError("boom in status callback")

        ctrl.set_on_status_change(_flaky_cb)
        cfg = {
            "backend": "voicevox",
            "voicevox": {
                "url": "http://127.0.0.1:50021",
                "auto_start": True,
            },
        }
        probe_results = [None, [(3, "3: ずんだもん（ノーマル）")]]

        with mock.patch.object(
            tray_app, "probe_voicevox_speakers", side_effect=probe_results
        ), mock.patch.object(
            tray_app, "find_voicevox_engine_exe", return_value=Path("C:/fake/vv/run.exe")
        ), mock.patch("subprocess.Popen", return_value=_DummyProc()):
            ok = ctrl.ensure_voicevox_running(cfg, wait_sec=5.0)

        self.assertTrue(ok)
        self.assertFalse(ctrl.is_voicevox_starting)
        self.assertEqual(events, [True, False])

    def test_ensure_irodori_running_isolates_callback_exception(self) -> None:
        ctrl = tray_app.BridgeServerController(
            on_status_change=lambda: (_ for _ in ()).throw(RuntimeError("callback boom"))
        )
        cfg = {
            "backend": "irodori",
            "irodori": {
                "url": "http://127.0.0.1:8088/v1/audio/speech",
                "auto_start": True,
            },
        }
        with mock.patch.object(irodori_setup, "probe_irodori_health", return_value={"status": "ok"}):
            self.assertTrue(ctrl.ensure_irodori_running(cfg, wait_sec=2.0))


class TestTrayStatusMonitor(unittest.TestCase):
    def test_refresh_once_tracks_transitions_and_skips_unchanged(self) -> None:
        ctrl = tray_app.BridgeServerController()
        ctrl.cfg = {
            "backend": "irodori",
            "irodori": {"url": "http://127.0.0.1:8088/v1/audio/speech"},
            "voicevox": {"url": "http://127.0.0.1:50021"},
        }

        health_state: dict[str, object] = {"value": None, "calls": 0}

        def _probe_ir(_url: str, _timeout: float):
            health_state["calls"] = int(health_state["calls"]) + 1
            return health_state["value"]

        updates: list[str] = []
        monitor = tray_app.TrayStatusMonitor(
            ctrl,
            on_menu_update=lambda: updates.append(monitor.irodori_status_text()),
            probe_irodori=_probe_ir,
            probe_voicevox=lambda _u, _t: None,
        )

        # Initial evaluation: stopped -> triggers update once
        self.assertTrue(monitor.refresh_once())
        self.assertEqual(updates, ["Irodori-TTS: 未起動"])

        # Reading status text must use cached state without extra HTTP probes
        calls_before = health_state["calls"]
        self.assertEqual(monitor.irodori_status_text(), "Irodori-TTS: 未起動")
        self.assertEqual(health_state["calls"], calls_before)

        # Unchanged state -> no menu update
        self.assertFalse(monitor.refresh_once())
        self.assertEqual(len(updates), 1)

        # Starting state -> skips HTTP probe and transitions to 起動中...
        ctrl._irodori_starting = True
        calls_before = health_state["calls"]
        self.assertTrue(monitor.refresh_once())
        self.assertEqual(health_state["calls"], calls_before)
        self.assertEqual(updates[-1], "Irodori-TTS: 起動中...")

        # Ready state -> transitions to 接続OK
        ctrl._irodori_starting = False
        health_state["value"] = {"status": "ok"}
        self.assertTrue(monitor.refresh_once())
        self.assertEqual(updates[-1], "Irodori-TTS: 接続OK")

        # External engine stop -> transitions back to 未起動
        health_state["value"] = None
        self.assertTrue(monitor.refresh_once())
        self.assertEqual(updates[-1], "Irodori-TTS: 未起動")

    def test_trigger_refresh_wakes_monitor_immediately_and_handles_mid_probe_trigger(self) -> None:
        ctrl = tray_app.BridgeServerController()
        ctrl.cfg = {
            "backend": "irodori",
            "irodori": {"url": "http://127.0.0.1:8088/v1/audio/speech"},
        }

        probe_started = threading.Event()
        release_first_probe = threading.Event()
        probe_count = {"n": 0}
        state = {"healthy": False}

        def _probe_ir(_url: str, _timeout: float):
            probe_count["n"] += 1
            if probe_count["n"] == 1:
                probe_started.set()
                release_first_probe.wait(timeout=2.0)
                return None
            return {"status": "ok"} if state["healthy"] else None

        ok_seen = threading.Event()
        observed: list[str] = []

        def _on_update() -> None:
            txt = monitor.irodori_status_text()
            observed.append(txt)
            if txt == "Irodori-TTS: 接続OK":
                ok_seen.set()

        # Long poll interval ensures only trigger_refresh() can cause the quick re-evaluation
        monitor = tray_app.TrayStatusMonitor(
            ctrl,
            on_menu_update=_on_update,
            poll_interval_sec=30.0,
            probe_irodori=_probe_ir,
            probe_voicevox=lambda _u, _t: None,
        )
        monitor.start()
        try:
            self.assertTrue(probe_started.wait(timeout=2.0))
            # While first probe is in-flight, flip health and trigger refresh
            state["healthy"] = True
            monitor.trigger_refresh()
            release_first_probe.set()

            self.assertTrue(ok_seen.wait(timeout=2.0), f"Expected 接続OK update, got {observed}")
            self.assertEqual(observed[0], "Irodori-TTS: 未起動")
            self.assertEqual(observed[-1], "Irodori-TTS: 接続OK")
        finally:
            monitor.stop(timeout=2.0)

    def test_monitor_survives_menu_update_exception(self) -> None:
        ctrl = tray_app.BridgeServerController()
        ctrl.cfg = {
            "backend": "voicevox",
            "voicevox": {"url": "http://127.0.0.1:50021"},
        }

        vv_state = {"speakers": None}
        calls: list[str] = []
        second_seen = threading.Event()

        def _flaky_update() -> None:
            txt = monitor.voicevox_status_text()
            calls.append(txt)
            if len(calls) == 1:
                raise RuntimeError("transient Win32 menu error")
            second_seen.set()

        monitor = tray_app.TrayStatusMonitor(
            ctrl,
            on_menu_update=_flaky_update,
            poll_interval_sec=30.0,
            probe_irodori=lambda _u, _t: None,
            probe_voicevox=lambda _u, _t: vv_state["speakers"],
        )
        monitor.start()
        try:
            deadline = time.monotonic() + 2.0
            while not calls and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(calls, ["VOICEVOX: 未起動"])

            # Monitor thread must still be alive and deliver subsequent transition
            vv_state["speakers"] = [(3, "3: ずんだもん（ノーマル）")]
            monitor.trigger_refresh()
            self.assertTrue(second_seen.wait(timeout=2.0))
            self.assertEqual(calls[-1], "VOICEVOX: 接続OK")
        finally:
            monitor.stop(timeout=2.0)

    def test_stop_prevents_further_menu_updates(self) -> None:
        ctrl = tray_app.BridgeServerController()
        ctrl.cfg = {
            "backend": "irodori",
            "irodori": {"url": "http://127.0.0.1:8088/v1/audio/speech"},
        }

        updates = {"count": 0}
        first_done = threading.Event()

        def _on_update() -> None:
            updates["count"] += 1
            first_done.set()

        monitor = tray_app.TrayStatusMonitor(
            ctrl,
            on_menu_update=_on_update,
            poll_interval_sec=0.05,
            probe_irodori=lambda _u, _t: None,
            probe_voicevox=lambda _u, _t: None,
        )
        monitor.start()
        self.assertTrue(first_done.wait(timeout=2.0))
        monitor.stop(timeout=2.0)
        count_after_stop = updates["count"]

        self.assertFalse(monitor.refresh_once(force_update=True))
        monitor.trigger_refresh(force_update=True)
        time.sleep(0.15)
        self.assertEqual(updates["count"], count_after_stop)

    def test_periodic_polling_detects_external_start_and_stop(self) -> None:
        ctrl = tray_app.BridgeServerController()
        ctrl.cfg = {
            "backend": "irodori",
            "irodori": {"url": "http://127.0.0.1:8088/v1/audio/speech"},
        }
        external_up = {"ok": False}
        seen_ok = threading.Event()
        seen_stopped_again = threading.Event()
        history: list[str] = []

        def _on_update() -> None:
            txt = monitor.irodori_status_text()
            history.append(txt)
            if txt == "Irodori-TTS: 接続OK":
                seen_ok.set()
            elif seen_ok.is_set() and txt == "Irodori-TTS: 未起動":
                seen_stopped_again.set()

        monitor = tray_app.TrayStatusMonitor(
            ctrl,
            on_menu_update=_on_update,
            poll_interval_sec=0.05,
            probe_irodori=lambda _u, _t: {"status": "ok"} if external_up["ok"] else None,
            probe_voicevox=lambda _u, _t: None,
        )
        monitor.start()
        try:
            deadline = time.monotonic() + 2.0
            while not history and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(history, ["Irodori-TTS: 未起動"])

            # External start without trigger_refresh() -> picked up by periodic polling
            external_up["ok"] = True
            self.assertTrue(seen_ok.wait(timeout=2.0), f"history={history}")

            # External stop without trigger_refresh() -> picked up by periodic polling
            external_up["ok"] = False
            self.assertTrue(seen_stopped_again.wait(timeout=2.0), f"history={history}")
        finally:
            monitor.stop(timeout=2.0)

    def test_non_local_backend_skips_irrelevant_probes(self) -> None:
        ctrl = tray_app.BridgeServerController()
        ctrl.cfg = {"backend": "openai_compat"}
        ir_calls = {"n": 0}
        vv_calls = {"n": 0}

        monitor = tray_app.TrayStatusMonitor(
            ctrl,
            on_menu_update=lambda: None,
            probe_irodori=lambda _u, _t: ir_calls.__setitem__("n", ir_calls["n"] + 1) or None,
            probe_voicevox=lambda _u, _t: vv_calls.__setitem__("n", vv_calls["n"] + 1) or None,
        )
        self.assertTrue(monitor.refresh_once())
        self.assertEqual(ir_calls["n"], 0)
        self.assertEqual(vv_calls["n"], 0)


if __name__ == "__main__":
    unittest.main()
