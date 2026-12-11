"""Result plots of a scan: live drawing in the GUI and PNG export for the PDF report."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pyqtgraph as pg
import pyqtgraph.exporters
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from analysis.spectral_analysis import relative_response

PLOT_DEFS = [
    ("accuracy", "Wavelength Accuracy", "Set wavelength (nm)", "Measured wavelength (nm)"),
    ("error", "Wavelength Error", "Wavelength (nm)", "Error (nm)"),
    ("fwhm", "Spectral Resolution (FWHM)", "Wavelength (nm)", "FWHM (nm)"),
    ("profiles", "Normalized Spectral Profiles", "Wavelength (nm)", "Normalized intensity"),
    ("profiles_counts", "Spectral Profiles (counts)", "Wavelength (nm)", "Intensity (counts, baseline removed)"),
    ("response", "Relative Spectral Response", "Wavelength (nm)", "Relative intensity"),
    ("fwd_bwd", "Forward / Backward Scan Comparison", "Set wavelength (nm)", "Measured − set (nm)"),
]

def draw_plots(plots: dict[str, pg.PlotWidget], df: pd.DataFrame, profiles: dict, light=False):
    """Populate the six result plots. Used for both the GUI and the PDF export."""
    fg = "#222222" if light else "#8f9aad"
    c1, c2, c3 = ("#1565c0", "#c62828", "#2e7d32") if light else ("#4fc3f7", "#ff8a65", "#81c784")
    for key, title, xl, yl in PLOT_DEFS:
        pw = plots[key]
        pw.clear()
        pw.setTitle(title, color=fg, size="11pt")
        pw.setLabel("bottom", xl, color=fg)
        pw.setLabel("left", yl, color=fg)
        pw.showGrid(x=True, y=True, alpha=0.25)
        for ax in ("left", "bottom"):
            pw.getAxis(ax).setPen(fg)
            pw.getAxis(ax).setTextPen(fg)
            pw.getAxis(ax).enableAutoSIPrefix(False)
        if pw.plotItem.legend is None:
            pw.addLegend(offset=(10, 10), labelTextColor=fg)
        else:
            pw.plotItem.legend.clear()
    if df is None or df.empty or "measured_peak" not in df:  # spectral plots need HDX data
        for key, title, *_ in PLOT_DEFS if df is not None and not df.empty else ():  # rows but no HDX
            plots[key].setTitle(f"{title}: needs HDX spectra (camera-only runs have none)", color=fg, size="11pt")
        return
    fwd = df[df["direction"] == "forward"].sort_values("set_wavelength")
    bwd = df[df["direction"] == "backward"].sort_values("set_wavelength")
    sym = dict(symbol="o", symbolSize=6)

    x = fwd["set_wavelength"].to_numpy()
    if len(x):
        lo, hi = x.min(), x.max()
        plots["accuracy"].plot([lo, hi], [lo, hi], pen=pg.mkPen(fg, style=Qt.DashLine), name="Ideal")
        plots["accuracy"].plot(x, fwd["measured_peak"].to_numpy(), pen=pg.mkPen(c1, width=2),
                               symbolBrush=c1, name="Measured", **sym)

        err = fwd["error_nm"].to_numpy()
        std = np.nan_to_num(fwd["peak_std_nm"].to_numpy()) if "peak_std_nm" in fwd else np.zeros_like(err)
        plots["error"].addItem(pg.InfiniteLine(pos=0, angle=0, pen=pg.mkPen(fg, style=Qt.DashLine)))
        plots["error"].addItem(pg.ErrorBarItem(x=x, y=err, height=2 * std, pen=pg.mkPen(c1)))
        plots["error"].plot(x, err, pen=pg.mkPen(c1, width=2), symbolBrush=c1, name="Error", **sym)

        plots["fwhm"].plot(x, fwd["fwhm_nm"].to_numpy(), pen=pg.mkPen(c3, width=2),
                           symbolBrush=c3, name="FWHM", **sym)

        rr = relative_response(df)
        plots["response"].plot(rr["set_wavelength"].to_numpy(), rr["relative"].to_numpy(),
                               pen=pg.mkPen(c1, width=2), symbolBrush=c1, name="Integrated", **sym)
        rp = relative_response(df, "peak_intensity")
        plots["response"].plot(rp["set_wavelength"].to_numpy(), rp["relative"].to_numpy(),
                               pen=pg.mkPen(c2, width=2, style=Qt.DashLine), name="Peak", **sym)

        plots["fwd_bwd"].addItem(pg.InfiniteLine(pos=0, angle=0, pen=pg.mkPen(fg, style=Qt.DashLine)))
        plots["fwd_bwd"].plot(x, err, pen=pg.mkPen(c1, width=2), symbolBrush=c1, name="Forward", **sym)
    if len(bwd):
        plots["fwd_bwd"].plot(bwd["set_wavelength"].to_numpy(), bwd["error_nm"].to_numpy(),
                              pen=pg.mkPen(c2, width=2), symbolBrush=c2, symbol="t",
                              symbolSize=7, name="Backward")

    for i, w in enumerate(sorted(profiles)):
        wl, inten = profiles[w]
        y = inten - np.median(np.sort(inten)[: inten.size // 3])
        if y.max() <= 0:
            continue
        mask = np.abs(wl - w) < 25
        color = pg.intColor(i, hues=len(profiles), maxValue=200 if light else 255)
        plots["profiles"].plot(wl[mask], (y / y.max())[mask], pen=pg.mkPen(color, width=2), name=f"{w:g} nm")
        plots["profiles_counts"].plot(wl[mask], y[mask], pen=pg.mkPen(color, width=2), name=f"{w:g} nm")


def export_plots(df: pd.DataFrame, profiles: dict, out_dir: Path, stamp: str) -> list[tuple[str, str]]:
    """Render plots into off-screen, white-background PlotWidgets and export PNGs."""
    out_dir.mkdir(parents=True, exist_ok=True)
    plots = {}
    for key, *_ in PLOT_DEFS:
        pw = pg.PlotWidget(background="w")
        pw.setAttribute(Qt.WA_DontShowOnScreen, True)
        pw.resize(1200, 700)
        pw.show()  # layout only resolves on a shown widget; WA_DontShowOnScreen keeps it invisible
        plots[key] = pw
    draw_plots(plots, df, profiles, light=True)
    QApplication.processEvents()
    images = []
    for key, title, *_ in PLOT_DEFS:
        path = out_dir / f"{stamp}_{key}.png"
        exp = pg.exporters.ImageExporter(plots[key].plotItem)
        exp.export(str(path))
        images.append((title, str(path)))
    for pw in plots.values():
        pw.deleteLater()
    return images
