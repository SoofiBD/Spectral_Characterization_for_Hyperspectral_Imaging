"""Dark and white reference rules shared by the ENVI, ROI and spectrometer white exports.

A dark is applied only when its settings, shape and exposure match the frames; a white reference
must be a complete, verified white-reference run from the same device (and, for the camera, with the
same settings). Raw files are only read.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from acquisition.archive import load_raw
from acquisition.session import MANIFEST, camera_frames, file_record, load_verified

SETTING_KEYS = ("exposure_us", "gain", "offset", "bin", "roi", "format")
IDENTITY_KEYS = {"camera": ("serial", "model", "simulated"), "spectrometer": ("info", "simulated")}


def settings_key(value: dict) -> dict:
    """The camera settings that must match between frames, darks and white references."""
    return {key: value[key] for key in SETTING_KEYS}


class TemperatureMismatch(ValueError):
    """A reference (dark or white) was recorded at another sensor temperature than the frame."""


def check_temperature(a, b, tolerance, label: str = "Camera frame", reference: str = "reference"):
    """Refuse a reference whose recorded temperature differs from the frame's (unknown: accepted)."""
    if a is not None and b is not None:
        if not np.isfinite(a) or not np.isfinite(b) or abs(a - b) > tolerance:
            raise TemperatureMismatch(f"{label}: {reference} temperature {a:g} °C does not match frame {b:g} °C "
                             f"(tolerance ±{tolerance:g} °C); retake the {reference} at the scan temperature "
                             "or raise the temperature tolerance")


def check_dark(label: str, exposure, dark_exposure, shape, dark_shape):
    """A dark only applies to frames of its exposure (integration time) and shape."""
    if exposure != dark_exposure:
        raise ValueError(f"{label}: exposure does not match the dark")
    if tuple(shape) != tuple(dark_shape):
        raise ValueError(f"{label}: shape does not match the dark")


def check_camera_frame(rec: dict, manifest: dict, shape, dark=None, dark_ref=None,
                       temperature_tolerance_c: float = 2.0, label: str = "Camera frame"):
    """One recorded camera frame against the session settings and, if given, the dark."""
    session = manifest["camera_settings"]
    if settings_key(rec.get("settings", session)) != settings_key(session):
        raise ValueError(f"{label}: settings do not match the session")
    if rec["exposure_us"] != session["exposure_us"]:
        raise ValueError(f"{label}: exposure does not match the session")
    if dark is not None:
        check_dark(label, rec["exposure_us"], dark_ref["exposure_us"], shape, dark.shape)
        check_temperature(dark_ref.get("temperature_c"), rec.get("temperature_c"), temperature_tolerance_c,
                          label, "dark")


def check_white_pair(sample: dict, white: dict, white_problems, device: str = "camera"):
    """Sample and white manifests: complete verified white run, same device, same camera settings."""
    if white_problems or white["status"] != "complete" or white.get("parameters", {}).get("kind") != "white":
        raise ValueError("White reference must be a complete, verified white-reference run")
    for key in IDENTITY_KEYS[device]:
        if white["devices"][device].get(key) != sample["devices"][device].get(key):
            raise ValueError(f"White reference {device} identity does not match the sample")
    if device == "camera" and settings_key(white["camera_settings"]) != settings_key(sample["camera_settings"]):
        raise ValueError("White reference camera settings do not match the sample")


def mean_dark(root: Path, ref: dict) -> np.ndarray:
    """A camera dark reference as one array: its single RAW16 frame, or the float64 mean of its
    repeat frames (all 2D uint16 of one shape and one exposure)."""
    recs = camera_frames(ref)
    if any(r["exposure_us"] != ref["exposure_us"] for r in recs):
        raise ValueError("Camera dark frames differ in exposure")
    total = None
    for rec in recs:  # running sum: one frame in memory at a time
        frame = load_raw(root, rec["file"])
        if frame.dtype != np.uint16 or frame.ndim != 2 or (total is not None and frame.shape != total.shape):
            raise ValueError("Camera dark must be 2D RAW16 uint16 frames of one shape")
        if len(recs) == 1:
            return frame
        if total is None:
            total = frame.astype(np.float64)
        else:
            total += frame
    return total / len(recs)


def _separate_dark_ref(dark_root: Path, manifest: dict) -> tuple[dict, dict]:
    """(record, source) of a separately recorded camera dark, without reading its array."""
    dark_root = Path(dark_root).resolve()
    dm, dp, problems = load_verified(dark_root)
    if problems or dm["status"] != "complete" or dm.get("parameters", {}).get("kind") != "camera_dark" or len(dp) != 1:
        raise ValueError("Dark run must be one complete, verified camera dark (Camera tab → Take Dark)")
    for key in IDENTITY_KEYS["camera"]:
        if dm["devices"]["camera"].get(key) != manifest["devices"]["camera"].get(key):
            raise ValueError("Dark run was recorded with a different camera")
    record = dp[0]["camera"]
    if settings_key(record.get("settings", dm["camera_settings"])) != settings_key(manifest["camera_settings"]):
        raise ValueError("Dark run settings (exposure, gain, offset, bin, ROI) do not match this run")
    source = {"kind": "separate run", "session": str(dark_root), "manifest": file_record(dark_root, MANIFEST),
              "reference": record}
    return record, source


@dataclass
class DarkCandidate:
    """A dark that fits the run's camera and settings; `dark` is read on the first match."""
    dark: np.ndarray | None
    ref: dict
    source: dict
    root: Path
    auto: bool = False  # found in the run's folder (not chosen by the operator): needs known temperatures

    def load(self) -> np.ndarray:
        if self.dark is None:
            self.dark = mean_dark(self.root, self.ref)
        return self.dark


def _may_be_dark(folder: Path, manifest: dict) -> bool:
    """Cheap pre-filter on the plain manifest (no hashing): a camera_dark of this camera and settings."""
    try:
        dm = json.loads((folder / MANIFEST).read_text())
        return (dm["parameters"]["kind"] == "camera_dark"
                and all(dm["devices"]["camera"].get(k) == manifest["devices"]["camera"].get(k)
                        for k in IDENTITY_KEYS["camera"])
                and settings_key(dm["camera_settings"]) == settings_key(manifest["camera_settings"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def dark_candidates(root: Path, manifest: dict, dark_root: Path | None = None) -> list[DarkCandidate]:
    """The run's own camera_dark, then every usable camera_dark run next to the run, then `dark_root`.
    A bad own or explicit `dark_root` raises; unusable folder darks are skipped."""
    root = Path(root).resolve()
    found: list[DarkCandidate] = []
    own = manifest.get("references", {}).get("camera_dark")
    if own:
        if settings_key(own.get("settings", manifest["camera_settings"])) != settings_key(manifest["camera_settings"]):
            raise ValueError("Camera dark settings do not match the session")
        found.append(DarkCandidate(None, own, {"kind": "own", "reference": own,
                                               "temperature_c": own.get("temperature_c")}, root))
    folders = [p for p in sorted(root.parent.iterdir()) if p.is_dir() and p.resolve() != root]
    explicit = None
    if dark_root is not None:  # the caller chose it: an unusable one is an error, not a silent skip
        dark_root = Path(dark_root).resolve()
        ref, source = _separate_dark_ref(dark_root, manifest)
        explicit = DarkCandidate(None, ref, {**source, "temperature_c": ref.get("temperature_c")}, dark_root)
        folders = [p for p in folders if p.resolve() != dark_root]
    seen: set[Path] = set()
    for folder in folders:
        folder = folder.resolve()
        if folder in seen or folder == root:
            continue
        seen.add(folder)
        if not _may_be_dark(folder, manifest):
            continue
        try:
            ref, source = _separate_dark_ref(folder, manifest)
        except Exception:  # any unreadable or foreign run is simply not a candidate
            continue
        found.append(DarkCandidate(None, ref, {**source, "temperature_c": ref.get("temperature_c")}, folder, auto=True))
    return found + [explicit] if explicit else found


def match_dark(rec: dict, manifest: dict, shape, candidates: list[DarkCandidate],
               tolerance: float) -> DarkCandidate | None:
    """The candidate with the nearest temperature among those whose settings, exposure, shape and
    temperature (± tolerance) fit this frame (a folder dark also needs both temperatures known); the earlier candidate wins a tie. None if none fits."""
    frame_settings = settings_key(rec.get("settings", manifest["camera_settings"]))
    best, best_gap = None, None
    for cand in candidates:
        ref = cand.ref
        if cand.auto and (ref.get("temperature_c") is None or rec.get("temperature_c") is None):
            continue  # an unattended folder dark is applied only when both temperatures are known
        if settings_key(ref.get("settings", manifest["camera_settings"])) != frame_settings:
            continue
        try:
            if ref.get("shape") is None:
                cand.load()
            check_dark("frame", rec["exposure_us"], ref["exposure_us"], shape,
                       ref["shape"] if ref.get("shape") is not None else cand.dark.shape)
            check_temperature(ref.get("temperature_c"), rec.get("temperature_c"), tolerance)
        except ValueError:  # includes TemperatureMismatch
            continue
        a, b = ref.get("temperature_c"), rec.get("temperature_c")
        gap = abs(a - b) if a is not None and b is not None else float("inf")  # unknown ranks last
        if best is None or gap < best_gap:
            best, best_gap = cand, gap
    if best is not None:
        best.load()
    return best


def point_dark(point: dict, recs: list[dict], manifest: dict, shape, candidates: list[DarkCandidate],
               tolerance: float) -> DarkCandidate | None:
    """The dark for one point: the first frame picks it, every repeat must fit it too (else None).
    A point recorded before the run's own dark cannot use that dark."""
    usable = [c for c in candidates if not (c.source["kind"] == "own" and "references" in point
                                            and "camera_dark" not in point["references"])]
    match = match_dark(recs[0], manifest, shape, usable, tolerance)
    if match is not None and any(match_dark(r, manifest, shape, [match], tolerance) is None for r in recs[1:]):
        return None
    return match
