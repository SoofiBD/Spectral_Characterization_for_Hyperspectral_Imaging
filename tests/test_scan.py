"""Scan coordinator tests with simulated monochromator, HDX and camera process (no Qt).

    python tests/test_scan.py        (or: pytest tests/test_scan.py)
"""

import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "app"))

import numpy as np

from acquisition.coordinator import ScanAborted, ScanCoordinator, State, validate_params
from acquisition.session import load_verified
from analysis.cube_export import export_envi, read_envi_header
from devices.asi_camera import ASICameraClient, CameraError
from devices.monochromator import MonochromatorController, MonochromatorError, SimulationState
from devices.ocean_hdx import OceanHDXController

CAMERA = {"exposure_us": 2000, "gain": 100, "offset": 50, "bin": 4, "roi": (0, 0, 64, 32)}


def params(**over):
    p = dict(start=500, stop=520, step=10, averages=2, integration_ms=6, settle_s=0,
             backward=False, measure_dark=True, dark_averages=2, camera=dict(CAMERA))
    p.update(over)
    return p


def devices():
    st = SimulationState()
    mono, hdx = MonochromatorController(st), OceanHDXController(st)
    mono.connect("SIMULATED")
    hdx.connect(simulate=True)
    return mono, hdx


def run(tmp, use_camera=True, **over):
    mono, hdx = devices()
    cam = ASICameraClient(simulate=True, log_path=tmp / "camera.log") if use_camera else None
    states, points = [], []
    coord = ScanCoordinator(mono, hdx, params(**over), tmp / "session", cam,
                            on_state=lambda s, d: states.append(s),
                            on_point=lambda pt, wl, raw: points.append(pt))
    return coord, cam, states, points


def test_single_point_end_to_end():
    tmp = Path(tempfile.mkdtemp())
    coord, cam, states, points = run(tmp, stop=500)
    session = coord.run()
    cam.close()
    assert states[0] == State.PREPARING and states[-1] == State.COMPLETE
    for s in (State.MOVING, State.SETTLING, State.ACQUIRING, State.SAVING):
        assert s in states
    manifest, good, problems = load_verified(session.root)
    assert manifest["status"] == "complete" and not problems, problems
    assert len(good) == 1 and set(manifest["references"]) == {"hdx_dark", "camera_dark"}
    assert set(manifest["references"]["hdx_dark"]) == {"file", "bytes", "sha256", "integration_ms", "captured_utc", "n_scans", "measured_in_this_session"}  # same record as stationary runs
    pt = good[0]
    assert pt["reported_nm"] == 500 and pt["camera"]["width"] == 64
    frame = np.load(session.root / pt["camera"]["file"])
    assert frame.dtype == np.uint16 and frame.shape == (32, 64)
    with np.load(session.root / pt["hdx"]["file"]) as z:
        assert z["raw_scans"].shape == (2, 2068)
    assert manifest["camera_settings"]["format"] == "RAW16"
    assert manifest["devices"]["camera"]["serial"] == "SIM0000"
    hdr = export_envi(session.root, tmp / "cube")
    assert "bands = 1" in hdr.read_text()
    assert (tmp / "cube" / "cube.raw").stat().st_size == 64 * 32 * 4
    # Round trip: header metadata equals the verified manifest; data equals raw - dark.
    h = read_envi_header(hdr)
    cam, settings = manifest["devices"]["camera"], manifest["camera_settings"]
    assert (h["samples"], h["lines"], h["bands"], h["data type"], h["interleave"]) == ("64", "32", "1", "4", "bsq")
    assert h["cube version"] == "6" and h["units"] == "counts" and h["dark subtracted"] == "true"
    assert h["dark source"] == ["own"]
    assert h["wavelength"] == ["500"] and h["band names"] == ["forward 500 nm"] and h["reported wavelength"] == ["500"]
    assert h["sensor type"] == cam["model"] and h["camera serial"] == cam["serial"] == "SIM0000"
    assert (int(h["exposure us"]), int(h["gain"]), int(h["offset"]), int(h["binning"])) == (
        settings["exposure_us"], settings["gain"], settings["offset"], settings["bin"])
    assert [int(v) for v in h["camera roi"]] == settings["roi"] and h["camera format"] == "RAW16"
    assert int(h["adc bit depth"]) == cam["bit_depth"] and int(h["raw16 saturation"]) == cam["max_intensity"]
    info = json.loads((tmp / "cube" / "cube.json").read_text())
    assert info["cube_version"] == "6" and h["manifest sha256"] == info["manifest_sha256"]
    assert info["camera"] == cam
    from analysis.cube_export import _text
    assert _text("run {a}\nb") == "run (a) b"  # braces/newlines would break the header syntax
    dark = np.load(session.root / manifest["references"]["camera_dark"]["file"]).astype(np.float32)
    cube = np.fromfile(tmp / "cube" / "cube.raw", dtype="<f4").reshape(1, 32, 64)
    assert np.array_equal(cube[0], frame.astype(np.float32) - dark)
    print("single point OK")


def test_move_timeout_fails_and_keeps_points():
    tmp = Path(tempfile.mkdtemp())
    coord, cam, states, points = run(tmp, use_camera=False, stop=900, step=200)
    real_goto = coord.mono.goto
    # second scan point never reports DONE in time
    coord.mono.goto = lambda w, timeout: real_goto(w, 0.01 if w > 700 else timeout)
    try:
        coord.run()
        raise AssertionError("expected timeout")
    except MonochromatorError as exc:
        assert "Timeout" in str(exc)
    manifest, good, _ = load_verified(coord.session.root)
    assert states[-1] == State.FAILED and manifest["status"] == "failed"
    assert [p["target_nm"] for p in good] == [500.0, 700.0]
    print("move timeout OK")


def test_position_mismatch_fails():
    tmp = Path(tempfile.mkdtemp())
    coord, cam, states, _ = run(tmp, use_camera=False)
    real_goto = coord.mono.goto
    coord.mono.goto = lambda w, timeout: real_goto(w, timeout) + (1.0 if w == 510 else 0)
    try:
        coord.run()
        raise AssertionError("expected position error")
    except MonochromatorError as exc:
        assert "differs from target" in str(exc)
    assert len(coord.session.manifest["points"]) == 1
    print("position mismatch OK")


def test_abort_during_exposure_and_partial_recovery():
    tmp = Path(tempfile.mkdtemp())
    camera = dict(CAMERA, exposure_us=3_000_000)  # 3 s exposures: abort lands mid-exposure
    coord, cam, states, points = run(tmp, stop=560, measure_dark=False, camera=camera)
    t = threading.Thread(target=coord.run)
    t.start()
    deadline = time.monotonic() + 10
    while not points and t.is_alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert points, "first point did not complete"
    time.sleep(0.5)
    t0 = time.monotonic()
    coord.abort()
    t.join(10)
    assert not t.is_alive() and time.monotonic() - t0 < 3, "abort did not interrupt exposure"
    cam.close()
    manifest, good, problems = load_verified(coord.session.root)
    assert states[-1] == State.ABORTED and manifest["status"] == "aborted"
    assert len(good) == 1 and all("partial point" in p for p in problems), (len(good), problems)
    # an aborted exposure leaves no frame behind
    assert sorted(p.name for p in coord.session.root.glob("*.npy")) == [good[0]["camera"]["file"]]
    try:
        ASICameraClient.expose(cam, coord.session.root / "x.npy")
        raise AssertionError("process should be gone")
    except CameraError:
        pass

    # crash simulation: manifest left "running", one raw file corrupted afterwards
    m = json.loads((coord.session.root / "manifest.json").read_text())
    m["status"] = "running"
    (coord.session.root / "manifest.json").write_text(json.dumps(m))
    raw = coord.session.root / good[0]["hdx"]["file"]
    data = raw.read_bytes()
    raw.write_bytes(data[:-1] + bytes([data[-1] ^ 0xFF]))
    _, good, problems = load_verified(coord.session.root)
    assert not good and any("checksum" in p for p in problems)
    assert any("interrupted" in p for p in problems)
    print("abort + recovery OK")


def test_calibration_mismatch_refused():
    tmp = Path(tempfile.mkdtemp())
    coord, cam, _, _ = run(tmp, stop=500)
    session = coord.run()
    cam.close()
    m = json.loads((session.root / "manifest.json").read_text())
    m["references"]["camera_dark"]["settings"]["gain"] = 0
    (session.root / "manifest.json").write_text(json.dumps(m))
    try:
        export_envi(session.root, tmp / "cube")
        raise AssertionError("mismatched dark must not be applied")
    except ValueError as exc:
        assert "do not match" in str(exc)
    print("calibration mismatch OK")


def test_manifest_path_escape_rejected():
    tmp = Path(tempfile.mkdtemp())
    coord, cam, _, _ = run(tmp, use_camera=False, stop=500)
    session = coord.run()
    m = json.loads((session.root / "manifest.json").read_text())
    m["points"][0]["hdx"]["file"] = "../../etc/passwd"
    (session.root / "manifest.json").write_text(json.dumps(m))
    _, good, problems = load_verified(session.root)
    assert not good and any("leaves the session" in p for p in problems)
    print("path escape OK")


def test_abort_preserves_each_hdx_exposure():
    tmp = Path(tempfile.mkdtemp())
    coord, _, _, _ = run(tmp, use_camera=False, stop=500, measure_dark=False, averages=4)
    acquire = coord.hdx.acquire_raw
    captured = []
    def stop_after_one():
        wl, values = acquire()
        captured.append(values.copy())
        coord.abort()
        return wl, values
    coord.hdx.acquire_raw = stop_after_one
    session = coord.run()
    assert session.manifest['status'] == 'aborted' and len(captured) == 1
    point = session.manifest['points'][0]
    assert point['status'] == 'partial' and len(point['hdx_exposures']) == 1
    with np.load(session.root / point['hdx_exposures'][0]['file']) as z:
        assert np.array_equal(z['raw_scans'][0], captured[0])
    assert not load_verified(session.root)[1]
    print('HDX cancellation persistence OK')


def test_camera_failure_keeps_hdx_and_dark_cancel_keeps_reference():
    tmp = Path(tempfile.mkdtemp())
    coord, cam, _, _ = run(tmp, stop=500, measure_dark=False)
    def fail(path):
        raise CameraError('injected camera readout failure')
    cam.expose = fail
    try:
        coord.run()
        raise AssertionError('camera failure ignored')
    except CameraError:
        pass
    finally:
        cam.close()
    point = coord.session.manifest['points'][0]
    assert point['hdx']['n_scans'] == 2 and point['status'] == 'partial'
    assert (coord.session.root / point['hdx']['file']).is_file()
    tmp = Path(tempfile.mkdtemp())
    coord, _, _, _ = run(tmp, use_camera=False, stop=500)
    # Real-mode operator flow, but the underlying serial and spectrum objects stay simulated.
    class OperatorMono(type(coord.mono)):
        @property
        def is_simulated(self): return False
    class OperatorHDX(type(coord.hdx)):
        @property
        def is_simulated(self): return False
    coord.mono.__class__ = OperatorMono
    coord.hdx.__class__ = OperatorHDX
    answers = iter([True, False])
    coord.prompt = lambda _: next(answers)
    session = coord.run()
    assert session.manifest['status'] == 'aborted'
    assert 'hdx_dark' in session.manifest['references']
    assert (session.root / 'dark.npz').exists()
    print('camera failure and dark cancellation persistence OK')


def test_nonfinite_position_and_mixed_modes_rejected():
    for value in (float('nan'), float('inf'), 123):
        tmp = Path(tempfile.mkdtemp())
        coord, _, _, _ = run(tmp, use_camera=False, stop=500, measure_dark=False)
        coord.mono.goto = lambda *args: value
        try:
            coord.run()
            raise AssertionError('bad preposition accepted')
        except MonochromatorError:
            pass
        assert not coord.session.manifest['points']
    tmp = Path(tempfile.mkdtemp())
    coord, cam, _, _ = run(tmp, stop=500)
    cam.simulated = False  # still the simulated executable; only metadata is changed
    try:
        coord.run()
        raise AssertionError('mixed devices accepted')
    except ValueError as exc:
        assert 'simulation/hardware mode' in str(exc)
    finally:
        cam.close()
    assert coord.session is None
    print('invalid positions and mixed modes rejected OK')


def test_missing_reference_and_immutable_raw():
    from acquisition.session import save_spectra
    tmp = Path(tempfile.mkdtemp())
    coord, cam, _, _ = run(tmp, stop=500)
    s = coord.run(); cam.close()
    before = {p.name: p.read_bytes() for p in s.root.glob('*.np*')}
    export_envi(s.root, tmp/'cube')
    assert before == {p.name: p.read_bytes() for p in s.root.glob('*.np*')}
    try:
        save_spectra(s.root/'dark.npz', raw_scans=np.zeros((1,1)))
        raise AssertionError('raw overwrite accepted')
    except FileExistsError:
        pass
    m = json.loads((s.root/'manifest.json').read_text())
    del m['references']['camera_dark']
    (s.root/'manifest.json').write_text(json.dumps(m))
    _, good, problems = load_verified(s.root)
    assert not good and any('camera_dark' in p for p in problems)
    print('missing reference and raw immutability OK')


def test_white_reference_and_temperature():
    tmp = Path(tempfile.mkdtemp())
    roots = []
    for kind in ('sample','white'):
        parent=tmp/kind;parent.mkdir()
        coord, cam, _, _ = run(parent, stop=500, kind=kind,
                              camera=dict(CAMERA, exposure_us=100000))
        roots.append(coord.run().root);cam.close()
    sample, white = roots
    export_envi(sample,tmp/'cube',white_session=white)
    values=np.fromfile(tmp/'cube'/'cube.raw',dtype='<f4')
    assert .37 < np.mean(values) < .43
    info=json.loads((tmp/'cube'/'cube.json').read_text())
    assert info['units']=='relative reflectance' and info['white_manifest_sha256']
    h=read_envi_header(tmp/'cube'/'cube.hdr')
    assert h['units']=='relative reflectance' and h['white session']==white.name
    m=json.loads((sample/'manifest.json').read_text())
    m['points'][0]['camera']['temperature_c']=30
    (sample/'manifest.json').write_text(json.dumps(m))
    try:
        export_envi(sample,tmp/'cube')
        raise AssertionError('temperature mismatch ignored')
    except ValueError as exc:
        assert 'temperature' in str(exc)
    print('white correction and temperature matching OK')


def test_scan_excludes_concurrent_device_work():
    from devices.contracts import scan_access
    mono, hdx = devices()
    entered=threading.Event();done=threading.Event()
    def manual():
        entered.set();mono.get_position();done.set()
    with scan_access(mono,hdx):
        t=threading.Thread(target=manual);t.start();assert entered.wait(1)
        assert not done.wait(.1)
    t.join(2);assert done.is_set()
    held=threading.Event();release=threading.Event()
    def live():
        with hdx._lock:
            held.set();release.wait(2)
    t=threading.Thread(target=live);t.start();assert held.wait(1)
    try:
        try:
            with scan_access(mono,hdx):
                raise AssertionError('busy controller accepted')
        except RuntimeError:
            pass
    finally:
        release.set();t.join(2)
    print('scan ownership OK')


def test_alternate_spectrometer_and_recovery():
    from analysis.session_analysis import load_results
    from devices.contracts import driver_factory
    assert driver_factory('devices.ocean_hdx:OceanHDXController') is OceanHDXController
    tmp=Path(tempfile.mkdtemp())
    coord, _, _, _=run(tmp,use_camera=False,stop=500,measure_dark=False)
    class OtherSensor:
        model='Different spectrometer';serial_number='OTHER-17'
        def integration_time_micros(self,us): self.us=us
        def intensities(self,**kwargs):
            assert kwargs==dict(correct_dark_counts=False,correct_nonlinearity=False)
            return np.arange(17,dtype=float)
        def close(self): pass
    # Replace just the sensor, retaining the public controller contract and simulated mode.
    from devices.ocean_hdx import _SimulatedHDX
    class OtherSimSensor(OtherSensor, _SimulatedHDX):
        def __init__(self): pass
    coord.hdx._spec=OtherSimSensor()
    coord.hdx._wavelengths=np.linspace(480,520,17)
    coord.hdx.MIN_INT_MS=.1;coord.hdx.MAX_INT_MS=500;coord.hdx.max_intensity=4095
    coord.p['integration_ms']=.25
    s=coord.run()
    with np.load(s.root/s.manifest['points'][0]['hdx']['file']) as z:
        assert z['raw_scans'].shape==(2,17)
        assert float(z['integration_ms'])==.25
    m, rows, _, problems=load_results(s.root)
    assert len(rows)==1 and not problems
    assert m['devices']['spectrometer']['max_intensity']==4095
    print('alternate sensor dimensions/limits and recovery OK')


def test_process_crash_recovery_and_settle_abort():
    import subprocess
    tmp=Path(tempfile.mkdtemp())
    script='''import os,sys
from pathlib import Path
sys.path.insert(0,'tests')
from test_scan import run
c,_,_,_=run(Path(sys.argv[1]),use_camera=False,measure_dark=False)
c.on_point=lambda *args:os._exit(23)
c.run()
'''
    process=subprocess.run([sys.executable,'-c',script,str(tmp)],cwd=BASE)
    assert process.returncode==23
    m,good,issues=load_verified(tmp/'session')
    assert m['status']=='running' and len(good)==1 and any('interrupted' in p for p in issues)
    tmp=Path(tempfile.mkdtemp())
    coord,_,_,_=run(tmp,use_camera=False,measure_dark=False,settle_s=30)
    t=threading.Thread(target=coord.run);t.start()
    end=time.monotonic()+5
    while coord.state!=State.SETTLING and time.monotonic()<end:time.sleep(.01)
    assert coord.state==State.SETTLING
    start=time.monotonic();coord.abort();t.join(2)
    assert not t.is_alive() and time.monotonic()-start<2
    assert coord.session.manifest['status']=='aborted'
    print('actual process-crash recovery and settle cancellation OK')


def test_white_mismatch_and_missing_wavelength_rejected():
    tmp=Path(tempfile.mkdtemp());roots=[]
    for kind in ('sample','white'):
        parent=tmp/kind;parent.mkdir()
        c,cam,_,_=run(parent,stop=500,kind=kind)
        roots.append(c.run().root);cam.close()
    sample,white=roots
    path=white/'manifest.json';original=json.loads(path.read_text())
    import copy
    for change in ('gain','wavelength','identity'):
        m=copy.deepcopy(original)
        if change=='gain':m['camera_settings']['gain']+=1
        if change=='wavelength':m['points'][0]['target_nm']=700
        if change=='identity':m['devices']['camera']['serial']='another-device'
        path.write_text(json.dumps(m))
        try:
            export_envi(sample,tmp/'cube',white_session=white)
            raise AssertionError('white mismatch accepted: '+change)
        except ValueError:
            pass
    from acquisition.session import file_record
    m=original
    frame=white/m['points'][0]['camera']['file']
    pixels=np.load(frame);pixels[0,0]=65532
    np.save(frame,pixels)  # deliberately saturated temporary test fixture
    m['points'][0]['camera'].update(file_record(white,frame.name))
    path.write_text(json.dumps(m))
    try:
        export_envi(sample,tmp/'saturated',white_session=white)
        raise AssertionError('14-bit RAW16 saturation was missed')
    except ValueError as exc:
        assert 'saturated' in str(exc)
    print('white settings, identity, wavelength and saturation rejection OK')


def test_spectrometer_white_export():
    from analysis.white_export import export_white_spectra
    tmp=Path(tempfile.mkdtemp()); roots=[]
    for kind in ('sample','white'):
        parent=tmp/kind;parent.mkdir()
        c,_,_,_=run(parent,use_camera=False,stop=500,kind=kind,integration_ms=100)
        roots.append(c.run().root)
    out=export_white_spectra(roots[0],roots[1],tmp/'normalized')
    result=json.loads((out/'normalization.json').read_text())
    with np.load(out/result['spectra'][0]['file']) as z:
        peak=np.argmin(abs(z['wavelength_nm']-500))
        assert .8 < z['relative_signal'][peak] < 1.2
    mpath=roots[1]/'manifest.json'
    m=json.loads(mpath.read_text());m['devices']['spectrometer']['info']='wrong instrument'
    mpath.write_text(json.dumps(m))
    try:
        export_white_spectra(roots[0],roots[1],tmp/'bad')
        raise AssertionError('wrong white spectrometer accepted')
    except ValueError as exc:
        assert 'identity' in str(exc)
    assert result['spectra'][0]['sample_saturated_pixels']==0
    m['devices']['spectrometer']['info']=json.loads((roots[0]/'manifest.json').read_text())['devices']['spectrometer']['info']
    mpath.write_text(json.dumps(m))
    spath=roots[0]/'manifest.json'
    sm=json.loads(spath.read_text());sm['devices']['spectrometer']['max_intensity']=1  # every sample pixel clipped
    spath.write_text(json.dumps(sm))
    out=export_white_spectra(roots[0],roots[1],tmp/'clipped')
    rec=json.loads((out/'normalization.json').read_text())['spectra'][0]
    with np.load(out/rec['file']) as z:
        assert np.isnan(z['relative_signal']).all() and rec['sample_saturated_pixels']==z['relative_signal'].size
    print('spectrometer white normalization OK')


class FakeRealCamera:
    """Hardware-mode camera stand-in (no SDK, no USB): writes RAW16 .npy like asi_camd."""
    simulated = False
    info = {"model": "fake", "serial": "FAKE1", "sdk": "none", "max_intensity": 65532}
    settings = None

    def configure(self, exposure_us, gain, offset, binning=1, roi=(0, 0, 0, 0)):
        self.settings = {"exposure_us": exposure_us, "gain": gain, "offset": offset, "bin": binning,
                         "roi": [0, 0, 16, 8], "format": "RAW16", "temperature_c": None}
        return self.settings

    def expose(self, path):
        with open(path, "xb") as f:
            np.save(f, np.full((8, 16), 1000, dtype="<u2"))
        return {"width": 16, "height": 8, "exposure_us": self.settings["exposure_us"],
                "temperature_c": None, "dropped_frames": 0}

    def abort(self):
        pass

    def close(self):
        pass


def camera_params(**over):
    return params(hdx=False, averages=None, integration_ms=None, dark_averages=None, **over)


def test_camera_only_scan_without_hdx():
    """Primary workflow: camera + monochromator, no spectrometer object at all."""
    for stop, backward, n, bands in ((550, False, 1, 1), (520, True, 5, 3)):
        tmp = Path(tempfile.mkdtemp())
        mono = MonochromatorController(SimulationState())
        mono.connect("SIMULATED")
        cam = ASICameraClient(simulate=True, log_path=tmp / "camera.log")
        seen = []
        try:
            coord = ScanCoordinator(mono, None, camera_params(start=550 if n == 1 else 500, stop=stop, backward=backward),
                                    tmp / "session", cam, on_point=lambda pt, wl, raw: seen.append((wl, raw)))
            session = coord.run()
        finally:
            cam.close()
        m = session.manifest
        assert m["status"] == "complete" and m["channels"] == ["camera"], m["status"]
        assert "spectrometer" not in m["devices"] and set(m["references"]) == {"camera_dark"}
        assert m["parameters"]["dark"] == "camera dark measured before scan" and "dark_exposures" not in m
        assert len(seen) == n and all(wl is None and raw == [] for wl, raw in seen)
        for pt in m["points"]:
            assert "hdx" not in pt and "hdx_exposures" not in pt
            assert pt["camera"]["dtype"] == "uint16" and pt["camera"]["shape"] == [32, 64]
        assert not list(session.root.glob("*.npz"))  # no HDX files, no invented spectra
        _, good, problems = load_verified(session.root)
        assert len(good) == n and not problems, problems
        hdr = export_envi(session.root, tmp / "envi")
        assert f"bands = {bands}" in hdr.read_text()
        h = read_envi_header(hdr)
        assert len(h["wavelength"]) == len(h["band names"]) == len(h["reported wavelength"]) == bands
    print("camera-only scans without HDX (1 point, 500-520 fwd+bwd) and ENVI OK")


def test_camera_only_real_mode_dark_prompts():
    """Hardware-mode flow with fakes: physical dark confirmation stays, no HDX dark is requested."""
    class OperatorMono(MonochromatorController):
        @property
        def is_simulated(self): return False
    for answers, status in (([True, True], "complete"), ([False], "aborted")):
        tmp = Path(tempfile.mkdtemp())
        mono = OperatorMono(SimulationState())
        mono.connect("SIMULATED")
        prompts, replies = [], iter(answers)
        coord = ScanCoordinator(mono, None, camera_params(stop=510), tmp / "session", FakeRealCamera(),
                                prompt=lambda text: (prompts.append(text), next(replies))[1])
        session = coord.run()
        m = session.manifest
        assert m["status"] == status and len(prompts) == len(answers)
        assert "block the light" in prompts[0] and not any("HDX" in t or "spectrometer" in t for t in prompts)
        assert "hdx_dark" not in m["references"] and not (session.root / "dark.npz").exists()
        if status == "complete":
            assert "camera_dark" in m["references"] and len(m["points"]) == 2
        else:
            assert not m["points"] and not (session.root / "camera_dark.npy").exists()
    tmp = Path(tempfile.mkdtemp())
    mono = MonochromatorController(SimulationState())
    mono.connect("SIMULATED")
    try:  # simulated monochromator with a hardware camera: refused before any session exists
        ScanCoordinator(mono, None, camera_params(stop=500), tmp / "s", FakeRealCamera()).run()
        raise AssertionError("mixed modes accepted")
    except ValueError as exc:
        assert "simulation/hardware mode" in str(exc) and not (tmp / "s").exists()
    try:
        ScanCoordinator(mono, None, camera_params(stop=500), tmp / "s2", None).run()
        raise AssertionError("scan without channels accepted")
    except ValueError as exc:
        assert "Select the camera" in str(exc)
    print("camera-only real-mode dark prompts and channel checks OK")


def test_nm_scale_converts_commands_and_positions():
    st = SimulationState()
    mono = MonochromatorController(st)
    mono.connect("SIMULATED")
    assert mono.nm_scale == 1.0
    mono.nm_scale = 0.9882
    sent = []
    mono.traffic_callback = lambda d, t: sent.append(t) if d == ">" else None
    assert abs(mono.set_position(397.6) - 397.6) < 0.01
    assert abs(mono.goto(800) - 800) < 0.01
    assert abs(st.wavelength_nm - 800 / 0.9882) < 0.01  # firmware got the scaled target
    mono.send_raw("goto:500")
    assert abs(mono.position_nm - 500) < 0.01
    assert sent == ["SET:402.348", "GOTO:809.553", "GOTO:505.97"], sent


def _dark_fixture(tmp, **sample_over):
    """Sample run without own dark in tmp/runs plus an exposure-2x Take Dark (never usable) next to it."""
    from acquisition.camera_measurement import record_camera_frame
    runs = tmp / "runs"
    runs.mkdir()
    mono = MonochromatorController(SimulationState())
    mono.connect("SIMULATED")
    cam = ASICameraClient(simulate=True, log_path=tmp / "camera.log")
    try:
        sample = ScanCoordinator(mono, None, camera_params(stop=520, step=10, measure_dark=False, **sample_over),
                                 runs / "sample", cam).run().root
        cam.configure(CAMERA["exposure_us"], CAMERA["gain"], CAMERA["offset"], CAMERA["bin"], CAMERA["roi"])
        dark = record_camera_frame(cam, tmp / "camera_dark_1", "camera_dark").root
        cam.configure(CAMERA["exposure_us"] * 2, CAMERA["gain"], CAMERA["offset"], CAMERA["bin"], CAMERA["roi"])
        other = record_camera_frame(cam, tmp / "camera_dark_2", "camera_dark").root
    finally:
        cam.close()
    return sample, dark, other


def test_envi_no_dark_raw():
    """Without any candidate dark the export is raw counts."""
    tmp = Path(tempfile.mkdtemp())
    sample, _, other = _dark_fixture(tmp)
    hdr = export_envi(sample, tmp / "raw")
    h = read_envi_header(hdr)
    assert h["dark subtracted"] == "false" and h["dark source"] == "none"
    info = json.loads((hdr.parent / "cube.json").read_text())
    assert all(b["dark"] is None for b in info["bands"])
    for bad, why in ((other, "settings"), (sample, "camera dark")):  # an unusable explicit dark is an error
        try:
            export_envi(sample, tmp / f"bad_{bad.name}", dark_session=bad)
            raise AssertionError("mismatched dark accepted: " + bad.name)
        except ValueError as exc:
            assert why in str(exc), exc
    print("ENVI without a candidate dark: raw counts OK")


def test_envi_per_band_dark():
    """A camera_dark run next to the run (and the explicit one) rescues every band of a run without own dark."""
    tmp = Path(tempfile.mkdtemp())
    sample, dark, _ = _dark_fixture(tmp)
    folder = tmp / "folder"
    folder.mkdir()
    shutil.copytree(sample, folder / "sample")  # dark found in a dedicated parent folder
    shutil.copytree(dark, folder / dark.name)
    for hdr, name in ((export_envi(folder / "sample", tmp / "a"), dark.name),
                      (export_envi(sample, tmp / "b", dark_session=dark), dark.name)):
        h, info = read_envi_header(hdr), json.loads((hdr.parent / "cube.json").read_text())
        assert h["dark subtracted"] == "true" and h["dark source"] == [name] * 3, h["dark source"]
        assert all(b["dark"]["kind"] == "separate run" and b["dark"]["manifest"]["sha256"] for b in info["bands"])
        dark_frame = np.load(dark / "frame_0000.npy").astype(np.float32)
        cube = np.fromfile(hdr.parent / "cube.raw", dtype="<f4").reshape(-1, *dark_frame.shape)
        _, points, _ = load_verified(sample)
        first = np.load(sample / sorted(points, key=lambda p: p["target_nm"])[0]["camera"]["file"])
        assert np.array_equal(cube[0], first.astype(np.float32) - dark_frame)
    try:  # output inside a dark session that was used
        export_envi(sample, dark / "out", dark_session=dark)
        raise AssertionError("export inside the dark run accepted")
    except ValueError as exc:
        assert "outside" in str(exc)
    print("ENVI per-band dark from folder/explicit dark runs OK")


def test_envi_refuses_unmatched_bands():
    """One band's dark fits, two do not: refuse, name both bands, write nothing."""
    tmp = Path(tempfile.mkdtemp())
    sample, dark, _ = _dark_fixture(tmp)
    m = json.loads((sample / "manifest.json").read_text())
    good = min(p["target_nm"] for p in m["points"])
    for p in m["points"]:
        p["camera"]["temperature_c"] = 20.0 if p["target_nm"] == good else 40.0
    (sample / "manifest.json").write_text(json.dumps(m))
    dm = json.loads((dark / "manifest.json").read_text())
    dm["points"][0]["camera"]["temperature_c"] = 20.0
    (dark / "manifest.json").write_text(json.dumps(dm))
    try:
        export_envi(sample, tmp / "out", dark_session=dark)
        raise AssertionError("unmatched bands accepted")
    except ValueError as exc:
        bad = sorted(p["target_nm"] for p in m["points"] if p["target_nm"] != good)
        assert all(f"{nm:g} nm (40 °C)" in str(exc) for nm in bad) and f"{good:g} nm" not in str(exc), exc
    assert not (tmp / "out" / "cube.raw").exists() and not (tmp / "out" / "cube.hdr").exists()
    print("ENVI refuses unmatched bands and writes nothing OK")


def test_camera_repeat_frames_and_sample():
    """3 frames per point (and dark): each its own verified raw file; readers use their mean."""
    from analysis import roi_analysis as ra
    from analysis.session_analysis import camera_row
    tmp = Path(tempfile.mkdtemp())
    mono = MonochromatorController(SimulationState())
    mono.connect("SIMULATED")
    cam = ASICameraClient(simulate=True, log_path=tmp / "camera.log")
    try:
        root = ScanCoordinator(mono, None, camera_params(stop=510, camera_frames=3, sample="lamel+bant",
                                                         note="test note"), tmp / "session", cam).run().root
        single = ScanCoordinator(mono, None, camera_params(stop=500), tmp / "single", cam).run().root
        try:
            ScanCoordinator(mono, None, camera_params(camera_frames=21), tmp / "bad", cam).run()
            raise AssertionError("21 frames per point accepted")
        except ValueError as exc:
            assert "1-20" in str(exc), exc
    finally:
        cam.close()
    m, good, problems = load_verified(root)
    assert m["status"] == "complete" and len(good) == 2 and not problems, problems
    assert (m["sample"], m["note"]) == ("lamel+bant", "test note") and "sample" not in m["parameters"]
    assert m["parameters"]["camera_frames"] == 3
    dark_ref = m["references"]["camera_dark"]
    assert [r["file"] for r in dark_ref["frames"]] == [f"camera_dark_{j:04d}.npy" for j in range(3)]
    assert dark_ref["file"] == dark_ref["frames"][0]["file"] and dark_ref["settings"]
    load = lambda recs: np.stack([np.load(root / r["file"]) for r in recs])
    dark = load(dark_ref["frames"]).mean(axis=0)
    for pt in good:
        recs = pt["camera"]["frames"]
        assert len(recs) == 3 and len({r["sha256"] for r in recs}) == 3 and pt["camera"]["file"] == recs[0]["file"]
        assert all(r["file"].endswith(f"_frame{j:04d}.npy") for j, r in enumerate(recs))
        assert abs(camera_row(root, pt)["camera_mean_counts"] - load(recs).mean()) < 1e-9
    # ROI analysis and ENVI: mean of the frames minus mean of the dark frames
    run = ra.load_camera_run(root)
    box = (0, 0, 64, 32)
    rows = ra.analyze(run, (box, (10, 10, 20, 20)))
    hdr = export_envi(root, tmp / "envi")
    cube = np.fromfile(hdr.parent / "cube.raw", dtype="<f4").reshape(2, 32, 64)
    for i, (pt, row) in enumerate(zip(sorted(good, key=lambda p: p["target_nm"]), rows)):
        mean = load(pt["camera"]["frames"]).mean(axis=0)
        assert abs(row["a_mean"] - (mean - dark).mean()) < 1e-9, (row["a_mean"], (mean - dark).mean())
        assert np.allclose(cube[i], mean - dark, atol=1e-3)
    h, info = read_envi_header(hdr), json.loads((hdr.parent / "cube.json").read_text())
    assert h["camera frames per point"] == "3" and info["camera_frames_per_point"] == 3
    assert len(info["bands"][0]["frames"]) == 3
    assert {r["sample"] for r in ra.list_runs(tmp) if r["name"] == "session"} == {"lamel+bant"}
    # a tampered repeat invalidates its point (and only its point)
    bad = good[0]["camera"]["frames"][2]["file"]
    data = np.load(root / bad)
    data[0, 0] ^= 1
    (root / bad).unlink()
    np.save(root / bad, data)
    _, still, problems = load_verified(root)
    assert len(still) == 1 and any(bad in p for p in problems), problems
    # single-frame runs keep the original manifest shape: no "frames" list, same file names
    sm, sgood, sproblems = load_verified(single)
    assert not sproblems and "frames" not in sgood[0]["camera"] and "frames" not in sm["references"]["camera_dark"]
    assert sgood[0]["camera"]["file"] == "0000_forward_500nm.npy" and sm["sample"] == "" and sm["note"] == ""
    assert read_envi_header(export_envi(single, tmp / "envi1"))["camera frames per point"] == "1"
    print("camera repeat frames (3 per point + dark), means, ENVI, tamper check and sample/note OK")


def test_peak_search_window_and_saturated_summary():
    import pandas as pd
    from analysis.spectral_analysis import analyze_spectrum, summarize
    wl = np.linspace(400, 800, 2001)
    noise = np.random.default_rng(1).normal(0, 5, wl.size)
    line = lambda c: 100 + noise + 10000 * np.exp(-0.5 * ((wl - c) / 1.5) ** 2)
    assert abs(analyze_spectrum(wl, line(600), 600).error_nm) < 0.2
    off = analyze_spectrum(wl, line(635), 600)  # line 35 nm away: only its tail is in the window
    assert np.isnan(off.measured_peak) and np.isnan(off.error_nm), off
    outside = analyze_spectrum(wl, line(600), 900)  # target outside the spectrometer range
    assert np.isnan(outside.measured_peak) and np.isnan(outside.fwhm_nm), outside
    df = pd.DataFrame({"direction": ["forward"] * 3, "set_wavelength": [500, 600, 700],
                       "error_nm": [0.1, -0.1, 5.0], "fwhm_nm": [2.0, 2.0, 9.0], "snr": [50, 50, 50],
                       "measured_peak": [500.1, 599.9, 705.0], "saturated_pixels": [0, 0, 12]})
    s = summarize(df)
    assert s["n_points"] == 3 and s["n_saturated"] == 1
    assert abs(s["max_abs_error_nm"] - 0.1) < 1e-12 and s["max_fwhm_nm"] == 2.0, s
    print("peak search window edge, out-of-range target and saturated summary OK")


def test_abort_outside_exposure_keeps_camera_process():
    """Abort while moving/settling: the idle camera process is not killed (only an exposure is)."""
    tmp = Path(tempfile.mkdtemp())
    coord, cam, states, _ = run(tmp, use_camera=True, measure_dark=False, settle_s=30)
    t = threading.Thread(target=coord.run)
    t.start()
    end = time.monotonic() + 10
    while coord.state != State.SETTLING and time.monotonic() < end:
        time.sleep(0.01)
    assert coord.state == State.SETTLING
    coord.abort()
    t.join(5)
    try:
        assert not t.is_alive() and states[-1] == State.ABORTED
        assert coord.session.manifest["status"] == "aborted" and coord.session.manifest["error"] is None
        assert cam.is_running, "abort outside an exposure must not end the camera process"
        cam.configure(**{"exposure_us": 1000, "gain": 0, "offset": 0, "binning": 4})  # still usable
    finally:
        cam.close()
    print("abort during settle keeps the camera process OK")


def test_abort_classification_and_session_create_failure():
    """After Abort any error ends the run as aborted (error kept); a session that cannot be
    created ends in FAILED, not PREPARING."""
    tmp = Path(tempfile.mkdtemp())
    coord, _, states, _ = run(tmp, use_camera=False, measure_dark=False)
    goto = coord.mono.goto
    def timeout_after_abort(target, timeout):
        if coord.session.manifest["points"]:
            coord.abort()
            raise MonochromatorError("injected timeout while stopping")
        return goto(target, timeout)
    coord.mono.goto = timeout_after_abort
    session = coord.run()
    assert session.manifest["status"] == "aborted" and states[-1] == State.ABORTED
    assert session.manifest["error"] == "injected timeout while stopping"
    coord, _, states, _ = run(tmp, use_camera=False)  # tmp/session already holds a session
    try:
        coord.run()
        raise AssertionError("existing session overwritten")
    except FileExistsError:
        pass
    assert coord.state == State.FAILED and states[-1] == State.FAILED
    print("abort classification and session-create failure OK")


def test_compact_manifest_and_frame_settings_not_repeated():
    tmp = Path(tempfile.mkdtemp())
    coord, cam, _, _ = run(tmp, stop=510, camera_frames=2)
    try:
        session = coord.run()
    finally:
        cam.close()
    text = (session.root / "manifest.json").read_text()
    assert "\n" not in text  # no indent
    m = json.loads(text)
    frames = [f for pt in m["points"] for f in pt["camera"]["frames"]]
    frames += m["references"]["camera_dark"]["frames"]
    assert frames and all("settings" not in f for f in frames)
    assert m["references"]["camera_dark"]["settings"] == m["camera_settings"]  # dark keeps its own
    assert isinstance(m["software"]["dirty"], (bool, type(None)))
    # a frame whose settings differ from the session is still recorded with them
    coord, cam, _, _ = run(Path(tempfile.mkdtemp()), stop=500)
    expose = cam.expose
    cam.expose = lambda path: {**expose(path), "settings": {**cam.settings, "gain": 1}}
    try:
        m = coord.run().manifest
    finally:
        cam.close()
    assert m["points"][0]["camera"]["settings"]["gain"] == 1
    print("compact manifest without repeated frame settings OK")


def test_scan_rejects_nonfinite_hdx_counts():
    tmp = Path(tempfile.mkdtemp())
    coord, _, _, _ = run(tmp, use_camera=False, stop=500, measure_dark=False)
    acquire = coord.hdx.acquire_raw
    def nan_counts():
        wl, values = acquire()
        values = values.astype(float)
        values[3] = np.nan
        return wl, values
    coord.hdx.acquire_raw = nan_counts
    try:
        coord.run()
        raise AssertionError("NaN counts recorded as raw data")
    except ValueError as exc:
        assert "invalid axis or intensity" in str(exc)
    assert coord.session.manifest["status"] == "failed"
    assert not list(coord.session.root.glob("*_exposure*.npz"))
    print("scan rejects non-finite HDX counts OK")


def test_verified_cache_and_recorded_frame_mean():
    import acquisition.session as session_mod
    from analysis.session_analysis import camera_row
    tmp = Path(tempfile.mkdtemp())
    coord, cam, _, _ = run(tmp, use_camera=True, stop=510)
    try:
        session = coord.run()
    finally:
        cam.close()
    root = session.root
    hashed = []
    original = session_mod.file_record
    session_mod.file_record = lambda r, rel: hashed.append(rel) or original(r, rel)
    try:
        m, good, problems = load_verified(root)
        assert hashed and not problems
        hashed.clear()
        problems.append("caller note")  # callers may change their copy
        m2, good2, problems2 = load_verified(root)
        assert not hashed and not problems2 and m2 == m and good2 == good
        load_verified(root, use_cache=False)
        assert hashed  # full re-hash on request
        hashed.clear()
        raw = root / good[0]["camera"]["file"]
        data = raw.read_bytes()
        raw.write_bytes(data[:-1] + bytes([data[-1] ^ 0xFF]))
        _, good3, problems3 = load_verified(root)
        assert hashed and any("checksum" in p for p in problems3) and len(good3) == len(good) - 1
    finally:
        session_mod.file_record = original
    pt = good[1]
    rec = pt["camera"]
    actual = float(np.load(root / rec["file"]).mean(dtype=np.float64))
    assert rec["mean_counts"] == actual and camera_row(root, pt)["camera_mean_counts"] == actual
    legacy = {**pt, "camera": {k: v for k, v in rec.items() if k != "mean_counts"}}
    assert camera_row(root, legacy)["camera_mean_counts"] == actual  # older runs: read the frame
    print("verification cache and recorded frame mean OK")


def test_validate_params_single_source():
    """GUI, worker and coordinator share these checks; titles are the GUI warning titles."""
    validate_params(params(), ["camera", "hdx"], {True})
    for p, channels, modes, title, text in (
            (params(), [], {True}, "No channel", "Select the camera"),
            (params(stop=490), ["hdx"], {True}, "Invalid range", "greater than or equal"),
            (params(), ["camera", "hdx"], {True, False}, "Device mode mismatch", "simulation/hardware mode"),
            (camera_params(camera_frames=21), ["camera"], {True}, "Invalid camera frames", "1-20"),
            (camera_params(camera_frames=1.5), ["camera"], {True}, "Invalid camera frames", "1-20"),
            (params(kind="white", measure_dark=False), ["hdx"], {True}, "Dark required", "fresh dark")):
        try:
            validate_params(p, channels, modes)
            raise AssertionError(f"accepted: {title}")
        except ValueError as exc:
            assert exc.title == title and text in str(exc), (title, exc)
    validate_params(params(camera_frames=99), ["hdx"], {False})  # frames ignored without camera
    print("validate_params single source OK")


def test_peak_not_biased_by_median_tie():
    from analysis.spectral_analysis import analyze_spectrum
    wl = np.arange(400, 700, 0.5)
    for c in (549.9, 549.95, 550.2):
        r = analyze_spectrum(wl, 100 + 1000 * np.exp(-0.5 * ((wl - c) / 2) ** 2), 550)
        assert abs(r.measured_peak - c) < 0.02 and r.peak_intensity > 990, (c, r)
    print("peak sample refinement OK")


def test_failed_move_clears_position():
    mono = MonochromatorController(SimulationState())
    mono.connect("SIMULATED")
    mono.goto(500)
    try:
        mono.goto(5000)  # simulator replies ERROR:OUT_OF_RANGE
        raise AssertionError("expected error")
    except MonochromatorError:
        pass
    assert mono.position_nm is None
    print("failed move clears position OK")


def test_camera_dark_keeps_its_own_settings():
    tmp = Path(tempfile.mkdtemp())
    coord, cam, states, points = run(tmp, measure_dark=True)
    try:
        coord.run()
        refs = coord.session.manifest["references"]
        assert refs["camera_dark"]["settings"] == coord.session.manifest["camera_settings"]  # normal path
        del refs["camera_dark"]
        coord._camera_dark = {"file": "x.npy", "settings": {"exposure_us": 1}}  # dark taken with other settings
        coord._record_references()
        assert coord.session.manifest["references"]["camera_dark"]["settings"] == {"exposure_us": 1}
    finally:
        cam.close()
    print("camera dark settings kept OK")


def test_failed_config_clears_camera_settings():
    tmp = Path(tempfile.mkdtemp())
    cam = ASICameraClient(simulate=True, log_path=tmp / "camera.log")
    try:
        cam.configure(CAMERA["exposure_us"], CAMERA["gain"], CAMERA["offset"], CAMERA["bin"], CAMERA["roi"])
        assert cam.settings is not None
        try:
            cam.configure(2000, 100, 50, 1, (0, 0, 999999, 999999))
        except CameraError:
            pass
        assert cam.settings is None
        try:
            cam.expose(tmp / "f.npy")
            raise AssertionError("expose must refuse after a failed CONFIG")
        except CameraError:
            pass
    finally:
        cam.close()
    print("failed CONFIG clears settings OK")

class StubCooledCamera:
    simulated = False

    def __init__(self, temps, cooler_on=1, on_poll=None):
        self.temps, self.calls, self.on_poll = iter(temps), 0, on_poll
        self.settings = {"controls": {"cooler_on": {"value": cooler_on}, "target_temp_c": {"value": 0}}}

    def set_cooler(self, on, target_c):
        self.calls += 1
        if self.on_poll:
            self.on_poll(self.calls)
        return {"temperature_c": next(self.temps)}


def settle(cam):
    coord = ScanCoordinator(None, None, {}, Path("."), camera=cam)
    now = [0.0]
    def sleep(s):
        now[0] += s
    return coord, lambda: coord._settle_temperature(sleep=sleep, clock=lambda: now[0])


def test_settle_waits_until_stable():
    def temps():
        yield from (8, 6, 4, 2, 0.5)
        while True:
            yield 0.1
    _, go = settle(StubCooledCamera(temps()))
    r = go()
    assert r["start_c"] == 8 and abs(r["end_c"] - 0.1) < 1e-9 and r["target_c"] == 0 and r["duration_s"] >= 60, r
    print("settle waits until stable OK")


def test_settle_timeout():
    _, go = settle(StubCooledCamera(20 - 0.5 * i for i in range(10000)))
    try:
        go()
        raise AssertionError("must time out")
    except RuntimeError as e:
        assert "20 min" in str(e) and "target 0" in str(e) and "last" in str(e), e
    print("settle timeout OK")


def test_settle_abort():
    cam = StubCooledCamera(range(100, 0, -1))
    coord, go = settle(cam)
    cam.on_poll = lambda n: setattr(coord, "_abort", n >= 3)
    try:
        go()
        raise AssertionError("must abort")
    except ScanAborted:
        assert cam.calls == 3
    print("settle abort OK")


def test_settle_skipped_cooler_off():
    cam = StubCooledCamera([], cooler_on=0)
    _, go = settle(cam)
    assert go() is None and cam.calls == 0
    print("settle skipped OK")


def test_settle_no_target():
    cam = StubCooledCamera([1])
    cam.settings["controls"]["target_temp_c"] = {"value": None}
    _, go = settle(cam)
    try:
        go()
        raise AssertionError("must refuse")
    except RuntimeError as e:
        assert "no target temperature" in str(e), e
    assert cam.calls == 0
    print("settle no target OK")


def test_settle_unreadable_temperature():
    _, go = settle(StubCooledCamera([5, None]))
    try:
        go()
        raise AssertionError("must refuse")
    except RuntimeError as e:
        assert "unreadable" in str(e), e
    print("settle unreadable OK")


def test_run_refreshes_camera_settings_after_settle():
    tmp = Path(tempfile.mkdtemp())
    coord, cam, _, points = run(tmp, use_camera=True, measure_dark=False)

    before = []

    def fake_settle():
        before.append(dict(coord.session.manifest["camera_settings"]))
        cam.settings["temperature_c"] = 3.5  # what the COOLER replies merge into camera.settings
        return {"start_c": 8, "end_c": 3.5, "target_c": 0, "duration_s": 61.0}
    coord._settle_temperature = fake_settle
    session = coord.run()
    cam.close()
    m = session.manifest
    assert m["temperature_settle"]["end_c"] == 3.5
    assert m["camera_settings"]["temperature_c"] == 3.5 and before[0]["temperature_c"] != 3.5
    for pt in m["points"]:
        assert "settings" not in pt["camera"], pt["camera"].keys()
    print("run refreshes camera settings after settle OK")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ALL SCAN TESTS PASSED")
