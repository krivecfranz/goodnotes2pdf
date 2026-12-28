"""gn_bild - zeichnet dekodierte Goodnotes-Seiten als Vektor-PDF.

heft_pdf(seiten, anhang) -> PDF-Bytes, eine PDF-Seite je Goodnotes-Seite. Gleiche Eingabe ergibt gleiche Bytes.
Goodnotes rechnet mit 132 Einheiten je Zoll, das PDF mit 72: Punkte = Einheiten * 72 / 132.
"""
import io
import math
from dataclasses import replace
import pathlib
import subprocess
import tempfile
import unicodedata

import pymupdf
from PIL import Image, ImageOps

from .typen import Bild, Form, FormatFehler, Strich, Text

PT = 72 / 132
A4 = (595.28, 841.89)
RAND = 40               # Einheiten um den Inhalt eines Whiteboards
MAX_BOARD = 3500  # Einheiten: darueber wird normale Schrift im Bild fuer Claude kleiner als etwa 7 Pixel
MAX_SEITE = 14400       # Punkte, Grenze des PDF-Formats
MAX_PIXEL = 100_000_000
SCHRIFTEN = [f"/System/Library/Fonts/Supplemental/{n}" for n in ("Arial.ttf", "Arial Unicode.ttf", "STIXTwoMath.otf")]


def matrix(kasten, winkel):
    """Ursprung in die linke obere Ecke des Kastens, um seine Mitte im Uhrzeigersinn gedreht (y zeigt nach unten)."""
    x, y, b, h = kasten
    c, s = math.cos(math.radians(winkel)), math.sin(math.radians(winkel))
    return "%.6f %.6f %.6f %.6f %.3f %.3f cm" % (
        c, s, -s, c, x + b / 2 - c * b / 2 + s * h / 2, y + h / 2 - s * b / 2 - c * h / 2)


def pfad_ops(pfad):
    ops = {"M": "%.2f %.2f m", "L": "%.2f %.2f l", "C": "%.2f %.2f %.2f %.2f %.2f %.2f c", "Z": "h"}
    return "\n".join(ops[p[0]] % tuple(p[1:]) for p in pfad)


def fueller_ops(pfad, breiten):
    """Wechselnde Breite: Kreise entlang der Linie, dazwischen Vierecke, alles gleich herum und in einem Zug gefuellt.
    So deckt sich eine halb durchsichtige Farbe nicht selbst zu."""
    enden = [p for p in pfad if p[0] != "Z"]
    if len(enden) != len(pfad) or len(enden) != len(breiten):
        raise FormatFehler(f"Fueller: {len(breiten)} Breiten fuer {len(pfad)} Pfadbefehle")
    aus = []

    def kreis(x, y, r):
        k = r * 0.5523
        aus.append(pfad_ops([("M", x + r, y), ("C", x + r, y + k, x + k, y + r, x, y + r),
                             ("C", x - k, y + r, x - r, y + k, x - r, y), ("C", x - r, y - k, x - k, y - r, x, y - r),
                             ("C", x + k, y - r, x + r, y - k, x + r, y), ("Z",)]))

    x0 = y0 = r0 = 0.0
    for p, breite in zip(enden, breiten):
        x, y, r = p[-2], p[-1], breite / 2
        n = 1
        if p[0] == "C":
            lang = math.dist((x0, y0), p[1:3]) + math.dist(p[1:3], p[3:5]) + math.dist(p[3:5], p[5:7])
            n = min(16, max(1, math.ceil(lang / 3))) if lang < math.inf else 1
        if p[0] == "M":
            kreis(x, y, r)
        else:
            ax, ay, ar = x0, y0, r0
            for i in range(1, n + 1):
                t = i / n
                if p[0] == "C":
                    g = ((1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t ** 3)
                    bx = g[0] * x0 + g[1] * p[1] + g[2] * p[3] + g[3] * x
                    by = g[0] * y0 + g[1] * p[2] + g[2] * p[4] + g[3] * y
                else:
                    bx, by = x, y
                br = r0 + (r - r0) * t
                if d := math.dist((ax, ay), (bx, by)):
                    nx, ny = (by - ay) / d, (ax - bx) / d
                    aus.append(pfad_ops([("M", ax + nx * ar, ay + ny * ar), ("L", bx + nx * br, by + ny * br),
                                         ("L", bx - nx * br, by - ny * br), ("L", ax - nx * ar, ay - ny * ar), ("Z",)]))
                kreis(bx, by, br)
                ax, ay, ar = bx, by, br
        x0, y0, r0 = x, y, r
    return "\n".join(aus)


def rahmen(objekte):
    """Rahmen um alles Gezeichnete in Einheiten: (x0, y0, x1, y1), None ohne Inhalt."""
    xs, ys = [], []
    for o in objekte:
        if isinstance(o, (Strich, Form)):
            rand = max([o.breite, *(getattr(o, "breiten", None) or [])]) / 2
            zahlen = [z for p in o.pfad for z in p[1:]]
            px, py = zahlen[::2], zahlen[1::2]
        else:
            x, y, b, h = o.kasten
            c, s = abs(math.cos(math.radians(o.winkel))), abs(math.sin(math.radians(o.winkel)))
            dx, dy, rand = (b * c + h * s) / 2, (b * s + h * c) / 2, 0
            px, py = (x + b / 2 - dx, x + b / 2 + dx), (y + h / 2 - dy, y + h / 2 + dy)
        if px:
            xs += min(px) - rand, max(px) + rand
            ys += min(py) - rand, max(py) + rand
    if not all(map(math.isfinite, xs + ys)):
        raise FormatFehler("Koordinate ist keine endliche Zahl")
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


def bild_bytes(b):
    """Anhang -> Bytes, die MuPDF aufrecht einbettet. HEIC wandelt sips um, das zu macOS gehoert."""
    if b[4:8] == b"ftyp":
        with tempfile.TemporaryDirectory() as t:
            ein, aus = pathlib.Path(t, "a.heic"), pathlib.Path(t, "a.jpg")
            ein.write_bytes(b)
            try:
                subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", ein, "--out", aus], capture_output=True, timeout=60)
                b = aus.read_bytes()
            except (OSError, subprocess.TimeoutExpired):
                raise FormatFehler("Bild (HEIC) laesst sich nicht umwandeln") from None
    try:
        with Image.open(io.BytesIO(b)) as im:
            if im.width * im.height > MAX_PIXEL:
                raise FormatFehler(f"Bild zu gross: {im.width}x{im.height}")
            if im.getexif().get(0x0112, 1) != 1 or im.format not in ("JPEG", "PNG", "JPEG2000"):
                art = {"format": "JPEG", "quality": 92} if im.format == "JPEG" else {"format": "PNG"}
                ImageOps.exif_transpose(im).save(puffer := io.BytesIO(), **art)
                b = puffer.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as e:
        raise FormatFehler(f"Bild nicht lesbar: {type(e).__name__}, beginnt mit {b[:8].hex()}") from None
    return b


class Zeichner:
    def __init__(self, anhang):
        self.anhang, self.doc = anhang, pymupdf.open()
        self.bilder, self.schriften, self.pdfs, self.drehung = {}, {}, {}, {}

    def benutze(self, art, name, wert):
        self.mittel.setdefault(art, {})[name] = wert
        return f"/{name}"

    def farbe(self, rgba, marker=False):
        """Farbe fuer Fuellung und Linie. Marker: Goodnotes multipliziert den Untergrund mit 1 - a * (1 - rgb)."""
        r, g, b, a = (min(1.0, max(0.0, c)) for c in rgba)
        name = f"G{round(a * 1000)}{'M' if marker else ''}"
        self.benutze("ExtGState", name, f"<</ca {a:.3f}/CA {a:.3f}/BM/{'Multiply' if marker else 'Normal'}>>")
        return f"/{name} gs {r:.4f} {g:.4f} {b:.4f} rg {r:.4f} {g:.4f} {b:.4f} RG"

    def bild(self, id_):
        if id_ not in self.bilder:
            b = bild_bytes(self.anhang(id_))
            try:
                self.bilder[id_] = self.seite.insert_image(self.seite.rect, stream=b)
            except Exception as e:  # MuPDF wirft viele Arten
                raise FormatFehler(f"Bild nicht lesbar: {e}") from None
        return self.benutze("XObject", f"B{self.bilder[id_]}", f"{self.bilder[id_]} 0 R")

    def schrift(self, zeichen):
        """-> (Schrift, Nummer im PDF, Glyphe) der ersten Schrift, die das Zeichen hat."""
        for pfad in SCHRIFTEN:
            if pfad not in self.schriften:
                self.schriften[pfad] = [pymupdf.Font(fontfile=pfad), None]
            eintrag = self.schriften[pfad]
            if g := eintrag[0].has_glyph(ord(zeichen)):
                if not eintrag[1]:
                    eintrag[1] = self.seite.insert_font(fontname="S" + pathlib.Path(pfad).stem.replace(" ", ""), fontfile=pfad)
                return eintrag[0], eintrag[1], g
        return self.schrift("\N{WHITE SQUARE}")  # sichtbar statt verschluckt, etwa bei Emojis

    # ponytail: eine Schrift und Groesse je Textfeld, linksbuendig, keine Ligaturen, kein Arabisch/Hebraeisch;
    # mehr geht erst, wenn gn_typen.Text Absaetze und Schnitte kennt
    def text(self, o):
        breite, zeilen = o.kasten[2] * 1.1, []  # Arial laeuft etwas anders als die Schrift der App: 10 % Luft vor dem Umbruch
        for absatz in unicodedata.normalize("NFC", o.text).expandtabs(4).splitlines():
            glyphen = []
            for z in absatz:
                if unicodedata.category(z) not in ("Cc", "Cf") and not 0xFE00 <= ord(z) <= 0xFE0F:
                    f, nr, g = self.schrift(z)
                    glyphen.append((z, nr, g, f.glyph_advance(ord(z)) * o.groesse))
            while True:
                summe, ende, wort = 0.0, len(glyphen), 0
                for i, (z, _, _, vor) in enumerate(glyphen):
                    if z == " ":
                        wort = i + 1
                    elif breite > 0 and summe + vor > breite and i:
                        ende = wort or i
                        break
                    summe += vor
                zeilen.append(glyphen[:ende])
                glyphen = glyphen[ende:]
                if not glyphen:
                    break
        if not o.winkel and self.boden and o.kasten[1] + o.groesse * (0.95 + 1.2 * (len(zeilen) - 1)) > self.boden:
            raise FormatFehler("Text laeuft unten aus der Seite")
        aus = ["q", matrix(o.kasten, o.winkel), self.farbe(o.farbe), "BT"]
        for n, zeile in enumerate(zeilen):
            aus.append(f"1 0 0 -1 0 {o.groesse * (0.95 + 1.2 * n):.2f} Tm")
            nr = None
            for _, neu, g, _ in zeile:
                if neu != nr:
                    aus.append(f"{self.benutze('Font', f'F{neu}', f'{neu} 0 R')} {o.groesse:.2f} Tf")
                    nr = neu
                aus.append(f"<{g:04x}> Tj")
        return "\n".join([*aus, "ET Q"])

    def objekt(self, o):
        if isinstance(o, Strich):
            if not o.pfad:
                return ""
            f = self.farbe(o.farbe, o.marker)
            if o.breiten is not None:
                return f"{f}\n{fueller_ops(o.pfad, o.breiten)}\nf"
            if not o.breite:
                return f"{f}\n{pfad_ops(o.pfad)}\nf"
            pfad = o.pfad if len(o.pfad) > 1 else [*o.pfad, ("L", *o.pfad[0][1:])]  # Tipp: ein Punkt
            return f"{f} {o.breite:.3f} w\n{pfad_ops(pfad)}\nS"
        if isinstance(o, Form):
            p, aus = pfad_ops(o.pfad), []
            if o.fuellung:
                aus += self.farbe(o.fuellung), p, "f"
            if o.rand and o.breite:
                aus += self.farbe(o.rand), f"{o.breite:.3f} w", p, "S"
            return "\n".join(aus)
        if isinstance(o, Text):
            return self.text(o)
        if isinstance(o, Bild):
            # Bilder stehen im PDF auf dem Kopf: das Einheitsquadrat auf den Kasten spiegeln
            return "\n".join(["q", self.farbe((0, 0, 0, 1)), matrix(o.kasten, o.winkel),
                              f"{o.kasten[2]:.3f} 0 0 {-o.kasten[3]:.3f} 0 {o.kasten[3]:.3f} cm {self.bild(o.anhang)} Do Q"])
        raise FormatFehler(f"unbekanntes Objekt {type(o).__name__}")

    def vorne(self, s, objekte):
        """Neue Seite mit allem ausser einem PDF-Hintergrund."""
        x = y = 0.0
        k, (b, h) = PT, (s.breite * PT, s.hoehe * PT)
        r = rahmen(objekte)  # prueft nebenbei alle Koordinaten
        if s.breite == 0:
            b, h = A4
            if r:
                x, y = r[0] - RAND, r[1] - RAND
                b, h = r[2] + RAND - x, r[3] + RAND - y
                if max(b, h) > MAX_BOARD:  # ponytail: in Kacheln teilen, wenn solche Whiteboards wirklich vorkommen
                    raise FormatFehler("Whiteboard zu weit verteilt, Schrift waere nicht mehr lesbar")
                b, h = b * k, h * k
        if not (1 <= b <= MAX_SEITE and 1 <= h <= MAX_SEITE):
            raise FormatFehler(f"Seitengroesse {s.breite} x {s.hoehe}")
        self.seite, self.mittel, self.boden = self.doc.new_page(width=b, height=h), {}, s.hoehe
        teile = [f"q {k:.8f} 0 0 {-k:.8f} {-x * k:.4f} {h + y * k:.4f} cm 1 J 1 j"]
        if s.vorlage and s.vorlage.anhang:
            if s.breite == 0:
                raise FormatFehler("Whiteboard mit Vorlage")
            if not self.quelle(s.vorlage.anhang):
                teile.append(self.objekt(Bild(s.vorlage.anhang, (0, 0, s.breite, s.hoehe))))
        else:
            # Ohne Vorlage kennen wir die Papierfarbe nicht. Ist die meiste Tinte fast weiss, war das Papier dunkel.
            tinte = [o.farbe for o in objekte if isinstance(o, (Strich, Text)) and not getattr(o, "marker", False)]
            if sum(min(f[:3]) > 0.8 for f in tinte) * 2 > len(tinte):
                teile.append(f"0.12 0.12 0.13 rg {x:.2f} {y:.2f} {b / k:.2f} {h / k:.2f} re f")
            else:  # einzelne weisse Striche zwischen bunten: grau, sonst waeren sie unsichtbar
                objekte = [replace(o, farbe=(0.55, 0.55, 0.55, o.farbe[3])) if isinstance(o, (Strich, Text)) and min(o.farbe[:3]) > 0.8
                           else o for o in objekte]
        teile += map(self.objekt, objekte)
        nr = self.doc.get_new_xref()
        self.doc.update_object(nr, "<<>>")
        self.doc.update_stream(nr, "\n".join([*teile, "Q"]).encode())
        self.doc.xref_set_key(self.seite.xref, "Contents", f"{nr} 0 R")
        self.doc.xref_set_key(self.seite.xref, "Resources", "<<" + "".join(
            f"/{art}<<{''.join(f'/{n} {w}' for n, w in d.items())}>>" for art, d in self.mittel.items()) + ">>")

    def quelle(self, id_):
        """Das Vorlagen-PDF, einmal geoeffnet; None, wenn der Anhang ein Bild ist."""
        if id_ not in self.pdfs:
            b, d = self.anhang(id_), None
            if b"%PDF" in b[:1024]:
                try:
                    d = pymupdf.open(stream=b, filetype="pdf")
                except Exception as e:
                    raise FormatFehler(f"Vorlage nicht lesbar: {e}") from None
                if d.needs_pass:
                    raise FormatFehler("Vorlage ist mit Passwort geschuetzt")
            self.pdfs[id_] = d
        return self.pdfs[id_]

    def hinten(self, nr, vorlage):
        """PDF-Hintergrund als Formular unter die Tinte legen: Textebene bleibt, jede Quellseite steht nur einmal im PDF."""
        d = self.quelle(vorlage.anhang)
        if not 0 <= vorlage.seite < len(d):
            raise FormatFehler(f"Vorlage hat {len(d)} Seiten, gesucht ist Seite {vorlage.seite + 1}")
        try:
            q, ziel = d[vorlage.seite], self.doc[nr]
            if q.first_annot or q.first_widget:  # Anmerkungen und ausgefuellte Felder gingen beim Einbetten sonst verloren
                d.bake()
                q = d[vorlage.seite]
            # show_pdf_page rechnet bei gedrehten Quellseiten falsch: Drehung herausnehmen und selbst angeben
            dreh = self.drehung.setdefault((vorlage.anhang, vorlage.seite), q.rotation)
            q.set_rotation(0)
            ziel.show_pdf_page(ziel.rect, d, vorlage.seite, rotate=-dreh, overlay=False)
        except Exception as e:
            raise FormatFehler(f"Vorlage nicht lesbar: {e}") from None


def heft_pdf(seiten, anhang):
    """seiten: Liste aus (Seite, objekte), anhang: Funktion ID -> Bytes. -> PDF-Bytes. FormatFehler, wenn etwas nicht passt."""
    if not seiten:
        raise FormatFehler("Heft ohne Seiten")
    z = Zeichner(anhang)
    for s, objekte in seiten:
        z.vorne(s, objekte)
    if z.schriften:
        z.doc.subset_fonts()  # vor den Hintergruenden, damit deren Schriften unberuehrt bleiben
    for nr, (s, _) in enumerate(seiten):
        if s.vorlage and s.vorlage.anhang and z.quelle(s.vorlage.anhang):
            z.hinten(nr, s.vorlage)
    return z.doc.tobytes(garbage=1, deflate=True, no_new_id=True)
