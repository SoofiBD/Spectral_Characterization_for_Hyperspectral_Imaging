"""Read-only review of verified camera scans: common-scale frames, two ROIs, ratio, export.

Calculations live in analysis.roi_analysis. Raw frames are memory-mapped read-only.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import numpy as np
import pyqtgraph as pg
import pyqtgraph.exporters
from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QFileDialog, QHBoxLayout, QHeaderView, QLabel, QMenu, QMessageBox, QPushButton,
                               QSizePolicy, QSlider, QSplitter, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from analysis import roi_analysis as ra
from gui.workers import run_task

# Categorical slots 1-3 of the dataviz reference palette, dark steps (validated on PLOT_BG: lightness band,
# CVD and normal-vision separation, 3:1 contrast). "flag" is a status colour, always with a ring marker.
COLORS = {"a": "#338ced", "b": "#e76624", "ratio": "#00a888", "flag": "#eb6263", "pixel": "#a8a8a8"}
PLOT_BG = "#191919"

class RunPicker(QDialog):
    """List run manifests from the data folder, with a file picker for other locations."""
    COLUMNS = ("Run", "Sample", "Created (UTC)", "Status", "Kind", "Channels", "Points", "Camera", "Range (nm)",
               "Directions", "Camera dark")

    def __init__(self, data_dir: Path, parent=None, kind: str | None = None, current: Path | None = None,
                 title: str = "Choose run", camera_only: bool = True):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(980, 460)
        self.data_dir, self.kind, self.selected = Path(data_dir), kind, None
        self.current = Path(current).resolve() if current else None
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"Runs in {self.data_dir}" + (f" — kind: {kind}" if kind else "")))
        self.camera_only = QCheckBox("Only runs with camera frames", checked=camera_only)
        self.camera_only.toggled.connect(self.refresh)
        layout.addWidget(self.camera_only)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.doubleClicked.connect(self.accept)
        layout.addWidget(self.table, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        browse = buttons.addButton("Browse…", QDialogButtonBox.ActionRole)
        browse.clicked.connect(self._browse)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.refresh()

    def refresh(self):
        runs = ra.list_runs(self.data_dir)
        if self.kind:
            runs = [r for r in runs if r["kind"] == self.kind or r["error"]]
        if self.camera_only.isChecked():
            runs = [r for r in runs if r["camera_points"]]
        self.runs = runs
        self.table.setRowCount(0)
        for r in runs:
            row = self.table.rowCount()
            self.table.insertRow(row)
            span = "" if r["range_nm"] is None else f"{r['range_nm'][0]:g}–{r['range_nm'][1]:g}"
            status = f"unreadable: {r['error']}" if r["error"] else r["status"]
            values = (r["name"], r["sample"], (r["created_utc"] or "")[:19], status, r["kind"] or "", "+".join(r["channels"]),
                      r["points"], r["camera_points"], span, "+".join(r["directions"]),
                      "yes" if r["camera_dark"] else "no")
            for col, value in enumerate(values):
                self.table.setItem(row, col, QTableWidgetItem(str(value)))
        rows = [i for i, r in enumerate(runs) if self.current is not None and Path(r["path"]).resolve() == self.current]
        if rows or runs:
            self.table.selectRow(rows[0] if rows else 0)

    def _browse(self):
        path = QFileDialog.getExistingDirectory(self, "Choose run folder", str(self.data_dir))
        if path:
            self.selected = Path(path)
            super().accept()

    def accept(self):
        row = self.table.currentRow()
        if self.selected is None and 0 <= row < len(self.runs):
            if self.runs[row]["error"]:
                QMessageBox.warning(self, "Unreadable run", self.runs[row]["error"])
                return
            self.selected = Path(self.runs[row]["path"])
        if self.selected is not None:
            super().accept()

    @classmethod
    def choose(cls, data_dir, parent=None, **kw) -> Path | None:
        dialog = cls(data_dir, parent, **kw)
        return dialog.selected if dialog.exec() == QDialog.Accepted else None

class CameraReview(QDialog):
    """Image coordinates are full-resolution pixels of the stored frame; pyqtgraph downsamples only
    the drawing when zoomed out, so zooming in shows and selects single pixels."""

    def __init__(self, root: Path, parent=None, temperature_tolerance_c: float = 2.0,
                 white_root: Path | None = None):
        super().__init__(parent)
        self.run = ra.load_camera_run(Path(root), temperature_tolerance_c)
        self._dark_f32: dict[int, tuple] = {}
        self.root = self.run.root
        self.white, white_note = None, ""
        if white_root:
            try:
                self.white = ra.load_camera_run(Path(white_root), temperature_tolerance_c)
                ra.check_white(self.run, self.white)
                missing = {(p["direction"], p["target_nm"]) for p in self.run.points} - {
                    (p["direction"], p["target_nm"]) for p in self.white.points}
                if missing:
                    raise ValueError(f"it lacks {len(missing)} sample wavelength/direction pair(s)")
                white_note = f"White reference: {self.white.root.name}"
            except Exception as exc:
                self.white, white_note = None, f"White reference not used: {exc}"
        self.setWindowTitle(f"Camera scan review — {self.root.name}")
        self.resize(1360, 900)
        layout = QVBoxLayout(self)
        notes = [self._dark_summary() if self.run.has_dark else
                 "No camera dark: signals are RAW counts including the camera offset and dark current; "
                 "white correction is not available."]
        m = self.run.manifest
        if m.get("sample") or m.get("note"):
            notes.insert(0, f"Sample: {m.get('sample') or '—'}" + (f"   Note: {m['note']}" if m.get("note") else ""))
        repeats = m.get("parameters", {}).get("camera_frames", 1)
        if repeats > 1:
            notes.append(f"Each wavelength shows the mean of its {repeats} recorded frames.")
        notes.append("Zoom in (mouse wheel) to see single pixels; ROI statistics use every pixel.")
        if self.run.problems:
            notes.append(f"Only verified frames are used; {len(self.run.problems)} recovery warning(s).")
        if self.run.max_intensity is None:
            notes.append("Camera saturation level unknown: saturation is not checked.")
        if white_note:
            notes.append(white_note)
        self.info = QLabel("   ·   ".join(notes))
        self.info.setWordWrap(True)
        self.info.setStyleSheet("color: palette(placeholder-text);")
        self.info.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

        self.mode = QComboBox()
        self.n_unmatched = sum(self._unmatched(i) for i in range(len(self.run.points)))
        self.mode.addItem((f"Counts ({self.n_unmatched} frames without a matching dark omitted)" if self.n_unmatched
                           else "Dark-subtracted counts") if self.run.has_dark else "Raw counts (no dark)", "counts")
        if self.white is not None:
            self.mode.addItem("White-corrected (relative reflectance)", "white")
        roi_menu, export_menu = QMenu(self), QMenu(self)
        roi_menu.addAction("Load ROI…", self.load_roi)
        roi_menu.addAction("Save ROI preset…", self.save_preset)
        export_menu.addAction("Export analysis…", self.save)
        self.pixel_btn = QAction("Export pixel spectrum…", self)
        self.pixel_btn.setEnabled(False)
        self.pixel_btn.setToolTip("Click a pixel in the image first")
        self.pixel_btn.triggered.connect(self.export_pixel_dialog)
        export_menu.addAction(self.pixel_btn)
        top = QHBoxLayout()
        top.addWidget(self.info, 1)
        top.addWidget(self.mode)
        for text, menu in (("ROI", roi_menu), ("Export", export_menu)):
            button = QPushButton(text)
            button.setMenu(menu)
            top.addWidget(button)
        layout.addLayout(top)

        # Left: image, values at the current wavelength, pixel readout.
        self.image_plot = pg.PlotWidget(background=PLOT_BG)
        self.image_plot.setAspectLocked(True)
        self.image_plot.invertY(True)  # same orientation as the Camera tab
        self.image_plot.getPlotItem().hideAxis("bottom")
        self.image_plot.getPlotItem().hideAxis("left")
        self.image = pg.ImageItem(axisOrder="row-major")
        self.image.setAutoDownsample(True)  # drawing only; the image holds every pixel
        self.image_plot.addItem(self.image)
        dh, dw = self.run.shape
        # A dropped ROI is analysed in the background after a short pause; _request drops stale results.
        self._request = 0
        self._roi_timer = QTimer(self, singleShot=True, interval=150)
        self._roi_timer.timeout.connect(self._analyze_async)
        self.finished.connect(self._cancel_analysis)
        self.rois = []
        for name, x in (("a", dw * .3), ("b", dw * .6)):
            roi = pg.RectROI((x, dh * .4), (dw * .1, dh * .1),
                             pen=pg.mkPen(COLORS[name], width=2), movable=True, resizable=True,
                             maxBounds=QRectF(0, 0, dw, dh))
            self.image_plot.addItem(roi)
            pg.TextItem(name.upper(), color=COLORS[name], anchor=(0, 1)).setParentItem(roi)
            roi.sigRegionChangeFinished.connect(self._roi_timer_start)
            self.rois.append(roi)
        self.image_plot.scene().sigMouseMoved.connect(self._mouse_moved)
        self.image_plot.scene().sigMouseClicked.connect(self._mouse_clicked)
        self.pixel: tuple[int, int] | None = None  # full-resolution pixel whose spectrum is plotted
        self.pixel_rows: list[dict] = []
        self.cards = {}
        cards = QHBoxLayout()
        for key in ("a", "b", "ratio"):
            card = self.cards[key] = QLabel()
            card.setTextFormat(Qt.RichText)
            card.setStyleSheet("background: palette(alternate-base); border-radius: 6px; padding: 6px 10px;")
            cards.addWidget(card, 1)
        self.pixel_lbl = QLabel("Point at the image to read a pixel; click to plot its spectrum.")
        self.pixel_lbl.setWordWrap(True)
        self.pixel_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(self.image_plot, 1)
        left_layout.addLayout(cards)
        left_layout.addWidget(self.pixel_lbl)

        # Right: spectrum and ratio share the wavelength axis and a draggable cursor at the shown frame.
        self.signal_plot = pg.PlotWidget(background=PLOT_BG)
        self.ratio_plot = pg.PlotWidget(background=PLOT_BG)
        self.ratio_plot.setXLink(self.signal_plot)
        self.ratio_plot.setLabel("bottom", "Set wavelength (nm)")
        self.signal_plot.getPlotItem().hideAxis("bottom")
        self.cursors = []
        for plot in (self.signal_plot, self.ratio_plot):
            plot.getAxis("left").enableAutoSIPrefix(False)
            plot.showGrid(x=True, y=True, alpha=0.12)
            cursor = pg.InfiniteLine(angle=90, movable=True, pen=pg.mkPen("#e8e8e8", width=1),
                                     hoverPen=pg.mkPen("#ffffff", width=2),
                                     label="{value:g} nm" if plot is self.signal_plot else None,
                                     labelOpts={"position": 0.96, "color": "#e8e8e8",
                                                "fill": pg.mkBrush(40, 40, 40, 220)})
            cursor.sigPositionChangeFinished.connect(self._cursor_moved)
            plot.addItem(cursor, ignoreBounds=True)
            self.cursors.append(cursor)
            plot.scene().sigMouseClicked.connect(lambda event, plot=plot: self._plot_clicked(plot, event))
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(2)
        right_layout.addWidget(self.signal_plot, 3)
        right_layout.addWidget(self.ratio_plot, 2)
        split = QSplitter(Qt.Horizontal)
        split.addWidget(left)
        split.addWidget(right)
        split.setSizes([560, 760])
        layout.addWidget(split, 1)

        # Bottom: wavelength stepper, frame details, summary and flags.
        self.choice = QComboBox()
        for point in self.run.points:
            self.choice.addItem(f"{point['target_nm']:g} nm  {point['direction']}")
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, len(self.run.points) - 1)
        prev_btn, next_btn = QPushButton("◀"), QPushButton("▶")
        for button, step in ((prev_btn, -1), (next_btn, 1)):
            button.setFixedWidth(36)
            button.setAutoRepeat(True)
            button.clicked.connect(lambda _=False, step=step: self.slider.setValue(self.slider.value() + step))
        stepper = QHBoxLayout()
        stepper.addWidget(prev_btn)
        stepper.addWidget(self.slider, 1)
        stepper.addWidget(next_btn)
        stepper.addWidget(self.choice)
        layout.addLayout(stepper)
        self.frame_lbl = QLabel()
        self.frame_lbl.setStyleSheet("color: palette(placeholder-text);")
        layout.addWidget(self.frame_lbl)
        self.warning = QLabel()
        self.warning.setWordWrap(True)
        self.warning.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.warning)

        self.choice.currentIndexChanged.connect(self.show_frame)
        self.choice.currentIndexChanged.connect(self.slider.setValue)
        self.slider.valueChanged.connect(self.choice.setCurrentIndex)
        self.mode.currentIndexChanged.connect(self.update_curves)
        # One common display scale from the matched frames (display only; sampled every 32 px). Unmatched raw
        # frames would blow it up: show_frame gives them their own level.
        top = [self._level(i, sample=True) for i in range(len(self.run.frames)) if not self._unmatched(i)]
        self.levels = (0.0, max(1.0, max(top, default=0.0)))
        self.rows: list[dict] = []
        self.show_frame(0)
        self.update_curves()

    def _dark_summary(self) -> str:
        labels = [self.run.dark_label(i) for i in range(len(self.run.points))]
        used = ", ".join(f"{n} {k}" for k, n in sorted((k, labels.count(k)) for k in set(labels) - {"none"}))
        return f"Dark per frame: {used or 'none'}" + (
            f", {labels.count('none')} without a matching dark (flagged)" if "none" in labels else "")

    def _unmatched(self, index: int) -> bool:
        return self.run.has_dark and self.run.darks[index] is None

    def _level(self, index: int, sample: bool = False) -> float:
        """99.5 % display level of one frame minus its dark; sample=True reads every 32nd pixel only."""
        step = slice(None, None, 32) if sample else slice(None)
        dark = self.run.darks[index]
        signal = np.asarray(self.run.frames[index][step, step], dtype=np.float32)
        if dark is not None:
            signal = signal - np.asarray(dark[step, step], dtype=np.float32)
        return float(np.percentile(signal, 99.5))

    def _dark(self, index: int):
        """Dark of one frame as float32 for display (0 when it has none); converted per frame shown, not up front."""
        dark = self.run.darks[index]
        if dark is None:
            return np.broadcast_to(np.float32(0), self.run.shape)
        cached = self._dark_f32.get(id(dark))  # darks are shared between points; the entry keeps `dark` alive
        if cached is None:
            cached = self._dark_f32[id(dark)] = (dark, np.asarray(dark, dtype=np.float32))
        return cached[1]

    def show_frame(self, index: int):
        if not 0 <= index < len(self.run.frames):
            return
        frame = np.asarray(self.run.frames[index], dtype=np.float32)
        unmatched = self._unmatched(index)
        levels = (0.0, max(1.0, self._level(index, sample=True))) if unmatched else self.levels
        self.image.setImage(frame - self._dark(index), autoLevels=False, levels=levels)
        p = self.run.points[index]
        cam = p["camera"]
        reported = p.get("reported_nm")
        self.frame_lbl.setText(
            f"#{p['index']}  {p['direction']}  set {p['target_nm']:g} nm"
            + (f"  (reported {reported:g} nm)" if reported is not None else "")
            + f"   T {cam.get('temperature_c')} °C   saturated px in frame: {cam.get('saturated_pixels')}"
            + (f"   NO MATCHING DARK (raw counts)   own display scale 0–{levels[1]:.0f} counts" if unmatched else
               f"   common display scale 0–{levels[1]:.0f} counts"
               + (f"   dark: {self.run.dark_label(index)}" if self.run.has_dark else "")))
        for cursor in self.cursors:
            cursor.setValue(p["target_nm"])  # emits only sigPositionChanged (updates the label), not ...Finished
        self._update_cards()

    def _update_cards(self):
        """Values of the shown frame: A, B and A/B (or reflectance), read from the analysed rows."""
        index = self.choice.currentIndex()
        if not 0 <= index < len(self.run.points):
            return
        p = self.run.points[index]
        row = next((r for r in self.rows if r["index"] == p["index"] and r["direction"] == p["direction"]), None)
        white = self.white_mode
        keys = {"a": "a_reflectance" if white else "a_mean", "b": "b_reflectance" if white else "b_mean",
                "ratio": "reflectance_ratio_a_b" if white else "ratio_a_b"}
        names = {"a": "A", "b": "B", "ratio": "A / B"}
        for key, card in self.cards.items():
            value = None if row is None else row.get(keys[key])
            err = None if row is None else row.get(keys[key].removesuffix("_mean") + "_sem")
            digits = 3 if key == "ratio" or white else 1
            text = "—" if value is None or not np.isfinite(value) else f"{value:.{digits}f}" + (
                f" ± {err:.{digits}f}" if err is not None and np.isfinite(err) else "")
            card.setText(f"<span style='color:{COLORS[key]}'>■</span> {names[key]} at {p['target_nm']:g} nm"
                         f"<br><span style='font-size:15pt'>{text}</span>")

    def _nearest_index(self, nm: float) -> int:
        """Frame closest to nm, preferring the direction of the frame shown now."""
        current = self.run.points[self.choice.currentIndex()]["direction"]
        return min(range(len(self.run.points)), key=lambda i: (
            abs(self.run.points[i]["target_nm"] - nm), self.run.points[i]["direction"] != current))

    def _cursor_moved(self, cursor):
        self.slider.setValue(self._nearest_index(cursor.value()))
        self.show_frame(self.choice.currentIndex())  # snaps the cursor back onto a measured wavelength

    def _plot_clicked(self, plot, event):
        if event.button() != Qt.LeftButton or not plot.sceneBoundingRect().contains(event.scenePos()):
            return
        self.slider.setValue(self._nearest_index(plot.getViewBox().mapSceneToView(event.scenePos()).x()))

    def _mouse_moved(self, pos):
        point = self.image_plot.getViewBox().mapSceneToView(pos)
        self.read_pixel(point.x(), point.y())

    def _mouse_clicked(self, event):
        point = self.image_plot.getViewBox().mapSceneToView(event.scenePos())
        self.select_pixel(point.x(), point.y())

    def _pixel_at(self, xd: float, yd: float) -> tuple[int, int] | None:
        h, w = self.run.shape
        if not (0 <= xd < w and 0 <= yd < h):
            return None
        return int(xd), int(yd)

    def select_pixel(self, xd: float, yd: float) -> list[dict]:
        """Plot the spectrum of the stored pixel at image position (xd, yd)."""
        pixel = self._pixel_at(xd, yd)
        if pixel is None:
            return []
        self.pixel = pixel
        self.pixel_btn.setEnabled(True)
        self.update_curves()
        return self.pixel_rows

    def read_pixel(self, xd: float, yd: float) -> str | None:
        """Readout of the stored pixel at image position (xd, yd). Raw files are only read."""
        index = self.choice.currentIndex()
        pixel = self._pixel_at(xd, yd)
        if pixel is None or not 0 <= index < len(self.run.frames):
            return None
        x, y = pixel
        # float: with repeat frames raw (and dark) are means of the repeats
        dark_frame = self.run.darks[index]
        raw, dark = float(self.run.frames[index][y, x]), 0.0 if dark_frame is None else float(dark_frame[y, x])
        saturated = self.run.max_intensity is not None and raw >= self.run.max_intensity
        text = (f"{ra.describe_pixel(self.run.manifest['camera_settings'], self.run.shape, x, y)}: "
                + (f"raw {raw:g}, dark n/a — no matching dark (frame not dark-subtracted)" if self._unmatched(index) else
                    f"raw {raw:g}, dark {dark:g}, signal {raw - dark:g}") + ("  SATURATED" if saturated else ""))
        self.pixel_lbl.setText(text)
        return text

    def roi_box(self, roi) -> ra.Box:
        x, y = roi.pos()
        w, h = roi.size()
        height, width = self.run.shape
        x0, y0 = max(0, int(round(x))), max(0, int(round(y)))
        x1, y1 = min(width, int(round(x + w))), min(height, int(round(y + h)))
        if x1 <= x0 or y1 <= y0:
            raise ValueError("Each selected region must contain pixels inside the image")
        return x0, y0, x1, y1

    def boxes(self):
        return tuple(self.roi_box(roi) for roi in self.rois)

    def set_boxes(self, boxes):
        for roi, (x0, y0, x1, y1) in zip(self.rois, ra.check_boxes(boxes, self.run.shape)):
            roi.setPos((x0, y0), update=False, finish=False)
            roi.setSize((x1 - x0, y1 - y0), finish=False)
        self.update_curves()

    @property
    def white_mode(self) -> bool:
        return self.mode.currentData() == "white"

    def _roi_timer_start(self, *_):
        self._roi_timer.start()  # restarts: only the last drop of a quick series is analysed

    def _cancel_analysis(self, *_):
        self._roi_timer.stop()
        self._request += 1

    def _analyze_async(self):
        """ROI drop: read the frames in a worker thread; a newer request makes this result stale."""
        self._request += 1
        request = self._request
        try:
            boxes = self.boxes()
        except ValueError as exc:
            self._show_rows(None, str(exc))
            return
        self.warning.setText("Analysing ROIs…")
        run_task(ra.analyze, self.run, boxes, self.white,
                 on_result=lambda rows: request == self._request and self._show_rows(rows),
                 on_error=lambda msg: request == self._request and self._show_rows(None, msg))

    def update_curves(self):
        """Analyse now (frame/mode/pixel changes, loaded presets); cancels a pending ROI analysis."""
        self._cancel_analysis()
        try:
            self._show_rows(ra.analyze(self.run, self.boxes(), self.white))
        except ValueError as exc:
            self._show_rows(None, str(exc))

    def _show_rows(self, rows: list[dict] | None, error: str = ""):
        for plot in (self.signal_plot, self.ratio_plot):
            for item in [i for i in plot.getPlotItem().items if i not in self.cursors]:
                plot.removeItem(item)
        for plot in (self.signal_plot, self.ratio_plot):
            if plot.getPlotItem().legend is not None:
                plot.getPlotItem().legend.clear()
        if rows is None:
            self.rows = []
            self.warning.setText(error)
            self._update_cards()
            return
        self.rows = rows
        white = self.white_mode
        a, b = ("a_reflectance", "b_reflectance") if white else ("a_mean", "b_mean")
        r = "reflectance_ratio_a_b" if white else "ratio_a_b"
        self.signal_plot.setLabel("left", "Relative reflectance" if white else
                                ("Counts/px (dark-subtracted; unmatched frames omitted)" if self.n_unmatched else "Counts/px")
                                if self.run.has_dark else "Raw counts/px (no dark)")
        self.ratio_plot.setLabel("left", "A / B" + (" (white-corrected)" if white else ""))
        legend = self.signal_plot.getPlotItem().legend or self.signal_plot.addLegend(offset=(10, 10))
        legend.setLabelTextColor("#e8e8e8")
        directions = {x["direction"] for x in self.rows}
        ratios = []
        for direction, style in (("forward", Qt.SolidLine), ("backward", Qt.DashLine)):
            subset = sorted((x for x in self.rows if x["direction"] == direction), key=lambda x: x["target_nm"])
            if not subset:
                continue
            nm = np.array([x["target_nm"] for x in subset], dtype=float)
            flagged = np.array([bool(x["flags"]) for x in subset])
            suffix = f" {direction}" if len(directions) > 1 else ""
            for key, plot, color, name in ((a, self.signal_plot, COLORS["a"], "A"),
                                           (b, self.signal_plot, COLORS["b"], "B"),
                                           (r, self.ratio_plot, COLORS["ratio"], "A / B")):
                y = np.array([x[key] for x in subset], dtype=float)
                err = np.array([x[key.removesuffix("_mean") + "_sem"] for x in subset], dtype=float)
                self._band(plot, nm, y, err, color)
                plot.plot(nm, y, pen=pg.mkPen(color, width=2, style=style), connect="finite",
                          name=name + suffix if plot is self.signal_plot else None)
                finite = np.isfinite(y)
                alone = finite & ~np.r_[False, finite[:-1]] & ~np.r_[finite[1:], False]
                if alone.any():  # a point without finite neighbours has no line segment: mark it
                    plot.plot(nm[alone], y[alone], pen=None, symbol="o", symbolSize=7, symbolBrush=color,
                              symbolPen=pg.mkPen(PLOT_BG, width=2))
                bad = flagged & finite
                if bad.any():  # status marker: a red ring, never colour alone (the flags line names the reason)
                    plot.plot(nm[bad], y[bad], pen=None, symbol="o", symbolSize=9, symbolBrush=PLOT_BG,
                              symbolPen=pg.mkPen(COLORS["flag"], width=2))
                if plot is self.ratio_plot:
                    ratios.extend(y[np.isfinite(y)])
        if ratios:  # keep 1.0 (A = B) in view so small scatter is not drawn as large swings
            lo, hi = min(min(ratios), 1.0), max(max(ratios), 1.0)
            pad = max(0.02, 0.15 * (hi - lo))
            self.ratio_plot.setYRange(lo - pad, hi + pad, padding=0)
        self.ratio_plot.addItem(pg.InfiniteLine(1.0, angle=0, pen=pg.mkPen("#6a6a6a", style=Qt.DashLine)),
                                ignoreBounds=True)
        nm_all = [x["target_nm"] for x in self.rows]
        if nm_all:
            span = max(nm_all) - min(nm_all) or 1.0
            self.signal_plot.setXRange(min(nm_all) - 0.01 * span, max(nm_all) + 0.01 * span, padding=0)
        self._draw_pixel_spectrum(white)
        pairs = ra.forward_backward(self.rows, r)
        s = ra.summary(self.rows, pairs, r)

        def pct(v):
            return "n/a" if v is None else f"{100 * v:.2f}%"
        z = s["max_abs_ratio_z"]
        text = [f"{s['points']} points; {s['points_with_flags']} flagged ({s['saturated_points']} with "
                f"saturation, {s['invalid_ratio_points']} without a valid ratio)."]
        if pairs:
            text.append(f"Forward/backward at {len(pairs)} wavelengths: max |Δ| A {pct(s['max_abs_rel_diff_a'])}, "
                        f"B {pct(s['max_abs_rel_diff_b'])}; max |z| of the ratio "
                        f"{'n/a' if z is None else f'{z:.1f}'} (|z| > 3: difference exceeds pixel scatter).")
        flagged = [f"{x['target_nm']:g} {x['direction']}: {x['flags']}" for x in self.rows if x["flags"]]
        if flagged:
            text.append("Flags: " + " | ".join(flagged[:6]) + (" …" if len(flagged) > 6 else ""))
        self.warning.setText("\n".join(text))
        self._update_cards()

    @staticmethod
    def _band(plot, nm, y, err, color):
        """± s.e. as a translucent band, drawn per run of finite points (a NaN breaks the band)."""
        ok = np.isfinite(y) & np.isfinite(err)
        edges = np.flatnonzero(np.diff(np.concatenate(([0], ok.astype(int), [0]))))
        brush = pg.mkBrush(pg.mkColor(color).red(), pg.mkColor(color).green(), pg.mkColor(color).blue(), 50)
        for start, stop in zip(edges[::2], edges[1::2]):
            if stop - start < 2:
                continue
            seg = slice(start, stop)
            low = pg.PlotDataItem(nm[seg], y[seg] - err[seg], pen=None)
            high = pg.PlotDataItem(nm[seg], y[seg] + err[seg], pen=None)
            plot.addItem(pg.FillBetweenItem(low, high, brush=brush))

    def _draw_pixel_spectrum(self, white: bool):
        self.pixel_rows = []
        if self.pixel is None:
            return
        try:
            self.pixel_rows = ra.pixel_spectrum(self.run, *self.pixel, self.white if white else None)
        except ValueError as exc:
            self.pixel_lbl.setText(f"Pixel spectrum unavailable: {exc}")
            return
        key = "reflectance" if white else "signal"
        x, y = self.pixel
        name = f"pixel ({x}, {y})"
        for direction, style in (("forward", Qt.DashLine), ("backward", Qt.DotLine)):
            subset = sorted((r for r in self.pixel_rows if r["direction"] == direction), key=lambda r: r["target_nm"])
            if not subset:
                continue
            nm = np.array([r["target_nm"] for r in subset], dtype=float)
            values = np.array([r[key] for r in subset], dtype=float)
            self.signal_plot.plot(nm, values, pen=pg.mkPen(COLORS["pixel"], width=1.5, style=style),
                                  connect="finite", name=name)
            name = None  # one legend entry for the pixel
            sat = np.array([bool(r["saturated"]) for r in subset]) & np.isfinite(values)
            if sat.any():
                self.signal_plot.plot(nm[sat], values[sat], pen=None, symbol="x", symbolSize=9,
                                      symbolPen=pg.mkPen(COLORS["flag"], width=2))

    def export_pixel_path(self) -> Path:
        x, y = self.pixel
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        return self.root.parent / f"{self.root.name}_pixel_x{x}_y{y}_{stamp}.csv"

    def export_pixel_dialog(self) -> Path | None:
        if self.pixel is None:
            return None
        path, _ = QFileDialog.getSaveFileName(self, "Export pixel spectrum", str(self.export_pixel_path()),
                                              "CSV (*.csv)")
        if not path:
            return None
        try:
            out = ra.export_pixel(self.run, *self.pixel, Path(path), self.white if self.white_mode else None)
        except Exception as exc:
            QMessageBox.critical(self, "Export failed", str(exc))
            return None
        QMessageBox.information(self, "Saved", f"Pixel spectrum saved to {out}")
        return out

    def load_roi(self):
        path, _ = QFileDialog.getOpenFileName(self, "Load ROI preset or roi.json", str(self.root.parent),
                                              "ROI (*.json)")
        if not path:
            return
        try:
            self.set_boxes(ra.load_preset(Path(path), self.run))
        except Exception as exc:
            QMessageBox.critical(self, "Cannot use ROI", str(exc))

    def save_preset(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save ROI preset", str(self.root.parent / "roi_preset.json"),
                                              "ROI (*.json)")
        if not path:
            return
        try:
            ra.save_preset(Path(path), self.run, self.boxes())
        except Exception as exc:
            QMessageBox.critical(self, "Cannot save ROI", str(exc))

    def export_dir(self) -> Path:
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        return self.root.parent / f"{self.root.name}_roi_{stamp}"

    def save(self) -> Path | None:
        def plots(tmp: Path):
            for name, widget in (("roi_signals", self.signal_plot), ("roi_ratio", self.ratio_plot),
                                 ("roi_frame", self.image_plot)):
                pg.exporters.ImageExporter(widget.plotItem).export(str(tmp / f"{name}.png"))
        try:
            out = ra.export(self.run, self.boxes(), self.export_dir(), self.white, extra=plots)
        except Exception as exc:
            QMessageBox.critical(self, "Save failed", str(exc))
            return None
        QMessageBox.information(self, "Saved", f"Analysis saved to {out}")
        return out
