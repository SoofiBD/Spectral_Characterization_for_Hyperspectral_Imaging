# Validation and operational limits

## Automated checks (no hardware)

```sh
.venv/bin/python tests/test_scan.py
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_scan_preflight.py
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_hdx_recording.py
.venv/bin/python tests/test_hdx_usb.py
.venv/bin/python tests/test_archive.py
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_simulation.py
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_gui_safety.py
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_camera.py
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_camera_review.py
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_ui_workflow.py
.venv/bin/python tests/test_camd.py
```

`test_camd.py` compiles the production C++ daemon and camera wrapper with a **test-only SDK**.
It never links the vendor binary or accesses USB. It checks exact uint16 pixels, no overwrite,
SDK stop on cancellation and forced termination of a stuck SDK call. A C++17 compiler is needed.
The GUI tests use temporary folders and simulated devices only. `qt_bootstrap.py` works around
macOS Finder-hidden Qt plugins by copying plugin bytes to a process-local temporary directory.

The scan tests include actual child-process interruption, corrupt/missing references, partial
HDX data, settle cancellation, exclusive controller access, temperature mismatch, white reference
identity/settings/wavelength matching, and a spectrometer with a different pixel count/range.
`test_camera.py` covers the camera-first workflow with the simulated camera process: standalone
live view and raw-frame recording, settings changes during live view, non-blocking stop, preview/scan
camera handover (no overlapping commands), camera + simulated Arduino scans without any HDX connection
(one point and 500-520 nm), HDX + camera together, ENVI export and reopening, abort, simulated device
loss and closing during a long exposure.
These do not prove mechanical timing, USB stability or optical calibration on physical devices.

## Storage and recovery

Use a local filesystem supporting atomic rename and hard links (APFS, ext4, NTFS). Network mounts,
FAT/exFAT and sudden power loss have not been validated. Raw publication fails rather than replacing
an existing file. Version 3 manifests retain per-exposure records and partial points; version 2
manifests remain readable. After a crash, open the run using **Open Run…**. Complete verified
points are reanalyzed; partial points and unrecorded files are listed separately and retained.
No motor movement, automatic resume, raw rewrite or automatic trust of orphan files occurs.
CSV/PDF/ENVI exports are derived artifacts. Keep them outside the source run when recovering data.

## Archiving finished runs (lossless)

Scans write one uncompressed file per exposure; this is fastest and safest during acquisition.
A finished run can then be packed into one compressed file:

```sh
.venv/bin/python -m acquisition.archive data/run_<timestamp>                    # keep the originals
.venv/bin/python -m acquisition.archive data/run_<timestamp> --remove-originals  # free the space
```

Every file recorded in `manifest.json` is copied into `<run>/archive.h5` (HDF5, gzip + byte shuffle,
camera frames in 512×512 tiles; readable by h5py, MATLAB, IDL and other HDF5 tools; the manifest is
embedded too). The archive is read back and every array is compared with its original (type, shape,
every value) before anything is removed; `manifest.json` is not changed. `archive.json` records the
archive's SHA-256 and the manifest entries it holds. Only finished runs that verify completely are
archived. Open Run, ROI review, ENVI, white spectra and HDX dark loading read archived runs exactly
like unarchived ones (`tests/test_archive.py` compares every result before and after archiving).
A changed or damaged archive fails verification and none of its points are analysed.
Keep backups of the archive like any raw data; derived exports can always be regenerated from it.

## Dark and white references

Take dark frames with **all optical inputs physically blocked**. ASI533 has no mechanical shutter.
The camera dark uses the actual ROI/exposure/gain/offset/bin/format. Export rejects mismatched
settings, array shape, exposure or temperature difference above the selected limit. The default
2 °C tolerance is an editable software policy, not a validated sensor noise specification.
If temperature telemetry is unavailable for either frame, temperature matching cannot be checked;
null telemetry remains in the manifest. With the cooler on, a scan waits before the dark and first point
until all sensor readings of the last 60 s are within 0.3 °C (20 min timeout fails the scan; result in
`temperature_settle`). These thresholds are software policy, not validated.
A camera dark is optional during a scan. The ROI review and the ENVI export choose a dark per frame
(per band) among the run's own dark and verified `camera_dark` runs in the same `data/` folder (for example
Camera tab → Take Dark recorded later). A dark is used only when camera identity, settings, exposure and
frame shape match and the temperature difference is within the limit; the nearest temperature wins.
Frames without a matching dark are shown as raw counts in the review, but their means,
uncertainties and ratios are NaN (flag `no_matching_dark` in ROI results) and they are left out of
curves; pixel and saturation counts stay. The ENVI export is refused if any band lacks a matching dark
while dark candidates exist; with no dark at all it holds raw counts (camera offset and dark current included; `dark source = none` in the
header). White correction is refused without darks.

For camera white correction, acquire a separate scan with **This scan measures a white reference**
selected, dark measurement enabled, and a uniform white standard in the same measurement geometry.
Select that run for the sample's ENVI export. Both runs must have matching camera identity, settings,
direction and wavelength coverage. The output is `(sample - sample_dark)/(white - white_dark)`.
Non-positive white denominators become NaN and are counted; saturated white frames are rejected.
This is relative reflectance assuming a unit white standard, not absolute radiometric calibration.
HDX raw spectra remain in original counts. **White Spectra** separately writes
`relative_signal` NPZ arrays using the same dark/white ratio. Spectrometer identity, wavelength axis,
integration time, scan direction, reference coverage and saturation are checked. Non-positive white
denominators and clipped sample pixels become NaN (counted as `invalid_denominator_pixels` and
`sample_saturated_pixels`); off-line pixels can therefore be undefined. These ratios are not absolute
radiometric calibration.

## Required lab acceptance (operator approval required)

1. Confirm the selected device identities, slit settings, optical geometry and reference temperature
   tolerance. Use fixed exposures and disable any independent application controlling these devices.
2. Validate one wavelength: compare firmware position with an independent spectral measurement,
   measure actual move/settle and HDX-to-camera timing, inspect uncorrected pixels and saturation.
3. Validate dark/white behavior and repeatability, including a change of ROI/exposure and temperature.
4. Run a short forward/backward scan; test cancellation and reconnect without assuming motor stop.
5. Repeat these checks for each new physical device/driver before scientific measurements.

The legacy ImGui application was removed from this repository. The monochromator port is opened
with an advisory exclusive lock, but other applications (including old copies of the ImGui
controller) may ignore it. Simultaneous HDX/camera exposure remains intentionally disabled until hardware timing is
measured. Do not declare the physical system validated from simulation results alone.
