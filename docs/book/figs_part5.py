"""Figures for Part V (build your own) of the ALMITA book.

f18_swr   : the SWR of the feed after each of the four changes measured on 12-11 (docs/BITACORA.md).
f18_balun : a simple transmission-line model of the Pawsey balun stub (MODELO, not NEC): where the choke works best
            for the 37.5 mm stub ALMITA uses and for the 52 mm "textbook" quarter wave, with the PVC velocity factor.
Run: .venv/bin/python docs/book/figs_part5.py   (ALMITA_BN=1 for the black-and-white edition)
"""
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from bn import FIG_DIR, restyle  # noqa: E402

OUT = Path(__file__).with_name(FIG_DIR)
OUT.mkdir(exist_ok=True)
INK, MUTED, GRID = "#1b1b1f", "#6b6b75", "#d9d9de"
BLUE, RUST, GREEN = "#1f5a8c", "#b5532a", "#3d7a46"
plt.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 9.5, "axes.edgecolor": MUTED,
    "axes.labelcolor": INK, "xtick.color": MUTED, "ytick.color": MUTED,
    "axes.spines.top": False, "axes.spines.right": False, "axes.grid": True,
    "grid.color": GRID, "grid.linewidth": 0.6, "svg.fonttype": "none", "lines.linewidth": 2,
})
Z0 = 50.0
C = 299792458.0


def save(fig, name):
    restyle(fig)
    fig.savefig(OUT / f"{name}.svg", bbox_inches="tight", pad_inches=0.15, transparent=True)
    plt.close(fig)


def gamma(z):
    return (z - Z0) / (z + Z0)


def swr(z):
    g = abs(gamma(z))
    return (1 + g) / (1 - g)


# ---------------- SWR of the feed, step by step (replaces the Smith chart: easier to read) ----------------
steps = [("1 · dipolo al aire", 1.91), ("2 · dentro de su caja", 1.24), ("3 · con la placa a 45 mm", 2.5),
         ("4 · placa a 85 mm, brazos de 37 mm", 1.14)]   # NanoVNA, 1420 MHz, 12-11 (docs/BITACORA.md)
fig, ax = plt.subplots(figsize=(7.0, 2.6))
y = np.arange(len(steps))[::-1]
for (lab, sw), yy in zip(steps, y):
    refl = ((sw - 1) / (sw + 1)) ** 2 * 100
    col = BLUE if sw < 1.5 else RUST
    ax.barh(yy, sw - 1, left=1, height=0.55, color=col)
    ax.text(sw + 0.03, yy, f"ROE {sw:g}".replace(".", ",") + f"  ·  rebota {refl:.1f} %".replace(".", ","),
            va="center", fontsize=8.6, color=INK)
    print(f"{lab}: SWR {sw} reflected {refl:.2f} %")
ax.set_yticks(y); ax.set_yticklabels([lab for lab, _ in steps], fontsize=8.8)
ax.axvline(1.5, color=GREEN, lw=1.2, ls=(0, (4, 3)))
ax.text(1.5, len(steps) - 0.35, "bajo 1,5: suficiente", color=GREEN, fontsize=8.3, ha="center")
ax.set_xlim(1, 3.4); ax.set_xlabel("ROE en 1420 MHz (1 = perfecto)")
ax.grid(axis="y", visible=False)
save(fig, "f18_swr")

# ---------------- Pawsey stub, simple line model ----------------
VF = 0.73                       # PVC jackets between the two shields (docs/BITACORA.md 2026-11-10)
f = np.linspace(700e6, 2000e6, 2000)
alpha = 2.0                     # Np/m, a lossy shield-to-shield line; it only sets the height of the peak
fig, ax = plt.subplots(figsize=(7.0, 2.3))
for L, lab, col in ((0.0375, "37,5 mm (ALMITA)", BLUE), (0.052, "52 mm (cuarto de onda en el aire)", RUST)):
    beta = 2 * np.pi * f / (VF * C)
    zc = np.abs(np.tanh((alpha + 1j * beta) * L))   # choke impedance / line impedance (shorted stub)
    ax.semilogy(f / 1e6, zc, color=col, label=lab)
    print(f"stub {L*1000:.1f} mm: peak at {f[np.argmax(zc)]/1e6:.0f} MHz")
ax.axvline(1420.4, color=GREEN, lw=1.2, ls=(0, (4, 3)))
ax.text(1432, 0.12, "1420 MHz", color=GREEN, fontsize=8.5)
ax.set_xlabel("frecuencia (MHz)")
ax.set_ylabel("freno a la corriente\nde la malla (relativo)")
ax.set_ylim(0.08, 60)
ax.legend(frameon=False, fontsize=8.5, loc="upper left")
save(fig, "f18_balun")
