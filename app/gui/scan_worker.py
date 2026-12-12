"""Scan worker thread: runs one ScanCoordinator scan and analyses each completed point."""

from __future__ import annotations

import threading
from pathlib import Path

import numpy as np
from PySide6.QtCore import QThread, Signal

from acquisition.coordinator import ScanCoordinator, scan_plan, validate_params
from analysis.session_analysis import analyze_raw, camera_row
from devices.asi_camera import ASICameraClient
from devices.monochromator import MonochromatorController
from devices.ocean_hdx import OceanHDXController

class CharacterizationWorker(QThread):
    point_done = Signal(dict, object, object)   # result row, wavelength array (None: camera only), HDX average
    status = Signal(str)
    progress = Signal(int, int)
    failed = Signal(str)
    ask_user = Signal(str)   # GUI shows the message, then calls answer(ok)

    def __init__(self, mono: MonochromatorController, hdx: OceanHDXController | None,
                 params: dict, run_dir: Path, parent=None, camera_factory=ASICameraClient,
                 camera_handover=None):
        super().__init__(parent)
        self.mono, self.hdx, self.p = mono, hdx, params  # hdx None: camera-only scan
        self.run_dir = run_dir
        self.camera_factory = camera_factory
        self.camera_handover = camera_handover  # Camera tab client, lent after its preview has stopped
        # Built now (no I/O) so abort always has one owner; the camera is attached in run()
        self.coordinator = ScanCoordinator(
            mono, hdx, params, run_dir, None, prompt=self._prompt,
            on_state=lambda state, detail: self.status.emit(f"{state.value}: {detail}" if detail else state.value),
            on_point=self._on_point)
        self._answer = threading.Event()
        self._answer_ok = False

    def abort(self):
        self.coordinator.abort()
        self._answer_ok = False
        self._answer.set()

    def answer(self, ok: bool):
        self._answer_ok = ok
        self._answer.set()

    def _prompt(self, text: str) -> bool:
        """Block the worker until the operator confirms a manual step."""
        self._answer.clear()
        if self.coordinator.aborted:
            return False
        self.ask_user.emit(text)
        self._answer.wait()
        return self._answer_ok and not self.coordinator.aborted

    def _on_point(self, point: dict, wl: np.ndarray, raw_scans: list):
        """Analysis of one completed (already saved) point; raw data is never changed here."""
        res, avg = {}, None
        if wl is not None:
            res, avg = analyze_raw(wl, raw_scans, point["target_nm"], point["direction"],
                                   point["reported_nm"], self.hdx.dark if self.hdx.dark_active else None,
                                   self.hdx.max_intensity)
        else:  # camera only: no spectral metrics exist
            res = {"set_wavelength": point["target_nm"], "direction": point["direction"],
                   "reported_position": point["reported_nm"]}
        if "camera" in point:
            res.update(camera_row(self.run_dir, point))
            res["camera_file"] = str(self.run_dir / point["camera"]["file"])  # preview only, popped by the GUI
        self.point_done.emit(res, wl, avg)
        self.progress.emit(point["index"] + 1, self._total)

    def run(self):
        p = self.p
        self._total = len(scan_plan(p["start"], p["stop"], p["step"], p["backward"]))
        camera, own_camera = None, False
        hdx = self.hdx
        previous_subtract = hdx.subtract_dark if hdx is not None else None  # restored below
        try:
            modes = {self.mono.is_simulated}
            if hdx is not None:
                modes.add(hdx.is_simulated)
            if p.get("camera"):
                modes.add(p["camera"]["simulate"])
            # before a camera process is opened; the coordinator checks the opened camera again
            validate_params(p, [c for c, used in (("camera", p.get("camera")), ("hdx", hdx)) if used], modes)
            if p.get("camera"):
                if self.camera_handover is not None:  # waits until the live preview exposure has ended
                    camera = self.camera_handover.acquire(lambda: self.coordinator.aborted)
                if self.coordinator.aborted:
                    return
                if camera is None:  # Camera tab not connected: this scan owns its own camera process
                    camera = self.camera_factory(simulate=p["camera"]["simulate"], log_path=self.run_dir / "camera.log",
                                                 index=p["camera"].get("index", 0))
                    own_camera = True
            if hdx is not None:
                hdx.subtract_dark = True
            self.coordinator.camera = camera
            if self.coordinator.aborted:  # aborted while the camera process was starting
                return
            self.coordinator.run()
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            if hdx is not None:
                hdx.subtract_dark = previous_subtract
            if camera is not None and own_camera:  # a lent camera goes back to the Camera tab
                camera.close()
