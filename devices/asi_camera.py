"""Client for the asi_camd camera process (ZWO ASI via the C++ SDK wrapper).

The camera runs in its own process so the ASI SDK and full-resolution frames stay out of the GUI
process. Frames are written by that process straight into the session directory as RAW16 .npy;
only short status lines travel over the pipe. Protocol: see hsi/lamda_hsi/src/asi_camd.cpp.
"""

from __future__ import annotations

import json
import hashlib
import queue
import signal
import subprocess
import sys
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
CAMD_EXE = BASE_DIR / "hsi" / "lamda_hsi" / "build" / "asi_camd"
SIM_CAMD = [sys.executable, str(Path(__file__).with_name("sim_camd.py"))]

STARTUP_TIMEOUT_S = 15.0
COMMAND_TIMEOUT_S = 10.0
READOUT_MARGIN_S = 30.0  # added to the exposure time before an EXPOSE counts as hung
PROTOCOL_VERSION = 4  # 3: READY reports usb3_camera/usb3_host; CONFIG reports "controls"; 4: COOLER command


def usb_summary(info: dict, settings: dict | None = None) -> tuple[str, bool]:
    """Human-readable USB link from the camera info (and bandwidth from applied settings), and
    whether it is a warning: a USB3 camera on a USB2 host path (slow readout, transfer errors)."""
    cam, host = info.get("usb3_camera"), info.get("usb3_host")
    if cam is None or host is None:
        text, warn = "USB link unknown", False
    elif cam and not host:
        text, warn = "USB3 camera on a USB2 host/port: use a direct USB3 port", True
    else:
        text, warn = f"USB{3 if cam else 2} camera, USB{3 if host else 2} host", False
    bw = ((settings or {}).get("controls") or {}).get("bandwidth_overload")
    if bw is not None:
        text += f", bandwidth {bw['value']}%{' (auto)' if bw.get('auto') else ''} (read-only)"
    return text, warn


FLIP_NAMES = {0: "none", 1: "horizontal", 2: "vertical", 3: "both"}


def controls_summary(settings: dict | None) -> tuple[str, bool]:
    """SDK control values and sensor temperature from a CONFIG/COOLER reply, and whether one needs attention:
    high-speed mode may change the ADC depth (saturation level) and a flip changes frame geometry."""
    c = (settings or {}).get("controls") or {}
    if not c:
        return "", False

    def value(name):
        return None if c.get(name) is None else c[name]["value"]
    parts, warn = [], False
    if value("gamma") is not None:
        parts.append(f"gamma {value('gamma')}")
    for name, label in (("high_speed_mode", "high-speed"), ("hardware_bin", "hardware bin"), ("mono_bin", "mono bin")):
        if value(name) is not None:
            parts.append(f"{label} {'ON' if value(name) else 'off'}")
    if value("flip") is not None:
        parts.append(f"flip {FLIP_NAMES.get(value('flip'), value('flip'))}")
    warn = bool(value("high_speed_mode")) or bool(value("flip"))
    if settings.get("temperature_c") is not None:
        parts.append(f"sensor {settings['temperature_c']:.1f} °C")
    if value("cooler_on") is not None:
        cooler = "cooler ON" if value("cooler_on") else "cooler off"
        if value("cooler_on") and value("target_temp_c") is not None:
            cooler += f" → {value('target_temp_c')} °C"
        if value("cooler_power_perc") is not None:
            cooler += f", {value('cooler_power_perc')}% power"
        parts.append(cooler)
    for name, label in (("fan_on", "fan"), ("anti_dew_heater", "anti-dew")):
        if value(name) is not None:
            parts.append(f"{label} {'ON' if value(name) else 'off'}")
    return "SDK: " + ", ".join(parts), warn


class CameraError(Exception):
    """Camera process failure, ERROR reply, or timeout."""


class ASICameraClient:
    """One camera process = the only owner of that camera. Methods block; call them from a worker
    thread. The Camera tab keeps one client for live preview and lends it to a scan."""

    def __init__(self, simulate: bool = False, log_path: Path | None = None, index: int = 0):
        cmd = SIM_CAMD if simulate else [str(CAMD_EXE)]
        if not simulate and not CAMD_EXE.exists():
            raise CameraError(f"{CAMD_EXE} not found. Build it: cmake -S hsi/lamda_hsi -B "
                              "hsi/lamda_hsi/build && "
                              "cmake --build hsi/lamda_hsi/build --target asi_camd")
        self.simulated = simulate
        self.log_path = Path(log_path) if log_path else None  # shown to the user when the camera is lost
        self._log = open(log_path, "ab") if log_path else subprocess.DEVNULL
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()  # one stdin writer at a time (close() runs inside _reply too)
        self.settings: dict | None = None
        self._abort_timer = None
        try:
            self._proc = subprocess.Popen(cmd + [str(index)], stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE, stderr=self._log, text=True,
                                          errors="replace", bufsize=1)
        except OSError as exc:
            self._close_log()
            raise CameraError(f"Cannot start camera process: {exc}") from exc
        threading.Thread(target=self._read_stdout, daemon=True).start()
        try:
            self.info = self._reply("READY", STARTUP_TIMEOUT_S)
            if self.info.get("protocol_version") != PROTOCOL_VERSION:
                raise CameraError("Camera daemon protocol is outdated; rebuild asi_camd")
            if not simulate:
                self.info["driver_sha256"] = hashlib.sha256(CAMD_EXE.read_bytes()).hexdigest()
        except CameraError:
            self.close()
            raise

    @property
    def is_running(self) -> bool:
        """False once the camera process has exited (QUIT, abort, crash or USB loss)."""
        return self._proc.poll() is None

    def _read_stdout(self):
        try:
            for line in self._proc.stdout:
                self._lines.put(line.rstrip("\n"))
        except (OSError, ValueError):
            pass
        finally:
            self._lines.put(None)  # EOF: process exited

    def _close_log(self):
        if self._log is not subprocess.DEVNULL:
            self._log.close()

    def _reply(self, expect: str, timeout: float) -> dict:
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            self.abort()
            self.close()
            raise CameraError(f"Camera did not answer within {timeout:g} s") from None
        if line is None:
            raise CameraError(f"Camera process exited (code {self._proc.wait()})")
        head, _, body = line.partition(" ")
        if head == "ERROR":
            raise CameraError(body or "unknown camera error")
        try:
            if head != expect:
                raise ValueError
            return json.loads(body)
        except ValueError:  # protocol out of step: later replies could pair with the wrong command
            self.close()
            raise CameraError(f"Unexpected camera reply: {line!r}") from None

    def _command(self, line: str, timeout: float) -> dict:
        with self._lock:
            if self._proc.poll() is not None:
                raise CameraError("Camera process is not running")
            try:
                with self._write_lock:
                    self._proc.stdin.write(line + "\n")
                    self._proc.stdin.flush()
            except OSError as exc:
                raise CameraError(f"Camera pipe closed: {exc}") from exc
            return self._reply("OK", timeout)

    def configure(self, exposure_us: int, gain: int, offset: int, binning: int = 1,
                  roi: tuple[int, int, int, int] = (0, 0, 0, 0)) -> dict:
        """Apply settings; returns what the camera actually applied (RAW16 always)."""
        x, y, w, h = roi
        self.settings = None  # CONFIG may apply partly before failing: no frames until it succeeds
        self.settings = self._command(
            f"CONFIG {int(exposure_us)} {int(gain)} {int(offset)} {int(binning)} {x} {y} {w} {h}",
            COMMAND_TIMEOUT_S)
        return self.settings

    def set_cooler(self, on: bool, target_c: int) -> dict:
        """Set the TEC (ASI_COOLER_ON, ASI_TARGET_TEMP); returns the read-back temperature and controls.
        They are merged into `settings`, so frames recorded afterwards carry the cooler state."""
        reply = self._command(f"COOLER {int(bool(on))} {int(target_c)}", COMMAND_TIMEOUT_S)
        if self.settings is not None:
            self.settings = {**self.settings, **reply}
        return reply

    def set_scene(self, wavelength_nm: float, dark: bool, white: bool = False):
        if not self.simulated:
            raise CameraError("SCENE is only available in simulation")
        self._command(f"SCENE {wavelength_nm} {int(dark)} {int(white)}", COMMAND_TIMEOUT_S)

    def expose(self, path: Path) -> dict:
        """Take one exposure and write it to `path` (.npy, uint16). Returns frame metadata."""
        if self.settings is None:
            raise CameraError("Camera not configured")
        if path.exists():
            raise FileExistsError(f"Raw frame already exists: {path}")
        if "\n" in str(path) or "\r" in str(path):
            raise CameraError("Invalid frame path")
        timeout = self.settings["exposure_us"] / 1e6 + READOUT_MARGIN_S
        result = self._command(f"EXPOSE {path}", timeout)
        return {**result, "settings": dict(self.settings)}

    def abort(self):
        """Stop a running exposure and end the process; open a new client for the next scan."""
        if self._proc.poll() is None:
            try:
                self._proc.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                return
            # Bound cancellation even when an SDK call cannot return to its polling loop.
            if self._abort_timer is None:
                def kill_if_stuck():
                    if self._proc.poll() is None:
                        try:
                            self._proc.kill()
                        except ProcessLookupError:
                            pass
                self._abort_timer = threading.Timer(3.0, kill_if_stuck)
                self._abort_timer.daemon = True
                self._abort_timer.start()

    def close(self):
        if self._proc.poll() is None:
            try:
                with self._write_lock:
                    self._proc.stdin.write("QUIT\n")
                    self._proc.stdin.flush()
            except OSError:
                pass
            try:
                self._proc.wait(5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
        if self._abort_timer is not None:
            self._abort_timer.cancel()
        for pipe in (self._proc.stdin, self._proc.stdout):
            try:
                pipe.close()
            except OSError:
                pass
        self._close_log()
