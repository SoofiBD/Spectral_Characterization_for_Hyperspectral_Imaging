"""Two-region (ROI) analysis of verified camera scans.

Boxes are (x0, y0, x1, y1) half-open pixel ranges in the stored RAW16 frame array
(frame[y0:y1, x0:x1]); after binning / sensor ROI, so they are tied to the run's frame geometry.

Repeat frames of a point (camera_frames > 1) are averaged pixel by pixel (FrameMean); a pixel counts
as saturated when it is saturated in any repeat. Uncertainty: temporal noise is not measured. The
reported standard error is the pixel-to-pixel scatter inside the region (of the mean frame) divided
by sqrt(n); it is a lower bound that ignores shot-noise correlation and calibration errors.

Raw files are only read (memory-mapped); exports go to a new directory outside every
acquisition directory and appear atomically (written to a hidden temporary directory first).
"""
from __future__ import annotations

import csv
import json
import math
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from acquisition.archive import load_raw
from acquisition.session import MANIFEST, camera_frames, file_record, load_verified, utc_now
from analysis.references import check_camera_frame, check_temperature, check_white_pair, dark_candidates, match_dark

ROI_VERSION = "1"
MIN_SNR = 3.0          # a denominator below MIN_SNR standard errors gives no ratio
GEOMETRY_KEYS = ("bin", "roi")
Box = tuple[int, int, int, int]


class FrameMean:
    """Read-only float64 mean of one point's repeat RAW16 frames; slicing reads only the sliced
    part of each (memory-mapped or archived) frame."""

    def __init__(self, frames: list):
        self.frames = frames
        self.shape, self.ndim, self.dtype = frames[0].shape, 2, np.dtype(np.float64)

    def __getitem__(self, key):
        return np.mean([np.asarray(f[key], dtype=np.float64) for f in self.frames], axis=0)

    def __array__(self, dtype=None, copy=None):
        return np.asarray(self[...], dtype=dtype)


@dataclass
class CameraRun:
    root: Path
    manifest: dict
    points: list[dict]
    problems: list[str]
    frames: list  # per point: its RAW16 frame, or a FrameMean of its repeats
    darks: list  # per point: its matching dark (shared between points), or None
    dark_sources: list  # per point: DarkCandidate.source of its dark, or None
    max_intensity: float | None
    temperature_tolerance_c: float
    has_dark: bool  # a candidate dark exists: points without a match are flagged, else raw counts
    shape: tuple[int, int] = field(init=False)

    def __post_init__(self):
        self.shape = tuple(self.frames[0].shape)

    @property
    def kind(self) -> str:
        return self.manifest.get("parameters", {}).get("kind", "sample")

    def dark_label(self, i: int) -> str:
        source = self.dark_sources[i]
        return "none" if source is None else "own" if source["kind"] == "own" else Path(source["session"]).name

    def geometry(self) -> dict:
        settings = self.manifest["camera_settings"]
        return {"shape": list(self.shape), **{k: settings.get(k) for k in GEOMETRY_KEYS}}


def load_camera_run(root: Path, temperature_tolerance_c: float = 2.0, dark_root: Path | None = None) -> CameraRun:
    """Verified camera points of a run plus, per point, the matching dark (analysis.references:
    own camera_dark, camera_dark runs next to the run, dark_root; nearest temperature wins). A point
    without a matching dark has None (flagged by analyze); a run without any candidate dark gives
    raw counts. Several repeat frames share one dark: the first frame picks it, the rest must fit it."""
    if not math.isfinite(temperature_tolerance_c) or temperature_tolerance_c < 0:
        raise ValueError("Invalid reference temperature tolerance")
    root = Path(root).resolve()
    manifest, verified, problems = load_verified(root)
    if any(p.startswith("reference camera_dark:") for p in problems):
        raise ValueError("Camera dark failed verification (missing or checksum mismatch)")
    points = [p for p in verified if "camera" in p and p.get("target_nm") is not None]
    if not points:
        raise ValueError("No verified camera frames at a scan wavelength in this run (Camera-tab recordings "
                         "and darks have none); check the manifest and recovery warnings")
    candidates = dark_candidates(root, manifest, dark_root)
    frames, darks, sources = [], [], []
    for point in points:
        label = f"frame {point['index']} ({point['target_nm']:g} nm {point['direction']})"
        repeats, recs = [], camera_frames(point["camera"])
        for cam in recs:
            frame = load_raw(root, cam["file"], lazy=True)  # memory-mapped or tile-wise from the archive
            if frame.dtype != np.uint16 or frame.ndim != 2 or (frames and frame.shape != frames[0].shape) \
                    or (repeats and frame.shape != repeats[0].shape):
                raise ValueError(f"{label}: frame must be 2D RAW16 with the run's shape")
            check_camera_frame(cam, manifest, frame.shape, temperature_tolerance_c=temperature_tolerance_c, label=label)
            repeats.append(frame)
        # a point recorded before the run's own dark cannot use it
        usable = [c for c in candidates if not (c.source["kind"] == "own" and "references" in point
                                                and "camera_dark" not in point["references"])]
        match = match_dark(recs[0], manifest, repeats[0].shape, usable, temperature_tolerance_c)
        if match is not None and any(match_dark(r, manifest, repeats[0].shape, [match], temperature_tolerance_c)
                                     is None for r in recs[1:]):
            match = None
        frames.append(repeats[0] if len(repeats) == 1 else FrameMean(repeats))
        darks.append(match.dark if match else None)
        sources.append(match.source if match else None)
    maximum = manifest.get("devices", {}).get("camera", {}).get("max_intensity")
    if maximum is not None and (not np.isfinite(maximum) or not 0 < maximum <= 65535):
        maximum = None
    return CameraRun(root, manifest, points, problems, frames, darks, sources, maximum, temperature_tolerance_c,
                     bool(candidates))


def check_boxes(boxes, shape) -> tuple[Box, Box]:
    if len(boxes) != 2:
        raise ValueError("Exactly two regions are required")
    h, w = shape
    out = []
    for box in boxes:
        x0, y0, x1, y1 = (int(v) for v in box)
        if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
            raise ValueError(f"Region {box} is outside the {w}×{h} frame or empty")
        out.append((x0, y0, x1, y1))
    return tuple(out)


def sensor_pixel(settings: dict, shape, x: int, y: int) -> tuple[int, int, int] | None:
    """Unbinned sensor origin (sx, sy) and bin size of stored-frame pixel (x, y); the pixel covers
    sensor columns sx..sx+bin-1 and rows sy..sy+bin-1. The ASI start position is in binned pixels.
    None when the recorded ROI size does not match the frame (geometry cannot be trusted)."""
    h, w = shape
    if not (0 <= x < w and 0 <= y < h):
        raise ValueError(f"Pixel ({x}, {y}) is outside the {w}×{h} frame")
    try:
        rx, ry, rw, rh = (int(v) for v in settings["roi"])
        binning = int(settings["bin"])
    except (KeyError, TypeError, ValueError):
        return None
    if (rw, rh) != (w, h) or binning < 1 or rx < 0 or ry < 0:
        return None
    return (rx + x) * binning, (ry + y) * binning, binning


def describe_pixel(settings: dict, shape, x: int, y: int) -> str:
    """'x, y' of the stored frame plus its sensor location, for pixel readouts."""
    sensor = sensor_pixel(settings, shape, x, y)
    if sensor is None:
        return f"frame ({x}, {y}), sensor position unknown (recorded ROI does not match the frame)"
    sx, sy, b = sensor
    where = f"sensor ({sx}, {sy})" if b == 1 else f"sensor x {sx}–{sx + b - 1}, y {sy}–{sy + b - 1} (bin {b})"
    return f"frame ({x}, {y}), {where}"


def region_stats(frame, dark, box: Box, max_intensity=None) -> dict:
    """Mean, pixel scatter, standard error and saturated-pixel count of frame - dark in one box."""
    x0, y0, x1, y1 = box
    raws = [np.asarray(f[y0:y1, x0:x1]) for f in getattr(frame, "frames", [frame])]
    raw = np.max(raws, axis=0)  # saturation: a pixel saturated in any repeat
    signal = np.mean(raws, axis=0, dtype=np.float64)
    if dark is not None:  # None: raw counts
        signal -= np.asarray(dark[y0:y1, x0:x1], dtype=np.float64)
    n = signal.size
    std = float(signal.std(ddof=1)) if n > 1 else float("nan")
    return {"mean": float(signal.mean()), "std": std, "sem": std / math.sqrt(n) if n > 1 else float("nan"),
            "n": n, "saturated": int(np.count_nonzero(raw >= max_intensity)) if max_intensity else None}


def _stats(run: CameraRun, i: int, box: Box) -> dict:
    """region_stats of point i with its own dark; NaN signal when the run has darks but not for this point."""
    stats = region_stats(run.frames[i], run.darks[i], box, run.max_intensity)
    if run.has_dark and run.darks[i] is None:
        stats.update(mean=float("nan"), std=float("nan"), sem=float("nan"))
    return stats


def ratio(a: float, sa: float, b: float, sb: float) -> tuple[float, float, str]:
    """a/b with first-order uncertainty; NaN (with a reason) when the denominator is not significant."""
    if not np.isfinite(b) or b <= 0:
        return float("nan"), float("nan"), "denominator<=0"
    if np.isfinite(sb) and b < MIN_SNR * sb:
        return float("nan"), float("nan"), f"denominator<{MIN_SNR:g}sigma"
    return a / b, math.hypot(sa / b, a * sb / (b * b)), ""


def _flags(*items) -> str:
    return ";".join(i for i in items if i)


def analyze(run: CameraRun, boxes, white: CameraRun | None = None) -> list[dict]:
    """One row per verified frame. With a white run, region means are also divided by the white
    run's dark-subtracted means in the same boxes (relative reflectance; same direction and nm)."""
    a_box, b_box = check_boxes(boxes, run.shape)
    lookup = {}
    if white is not None:
        check_white(run, white)
        lookup = {(p["direction"], p["target_nm"]): (p, j) for j, p in enumerate(white.points)}
    rows = []
    for i, point in enumerate(run.points):
        sa, sb = _stats(run, i, a_box), _stats(run, i, b_box)
        r, sr, why = ratio(sa["mean"], sa["sem"], sb["mean"], sb["sem"])
        row = {"index": point["index"], "direction": point["direction"], "target_nm": point["target_nm"],
               "reported_nm": point.get("reported_nm"), "temperature_c": point["camera"].get("temperature_c"),
               "a_mean": sa["mean"], "a_sem": sa["sem"], "a_std": sa["std"], "a_pixels": sa["n"],
               "a_saturated": sa["saturated"],
               "b_mean": sb["mean"], "b_sem": sb["sem"], "b_std": sb["std"], "b_pixels": sb["n"],
               "b_saturated": sb["saturated"],
               "ratio_a_b": r, "ratio_a_b_sem": sr, "dark": run.dark_label(i)}
        flags = [run.has_dark and run.darks[i] is None and "no_matching_dark", why and f"ratio:{why}",
                 "a_saturated" if sa["saturated"] else "", "b_saturated" if sb["saturated"] else "",
                 "saturation_unknown" if run.max_intensity is None else ""]
        if white is not None:
            match = lookup.get((point["direction"], point["target_nm"]))
            if match is None:
                raise ValueError(f"White reference has no {point['direction']} frame at {point['target_nm']:g} nm")
            wpoint, j = match
            check_temperature(wpoint["camera"].get("temperature_c"), point["camera"].get("temperature_c"),
                              run.temperature_tolerance_c,
                              f"{point['direction']} frame at {point['target_nm']:g} nm", "white reference")
            values = {}
            for name, box, stats in (("a", a_box, sa), ("b", b_box, sb)):
                ws = _stats(white, j, box)
                rel, srel, wwhy = ratio(stats["mean"], stats["sem"], ws["mean"], ws["sem"])
                if ws["saturated"]:
                    rel, srel, wwhy = float("nan"), float("nan"), "white saturated"
                values[name] = (rel, srel)
                row.update({f"{name}_white_mean": ws["mean"], f"{name}_white_saturated": ws["saturated"],
                            f"{name}_reflectance": rel, f"{name}_reflectance_sem": srel})
                flags.append(wwhy and f"{name}_white:{wwhy}")
            flags.append(white.darks[j] is None and "white_no_matching_dark")
            (ra, sra), (rb, srb) = values["a"], values["b"]
            wr, swr, wwhy = ratio(ra, sra, rb, srb) if np.isfinite(ra) and np.isfinite(rb) else (
                float("nan"), float("nan"), "reflectance missing")
            row.update(reflectance_ratio_a_b=wr, reflectance_ratio_a_b_sem=swr)
            flags.append(wwhy and f"reflectance_ratio:{wwhy}")
        row["flags"] = _flags(*flags)
        rows.append(row)
    return rows


def pixel_spectrum(run: CameraRun, x: int, y: int, white: CameraRun | None = None) -> list[dict]:
    """Dark-subtracted signal of one stored-frame pixel at every verified frame; with a white run,
    also signal / white signal (NaN when the white pixel is saturated or not positive). One pixel
    has no scatter estimate, so no uncertainty is given."""
    h, w = run.shape
    if not (0 <= x < w and 0 <= y < h):
        raise ValueError(f"Pixel ({x}, {y}) is outside the {w}×{h} frame")
    box = (x, y, x + 1, y + 1)
    lookup = {}
    if white is not None:
        check_white(run, white)
        lookup = {(p["direction"], p["target_nm"]): j for j, p in enumerate(white.points)}
    rows = []
    for i, point in enumerate(run.points):
        s = _stats(run, i, box)
        row = {"direction": point["direction"], "target_nm": point["target_nm"],
               "reported_nm": point.get("reported_nm"), "signal": s["mean"], "saturated": s["saturated"],
               "dark": run.dark_label(i)}
        if white is not None:
            j = lookup.get((point["direction"], point["target_nm"]))
            if j is None:
                raise ValueError(f"White reference has no {point['direction']} frame at {point['target_nm']:g} nm")
            ws = _stats(white, j, box)
            ok = not ws["saturated"] and ws["mean"] > 0
            row["reflectance"] = s["mean"] / ws["mean"] if ok else float("nan")
        rows.append(row)
    return rows


def export_pixel(run: CameraRun, x: int, y: int, path: Path, white: CameraRun | None = None) -> Path:
    """Write one pixel's spectrum (pixel_spectrum rows) as CSV to a new file outside the runs."""
    path = Path(path).resolve()
    sources = [run.root] + ([white.root] if white else [])
    sources += {Path(d["session"]) for d in run.dark_sources if d and d["kind"] == "separate run"}
    if any(p in path.parents for p in sources):
        raise ValueError("Export file must be outside acquisition directories")
    if path.exists():
        raise FileExistsError(f"{path} already exists")
    sensor = sensor_pixel(run.manifest["camera_settings"], run.shape, x, y)
    info = {"frame_x": x, "frame_y": y, "sensor_x": sensor[0] if sensor else None,
            "sensor_y": sensor[1] if sensor else None, "bin": sensor[2] if sensor else None,
            "session": run.root.name}
    rows = [{**r, **info} for r in pixel_spectrum(run, x, y, white)]
    tmp = path.with_name(f".{path.name}.partial")
    _csv(tmp, rows)
    os.replace(tmp, path)
    return path


def forward_backward(rows: list[dict], key: str = "ratio_a_b") -> list[dict]:
    """Backward − forward at every wavelength measured in both directions (matched by set nm)."""
    by = {(r["direction"], r["target_nm"]): r for r in rows}
    out = []
    for nm in sorted({r["target_nm"] for r in rows}):
        f, b = by.get(("forward", nm)), by.get(("backward", nm))
        if f is None or b is None:
            continue
        item = {"target_nm": nm}
        for name in ("a_mean", "b_mean", key):
            fv, bv = f[name], b[name]
            item[f"{name}_forward"], item[f"{name}_backward"] = fv, bv
            item[f"{name}_diff"] = bv - fv
            item[f"{name}_rel_diff"] = (bv - fv) / fv if fv else float("nan")
        sem = math.hypot(f[f"{key}_sem"], b[f"{key}_sem"])
        item[f"{key}_z"] = item[f"{key}_diff"] / sem if sem > 0 else float("nan")
        out.append(item)
    return out


def summary(rows: list[dict], pairs: list[dict], key: str = "ratio_a_b") -> dict:
    def worst(values):
        values = [abs(v) for v in values if v is not None and np.isfinite(v)]
        return max(values) if values else None
    return {"points": len(rows),
            "points_with_flags": sum(bool(r["flags"]) for r in rows),
            "saturated_points": sum(bool(r["a_saturated"] or r["b_saturated"]) for r in rows),
            "invalid_ratio_points": sum(not np.isfinite(r[key]) for r in rows),
            "forward_backward_pairs": len(pairs),
            "max_abs_rel_diff_a": worst(p["a_mean_rel_diff"] for p in pairs),
            "max_abs_rel_diff_b": worst(p["b_mean_rel_diff"] for p in pairs),
            "max_abs_ratio_z": worst(p[f"{key}_z"] for p in pairs)}


def check_white(run: CameraRun, white: CameraRun):
    """White rules of analysis.references (as the ENVI export) plus darks and frame shape."""
    if white.root == run.root:
        raise ValueError("The white reference must be a different run")
    if not run.has_dark or not white.has_dark:
        raise ValueError("White correction needs a camera dark for both the sample and the white run")
    check_white_pair(run.manifest, white.manifest, white.problems)
    if white.shape != run.shape:
        raise ValueError("White reference frame shape does not match the sample")

def roi_preset(run: CameraRun, boxes) -> dict:
    return {"roi_version": ROI_VERSION, "boxes": [list(b) for b in check_boxes(boxes, run.shape)],
            "geometry": run.geometry(), "source_session": str(run.root)}


def load_preset(path: Path, run: CameraRun) -> tuple[Box, Box]:
    """Boxes from a preset (or an exported roi.json); refuses a different frame geometry."""
    data = json.loads(Path(path).read_text())
    data = data.get("preset", data)
    if "boxes" not in data or "geometry" not in data:
        raise ValueError("Not an ROI preset")
    if data["geometry"] != run.geometry():
        raise ValueError(f"ROI preset geometry {data['geometry']} does not match this run {run.geometry()}")
    return check_boxes(data["boxes"], run.shape)


def save_preset(path: Path, run: CameraRun, boxes) -> Path:
    path = Path(path)
    if run.root in path.resolve().parents:
        raise ValueError("Presets cannot be written into an acquisition directory")
    path.write_text(json.dumps(roi_preset(run, boxes), indent=2))
    return path

def _csv(path: Path, rows: list[dict]):
    if not rows:
        path.write_text("")
        return
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def export(run: CameraRun, boxes, out_dir: Path, white: CameraRun | None = None, extra=None) -> Path:
    """Write roi_signals.csv, roi_forward_backward.csv and roi.json to a new directory.
    extra(tmp_dir) may add files (plots) before the directory appears."""
    out_dir = Path(out_dir).resolve()
    sources = [run.root] + ([white.root] if white else [])
    if any(out_dir == p or p in out_dir.parents for p in sources):
        raise ValueError("Export directory must be outside acquisition directories")
    if out_dir.exists():
        raise FileExistsError(f"{out_dir} already exists")
    rows = analyze(run, boxes, white)
    key = "reflectance_ratio_a_b" if white else "ratio_a_b"
    pairs = forward_backward(rows, key)
    tmp = out_dir.parent / f".{out_dir.name}.partial"
    tmp.mkdir(parents=True)
    try:
        _csv(tmp / "roi_signals.csv", rows)
        _csv(tmp / "roi_forward_backward.csv", pairs)
        info = {
            "roi_version": ROI_VERSION, "created_utc": utc_now(),
            "units": ("dark-subtracted stored RAW16 counts per pixel; *_reflectance = sample/white "
                      "(both dark-subtracted, same boxes)") if white else
                     ("dark-subtracted" if run.has_dark else "raw (no dark subtracted)")
                     + " stored RAW16 counts per pixel; no white correction",
            "box_convention": "frame[y0:y1, x0:x1] of the stored frame array (after binning/sensor ROI)",
            "uncertainty": ("*_sem = pixel scatter / sqrt(n) within the region of one (mean) frame; ratio errors by "
                            f"first-order propagation; ratio is NaN when the denominator < {MIN_SNR:g} sem"),
            "forward_backward": f"backward - forward of {key} at equal set wavelength; z = diff / combined sem",
            "preset": roi_preset(run, boxes),
            "summary": summary(rows, pairs, key),
            "sample": _provenance(run),
            "white": _provenance(white) if white else None,
            "temperature_tolerance_c": run.temperature_tolerance_c,
        }
        (tmp / "roi.json").write_text(json.dumps(info, indent=2, allow_nan=False))
        if extra is not None:
            extra(tmp)
        os.rename(tmp, out_dir)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)  # extra() may have left subdirectories
        raise
    return out_dir


def _provenance(run: CameraRun) -> dict:
    m = run.manifest
    return {"session": str(run.root), "manifest": file_record(run.root, MANIFEST), "status": m["status"],
            "kind": run.kind, "sample": m.get("sample", ""), "note": m.get("note", ""),
            "camera": m["devices"].get("camera"), "camera_settings": m["camera_settings"],
            "dark_sources": run.dark_sources, "max_intensity": run.max_intensity,
            "frames": [{"index": p["index"], "direction": p["direction"], "target_nm": p["target_nm"],
                        "file": p["camera"]["file"], "sha256": p["camera"]["sha256"],
                        "repeats": [{"file": r["file"], "sha256": r["sha256"]} for r in camera_frames(p["camera"])]}
                       for p in run.points],
            "excluded_problems": run.problems}

def list_runs(data_dir: Path) -> list[dict]:
    """Summarize runs from their manifests without loading or hashing raw files."""
    out = []
    data_dir = Path(data_dir)
    if not data_dir.is_dir():
        return out
    for path in sorted(data_dir.iterdir(), reverse=True):
        manifest_path = path / MANIFEST
        if not path.is_dir() or path.name.startswith(".") or not manifest_path.is_file():
            continue
        try:
            m = json.loads(manifest_path.read_text())
            points = m.get("points", [])
            camera = [p for p in points if "camera" in p]
            nms = [p["target_nm"] for p in points if p.get("target_nm") is not None]  # Camera-tab frames: none
            out.append({"path": path, "name": path.name, "created_utc": m.get("created_utc"),
                        "status": m.get("status"), "kind": m.get("parameters", {}).get("kind", "sample"),
                        "channels": m.get("channels", []), "points": len(points), "camera_points": len(camera),
                        "range_nm": (min(nms), max(nms)) if nms else None,
                        "directions": sorted({p["direction"] for p in points}),
                        "camera_dark": "camera_dark" in m.get("references", {}),
                        "sample": m.get("sample", ""), "error": None})
        except (OSError, ValueError, KeyError, TypeError) as exc:
            out.append({"path": path, "name": path.name, "status": "unreadable", "error": str(exc),
                        "kind": None, "channels": [], "points": 0, "camera_points": 0, "range_nm": None,
                        "directions": [], "camera_dark": False, "created_utc": None, "sample": ""})
    return out
