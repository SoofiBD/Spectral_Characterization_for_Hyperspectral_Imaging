"""Scan coordinator: the single owner of the monochromator during a scan.

Per point: GOTO -> OK:DONE (with timeout) -> check the reported position -> settle -> optional HDX
raw exposures -> camera RAW16 frame(s) -> written and hashed -> manifest updated -> point done.
With camera_frames > 1 every repeat is its own raw file; readers average them (never combined on disk).
The camera is the primary channel; the HDX is optional (hdx=None). At least one channel is required.
Acquisition is sequential (HDX, then camera); simultaneous exposure is not implemented.
"""

from __future__ import annotations

import platform
import math
import subprocess
import threading
import copy
import sys
import time
from enum import Enum
from pathlib import Path
from typing import Callable

import numpy as np

from acquisition.camera_measurement import check_raw16
from acquisition.hdx_measurement import record_hdx_exposure, store_dark, write_dark_reference
from acquisition.session import Session, save_spectra, utc_now
from devices.contracts import Camera, Spectrometer, scan_access
from devices.monochromator import MOVE_TIMEOUT_S, MonochromatorController, MonochromatorError

POSITION_TOLERANCE_NM = 0.5  # reported vs target; lab firmware reports within ~0.01 nm
MIN_PREPOSITION_NM = 200.0  # lowest pre-position target (lower limit of the simulator/firmware range)


def preposition_target(start: float, step: float) -> float:
    """First move: two steps below the start, so the forward scan approaches from below. Starts
    closer than two steps to MIN_PREPOSITION_NM cannot be approached from below."""
    return max(start - 2 * step, MIN_PREPOSITION_NM)


class State(str, Enum):
    IDLE = "Idle"
    PREPARING = "Preparing"
    MOVING = "Moving"
    SETTLING = "Settling"
    ACQUIRING = "Acquiring"
    SAVING = "Saving"
    COMPLETE = "Complete"
    STOPPING = "Stopping"
    ABORTED = "Aborted"
    FAILED = "Failed"


class ScanAborted(Exception):
    pass


def scan_plan(start: float, stop: float, step: float, backward: bool) -> list[tuple[str, float]]:
    if not all(math.isfinite(x) for x in (start, stop, step)) or step <= 0 or stop < start:
        raise ValueError("Invalid scan range or step")
    n = int(np.floor(round((stop - start) / step, 9))) + 1
    fwd = np.round(start + step * np.arange(n), 6)
    plan = [("forward", float(w)) for w in fwd]
    if backward:  # the turnaround point is measured once: repeating it would not be a backward approach
        plan += [("backward", float(w)) for w in fwd[-2::-1]]
    return plan


class ScanParamError(ValueError):
    """Invalid scan parameters; `title` is the GUI warning title."""

    def __init__(self, title: str, text: str):
        super().__init__(text)
        self.title = title


def validate_params(p: dict, channels: list[str], modes: set[bool]) -> None:
    """The one check of scan parameters, run by the GUI before Start, by the worker before it opens
    a camera and by the coordinator before a session exists. channels: "camera"/"hdx" in use;
    modes: is_simulated of every device in use (plus the GUI's selected mode)."""
    if not channels:
        raise ScanParamError("No channel", "Select the camera and/or the optional HDX spectrometer.")
    if p["stop"] < p["start"]:
        raise ScanParamError("Invalid range",
                             "Stop wavelength must be greater than or equal to start (equal = one wavelength).")
    if len(modes) != 1:
        raise ScanParamError("Device mode mismatch", "Reconnect all devices in the selected simulation/hardware mode.")
    scan_plan(p["start"], p["stop"], p["step"], p["backward"])
    if not math.isfinite(p["settle_s"]) or p["settle_s"] < 0:
        raise ValueError("Invalid settling time")
    if "hdx" in channels and any(not isinstance(p[k], int) or p[k] < 1 for k in ("averages", "dark_averages")):
        raise ValueError("Exposure counts must be positive")
    for key, default in (("position_tolerance_nm", POSITION_TOLERANCE_NM), ("move_timeout_s", MOVE_TIMEOUT_S)):
        if not math.isfinite(p.get(key, default)) or p.get(key, default) < 0:
            raise ValueError(f"Invalid {key}")
    frames = p.get("camera_frames") or 1  # None: camera not used
    if "camera" in channels and (not isinstance(frames, int) or not 1 <= frames <= 20):
        raise ScanParamError("Invalid camera frames", "Camera frames per point must be 1-20")
    if p.get("kind") == "white" and not p["measure_dark"]:
        raise ScanParamError("Dark required", "A white-reference run requires a fresh dark measurement")


def scan_summary(p: dict) -> tuple[int, int, float]:
    """Positions, HDX sample exposures (0 without HDX) and the first-move target of a scan."""
    plan = scan_plan(p["start"], p["stop"], p["step"], p["backward"])
    return len(plan), len(plan) * p["averages"] if p["hdx"] else 0, preposition_target(plan[0][1], p["step"])


class ScanCoordinator:
    def __init__(self, mono: MonochromatorController, hdx: Spectrometer | None, params: dict,
                 session_dir: Path, camera: Camera | None = None,
                 prompt: Callable[[str], bool] | None = None,
                 on_state: Callable[[State, str], None] | None = None,
                 on_point: Callable[[dict, np.ndarray, list], None] | None = None):
        self.mono, self.hdx, self.camera, self.p = mono, hdx, camera, params
        self.session_dir = session_dir
        self.prompt = prompt
        self.on_state = on_state or (lambda state, detail: None)
        self.on_point = on_point or (lambda point, wl, raw: None)
        self.state = State.IDLE
        self.session: Session | None = None
        self._camera_dark: dict | None = None
        self._abort = False
        self._stop = threading.Event()
        self._exposing = False  # a camera exposure is running; guarded by _abort_lock
        self._abort_lock = threading.Lock()

    def abort(self):
        """Stop before the next move/exposure; a running camera exposure is cancelled. The camera
        process is ended only when an exposure is running: an idle camera stays usable."""
        with self._abort_lock:
            self._abort = True
            exposing = self._exposing
        self._stop.set()
        self._set(State.STOPPING, "Waiting for active device I/O; motor motion is not physically stopped")
        if exposing:
            self.camera.abort()

    @property
    def aborted(self) -> bool:
        return self._abort

    def _set(self, state: State, detail: str = ""):
        self.state = state
        self.on_state(state, detail)

    def _check_abort(self):
        if self._abort:
            raise ScanAborted

    @property
    def channels(self) -> list[str]:
        return [name for name, dev in (("camera", self.camera), ("hdx", self.hdx)) if dev is not None]

    @property
    def _simulated(self) -> bool:
        return self.mono.is_simulated  # all devices share one mode (checked before the session starts)

    def run(self) -> Session:
        with scan_access(self.mono, *([self.hdx] if self.hdx is not None else [])):
            return self._run_owned()

    def _run_owned(self) -> Session:
        """Run the scan. Returns the session; raises on failure (manifest says "failed")."""
        modes = {self.mono.is_simulated}
        if self.hdx is not None:
            modes.add(self.hdx.is_simulated)
        if self.camera is not None:
            modes.add(self.camera.simulated)
        validate_params(self.p, self.channels, modes)
        self._set(State.PREPARING)
        try:
            self.session = Session(self.session_dir, self._session_info())
        except Exception as exc:
            self._set(State.FAILED, str(exc))
            raise
        try:
            self._check_abort()
            self._run()
            self._check_abort()
        except Exception as exc:
            if self._abort:  # any error after the operator's abort ends the run as aborted
                self._set(State.STOPPING)
                self.session.finish("aborted", None if isinstance(exc, ScanAborted) else str(exc))
                self._set(State.ABORTED, f"{len(self.session.manifest['points'])} points kept")
                return self.session
            self.session.finish("failed", str(exc))
            self._set(State.FAILED, str(exc))
            raise
        self.session.finish("complete")
        self._set(State.COMPLETE)
        return self.session

    def _run(self):
        p, s = self.p, self.session
        if self.hdx is not None:
            self.hdx.set_integration_time(p["integration_ms"])
        if self.camera is not None:
            c = p["camera"]
            s.manifest["camera_settings"] = self.camera.configure(
                c["exposure_us"], c["gain"], c["offset"], c["bin"], tuple(c.get("roi", (0, 0, 0, 0))))
        if (settle := self._settle_temperature()) is not None:
            s.manifest["temperature_settle"] = settle
            s.manifest["camera_settings"] = dict(self.camera.settings)  # COOLER replies updated temperature_c
            s.checkpoint()
        if self.hdx is not None:  # HDX dark state; the camera dark is recorded as references.camera_dark
            s.manifest["parameters"]["dark"] = ("measured before scan" if p["measure_dark"] else
                                                "existing dark" if self.hdx.dark_active else "none (raw counts)")
        else:
            s.manifest["parameters"]["dark"] = "camera dark measured before scan" if p["measure_dark"] else "none (raw counts)"
        s.checkpoint()
        if p["measure_dark"]:
            self._measure_dark()
        else:
            self._record_references()
        if p.get("kind") == "white" and not self._simulated:
            self._confirm("Place the uniform white reference in the measurement plane, then press OK.")
        plan = scan_plan(p["start"], p["stop"], p["step"], p["backward"])
        # Approach the start from below so the forward scan has a consistent backlash direction
        self._check_abort()
        self._set(State.MOVING, "pre-positioning")
        target = preposition_target(plan[0][1], p["step"])
        reported, timing = self._move(target)
        s.manifest["preposition"] = {"target_nm": target, "reported_nm": reported, **timing}
        s.checkpoint()
        for i, (direction, w) in enumerate(plan):
            self._point(i, direction, w)

    def _settle_temperature(self, poll_s=5.0, window_s=60.0, band_c=0.3, timeout_s=1200.0,
                            sleep=time.sleep, clock=time.monotonic) -> dict | None:
        """Wait until the sensor temperature held within band_c for window_s. Reads it by re-sending
        COOLER with the current values (no state change). None when there is no cooler to wait for."""
        cam = self.camera
        controls = (cam.settings or {}).get("controls", {}) if cam is not None and not cam.simulated else {}
        if (controls.get("cooler_on") or {}).get("value") != 1:
            return None
        target = (controls.get("target_temp_c") or {}).get("value")
        if target is None:
            raise RuntimeError("Cooler is on but the camera reports no target temperature")
        t0, readings = clock(), []
        while True:
            self._check_abort()
            t = cam.set_cooler(True, target)["temperature_c"]
            if t is None:
                raise RuntimeError("Sensor temperature unreadable while waiting for the cooler")
            now = clock()
            readings.append((now, t))
            self._set(State.PREPARING, f"waiting for sensor temperature: {t:.1f} °C (target {target} °C)")
            recent = [v for ts, v in readings if ts >= now - window_s]
            if now - t0 >= window_s and max(recent) - min(recent) <= band_c:
                return {"start_c": readings[0][1], "end_c": t, "target_c": target, "duration_s": now - t0}
            if now - t0 >= timeout_s:
                raise RuntimeError(f"Sensor temperature not stable within {timeout_s / 60:.0f} min "
                                   f"(last {t:.1f} °C, target {target} °C)")
            sleep(poll_s)

    def _move(self, target):
        started, clock = utc_now(), time.monotonic()
        reported = self.mono.goto(target, self.p.get("move_timeout_s", MOVE_TIMEOUT_S))
        tolerance = self.p.get("position_tolerance_nm", POSITION_TOLERANCE_NM)
        if not math.isfinite(tolerance) or tolerance < 0:
            raise ValueError("Invalid position tolerance")
        if not math.isfinite(reported) or abs(reported - target) > tolerance:
            raise MonochromatorError(f"Reported position {reported:g} nm differs from target {target:g} nm")
        return reported, {"started_utc": started, "finished_utc": utc_now(),
                          "duration_s": time.monotonic() - clock}

    def _point(self, i: int, direction: str, w: float):
        p, s = self.p, self.session
        self._check_abort()
        self._set(State.MOVING, f"{direction}: GOTO {w:g} nm")
        reported, move = self._move(w)
        self._check_abort()
        self._set(State.SETTLING, f"{direction}: {w:g} nm")
        self._stop.wait(p["settle_s"])
        self._check_abort()
        self._set(State.ACQUIRING, f"{direction}: {w:g} nm ({' + '.join(self.channels)})")
        stem = f"{i:04d}_{direction}_{w:g}nm"
        point = {"index": i, "status": "partial", "direction": direction, "target_nm": w,
                 "reported_nm": reported, "move": move, "started_utc": utc_now(),
                 "settle_s": p["settle_s"], "references": list(s.manifest["references"])}
        if self.hdx is not None:
            point["hdx_exposures"] = []
        s.add_point(point)
        raw, wl = [], None
        if self.hdx is not None:
            self._hdx_point(point, stem, w, reported, raw)
            wl = self.hdx.wavelengths
        self._check_abort()
        if self.camera is not None:
            if self.camera.simulated and hasattr(self.camera, "set_scene"):
                self.camera.set_scene(w, False, p.get("kind") == "white")
            n = p.get("camera_frames", 1)
            frames = []
            for j in range(n):  # every repeat is recorded as soon as it is written
                self._check_abort()
                frames.append(self._expose(f"{stem}.npy" if n == 1 else f"{stem}_frame{j:04d}.npy"))
                point["camera"] = {**frames[0], "frames": frames} if n > 1 else frames[0]
                s.checkpoint()
        self._check_abort()
        self._set(State.SAVING, f"{direction}: {w:g} nm")
        point.update(status="complete", finished_utc=utc_now())
        s.checkpoint()
        self.on_point(point, wl, raw)

    def _expose(self, name: str) -> dict:
        """One camera RAW16 frame written to the session and hashed; returns its record."""
        s = self.session
        started = utc_now()
        with self._abort_lock:
            self._check_abort()
            self._exposing = True
        try:
            frame = self.camera.expose(s.root / name)
        finally:
            with self._abort_lock:
                self._exposing = False
        if frame.get("settings") == s.manifest.get("camera_settings"):
            # readers fall back to manifest["camera_settings"]; a copy per frame grows the manifest
            frame = {k: v for k, v in frame.items() if k != "settings"}
        meta = check_raw16(s.root / name, frame, self.camera.info.get("max_intensity"))
        return {**frame, **meta, **s.record(name), "started_utc": started, "finished_utc": utc_now()}

    def _hdx_point(self, point: dict, stem: str, w: float, reported: float, raw: list):
        p, s = self.p, self.session
        wl = self.hdx.wavelengths
        for j in range(p["averages"]):
            self._check_abort()
            record, counts = record_hdx_exposure(s, self.hdx, wl, f"{stem}_exposure{j:04d}.npz")
            point["hdx_exposures"].append(record)
            s.checkpoint()
            raw.append(counts)
        save_spectra(s.root / f"{stem}.npz", wavelength_nm=wl, raw_scans=np.asarray(raw),
                     set_wavelength_nm=w, direction=point["direction"], reported_position_nm=reported,
                     integration_ms=self.hdx.integration_time_ms, captured_at_utc=point["started_utc"])
        point["hdx"] = {**s.record(f"{stem}.npz"), "integration_ms": self.hdx.integration_time_ms,
                        "n_scans": len(raw)}
        s.checkpoint()

    def _measure_dark(self):
        p = self.p
        sim = (self.hdx if self.hdx is not None else self.mono).sim_state if self._simulated else None
        if sim is None:
            self._confirm("Background measurement: block the light (close the shutter or turn the "
                          "lamp off), then press OK.")
        self._set(State.ACQUIRING, "background: " + " + ".join(self.channels))
        if sim:
            sim.light_blocked = True
        try:
            if self.hdx is not None:
                self._measure_hdx_dark()
            if self.camera is not None:
                self._check_abort()
                if self.camera.simulated and hasattr(self.camera, "set_scene"):
                    self.camera.set_scene(p["start"], True, False)
                n = p.get("camera_frames", 1)
                darks = []
                for j in range(n):  # the dark takes as many frames as each point
                    self._check_abort()
                    darks.append(self._expose("camera_dark.npy" if n == 1 else f"camera_dark_{j:04d}.npy"))
                self._camera_dark = {**darks[0], "frames": darks} if n > 1 else darks[0]
                self._record_references()
        finally:
            if sim:
                sim.light_blocked = False
        if sim is None:
            self._confirm("Background stored. Restore the light, then press OK to start the scan.")

    def _measure_hdx_dark(self):
        p = self.p
        scans = []
        s = self.session
        s.manifest["dark_exposures"] = []
        wl = self.hdx.wavelengths
        for i in range(p["dark_averages"]):
            self._check_abort()
            record, counts = record_hdx_exposure(s, self.hdx, wl, f"dark_exposure{i:04d}.npz")
            s.manifest["dark_exposures"].append(record)
            s.checkpoint()
            scans.append(counts)
        store_dark(self.hdx, scans, utc_now())
        self._record_references()

    def _confirm(self, text: str):
        """Operator step; Cancel ends the scan as aborted (nothing measured is lost)."""
        if self.prompt is None:
            raise RuntimeError("A real reference measurement requires operator confirmation")
        self._check_abort()
        if not self.prompt(text):
            self._abort = True
        self._check_abort()

    def _record_references(self):
        s = self.session
        if self.hdx is not None and self.hdx.dark_active and "hdx_dark" not in s.manifest["references"]:
            write_dark_reference(s, self.hdx.wavelengths, self.hdx.dark_scans, self.hdx.dark_integration_ms,
                                 getattr(self.hdx, "dark_captured_utc", None), bool(self.p["measure_dark"]))
        if self._camera_dark is not None and "camera_dark" not in s.manifest["references"]:
            # Settings travel with the reference so analysis can refuse a mismatched dark
            # the dark's own settings (kept by _expose only when they differ from the session's)
            settings = self._camera_dark.get("settings", s.manifest["camera_settings"])
            s.set_reference("camera_dark", {**self._camera_dark, "settings": settings})
        # White (flat) references are separate measurements and are not taken by this scan.

    def _session_info(self) -> dict:
        try:
            mono_status = self.mono.status()
        except MonochromatorError as exc:
            mono_status = f"unavailable: {exc}"
        devices = {"monochromator": {"port": self.mono.port, "simulated": self.mono.is_simulated,
                                     "nm_scale": self.mono.nm_scale, "status": mono_status}}
        if self.hdx is not None:
            devices["spectrometer"] = {"info": self.hdx.device_info, "backend": self.hdx.backend,
                                       "simulated": self.hdx.is_simulated, "max_intensity": self.hdx.max_intensity}
        if self.camera is not None:
            devices["camera"] = {**self.camera.info, "simulated": self.camera.simulated}
        repo = Path(__file__).resolve().parents[1]
        try:
            revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True,
                                               stderr=subprocess.DEVNULL, timeout=5).strip()
            # exit status only: no diff text in memory; untracked files are not counted as dirty
            dirty = subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=repo,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode != 0
        except (OSError, subprocess.SubprocessError):
            revision, dirty = None, None
        parameters = {k: v for k, v in copy.deepcopy(self.p).items() if k not in ("sample", "note")}
        if self.camera is not None:
            parameters.setdefault("camera_frames", 1)
        return {"sample": str(self.p.get("sample") or ""), "note": str(self.p.get("note") or ""),
                "parameters": parameters, "channels": self.channels, "devices": devices,
                "software": {"revision": revision, "dirty": dirty, "python": sys.version.split()[0], "numpy": np.__version__,
                             "platform": platform.platform()}}
