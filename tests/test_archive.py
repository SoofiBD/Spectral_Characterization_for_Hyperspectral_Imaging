"""Lossless run archive: every analysis gives identical results before and after archiving.

Simulated HDX + camera runs (no hardware). The camera frames are 752x752 (bin 4, full sensor) so
the 512x512 archive tiles and tile-wise reads are exercised.
"""
import hashlib
import json
import sys
import tempfile
from pathlib import Path

import numpy as np

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "app"))

from acquisition.archive import ARCHIVE, ARCHIVE_INFO, archive_run, load_raw  # noqa: E402
from acquisition.coordinator import ScanCoordinator  # noqa: E402
from acquisition.session import load_verified  # noqa: E402
from analysis import roi_analysis as ra  # noqa: E402
from analysis.cube_export import export_envi  # noqa: E402
from analysis.session_analysis import load_results  # noqa: E402
from analysis.white_export import export_white_spectra  # noqa: E402
from devices.asi_camera import ASICameraClient  # noqa: E402
from devices.monochromator import MonochromatorController, SimulationState  # noqa: E402
from devices.ocean_hdx import OceanHDXController  # noqa: E402

BOXES = ((100, 100, 300, 300), (400, 400, 700, 700))


def scan(parent: Path, kind: str, camera_frames: int = 1) -> Path:
    st = SimulationState()
    mono, hdx = MonochromatorController(st), OceanHDXController(st)
    mono.connect("SIMULATED")
    hdx.connect(simulate=True)
    cam = ASICameraClient(simulate=True, log_path=parent / "camera.log")
    params = dict(start=500, stop=520, step=10, averages=2, integration_ms=6, settle_s=0, backward=True,
                  measure_dark=True, dark_averages=2, kind=kind, camera_frames=camera_frames,
                  camera={"exposure_us": 2000, "gain": 100, "offset": 50, "bin": 4, "roi": (0, 0, 0, 0)})
    try:
        return ScanCoordinator(mono, hdx, params, parent / "run", cam).run().root
    finally:
        cam.close()


def same(a, b) -> bool:
    """Deep equality with NaN == NaN (rows contain NaN for undefined values)."""
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, np.ndarray) or isinstance(b, np.ndarray):
        return np.array_equal(np.asarray(a), np.asarray(b), equal_nan=np.asarray(a).dtype.kind == "f")
    if isinstance(a, float) and isinstance(b, float) and np.isnan(a) and np.isnan(b):
        return True
    return a == b


def analyses(sample: Path, white: Path, out: Path) -> dict:
    out.mkdir()
    hdr = export_envi(sample, out / "envi", white_session=white)
    cube = hashlib.sha256((hdr.parent / "cube.raw").read_bytes()).hexdigest()
    profiles = {}
    _, rows, _, problems = load_results(sample, profiles, include_camera=True)
    run, wrun = ra.load_camera_run(sample), ra.load_camera_run(white)
    norm = export_white_spectra(sample, white, out / "white")
    spectra = {p.name: load_raw(norm, p.name) for p in sorted(norm.glob("*.npz"))}
    return {"cube": cube, "rows": rows, "profiles": profiles, "problems": problems,
            "roi": ra.analyze(run, BOXES, wrun), "pixel": ra.pixel_spectrum(run, 600, 50, wrun),
            "review_sample": np.asarray(run.frames[2][::3, ::3]), "white": spectra}


def main():
    tmp = Path(tempfile.mkdtemp(prefix="archive-test-"))
    (tmp / "s").mkdir(), (tmp / "w").mkdir()
    # sample: 3 repeat frames per point (and dark); white: one frame (the pre-repeat manifest shape)
    sample, white = scan(tmp / "s", "sample", camera_frames=3), scan(tmp / "w", "white")
    repeats = {r["file"] for p in json.loads((sample / "manifest.json").read_text())["points"]
               for r in p["camera"]["frames"]}
    assert len(repeats) == 3 * 5 and "frames" not in json.loads((white / "manifest.json").read_text())["points"][0]["camera"]
    before = analyses(sample, white, tmp / "before")
    raw_bytes = sum(p.stat().st_size for p in sample.glob("*.np[yz]"))

    try:
        (sample / "manifest.json").write_text((sample / "manifest.json").read_text().replace(
            '"status": "complete"', '"status": "running"', 1))
        archive_run(sample)
        raise AssertionError("unfinished run archived")
    except ValueError as exc:
        assert "not finished" in str(exc), exc
    (sample / "manifest.json").write_text((sample / "manifest.json").read_text().replace(
        '"status": "running"', '"status": "complete"', 1))

    for root in (sample, white):
        archive_run(root, remove_originals=True)
        assert not list(root.glob("*.np[yz]")) and (root / ARCHIVE).is_file()
        info = json.loads((root / ARCHIVE_INFO).read_text())
        assert info["originals_removed"] and info["entries"]
        assert root != sample or repeats | {f"camera_dark_{j:04d}.npy" for j in range(3)} <= set(info["entries"])
        manifest, good, problems = load_verified(root)
        assert not problems and len(good) == len(manifest["points"]), problems
    archived = (sample / ARCHIVE).stat().st_size
    print(f"archive: {raw_bytes / 2**20:.2f} MiB raw -> {archived / 2**20:.2f} MiB ({raw_bytes / archived:.2f}x)")

    after = analyses(sample, white, tmp / "after")
    for key in before:
        assert same(before[key], after[key]), f"{key} differs after archiving"
    print("ENVI, HDX results, ROI, pixel spectrum, review display and white spectra identical OK")

    from gui.qt_bootstrap import prepare_qt  # the review dialog reads archived frames tile-wise
    prepare_qt()
    from PySide6.QtWidgets import QApplication
    from gui.camera_review import CameraReview
    app = QApplication.instance() or QApplication(sys.argv)
    dialog = CameraReview(sample, white_root=white)
    dialog.set_boxes(BOXES)
    assert same(dialog.rows, before["roi"]) and dialog.read_pixel(10, 10).startswith("frame (10, 10)")
    dialog.mode.setCurrentIndex(1)  # white-corrected, as in before["pixel"]
    assert same(dialog.select_pixel(600.5, 50.5), before["pixel"])
    dialog.close()
    app.processEvents()
    print("camera review dialog on an archived run OK")

    try:
        archive_run(sample)
        raise AssertionError("archived twice")
    except ValueError as exc:
        assert "already archived" in str(exc)

    data = bytearray((sample / ARCHIVE).read_bytes())  # silent corruption must be detected
    data[len(data) // 2] ^= 0xFF
    (sample / ARCHIVE).write_bytes(bytes(data))
    _, good, problems = load_verified(sample)
    assert not good and "archive: size or checksum mismatch" in problems, problems
    print("corrupted archive rejected; nothing analysed from it OK")
    print("ALL ARCHIVE TESTS PASSED")


if __name__ == "__main__":
    main()
