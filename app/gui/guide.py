"""In-app help: the wavelength ruler in the page header, the Guide page and control tooltips."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import (QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea, QSizePolicy,
                               QVBoxLayout, QWidget)

from gui.theme import ACCENT, FAINT, MUTED, TEXT
from gui.widgets import set_state


def wavelength_color(nm: float) -> QColor:
    """Approximate perceived color of monochromatic light (Bruton); dim grey outside 380-780 nm."""
    if nm < 380 or nm > 780:
        return QColor("#262d3a")
    if nm < 440:
        r, g, b = (440 - nm) / 60, 0.0, 1.0
    elif nm < 490:
        r, g, b = 0.0, (nm - 440) / 50, 1.0
    elif nm < 510:
        r, g, b = 0.0, 1.0, (510 - nm) / 20
    elif nm < 580:
        r, g, b = (nm - 510) / 70, 1.0, 0.0
    elif nm < 645:
        r, g, b = 1.0, (645 - nm) / 65, 0.0
    else:
        r, g, b = 1.0, 0.0, 0.0
    # Intensity falls off near the edges of vision.
    f = 0.3 + 0.7 * (nm - 380) / 40 if nm < 420 else 0.3 + 0.7 * (780 - nm) / 80 if nm > 700 else 1.0
    return QColor.fromRgbF(*(min(1.0, (c * f) ** 0.8) for c in (r, g, b)))


class SpectrumRuler(QWidget):
    """Wavelength axis with the visible band, the monochromator position and the planned scan range."""
    LO, HI = 350.0, 1100.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self.position: float | None = None
        self.scan_range: tuple[float, float] | None = None
        self.setMinimumWidth(320)
        self.setFixedHeight(46)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setToolTip("Wavelength ruler (350–1100 nm; visible light is 380–780 nm).\n"
                        "Bracket: the wavelength range of the planned scan.\n"
                        "White marker: the position the monochromator last reported.")

    def set_state(self, position: float | None, scan_range: tuple[float, float] | None):
        if (position, scan_range) != (self.position, self.scan_range):
            self.position, self.scan_range = position, scan_range
            self.update()

    def _x(self, nm: float, band: QRectF) -> float:
        nm = min(max(nm, self.LO), self.HI)
        return band.left() + (nm - self.LO) / (self.HI - self.LO) * band.width()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        band = QRectF(6, 18, self.width() - 12, 8)
        grad = QLinearGradient(band.left(), 0, band.right(), 0)
        for nm in range(int(self.LO), int(self.HI) + 1, 10):
            grad.setColorAt((nm - self.LO) / (self.HI - self.LO), wavelength_color(nm))
        path = QPainterPath()
        path.addRoundedRect(band, 4, 4)
        p.fillPath(path, grad)

        small = QFont(self.font())
        small.setPixelSize(10)
        p.setFont(small)
        p.setPen(QColor(FAINT))
        for nm in range(400, 1101, 100):
            x = self._x(nm, band)
            p.drawLine(QPointF(x, band.bottom() + 2), QPointF(x, band.bottom() + 5))
            if nm < 1100:
                p.drawText(QRectF(x - 20, band.bottom() + 6, 40, 12), Qt.AlignCenter, str(nm))

        if self.scan_range is not None:
            a, b = sorted(self.scan_range)
            xa, xb = self._x(a, band), max(self._x(b, band), self._x(a, band) + 2)
            p.setPen(QPen(QColor(ACCENT), 1.5))
            y = band.top() - 4
            p.drawPolyline(QPolygonF([QPointF(xa, band.top()), QPointF(xa, y), QPointF(xb, y),
                                      QPointF(xb, band.top())]))

        if self.position is None:
            p.setPen(QColor(MUTED))
            p.drawText(QRectF(0, 0, self.width() - 6, 12), Qt.AlignRight | Qt.AlignVCenter,
                       "Monochromator position unknown")
        else:
            x = self._x(self.position, band)
            p.setPen(QPen(QColor(TEXT), 2))
            p.drawLine(QPointF(x, band.top() - 2), QPointF(x, band.bottom() + 2))
            p.setBrush(QColor(TEXT))
            p.setPen(Qt.NoPen)
            p.drawPolygon(QPolygonF([QPointF(x - 4, band.top() - 7), QPointF(x + 4, band.top() - 7),
                                     QPointF(x, band.top() - 2)]))
            label = QFont(self.font())
            label.setPixelSize(11)
            label.setBold(True)
            p.setFont(label)
            p.setPen(QColor(TEXT))
            text = f"{self.position:.1f} nm"
            w = 70
            left = min(max(x - w / 2, 0), self.width() - w)
            p.drawText(QRectF(left, -1, w, 12), Qt.AlignCenter, text)
        p.end()


# Explanations shown as tooltips on controls that have none yet: {panel class: {attribute: text}}.
TOOLTIPS = {
    "CameraPanel": {
        "source_combo": "Real camera uses the asi_camd process and the ZWO SDK.\n"
                        "Simulated camera produces synthetic RAW16 frames (follows Simulation Mode).",
        "index_spin": "Camera number when more than one ZWO camera is connected (0 = first).",
        "connect_btn": "Open or close the camera. The identity line shows model, serial, SDK and sensor size.",
        "exp_spin": "Exposure time per frame. Longer = more signal, but bright pixels may saturate.",
        "gain_spin": "Sensor amplification. Higher gain raises signal and read noise together.",
        "offset_spin": "Black level added by the sensor so that dark pixels never clip at zero.",
        "bin_spin": "Combine N×N pixels into one: more signal per pixel, lower resolution.",
        "folder_btn": "Open the folder of the last saved raw frame.",
    },
    "MonochromatorPanel": {
        "port_combo": "Serial port of the Arduino controller. SIMULATED always picks the fake device.",
        "baud_combo": "Serial speed; must match the firmware (9600 by default).",
        "connect_btn": "Open or close the serial connection. Reopening resets the Arduino: read POS again.",
        "goto_spin": "Target wavelength for GOTO.",
        "set_spin": "The wavelength the grating is physically at now (read it from the counter).",
        "reset_spin": "Distance RESET moves back before calling that position 0.",
        "cmd_edit": "Send any firmware command, e.g. GOTO:550, SET:550, HOME, POS, STATUS.",
    },
    "CharacterizationPanel": {
        "start_spin": "First wavelength of the scan.",
        "step_spin": "Distance between scan points. Smaller steps = more points and a longer scan.",
        "avg_spin": "HDX exposures averaged at every scan point.",
        "int_spin": "HDX integration time per exposure.",
        "dark_chk": "Block the light once before the scan and record a dark frame.\n"
                    "It is subtracted in ENVI export and ROI review.",
        "dark_avg_spin": "HDX dark exposures averaged into the background reference.",
        "entrance_slit_spin": "Entrance slit width, written to the manifest only (0 = unknown).",
        "exit_slit_spin": "Exit slit width, written to the manifest only (0 = unknown).",
        "start_btn": "Check the devices and start the scan (Ctrl+Return).",
        "abort_btn": "End the scan. Recorded points are kept; a running motor move is allowed to finish.",
        "load_run_btn": "Reload a recorded run from data/ and re-check every file (Ctrl+O).",
        "camera_review_btn": "Compare two image regions across wavelengths, optionally white-corrected.",
        "envi_btn": "Write a float32 ENVI cube (dark-subtracted) for use in other HSI software.",
        "pdf_btn": "Write a PDF report with plots and statistics (needs HDX data).",
    },
    "HDXPanel": {
        "backend_combo": "Spectrometer driver: native HDX USB or a seabreeze backend.",
        "serial_edit": "Serial number to pick a specific spectrometer (empty = first found).",
        "int_spin": "Integration time per exposure. Watch for saturation at the peak.",
        "avg_spin": "Number of exposures Acquire records and averages.",
        "target_spin": "Expected line position. Only selects the peak search window; nothing moves.",
        "acquire_btn": "Record the exposures and their average under data/hdx_measurement_<time>/.",
        "dark_btn": "Block the light first. Records the background used for subtraction.",
        "subtract_chk": "Subtract the stored dark from the displayed spectrum.",
    },
}


def apply_tooltips(panel: QWidget):
    for name, text in TOOLTIPS.get(type(panel).__name__, {}).items():
        w = getattr(panel, name, None)
        if isinstance(w, QWidget) and not w.toolTip():
            w.setToolTip(text)


# key, title, explanation, button text. The order is the order of a measurement session.
STEPS = [
    ("camera", "Connect the camera",
     "Open the Camera page, pick Real or Simulated, press Connect. Set exposure so the brightest "
     "area stays below saturation, then Start Live to check focus and framing.", "Open Camera"),
    ("mono", "Connect the monochromator",
     "Open the Monochromator page, choose the serial port and press Connect.", "Open Monochromator"),
    ("position", "Verify the grating position",
     "Press POS and compare the reported wavelength with the physical counter. If they differ, "
     "enter the counter value and press SET (SET does not move the grating).", "Open Monochromator"),
    ("hdx", "Connect the HDX (optional)",
     "Only needed for peak, FWHM and SNR analysis or the PDF report. The camera scan works without it.",
     "Open HDX"),
    ("scan", "Plan and run the scan",
     "On HSI Scan set start, stop, step and settling time. Keep “Measure background (dark) first” "
     "on. The checklist at the top of the Run card shows what is still missing. Press Start Scan.",
     "Open HSI Scan"),
    ("review", "Review and export",
     "Plots and the table update live. Afterwards use Review ROI to compare image regions, ENVI Cube for "
     "other HSI software, or PDF Report. Every run is saved under data/run_<time>/.", "Open HSI Scan"),
]
STEP_PAGE = {"camera": "camera", "mono": "mono", "position": "mono", "hdx": "hdx", "scan": "scan", "review": "scan"}

GLOSSARY = [
    ("RAW16", "Unprocessed 16-bit sensor values. Saved exactly as read; display contrast never changes them."),
    ("Exposure, gain, offset", "Exposure collects light for longer. Gain amplifies the signal and its noise. "
                               "Offset lifts the black level so dark pixels do not clip at zero."),
    ("Binning and ROI", "Binning merges N×N pixels. ROI (region of interest) reads only part of the sensor; "
                        "width and height 0 mean the full sensor."),
    ("Saturation", "A pixel at the sensor's maximum value has lost information. Lower the exposure or gain."),
    ("Dark frame", "A frame taken with the light blocked. Subtracting it removes the sensor's own signal."),
    ("White reference", "A scan of a uniform white target. Dividing by it corrects for lamp and optics "
                        "so that results become reflectance-like."),
    ("GOTO, HOME, RESET", "These commands move the grating. RESET moves back by the given amount and then "
                          "calls that position 0."),
    ("SET and POS", "These never move anything. POS reads the controller's position; SET declares it."),
    ("Settling time", "Wait after every move so vibrations decay before the exposure."),
    ("Backward scan", "Scans back down after the stop wavelength. Comparing both directions reveals "
                      "mechanical backlash (hysteresis)."),
    ("Simulation mode", "Simulated camera, monochromator and HDX for practice. Applies on the next Connect."),
]

SAFETY = [
    "Abort ends the scan and cancels a running camera exposure. The firmware has no motor-stop command, "
    "so a running grating move always finishes.",
    "With real hardware, every scan asks you to confirm that the reported position matches the counter.",
    "Recorded files are never overwritten. An interrupted run keeps its completed points; open it with "
    "File › Open Run.",
    "The camera has one owner at a time: starting a scan stops the Camera page's live view.",
]


def _label(text: str, name: str = "body", wrap: bool = True) -> QLabel:
    label = QLabel(text)
    label.setObjectName(name)
    label.setWordWrap(wrap)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


class GuidePanel(QWidget):
    """Getting-started page: a live checklist of the measurement workflow plus reference notes."""

    def __init__(self, go_to: Callable[[str], None], shortcuts: list[tuple[str, str]]):
        super().__init__()
        self._cards: dict[str, tuple[QFrame, QLabel, QLabel]] = {}

        steps = QVBoxLayout()
        steps.setSpacing(10)
        steps.addWidget(_label("Measurement workflow", "sectionTitle"))
        steps.addWidget(_label("Follow these steps in order. Each step turns green when the app sees it done.",
                               "hint"))
        for i, (key, title, text, button) in enumerate(STEPS, 1):
            card = QFrame()
            card.setObjectName("guideCard")
            num = QLabel(str(i))
            num.setObjectName("stepNum")
            status = _label("", "hint", wrap=False)
            btn = QPushButton(button)
            btn.setObjectName("link")
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda _=False, k=STEP_PAGE[key]: go_to(k))
            body = QVBoxLayout()
            body.setSpacing(4)
            head = QHBoxLayout()
            head.addWidget(_label(title, "stepTitle", wrap=False))
            head.addStretch(1)
            head.addWidget(status)
            body.addLayout(head)
            body.addWidget(_label(text))
            body.addWidget(btn, 0, Qt.AlignLeft)
            row = QHBoxLayout(card)
            row.setContentsMargins(14, 12, 16, 10)
            row.setSpacing(14)
            row.addWidget(num, 0, Qt.AlignTop)
            row.addLayout(body, 1)
            steps.addWidget(card)
            self._cards[key] = (card, num, status)
        steps.addStretch(1)

        ref = QVBoxLayout()
        ref.setSpacing(10)
        ref.addWidget(_label("Terms used in this app", "sectionTitle"))
        terms = QGridLayout()
        terms.setHorizontalSpacing(14)
        terms.setVerticalSpacing(8)
        for r, (term, text) in enumerate(GLOSSARY):
            t = _label(term, "term", wrap=False)
            terms.addWidget(t, r, 0, Qt.AlignTop)
            terms.addWidget(_label(text), r, 1)
        terms.setColumnStretch(1, 1)
        ref.addLayout(terms)
        ref.addWidget(_label("Good to know", "sectionTitle"))
        for line in SAFETY:
            ref.addWidget(_label("•  " + line))
        ref.addWidget(_label("Keyboard shortcuts", "sectionTitle"))
        keys = QGridLayout()
        keys.setHorizontalSpacing(14)
        for r, (k, v) in enumerate(shortcuts):
            keys.addWidget(_label(k, "term", wrap=False), r, 0)
            keys.addWidget(_label(v), r, 1)
        keys.setColumnStretch(1, 1)
        ref.addLayout(keys)
        ref.addWidget(_label("Hover over any control to see what it does. Full details: docs/USAGE.md.", "hint"))
        ref.addStretch(1)

        inner = QWidget()
        inner.setObjectName("sideInner")
        cols = QHBoxLayout(inner)
        cols.setContentsMargins(0, 4, 8, 12)
        cols.setSpacing(28)
        left, right = QWidget(), QWidget()
        left.setLayout(steps)
        right.setLayout(ref)
        left.setMaximumWidth(640)
        right.setMaximumWidth(560)
        cols.addWidget(left, 5)
        cols.addWidget(right, 4)
        cols.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidget(inner)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(scroll)

    def refresh(self, status: dict[str, tuple[str, str]]):
        """status: step key -> (state, text); state 'ok' marks the step done."""
        for key, (card, num, label) in self._cards.items():
            state, text = status.get(key, ("off", ""))
            state = "ok" if state == "sim" else state  # a simulated device also completes the step
            label.setText(text)
            for w in (card, num):
                if w.property("state") != state:
                    set_state(w, state)
