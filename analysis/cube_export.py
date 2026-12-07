"""Verified RAW16 export; calibration never modifies acquisition files."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import numpy as np
from acquisition.archive import load_raw
from acquisition.session import MANIFEST, camera_frames, file_record, load_verified, utc_now

CUBE_VERSION = "5"  # 3: band names, camera identity/settings; 4: dark source; 5: camera frames per point (mean)
SETTING_KEYS = ("exposure_us", "gain", "offset", "bin", "roi", "format")


def _text(value) -> str:
    """ENVI header value: no braces or line breaks (they delimit header fields)."""
    return " ".join(str(value).replace("{", "(").replace("}", ")").split())


def read_envi_header(path: Path) -> dict:
    """Parse an ENVI header into {key: str | list[str]}; brace values may span lines."""
    lines = Path(path).read_text().splitlines()
    if not lines or lines[0].strip() != "ENVI":
        raise ValueError(f"{path} is not an ENVI header")
    out, pending = {}, None
    for line in lines[1:]:
        if pending is not None:
            key, text = pending
            text += " " + line
        elif "=" in line:
            key, _, text = line.partition("=")
            key, text = key.strip(), text.strip()
        else:
            continue
        if text.startswith("{") and "}" not in text:
            pending = (key, text)
            continue
        pending = None
        if text.startswith("{"):
            inner = text[1:text.rindex("}")]
            out[key] = inner.strip() if key == "description" else [v.strip() for v in inner.split(",")]
        else:
            out[key] = text
    return out


def _settings(value):
    return {key: value[key] for key in SETTING_KEYS}


def _temperature(a, b, tolerance):
    if a is not None and b is not None:
        if not np.isfinite(a) or not np.isfinite(b) or abs(a - b) > tolerance:
            raise ValueError("Reference temperature does not match frame; retake reference")


def mean_dark(root: Path, ref: dict) -> np.ndarray:
    """A camera dark reference as one array: its single RAW16 frame, or the float64 mean of its
    repeat frames (all 2D uint16 of one shape and one exposure)."""
    recs = camera_frames(ref)
    frames = [load_raw(root, r["file"]) for r in recs]
    if any(f.dtype != np.uint16 or f.ndim != 2 or f.shape != frames[0].shape for f in frames):
        raise ValueError("Camera dark must be 2D RAW16 uint16 frames of one shape")
    if any(r["exposure_us"] != ref["exposure_us"] for r in recs):
        raise ValueError("Camera dark frames differ in exposure")
    return frames[0] if len(frames) == 1 else np.mean(frames, axis=0, dtype=np.float64)


def separate_dark(dark_root: Path, manifest: dict) -> tuple[np.ndarray, dict, dict]:
    """(dark array, record, source) from a separately recorded camera dark (Camera tab, Take Dark).
    It must come from the same camera with the same settings; exposure, shape and temperature are
    checked against every frame by the caller."""
    dark_root = Path(dark_root).resolve()
    dm, dp, problems = load_verified(dark_root)
    if problems or dm["status"] != "complete" or dm.get("parameters", {}).get("kind") != "camera_dark" or len(dp) != 1:
        raise ValueError("Dark run must be one complete, verified camera dark (Camera tab → Take Dark)")
    for key in ("serial", "model", "simulated"):
        if dm["devices"]["camera"].get(key) != manifest["devices"]["camera"].get(key):
            raise ValueError("Dark run was recorded with a different camera")
    record = dp[0]["camera"]
    if _settings(record.get("settings", dm["camera_settings"])) != _settings(manifest["camera_settings"]):
        raise ValueError("Dark run settings (exposure, gain, offset, bin, ROI) do not match this run")
    source = {"kind": "separate run", "session": str(dark_root), "manifest": file_record(dark_root, MANIFEST),
              "reference": record}
    return mean_dark(dark_root, record), record, source


def session_dark(root: Path, manifest: dict, dark_root: Path | None = None):
    """(dark array or None, its record or None, source) for a run: its own camera_dark, else a
    separately recorded dark run, else none. A run with its own dark never uses another one."""
    ref = manifest.get("references", {}).get("camera_dark")
    if ref and dark_root is not None:
        raise ValueError("This run has its own camera dark; a separate dark run is not used")
    if ref:
        if _settings(ref.get("settings", manifest["camera_settings"])) != _settings(manifest["camera_settings"]):
            raise ValueError("Camera dark settings do not match the session")
        dark, source = mean_dark(root, ref), {"kind": "own", "reference": ref}
    elif dark_root is not None:
        dark, ref, source = separate_dark(dark_root, manifest)
    else:
        return None, None, {"kind": "none"}
    return dark, ref, source


def _band(root, manifest, point, temperature_tolerance_c, dark, ref):
    """Mean of the point's verified repeat frames (one frame in older runs), minus the dark."""
    settings = _settings(manifest["camera_settings"])
    raws = []
    for rec in camera_frames(point["camera"]):
        if _settings(rec.get("settings", manifest["camera_settings"])) != settings:
            raise ValueError("Frame settings do not match session")
        raw = load_raw(root, rec["file"])
        if raw.dtype != np.dtype("uint16") or raw.ndim != 2 or (raws and raw.shape != raws[0].shape):
            raise ValueError("Camera frame must be a 2D RAW16 uint16 array")
        if rec["exposure_us"] != settings["exposure_us"]:
            raise ValueError("Frame exposure does not match session")
        if dark is not None:
            if dark.shape != raw.shape or ref["exposure_us"] != rec["exposure_us"]:
                raise ValueError("Camera dark shape/exposure does not match frames")
            _temperature(ref.get("temperature_c"), rec.get("temperature_c"), temperature_tolerance_c)
        raws.append(raw)
    band = np.mean(raws, axis=0, dtype=np.float64).astype(np.float32)  # one frame: exactly raw as float32
    if dark is not None:
        band -= dark.astype(np.float32)
    return band


def export_envi(session_dir: Path, out_dir: Path, direction: str = "forward",
                white_session: Path | None = None, temperature_tolerance_c: float = 2.0,
                dark_session: Path | None = None) -> Path:
    """dark_session: a separately recorded camera dark for a run without its own (see session_dark)."""
    if not np.isfinite(temperature_tolerance_c) or temperature_tolerance_c < 0:
        raise ValueError("Invalid reference temperature tolerance")
    session_dir, out_dir = Path(session_dir).resolve(), Path(out_dir).resolve()
    sources = [session_dir] + [Path(p).resolve() for p in (white_session, dark_session) if p]
    if any(out_dir == p or p in out_dir.parents for p in sources):
        raise ValueError("Export directory must be outside acquisition directories")
    manifest, points, problems = load_verified(session_dir)
    if any(p.startswith("reference camera_dark:") for p in problems):
        raise ValueError("Camera dark failed verification")
    points = sorted((p for p in points if p["direction"] == direction and "camera" in p),
                    key=lambda p: p["target_nm"])
    if not points:
        raise ValueError(f"No verified camera frames for direction '{direction}'")
    dark, dark_ref, dark_source = session_dark(session_dir, manifest, dark_session)
    white = {}
    wm = wdark = wref = None
    if white_session:
        white_session = Path(white_session).resolve()
        wm, wp, issues = load_verified(white_session)
        if issues or wm["status"] != "complete" or wm["parameters"].get("kind") != "white":
            raise ValueError("White reference must be a complete, verified white-reference run")
        if _settings(wm["camera_settings"]) != _settings(manifest["camera_settings"]):
            raise ValueError("White reference settings do not match sample")
        for key in ("serial", "model", "simulated"):
            if wm["devices"]["camera"].get(key) != manifest["devices"]["camera"].get(key):
                raise ValueError("White reference camera identity does not match sample")
        wdark, wref, _ = session_dark(white_session, wm)
        if dark is None or wdark is None:
            raise ValueError("White correction requires dark references for both runs")
        white = {p["target_nm"]: p for p in wp if p["direction"] == direction and "camera" in p}
        if any(p["target_nm"] not in white for p in points):
            raise ValueError("White reference is missing a sample wavelength")
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in ("cube.hdr", "cube.json"):
        (out_dir / name).unlink(missing_ok=True)
    shape = None
    invalid = 0
    temporary = out_dir / "cube.raw.tmp"
    try:
        with temporary.open("wb") as f:
            for pt in points:
                band = _band(session_dir, manifest, pt, temperature_tolerance_c, dark, dark_ref)
                shape = shape or band.shape
                if band.shape != shape:
                    raise ValueError("Frame shape changed")
                if wm is not None:
                    ref = white[pt["target_nm"]]
                    flat = _band(white_session, wm, ref, temperature_tolerance_c, wdark, wref)
                    if flat.shape != band.shape:
                        raise ValueError("White reference shape does not match sample")
                    _temperature(ref["camera"].get("temperature_c"), pt["camera"].get("temperature_c"),
                                 temperature_tolerance_c)
                    maximum = wm["devices"]["camera"].get("max_intensity")
                    if maximum is None or not np.isfinite(maximum) or not 0 < maximum <= 65535:
                        raise ValueError("White reference driver must report its RAW16 saturation level")
                    if any(np.any(load_raw(white_session, r["file"]) >= maximum) for r in camera_frames(ref["camera"])):
                        raise ValueError("White reference is saturated")
                    valid = np.isfinite(flat) & (flat > 0)
                    invalid += int(np.count_nonzero(~valid))
                    band = np.divide(band, flat, out=np.full_like(band, np.nan), where=valid)
                f.write(band.astype("<f4").tobytes())
        temporary.replace(out_dir / "cube.raw")
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    h, w = shape
    camera = manifest["devices"].get("camera", {})
    settings = manifest["camera_settings"]
    units = "relative reflectance" if wm else "counts"

    def nm(value):
        return "nan" if value is None else f"{value:g}"
    fields = {  # header metadata is copied from the verified manifest (see cube.json for full records)
        "wavelength": "{" + ", ".join(nm(p["target_nm"]) for p in points) + "}",
        "band names": "{" + ", ".join(f"{direction} {nm(p['target_nm'])} nm" for p in points) + "}",
        "sensor type": _text(camera.get("model", "unknown")),
        "cube version": CUBE_VERSION,
        "units": units,
        "direction": direction,
        "dark subtracted": str(dark is not None).lower(),
        "dark source": dark_source["kind"] + (f" {_text(Path(dark_source['session']).name)}"
                                              if dark_source["kind"] == "separate run" else ""),
        "white session": _text(white_session.name) if wm else "none",
        "camera serial": _text(camera.get("serial") or "unknown"),
        "camera sdk": _text(camera.get("sdk", "unknown")),
        "camera simulated": str(bool(camera.get("simulated"))).lower(),
        "camera frames per point": manifest.get("parameters", {}).get("camera_frames", 1),
        "exposure us": settings["exposure_us"],
        "gain": settings["gain"],
        "offset": settings["offset"],
        "binning": settings["bin"],
        "camera roi": "{" + ", ".join(str(v) for v in settings["roi"]) + "}",
        "camera format": _text(settings["format"]),
        "adc bit depth": camera.get("bit_depth", "unknown"),
        "raw16 saturation": camera.get("max_intensity", "unknown"),
        "reported wavelength": "{" + ", ".join(nm(p.get("reported_nm")) for p in points) + "}",
        "manifest sha256": hashlib.sha256((session_dir / "manifest.json").read_bytes()).hexdigest(),
    }
    (out_dir / "cube.hdr").write_text(
        "ENVI\n" + f"description = {{spectral cube v{CUBE_VERSION} from {_text(session_dir.name)}}}\n"
        f"samples = {w}\nlines = {h}\nbands = {len(points)}\nheader offset = 0\n"
        "file type = ENVI Standard\ndata type = 4\ninterleave = bsq\nbyte order = 0\n"
        "wavelength units = Nanometers\n" + "".join(f"{k} = {v}\n" for k, v in fields.items()))
    (out_dir / "cube.json").write_text(json.dumps({
        "cube_version": CUBE_VERSION, "created_utc": utc_now(), "session": str(session_dir),
        "manifest_sha256": hashlib.sha256((session_dir / "manifest.json").read_bytes()).hexdigest(),
        "direction": direction, "dark_subtracted": dark is not None, "camera": camera,
        "dark_reference": dark_ref, "dark_source": dark_source,
        "white_session": str(white_session) if white_session else None,
        "white_manifest_sha256": hashlib.sha256((white_session / "manifest.json").read_bytes()).hexdigest() if wm else None,
        "units": units, "invalid_white_pixels": invalid,
        "camera_frames_per_point": manifest.get("parameters", {}).get("camera_frames", 1),
        "temperature_tolerance_c": temperature_tolerance_c,
        "camera_settings": manifest["camera_settings"],
        "bands": [{"target_nm": p["target_nm"], "reported_nm": p["reported_nm"],
                   "file": p["camera"]["file"], "sha256": p["camera"]["sha256"],
                   "frames": [{"file": r["file"], "sha256": r["sha256"]} for r in camera_frames(p["camera"])]}
                  for p in points],
        "skipped_problems": problems}, indent=2))
    return out_dir / "cube.hdr"
