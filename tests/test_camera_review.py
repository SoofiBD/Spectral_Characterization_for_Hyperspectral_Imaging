"""ROI analysis of camera scans (headless) and the read-only review dialog (offscreen Qt).

Synthetic runs are written with the real Session/manifest code; one end-to-end case uses a
simulated camera-only scan from ScanCoordinator. No hardware is touched.
"""
import hashlib
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "app"))

from acquisition.session import Session  # noqa: E402
from analysis import roi_analysis as ra  # noqa: E402
from analysis import references as refs  # noqa: E402

SETTINGS = {"exposure_us": 1000, "gain": 10, "offset": 5, "bin": 1, "roi": [0, 0, 16, 8], "format": "RAW16",
            "temperature_c": 20.0}
MAX = 4000


def make_run(root: Path, frames: dict, dark_value=100, kind="sample", serial="S1", temperature=20.0,
             dark_temperature=20.0, exposure=1000, legacy=False, max_intensity=MAX, dark=True):
    """frames: {(direction, nm): 2D uint16 array}; dark is a constant frame (dark=False: none)."""
    session = Session(root, {"parameters": {"kind": kind}, "channels": ["camera"],
                             "devices": {"camera": {"model": "fake", "serial": serial, "simulated": True,
                                                    "max_intensity": max_intensity}}})
    m = session.manifest
    m["camera_settings"] = dict(SETTINGS)
    shape = next(iter(frames.values())).shape
    if dark:
        np.save(root / "camera_dark.npy", np.full(shape, dark_value, dtype="<u2"))
        session.set_reference("camera_dark", {**session.record("camera_dark.npy"), "exposure_us": 1000,
                                              "temperature_c": dark_temperature, "dtype": "uint16",
                                              "shape": list(shape), "settings": dict(SETTINGS)})
    for i, ((direction, nm), frame) in enumerate(frames.items()):
        name = f"{i:04d}_{direction}_{nm:g}nm.npy"
        np.save(root / name, frame.astype("<u2"))
        cam = {**session.record(name), "exposure_us": exposure, "temperature_c": temperature,
               "dtype": "uint16", "shape": list(frame.shape), "saturated_pixels": int((frame >= MAX).sum()),
               "settings": dict(SETTINGS)}
        point = {"index": i, "status": "complete", "direction": direction, "target_nm": nm,
                 "reported_nm": nm + 0.1, "camera": cam, "references": ["camera_dark"] if dark else []}
        if legacy:
            del cam["settings"]
            del point["references"]
        session.add_point(point)
    session.finish("complete")
    return root


def make_dark_run(root: Path, value=100, shape=(8, 16), serial="S1", temperature=20.0, **settings):
    """A separately recorded camera dark (Camera tab → Take Dark), written like record_camera_frame."""
    used = {**SETTINGS, **settings}
    session = Session(root, {"kind": "camera_dark", "parameters": {"kind": "camera_dark"},
                             "devices": {"camera": {"model": "fake", "serial": serial, "simulated": True,
                                                    "max_intensity": MAX}},
                             "camera_settings": used})
    np.save(root / "frame_0000.npy", np.full(shape, value, dtype="<u2"))
    session.add_point({"index": 0, "status": "complete", "direction": "stationary", "target_nm": None,
                       "reported_nm": None, "references": [],
                       "camera": {**session.record("frame_0000.npy"), "exposure_us": used["exposure_us"],
                                  "temperature_c": temperature, "dtype": "uint16", "shape": list(shape),
                                  "settings": used}})
    session.finish("complete")
    return root


def two_level(a, b, shape=(8, 16), dark=100):
    """Left half = dark + a, right half = dark + b, with a +-1 checkerboard as pixel noise."""
    frame = np.empty(shape, dtype=np.int64)
    half = shape[1] // 2
    frame[:, :half] = dark + a
    frame[:, half:] = dark + b
    frame += (np.indices(shape).sum(axis=0) % 2) * 2 - 1
    return np.clip(frame, 0, 65535).astype(np.uint16)


BOXES = ((0, 0, 8, 8), (8, 0, 16, 8))


def sha(path: Path) -> dict:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(path.iterdir())}


class AnalysisTests(unittest.TestCase):
    @staticmethod
    def mutated(root, manifest):
        """Rewrite a test run's manifest (its checksums stay valid: only camera metadata changes)."""
        (root / "manifest.json").write_text(json.dumps(manifest))
        return root

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="roi-test-"))
        self.frames = {("forward", 500.0): two_level(400, 200), ("forward", 550.0): two_level(600, 300),
                       ("forward", 600.0): two_level(800, 400), ("backward", 550.0): two_level(630, 300),
                       ("backward", 500.0): two_level(400, 200)}
        self.root = make_run(self.tmp / "data" / "run_a", self.frames)

    def test_dark_subtraction_uncertainty_and_ratio(self):
        run = ra.load_camera_run(self.root)
        rows = ra.analyze(run, BOXES)
        self.assertEqual(len(rows), 5)
        r = rows[0]
        self.assertAlmostEqual(r["a_mean"], 400, places=9)
        self.assertAlmostEqual(r["b_mean"], 200, places=9)
        self.assertEqual((r["a_pixels"], r["a_saturated"], r["flags"]), (64, 0, ""))
        expected_sem = np.std(np.where(np.indices((8, 8)).sum(0) % 2, 1., -1.), ddof=1) / 8
        self.assertAlmostEqual(r["a_sem"], expected_sem)
        self.assertAlmostEqual(r["ratio_a_b"], 2.0)
        self.assertAlmostEqual(r["ratio_a_b_sem"], math.hypot(expected_sem / 200, 400 * expected_sem / 200 ** 2))
        self.assertAlmostEqual(r["reported_nm"], 500.1)

    def test_low_denominator_and_saturation_are_flagged(self):
        self.assertTrue(math.isnan(ra.ratio(10, 1, 0, 1)[0]))
        value, err, why = ra.ratio(10, 1, 2, 1)
        self.assertTrue(math.isnan(value) and "sigma" in why)
        frames = {("forward", 500.0): two_level(MAX, 0)}  # A saturated, B ~ dark
        run = ra.load_camera_run(make_run(self.tmp / "sat", frames))
        row = ra.analyze(run, BOXES)[0]
        self.assertEqual(row["a_saturated"], 64)
        self.assertIn("a_saturated", row["flags"])
        self.assertIn("ratio:", row["flags"])
        self.assertTrue(math.isnan(row["ratio_a_b"]))
        unknown = ra.load_camera_run(make_run(self.tmp / "nomax", frames, max_intensity=None))
        self.assertIn("saturation_unknown", ra.analyze(unknown, BOXES)[0]["flags"])

    def test_forward_backward_pairs_by_set_wavelength(self):
        rows = ra.analyze(ra.load_camera_run(self.root), BOXES)
        pairs = ra.forward_backward(rows)
        self.assertEqual([p["target_nm"] for p in pairs], [500.0, 550.0])  # 600 only forward
        p550 = pairs[1]
        self.assertAlmostEqual(p550["a_mean_rel_diff"], 0.05)
        self.assertAlmostEqual(p550["ratio_a_b_diff"], 2.1 - 2.0)
        self.assertGreater(p550["ratio_a_b_z"], 3)
        self.assertAlmostEqual(pairs[0]["ratio_a_b_diff"], 0)
        s = ra.summary(rows, pairs)
        self.assertEqual((s["forward_backward_pairs"], s["points_with_flags"]), (2, 0))

    def test_dark_validation(self):
        with self.assertRaisesRegex(ValueError, "exposure"):
            ra.load_camera_run(make_run(self.tmp / "exp", self.frames, exposure=2000))
        hot = make_run(self.tmp / "hot", self.frames, temperature=25.0)
        self.assertEqual(ra.load_camera_run(hot, temperature_tolerance_c=6).darks[0][0, 0], 100)
        run = ra.load_camera_run(hot)  # dark 20 C, frames 25 C: loads, no dark fits
        self.assertTrue(run.has_dark and run.darks == [None] * 5)
        rows = ra.analyze(run, BOXES)
        self.assertTrue(all("no_matching_dark" in r["flags"] and math.isnan(r["a_mean"]) for r in rows))
        tampered = make_run(self.tmp / "tampered", self.frames)
        np.save(tampered / "camera_dark.npy", np.zeros((8, 16), dtype="<u2"))
        with self.assertRaisesRegex(ValueError, "dark failed verification"):
            ra.load_camera_run(tampered)
        with self.assertRaisesRegex(ValueError, "outside"):
            ra.analyze(ra.load_camera_run(self.root), ((0, 0, 17, 8), BOXES[1]))

    def test_run_without_dark_and_separate_dark_run(self):
        bare = make_run(self.tmp / "bare", self.frames, dark=False)
        raw = ra.load_camera_run(bare)
        self.assertFalse(raw.has_dark)
        self.assertEqual(raw.dark_sources, [None] * 5)
        row = ra.analyze(raw, BOXES)[0]
        self.assertAlmostEqual(row["a_mean"], 500.0)  # raw counts: signal 400 + offset/dark 100
        white = ra.load_camera_run(make_run(self.tmp / "w", {k: two_level(800, 800) for k in self.frames},
                                            kind="white"))
        with self.assertRaisesRegex(ValueError, "needs a camera dark"):
            ra.analyze(raw, BOXES, white)
        dark = make_dark_run(self.tmp / "camera_dark_1")
        run = ra.load_camera_run(bare, dark_root=dark)
        self.assertEqual(run.dark_sources[0]["kind"], "separate run")
        self.assertAlmostEqual(ra.analyze(run, BOXES)[0]["a_mean"], 400.0)
        self.assertAlmostEqual(ra.analyze(run, BOXES, white)[0]["a_reflectance"], 0.5)
        for name, other in (("gain", make_dark_run(self.tmp / "d_gain", gain=11)),
                            ("serial", make_dark_run(self.tmp / "d_serial", serial="S2")),
                            ("sample", self.root)):  # an unusable explicit dark is an error, not skipped
            with self.assertRaises(ValueError, msg=name):
                ra.load_camera_run(bare, dark_root=other)
        hot = make_dark_run(self.tmp / "d_hot", temperature=30.0)  # fits settings: only per-point unmatched rule
        used = ra.load_camera_run(bare, dark_root=hot)  # only the sibling camera_dark_1 fits
        self.assertEqual({used.dark_label(i) for i in range(5)}, {"camera_dark_1"})
        both = ra.load_camera_run(self.root, dark_root=dark)  # own dark wins the tie
        self.assertEqual({both.dark_label(i) for i in range(5)}, {"own"})

    def test_unmatched_frames_flagged(self):
        frames = {("forward", 500.0 + i): two_level(400, 200) for i in range(5)}
        root = make_run(self.tmp / "sub" / "run", frames, dark_temperature=0.0)
        m = json.loads((root / "manifest.json").read_text())
        for i, p in enumerate(m["points"]):
            p["camera"]["temperature_c"] = 0.0 if i < 3 else 8.0
        run = ra.load_camera_run(self.mutated(root, m))
        rows = ra.analyze(run, BOXES)
        self.assertEqual([r["flags"] for r in rows[:3]], [""] * 3)
        self.assertTrue(all("no_matching_dark" in r["flags"] for r in rows[3:]))
        self.assertTrue(all(math.isfinite(r["a_mean"]) for r in rows[:3]))
        self.assertTrue(all(math.isnan(r["a_mean"]) for r in rows[3:]))
        self.assertEqual([r["dark"] for r in rows], ["own"] * 3 + ["none"] * 2)
        self.assertTrue(all(math.isnan(r["signal"]) for r in ra.pixel_spectrum(run, 2, 3)[3:]))

    def test_folder_dark_rescues_run(self):
        folder = self.tmp / "sub"
        root = make_run(folder / "run", self.frames, temperature=0.0, dark_temperature=10.3)
        make_dark_run(folder / "dark_0", temperature=0.0)
        run = ra.load_camera_run(root)
        self.assertEqual({r["dark"] for r in ra.analyze(run, BOXES)}, {"dark_0"})
        self.assertEqual(len({id(d) for d in run.darks}), 1)  # one shared array
        self.assertAlmostEqual(ra.analyze(run, BOXES)[0]["a_mean"], 400.0)

    def test_pixel_csv_export(self):
        run = ra.load_camera_run(self.root)
        out = ra.export_pixel(run, 2, 3, self.tmp / "pixel.csv")
        import csv
        rows = list(csv.DictReader(out.open()))
        self.assertEqual(len(rows), 5)
        self.assertEqual(float(rows[0]["signal"]), float(self.frames[("forward", 500.0)][3, 2]) - 100)
        self.assertEqual((rows[0]["frame_x"], rows[0]["frame_y"], rows[0]["dark"]), ("2", "3", "own"))
        with self.assertRaises(FileExistsError):
            ra.export_pixel(run, 2, 3, out)
        with self.assertRaisesRegex(ValueError, "outside"):
            ra.export_pixel(run, 2, 3, self.root / "pixel.csv")

    def test_legacy_points_without_settings_or_references(self):
        run = ra.load_camera_run(make_run(self.tmp / "legacy", self.frames, legacy=True))
        self.assertEqual(len(ra.analyze(run, BOXES)), 5)

    def test_export_is_separate_atomic_and_traceable(self):
        before = sha(self.root)
        run = ra.load_camera_run(self.root)
        with self.assertRaisesRegex(ValueError, "outside"):
            ra.export(run, BOXES, self.root / "roi")
        out = ra.export(run, BOXES, self.tmp / "data" / "run_a_roi_1")
        self.assertEqual(sorted(p.name for p in out.iterdir()),
                         ["roi.json", "roi_forward_backward.csv", "roi_signals.csv"])
        self.assertFalse(list(out.parent.glob(".*partial")))
        info = json.loads((out / "roi.json").read_text())
        manifest_sha = hashlib.sha256((self.root / "manifest.json").read_bytes()).hexdigest()
        self.assertEqual(info["sample"]["manifest"]["sha256"], manifest_sha)
        self.assertEqual(len(info["sample"]["frames"]), 5)
        self.assertEqual(info["preset"]["boxes"], [list(b) for b in BOXES])
        self.assertEqual(info["summary"]["forward_backward_pairs"], 2)
        self.assertEqual(sha(self.root), before)  # raw data untouched
        with self.assertRaises(FileExistsError):
            ra.export(run, BOXES, out)

        def broken(tmp):
            (tmp / "plots").mkdir()  # a subdirectory left behind must not block the cleanup
            raise RuntimeError("plot failed")
        with self.assertRaises(RuntimeError):
            ra.export(run, BOXES, self.tmp / "data" / "run_a_roi_2", extra=broken)
        self.assertFalse((self.tmp / "data" / "run_a_roi_2").exists())
        self.assertFalse(list((self.tmp / "data").glob(".*partial")))

    def test_sensor_pixel_mapping(self):
        settings = {"bin": 2, "roi": [10, 4, 16, 8]}  # start position in binned pixels
        self.assertEqual(ra.sensor_pixel(settings, (8, 16), 0, 0), (20, 8, 2))
        self.assertEqual(ra.sensor_pixel(settings, (8, 16), 15, 7), (50, 22, 2))
        self.assertEqual(ra.describe_pixel(settings, (8, 16), 1, 0), "frame (1, 0), sensor x 22–23, y 8–9 (bin 2)")
        self.assertEqual(ra.describe_pixel(dict(SETTINGS), (8, 16), 3, 2), "frame (3, 2), sensor (3, 2)")
        self.assertIsNone(ra.sensor_pixel(settings, (8, 24), 0, 0))  # recorded ROI disagrees with the frame
        self.assertIsNone(ra.sensor_pixel({"bin": 1}, (8, 16), 0, 0))  # legacy settings without ROI
        with self.assertRaises(ValueError):
            ra.sensor_pixel(settings, (8, 16), 16, 0)

    def test_preset_round_trip_and_geometry_check(self):
        run = ra.load_camera_run(self.root)
        preset = ra.save_preset(self.tmp / "preset.json", run, BOXES)
        self.assertEqual(ra.load_preset(preset, run), BOXES)
        out = ra.export(run, BOXES, self.tmp / "exported")
        self.assertEqual(ra.load_preset(out / "roi.json", run), BOXES)  # exported roi.json is reusable
        other = ra.load_camera_run(make_run(self.tmp / "big", {("forward", 500.0): two_level(1, 1, (16, 16))}))
        with self.assertRaisesRegex(ValueError, "geometry"):
            ra.load_preset(preset, other)
        with self.assertRaisesRegex(ValueError, "acquisition"):
            ra.save_preset(self.root / "p.json", run, BOXES)

    def test_pixel_spectrum(self):
        run = ra.load_camera_run(self.root)
        before = sha(self.root)
        rows = ra.pixel_spectrum(run, 2, 3)
        self.assertEqual([(r["direction"], r["target_nm"]) for r in rows], list(self.frames))
        for r, frame in zip(rows, self.frames.values()):
            self.assertEqual(r["signal"], float(frame[3, 2]) - 100)
            self.assertEqual(r["saturated"], 0)
        white_frames = {k: two_level(800, 800) for k in self.frames}
        white_frames[("forward", 600.0)][3, 2] = MAX  # saturated white pixel gives no reflectance
        white = ra.load_camera_run(make_run(self.tmp / "white_px", white_frames, kind="white"))
        rows = ra.pixel_spectrum(run, 2, 3, white)
        expected = (float(self.frames[("forward", 500.0)][3, 2]) - 100) / (float(white_frames[("forward", 500.0)][3, 2]) - 100)
        self.assertAlmostEqual(rows[0]["reflectance"], expected)
        self.assertTrue(math.isnan(rows[2]["reflectance"]))
        with self.assertRaises(ValueError):
            ra.pixel_spectrum(run, 16, 0)
        self.assertEqual(sha(self.root), before)

    def test_white_reference_reuses_boxes(self):
        run = ra.load_camera_run(self.root)
        white_frames = {k: two_level(800, 800) for k in self.frames}
        white = ra.load_camera_run(make_run(self.tmp / "white", white_frames, kind="white"))
        rows = ra.analyze(run, BOXES, white)
        r = rows[0]
        self.assertAlmostEqual(r["a_reflectance"], 0.5)
        self.assertAlmostEqual(r["b_reflectance"], 0.25)
        self.assertAlmostEqual(r["reflectance_ratio_a_b"], 2.0)
        self.assertTrue(np.isfinite(r["reflectance_ratio_a_b_sem"]))
        out = ra.export(run, BOXES, self.tmp / "white_export", white)
        info = json.loads((out / "roi.json").read_text())
        self.assertEqual(info["white"]["kind"], "white")
        self.assertIn("reflectance", info["units"])
        with self.assertRaisesRegex(ValueError, "white-reference run"):
            ra.analyze(run, BOXES, ra.load_camera_run(make_run(self.tmp / "notwhite", white_frames)))
        with self.assertRaisesRegex(ValueError, "identity"):
            ra.analyze(run, BOXES, ra.load_camera_run(make_run(self.tmp / "w2", white_frames, kind="white",
                                                               serial="OTHER")))
        partial = ra.load_camera_run(make_run(self.tmp / "w3", {("forward", 500.0): two_level(800, 800)},
                                              kind="white"))
        with self.assertRaisesRegex(ValueError, "no (forward|backward) frame"):
            ra.analyze(run, BOXES, partial)
        saturated = {k: two_level(800, MAX) for k in self.frames}
        rows = ra.analyze(run, BOXES, ra.load_camera_run(make_run(self.tmp / "w4", saturated, kind="white")))
        self.assertTrue(math.isnan(rows[0]["b_reflectance"]))
        self.assertIn("b_white:white saturated", rows[0]["flags"])

    def test_list_runs(self):
        make_run(self.tmp / "data" / "run_white", self.frames, kind="white")
        (self.tmp / "data" / "not_a_run").mkdir()
        (self.tmp / "data" / "broken").mkdir()
        (self.tmp / "data" / "broken" / "manifest.json").write_text("{")
        (self.tmp / "data" / "camera_dark").mkdir()  # Camera-tab frame: no wavelength (picker crashed on it)
        (self.tmp / "data" / "camera_dark" / "manifest.json").write_text(json.dumps(
            {"points": [{"index": 0, "direction": "stationary", "target_nm": None, "camera": {}}]}))
        runs = {r["name"]: r for r in ra.list_runs(self.tmp / "data")}
        self.assertEqual(set(runs), {"run_a", "run_white", "broken", "camera_dark"})
        self.assertEqual((runs["camera_dark"]["camera_points"], runs["camera_dark"]["range_nm"]), (1, None))
        self.assertEqual((runs["run_a"]["camera_points"], runs["run_a"]["range_nm"]), (5, (500.0, 600.0)))
        self.assertEqual(runs["run_white"]["kind"], "white")
        self.assertTrue(runs["broken"]["error"])


class DarkMatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dark-match-"))
        self.frames = {("forward", 500.0): two_level(400, 200)}

    def run_in_folder(self, name="runs", **kw):
        """A sample run in its own folder (the folder scan must not see other tests' runs)."""
        folder = self.tmp / name
        root = make_run(folder / "sample", self.frames, **kw)
        return folder, root

    def match(self, root, temperature, tolerance=2.0, dark_root=None):
        m = json.loads((root / "manifest.json").read_text())
        rec = {**m["points"][0]["camera"], "temperature_c": temperature}
        cands = refs.dark_candidates(root, m, dark_root)
        return refs.match_dark(rec, m, (8, 16), cands, tolerance), cands

    def test_own_dark_preferred_on_tie(self):
        folder, root = self.run_in_folder()
        make_dark_run(folder / "dark_a", temperature=20.0)
        found, cands = self.match(root, 20.0)
        self.assertEqual(len(cands), 2)
        self.assertEqual(found.source["kind"], "own")
        self.assertEqual(found.source["temperature_c"], 20.0)

    def test_folder_dark_with_unknown_temperature_not_applied(self):
        folder, root = self.run_in_folder(dark=False)
        make_dark_run(folder / "dark_unknown", temperature=None)
        found, cands = self.match(root, 20.0)
        self.assertEqual(len(cands), 1)
        self.assertIsNone(found)

    def test_folder_dark_needs_known_frame_temperature(self):
        folder, root = self.run_in_folder(dark=False)
        make_dark_run(folder / "dark_known", temperature=20.0)
        found, _ = self.match(root, None)
        self.assertIsNone(found)

    def test_own_dark_with_unknown_temperature_still_accepted(self):
        _, root = self.run_in_folder(dark_temperature=None)
        found, _ = self.match(root, 20.0)
        self.assertEqual(found.source["kind"], "own")
        found, _ = self.match(root, None)
        self.assertEqual(found.source["kind"], "own")

    def test_nearest_temperature_wins(self):
        folder, root = self.run_in_folder(dark_temperature=10.0)
        make_dark_run(folder / "dark_0", temperature=0.0)
        make_dark_run(folder / "dark_5", temperature=5.0)
        found, _ = self.match(root, 0.4)
        self.assertEqual(found.source["kind"], "separate run")
        self.assertEqual(found.source["temperature_c"], 0)
        self.assertEqual(float(found.dark[0, 0]), 100.0)

    def test_no_match_returns_none(self):
        folder, root = self.run_in_folder(dark=False)
        make_dark_run(folder / "dark_0", temperature=0.0)
        make_dark_run(folder / "dark_10", temperature=10.3)
        found, cands = self.match(root, 6.0)
        self.assertEqual(len(cands), 2)
        self.assertIsNone(found)

    def test_explicit_dark_root_alongside_own_dark(self):
        folder, root = self.run_in_folder(dark_temperature=10.0)
        elsewhere = make_dark_run(self.tmp / "elsewhere" / "d", temperature=0.0)
        found, _ = self.match(root, 0.0, dark_root=elsewhere)
        self.assertEqual(found.source["session"], str(elsewhere.resolve()))

    def test_candidates_skip_foreign_darks(self):
        folder, root = self.run_in_folder(dark=False)
        make_dark_run(folder / "d_serial", serial="S2")
        make_dark_run(folder / "d_gain", gain=11)
        make_dark_run(folder / "d_exp", exposure_us=2000)
        found, cands = self.match(root, 20.0)
        self.assertEqual(cands, [])
        self.assertIsNone(found)

    def test_sample_siblings_are_not_hashed(self):
        folder, root = self.run_in_folder(dark=False)
        other = make_run(folder / "other_sample", self.frames)
        (other / "0000_forward_500nm.npy").unlink()  # load_verified would report a problem
        make_dark_run(folder / "d_good")
        seen = []
        real = refs.load_verified
        refs.load_verified = lambda r: (seen.append(Path(r).name), real(r))[1]
        try:
            _, cands = self.match(root, 20.0)
        finally:
            refs.load_verified = real
        self.assertEqual(seen, ["d_good"])
        self.assertEqual(len(cands), 1)

    def test_candidates_skip_broken_runs(self):
        folder, root = self.run_in_folder(dark=False)
        (folder / "junk").mkdir()
        (folder / "junk" / "manifest.json").write_text('{"')
        bad = make_dark_run(folder / "d_bad")
        np.save(bad / "frame_0000.npy", np.zeros((8, 16), dtype="<u2"))
        make_dark_run(folder / "d_good", temperature=3.0)
        _, cands = self.match(root, 3.0)
        self.assertEqual([c.source["temperature_c"] for c in cands], [3.0])
        self.assertTrue(cands[0].source["session"].endswith("d_good"))


class ReviewDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication, QMessageBox
        from gui.qt_bootstrap import prepare_qt
        prepare_qt()
        cls.app = QApplication.instance() or QApplication([])
        cls.messages = []
        QMessageBox.critical = lambda *a, **k: cls.messages.append(a[2])
        QMessageBox.information = lambda *a, **k: None
        QMessageBox.warning = lambda *a, **k: cls.messages.append(a[2])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="roi-gui-"))

    def test_dialog_coordinates_white_mode_and_export(self):
        from gui.camera_review import CameraReview
        shape = (64, 128)
        frames = {(d, nm): two_level(500 + nm / 10, 250, shape)
                  for d, nm in (("forward", 500.0), ("forward", 600.0), ("backward", 500.0))}
        root = make_run(self.tmp / "data" / "run", frames)
        white = make_run(self.tmp / "data" / "white", {k: two_level(900, 900, shape) for k in frames}, kind="white")
        before = sha(root)
        dialog = CameraReview(root, temperature_tolerance_c=2.0, white_root=white)
        self.assertTrue(dialog.image_plot.getViewBox().yInverted())
        boxes = ((8, 16, 40, 48), (72, 8, 128, 64))
        dialog.set_boxes(boxes)
        self.assertEqual(dialog.boxes(), boxes)  # sensor <-> display conversion is exact
        self.assertEqual(len(dialog.rows), 3)
        expected = ra.analyze(dialog.run, boxes, dialog.white)
        self.assertEqual([r["ratio_a_b"] for r in dialog.rows], [r["ratio_a_b"] for r in expected])
        self.assertEqual(dialog.mode.count(), 2)
        dialog.mode.setCurrentIndex(1)
        self.assertIn("Forward/backward", dialog.warning.text())
        dialog.slider.setValue(2)
        self.assertEqual(dialog.choice.currentIndex(), 2)
        self.assertIn("backward", dialog.frame_lbl.text())
        # Pixel readout at full resolution: image coordinates are stored-frame pixels.
        x, y = 70, 9
        raw = int(frames[("backward", 500.0)][y, x])
        text = dialog.read_pixel(x + 0.4, y + 0.4)
        self.assertIn(f"raw {raw}, dark 100, signal {raw - 100}", text)
        self.assertIn("sensor position unknown", text)  # SETTINGS ROI is 16×8, these frames are 128×64
        self.assertIsNone(dialog.read_pixel(-1, 0))
        self.assertFalse(dialog.pixel_btn.isEnabled())
        rows = dialog.select_pixel(x + 0.9, y + 0.1)  # white mode is on: reflectance too
        self.assertTrue(dialog.pixel_btn.isEnabled())
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows, ra.pixel_spectrum(dialog.run, x, y, dialog.white))
        self.assertIn("reflectance", rows[0])
        legend = [label.text for _, label in dialog.signal_plot.plotItem.legend.items]
        self.assertIn("pixel (70, 9)", legend)
        shown = dialog.run.points[dialog.choice.currentIndex()]["target_nm"]
        self.assertEqual(dialog.cursors[0].value(), shown)  # cursor follows the shown frame
        dialog._cursor_moved(type("C", (), {"value": lambda self: dialog.run.points[2]["target_nm"] + 0.4})())
        self.assertEqual(dialog.run.points[dialog.choice.currentIndex()]["target_nm"],
                         dialog.run.points[2]["target_nm"])  # dragging snaps to the nearest measured frame
        self.assertIn(f"{dialog.run.points[2]['target_nm']:g} nm", dialog.cards["a"].text())
        dialog.mode.setCurrentIndex(0)  # counts mode keeps the pixel and drops reflectance
        self.assertNotIn("reflectance", dialog.pixel_rows[0])
        self.assertEqual(dialog.select_pixel(-1, 0), [])
        from PySide6.QtWidgets import QFileDialog
        original = QFileDialog.getSaveFileName
        QFileDialog.getSaveFileName = lambda *a, **k: (str(a[2]), "CSV")  # accept the proposed path
        try:
            exported = dialog.export_pixel_dialog()
        finally:
            QFileDialog.getSaveFileName = original
        self.assertTrue(exported.name.startswith(f"{root.name}_pixel_x70_y9_") and exported.parent == root.resolve().parent)
        out = dialog.save()
        self.assertIsNotNone(out, self.messages)
        self.assertTrue({"roi.json", "roi_signals.csv", "roi_signals.png", "roi_ratio.png",
                         "roi_frame.png"} <= {p.name for p in out.iterdir()})
        self.assertEqual(sha(root), before)
        dialog.close()

    def test_dialog_flags_unmatched_frame(self):
        from gui.camera_review import CameraReview
        frames = {("forward", 500.0 + i): two_level(400, 200) for i in range(5)}
        root = make_run(self.tmp / "sub" / "run", frames, dark_temperature=0.0)
        m = json.loads((root / "manifest.json").read_text())
        for i, p in enumerate(m["points"]):
            p["camera"]["temperature_c"] = 0.0 if i < 3 else 8.0
        AnalysisTests.mutated(root, m)
        dialog = CameraReview(root)
        self.assertIn("2 without a matching dark", dialog.info.text())
        self.assertIn("2 frames without a matching dark", dialog.mode.itemText(0))
        self.assertTrue(all(math.isnan(r["a_mean"]) for r in dialog.rows[3:]))  # raw values never reach the plot
        self.assertTrue(all(math.isfinite(r["a_mean"]) for r in dialog.rows[:3]))
        dialog.show_frame(0)
        self.assertIn("dark: own", dialog.frame_lbl.text())
        scale = dialog.levels[1]
        dialog.show_frame(3)
        self.assertIn("NO MATCHING DARK (raw counts)", dialog.frame_lbl.text())
        self.assertEqual(dialog.levels[1], scale)  # unmatched raw frames do not inflate the common scale
        dialog.choice.setCurrentIndex(3)
        text = dialog.read_pixel(2.5, 3.5)
        self.assertIn("no matching dark", text)
        self.assertNotIn("dark 0", text)
        dialog.choice.setCurrentIndex(0)
        self.assertIn("dark 100", dialog.read_pixel(2.5, 3.5))
        dialog.close()

    def test_invalid_white_is_reported_not_used(self):
        from gui.camera_review import CameraReview
        frames = {("forward", 500.0): two_level(400, 200)}
        root = make_run(self.tmp / "run", frames)
        sample_as_white = make_run(self.tmp / "other", frames)  # kind "sample"
        dialog = CameraReview(root, white_root=sample_as_white)
        self.assertIsNone(dialog.white)
        self.assertIn("White reference not used", dialog.info.text())
        self.assertEqual(dialog.mode.count(), 1)
        dialog.close()

    def test_run_picker_lists_and_preselects(self):
        from gui.camera_review import RunPicker
        data = self.tmp / "data"
        make_run(data / "run_1", {("forward", 500.0): two_level(1, 1)})
        make_run(data / "run_2", {("forward", 500.0): two_level(1, 1)}, kind="white")
        picker = RunPicker(data, current=data / "run_1")
        self.assertEqual(picker.table.rowCount(), 2)
        picker.accept()
        self.assertEqual(picker.selected, data / "run_1")
        white = RunPicker(data, kind="white", camera_only=False)
        self.assertEqual([r["name"] for r in white.runs], ["run_2"])
        # sample/note (manifest top level) appear in the picker and the review; older runs show none
        manifest = data / "run_1" / "manifest.json"
        manifest.write_text(manifest.read_text().replace('"status"', '"sample": "yaprak", "note": "n1", "status"', 1))
        picker = RunPicker(data)
        self.assertEqual(picker.COLUMNS[1], "Sample")
        self.assertEqual({picker.table.item(i, 0).text(): picker.table.item(i, 1).text() for i in range(2)},
                         {"run_1": "yaprak", "run_2": ""})
        from gui.camera_review import CameraReview
        dialog = CameraReview(data / "run_1")
        self.assertIn("Sample: yaprak   Note: n1", dialog.info.text())
        dialog.close()

    def _wait_idle(self, cp):
        import time
        end = time.monotonic() + 30
        while cp.busy and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertFalse(cp.busy)

    def test_review_finds_folder_dark(self):
        import gui.characterization_panel as panel_module
        from PySide6.QtWidgets import QMessageBox
        from gui.camera_review import CameraReview, RunPicker
        from gui.main_window import MainWindow
        root = make_run(self.tmp / "data" / "run", {("forward", 500.0): two_level(400, 200)}, dark=False)
        dark = make_dark_run(self.tmp / "data" / "camera_dark_1")
        win = MainWindow(self.tmp, simulate=True)
        cp = win.char_panel
        picks, opened = [], []
        original = RunPicker.choose, CameraReview.exec
        try:
            RunPicker.choose = classmethod(lambda cls, data_dir, parent=None, **kw: picks.append(kw) or root)
            CameraReview.exec = lambda dialog: opened.append(dialog)
            cp.review_camera()  # the folder dark next to the run is found without a question
            self._wait_idle(cp)
            (review,) = opened
            self.assertEqual(review.run.dark_label(0), "camera_dark_1")
            self.assertEqual(len(picks), 1)
        finally:
            RunPicker.choose, CameraReview.exec = original
            for dialog in opened:
                dialog.close()
            win.close()

    def test_panel_opens_picked_run_with_white_reference(self):
        import gui.characterization_panel as panel_module
        from gui.camera_review import CameraReview, RunPicker
        from gui.main_window import MainWindow
        shape = (8, 16)
        root = make_run(self.tmp / "data" / "run", {("forward", 500.0): two_level(400, 200, shape)})
        white = make_run(self.tmp / "data" / "white", {("forward", 500.0): two_level(800, 800, shape)}, kind="white")
        win = MainWindow(self.tmp, simulate=True)
        cp = win.char_panel
        picks, opened = [], []
        original_choose, original_exec = RunPicker.choose, CameraReview.exec
        try:
            RunPicker.choose = classmethod(lambda cls, data_dir, parent=None, **kw:
                                           picks.append(kw) or (white if kw.get("kind") == "white" else root))
            CameraReview.exec = lambda dialog: opened.append(dialog)
            self.assertTrue(cp.camera_review_btn.isEnabled())
            cp._choose_white()
            self.assertEqual(cp.white_path.text(), str(white))
            cp.review_camera()
            self._wait_idle(cp)
            self.assertEqual(len(opened), 1, self.messages)
            self.assertIsNotNone(opened[0].white)
            self.assertEqual(picks[0]["kind"], "white")
            self.assertIs(panel_module.RunPicker, RunPicker)
        finally:
            RunPicker.choose, CameraReview.exec = original_choose, original_exec
            for dialog in opened:
                dialog.close()
            win.close()

    def test_simulated_scan_end_to_end(self):
        """Real coordinator manifest (simulated camera + monochromator) through the dialog."""
        from acquisition.coordinator import ScanCoordinator
        from devices.asi_camera import ASICameraClient
        from devices.monochromator import MonochromatorController, SimulationState
        from gui.camera_review import CameraReview
        sys.path.insert(0, str(BASE / "tests"))
        from test_scan import camera_params
        mono = MonochromatorController(SimulationState())
        mono.connect("SIMULATED")
        cam = ASICameraClient(simulate=True, log_path=self.tmp / "camera.log")
        try:
            session = ScanCoordinator(mono, None, camera_params(start=500, stop=520, backward=True),
                                      self.tmp / "data" / "session", cam).run()
        finally:
            cam.close()
        dialog = CameraReview(session.root)
        self.assertEqual(len(dialog.rows), len(session.manifest["points"]))
        self.assertTrue(all(np.isfinite(r["a_mean"]) for r in dialog.rows))
        self.assertGreater(len(ra.forward_backward(dialog.rows)), 0)
        dialog.close()


if __name__ == "__main__":
    unittest.main(verbosity=1)
