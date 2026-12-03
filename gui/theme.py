"""Visual theme: colors, application stylesheet, line icons and plot defaults."""

from __future__ import annotations

import pyqtgraph as pg
from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

# "Optical bench" palette: cool ink-graphite surfaces stay dim in a darkened lab; the only saturated
# color on screen is the spectrum ruler and the state colors, so signal colors stay unambiguous.
BG, SURFACE, RAISED, BORDER = "#10141b", "#161b24", "#1e2531", "#2a3241"
TEXT, MUTED, FAINT = "#e3e7ee", "#8f9aad", "#5d687b"
ACCENT, OK, WARN, BAD = "#56c2dc", "#4cc38a", "#e3a43c", "#ef6461"
STATE_COLORS = {"ok": OK, "sim": WARN, "busy": WARN, "bad": BAD, "off": FAINT}
UI_FONT = '"SF Pro Text", ".AppleSystemUIFont", "Segoe UI Variable Text", "Segoe UI", "Inter", "Helvetica Neue", sans-serif'
MONO_FONT = '"SF Mono", Menlo, "Cascadia Mono", Consolas, monospace'

STYLE = """
QWidget { background:@BG; color:@TEXT; font-family:@UI; font-size:13px; }
QLabel, QCheckBox, QRadioButton { background:transparent; }
QWidget#sideInner, QScrollArea, QScrollArea > QWidget > QWidget { background:transparent; }
QToolTip { background:@RAISED; color:@TEXT; border:1px solid @BORDER; border-radius:6px; padding:6px 8px; }

/* Cards: title sits inside the card instead of on its border */
QGroupBox { background:@SURFACE; border:1px solid #222a37; border-radius:12px; margin-top:0;
  padding:38px 14px 14px 14px; font-weight:600; }
QGroupBox::title { subcontrol-origin:padding; subcontrol-position:top left; left:14px; top:13px;
  padding:0; color:@TEXT; font-size:13px; }
QGroupBox QWidget { background:transparent; }
QGroupBox QLineEdit, QGroupBox QAbstractSpinBox, QGroupBox QComboBox, QGroupBox QPlainTextEdit,
QGroupBox QListWidget, QGroupBox QPushButton { background:@BG; }
QGroupBox QLabel, QGroupBox QCheckBox { font-weight:400; color:#c9d0db; }

QPushButton { background:@RAISED; border:1px solid @BORDER; border-radius:8px; padding:7px 14px; min-height:16px; }
QPushButton:hover { background:#273041; border-color:#3b4557; }
QPushButton:pressed { background:@SURFACE; }
QPushButton:focus { border-color:@ACCENT; }
QPushButton:disabled, QGroupBox QPushButton:disabled { color:@FAINT; background:@SURFACE; border-color:#222a37; }
QPushButton#primary, QGroupBox QPushButton#primary { background:@OK; border-color:@OK; color:#06180f; font-weight:700; }
QPushButton#primary:hover { background:#63d39c; }
QPushButton#primary:disabled { background:#16261f; border-color:#222a37; color:@FAINT; }
QPushButton#accent, QGroupBox QPushButton#accent { background:@ACCENT; border-color:@ACCENT; color:#061920; font-weight:700; }
QPushButton#accent:hover { background:#79d3e8; }
QPushButton#accent:disabled { background:#16252c; border-color:#222a37; color:@FAINT; }
QPushButton#danger, QGroupBox QPushButton#danger { background:#a63a3a; border-color:@BAD; color:white; font-weight:700; }
QPushButton#danger:hover { background:#c24949; }
QPushButton#danger:disabled { background:#251719; border-color:#222a37; color:@FAINT; }
QPushButton#motion, QGroupBox QPushButton#motion { border-color:#8a6420; color:#f0c77a; }
QPushButton#motion:disabled { border-color:#222a37; color:@FAINT; }
QPushButton:checked, QGroupBox QPushButton:checked, QPushButton#accent:checked { background:#a63a3a;
  border-color:@BAD; color:white; }
QPushButton#link { background:transparent; border:none; color:@ACCENT; padding:2px 0; text-align:left; }
QPushButton#link:hover { color:#8fdcee; text-decoration:underline; }

QLineEdit, QAbstractSpinBox, QComboBox, QPlainTextEdit, QListWidget, QTableWidget {
  background:@BG; border:1px solid @BORDER; border-radius:8px; padding:5px 8px;
  selection-background-color:#24667a; }
QLineEdit:hover, QAbstractSpinBox:hover, QComboBox:hover { border-color:#3b4557; }
QLineEdit:focus, QAbstractSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus, QListWidget:focus,
QTableWidget:focus { border-color:@ACCENT; }
QLineEdit:disabled, QAbstractSpinBox:disabled, QComboBox:disabled { color:@FAINT; border-color:#222a37; }
QComboBox QAbstractItemView { background:@SURFACE; border:1px solid @BORDER; selection-background-color:#24667a; }
QCheckBox { spacing:8px; }
/* Visible box in both states: an unticked option must not look like plain text */
QCheckBox::indicator, QGroupBox::indicator { width:14px; height:14px; border:1px solid #4a5568; border-radius:4px;
  background:#10141b; }
QCheckBox::indicator:hover, QGroupBox::indicator:hover { border-color:#56c2dc; }
QCheckBox::indicator:checked, QGroupBox::indicator:checked { background:#56c2dc; border:3px solid #1e5f70; }
QCheckBox::indicator:disabled, QGroupBox::indicator:disabled { border-color:#2a3241; background:#161b24; }
QCheckBox::indicator:checked:disabled, QGroupBox::indicator:checked:disabled { background:#3b4557; border-color:#2a3241; }
QPlainTextEdit#console { font-family:@MONO; font-size:12px; border:none; }
QHeaderView::section { background:@SURFACE; color:@MUTED; padding:6px; border:none; border-bottom:1px solid @BORDER; }
QTableWidget { gridline-color:#222a37; alternate-background-color:@SURFACE; border-radius:12px; }
QGraphicsView { border:1px solid #222a37; border-radius:12px; }

QTabWidget::pane { border:none; }
QTabBar::tab { background:transparent; color:@MUTED; padding:8px 14px; border:none;
  border-bottom:2px solid transparent; }
QTabBar::tab:hover { color:@TEXT; }
QTabBar::tab:selected { color:@TEXT; border-bottom:2px solid @ACCENT; font-weight:600; }

QScrollBar:vertical { background:transparent; width:10px; margin:0; }
QScrollBar::handle:vertical { background:@BORDER; border-radius:5px; min-height:30px; }
QScrollBar::handle:vertical:hover { background:#3b4557; }
QScrollBar:horizontal { background:transparent; height:10px; margin:0; }
QScrollBar::handle:horizontal { background:@BORDER; border-radius:5px; min-width:30px; }
QScrollBar::add-line, QScrollBar::sub-line { width:0; height:0; }
QScrollBar::add-page, QScrollBar::sub-page { background:transparent; }

QLabel#statusOk { color:@OK; font-weight:600; }
QLabel#statusBad { color:@BAD; font-weight:600; }
QLabel#statusBusy { color:@WARN; font-weight:600; }
QLabel#statusIdle { color:@MUTED; font-weight:600; }
QLabel#bigReadout { font-family:@MONO; font-size:32px; font-weight:600; color:@ACCENT; }
QLabel#readout, QLabel#summary { font-family:@MONO; }
QLabel#hint { color:@MUTED; font-size:12px; font-weight:400; }
QLabel#hint[state="warn"] { color:@WARN; }
QLabel#metric { font-family:@MONO; background:@SURFACE; border:1px solid #222a37;
  border-radius:8px; padding:5px 10px; }
QLabel#metric[state="warn"] { color:@BAD; border-color:@BAD; }
QLabel#placeholder { color:@MUTED; font-size:15px; background:@SURFACE; border:1px dashed @BORDER; border-radius:12px; }

QProgressBar { border:1px solid @BORDER; border-radius:8px; text-align:center; background:@BG; min-height:20px; }
QProgressBar::chunk { background:@ACCENT; border-radius:7px; }

/* Navigation rail */
QFrame#sidebar { background:#0b0e13; border-right:1px solid #1c222d; }
QFrame#sidebar QToolButton { background:transparent; border:none; border-left:3px solid transparent;
  border-radius:0; color:@MUTED; padding:8px 2px; font-size:11px; }
QFrame#sidebar QToolButton:hover { background:#141a23; color:@TEXT; }
QFrame#sidebar QToolButton:checked { background:#141a23; border-left:3px solid @ACCENT; color:@TEXT; font-weight:600; }
QFrame#sidebar QToolButton#railToggle:checked { background:transparent; border-left:3px solid transparent; color:@TEXT; }
QFrame#sidebar QToolButton#simToggle:checked { background:#2a2110; border-left:3px solid @WARN; color:@WARN; }
QFrame#sidebar QToolButton:focus { border:1px solid @ACCENT; }
QFrame#railRule { background:#1c222d; max-height:1px; min-height:1px; border:none; }
QLabel#brand { color:@TEXT; font-size:13px; font-weight:800; padding:6px 0 2px 0; }
QLabel#brandSub { color:@FAINT; font-size:10px; }

/* Page header */
QFrame#pageHeader { background:transparent; border-bottom:1px solid #1c222d; }
QLabel#pageTitle { font-size:22px; font-weight:700; }
QLabel#pill { border-radius:11px; padding:3px 12px; font-weight:600; font-size:12px;
  background:@SURFACE; border:1px solid @BORDER; color:@MUTED; }
QLabel#pill[state="ok"] { color:@OK; border-color:#2b7a55; background:#10241b; }
QLabel#pill[state="sim"], QLabel#pill[state="busy"] { color:@WARN; border-color:#8a6420; background:#271f10; }
QToolButton#headerHelp { background:transparent; border:1px solid @BORDER; border-radius:13px; color:@MUTED;
  min-width:26px; min-height:26px; font-weight:700; }
QToolButton#headerHelp:hover { color:@TEXT; border-color:@ACCENT; }

/* Guide page */
QFrame#guideCard { background:@SURFACE; border:1px solid #222a37; border-radius:12px; }
QFrame#guideCard[state="ok"] { border-color:#2b7a55; }
QLabel#stepNum { background:@RAISED; color:@MUTED; border-radius:14px; min-width:28px; max-width:28px;
  min-height:28px; max-height:28px; font-weight:700; qproperty-alignment:AlignCenter; }
QLabel#stepNum[state="ok"] { background:@OK; color:#06180f; }
QLabel#stepTitle { font-size:15px; font-weight:600; }
QLabel#sectionTitle { font-size:17px; font-weight:700; padding-top:6px; }
QLabel#body { color:#c9d0db; }
QLabel#term { font-weight:600; }

QDockWidget { color:@MUTED; }
QDockWidget::title { background:@BG; padding:6px 10px; border-top:1px solid #1c222d; }
QStatusBar { background:#0b0e13; border-top:1px solid #1c222d; color:@MUTED; }
QStatusBar QLabel { padding:0 8px; }
QMenuBar { background:#0b0e13; }
QMenuBar::item:selected, QMenu::item:selected { background:#24667a; }
QMenu { background:@SURFACE; border:1px solid @BORDER; }
QSplitter::handle { background:@BG; }
QSplitter::handle:hover { background:@BORDER; }
"""
for _k, _v in {"@BG": BG, "@SURFACE": SURFACE, "@RAISED": RAISED, "@BORDER": BORDER, "@TEXT": TEXT,
               "@MUTED": MUTED, "@FAINT": FAINT, "@ACCENT": ACCENT, "@OK": OK, "@WARN": WARN, "@BAD": BAD,
               "@UI": UI_FONT, "@MONO": MONO_FONT}.items():
    STYLE = STYLE.replace(_k, _v)

# 24x24 stroke icons (Lucide-style outlines, drawn for this app).
_ICONS = {
    "camera": '<path d="M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3z"/>'
              '<circle cx="12" cy="13" r="3.5"/>',
    "mono": '<path d="M10 4 3 19h14z"/><path d="M1 12.5l5.5-.5"/><path d="M14 10l7-3M14.6 12h7.4M15.2 14l6.3 3"/>',
    "scan": '<path d="m12 2 10 5-10 5L2 7z"/><path d="m2 12 10 5 10-5"/><path d="m2 17 10 5 10-5"/>',
    "hdx": '<path d="M3 20h18"/><path d="M3 17c3 0 4-1 5.5-6S10.5 4 12 4s2 2 3.5 7 2.5 6 5.5 6"/>',
    "log": '<path d="M4 6h16M4 12h16M4 18h10"/>',
    "sim": '<path d="M9 3h6M10 3v6L4.5 19a1.5 1.5 0 0 0 1.3 2h12.4a1.5 1.5 0 0 0 1.3-2L14 9V3"/><path d="M7 15h10"/>',
    "guide": '<path d="M4 4.5A1.5 1.5 0 0 1 5.5 3H20v15H5.5A1.5 1.5 0 0 0 4 19.5z"/>'
             '<path d="M4 19.5A1.5 1.5 0 0 0 5.5 21H20"/><path d="M8.5 7.5h7M8.5 11h5"/>',
    "help": '<circle cx="12" cy="12" r="9.5"/><path d="M9.2 9a3 3 0 0 1 5.8 1c0 2-3 2.5-3 4"/><path d="M12 17.5h.01"/>',
}


def _pixmap(name: str, color: str, size: int, dot: str | None) -> QPixmap:
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{color}" '
           f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">{_ICONS[name]}</svg>')
    scale = 2  # sharp on high-DPI screens
    pm = QPixmap(size * scale, size * scale)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    QSvgRenderer(QByteArray(svg.encode())).render(p, QRectF(0, 0, size * scale, size * scale))
    if dot is not None:  # device status badge, top right
        r = size * scale * 0.18
        c = size * scale - r - 1
        p.setPen(QColor("#0b0e13"))
        p.setBrush(QColor(dot))
        p.drawEllipse(QRectF(c - r, r * 0.2, 2 * r, 2 * r))
    p.end()
    pm.setDevicePixelRatio(scale)
    return pm


def icon(name: str, dot: str | None = None, size: int = 22) -> QIcon:
    """Muted outline normally, bright when the button is checked; optional colored status dot."""
    ic = QIcon()
    ic.addPixmap(_pixmap(name, MUTED, size, dot), QIcon.Normal, QIcon.Off)
    ic.addPixmap(_pixmap(name, TEXT, size, dot), QIcon.Normal, QIcon.On)
    ic.addPixmap(_pixmap(name, TEXT, size, dot), QIcon.Active, QIcon.Off)
    ic.addPixmap(_pixmap(name, FAINT, size, dot), QIcon.Disabled, QIcon.Off)
    return ic


def apply_plot_defaults():
    """Set plot colors before creating any PlotWidgets."""
    pg.setConfigOptions(antialias=True, background=SURFACE, foreground=MUTED)
