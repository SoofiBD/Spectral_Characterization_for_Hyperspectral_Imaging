"""Rebuild derived results from verified sessions without changing acquisition files."""
from pathlib import Path
import numpy as np
from acquisition.archive import load_raw
from acquisition.session import camera_frames, load_verified
from analysis.spectral_analysis import analyze_spectrum, peak_repeatability


def analyze_raw(wl, raw, target, direction, reported, dark=None, saturation=65535):
    scans = [scan - dark if dark is not None else scan for scan in raw]
    avg = np.mean(scans, axis=0)
    result = analyze_spectrum(wl, avg, target).to_dict()
    mean, std = peak_repeatability(wl, scans, target)
    result.update(direction=direction, peak_mean_nm=mean, peak_std_nm=std,
                  reported_position=reported,
                  saturated_pixels=int(np.count_nonzero(np.asarray(raw) >= saturation)))
    return result, avg


def camera_row(root: Path, point: dict) -> dict:
    """Display values for one verified camera point: mean counts of its repeat frames and the most
    saturated pixels in any of them (raw files are only read)."""
    recs = camera_frames(point["camera"])
    # mean_counts is recorded with the frame (verified file); older runs read the frame
    means = [r["mean_counts"] if "mean_counts" in r else
             float(np.asarray(load_raw(root, r["file"], lazy=True)).mean(dtype=np.float64)) for r in recs]
    saturated = [r.get("saturated_pixels") for r in recs]
    return {"camera_mean_counts": float(np.mean(means)),
            "camera_saturated_pixels": None if None in saturated else max(saturated)}


def load_results(root: Path, point_spectra: dict | None = None, include_camera: bool = False):
    """point_spectra, if given, receives {row index: (wavelength, averaged spectrum)} for every HDX row.
    include_camera adds camera values to HDX rows and a row per camera-only point (no spectral metrics)."""
    manifest, points, problems = load_verified(root)
    ref = manifest['references'].get('hdx_dark')
    dark, dark_axis = None, None
    if ref and not any(p.startswith('reference hdx_dark:') for p in problems):
        z = load_raw(root, ref['file'])
        dark, dark_axis = z['mean_raw'], z['wavelength_nm']
    rows, profiles = [], {}
    for point in points:
        if 'hdx' not in point:
            if include_camera and 'camera' in point:
                rows.append({'set_wavelength': point['target_nm'], 'direction': point['direction'],
                             'reported_position': point['reported_nm'], **camera_row(root, point)})
            continue
        z = load_raw(root, point['hdx']['file'])
        wl, raw = z['wavelength_nm'], z['raw_scans']
        applied = dark if 'hdx_dark' in point.get('references', []) else None
        if applied is not None and (not np.array_equal(wl, dark_axis) or
                                   ref['integration_ms'] != point['hdx']['integration_ms']):
            problems.append(f"point {point['index']}: HDX dark axis/integration mismatch")
            continue
        result, avg = analyze_raw(wl, raw, point['target_nm'], point['direction'],
                                  point['reported_nm'], applied,
                                  manifest['devices']['spectrometer'].get('max_intensity', 65535))
        if include_camera and 'camera' in point:
            result.update(camera_row(root, point))
        rows.append(result)
        if point_spectra is not None:
            point_spectra[len(rows) - 1] = (wl, avg)
        if point['direction'] == 'forward':
            profiles[point['target_nm']] = (wl, avg)
    return manifest, rows, profiles, problems
