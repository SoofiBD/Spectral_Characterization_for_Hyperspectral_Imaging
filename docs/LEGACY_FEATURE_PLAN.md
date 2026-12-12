# Legacy ImGui features: analysis and measurement plan

The old ImGui application (separate `lamda_hsi` repository, removed from this one) offered camera setters and calibration features that
this application deliberately does not port as code. Its formulas are not reused: its calibration
applied masters without checking that they matched the frames, floored flat denominators at 1e-6 and
clipped calibrated band TIFFs to uint16. Each item below needs a measurement design and operator-run
lab validation before any code changes. None of them may break the rules in the project overview:
raw files are never modified, one `asi_camd` process owns the camera, and `app/acquisition/coordinator.py`
alone moves the monochromator during a scan.

Already ported (display, analysis or read-only): live histogram and display levels, pixel readout
with sensor coordinates, pixel spectrum in the review, ENVI header metadata (cube version 4), USB path
and read-only SDK control telemetry (protocol 3).

## USB diagnosis (no automatic recovery)

When the camera process ends, the Camera tab releases it, names the camera log, and adds the USB path
seen at connect. Nothing is retried automatically, so a half-written frame can never be replaced.
To find the root cause, the operator:

1. Reads the camera log: `ASIGetNumOfConnectedCameras`, each camera's `USB3 camera/host` line and the
   failing SDK call with its numeric ASI error.
2. Checks the Camera tab: "USB3 camera on a USB2 host/port" means a hub, a USB2 cable or a USB2 port.
3. Compares `dropped_frames` in the manifest and the read-only bandwidth value between good and failed
   sessions.
4. Changes one cable, hub or port at a time and reconnects by hand.

The bandwidth value is only read. Choosing a fixed value is part of the bandwidth item below.

## Deferred items

| Item | Why it is not code yet | Measurement / design needed | Code touchpoints when approved |
|---|---|---|---|
| USB bandwidth setter | Affects dropped frames and transfer errors; the right value depends on host and cable | Hold exposure and ROI fixed. For 2–3 fixed values, count `dropped_frames`, exposure failures and readout time over N frames | `asi_camd` `CONFIG` argument, the settings key list in `cube_export`, fake SDK |
| Gamma, high-speed mode, flip, hardware bin setters | High-speed mode can lower the ADC depth, so `max_intensity` would be wrong. A flip changes geometry for darks, whites and ROI presets | Confirm the ADC depth and saturation level per mode from the SDK and manual. Check a flip with a known target | Add each to the applied settings and to the dark/white match keys before it may change |
| Cooler / TEC, target temperature, fan, anti-dew | Condensation and thermal stress. Cooling rate and stability are unmeasured | Cool-down curve, time to ±0.1 °C stability and dark current vs temperature at fixed exposure. Set a ramp limit and confirm the dew point | New daemon command with operator confirmation, and a stability gate before a scan |
| Multi-frame dark master | Today the camera dark is one frame per run | Dark noise vs number of frames N at the scan exposure. Pick N where the noise stops improving | Store every dark frame as raw (manifest format 4). Compute the mean only as a derived product |
| Spatial flat (one wavelength-independent flat) | It conflicts with the per-wavelength white reference already in use | Decide whether a spatial flat is valid for this optical path: compare white-run frames across wavelengths | Separate export mode with NaN masking. Never the legacy 1e-6 floor |
| Auto exposure / auto gain | They break quantitative comparability | Not planned for scans. Possibly preview-only, forced off before any recording | None proposed |
| Per-band exposure | Each exposure needs its own dark. Counts must be normalized per second | Linearity check (counts vs exposure) and a dark per exposure value | Scan plan, dark references keyed by exposure, export normalization |
| Frame averaging per point | Increases files and scan time | Repeatability of the ROI means over N frames at one wavelength | Several raw frames per point in the manifest. Averages only as a derived product |

## Lab sequence (operator only)

Do these steps in order. Each step needs the operator's explicit approval:

1. Connect the real camera alone. Record the USB path and the read-only control values. Make sure no
   other camera application is running.
2. Run the live view and save one raw frame. Check the saturation and zero counts against the
   histogram.
3. Do the measurements in the table above that each approved item needs, one item at a time.
4. Repeat the acceptance steps in [VALIDATION.md](VALIDATION.md) after any change.
