"""Test fuer gn_bild: python3 test_gn_bild.py. GN_BEISPIELE=<Ordner mit er.goodnotes, er.pdf, ...> prueft echte Hefte."""
import io
import os
import pathlib
import subprocess
import sys
import tempfile
from dataclasses import replace

import numpy as np
import pymupdf
from PIL import Image, ImageFilter

from goodnotes2pdf import bild as gn_bild
from goodnotes2pdf.typen import Bild, Form, FormatFehler, Seite, Strich, Text, Vorlage

SCHWARZ = (0, 0, 0, 1)


def datei(im, art, **k):
    im.save(b := io.BytesIO(), art, **k)
    return b.getvalue()


def pixel(seite, dpi=132):  # bei 132 dpi ist ein Pixel eine Goodnotes-Einheit
    p = seite.get_pixmap(dpi=dpi, alpha=False)
    return np.frombuffer(p.samples, np.uint8).reshape(p.h, p.w, 3).astype(int)


def malen(objekte, anhaenge=None, seite=None):
    b = gn_bild.heft_pdf([(seite or Seite("s", 600, 300, None, ""), objekte)], (anhaenge or {}).__getitem__)
    return pymupdf.open("pdf", b)[0]


def scheitert(f, *a, wort=""):
    try:
        f(*a)
    except FormatFehler as e:
        assert wort in str(e), e
    else:
        raise AssertionError("FormatFehler erwartet: " + wort)


def aehnlich(ist, soll, spiel=6):
    assert abs(np.array(ist) - soll).max() <= spiel, (ist, soll)


# Groesse, Strich, Umriss, Tipp, Form
s = malen([Strich([("M", 50, 50), ("L", 200, 50)], SCHWARZ, 10), Strich([("M", 300, 50)], (1, 0, 0, 1), 20),
           Strich([("M", 50, 100), ("L", 150, 100), ("L", 150, 150), ("L", 50, 150), ("Z",)], (0, 0, 1, 1)),
           Form([("M", 300, 100), ("L", 400, 100), ("L", 400, 150), ("L", 300, 150), ("Z",)], SCHWARZ, 4, (0, 1, 0, 1))])
p = pixel(s)
assert p.shape == (300, 600, 3) and abs(s.rect.width - 600 * 72 / 132) < 0.01
for (x, y), f in {(100, 50): (0, 0, 0), (47, 50): (0, 0, 0), (43, 50): (255,) * 3, (300, 57): (255, 0, 0), (100, 125): (0, 0, 255),
                  (350, 125): (0, 255, 0), (300, 125): (0, 0, 0), (500, 250): (255,) * 3}.items():
    aehnlich(p[y, x], f)

# Fueller: Breite waechst, halbe Deckkraft addiert sich nicht mit sich selbst
p = pixel(malen([Strich([("M", 50, 50), ("C", 150, 50, 150, 50, 250, 50), ("L", 350, 50)], (0, 0, 0, .5), breiten=[4, 20, 40])]))
dick = lambda x: (p[:, x, 0] < 200).sum()
assert dick(60) < 10 < dick(245) < 23 and 35 < dick(345) < 42, (dick(60), dick(245), dick(345))
assert set(np.unique(p[50, 60:340, 0])) <= {126, 127, 128, 129}
scheitert(malen, [Strich([("M", 0, 0), ("L", 9, 9)], SCHWARZ, breiten=[1])], wort="Breiten")

# Marker multipliziert, Schrift darunter bleibt schwarz, auf dunklem Papier bleibt helle Schrift hell
p = pixel(malen([Strich([("M", 50, 50), ("L", 200, 50)], SCHWARZ, 4), Strich([("M", 20, 50), ("L", 250, 50)], (1, 1, 0, .5), 24, marker=True)]))
aehnlich(p[50, 100], (0, 0, 0))
aehnlich(p[58, 100], (255, 255, 128))
p = pixel(malen([Strich([("M", 50, 50), ("L", 200, 50)], (.99, .99, .99, 1), 4)]))
assert p[200, 300].max() < 60 and p[50, 100].min() > 240, "weisse Tinte ohne Vorlage braucht dunklen Grund"

# Text steht als Text im PDF
satz = "Äöüß é ñ Ångström αβγδΩπ ∫∑√≤≠≈∞∈ℝ→±·"
s = malen([Text(satz + "\nze\u0301ro\u200b und ein langer Satz, der sicher umbricht", (20, 20, 300, 90)), Text("schräg", (400, 100, 100, 20), winkel=90),
           Text("😀", (400, 200, 100, 20)), Text("", (0, 0, 0, 0))])
t = " ".join(s.get_text().split())
assert satz in t and "zéro und ein langer Satz, der sicher umbricht" in t and "schräg" in t, t
assert max(w[2] for w in s.get_text("words") if w[1] < 60 and w[0] < 200) < 360 * 72 / 132
assert [w[3] - w[1] > w[2] - w[0] for w in s.get_text("words") if w[4] == "schräg"] == [True]
assert all("+" in f[3] for f in s.get_fonts()) and len(s.parent.tobytes()) < 200_000, "Schrift nicht verkleinert"

# Bilder: aufrecht, gedreht, EXIF-Drehung, WEBP, HEIC
im = Image.new("RGB", (80, 40), "blue")
im.paste("red", (0, 0, 20, 40))  # links rot
ex = Image.Exif()
ex[0x0112] = 6
quer = im.rotate(90, expand=True)
anh = {"png": datei(im, "PNG"), "exif": datei(quer, "JPEG", exif=ex.tobytes(), quality=95), "webp": datei(im, "WEBP", lossless=True),
       "kaputt": b"\xff\xd8\xff\xe0abc", "ton": b"\0\0\0\x18ftypmp42" + bytes(40)}
with tempfile.TemporaryDirectory() as d:
    a = pathlib.Path(d)
    (a / "a.png").write_bytes(anh["png"])
    if sys.platform == "darwin":
        subprocess.run(["sips", "-s", "format", "heic", a / "a.png", "--out", a / "a.heic"], capture_output=True, check=True)
        anh["heic"] = (a / "a.heic").read_bytes()
for art in [k for k in anh if k not in ("kaputt", "ton")]:
    p = pixel(malen([Bild(art, (100, 100, 80, 40)), Bild(art, (300, 100, 80, 40), 90)], anh))
    aehnlich(p[120, 108], (255, 0, 0), 12)
    aehnlich(p[120, 170], (0, 0, 255), 12)
    aehnlich(p[88, 340], (255, 0, 0), 12)  # im Uhrzeigersinn: links wird oben
    aehnlich(p[150, 340], (0, 0, 255), 12)
for art in ("kaputt", "ton"):
    scheitert(malen, [Bild(art, (0, 0, 9, 9))], anh, wort="Bild")

# Vorlage: verschobene CropBox und gedreht; Lage muss der gerenderten Quellseite gleichen, Text bleibt
for dreh in (0, 90, 180, 270):
    with pymupdf.open() as q:
        v = q.new_page(width=300, height=400)
        v.draw_rect((60, 60, 120, 90), fill=(1, 0, 0))
        v.insert_text((70, 200), "Skript Füße")
        v.add_rect_annot((200, 300, 250, 350)).update(fill_color=(0, 1, 0))  # Anmerkung muss sichtbar bleiben
        v.set_cropbox((50, 50, 290, 390))
        v.set_rotation(dreh)
        soll, r, roh = pixel(v), v.rect, q.tobytes()
    s = Seite("s", r.width * 132 / 72, r.height * 132 / 72, Vorlage("v", 0), "")
    d = pymupdf.open("pdf", gn_bild.heft_pdf([(s, []), (s, [])], lambda _: roh))
    for seite in d:
        p = pixel(seite)
        assert p.shape == soll.shape and abs(p - soll).mean() < 1 and "Skript Füße" in seite.get_text(), dreh
scheitert(malen, [], {"v": roh}, Seite("s", 9, 9, Vorlage("v", 7), ""), wort="Seite 8")
scheitert(malen, [], {"v": b"%PDF-1.4 Muell"}, Seite("s", 9, 9, Vorlage("v", 0), ""), wort="Vorlage")
assert pixel(malen([], anh, Seite("s", 80, 40, Vorlage("png", 0), "")))[20, 5, 0] > 250

# Whiteboard
wand = Seite("w", 0, 0, None, "")
assert [round(z) for z in malen([], seite=wand).rect] == [0, 0, 595, 842]
s = malen([Strich([("M", -500, -500), ("L", -300, -400)], SCHWARZ, 10)], seite=wand)
assert abs(s.rect.width - (200 + 10 + 80) * 72 / 132) < 0.1
aehnlich(pixel(s)[45, 45], (0, 0, 0))
scheitert(malen, [Strich([("M", 0, 0), ("L", 90000, 5000)], SCHWARZ, 10)], None, wand, wort="weit verteilt")
weiss, bunt = [Strich([("M", 50, y), ("L", 250, y)], f, 20) for y, f in ((50, (1, 1, 1, 1)), (150, (.9, .7, 0, 1)))]
assert pixel(malen([weiss, bunt, bunt], seite=wand)).min(axis=2)[40:55, 60:100].max() < 200  # weisse Tinte bleibt sichtbar
scheitert(malen, [Text("Zeile\n" * 200, (10, 10, 300, 50))], wort="unten aus der Seite")
scheitert(malen, [Strich([("M", float("nan"), 0), ("L", 1, 1)], SCHWARZ, 1)], wort="endlich")
scheitert(malen, [], None, Seite("s", 1e9, 5, None, ""), wort="Seitengroesse")

# Gleiche Eingabe, gleiche Bytes, auch in einem anderen Prozess
if len(sys.argv) > 1:
    sys.stdout.write(__import__("hashlib").sha1(malen([Text(satz, (0, 0, 300, 50)), Bild("png", (0, 0, 9, 9))], anh).parent.tobytes(no_new_id=True)).hexdigest())
    sys.exit()
laeufe = {subprocess.run([sys.executable, "-W", "ignore", __file__, "summe"], capture_output=True, text=True, check=True).stdout for _ in range(2)}
assert len(laeufe) == 1 and len(laeufe.pop()) == 40

if ordner := os.environ.get("GN_BEISPIELE"):
    from goodnotes2pdf import db as gn_db
    from goodnotes2pdf import striche as gn_striche

    def weit(m):
        return np.asarray(Image.fromarray(m.astype("uint8") * 255).filter(ImageFilter.MaxFilter(3))) > 0

    for name in ("er", "rl"):
        q = gn_db.Datei(pathlib.Path(ordner, f"{name}.goodnotes"))
        seiten = q.hefte()[0].seiten[:4]
        if name == "rl":  # dieses offizielle PDF wurde ohne Seitenhintergrund exportiert
            seiten = [replace(s, vorlage=None) for s in seiten]
        eigen = pymupdf.open("pdf", gn_bild.heft_pdf([(s, gn_striche.objekte(q.rohdaten(s))) for s in seiten], q.anhang))
        leer = pymupdf.open("pdf", gn_bild.heft_pdf([(s, []) for s in seiten], q.anhang))
        soll = pymupdf.open(pathlib.Path(ordner, f"{name}.pdf"))
        for i in range(len(seiten)):
            assert abs(np.array(eigen[i].rect) - soll[i].rect).max() < 0.1
            e, o, grund = (pixel(d[i], 100) for d in (eigen, soll, leer))
            te, to = abs(e - grund).max(2) > 60, abs(o - grund).max(2) > 60
            treffer, genau = (to & weit(te)).sum() / to.sum(), (te & weit(to)).sum() / te.sum()
            assert treffer > 0.995 and genau > 0.995, (name, i, treffer, genau)
    print("ok, mit Beispielheften")
else:
    print("ok, nur selbst erzeugte Faelle (GN_BEISPIELE fehlt)")
