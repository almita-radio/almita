"""Context figures for the ALMITA book: the pictures that come BEFORE the physics, for a reader with eighth-grade science.

fc_em_spectrum   : radio is light: one ladder of wavelengths, with everyday objects and the 21 cm line on it.
fc_galaxy_views  : the Milky Way from above and from the side, with the Sun, and why we see it as a band.
fc_sky_band      : what that thin disk looks like from inside: a band all round the sky (galactic l, b), beam to scale.
fc_ambulance     : only the part of a motion along the line of sight changes the pitch (radial velocity).
fc_track         : the tangent point as a running track: you run in the outer lane and look into the infield.
fc_rings         : how gas at different distances on one line of sight becomes separate bumps in one spectrum.
All schematic geometry uses the book's flat rotation curve (R0 = 8.2 kpc, V0 = 220 km/s), the same as figs_part1.py.
Run: .venv/bin/python docs/book/figs_context.py   (ALMITA_BN=1 for the black-and-white edition)
"""
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.patches import Circle, Ellipse, FancyArrowPatch

from bn import BN, FIG_DIR, restyle  # noqa: E402

OUT = Path(__file__).with_name(FIG_DIR)
OUT.mkdir(exist_ok=True)
INK, MUTED, GRID = "#1b1b1f", "#6b6b75", "#d9d9de"
BLUE, RUST, GREEN = "#1f5a8c", "#b5532a", "#3d7a46"
SUN = "#e3a21a"
plt.rcParams.update({
    "font.family": "DejaVu Sans", "font.size": 9.5, "axes.edgecolor": MUTED,
    "axes.labelcolor": INK, "xtick.color": MUTED, "ytick.color": MUTED,
    "axes.spines.top": False, "axes.spines.right": False, "axes.grid": True,
    "grid.color": GRID, "grid.linewidth": 0.6, "svg.fonttype": "none", "lines.linewidth": 2,
})
R0, V0 = 8.2, 220.0


def save(fig, name):
    restyle(fig)
    fig.savefig(OUT / f"{name}.svg", bbox_inches="tight", pad_inches=0.15, transparent=True)
    plt.close(fig)


def arrow(ax, p, q, col, lw=1.6, ms=10, z=4, ls="-"):
    ax.add_patch(FancyArrowPatch(p, q, arrowstyle="-|>", mutation_scale=ms, color=col, lw=lw, zorder=z, linestyle=ls,
                                 shrinkA=0, shrinkB=0))


# ---------------- 1. the electromagnetic ladder ----------------
fig, ax = plt.subplots(figsize=(7.0, 2.7))
ax.set_xscale("log"); ax.set_xlim(1e3, 1e-11); ax.set_ylim(0, 0.98); ax.grid(False)
ax.spines[["left"]].set_visible(False); ax.set_yticks([])
bands = [(1e3, 1e-3, "radio", "#dfe8f2"), (1e-3, 7e-7, "infrarrojo", "#f6e3d8"), (7e-7, 4e-7, "", "#f2d98a"),
         (4e-7, 1e-8, "ultra-\nvioleta", "#ece6f3"), (1e-8, 1e-11, "rayos X y gamma", "#e6e6e9")]
for a, b, lab, col in bands:
    ax.axvspan(a, b, ymin=0.30, ymax=0.62, color=col, lw=0)
    if lab:
        ax.text(np.sqrt(a*b), 0.46, lab, ha="center", va="center", fontsize=9, color=INK)
ax.annotate("luz visible", (5.3e-7, 0.30), (5.3e-7, 0.16), ha="center", fontsize=8.3, color=INK,
            arrowprops=dict(arrowstyle="-", color=MUTED, lw=0.7))
things = [(3.0, "radio FM, 3 m", 0.70), (0.122, "WiFi y horno de microondas, 12 cm", 0.84),
          (1e-5, "tu cuerpo brilla aquí", 0.70), (9.4e-7, "control remoto de la tele", 0.84), (1e-10, "radiografía", 0.70)]
for x, lab, y in things:
    ax.plot([x, x], [0.62, y], color=MUTED, lw=0.8)
    ax.text(x, y + 0.015, lab, ha="center", va="bottom", fontsize=7.6, color=MUTED)
ax.plot([0.211, 0.211], [0.12, 0.62], color=RUST, lw=1.8)
ax.text(0.211, 0.04, "hidrógeno: 21 cm (ALMITA)", ha="center", fontsize=8.6, color=RUST, fontweight="bold")
ax.set_xticks([1e3, 1, 1e-3, 1e-6, 1e-9])
ax.set_xticklabels(["1 km", "1 m", "1 mm", "1 µm", "1 nm"], fontsize=8)
ax.set_xlabel("largo de la onda  (cada marca es mil veces más corta que la anterior)", fontsize=8.5)
save(fig, "fc_em_spectrum")


# ---------------- 2. the Galaxy from above and from the side ----------------
fig = plt.figure(figsize=(7.0, 3.4))
ax = fig.add_axes([0.0, 0.0, 0.5, 1.0]); ax.set_aspect("equal"); ax.axis("off")
rng = np.random.default_rng(3)
for k in range(2):                                     # a two-arm sketch: illustrative only
    th = np.linspace(0, 3.3*np.pi, 900)
    r = 2.4*np.exp(0.21*th)
    keep = r < 15
    for jit in range(700):
        i = rng.integers(0, keep.sum()); s = rng.normal(0, 0.55, 2)
        x = r[keep][i]*np.cos(th[keep][i] + k*np.pi) + s[0]; y = r[keep][i]*np.sin(th[keep][i] + k*np.pi) + s[1]
        ax.plot(x, y, ".", ms=1.6, color=BLUE, alpha=0.55)
ax.add_patch(Circle((0, 0), 15, fill=False, color=GRID, lw=0.8))
ax.add_patch(Ellipse((0, 0), 5.0, 3.4, color="#f2d98a", alpha=0.9, zorder=2))
ax.text(0, 0, "centro", ha="center", va="center", fontsize=8, zorder=3)
sun = (0, -R0)
ax.plot(*sun, "o", color=SUN, ms=9, mec=INK, zorder=5)
ax.text(1.0, -R0 - 0.3, "Sol (y nosotros)", fontsize=8.3, va="center")
ax.annotate("", (0, -R0 + 0.3), (0, -2.0), arrowprops=dict(arrowstyle="<->", color=INK, lw=0.9))
ax.text(-0.6, -5.0, "26 000\naños luz", fontsize=7.5, ha="right", color=INK,
        bbox=dict(boxstyle="round,pad=0.15", fc="white", ec="none", alpha=0.85))
ax.annotate("", (-15, 15.8), (15, 15.8), arrowprops=dict(arrowstyle="<->", color=MUTED, lw=0.8))
ax.text(0, 16.4, "unos 100 000 años luz de lado a lado", fontsize=7.8, ha="center", color=MUTED)
ax.annotate("gira así", (-13.6, -5.0), (-12.4, 5.5), fontsize=8, color=MUTED,
            arrowprops=dict(arrowstyle="->", color=MUTED, connectionstyle="arc3,rad=.25"))
ax.text(0, -17.6, "DESDE ARRIBA", ha="center", fontsize=9, fontweight="bold", color=INK)
ax.set_xlim(-16.5, 16.5); ax.set_ylim(-18.5, 17.5)
# side view
ax = fig.add_axes([0.53, 0.18, 0.47, 0.64]); ax.axis("off")
ax.add_patch(Ellipse((0, 0), 30, 0.9, color=BLUE, alpha=0.45, lw=0))
ax.add_patch(Ellipse((0, 0), 5.0, 2.6, color="#f2d98a", alpha=0.95, lw=0))
ax.plot(-R0, 0, "o", color=SUN, ms=8, mec=INK, zorder=5)
ax.text(-R0, -1.25, "Sol", ha="center", fontsize=8.3)
arrow(ax, (-R0 + 0.4, 0), (-1.0, 0), RUST, lw=1.6)
arrow(ax, (-R0 - 0.4, 0), (-14.8, 0), RUST, lw=1.6)
ax.text(4.0, 1.7, "a lo largo del disco:\nmuchísimo gas y estrellas", fontsize=7.6, color=RUST, ha="center", va="bottom")
arrow(ax, (-R0, 0.5), (-R0, 5.4), GREEN, lw=1.4)
arrow(ax, (-R0, -0.5), (-R0, -5.4), GREEN, lw=1.4)
ax.text(-R0 - 0.6, 4.3, "hacia afuera\ndel disco:\ncasi vacío", fontsize=7.6, color=GREEN, va="center", ha="right")
ax.text(5.5, -1.6, "el disco es tan delgado\ncomo un CD (dibujado a escala\nsería apenas una raya)", fontsize=7.4, color=MUTED, ha="center", va="top")
ax.text(0, -7.6, "DE LADO", ha="center", fontsize=9, fontweight="bold", color=INK)
ax.set_xlim(-16, 16); ax.set_ylim(-8.2, 6.3)
save(fig, "fc_galaxy_views")


# ---------------- 3. the band in the sky, in galactic coordinates ----------------
fig, ax = plt.subplots(figsize=(7.0, 3.0))
l = np.linspace(180, -180, 721); b = np.linspace(-90, 90, 361)
L, B = np.meshgrid(l, b)
inner = np.exp(-(L/38.0)**2)                            # brighter towards the centre: schematic, not data
img = (0.35 + 1.4*inner)*np.exp(-np.abs(B)/(5.0 + 3*(1-inner))) + 0.02
ax.imshow(img, extent=[180, -180, -90, 90], cmap="Greys" if BN else "Blues", vmin=0, vmax=1.5, aspect="auto",
          origin="lower", interpolation="bilinear")
ax.add_patch(Circle((35, 0), 10, fill=False, color=RUST, lw=1.4))
ax.text(35, 12.5, "haz de ALMITA\n(20°, a escala)", fontsize=7.5, ha="center", color=RUST, va="bottom")
ax.text(0, -16, "centro de la galaxia\n(Sagitario)", fontsize=7.5, ha="center", va="top", color=INK)
ax.text(-176, -16, "hacia afuera\n(anticentro)", fontsize=7.5, ha="right", va="top", color=INK)
ax.text(176, -16, "hacia afuera\n(anticentro)", fontsize=7.5, ha="left", va="top", color=INK)
ax.text(-75, 55, "lejos del plano: poco hidrógeno", fontsize=7.8, ha="center", color=INK)
ax.set_xlim(180, -180); ax.set_ylim(-90, 90)
ax.set_xticks([180, 90, 0, -90, -180]); ax.set_xticklabels(["180°", "90°", "0°", "270°", "180°"])
ax.set_yticks([-90, -45, 0, 45, 90]); ax.set_yticklabels(["−90°", "−45°", "0°", "+45°", "+90°"])
ax.set_xlabel("longitud galáctica l: la vuelta completa alrededor de nosotros, a lo largo de la franja")
ax.set_ylabel("latitud b")
ax.grid(False)
save(fig, "fc_sky_band")


# ---------------- 4. the ambulance: only the part along the line of sight counts ----------------
fig, ax = plt.subplots(figsize=(7.0, 2.9))
ax.set_aspect("equal"); ax.axis("off")
obs = np.array([0.0, 0.0])
ax.plot(*obs, "o", color=INK, ms=7); ax.text(0, -0.55, "tú", ha="center", va="top", fontsize=9)
ax.plot([-9, 9], [3.2, 3.2], color=GRID, lw=10, solid_capstyle="butt", zorder=0)
ax.text(-8.9, 2.5, "calle", fontsize=8, color=MUTED, ha="left", va="top")
for x, lab in ((-6.0, "se acerca:\nsuena más agudo"), (0.0, "justo al frente:\nsuena con su tono real"),
               (6.0, "se aleja:\nsuena más grave")):
    p = np.array([x, 3.2])
    ax.plot([0, x], [0, 3.2], color=MUTED, lw=0.7, ls=(0, (3, 2)), zorder=1)
    ax.add_patch(plt.Rectangle((x - 0.55, 2.95), 1.1, 0.5, color=RUST, zorder=3))
    v = np.array([2.6, 0.0])
    arrow(ax, p + [0, 0.55], p + [0, 0.55] + v, MUTED, lw=1.2, z=4)
    u = (p - obs) / np.linalg.norm(p - obs)
    comp = np.dot(v, u) * u
    if np.linalg.norm(comp) > 0.05:
        arrow(ax, p, p + comp, BLUE, lw=2.2, z=5)
    ax.text(x, 4.5, lab, ha="center", va="bottom", fontsize=8, color=INK)
ax.text(-9.0, -0.6, "gris: hacia dónde va la ambulancia\nazul: la parte que va hacia ti o se aleja de ti\n(solo esa cambia el sonido)",
        fontsize=7.6, color=MUTED, va="top")
ax.set_xlim(-9.5, 9.5); ax.set_ylim(-2.4, 6.0)
save(fig, "fc_ambulance")


# ---------------- 5. the running track: the tangent point step by step ----------------
lg = 35.0
s, cl = np.sin(np.radians(lg)), np.cos(np.radians(lg))
you = np.array([0.0, -R0])
gaze = np.array([s, cl])
fig = plt.figure(figsize=(7.0, 4.2))
ax = fig.add_axes([0.0, 0.0, 0.52, 1.0]); ax.set_aspect("equal"); ax.axis("off")
ax.add_patch(Circle((0, 0), 9.6, color="#eef2f7", lw=0, zorder=0))
for R in (2, 3.5, 5, 6.5, 8.2, 9.6):
    ax.add_patch(Circle((0, 0), R, fill=False, color=GRID if R != R0 else MUTED, lw=0.7 if R != R0 else 1.1, zorder=1))
ax.plot(0, 0, "+", color=MUTED, ms=8); ax.text(0.3, 0.3, "centro de\nla cancha", fontsize=7.2, color=MUTED)
ax.plot(*you, "o", color=SUN, ms=9, mec=INK, zorder=6)
ax.text(you[0] - 0.4, you[1] - 0.7, "tú", fontsize=9, ha="right", va="top", fontweight="bold")
arrow(ax, you, you + [2.6, 0], INK, lw=1.4, z=6)
ax.text(you[0] + 1.3, you[1] - 0.55, "corres", fontsize=7.4, ha="center", va="top")
ax.plot([0, you[0]], [0, you[1]], color=MUTED, lw=0.7, ls=(0, (2, 2)))
end = you + 15.5*gaze
ax.plot([you[0], end[0]], [you[1], end[1]], color=RUST, lw=1.0, zorder=2)
ax.text(*(you + 15.6*gaze + [-0.3, 0.3]), "hacia donde\nmiras", fontsize=7.6, color=RUST, va="bottom", ha="center")
t = np.linspace(np.pi/2, np.pi/2 - np.radians(lg), 30)
ax.plot(you[0] + 2.1*np.cos(t), you[1] + 2.1*np.sin(t), color=RUST, lw=0.8)
ax.text(you[0] + 0.55, you[1] + 2.45, f"{lg:.0f}°", fontsize=7.6, color=RUST)
dt = R0*cl
for d, tag in ((2.2, "1"), (4.4, "2"), (dt, "3"), (9.2, "4"), (11.2, "5")):
    p = you + d*gaze
    R = np.hypot(*p)
    tang = np.array([-p[1], p[0]]) / R                  # everybody runs the same way, at the same speed
    v = 2.3*tang
    comp = np.dot(v, gaze)*gaze
    ax.plot(*p, "o", color=BLUE if tag != "3" else RUST, ms=6, zorder=5)
    arrow(ax, p, p + v, MUTED, lw=1.1, z=4)
    arrow(ax, p, p + comp, BLUE if tag != "3" else RUST, lw=2.3, z=5, ms=9)
    off = {"1": [-0.9, 0.1], "2": [-0.9, 0.1], "3": [-1.0, 0.5], "4": [-1.0, 0.1], "5": [0.9, -0.6]}[tag]
    off = np.array(off)
    ax.text(*(p + off), tag, fontsize=8.5, fontweight="bold", color=BLUE if tag != "3" else RUST, ha="center")
ax.text(-9.9, 9.3, "gris: hacia dónde corre cada uno\nazul: la parte que se aleja de ti\nen la dirección en que miras",
        fontsize=7.2, color=MUTED, va="top")
ax.set_xlim(-10.2, 10.2); ax.set_ylim(-10.2, 11.6)
# right panel: how fast each one seems to move away, along the gaze
ax = fig.add_axes([0.62, 0.16, 0.37, 0.70])
d = np.linspace(0, 16, 500)
P = you[None, :] + d[:, None]*gaze[None, :]
R = np.hypot(P[:, 0], P[:, 1])
still = V0*R0*s/R                                       # seen by a spectator standing still where you are
moving = still - V0*s                                   # you run too: your own part, the same for everybody, is taken off
ax.plot(d, still, color=MUTED, lw=1.4, ls=(0, (4, 2)), label="si estuvieras quieto")
ax.plot(d, moving, color=BLUE, lw=2.0, label="corriendo tú también\n(lo que mide la antena)")
ax.axvline(dt, color=RUST, lw=0.9, ls=":")
ax.plot(dt, V0*(1 - s), "o", color=RUST, ms=6)
ax.text(dt + 0.4, V0*(1 - s) + 12, "3: el máximo", fontsize=7.6, color=RUST)
for dd, tag in ((2.2, "1"), (4.4, "2"), (9.2, "4"), (11.2, "5")):
    Rr = np.hypot(*(you + dd*gaze)); ax.text(dd, V0*R0*s/Rr - V0*s - 24, tag, fontsize=7.6, ha="center", color=BLUE)
ax.axhline(0, color=MUTED, lw=0.7)
ax.set_xlabel("distancia en la dirección\nen que miras (kpc)", fontsize=8)
ax.set_ylabel("se aleja de ti (km/s)", fontsize=8)
ax.set_xlim(0, 16); ax.set_ylim(-60, 240)
ax.legend(frameon=False, fontsize=7.2, loc="upper center", bbox_to_anchor=(0.5, 1.30), ncol=1)
ax.tick_params(labelsize=7.5)
print(f"track l={lg}: tangent at d={dt:.2f} kpc, R={R0*s:.2f} kpc, still {V0:.0f}, measured {V0*(1-s):.0f} km/s, "
      f"own part {V0*s:.0f} km/s")
save(fig, "fc_track")


# ---------------- 6. rings of gas on one line of sight -> bumps in one spectrum ----------------
lr = 30.0
s, cl = np.sin(np.radians(lr)), np.cos(np.radians(lr))
gaze = np.array([s, cl])
rings = [(5.0, "A", RUST), (7.0, "B", GREEN), (11.0, "C", BLUE)]
fig = plt.figure(figsize=(7.0, 3.6))
ax = fig.add_axes([0.0, 0.0, 0.42, 1.0]); ax.set_aspect("equal"); ax.axis("off")
ax.add_patch(Circle((0, 0), 13, color="#f4f4f6", lw=0, zorder=0))
ax.add_patch(Circle((0, 0), R0, fill=False, color=MUTED, lw=0.8, ls=(0, (3, 2))))
ax.plot(0, 0, "*", color=INK, ms=9)
ax.plot(*you, "o", color=SUN, ms=8, mec=INK, zorder=6); ax.text(you[0] - 0.5, you[1] - 0.4, "Sol", fontsize=8, ha="right", va="top")
end = you + 21*gaze
ax.plot([you[0], end[0]], [you[1], end[1]], color=INK, lw=0.9)
ax.text(*(you + 20.0*gaze + [-0.6, 0.2]), f"l = {lr:.0f}°", fontsize=8, ha="right")
spec_v = np.linspace(-80, 110, 600)
spec = 0.6*np.exp(-0.5*(spec_v/6.0)**2)                  # local gas, close to the Sun, moves like us
ax_s = fig.add_axes([0.52, 0.20, 0.46, 0.66])
for Rr, tag, col in rings:
    ax.add_patch(Circle((0, 0), Rr, fill=False, color=col, lw=2.2, alpha=0.8))
    # crossings of the ring with the line of sight: |you + d gaze| = Rr
    bq = 2*np.dot(you, gaze); cq = np.dot(you, you) - Rr**2
    disc = bq**2 - 4*cq
    ds = [(-bq + sg*np.sqrt(disc))/2 for sg in (-1, 1)] if disc > 0 else []
    ds = [x for x in ds if x > 0]
    for dd in ds:
        p = you + dd*gaze; ax.plot(*p, "o", color=col, ms=6, mec="white", zorder=5)
        ax.text(p[0] + 0.7, p[1] - 0.2, tag, fontsize=8.5, color=col, fontweight="bold", va="center")
    v = V0*(R0/Rr - 1)*s
    spec += 0.45*len(ds)*np.exp(-0.5*((spec_v - v)/7.0)**2)
    print(f"ring {tag} R={Rr}: crossings {len(ds)} at d={[round(x, 1) for x in ds]} kpc, v = {v:+.0f} km/s")
    ax_s.text(v, 0.45*len(ds) + 0.12 + (0.25 if abs(v) < 25 else 0), tag, ha="center", fontsize=9, color=col, fontweight="bold")
ax_s.plot(spec_v, spec, color=INK, lw=1.6)
ax_s.text(0, 0.62 + 0.9 + 0.08, "", ha="center")
ax_s.annotate("gas vecino\ndel Sol", (0, 0.66), (-55, 1.05), fontsize=7.4, color=MUTED,
              arrowprops=dict(arrowstyle="-", color=MUTED, lw=0.7))
ax_s.set_xlabel("velocidad (km/s):  ← se acerca · se aleja →", fontsize=8)
ax_s.set_ylabel("brillo", fontsize=8); ax_s.set_yticks([]); ax_s.set_xlim(-80, 110); ax_s.set_ylim(0, 1.9)
ax_s.tick_params(labelsize=7.5)
ax.set_xlim(-13.5, 13.5); ax.set_ylim(-13.5, 13.5)
save(fig, "fc_rings")


# ---------------- 7. what a dish does: straight-on waves meet at the focus, slanted ones miss it ----------------
fig, axs = plt.subplots(1, 2, figsize=(7.0, 2.9))
for ax, ang, title in ((axs[0], 0.0, "ondas que llegan de frente:\ntodas se juntan en el dipolo"),
                       (axs[1], 14.0, "ondas que llegan chuecas:\npasan de largo del dipolo")):
    ax.set_aspect("equal"); ax.axis("off")
    f = 1.0
    y = np.linspace(-1.6, 1.6, 200); x = y**2/(4*f)                 # parabola x = y^2 / 4f, focus at (f, 0)
    ax.plot(x, y, color=INK, lw=2.4)
    ax.plot(f, 0, "o", color=RUST, ms=7, zorder=5)
    th = np.radians(ang)
    d_in = np.array([-np.cos(th), np.sin(th)])                     # travelling towards the dish (-x)
    for y0 in np.linspace(-1.35, 1.35, 7):
        xh = y0**2/(4*f)
        start = np.array([xh, y0]) - 3.2*d_in
        ax.plot([start[0], xh], [start[1], y0], color=BLUE, lw=1.0)
        n = np.array([1.0, -y0/(2*f)]); n /= np.linalg.norm(n)     # normal of the parabola, pointing inwards
        out = d_in - 2*np.dot(d_in, n)*n
        end = np.array([xh, y0]) + 1.25*out/np.linalg.norm(out)
        ax.plot([xh, end[0]], [y0, end[1]], color=BLUE, lw=1.0, alpha=0.75)
    ax.annotate("dipolo (foco)", (f, -0.05), (1.9, -1.75), fontsize=7.6, color=RUST, ha="center",
                arrowprops=dict(arrowstyle="-", color=RUST, lw=0.8))
    ax.text(1.6, 1.95, title, fontsize=8.2, ha="center", va="bottom", color=INK)
    ax.set_xlim(-0.3, 3.4); ax.set_ylim(-2.0, 2.6)
save(fig, "fc_dish")


# ---------------- 8. parallax and the parsec ----------------
fig, ax = plt.subplots(figsize=(7.0, 2.6))
ax.set_aspect("equal"); ax.axis("off")
sun = np.array([0.0, 0.0]); e1 = np.array([0.0, 1.0]); e2 = np.array([0.0, -1.0]); star = np.array([9.0, 0.0])
th = np.linspace(0, 2*np.pi, 200)
ax.plot(np.cos(th), np.sin(th), color=GRID, lw=1.0)
ax.plot(*sun, "o", color=SUN, ms=12, mec=INK, zorder=5); ax.text(-0.35, 0, "Sol", ha="right", va="center", fontsize=8.5)
for e, lab in ((e1, "Tierra en enero"), (e2, "Tierra en julio")):
    ax.plot(*e, "o", color=BLUE, ms=7, zorder=5); ax.text(e[0] - 0.25, e[1], lab, ha="right", va="center", fontsize=8)
    ax.plot([e[0], star[0]], [e[1], star[1]], color=BLUE, lw=1.0, ls=(0, (4, 2)))
ax.plot([sun[0], star[0]], [sun[1], star[1]], color=MUTED, lw=0.8)
ax.plot(*star, "*", color=RUST, ms=14, zorder=5); ax.text(star[0] + 0.35, 0, "estrella cercana", va="center", fontsize=8.5, color=RUST)
ax.annotate("", (0.18, 1.0), (0.18, 0.0), arrowprops=dict(arrowstyle="<->", color=INK, lw=0.9))
ax.annotate("1 unidad astronómica (150 millones de km):\nla distancia Tierra–Sol", (0.25, 0.55), (1.2, 1.55), fontsize=7.6, va="bottom",
            arrowprops=dict(arrowstyle="-", color=MUTED, lw=0.7))
t = np.linspace(np.pi - np.arctan(1/9), np.pi, 20)
ax.plot(star[0] + 2.2*np.cos(t), star[1] + 2.2*np.sin(t), color=RUST, lw=1.2)
ax.text(star[0] - 2.5, 0.42, "p", fontsize=10, color=RUST, style="italic", ha="right")
ax.text(4.5, -1.55, "si el ángulo p mide 1 segundo de arco, la distancia Sol–estrella es 1 parsec (3,26 años luz)\n"
        "el dibujo exagera muchísimo el ángulo: a escala, la estrella estaría a 2 km del papel",
        ha="center", fontsize=7.6, color=MUTED, va="top")
ax.set_xlim(-3.2, 12.2); ax.set_ylim(-2.4, 2.4)
save(fig, "fc_parallax")
