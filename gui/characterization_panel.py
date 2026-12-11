"""Automated characterization workflow: scan, analyze, plot, export, report."""

from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pyqtgraph as pg
from PySide6.QtCore import QTimer, QUrl, Signal, Qt
from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QFileDialog, QFormLayout,
                               QGridLayout, QGroupBox, QLineEdit, QHBoxLayout, QHeaderView, QLabel,
                               QMessageBox, QProgressBar, QPushButton, QSplitter, QTableWidget,
                               QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget)

from acquisition.coordinator import scan_summary, validate_params
from analysis.cube_export import export_envi
from analysis.references import TemperatureMismatch
from analysis.roi_analysis import load_camera_run
from analysis.white_export import export_white_spectra
from analysis.session_analysis import load_results
from analysis.report_generator import generate_report
from analysis.spectral_analysis import CSV_COLUMNS, summarize
from devices.asi_camera import ASICameraClient
from devices.monochromator import MonochromatorController
from devices.ocean_hdx import OceanHDXController
from gui.widgets import IntSpinBox, NumberSpinBox, commit_spinboxes, hint, side_column
from gui.camera_review import CameraReview, RunPicker
from gui.scan_plots import PLOT_DEFS, draw_plots, export_plots  # noqa: F401  (re-exported)
from gui.scan_worker import CharacterizationWorker  # noqa: F401  (re-exported)
from gui.workers import run_task

PROFILE_EVERY_NM = 50  # keep the averaged spectrum of every set wavelength that is a multiple of this

class CharacterizationPanel(QWidget):
    log_message = Signal(str)
    running_changed = Signal(bool)
    progress_text = Signal(str)  # one-line scan progress for the status bar (empty when idle)

    TABLE_COLS = CSV_COLUMNS + ["peak_std_nm", "direction", "saturated_pixels",
                                "camera_mean_counts", "camera_saturated_pixels"]

    def __init__(self, mono: MonochromatorController, hdx: OceanHDXController,
                 data_dir: Path, report_dir: Path, simulation_enabled, parent=None):
        super().__init__(parent)
        self.mono, self.hdx = mono, hdx
        self.data_dir, self.report_dir = data_dir, report_dir
        self.simulation_enabled = simulation_enabled
        self.worker: CharacterizationWorker | None = None
        self.rows: list[dict] = []
        self.profiles: dict[float, tuple[np.ndarray, np.ndarray]] = {}
        self.params: dict = {}
        self.last_csv: Path | None = None
        self.run_dir: Path | None = None
        self.camera_factory = ASICameraClient
        self.camera_panel = None  # Camera tab: settings source and owner of the connected camera
        self.can_start = lambda: True
        self.show_tab = lambda name: None  # set by the main window: "camera" / "mono" / "hdx"
        self.recorded_devices = {}
        self._started = 0.0
        self._loading = False  # a load/export task is running off the GUI thread
        self._df: pd.DataFrame | None = None  # cache of `rows`; reset to None wherever rows change
        self._plots_dirty = False
        self._plot_timer = QTimer(self, singleShot=True, interval=500)  # live plots refresh at most ~2 Hz
        self._plot_timer.timeout.connect(self._flush_plots)
        self.last_cube: Path | None = None  # result of the last ENVI export
        self.last_white_spectra: Path | None = None
        self._build_ui()

    def _build_ui(self):

        run_box = QGroupBox("Run")
        self.ready_lbl = QLabel()
        self.ready_lbl.setTextFormat(Qt.RichText)
        self.ready_lbl.setWordWrap(True)
        self.ready_lbl.linkActivated.connect(lambda name: self.show_tab(name))
        self.plan_lbl = hint("")
        self.start_btn = QPushButton("▶  Start Scan")
        self.start_btn.setObjectName("primary")
        self.start_btn.setToolTip("Start the scan (Ctrl+Return)")
        self.abort_btn = QPushButton("■  Abort")
        self.abort_btn.setObjectName("danger")
        self.abort_btn.setToolTip("Stop after the current point. Does not physically stop a motor move in progress.")
        self.abort_btn.setEnabled(False)
        self.progress = QProgressBar()
        self.progress.setFormat("%v / %m")
        self.state_lbl = QLabel("Idle")
        self.state_lbl.setWordWrap(True)
        buttons = QHBoxLayout()
        buttons.addWidget(self.start_btn, 2)
        buttons.addWidget(self.abort_btn, 1)
        rl = QVBoxLayout(run_box)
        rl.addWidget(self.ready_lbl)
        rl.addWidget(self.plan_lbl)
        rl.addLayout(buttons)
        rl.addWidget(self.progress)
        rl.addWidget(self.state_lbl)

        pg_box = QGroupBox("Wavelength scan")
        self.start_spin = NumberSpinBox(decimals=1, minimum=200, maximum=1100, value=400, suffix=" nm")
        self.stop_spin = NumberSpinBox(decimals=1, minimum=200, maximum=1100, value=800, suffix=" nm")
        self.step_spin = NumberSpinBox(decimals=2, minimum=0.1, maximum=200, value=10, suffix=" nm")
        self.stop_spin.setToolTip("Equal start and stop = a single wavelength")
        self.avg_spin = IntSpinBox(minimum=1, maximum=1000, value=5)
        self.int_spin = NumberSpinBox(decimals=3, minimum=OceanHDXController.MIN_INT_MS, maximum=OceanHDXController.MAX_INT_MS, value=100, suffix=" ms")
        self.settle_spin = NumberSpinBox(decimals=2, minimum=0, maximum=60, value=0.2, suffix=" s")
        self.settle_spin.setToolTip("Wait after each move before exposing")
        self.entrance_slit_spin = NumberSpinBox(decimals=1, minimum=0, maximum=5000, value=0, suffix=" µm")
        self.exit_slit_spin = NumberSpinBox(decimals=1, minimum=0, maximum=5000, value=0, suffix=" µm")
        self.bwd_chk = QCheckBox("Include backward scan", checked=True)
        self.bwd_chk.setToolTip("Scan back down after reaching stop (hysteresis check)")
        self.dark_chk = QCheckBox("Measure background (dark) first", checked=True)
        self.dark_avg_spin = IntSpinBox(minimum=1, maximum=500, value=20)
        self.white_chk = QCheckBox("This scan measures a white reference")
        self.white_chk.setToolTip("Labels the run as a white reference for later normalization")
        self.sample_edit = QLineEdit()
        self.sample_edit.setPlaceholderText("e.g. lamel+bant (optional)")
        self.sample_edit.setToolTip("Stored in the run manifest as 'sample'; the folder name is not changed")
        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText("Optional")
        f = QFormLayout(pg_box)
        f.addRow("Sample:", self.sample_edit)
        f.addRow("Note:", self.note_edit)
        f.addRow("Start:", self.start_spin)
        f.addRow("Stop:", self.stop_spin)
        f.addRow("Step:", self.step_spin)
        f.addRow("Settling:", self.settle_spin)
        f.addRow(self.bwd_chk)
        f.addRow(self.dark_chk)
        f.addRow(self.white_chk)

        optics = QGroupBox("Slits (recorded only)")
        of = QFormLayout(optics)
        of.addRow("Entrance:", self.entrance_slit_spin)
        of.addRow("Exit:", self.exit_slit_spin)
        of.addRow(hint("Written to the manifest; 0 = unknown. Nothing is moved."))

        # Camera: the primary channel. Its settings and connection live on the Camera tab.
        cam_box = QGroupBox("Camera channel")
        cam_box.setCheckable(True)
        cam_box.setChecked(True)
        self.cam_box = cam_box
        self.cam_settings_lbl = QLabel()
        self.cam_settings_lbl.setObjectName("readout")
        self.cam_settings_lbl.setWordWrap(True)
        cam_link = QLabel('<a href="camera" style="color:#56c2dc">Edit on the Camera tab</a>')
        cam_link.linkActivated.connect(lambda name: self.show_tab(name))
        self.cam_frames_spin = IntSpinBox(minimum=1, maximum=20, value=1)
        self.cam_frames_spin.setToolTip("Raw frames recorded per wavelength (and for the dark); "
                                        "each is its own file, analysis uses their mean")
        cf = QVBoxLayout(cam_box)
        cf.addWidget(self.cam_settings_lbl)
        frames_row = QFormLayout()
        frames_row.addRow("Frames per point:", self.cam_frames_spin)
        cf.addLayout(frames_row)
        cf.addWidget(cam_link)

        # HDX: optional comparison / test channel
        hdx_box = QGroupBox("HDX spectrometer (optional)")
        hdx_box.setCheckable(True)
        hdx_box.setChecked(False)
        self.hdx_box = hdx_box
        hf = QFormLayout(hdx_box)
        hf.addRow("Averages:", self.avg_spin)
        hf.addRow("Integration:", self.int_spin)
        hf.addRow("Dark averages:", self.dark_avg_spin)
        self.dark_chk.toggled.connect(lambda on: self.dark_avg_spin.setEnabled(on))
        for w in (self.start_spin, self.stop_spin, self.step_spin, self.avg_spin, self.dark_avg_spin,
                  self.cam_frames_spin):
            w.valueChanged.connect(self._update_plan)
        for w in (self.bwd_chk, self.dark_chk, self.cam_box, self.hdx_box):
            w.toggled.connect(self._update_plan)

        white_box = QGroupBox("White reference")
        self.white_path = QLineEdit()
        self.white_path.setPlaceholderText("None (optional)")
        self.white_path.setClearButtonEnabled(True)
        white_select = QPushButton("Choose…")
        white_select.clicked.connect(self._choose_white)
        self.temp_tolerance = NumberSpinBox(minimum=0, maximum=100, value=2, decimals=1, suffix=" °C")
        self.temp_tolerance.setToolTip("Maximum sensor temperature difference between a run and its references")
        wh = QHBoxLayout()
        wh.addWidget(self.white_path, 1)
        wh.addWidget(white_select)
        wf = QFormLayout(white_box)
        wf.addRow(wh)
        wf.addRow("ΔT limit:", self.temp_tolerance)
        wf.addRow(hint("Used by ENVI export, white-normalized spectra and camera review."))

        out_box = QGroupBox("Results")
        self.summary_lbl = QLabel("—")
        self.summary_lbl.setObjectName("summary")
        self.summary_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.folder_lbl = hint("")
        self.folder_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.folder_btn = QPushButton("Open Folder")
        self.folder_btn.setToolTip("Open the current run folder (or the data folder)")
        self.load_run_btn = QPushButton("Open Run…")
        self.load_run_btn.setToolTip("Open a recorded run, including interrupted ones (Ctrl+O)")
        self.load_btn = QPushButton("Load CSV…")
        self.camera_review_btn = QPushButton("Review ROI…")
        self.camera_review_btn.setToolTip("Read-only review of a camera run: frames and region-of-interest spectra")
        self.csv_btn = QPushButton("CSV…")
        self.csv_btn.setToolTip("Export the result table as CSV")
        self.pdf_btn = QPushButton("PDF Report")
        self.pdf_btn.setToolTip("PDF report with plots (needs HDX spectral data)")
        self.envi_btn = QPushButton("ENVI Cube")
        self.envi_btn.setToolTip("ENVI cube from the camera frames (forward scan); white-corrected if a reference is chosen")
        self.white_spectra_btn = QPushButton("White Spectra")
        self.white_spectra_btn.setToolTip("Export HDX spectra normalized by the chosen white reference")
        for b in (self.csv_btn, self.pdf_btn, self.white_spectra_btn, self.envi_btn):
            b.setEnabled(False)
        grid = QGridLayout()
        for i, b in enumerate((self.load_run_btn, self.load_btn, self.camera_review_btn, self.folder_btn)):
            grid.addWidget(b, i // 2, i % 2)
        grid.addWidget(hint("Export"), 2, 0, 1, 2)
        for i, b in enumerate((self.csv_btn, self.pdf_btn, self.envi_btn, self.white_spectra_btn)):
            grid.addWidget(b, 3 + i // 2, i % 2)
        ol = QVBoxLayout(out_box)
        ol.addWidget(self.summary_lbl)
        ol.addWidget(self.folder_lbl)
        ol.addLayout(grid)
        self.param_boxes = (pg_box, optics, cam_box, hdx_box)

        self.cam_view = pg.PlotWidget(title="Last Camera Frame")
        self.cam_view.setAspectLocked(True)
        self.cam_view.invertY(True)
        self.cam_view.hideAxis("left")
        self.cam_view.hideAxis("bottom")
        self.cam_image = pg.ImageItem(axisOrder="row-major")
        self.cam_view.addItem(self.cam_image)
        self.live_plot = pg.PlotWidget(title="Current Spectrum (HDX)")
        # Plain labels: with units= pyqtgraph auto-scales to SI prefixes ("0.8 knm", "kcounts")
        self.live_plot.setLabel("bottom", "Wavelength (nm)")
        self.live_plot.setLabel("left", "Intensity (counts)")
        for ax in ("bottom", "left"):
            self.live_plot.getAxis(ax).enableAutoSIPrefix(False)
        self.live_plot.showGrid(x=True, y=True, alpha=0.25)
        self.live_curve = self.live_plot.plot(pen=pg.mkPen("#4fc3f7", width=1.5))
        self.live_set = pg.InfiniteLine(angle=90, pen=pg.mkPen("#ffb74d", style=Qt.DashLine))
        self.live_plot.addItem(self.live_set)
        live = QSplitter(Qt.Horizontal)
        live.addWidget(self.cam_view)
        live.addWidget(self.live_plot)
        live.setSizes([500, 500])

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.cam_plot = pg.PlotWidget()
        self.cam_plot.setLabel("bottom", "Set wavelength (nm)")
        self.cam_plot.setLabel("left", "Mean counts (raw)")
        for ax in ("bottom", "left"):
            self.cam_plot.getAxis(ax).enableAutoSIPrefix(False)
        self.cam_plot.showGrid(x=True, y=True, alpha=0.25)
        self.cam_plot.addLegend(offset=(10, 10))
        self.tabs.addTab(self.cam_plot, "Camera Signal")
        self.plots: dict[str, pg.PlotWidget] = {}
        for key, title, *_ in PLOT_DEFS:
            pw = pg.PlotWidget()
            self.plots[key] = pw
            self.tabs.addTab(pw, title.split(" (")[0])
        self.table = QTableWidget(0, len(self.TABLE_COLS))
        self.table.setHorizontalHeaderLabels(self.TABLE_COLS)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.tabs.addTab(self.table, "Data Table")
        draw_plots(self.plots, pd.DataFrame(), {})

        split = QSplitter(Qt.Vertical)
        split.addWidget(live)
        split.addWidget(self.tabs)
        split.setSizes([300, 500])

        root = QHBoxLayout(self)
        root.addWidget(side_column(pg_box, cam_box, hdx_box, optics, white_box, out_box, header=run_box))
        root.addWidget(split, 1)

        self.start_btn.clicked.connect(self.start)
        self.abort_btn.clicked.connect(self.abort)
        self.csv_btn.clicked.connect(self.export_csv_dialog)
        self.load_btn.clicked.connect(self.load_csv)
        self.load_run_btn.clicked.connect(self.load_run)
        self.camera_review_btn.clicked.connect(self.review_camera)
        self.pdf_btn.clicked.connect(self.generate_pdf)
        self.envi_btn.clicked.connect(self.export_cube)
        self.white_spectra_btn.clicked.connect(self.export_white_spectra)
        self.folder_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.run_dir or self.data_dir))))
        QShortcut(QKeySequence("Ctrl+Return"), self,
                  lambda: self.start_btn.isVisible() and self.start_btn.isEnabled() and self.start_btn.click())
        self._update_plan()
        self._update_folder()

    def scan_summary(self) -> tuple[int, int, float]:
        """Positions, HDX sample exposures (0 without HDX) and first-move target (from the coordinator)."""
        return scan_summary(dict(start=self.start_spin.value(), stop=self.stop_spin.value(), step=self.step_spin.value(),
                                 backward=self.bwd_chk.isChecked(), hdx=self.hdx_box.isChecked(),
                                 averages=self.avg_spin.value()))

    def _update_plan(self, *_):
        self.cam_view.setVisible(self.cam_box.isChecked())
        self.live_plot.setVisible(self.hdx_box.isChecked())
        self.update_readiness()
        try:
            n, exposures, pre = self.scan_summary()
        except ValueError:
            self.plan_lbl.setText("Plan: invalid range (stop must be ≥ start)")
            return
        parts = []
        if self.cam_box.isChecked():
            k = self.cam_frames_spin.value()
            parts.append(f"{n * k} camera frame{'' if n * k == 1 else 's'}" + (f" ({k} per point)" if k > 1 else "")
                         + (f" + {k} dark" if self.dark_chk.isChecked() else ""))
        if self.hdx_box.isChecked():
            parts.append(f"{exposures} HDX exposures" +
                         (f" + {self.dark_avg_spin.value()} dark" if self.dark_chk.isChecked() else ""))
        self.plan_lbl.setText(f"Plan: {n} position{'' if n == 1 else 's'}, "
                              f"{', '.join(parts) or 'no channel selected'}. "
                              f"First move: GOTO {pre:g} nm (start − 2 steps, approach from below).")

    def showEvent(self, event):
        super().showEvent(event)
        self.update_readiness()  # Camera tab settings may have changed meanwhile

    def update_readiness(self, *_):
        """Checklist of what the next scan needs; links jump to the tab that fixes a missing item."""
        def line(state, text, link=None):
            color = {"ok": "#4cc38a", "sim": "#e3a43c", "off": "#ef6461", "idle": "#8f9aad"}[state]
            mark = "●" if state in ("ok", "sim") else "○"
            tail = f' &nbsp;<a href="{link}" style="color:#56c2dc">Connect…</a>' if link else ""
            return f'<span style="color:{color}">{mark}</span>&nbsp; {text}{tail}'
        def device(dev):
            return "sim" if dev.is_simulated else "ok"
        lines = []
        if self.mono.is_connected:
            pos = self.mono.position_nm
            lines.append(line(device(self.mono), "Monochromator" + (f" at {pos:g} nm" if pos is not None else
                                                                    " (position unknown)")))
        else:
            lines.append(line("off", "Monochromator — required", "mono"))
        cam_settings = "—"
        if self.cam_box.isChecked() and self.camera_panel is not None:
            client = self.camera_panel.client
            if client is not None:
                lines.append(line("sim" if client.simulated else "ok", "Camera connected"))
            else:
                lines.append(line("idle", "Camera — the scan opens it itself", "camera"))
            c = self.camera_panel  # displayed values only; scan_settings() commits typed text at start
            w, h = c.roi_spins[2].value(), c.roi_spins[3].value()
            cam_settings = (f"{c.exp_spin.value():g} ms · gain {c.gain_spin.value()} · offset {c.offset_spin.value()}\n"
                            f"bin {c.bin_spin.value()} · ROI " + (f"{w}×{h}" if w and h else "full sensor"))
        self.cam_settings_lbl.setText(cam_settings)
        if self.hdx_box.isChecked():
            lines.append(line(device(self.hdx), "HDX connected") if self.hdx.is_connected else
                         line("off", "HDX — required when selected", "hdx"))
        if not self.cam_box.isChecked() and not self.hdx_box.isChecked():
            lines.append(line("off", "Select the camera and/or the HDX channel"))
        self.ready_lbl.setText("<br>".join(lines))

    def _update_folder(self):
        self.folder_lbl.setText(f"Saved folder: {self.run_dir}" if self.run_dir else
                                f"New scans are saved under: {self.data_dir}")

    @property
    def dataframe(self) -> pd.DataFrame:
        if self._df is None:
            self._df = pd.DataFrame(self.rows)
        return self._df

    @property
    def busy(self) -> bool:
        return self.worker is not None or self._loading

    def _schedule_plots(self):
        self._plots_dirty = True
        if not self._plot_timer.isActive():
            self._plot_timer.start()

    def _flush_plots(self):
        if self._plots_dirty:
            self._plots_dirty = False
            draw_plots(self.plots, self.dataframe, self.profiles)
            self._draw_camera_signal()

    def _background(self, fn, on_result, error_title: str, *args):
        """Run a slow load/export off the GUI thread; buttons stay locked, errors are shown to the user."""
        def failed(message):
            self.log_message.emit(f"{error_title}: {message}")
            QMessageBox.critical(self, error_title, message)

        def finished():
            self._loading = False
            self._set_running(self.worker is not None)

        self._loading = True
        self._set_running(self.worker is not None)
        run_task(fn, *args, on_result=on_result, on_error=failed, on_finished=finished)

    def start(self):
        if self._loading or not self.can_start():
            QMessageBox.warning(self, "Device busy", "Stop live acquisition and wait for pending device work before scanning.")
            return
        commit_spinboxes(self)  # use typed values even if Enter was not pressed
        use_cam, use_hdx = self.cam_box.isChecked(), self.hdx_box.isChecked()
        if use_cam and self.camera_panel is None:
            QMessageBox.warning(self, "Camera unavailable", "The Camera tab is required for camera scans.")
            return
        missing = [name for name, needed, dev in (("monochromator (Arduino)", True, self.mono),
                                                  ("HDX spectrometer", use_hdx, self.hdx))
                   if needed and not dev.is_connected]
        if missing:
            QMessageBox.warning(self, "Not ready", "Connect the " + " and the ".join(missing) + " first. "
                                "A motorized scan needs the monochromator; the HDX only when it is selected.")
            return
        camera = self.camera_panel.scan_settings() if use_cam else None
        params = dict(kind="white" if self.white_chk.isChecked() else "sample", start=self.start_spin.value(), stop=self.stop_spin.value(),
                           step=self.step_spin.value(), hdx=use_hdx,
                           averages=self.avg_spin.value() if use_hdx else None,
                           integration_ms=self.int_spin.value() if use_hdx else None, settle_s=self.settle_spin.value(),
                           entrance_slit_um=self.entrance_slit_spin.value() or None,
                           exit_slit_um=self.exit_slit_spin.value() or None,
                           backward=self.bwd_chk.isChecked(),
                           measure_dark=self.dark_chk.isChecked(),
                           dark_averages=self.dark_avg_spin.value() if use_hdx else None,
                           simulation=self.mono.is_simulated,
                           camera=camera, camera_frames=self.cam_frames_spin.value() if use_cam else None,
                           sample=self.sample_edit.text().strip(), note=self.note_edit.text().strip())
        modes = {self.mono.is_simulated, bool(self.simulation_enabled())}
        if use_hdx:
            modes.add(self.hdx.is_simulated)
        if camera is not None:
            modes.add(camera["simulate"])
        try:
            validate_params(params, [c for c, used in (("camera", use_cam), ("hdx", use_hdx)) if used], modes)
        except ValueError as exc:
            QMessageBox.warning(self, getattr(exc, "title", "Invalid scan settings"), str(exc))
            return
        # Fresh operator check for every scan, before any folder, worker or motion exists.
        check = {"mode": "simulation", "confirmed": False} if params["simulation"] else self._confirm_position()
        if check is None:
            self.log_message.emit("Characterization not started: monochromator position not confirmed")
            return
        params["position_check"] = check
        self.params = params
        self.recorded_devices = {"Monochromator": self.mono.port}
        if use_hdx:
            self.recorded_devices["Spectrometer"] = self.hdx.device_info
        self.rows.clear()
        self._df = None
        self.profiles.clear()
        self.table.setRowCount(0)
        self.last_csv = None
        self.run_dir = self.data_dir / f"run_{dt.datetime.now():%Y%m%d_%H%M%S_%f}"
        self.run_dir.mkdir(parents=True, exist_ok=False)
        self.progress.setValue(0)
        self._started = time.monotonic()
        self._plots_dirty = False
        draw_plots(self.plots, pd.DataFrame(), {})
        self._draw_camera_signal()
        self.cam_image.clear()
        self.live_curve.setData([], [])
        self.tabs.setCurrentWidget(self.plots["accuracy"] if use_hdx else self.cam_plot)
        handover = self.camera_panel.begin_scan_handover() if use_cam else None  # stops live preview
        self.worker = CharacterizationWorker(self.mono, self.hdx if use_hdx else None, self.params, self.run_dir, self,
                                             camera_factory=self.camera_factory, camera_handover=handover)
        self.worker.point_done.connect(self._on_point)
        self.worker.status.connect(self.state_lbl.setText)
        self.worker.progress.connect(self._on_progress)
        self.worker.failed.connect(self._on_failed)
        self.worker.ask_user.connect(self._on_ask_user)
        self.worker.finished.connect(self._on_finished)
        self._set_running(True)
        self.log_message.emit("Characterization started: "
                              f"{self.params['start']:g}-{self.params['stop']:g} nm, step {self.params['step']:g} nm")
        self.worker.start()
        self.log_message.emit(f"Raw spectra directory: {self.run_dir}")

    def _confirm_position(self) -> dict | None:
        """Ask the operator to compare the Arduino position with the physical counter; never moves."""
        reported = self.mono.position_nm
        if reported is None:
            QMessageBox.warning(self, "Position unknown",
                                "The monochromator position is unknown. Use POS on the Monochromator tab and compare "
                                "it with the physical counter; correct a mismatch with SET (no motion) before scanning.")
            return None
        # 0 nm is the firmware's HOME / RESET value; it rarely matches the counter.
        reset_note = ("WARNING: 0 nm is what the Arduino reports after HOME or RESET. "
                      "Read the counter and use SET on the Monochromator tab first.\n\n" if reported == 0 else "")
        answer = QMessageBox.question(
            self, "Confirm monochromator position",
            f"{reset_note}The Arduino reports {reported:g} nm.\n\nDoes the physical wavelength counter show the same value?\n\n"
            "If unsure, choose No and check with POS. SET only defines the position; HOME and RESET move the grating.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return None
        return {"mode": "hardware", "confirmed": True, "reported_nm": reported,
                "confirmed_at": dt.datetime.now().astimezone().isoformat(timespec="seconds")}

    def _on_progress(self, i: int, n: int):
        self.progress.setMaximum(n)
        self.progress.setValue(i)
        left = (time.monotonic() - self._started) / i * (n - i) if i else 0
        eta = f"~{left / 60:.0f} min left" if left >= 90 else f"~{left:.0f} s left"
        self.progress.setFormat(f"%v / %m · {eta}" if i < n else "%v / %m")
        self.progress_text.emit(f"Scan {i}/{n} · {eta}" if i < n else f"Scan {i}/{n}")

    def abort(self):
        if self.worker:
            self.worker.abort()
            self.state_lbl.setText("Aborting after current point…")

    def _set_running(self, running: bool):
        locked = running or self._loading  # a scan or a background load/export owns the results
        self.start_btn.setEnabled(not locked)
        self.abort_btn.setEnabled(running)
        self.load_btn.setEnabled(not locked)
        self.load_run_btn.setEnabled(not locked)
        self.camera_review_btn.setEnabled(not locked)  # opens the run picker (current run preselected)
        spectral = bool(self.rows) and "measured_peak" in self.dataframe  # HDX metrics exist
        self.csv_btn.setEnabled(not locked and bool(self.rows))
        self.pdf_btn.setEnabled(not locked and spectral)
        self.envi_btn.setEnabled(not locked and bool(self.params.get("camera")) and self.run_dir is not None)
        self.white_spectra_btn.setEnabled(not locked and self.run_dir is not None and self.params.get("hdx", True))
        for box in self.param_boxes:  # the running scan has its parameters; editing would only mislead
            box.setEnabled(not running)
        if running:
            self.progress.setFormat("%v / %m")
        else:
            self.progress_text.emit("")
        self._update_folder()
        self.running_changed.emit(running)

    def _on_point(self, res: dict, wl, avg):
        frame_path = res.pop("camera_file", None)
        self.rows.append(res)
        self._df = None
        if frame_path is not None:
            self._show_camera_frame(Path(frame_path))
        for key, what in (("saturated_pixels", "HDX"), ("camera_saturated_pixels", "camera")):
            if res.get(key):
                self.log_message.emit(f"{what} saturation at {res['set_wavelength']:g} nm ({res['direction']}): "
                                      f"{res[key]} pixels; derived values may be invalid")
        if wl is not None:  # live spectrum and profiles only exist with the HDX
            self.live_curve.setData(wl, avg)
            self.live_set.setValue(res["set_wavelength"])
            if res["direction"] == "forward" and abs(res["set_wavelength"] / PROFILE_EVERY_NM - round(res["set_wavelength"] / PROFILE_EVERY_NM)) < 1e-6:
                self.profiles[res["set_wavelength"]] = (wl, avg)
        self._append_table_row(res)
        self.table.scrollToBottom()
        self._schedule_plots()

    def _show_camera_frame(self, path: Path):
        """Display a decimated copy of a recorded frame (the raw file is only read)."""
        try:
            frame = np.load(path, mmap_mode="r", allow_pickle=False)
            step = max(1, int(np.ceil(max(frame.shape) / 1000)))
            view = np.asarray(frame[::step, ::step], dtype=np.float32)
        except (OSError, ValueError) as exc:
            self.log_message.emit(f"Camera preview unavailable: {exc}")
            return
        lo, hi = np.percentile(view, (0.5, 99.5))
        self.cam_image.setImage(view, autoLevels=False, levels=(float(lo), float(hi) if hi > lo else float(lo) + 1))

    def _draw_camera_signal(self):
        """Mean raw counts per set wavelength (camera channel), forward and backward separately."""
        pw = self.cam_plot
        pw.clear()
        pw.plotItem.legend.clear()
        df = self.dataframe
        if df.empty or "camera_mean_counts" not in df:
            return
        for direction, color, symbol in (("forward", "#4fc3f7", "o"), ("backward", "#ff8a65", "t")):
            part = df[(df["direction"] == direction) & df["camera_mean_counts"].notna()].sort_values("set_wavelength")
            if len(part):
                pw.plot(part["set_wavelength"].to_numpy(), part["camera_mean_counts"].to_numpy(),
                        pen=pg.mkPen(color, width=2), symbol=symbol, symbolSize=6, symbolBrush=color,
                        name=direction.capitalize())

    def _on_ask_user(self, text: str):
        ok = QMessageBox.question(self, "Operator action", text,
                                  QMessageBox.Ok | QMessageBox.Cancel) == QMessageBox.Ok
        if self.worker is not None:
            self.worker.answer(ok)

    def _on_failed(self, msg: str):
        self.state_lbl.setText(f"ERROR: {msg}")
        self.log_message.emit(f"Characterization failed: {msg}")
        QMessageBox.critical(self, "Characterization failed", msg)

    def _on_finished(self):
        self.worker = None  # first: an unreadable manifest must not leave the controls locked
        if self.run_dir and (self.run_dir / "manifest.json").exists():
            try:
                info = json.loads((self.run_dir / "manifest.json").read_text())
                self.params = info["parameters"]
                self.recorded_devices = info["devices"]
            except (OSError, ValueError, KeyError) as exc:
                self.log_message.emit(f"Run manifest could not be read: {exc}")
        self._plot_timer.stop()
        self._flush_plots()  # final, complete drawing
        self._set_running(False)
        if self.rows:
            self._show_summary()
            try:
                self.last_csv = self.save_csv(self.summary_path())
                self.log_message.emit(f"Results auto-saved to {self.last_csv}")
            except Exception as exc:
                self.log_message.emit(f"Auto-save failed: {exc}")

    def _append_table_row(self, res: dict):
        r = self.table.rowCount()
        self.table.insertRow(r)
        for c, key in enumerate(self.TABLE_COLS):
            v = res.get(key)
            self.table.setItem(r, c, QTableWidgetItem(f"{v:.4f}" if isinstance(v, float) else str(v)))

    def summary_path(self) -> Path:
        """Derived results go next to the run folder, never inside it (raw data only there)."""
        return self.run_dir.parent / f"{self.run_dir.name}_summary.csv"

    def _show_summary(self):
        df = self.dataframe
        if "measured_peak" not in df:  # camera-only run: no spectral metrics
            sat = df["camera_saturated_pixels"].fillna(0) if "camera_saturated_pixels" in df else pd.Series(dtype=float)
            lines = [f"Points: {len(df)}", f"Camera frames: {int(df['camera_mean_counts'].notna().sum()) if 'camera_mean_counts' in df else 0}",
                     f"Frames with saturation: {int((sat > 0).sum())}"]
            if "camera_mean_counts" in df and df["camera_mean_counts"].notna().any():
                lines.append(f"Mean counts: {df['camera_mean_counts'].min():.1f} – {df['camera_mean_counts'].max():.1f}")
            self.summary_lbl.setText("\n".join(lines))
            return
        s = summarize(df)
        def f(k, d=3):
            v = s.get(k)
            return "n/a" if v is None or not np.isfinite(v) else f"{v:.{d}f}"
        lines = [f"Points: {s.get('n_points')}" + (f" ({s['n_saturated']} saturated, left out of error/FWHM)"
                                                  if s.get("n_saturated") else ""),
                 f"Mean error: {f('mean_error_nm')} nm",
                 f"Max |error|: {f('max_abs_error_nm')} nm",
                 f"RMSE: {f('rmse_nm')} nm",
                 f"MAE: {f('mae_nm')} nm",
                 f"Mean FWHM: {f('mean_fwhm_nm')} nm",
                 f"FWHM range: {f('min_fwhm_nm')} – {f('max_fwhm_nm')} nm",
                 f"Repeatability σ: {f('repeatability_mean_std_nm', 4)} nm"]
        if "hysteresis_mean_nm" in s:
            lines.append(f"Fwd−Bwd: {f('hysteresis_mean_nm')} nm")
        self.summary_lbl.setText("\n".join(lines))

    def save_csv(self, path: Path) -> Path:
        if path.suffix.lower() != ".csv":
            raise ValueError("CSV export requires a .csv path; raw files cannot be overwritten")
        if (path.parent / "manifest.json").exists():
            raise ValueError("Choose a folder outside the acquisition run; run folders hold raw data only")
        df = self.dataframe
        base = CSV_COLUMNS if "measured_peak" in df else ["set_wavelength"]
        cols = base + [c for c in ("direction", "peak_mean_nm", "peak_std_nm", "reported_position", "saturated_pixels",
                                   "camera_mean_counts", "camera_saturated_pixels") if c in df]
        path.parent.mkdir(parents=True, exist_ok=True)
        df[cols].to_csv(path, index=False, float_format="%.5f")
        return path

    def export_csv_dialog(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export CSV", str(self.last_csv or self.data_dir / "results.csv"),
                                              "CSV (*.csv)")
        if path:
            try:
                self.last_csv = self.save_csv(Path(path))
                self.log_message.emit(f"CSV exported to {path}")
            except Exception as exc:
                QMessageBox.critical(self, "Export failed", str(exc))

    def _choose_white(self):
        path = RunPicker.choose(self.data_dir, self, kind="white", title="Choose white-reference run", camera_only=False,
                                current=Path(self.white_path.text()) if self.white_path.text().strip() else None)
        if path:
            self.white_path.setText(str(path))

    def review_camera(self):
        """Pick a verified camera run (current one preselected) and open the read-only ROI review."""
        path = RunPicker.choose(self.data_dir, self, current=self.run_dir, title="Review camera run")
        if path is None:
            return
        white = self.white_path.text().strip()
        chosen, dark = self._separate_dark(path, "show raw counts without dark subtraction")
        if not chosen:
            return
        tolerance = self.temp_tolerance.value()

        def load():  # a dark at another temperature is not an error here: the operator may skip it
            try:
                load_camera_run(Path(path), tolerance, Path(dark) if dark else None)
            except TemperatureMismatch as exc:
                return str(exc)
            return None

        def opened(mismatch):
            if mismatch is not None and QMessageBox.question(
                    self, "Camera dark does not match", f"{mismatch}\n\nOpen the review without dark subtraction "
                    "(raw counts; white correction not available)?") != QMessageBox.Yes:
                return
            try:  # without the dark the frames were not all checked yet: report, do not fail silently
                review = CameraReview(path, self, tolerance, Path(white) if white else None, dark, mismatch is None)
            except Exception as exc:
                QMessageBox.critical(self, "Cannot review camera scan", str(exc))
                return
            review.exec()

        # The hashing load runs off the GUI thread; the dialog opens once the run is known to be readable.
        self._background(load, opened, "Cannot review camera scan")

    def _separate_dark(self, run: Path, without: str) -> tuple[bool, Path | None]:
        """For a run without its own camera dark, offer a separately recorded dark run.
        Returns (go on, dark run or None); (False, None) when the operator cancels the choice."""
        try:
            has_dark = "camera_dark" in json.loads((Path(run) / "manifest.json").read_text()).get("references", {})
        except (OSError, ValueError):
            return True, None  # unreadable manifest: the review/export reports the actual error
        if has_dark or QMessageBox.question(
                self, "No camera dark", "This run has no camera dark. Use a separately recorded dark "
                f"(Camera tab → Take Dark, same settings)?\n\nNo: {without}.") != QMessageBox.Yes:
            return True, None
        dark = RunPicker.choose(self.data_dir, self, kind="camera_dark", title="Choose camera dark run",
                                camera_only=False)
        return dark is not None, dark

    def load_run(self):
        path = QFileDialog.getExistingDirectory(self, "Open verified run", str(self.data_dir))
        if path:
            self._background(lambda: load_results(Path(path), include_camera=True),
                             lambda result: self._show_run(Path(path), *result), "Cannot open run")

    def _show_run(self, path: Path, manifest, rows, profiles, problems):
        self.run_dir = path
        self.params = manifest["parameters"]
        self.recorded_devices = manifest["devices"]
        self.rows.clear()
        self.profiles.clear()
        self.table.setRowCount(0)
        for row in rows:
            self.rows.append(row)
            self._append_table_row(row)
        self._df = None
        self.profiles.update(profiles)
        self.last_csv = None
        self._plots_dirty = True
        self._flush_plots()
        if "measured_peak" not in self.dataframe:
            self.tabs.setCurrentWidget(self.cam_plot)
        if rows:
            self._show_summary()
        self.state_lbl.setText(f"Recovered {len(rows)} complete points; run {manifest['status']}"
                               + (f"; sample: {manifest['sample']}" if manifest.get("sample") else ""))
        if problems:
            QMessageBox.warning(self, "Recovery details", "\n".join(problems))

    def load_csv(self):
        path, _ = QFileDialog.getOpenFileName(self, "Load results", str(self.data_dir), "CSV (*.csv)")
        if not path:
            return
        try:
            df = pd.read_csv(path)
            # Camera-only runs have no spectral columns; HDX results need all of them.
            required = CSV_COLUMNS if set(CSV_COLUMNS[1:]) & set(df.columns) else ["set_wavelength"]
            missing = set(required) - set(df.columns)
            if missing:
                raise ValueError(f"Missing columns: {', '.join(sorted(missing))}")
            if "direction" not in df:
                df["direction"] = "forward"
            self.rows = df.to_dict("records")
            self._df = None
            self.profiles.clear()  # raw spectra are not stored in the CSV
            self.last_csv = Path(path)
            # <run>_summary.csv sits next to its run
            sibling = Path(path).parent / Path(path).name.removesuffix("_summary.csv")
            self.run_dir = sibling if Path(path).name.endswith("_summary.csv") and sibling.is_dir() else None
            info_path = self.run_dir / "manifest.json" if self.run_dir else None
            info = json.loads(info_path.read_text()) if info_path and info_path.exists() else {}
            vals = df["set_wavelength"]
            self.params = dict(start=vals.min(), stop=vals.max(),
                               step=float(np.median(np.diff(np.unique(vals)))) if len(vals) > 1 else 0,
                               averages=None, integration_ms=None, settle_s=None,
                               backward=bool((df["direction"] == "backward").any()), simulation=None)
            self.params.update(info.get("parameters", {}))
            self.recorded_devices = info.get("devices", {})
            self.table.setRowCount(0)
            for res in self.rows:
                self._append_table_row(res)
            self._plots_dirty = True
            self._flush_plots()
            self._show_summary()
            self._set_running(False)
            self.log_message.emit(f"Loaded {len(df)} rows from {path}")
        except Exception as exc:
            QMessageBox.critical(self, "Load failed", str(exc))

    def generate_pdf(self, path: Path | None = None, interactive: bool = True) -> Path | None:
        if not self.rows:
            return None
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        try:
            df = self.dataframe
            images = export_plots(df, self.profiles, self.report_dir / "plots", stamp)
            dev = {k: json.dumps(v) if isinstance(v, dict) else v for k, v in self.recorded_devices.items()}
            out = generate_report(path or self.report_dir / f"spectral_report_{stamp}.pdf", self.params,
                                  summarize(df), images, str(self.last_csv) if self.last_csv else None, dev)
        except Exception as exc:
            self.log_message.emit(f"Report generation failed: {exc}")
            if interactive:
                QMessageBox.critical(self, "Report failed", str(exc))
            return None
        self.log_message.emit(f"PDF report written to {out}")
        if interactive:
            QMessageBox.information(self, "Report generated", f"Report saved to:\n{out}")
        return out

    def export_white_spectra(self):
        if not self.run_dir or not self.white_path.text().strip():
            QMessageBox.warning(self, "White reference required", "Choose a verified white-reference run first.")
            return
        run, white = self.run_dir, Path(self.white_path.text())
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")

        def done(path):
            self.last_white_spectra = path
            self.log_message.emit(f"White-normalized spectra: {path}")
        self._background(export_white_spectra, done, "Export failed",
                         run, white, run.parent / f"{run.name}_normalized_{stamp}")

    def export_cube(self):
        """ENVI cube from the run's verified RAW16 frames (forward scan); raw files stay untouched."""
        chosen, dark = self._separate_dark(self.run_dir, "export raw counts without dark subtraction")
        if not chosen:
            return
        run, tolerance = self.run_dir, self.temp_tolerance.value()
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")  # a new folder: earlier cubes are kept
        white = Path(self.white_path.text()) if self.white_path.text().strip() else None

        def done(hdr):
            self.last_cube = hdr
            self.log_message.emit(f"ENVI cube written to {hdr}")
        self._background(lambda: export_envi(run, run.parent / f"{run.name}_envi_{stamp}", white_session=white,
                                             temperature_tolerance_c=tolerance, dark_session=dark),
                         done, "ENVI export failed")
