"""Verified RAW16 export; calibration never modifies acquisition files."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import numpy as np
from acquisition.archive import load_raw
from acquisition.session import camera_frames, load_verified, utc_now
from analysis.references import check_camera_frame, check_temperature, check_white_pair, dark_candidates, point_dark

CUBE_VERSION = "6"  # 6: per-band dark source list; 3: band names, camera identity/settings; 4: dark source; 5: camera frames per point (mean)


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


def _band(root, manifest, point, temperature_tolerance_c, match, saturation=None):
    """Mean of the point's verified repeat frames (one frame in older runs), minus the dark.
    match: the band's DarkCandidate or None. saturation (white reference): refuse frames at this RAW16 level."""
    dark, ref = (match.dark, match.ref) if match else (None, None)
    total, n = None, 0
    for rec in camera_frames(point["camera"]):
        raw = load_raw(root, rec["file"])
        if raw.dtype != np.dtype("uint16") or raw.ndim != 2 or (total is not None and raw.shape != total.shape):
            raise ValueError("Camera frame must be a 2D RAW16 uint16 array")
        check_camera_frame(rec, manifest, raw.shape, dark, ref, temperature_tolerance_c)
        if saturation is not None and np.any(raw >= saturation):
            raise ValueError("White reference is saturated")
        if total is None:  # running sum: one frame in memory at a time
            total = raw.astype(np.float64)
        else:
            total += raw
        n += 1
    band = (total / n).astype(np.float32)  # one frame: exactly raw as float32
    if dark is not None:
        band -= dark.astype(np.float32)
    return band


def _match_bands(root, manifest, points, tolerance, candidates, who):
    """A DarkCandidate per point (all None without candidates); ValueError naming every unmatched band."""
    if not candidates:
        return [None] * len(points)
    matches, missing = [], []
    for pt in points:
        recs = camera_frames(pt["camera"])
        shape = load_raw(root, recs[0]["file"], lazy=True).shape
        matches.append(point_dark(pt, recs, manifest, shape, candidates, tolerance))
        if matches[-1] is None:
            t = recs[0].get("temperature_c")
            missing.append(f"{pt['target_nm']:g} nm ({'unknown' if t is None else f'{t:g}'} °C)")
    if missing:
        raise ValueError(f"{who}: no camera dark matches (settings, exposure, shape, temperature "
                         f"±{tolerance:g} °C) for " + ", ".join(missing))
    return matches


def _dark_name(source: dict) -> str:
    return "own" if source["kind"] == "own" else _text(Path(source["session"]).name)


def export_envi(session_dir: Path, out_dir: Path, direction: str = "forward",
                white_session: Path | None = None, temperature_tolerance_c: float = 2.0,
                dark_session: Path | None = None) -> Path:
    """Each band is dark-subtracted with the matching dark (analysis.references: own camera_dark, camera_dark
    runs next to the run, dark_session; nearest temperature wins). No candidate dark: raw counts; a band no
    candidate fits: ValueError and nothing is written."""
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
    matches = _match_bands(session_dir, manifest, points, temperature_tolerance_c,
                           dark_candidates(session_dir, manifest, dark_session), "Sample")
    white = {}
    wm = None
    if white_session:
        white_session = Path(white_session).resolve()
        wm, wp, issues = load_verified(white_session)
        check_white_pair(manifest, wm, issues)
        maximum = wm["devices"]["camera"].get("max_intensity")
        if maximum is None or not np.isfinite(maximum) or not 0 < maximum <= 65535:
            raise ValueError("White reference driver must report its RAW16 saturation level")
        white = {p["target_nm"]: p for p in wp if p["direction"] == direction and "camera" in p}
        if any(p["target_nm"] not in white for p in points):
            raise ValueError("White reference is missing a sample wavelength")
        white_points = [white[p["target_nm"]] for p in points]
        wcands = dark_candidates(white_session, wm)
        if not wcands or any(m is None for m in matches):
            raise ValueError("White correction requires dark references for both runs")
        white_matches = _match_bands(white_session, wm, white_points, temperature_tolerance_c, wcands, "White reference")
    used = {Path(m.source["session"]).resolve() for m in matches + (white_matches if wm else [])
            if m and m.source["kind"] != "own"}
    if any(out_dir == p or p in out_dir.parents for p in used):
        raise ValueError("Export directory must be outside acquisition directories")
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in ("cube.hdr", "cube.json"):
        (out_dir / name).unlink(missing_ok=True)
    shape = None
    invalid = 0
    temporary = out_dir / "cube.raw.tmp"
    try:
        with temporary.open("wb") as f:
            for i, pt in enumerate(points):
                band = _band(session_dir, manifest, pt, temperature_tolerance_c, matches[i])
                shape = shape or band.shape
                if band.shape != shape:
                    raise ValueError("Frame shape changed")
                if wm is not None:
                    ref = white[pt["target_nm"]]
                    flat = _band(white_session, wm, ref, temperature_tolerance_c, white_matches[i], maximum)
                    if flat.shape != band.shape:
                        raise ValueError("White reference shape does not match sample")
                    check_temperature(ref["camera"].get("temperature_c"), pt["camera"].get("temperature_c"),
                                      temperature_tolerance_c, f"Frame at {pt['target_nm']:g} nm",
                                      "white reference")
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
        "dark subtracted": str(any(matches)).lower(),
        "dark source": "{" + ", ".join(_dark_name(m.source) for m in matches) + "}" if any(matches) else "none",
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
        "direction": direction, "dark_subtracted": any(matches), "camera": camera,
        "white_session": str(white_session) if white_session else None,
        "white_manifest_sha256": hashlib.sha256((white_session / "manifest.json").read_bytes()).hexdigest() if wm else None,
        "units": units, "invalid_white_pixels": invalid,
        "camera_frames_per_point": manifest.get("parameters", {}).get("camera_frames", 1),
        "temperature_tolerance_c": temperature_tolerance_c,
        "camera_settings": manifest["camera_settings"],
        "bands": [{"target_nm": p["target_nm"], "reported_nm": p["reported_nm"],
                   "file": p["camera"]["file"], "sha256": p["camera"]["sha256"],
                   "dark": m.source if m else None,
                   "frames": [{"file": r["file"], "sha256": r["sha256"]} for r in camera_frames(p["camera"])]}
                  for p, m in zip(points, matches)],
        "skipped_problems": problems}, indent=2))
    return out_dir / "cube.hdr"
