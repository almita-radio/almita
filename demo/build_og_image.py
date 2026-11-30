"""Social preview card (Open Graph, 1200 x 630) for almita-radio.space: the ALMITA logo over the REAL hydrogen
spectrum of the home-page hero (last frame of project/hero_frames.json: ALMITA's 2026-11-12 capture, l=5 b=0, 40 s).

Usage:  .venv/bin/python demo/build_og_image.py   (writes demo/static/project/og-image.png)
"""
from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

HERE = Path(__file__).resolve().parent / "static" / "project"
BG, CYAN, GREY, WARM = "#070a12", "#62d3f0", "#7f8aa1", "#f2a93b"


def main() -> None:
    h = json.loads((HERE / "hero_frames.json").read_text())
    y = np.array([np.nan if v is None else v for v in h["frames"][-1]], dtype=float)
    f = np.linspace(h["freq_mhz"][0], h["freq_mhz"][1], y.size)
    fig = plt.figure(figsize=(12, 6.3), dpi=100, facecolor=BG)
    ax = fig.add_axes([0.06, 0.13, 0.88, 0.40], facecolor=BG)
    ax.fill_between(f, 0, np.nan_to_num(y), color=CYAN, alpha=0.18, lw=0)
    ax.plot(f, y, color=CYAN, lw=2.6)
    ax.axvline(h["rest_mhz"], color=WARM, lw=1.2, ls=(0, (4, 4)))
    ax.set_xlim(f[0], f[-1])
    ax.set_ylim(-2, np.nanmax(y) * 1.12)
    for s in ax.spines.values():
        s.set_visible(False)
    ax.set_yticks([])
    ax.tick_params(colors=GREY, labelsize=13, length=0)
    ax.set_xticks([1420.1, 1420.4, 1420.7])
    ax.set_xticklabels(["1420.1 MHz", "1420.4 MHz", "1420.7 MHz"])
    logo = Image.open(HERE / "almita-logo.jpg").convert("RGB")
    lw = 560
    logo = logo.resize((lw, round(logo.height * lw / logo.width)), Image.LANCZOS)
    fig.figimage(np.asarray(logo), xo=60, yo=630 - 40 - logo.height, origin="upper")
    fig.text(0.56, 0.86, "21 cm hydrogen line", color="#eef1f7", fontsize=30, fontweight="bold", va="center")
    fig.text(0.56, 0.78, "real data · Santiago, Chile", color=WARM, fontsize=19, va="center")
    fig.text(0.56, 0.70, "almita-radio.space", color=CYAN, fontsize=22, va="center", family="monospace")
    fig.text(0.06, 0.04, "ALMITA · 2026-11-12 · l = 5°, b = 0° · 40 s · frequency switched", color=GREY, fontsize=12)
    out = HERE / "og-image.png"
    fig.savefig(out, facecolor=BG, dpi=100)
    print(out, Image.open(out).size)


if __name__ == "__main__":
    main()
