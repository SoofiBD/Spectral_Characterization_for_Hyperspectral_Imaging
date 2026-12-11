"""Camera live-preview thread and the scan handover of its asi_camd client.

One ASICameraClient (one asi_camd process) is the only owner of the camera: the live preview uses it,
and a scan borrows it only after the preview thread has finished its last exposure.
"""

from __future__ import annotations

import threading
from pathlib import Path

import numpy as np
from PySide6.QtCore import QThread, Signal

from acquisition.camera_measurement import record_camera_frame
from devices.asi_camera import ASICameraClient, CameraError


def frame_stats(frame: np.ndarray, maximum: int) -> dict:
    """Display statistics of one RAW16 frame (computed in the live thread, off the GUI thread)."""
    step = max(1, int(np.sqrt(frame.size / 250_000)))
    lo, hi = np.percentile(frame[::step, ::step], (0.5, 99.5))
    return dict(saturated=int(np.count_nonzero(frame >= maximum)), zeros=int(np.count_nonzero(frame == 0)),
                min=int(frame.min()), max=int(frame.max()), mean=float(frame.mean()),
                levels=(float(lo), float(hi) if hi > lo else float(lo) + 1))


class CameraLiveThread(QThread):
    """Preview loop: EXPOSE into the temp folder -> load -> delete. Only the newest frame is kept
    (the GUI pulls it on a timer), so neither memory nor disk use can grow while previewing."""

    error = Signal(str)
    applied = Signal(dict)
    saved = Signal(str)
    save_failed = Signal(str)

    def __init__(self, client, preview_dir: Path, settings: tuple, parent=None):
        super().__init__(parent)
        self.client, self.preview_dir = client, preview_dir
        self._running = True
        self._lock = threading.Lock()
        self._latest = None  # (frame, meta, stats)
        self._settings = settings  # applied before the first preview frame
        self._cooler: tuple[bool, int] | None = None
        self._save_root: tuple[Path, str] | None = None  # (folder, frame kind)
        self.frames = 0

    def stop(self):
        self._running = False

    def request_settings(self, settings: tuple):
        with self._lock:
            self._settings = settings

    def request_cooler(self, on: bool, target_c: int):
        with self._lock:
            self._cooler = (on, target_c)

    def request_save(self, root: Path, kind: str = "camera_frame"):
        with self._lock:
            self._save_root = (root, kind)

    def take_latest(self):
        with self._lock:
            frame, self._latest = self._latest, None
        return frame

    def run(self):
        maximum = self.client.info.get("max_intensity", 65535)
        while self._running:
            with self._lock:
                settings, self._settings = self._settings, None
                cooler, self._cooler = self._cooler, None
                save, self._save_root = self._save_root, None
            try:
                if settings is not None:
                    self.applied.emit(self.client.configure(*settings))
                if cooler is not None:
                    self.client.set_cooler(*cooler)
                    self.applied.emit(self.client.settings)  # configured before the first frame
                if save is not None:
                    try:
                        session = record_camera_frame(self.client, *save)
                    except CameraError:
                        raise
                    except Exception as exc:  # e.g. disk full: preview continues, nothing is overwritten
                        self.save_failed.emit(str(exc))
                        continue
                    meta = session.manifest["points"][0]["camera"]
                    frame = np.load(session.root / meta["file"], allow_pickle=False)
                    self.saved.emit(str(session.root))
                else:
                    # The disk round trip stays (asi_camd is a separate process); a RAM-disk temp folder
                    # (TMPDIR on tmpfs) makes it nearly free.
                    path = self.preview_dir / f"preview_{self.frames:06d}.npy"
                    try:
                        meta = self.client.expose(path)
                        frame = np.load(path, allow_pickle=False)
                    finally:
                        path.unlink(missing_ok=True)
                        Path(str(path) + ".tmp").unlink(missing_ok=True)
                    if frame.dtype != np.dtype("uint16") or frame.ndim != 2:
                        raise CameraError("Camera returned an invalid RAW16 frame")
                stats = frame_stats(frame, maximum)
            except Exception as exc:
                if self._running:  # an abort requested by stop/close is not an error
                    self.error.emit(str(exc))
                return
            self.frames += 1
            with self._lock:
                self._latest = (frame, meta, stats)


class CameraHandover:
    """Lend the camera client to a scan after the preview thread has stopped."""

    def __init__(self, threads: list[QThread], client):
        self.threads, self.client = threads, client

    def acquire(self, aborted) -> ASICameraClient | None:
        for thread in self.threads:
            while not thread.wait(100):
                if aborted():
                    return None
        return self.client if self.client is not None and self.client.is_running else None
