"""Black-and-white edition of the book figures: every palette colour becomes a grey with its own line style or hatch.

Set ALMITA_BN=1 before running figs_part1.py / figs_part23.py: the figures then go to docs/book/fig_bn/ instead of fig/,
and restyle(fig) is applied just before saving (lines, legend handles, markers, text, fills).
"""
import os

from matplotlib.colors import LinearSegmentedColormap, to_hex

BN = os.environ.get("ALMITA_BN") == "1"
FIG_DIR = "fig_bn" if BN else "fig"

INK, MUTED, GRID = "#1b1b1f", "#6b6b75", "#d9d9de"
BLUE, RUST, GREEN = "#1f5a8c", "#b5532a", "#3d7a46"

# colour -> (grey, line style for solid data lines, hatch for opaque fills)
STYLE = {
    BLUE: ("#000000", "-", None),
    RUST: ("#3c3c3c", (0, (6, 2.5)), "////"),
    GREEN: ("#505050", (0, (1.2, 1.6)), "...."),
    MUTED: ("#7a7a7a", (0, (5, 1.6, 1.2, 1.6)), None),
    GRID: ("#bdbdbd", "-", None),
    INK: ("#000000", "-", None),
    "#e3a21a": ("#c8c8c8", "-", None),   # the Sun marker
    "#f2d98a": ("#dddddd", "-", None),   # visible-light band
}
# velocity colour scale for the Galaxy top view: approaching light, receding dark (white would vanish on paper)
VEL_CMAP = LinearSegmentedColormap.from_list("bn_vel", ["#e6e6e6", "#8c8c8c", "#000000"])


def _key(c):
    try:
        return to_hex(c, keep_alpha=False).lower()
    except (ValueError, TypeError):
        return None


def _line(ln):
    key = _key(ln.get_color())
    st = STYLE.get(key)
    if st is None:
        return
    grey, ls, _ = st
    mfc, mec = _key(ln.get_markerfacecolor()), _key(ln.get_markeredgecolor())
    ln.set_color(grey)
    ln.set_markerfacecolor(grey if mfc == key else ln.get_markerfacecolor())
    ln.set_markeredgecolor(grey if mec == key else ln.get_markeredgecolor())
    solid = ln.get_linestyle() in ("-", "solid")
    # data lines get a dash pattern; thin reference lines (axhline at lw < 1) stay solid
    if solid and ln.get_linewidth() >= 1.0 and ln.get_linestyle() != "None":
        ln.set_linestyle(ls)


def _patch(p):
    face, edge = _key(p.get_facecolor()), _key(p.get_edgecolor())
    if not p.get_fill() or p.get_facecolor()[3] == 0:          # outline only (step histograms, ellipses)
        st = STYLE.get(edge)
        if st:
            p.set_edgecolor(st[0])
            if p.get_linestyle() in ("-", "solid"):
                p.set_linestyle(st[1])
        return
    st = STYLE.get(face)
    if st is None:
        return
    alpha = p.get_alpha()
    p.set_facecolor(st[0])
    if alpha is not None:
        p.set_alpha(alpha)
    if st[2] and (alpha is None or alpha >= .6):                # opaque bars: hatch tells them apart
        p.set_hatch(st[2])
        if edge in (None, face) or p.get_edgecolor()[3] == 0:
            p.set_edgecolor("white")


def restyle(fig):
    if not BN:
        return
    for ax in fig.axes:
        for ln in ax.get_lines():
            _line(ln)
        for p in ax.patches:
            _patch(p)
        for coll in ax.collections:
            fc = coll.get_facecolor()
            if len(fc) == 1 and _key(fc[0]) in STYLE:
                a = fc[0][3]
                coll.set_facecolor(STYLE[_key(fc[0])][0]); coll.set_alpha(a)
        for t in ax.texts:
            st = STYLE.get(_key(t.get_color()))
            if st:
                t.set_color("#000000" if st[0] in ("#000000", "#3c3c3c", "#505050") else st[0])
            arrow = getattr(t, "arrow_patch", None)
            if arrow is not None:
                sa = STYLE.get(_key(arrow.get_edgecolor()))
                if sa:
                    arrow.set_edgecolor(sa[0])
        leg = ax.get_legend()
        if leg is not None:
            for ln in leg.get_lines():
                _line(ln)
            for p in leg.get_patches():
                _patch(p)
        for lab in (ax.yaxis.label, ax.xaxis.label):
            st = STYLE.get(_key(lab.get_color()))
            if st:
                lab.set_color(st[0])
