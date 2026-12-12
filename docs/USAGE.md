# Detailed usage guide

The application records hyperspectral scans with a ZWO ASI camera and an Arduino-controlled
monochromator. The Ocean Insight HDX is an optional comparison channel. Use simulation mode
to try acquisition, analysis and exports without hardware.

## Installation

Requires Python 3.11 to 3.14 (seabreeze has no 3.15 wheel yet).

```bash
cd spectral_characterization
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

`requirements.txt` installs `PySide6-Essentials` only (QtCore, QtGui, QtWidgets, QtSvg); the full `PySide6` (~1 GB more) is not needed.

### Spectrometer drivers
* **Linux:** run `seabreeze_os_setup` once to install the udev rules.
* **Windows:** the device must use the libusb/WinUSB driver (`seabreeze_os_setup` also handles this),
  not the OceanView driver.
* **macOS:** install the libusb runtime for the native USB backend (`brew install libusb`).

## Launchers
* **Windows:** double-click `run.bat`, or run `run.bat --simulate` from a terminal.
* **macOS/Linux or Git Bash:** run `./run.sh` or `./run.sh --simulate`.

On the first run these scripts create `.venv` and install all dependencies. Later runs start the app
straight away. Do not copy the `.venv` folder to another computer; the scripts build it again there.

**Linux (one-time setup):**
```bash
sudo apt install python3-venv libxcb-cursor0 libusb-1.0-0   # Qt + libusb for pyseabreeze (Debian/Ubuntu)
sudo .venv/bin/seabreeze_os_setup                            # udev rules for the HDX, then replug it
sudo usermod -aG dialout $USER                               # serial port access for the Arduino, then log out/in
```

**Windows + HDX:** after the first install, run this command once so that the spectrometer uses the
libusb driver:
`.venv\Scripts\seabreeze_os_setup`

## Running

```bash
python main.py              # hardware mode
python main.py --simulate   # start with simulated devices
```

You can also switch **Sim** (Simulation Mode) at the bottom of the navigation rail. The change takes
effect on the next connect.

The left navigation rail opens the Camera, Monochromator (Mono), HSI Scan (Scan) and HDX pages, plus the
**Guide** page (shown on the first start): a step-by-step checklist of a measurement session that turns green as
devices connect, short explanations of the terms used in the app, and the shortcut list. Most controls also
explain themselves in a tooltip. The wavelength ruler in the page header shows the visible band, the planned scan
range (bracket) and the position the monochromator last reported (white marker). The dot on
each icon and the badge in the page header show the device state (grey: not connected, amber: simulated,
green: real hardware); during a scan the Scan badge shows progress. **Log** shows or hides the event log
and **?** (top right, F1) opens the Guide. Spin-box values, channel choices, window layout and the last tab are stored with
`QSettings` and restored at the next start. The white-reference flag, SET/RESET values and
dark subtraction must be set again for each session.

| Shortcut | Action |
| --- | --- |
| Ctrl+1 … Ctrl+5 | Camera / Monochromator / HSI Scan / HDX / Guide page |
| F5 | Camera: start / stop live view |
| Ctrl+S | Camera: save the next raw frame |
| Ctrl+Return | HSI Scan: start the scan (same checks and confirmations as the button) |
| Ctrl+O | Open a recorded run |
| Ctrl+L | Show / hide the event log |
| F1 | Guide (workflow, terms, shortcuts) |

During live view, exposure, gain, offset and binning changes are applied before the next frame without clicking **Apply
Settings**. The HSI Scan tab shows a readiness checklist, the camera settings the scan will use, the last
recorded camera frame (decimated display copy; the raw file is only read), mean camera counts per
wavelength (*Camera Signal* tab) and an estimated remaining time. Scan parameters are locked while a scan runs.
In the monochromator port list, the `SIMULATED` entry always picks the fake device.

## Workflow
The camera is the primary device and the HDX is optional. Tabs: **Camera**, **Monochromator**,
**HSI Scan**, **HDX (optional)**.

1. **Camera tab** (works alone; HDX and Arduino are not needed): choose *Real camera (asi_camd)* or
   *Simulated camera* (follows Simulation Mode while disconnected) and the camera index, click
   **Connect** (identity: model, serial, SDK, sensor size, bit depth, pixel size). Set exposure, gain,
   offset, binning and ROI and click **Apply Settings**; the label shows the values the camera SDK
   actually applied. **Start Live** shows a grayscale preview without keeping the frames.
   Auto contrast and levels affect only the display; RAW16 data is unchanged. The histogram beside
   the image is computed from a decimated copy; with *Auto contrast* off, drag its region to set the
   black/white display levels. Pointing at the image shows the raw value and the sensor position
   (frame pixel × bin + ROI start). The connection card shows the USB path reported by the SDK
   (a USB3 camera on a USB2 host is highlighted) and, after **Apply Settings**, the SDK values of
   bandwidth, gamma, high-speed mode, flip, hardware/mono bin, sensor temperature and cooler/fan/anti-dew
   where the camera offers them. The application changes none of these except the cooler; high-speed mode
   or a flip is highlighted because it changes the ADC depth or the frame geometry. **Cooler on** and the
   target °C (enabled once the camera reports a cooler, i.e. after Apply Settings or Start Live) set
   `ASI_COOLER_ON`/`ASI_TARGET_TEMP`; the cooler is never switched on automatically, is deliberately left
   on at disconnect (the event log then says so with the target), the target is sent when editing
   finishes, and its state is recorded in each manifest's `controls`. If the applied exposure, gain,
   offset or bin differs from the form, the *Applied* line is highlighted and names the fields. After a
   lost camera (USB disappeared, handle lost) or an ASI error 16 on Connect, the tab asks to unplug and
   replug the camera (direct USB3 port, no USB2 hub), wait about 10 s and connect again.
   **Stop Live** returns immediately; the current exposure finishes in the background (closing the
   window aborts it). **Save Raw Frame** and **Take Dark…** are the only ways the tab writes data: the next
   RAW16 frame goes to `data/camera_frame_<timestamp>/` (`frame_0000.npy` + `manifest.json` with device
   identity, applied settings, UTC times, shape, dtype, size and SHA-256). **Take Dark…** (real camera: asks
   you to block all light first) records one frame the same way into `data/camera_dark_<timestamp>/`
   with kind `camera_dark`; Review and ENVI find it automatically when it sits in the same `data/`
   folder and matches a frame (see Review ROI…). Disconnect removes the preview folder.
   If the camera process ends (USB unplugged, driver crash, abort), the tab releases it and asks to reconnect.
2. **Monochromator tab:** pick the COM port and click Connect. From here you can send GOTO, HOME,
   RESET, SET, POS and STATUS, type manual commands, and see the command history and the timestamped
   device traffic (`>>` sent, `<<` received, errors in red).
3. **HDX (optional) tab:** click Connect and set the integration time and exposure count.
   Acquire saves every raw exposure and the aggregate automatically under `data/hdx_measurement_<timestamp>/`.
   The analysis target does not move the monochromator; it only selects the peak-search window.
   Take Dark saves every dark exposure and its mean under `data/hdx_dark_<timestamp>/`.
   Open Measurement reloads verified data; Load Saved Dark restores a verified reference only for
   the same device, simulation/hardware mode, integration time and wavelength axis.
   Open Folder opens the current recording directory. Save Spectrum exports the displayed
   spectrum as CSV; Start Live is a preview and does not automatically record frames.
   A live line analysis shows the peak, FWHM and SNR.
4. **HSI Scan tab:** select the channels: **Camera — primary** (default; uses the Camera tab
   settings) and/or **HDX spectrometer (optional)** (averages, integration, HDX dark averages). The
   monochromator must be connected (the scan moves it); the HDX only when its box is ticked. Set start,
   stop, step, settling time, an optional backward scan, **Frames per point** (camera, 1–20; the scan dark
   takes as many) and an optional **Sample** name and **Note** (stored in the manifest), then click Start. If the Camera tab is
   connected, Start stops its live view, the scan waits until the last preview exposure has finished and
   then uses the same camera process (one owner at a time); otherwise the scan opens its own camera
   process and closes it afterwards. Each point runs `GOTO:<nm>`, waits for `OK:DONE`, takes the
   optional HDX spectra and then the camera frame(s). Without the HDX no spectra, peaks, FWHM or SNR are
   produced: the table shows the camera mean counts and saturated pixels, and the PDF report and
   white-normalized spectra (HDX features) are disabled; ENVI export and Open run work. Plots and the table update live, and you can
   abort at any time. Abort prevents subsequent work; an active monochromator move is allowed to finish
   because the firmware has no supported motor-stop command.
   Equal start and stop values acquire one wavelength using the same raw-recording workflow.
   The parameter box shows the number of positions, HDX exposures and the first move (pre-positioning
   to start − 2 steps); the Results card shows the saved folder and has Open Folder.
   With real hardware every Start asks the operator to confirm that the Arduino-reported position
   matches the physical counter (unknown position: use POS first; SET defines it without motion,
   HOME and RESET move). Nothing is created or moved on No; the confirmation is stored as
   `parameters.position_check` in `manifest.json`. Simulation skips this check.
   * **Measure background (dark) first** asks once (real hardware) to block the light, then takes one
     camera dark frame and, only if the HDX is selected, the HDX dark exposures. They are separate
     references (`camera_dark`, `hdx_dark`); no HDX dark is requested or recorded without the HDX.
   * **Temperature settle wait:** if the camera cooler is on (real camera), the scan first waits until the
     sensor temperature is stable, before the dark and the first point. It reads the temperature every 5 s
     and is stable when all readings of the last 60 s lie within 0.3 °C, so the wait is at least 60 s. The
     status line shows the current and target temperature. After 20 min without stability the scan fails;
     Abort works during the wait. The result is stored as `temperature_settle` in `manifest.json`. With the
     cooler off or in simulation there is no wait.
   * Each scan creates `data/run_<timestamp>/` for raw data only. The derived results are saved next
     to it as `data/run_<timestamp>_summary.csv` (CSV export refuses run folders);
     `dark.npz` and one numbered `.npz` per scan point preserve the full HDX wavelength axis
     and every uncorrected exposure; `camera_dark.npy` and one numbered `.npy` per point hold the
     untouched RAW16 camera frames (with N > 1 frames per point: `camera_dark_0000.npy`… and
     `<nnnn>_<dir>_<nm>nm_frame0000.npy`…; analysis averages the verified repeats, files are never combined). `manifest.json` (see below) records settings, devices,
     timestamps and the SHA-256 of every raw file. Every HDX exposure is written and recorded immediately, followed by the per-point aggregate
     and camera frame. Completed and partial points survive interruption; raw paths cannot be overwritten.
   * **ENVI Cube** writes `data/run_<timestamp>_envi_<stamp>/cube.hdr|raw|json` (a new folder per export; float32 BSQ,
     forward points, camera dark subtracted) from the verified raw frames. Each band uses its own
     matching dark (same rules as the review, below). If a band has no matching dark while dark candidates
     exist, the export is refused and lists those bands; with no dark at all it writes raw counts.
     `cube.hdr` (cube version 5, with `camera frames per point`) also lists band names, reported wavelengths, units, direction, dark
     source per band (`dark source = {...}`; `cube.json` `bands[i]["dark"]`), dark/white status, camera model,
     serial, SDK, exposure, gain, offset, binning, ROI, ADC bit depth, RAW16 saturation level and the
     manifest SHA-256, all copied from the verified manifest; `cube.json` keeps the full records.
     `analysis.cube_export.read_envi_header` reads it back.
   * **Review ROI…** picks a run from a table of `data/` (status, kind, channels, range,
     camera dark; Browse… for other folders) and opens a read-only review without prompts. Each frame
     gets its own dark: the run's own `camera_dark`, else a verified `camera_dark` run in the same `data/`
     folder. A dark matches when camera, settings, exposure, shape and temperature (within ΔT) agree; the
     nearest temperature wins, the run's own dark on a tie. When the run has candidate darks, each frame
     label names its dark or says `NO MATCHING DARK (raw counts)`; a run with no candidate dark shows raw
     counts everywhere (the dialog says so). A frame without a matching dark is shown as raw counts, but
     its means, uncertainties and ratios are NaN (flag `no_matching_dark` in the ROI results; NaN signal
     with `dark = none` in pixel spectrum rows) and it is left out of the curves; pixel and saturation
     counts stay. To rescue a run without a usable dark, take a dark later:
     Camera tab → **Take Dark…** with the same settings and exposure, at the scan temperature (see
     `temperature_settle.end_c` in the manifest), and keep the folder in `data/`. It is found
     automatically. A dark folder that cannot be used is skipped (an explicit dark passed through the analysis API that
     cannot be used raises; the GUI never passes one). White correction needs darks for both runs. The review shows all frames on one common display scale at full resolution
     (zoom with the mouse wheel to see single pixels), two regions A/B (in pixels of the stored frame), their
     dark-subtracted means ± standard error and A/B versus set wavelength for forward and backward
     points. Saturated pixels inside a region, a denominator below 3 standard errors and an unknown
     saturation level are flagged; forward/backward differences are matched by set wavelength.
     If a white-reference run is selected (same rules as the ENVI export: complete `kind = white`, same
     camera, settings and wavelengths), the same regions are divided by the white run's regions
     ("White-corrected" mode). **Save ROI preset…** / **Load ROI…** reuse regions on runs with the same
     frame geometry (an exported `roi.json` also works). **Export analysis…** writes
     `data/run_<timestamp>_roi_<stamp>/` (`roi_signals.csv`, `roi_forward_backward.csv`, `roi.json`
     with manifest/frame checksums, dark, settings and method, plus PNGs); the folder appears only
     when complete. The standard error is pixel scatter within one frame, not repeat-measurement
     noise. Pointing at the image reads the stored pixel (raw, dark, signal, saturation and sensor
     position); clicking plots that pixel's dark-subtracted (or white-corrected) spectrum in grey,
     with saturated points in red. **Export pixel spectrum…** saves it as
     `data/run_<timestamp>_pixel_x<x>_y<y>_<stamp>.csv` (set/reported wavelength, signal, saturation,
     reflectance in white mode, frame and sensor position, dark source). A single pixel has no
     uncertainty estimate.
   * **PDF Report** writes `reports/spectral_report_<timestamp>.pdf`, with the plot PNGs in
     `reports/plots/`.
   * **Load CSV…** reloads earlier results so you can re-plot them or build a new report.

## Scan sequence and session manifest
`app/acquisition/coordinator.py` is the only code that moves the monochromator during a scan.
Per point: `GOTO` → `OK:DONE:<pos>` within the move timeout → reported position must be within
0.5 nm of the target → settle → optional HDX raw exposures → camera RAW16 frame → files written and
hashed → `manifest.json` updated. `manifest.channels` lists the channels used (`camera`, `hdx`); the
spectrometer appears under `devices` only when it was used. The monochromator (and HDX) locks are held
throughout the scan; pending manual/live work blocks startup. States: Preparing → Moving → Settling → Acquiring → Saving → Complete,
or Stopping → Aborted / Failed. Abort cancels a running camera exposure (the camera process is ended only then; an abort during a
move, settle or HDX exposure leaves it running); any error after Abort is recorded as Aborted with the
error kept in `error`. Points already recorded are kept.

`manifest.json` (`format_version` 3; version 2 remains readable) is rewritten atomically after each exposure and point update. It holds `status`
(`running` while a scan is in progress; a `running` manifest that is left behind means the run was
interrupted), `sample` and `note` (may be empty; absent in older runs), parameters (including `camera_frames`), device identity (port, HDX model/serial, camera model/serial/SDK),
applied camera settings (exposure, gain, offset, bin, ROI, format, temperature), references
(`hdx_dark`, `camera_dark` with their settings), `temperature_settle` (`start_c`, `end_c`, `target_c`,
`duration_s`; only when the cooler was on and the scan waited for a stable temperature) and one entry per point (target/reported
wavelength, UTC times, file names, sizes, SHA-256). With several camera frames per point, `points[i].camera`
and `references.camera_dark` hold the first frame's record plus a `frames` list of every repeat; with one
frame the shape is unchanged. A frame record carries its own `settings` only when they differ from
`camera_settings` (readers fall back to it); the manifest is written compactly (no indentation).
`acquisition.session.load_verified(dir)` re-checks every file (full SHA-256) and returns only the points
that verify; the result is reused within the process while no entry of the run folder changed, and
archiving always re-hashes. Nothing resumes automatically.
Optional white-reference runs can be acquired separately and selected for camera ENVI correction or separate white-normalized spectrometer exports. See [validation and calibration](VALIDATION.md).

## Camera process (asi_camd)
The ASI SDK runs in a separate C++ process, `camera_daemon/build/asi_camd`, which writes frames
directly into the session folder (or the preview temp folder). One process is the only owner of the
camera: the Camera tab's live view and a scan never use it at the same time. Build it once (macOS needs `brew install libusb pkg-config cmake`):
```bash
cmake -S camera_daemon -B camera_daemon/build
cmake --build camera_daemon/build --target asi_camd
```
The Python client requires protocol version 4 (USB path in `READY`, `controls` in the `CONFIG` reply,
`COOLER <on 0|1> <target_c>` command); rebuild `asi_camd` after updating. In simulation mode `app/devices/sim_camd.py` speaks the
same protocol. Other programs that open the camera or the monochromator port (for example the old
ImGui controller from the separate `lamda_hsi` repository) must not run while this application is
connected.

## Serial protocol (9600 baud by default, selectable in the GUI; `\n` terminated)
| Command | Responses |
|---|---|
| `GOTO:<nm>` | `OK:MOVING` → `OK:DONE:<pos>` |
| `HOME` | `OK:HOMING` → `OK:DONE:<pos>` |
| `RESET:<nm>` | Move back by `<nm>`, then declare that position zero; `OK:RESET_DONE:0` |
| `SET:<nm>` | Define the current position without motion; `OK:SET:<pos>` |
| `POS` | `OK:POS:<pos>` |
| `STATUS` | free text |
| any | `ERROR:<msg>` raises `MonochromatorError` |

## Analysis
* **Peak:** a Gaussian (log-parabolic) sub-pixel fit. The search is limited to ±30 nm around the set
  wavelength, after the baseline is subtracted. A maximum on the window edge (line outside the window)
  or a set wavelength outside the spectrometer range gives no peak (NaN), not a wrong one.
* **Error:** measured − set. The summary reports the mean, the maximum |error|, RMSE and MAE.
  Points with saturated HDX pixels are counted but left out of the error and FWHM statistics.
* **FWHM:** taken from the interpolated half-maximum crossings.
* **Peak intensity / integrated intensity:** the integrated value uses the trapezoid rule over ±1.5 FWHM.
* **SNR:** peak above baseline divided by the robust (MAD) full-spectrum baseline noise;
  this is a peak-to-off-line-noise measure, not a shot-noise SNR at the peak.
* **Repeatability:** the mean and standard deviation of the peak position across the N individual scans
  at each point.
* **Forward/backward:** the difference between matched points estimates hysteresis. The
  turnaround endpoint is measured only once, since repeating it without a move would not
  constitute a backward approach.

CSV columns: `set_wavelength, measured_peak, error_nm, fwhm_nm, peak_intensity, integrated_intensity,
snr`, plus `direction, peak_mean_nm, peak_std_nm, reported_position, saturated_pixels`.

For independent analysis, open a point `.npz` with `numpy.load`; `raw_scans` has one row per
exposure, and `wavelength_nm` is the shared full axis. The matching `dark.npz` contains
`mean_raw` and its individual `raw_scans`. Subtract `mean_raw` from each light exposure before
averaging or applying a different peak/FWHM/SNR method. A run without a valid dark has no
`dark.npz`; check `manifest.json` (`references`) before interpreting intensities. Slit fields show `0 = unknown`.

## Project layout
```
Top level:
  main.py, run.sh, run.bat   start the app (macOS: tools/make_mac_app.sh builds a double-click app)
  app/                       Python code: devices/, acquisition/, analysis/, gui/
  camera_daemon/             C++ camera process asi_camd (ZWO SDK)
  docs/  tests/  tools/      documentation, tests, helper scripts
  data/  reports/  logs/     measurements and generated output (not in git)

main.py                                entry point
app/devices/monochromator.py           MonochromatorController + simulated serial device
app/devices/ocean_hdx.py               OceanHDXController (seabreeze) + simulated HDX
app/devices/asi_camera.py              asi_camd client (process, pipe protocol, abort)
app/devices/sim_camd.py                simulated camera process
app/acquisition/camera_measurement.py  RAW16 frame checks + stationary camera frame recording
app/acquisition/hdx_measurement.py     stationary raw/dark recording
app/acquisition/coordinator.py         scan state machine (single monochromator owner)
app/acquisition/session.py             session folder, manifest, checksum verification
app/acquisition/archive.py             lossless HDF5 archive of finished runs + reader used by analysis
app/analysis/spectral_analysis.py      line analysis + statistics
app/analysis/report_generator.py       ReportLab PDF
app/analysis/cube_export.py            ENVI cube from verified RAW16 frames
app/analysis/roi_analysis.py           two-region camera analysis, presets, run list (Qt-free)
app/analysis/references.py             dark/white matching rules (settings, temperature, exposure, shape) shared by ROI, ENVI and HDX white
app/gui/main_window.py                 main window, toolbar, event log, theme
app/gui/guide.py                       Guide page, header wavelength ruler, control tooltips
app/gui/monochromator_panel.py         serial control UI
app/gui/camera_panel.py                camera UI: connect, live RAW16 view, settings, cooler, raw frame recording
app/gui/camera_live.py                 live-preview thread (frame statistics off the GUI thread) + camera handover
app/gui/hdx_panel.py                   optional HDX spectrometer UI + live plot
app/gui/characterization_panel.py      HSI Scan tab: parameters, results table, loading and exports
app/gui/scan_worker.py                 scan worker thread around the coordinator
app/gui/scan_plots.py                  scan result plots and plot export
app/gui/workers.py                     thread-pool / QThread helpers
app/gui/camera_review.py               run picker + read-only camera ROI review dialog
camera_daemon/src/asi_camd.cpp         C++ camera process (ASI SDK)
camera_daemon/                         asi_camd build (CMake), ZWO SDK header and docs
tools/hdx_diag.py                      stand-alone HDX USB diagnostic (run with the app closed)
tests/test_simulation.py               headless end-to-end test
tests/test_scan.py                     coordinator: timeout, position, abort, recovery, calibration
```

Scan hardware I/O runs in a worker thread. Both controllers are guarded by locks held for the entire scan.
Shutdown waits asynchronously for active work rather than destroying a running worker. Mixed simulated/real
devices are rejected before camera initialization.

## Testing
See [validation commands and limits](VALIDATION.md) for all test commands.

```bash
QT_QPA_PLATFORM=offscreen python tests/test_simulation.py
QT_QPA_PLATFORM=offscreen python tests/test_camera.py
```
`test_simulation.py` checks simulated device commands, error handling, live acquisition, a 400–800 nm
forward/backward scan, the CSV export, the PDF report, and a short HDX + camera scan with ENVI export.
`tests/test_camera.py` covers the camera-first workflow (Camera tab alone, camera + Arduino scans
without HDX, preview/scan handover, abort, device loss and shutdown) with the simulated camera.
`tests/test_ui_workflow.py` covers remembered settings, the readiness checklist, scan progress text and
the camera scan views.
`python tests/test_scan.py` covers move timeout, position mismatch, abort during an exposure,
interrupted/corrupted session recovery, mismatched camera dark and manifest path escape.


## Device selection, recovery and validation

The HDX (optional) tab selects native HDX or either seabreeze backend and an optional serial number.
Non-HDX Ocean devices use the integration limits and saturation level reported by their driver.
The camera panel selects index, exposure/gain/offset/binning and ROI; SDK validation remains authoritative.
Other manufacturers can supply a local driver without changing acquisition logic. See
[driver contracts and supported devices](DRIVERS.md). An unknown USB device still needs a driver.

**Open Run…** reloads a verified manifest and reanalyzes its complete points. Partial points,
missing references, checksum errors and unrecorded files are reported; originals are never rewritten.
**Load CSV** uses adjacent manifest/legacy run metadata, or reports unrecorded settings as unknown.
It does not substitute current device identities or GUI settings into historical reports.

For dark/white correction, temperature limits, all test commands, and the remaining physical-device
acceptance work, read [validation and operational limits](VALIDATION.md).
