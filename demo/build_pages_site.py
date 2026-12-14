"""Build the almita-radio.space site (Cloudflare Pages) from the demo sources.

The Hugging Face Space serves the bilingual demo/static/home.html with a JS language switch. For search engines the
public site gets one page per language instead: / (Spanish) and /en/ (English), each with its own title, description,
canonical URL, hreflang links, social preview (Open Graph) and structured data (JSON-LD). Everything else (service
worker, recording, console tour, simulator) is the same as in the Space.

Usage:
    python3 demo/build_pages_site.py --out <dir> [--space ~/almita-demo-space]
    (the recording rec/ is taken from the assembled Space; then: wrangler pages deploy <dir> --project-name almita-radio)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shutil
from pathlib import Path

DEMO = Path(__file__).resolve().parent
SITE = "https://almita-radio.space"
REPO = "https://github.com/almita-radio/almita"

META = {
    "es": {
        "path": "/",
        "title": "ALMITA · radiotelescopio casero que observa el hidrógeno de la Vía Láctea",
        "description": "ALMITA es un radiotelescopio amateur hecho en Chile que capta la línea de 21 cm del hidrógeno neutro "
                       "(1420 MHz) y la usa para ver cómo se mueve el gas de la Vía Láctea. Software libre escrito desde "
                       "cero, datos reales y una demo simulada de la consola.",
        "locale": "es_CL",
        "about": "Radioastronomía amateur: la línea de 21 cm del hidrógeno neutro",
    },
    "en": {
        "path": "/en/",
        "title": "ALMITA · a home-built radio telescope that observes the Milky Way's hydrogen",
        "description": "ALMITA is an amateur radio telescope built in Chile that picks up the 21 cm line of neutral hydrogen "
                       "(1420 MHz) and uses it to see how the Milky Way's gas moves. Free software written from scratch, "
                       "real data and a simulated demo of the console.",
        "locale": "en_US",
        "about": "Amateur radio astronomy: the 21 cm line of neutral hydrogen",
    },
}

LANG_SWITCH_SRC = ('  <div class="lang" role="group" aria-label="Idioma / Language">\n'
                   '    <button type="button" data-set="es" aria-pressed="true">ES</button>'
                   '<button type="button" data-set="en" aria-pressed="false">EN</button>\n  </div>')
LANG_JS_SRC = (
    '// language\n'
    'const setL = (l) => { document.body.dataset.l = l; document.documentElement.lang = l;\n'
    '  document.querySelectorAll(".lang button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.set === l)));\n'
    '  try { localStorage.setItem("almita-lang", l); } catch (e) {} };\n'
    'let L = "es"; try { L = localStorage.getItem("almita-lang") || ((navigator.language || "es").toLowerCase().startsWith("es") ? "es" : "en"); } catch (e) {}\n'
    'setL(L);\n'
    'document.querySelectorAll(".lang button").forEach((b) => b.addEventListener("click", () => setL(b.dataset.set)));\n')
TWO_SRC = 'const two = (es, en) => [el("span", { lang: "es" }, es), el("span", { lang: "en" }, en)];'
LANG_CSS = ('.lang a{color:var(--fg3);text-decoration:none;font:600 .72rem var(--mono);letter-spacing:.1em;padding:.35rem .7rem}\n'
            '.lang a[aria-current="page"]{background:var(--h);color:#04202a}\n')


def strip_lang(html: str, drop: str) -> str:
    """Remove every <span lang="drop">...</span>, nested spans included."""
    open_tag = f'<span lang="{drop}">'
    out, i = [], 0
    while (j := html.find(open_tag, i)) >= 0:
        out.append(html[i:j])
        depth, k = 0, j
        for m in re.finditer(r"<span\b|</span>", html[j:]):
            depth += 1 if m.group() != "</span>" else -1
            if depth == 0:
                k = j + m.end()
                break
        else:
            raise ValueError(f"unbalanced {open_tag} at {j}")
        i = k
    out.append(html[i:])
    return "".join(out)


def one(s: str, old: str, new: str) -> str:
    assert s.count(old) == 1, f"expected once: {old[:70]!r} ({s.count(old)})"
    return s.replace(old, new)


def head_tags(lang: str) -> str:
    m, other = META[lang], META["en" if lang == "es" else "es"]
    url, img = SITE + m["path"], SITE + "/project/og-image.png"
    person = {"@type": "Person", "@id": SITE + "/#felipe", "name": "Felipe Fridman G.",
              "homeLocation": {"@type": "Place", "name": "Santiago, Chile"}}
    graph = {
        "@context": "https://schema.org",
        "@graph": [
            {"@type": "WebSite", "@id": SITE + "/#website", "url": SITE + "/", "name": "ALMITA", "inLanguage": ["es", "en"],
             "publisher": {"@id": SITE + "/#felipe"}},
            person,
            {"@type": "WebPage", "@id": url + "#page", "url": url, "name": m["title"], "description": m["description"],
             "inLanguage": lang, "isPartOf": {"@id": SITE + "/#website"}, "author": {"@id": SITE + "/#felipe"},
             "about": m["about"], "primaryImageOfPage": {"@type": "ImageObject", "url": img, "width": 1200, "height": 630}},
            {"@type": "SoftwareSourceCode", "@id": SITE + "/#code", "name": "ALMITA", "codeRepository": REPO,
             "programmingLanguage": "Python", "author": {"@id": SITE + "/#felipe"},
             "description": "Free software for a 21 cm hydrogen-line radio telescope: planning, mount control, "
                            "capture, data reduction, maps and a web console."},
        ],
    }
    esc = lambda t: t.replace("&", "&amp;").replace('"', "&quot;")  # noqa: E731
    return "\n".join([
        f'<link rel="canonical" href="{url}">',
        f'<link rel="alternate" hreflang="es" href="{SITE}/">',
        f'<link rel="alternate" hreflang="en" href="{SITE}/en/">',
        f'<link rel="alternate" hreflang="x-default" href="{SITE}/">',
        '<meta property="og:type" content="website">',
        '<meta property="og:site_name" content="ALMITA">',
        f'<meta property="og:url" content="{url}">',
        f'<meta property="og:title" content="{esc(m["title"])}">',
        f'<meta property="og:description" content="{esc(m["description"])}">',
        f'<meta property="og:image" content="{img}">',
        '<meta property="og:image:width" content="1200"><meta property="og:image:height" content="630">',
        '<meta property="og:image:alt" content="ALMITA logo over a real 21 cm hydrogen spectrum">',
        f'<meta property="og:locale" content="{m["locale"]}"><meta property="og:locale:alternate" content="{other["locale"]}">',
        '<meta name="twitter:card" content="summary_large_image">',
        f'<meta name="author" content="Felipe Fridman G.">',
        f'<script type="application/ld+json">{json.dumps(graph, ensure_ascii=False)}</script>',
    ]) + "\n"


def page(src: str, lang: str) -> str:
    m, drop = META[lang], "en" if lang == "es" else "es"
    s = strip_lang(src, drop)
    s = one(s, '<html lang="es">', f'<html lang="{lang}">')
    s = re.sub(r"<title>[^<]*</title>", f"<title>{m['title']}</title>", s, count=1)
    s = re.sub(r'<meta name="description" content="[^"]*">', f'<meta name="description" content="{m["description"]}">', s, count=1)
    s = re.sub(r'<link rel="canonical" href="[^"]*">\n?', "", s, count=1)
    s = one(s, "</head>", head_tags(lang) + "</head>")
    s = one(s, '<body data-l="es">', f'<body data-l="{lang}">')
    cur = lambda l: ' aria-current="page"' if l == lang else ""  # noqa: E731
    s = one(s, LANG_SWITCH_SRC, '  <nav class="lang" aria-label="Idioma / Language">\n'
            f'    <a href="/" hreflang="es"{cur("es")}>ES</a><a href="/en/" hreflang="en"{cur("en")}>EN</a>\n  </nav>')
    s = one(s, ".lang button{", LANG_CSS + ".lang button{")
    s = one(s, LANG_JS_SRC, "")
    s = one(s, TWO_SRC, f'const two = (es, en) => [el("span", {{ lang: "{lang}" }}, {lang})];')
    return s


def sitemap() -> str:
    today = dt.date.today().isoformat()
    alt = "".join(f'<xhtml:link rel="alternate" hreflang="{h}" href="{SITE}{p}"/>'
                  for h, p in (("es", "/"), ("en", "/en/"), ("x-default", "/")))
    rows = [f"<url><loc>{SITE}{p}</loc><lastmod>{today}</lastmod>{alt}</url>" for p in ("/", "/en/")]
    rows += [f"<url><loc>{SITE}{p}</loc><lastmod>{today}</lastmod></url>" for p in ("/simulator", "/console-tour", "/about-demo")]
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
            'xmlns:xhtml="http://www.w3.org/1999/xhtml">\n' + "\n".join(rows) + "\n</urlset>\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--space", type=Path, default=Path.home() / "almita-demo-space")
    a = ap.parse_args()
    st, out = DEMO / "static", a.out
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    for f in ("sw.js", "about-demo.html", "console-tour.html", "demo.html", "escuchar.html"):
        shutil.copy2(st / f, out / f)
    shutil.copytree(st / "audio", out / "audio")          # /escuchar: made by demo/make_listen_audio.py
    shutil.copytree(st / "project", out / "project")
    # "Apuntes del constructor", the builder's guide: built (not versioned) by docs/book/build.py
    shutil.copy2(DEMO.parent / "docs" / "book" / "ALMITA_libro.pdf", out / "apuntes-del-constructor.pdf")
    sim = (DEMO / "site" / "index.html").read_text().replace('<script src="app.js"></script>', '<script src="sim.js"></script>')
    (out / "simulator.html").write_text(sim)
    shutil.copy2(DEMO / "site" / "app.js", out / "sim.js")
    shutil.copy2(DEMO / "site" / "sky.json", out / "sky.json")
    shutil.copytree(a.space / "rec", out / "rec")
    src = (st / "home.html").read_text()
    (out / "index.html").write_text(page(src, "es"))
    (out / "en").mkdir()
    (out / "en" / "index.html").write_text(page(src, "en"))
    for f in ("_headers", "_redirects", "robots.txt", "404.html"):
        shutil.copy2(DEMO / "cloudflare" / f, out / f)
    (out / "sitemap.xml").write_text(sitemap())
    n = sum(1 for p in out.rglob("*") if p.is_file())
    print(f"{out}: {n} files")


if __name__ == "__main__":
    main()
