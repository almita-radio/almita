"""Build "ALMITA · Apuntes del constructor" (the builder's guide, Spanish): parte1.html (full document) + parte2..5 fragments, figures inlined, PDF via headless Chrome.
Usage: python3 docs/book/build.py          -> ALMITA_libro.pdf (colour)
       python3 docs/book/build.py --bn     -> ALMITA_libro_BN.pdf (black and white: figures from fig_bn/, made with
                                              ALMITA_BN=1 figs_part1.py / figs_part23.py; captions that name colours reworded)
"""
import base64, re, subprocess, sys
from pathlib import Path

HERE = Path(__file__).parent
BN = "--bn" in sys.argv
FIG_DIR = "fig_bn" if BN else "fig"
# black-and-white edition: every sentence that names a colour, said with line styles and shades instead
BN_TEXT = [
    ("Borrador para leer con lápiz · diciembre de 2026", "Borrador para leer con lápiz · diciembre de 2026 · edición en blanco y negro"),
    ("versión del 14 de diciembre de 2026.", "versión del 14 de diciembre de 2026, edición en blanco y negro."),
    ("en un recuadro azul <b>En ALMITA</b>", "en un recuadro <b>En ALMITA</b>"),
    ("La barra azul, el hidrógeno del punto tangente,", "La barra negra, el hidrógeno del punto tangente,"),
    ("cada punto está coloreado con la velocidad", "cada punto está sombreado con la velocidad"),
    ("Rojo se aleja, azul se acerca.", "Oscuro se aleja, claro se acerca; el círculo blanco es el punto tangente."),
    ("En verde, el rango donde", "La franja sombreada es el rango donde"),
    ("Las líneas verdes marcan", "Las dos líneas horizontales marcan"),
    ("En el plano galáctico (verde)", "En el plano galáctico (línea punteada)"),
    ("se aleja (rojo), a <i>l</i> &lt; 0 se acerca (azul).", "se aleja (la línea queda a la derecha del 0), a <i>l</i> &lt; 0 se acerca (queda a la izquierda)."),
    ("(azul, lo que mide la antena)", "(línea continua, lo que mide la antena)"),
    ("La curva entera baja, como la azul.", "La curva entera baja, como la línea continua."),
    ("La curva azul de la figura 4.4", "La línea continua de la figura 4.4"),
    ("(flecha azul)", "(flecha negra)"),
    ("muestra la galaxia girando: rojo a un lado del centro galáctico, azul al otro", "muestra la galaxia girando: velocidades positivas a un lado del centro galáctico, negativas al otro"),
]
IMAGES = {"cover": ("cover_20261105.png", None), "aquila": ("sim_aquila.png", "width:118mm;background:#000"),
          "rotation": ("rotation_20261119.png", "width:100%"), "smc": ("ALMITA_SMC_20261119.png", "width:100%"),
          "azotea": ("almita_azotea.jpg", "width:100%")}
if "--bn" in sys.argv:   # dark-background figure, inverted to grey on white for a black-and-white printer
    IMAGES["smc"] = ("ALMITA_SMC_20261119_bn.png", "width:100%")
    IMAGES["azotea"] = ("almita_azotea_bn.jpg", "width:100%")

html = (HERE / "parte1.html").read_text(encoding="utf-8")
frags = "\n".join((HERE / f"parte{i}.html").read_text(encoding="utf-8") for i in range(2, 6))
html = html.replace("</body>", frags + "\n</body>")
if BN:
    for a, b in BN_TEXT:
        assert html.count(a) == 1, ("BN text not found exactly once", a)
        html = html.replace(a, b)


def fig(m):
    svg = (HERE / FIG_DIR / f"{m.group(1)}.svg").read_text(encoding="utf-8")
    return svg[svg.index("<svg"):]


def img(m):
    name, style = IMAGES[m.group(1)]
    data = base64.b64encode((HERE / "img" / name).read_bytes()).decode()
    st = f' style="{style}"' if style else ""
    mime = "image/jpeg" if name.endswith(".jpg") else "image/png"
    return f'<img src="data:{mime};base64,{data}" alt="{m.group(1)}"{st}>'


# --- print imposition for a ring-bound, double-sided copy (Chrome ignores break-before: right) ---
BLANK = '<div class="blank"></div>'
html = html.replace("</style>", ".blank { page: blank; break-before: page; break-after: page; height: 10mm; } .mk { font-size: 1px; color: #fff; }\n</style>", 1)
# a flyleaf after the cover (the parity pass below keeps the introduction on a right-hand page)
html = html.replace("</section>", "</section>" + BLANK + BLANK, 1)
# the back of every part title page stays blank
html = re.sub(r'(<section class="partpage">.*?</section>)', lambda m: m.group(1) + BLANK, html, flags=re.S)
# markers on what must open on a right-hand (odd) page: the introduction, each part title, every chapter, the first annex
targets = [r'<h1 style="break-before: right"><span class="num">Antes de empezar', r'<section class="partpage">',
           r'<h1><span class="num">Capítulo', r'<h1><span class="num">Anexo A']
k = 0
def mark(m):
    global k
    k += 1
    return m.group(0) + f'<span class="mk">MK{k:02d}MK</span>'
for t in targets:
    html = re.sub(re.escape(t) if not t.startswith("<section") else t, mark, html)
html = re.sub(r"\{\{fig:(\w+)\}\}", fig, html)
html = re.sub(r"\{\{img:(\w+)\}\}", img, html)
def render(h):
    built = HERE / "build" / ("libro_bn.html" if BN else "libro.html"); built.parent.mkdir(exist_ok=True); built.write_text(h, encoding="utf-8")
    pdf = HERE / ("ALMITA_libro_BN.pdf" if BN else "ALMITA_libro.pdf")
    subprocess.run(["google-chrome", "--headless=new", "--disable-gpu", "--no-pdf-header-footer", "--virtual-time-budget=20000",
                    f"--print-to-pdf={pdf}", built.as_uri()], check=True, capture_output=True)
    return pdf


def marker_pages(pdf):
    n = int(re.search(r"Pages:\s+(\d+)", subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True).stdout).group(1))
    pages = {}
    for p in range(1, n + 1):
        t = subprocess.run(["pdftotext", "-f", str(p), "-l", str(p), str(pdf), "-"], capture_output=True, text=True).stdout
        for m in re.findall(r"MK(\d\d)MK", re.sub(r"\s+", "", t)):
            pages.setdefault(int(m), p)
    return pages


pdf = render(html)
pages = marker_pages(pdf)
added = 0
for i in sorted(pages, key=pages.get):            # in page order, so 'added' counts the blanks before each one
    if (pages[i] + added) % 2 == 0:                 # would open on a left-hand page: push it one page on
        tag = f'<span class="mk">MK{i:02d}MK</span>'
        j = html.index(tag); start = max(html.rfind("<section", 0, j), html.rfind("<h1", 0, j))
        html = html[:start] + BLANK + html[start:]; added += 1
pdf = render(html)
pages = marker_pages(pdf)
# --- alphabetical index: page numbers read back from the laid-out PDF, refilled until they stop moving ---
from index_terms import TERMS, MAX_PAGES  # noqa: E402
import unicodedata  # noqa: E402


def page_texts(pdf):
    out = []
    n = int(re.search(r"Pages:\s+(\d+)", subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True).stdout).group(1))
    for p in range(1, n + 1):
        t = subprocess.run(["pdftotext", "-f", str(p), "-l", str(p), str(pdf), "-"], capture_output=True, text=True).stdout
        t = t.replace("\xad", "")
        t = re.sub(r"(\w)-\n(\w)", r"\1\2", t)          # words hyphenated at a line end
        out.append(re.sub(r"\s+", " ", t))
    return out


def ranges(ps):
    ps, out, i = sorted(ps), [], 0
    while i < len(ps):
        j = i
        while j + 1 < len(ps) and ps[j + 1] == ps[j] + 1:
            j += 1
        out.append(str(ps[i]) if i == j else f"{ps[i]}–{ps[j]}"); i = j + 1
    return ", ".join(out)


def make_index(pdf, first_page):
    texts = page_texts(pdf)
    begin = next(i for i, t in enumerate(texts, 1) if "IXBEGIN" in t.replace(" ", ""))
    end = next(i for i, t in enumerate(texts, 1) if "IXEND" in t.replace(" ", ""))
    entries = []
    for label, rx in TERMS:
        hits = {p: len(re.findall(rx, t, flags=re.I)) for p, t in enumerate(texts, 1)
                if first_page <= p and not begin <= p <= end}
        hits = {p: c for p, c in hits.items() if c}
        if not hits:
            print("index: no page for", label); continue
        best = sorted(hits, key=lambda p: (-hits[p], p))[:MAX_PAGES]
        entries.append((label, ranges(best)))
    key = lambda e: unicodedata.normalize("NFD", e[0]).encode("ascii", "ignore").decode().lower()
    out, letter = [], ""
    for label, pg in sorted(entries, key=key):
        L = key((label,))[0].upper()
        if L != letter:
            letter = L; out.append(f'<div class="idxl">{L}</div>')
        out.append(f'<div class="idxe">{label} <span>{pg}</span></div>')
    return "\n".join(out)


body = html.replace("{{index}}", '<span class="mk">IXBEGIN</span>{{index}}<span class="mk">IXEND</span>')
idx, prev = "", None
pdf = render(body.replace("{{index}}", ""))
for _ in range(4):
    idx = make_index(pdf, pages[1])
    if idx == prev:
        break
    pdf = render(body.replace("{{index}}", idx)); prev = idx
pages = marker_pages(pdf)
print("opens on pages:", pages, "all odd:", all(p % 2 for p in pages.values()))
print(pdf, pdf.stat().st_size // 1024, "KB")
