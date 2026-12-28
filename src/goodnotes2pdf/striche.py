"""Uebersetzt die Rohdaten einer Goodnotes-Seite in Strich, Form, Text und Bild (typen)."""
import cmath
import itertools
import math
import re
import struct
import uuid

import numpy as np

from .db import lz4_block
from .typen import Bild, Form, FormatFehler, Strich, Text

GRENZE = 64 << 20   # mehr entpackt kein echtes Objekt


# --- Drahtformat ---------------------------------------------------------------------------------

def _varint(b, i):
    wert = 0
    for s in range(0, 70, 7):
        if i >= len(b):
            raise FormatFehler("protobuf: abgeschnitten")
        wert |= (b[i] & 127) << s
        i += 1
        if b[i - 1] < 128:
            return wert, i
    raise FormatFehler("protobuf: varint zu lang")


def _felder(b):
    """Nachricht -> {Feldnummer: [Werte]}; Werte sind int, float oder bytes."""
    aus, i = {}, 0
    while i < len(b):
        kopf, i = _varint(b, i)
        art = kopf & 7
        if art == 0:
            wert, i = _varint(b, i)
        else:
            if art == 2:
                n, i = _varint(b, i)
            elif art in (1, 5):
                n = 8 if art == 1 else 4
            else:
                raise FormatFehler(f"protobuf: Drahttyp {art}")
            if i + n > len(b):
                raise FormatFehler("protobuf: abgeschnitten")
            wert = b[i:i + n]
            i += n
            if art != 2:
                wert = struct.unpack("<d" if art == 1 else "<f", wert)[0]
        aus.setdefault(kopf >> 3, []).append(wert)
    return aus


def _alle(f, nr, art):
    werte = f.get(nr, [])
    if any(type(w) is not art for w in werte):
        raise FormatFehler(f"protobuf: Feld {nr} hat den falschen Typ")
    return werte


def _wert(f, nr, art, sonst=None):
    return (_alle(f, nr, art) or [art() if sonst is None else sonst])[-1]   # proto3 laesst Nullwerte weg


def _unter(f, nr):
    return _felder(_wert(f, nr, bytes))


def _zahlen(b, n):
    f = _felder(b)
    return tuple(_wert(f, k, float) for k in range(1, n + 1))


def _punkte(f, nr):
    return [_zahlen(p, 2) for p in _alle(f, nr, bytes)]


def _entpacken(b):
    """Apples LZ4-Rahmen: bv41 (gepackt), bv4- (roh), bv4$ (Ende)."""
    aus, i = bytearray(), 0
    while (marke := b[i:i + 4]) != b"bv4$":
        if marke not in (b"bv41", b"bv4-") or i + 12 > len(b):
            raise FormatFehler("bv4: unbekannter oder abgeschnittener Rahmen")
        gepackt = marke == b"bv41"
        gross, klein = struct.unpack_from("<II", b, i + 4)
        i += 12 if gepackt else 8
        n = klein if gepackt else gross
        if i + n > len(b) or len(aus) + gross > GRENZE:
            raise FormatFehler("bv4: Laenge passt nicht")
        aus += lz4_block(b[i:i + n], gross) if gepackt else b[i:i + n]
        i += n
    if i + 4 != len(b):
        raise FormatFehler("bv4: Daten nach dem Ende")
    return bytes(aus)


def _tpl(b):
    """tpl-Puffer -> (Signatur, Werte). A(..) wird eine Liste, bei S(..) aus Tupeln."""
    b = _entpacken(b)
    ende = b.find(0, 8)
    if b[:4] != b"tpl\0" or ende < 0 or struct.unpack_from("<I", b, 4)[0] != len(b):
        raise FormatFehler("tpl: Kopf passt nicht")
    signatur, i, werte = b[8:ende].decode("latin-1"), ende + 1, []
    # 'u' ist laut tpl uint32, Goodnotes legt darin float32 ab; 'f' ist float64
    for feld, struktur, einzel, nackt in re.findall(r"(A\((?:S\((\w+)\)|(\w))\)|S\(\w+\)|(\w))", signatur):
        form = "<" + (struktur or einzel or nackt or feld[2:-1]).translate({117: "f", 118: "H", 102: "d"})
        if not re.fullmatch("<[fHd]+", form):
            raise FormatFehler(f"tpl: Signatur {signatur[:80]!r}")
        anzahl, gross = 1, struct.calcsize(form)
        if feld[0] == "A":
            if i + 4 > len(b):
                raise FormatFehler("tpl: abgeschnitten")
            anzahl = struct.unpack_from("<I", b, i)[0]
            i += 4
        if i + anzahl * gross > len(b):
            raise FormatFehler("tpl: abgeschnitten")
        liste = list(struct.iter_unpack(form, b[i:i + anzahl * gross]))
        i += anzahl * gross
        if einzel or nackt:
            liste = [x[0] for x in liste]
        werte.append(liste if feld[0] == "A" else liste[0])
    if i != len(b):
        raise FormatFehler("tpl: Reste am Ende")
    return signatur, werte


# --- Pfade ---------------------------------------------------------------------------------------

def _quad(p, c, e):
    return ("C", p[0] + (c[0] - p[0]) * 2 / 3, p[1] + (c[1] - p[1]) * 2 / 3,
            e[0] + (c[0] - e[0]) * 2 / 3, e[1] + (c[1] - e[1]) * 2 / 3, e[0], e[1])


def _bogen(mx, my, rx, ry, von, weite, drehung=0.0):
    """Ellipsenbogen als Startpunkt und Kubiken, hoechstens 90 Grad je Stueck."""
    n = max(1, math.ceil(abs(weite) / (math.pi / 2) - 1e-6))
    schritt, co, si = weite / n, math.cos(drehung), math.sin(drehung)
    k = 4 / 3 * math.tan(schritt / 4)

    def punkt(x, y):
        return mx + rx * x * co - ry * y * si, my + rx * x * si + ry * y * co

    start, aus = punkt(math.cos(von), math.sin(von)), []
    for j in range(n):
        a, b = von + j * schritt, von + (j + 1) * schritt
        ca, sa, cb, sb = math.cos(a), math.sin(a), math.cos(b), math.sin(b)
        aus.append(("C", *punkt(ca - k * sa, sa + k * ca), *punkt(cb + k * sb, sb - k * cb), *punkt(cb, sb)))
    return start, aus


def _ellipse(mx, my, rx, ry, drehung=0.0):
    start, bogen = _bogen(mx, my, rx, ry, 0.0, 2 * math.pi, drehung)
    return [("M", *start), *bogen, ("Z",)]


def _mittellinie(befehle, starts, quads):
    """0 = neuer Teilpfad, 1 = quadratische Kurve. starts: (x, y), quads: (cx, cy, x, y)."""
    if set(befehle) - {0, 1} or befehle.count(0) != len(starts) or befehle.count(1) != len(quads) or befehle[:1] == [1]:
        raise FormatFehler("Strich: Befehle passen nicht zu den Punkten")
    starts, quads, pfad = iter(starts), iter(quads), []
    for b in befehle:
        if b == 0:
            ort = next(starts)
            pfad.append(("M", *ort))
        else:
            cx, cy, x, y = next(quads)
            pfad.append(_quad(ort, (cx, cy), (x, y)))
            ort = (x, y)
    return pfad


def _umriss(gruppen, arten, *zahlen, uhr):
    """Geschlossene Teilpfade; arten: 0 Start, 1 quadratisch, 2 kubisch, 3 Kreisbogen, 6 Ellipsenbogen."""
    if sum(gruppen) != len(arten):
        raise FormatFehler("Umriss: Gruppen passen nicht")
    starts, quads, kubiken, boegen = map(iter, zahlen)
    uhr, arten, pfad = iter(uhr), iter(arten), []

    def hole(quelle, n):
        return [next(quelle) for _ in range(n)]

    try:
        for gruppe in gruppen:
            ort = None
            for art in hole(arten, gruppe):
                if (ort is None) != (art == 0):
                    raise FormatFehler("Umriss: Teilpfad beginnt nicht mit einem Startpunkt")
                if art == 0:
                    stuecke = [("M", *hole(starts, 2))]
                elif art == 1:
                    cx, cy, x, y = hole(quads, 4)
                    stuecke = [_quad(ort, (cx, cy), (x, y))]
                elif art == 2:
                    stuecke = [("C", *hole(kubiken, 6))]
                elif art in (3, 6):
                    mx, my, rx = hole(boegen, 3)
                    ry = next(boegen) if art == 6 else rx
                    von, bis = hole(boegen, 2)
                    drehung = next(boegen) if art == 6 else 0.0
                    if not math.isfinite(von + bis):
                        raise FormatFehler("Umriss: Winkel")
                    # Richtung zaehlt wie in CoreGraphics mit y nach oben: 1 = fallender Winkel
                    weite = bis - von
                    if abs(weite) < 2 * math.pi - 1e-4:
                        weite = -(-weite % (2 * math.pi)) if next(uhr) else weite % (2 * math.pi)
                    else:
                        weite = math.copysign(2 * math.pi, -1 if next(uhr) else 1)
                    anfang, stuecke = _bogen(mx, my, rx, ry, von, weite, drehung)
                    if math.dist(anfang, ort) > 1e-3:
                        stuecke.insert(0, ("L", *anfang))
                else:
                    raise FormatFehler(f"Umriss: Befehl {art}")
                pfad += stuecke
                ort = pfad[-1][-2:]
            pfad.append(("Z",))
    except StopIteration:
        raise FormatFehler("Umriss: zu wenig Punkte") from None
    if any(next(q, None) is not None for q in (starts, quads, kubiken, boegen, uhr)):
        raise FormatFehler("Umriss: Punkte uebrig")
    return pfad


def _verschoben(pfad, dx, dy):
    return [(b[0], *(w + (dy if j % 2 else dx) for j, w in enumerate(b[1:]))) for b in pfad]


def _polylinie(punkte, zu=False):
    return [("L" if j else "M", *p) for j, p in enumerate(punkte)] + [("Z",)] * zu


def _flach(pfad, breiten=None):
    """Teilpfade als dichte Punktlisten (x, y, breite)."""
    teile, breite, gesamt = [], 0.0, 0.0
    for j, b in enumerate(pfad):
        ziel = b[-2:]
        neu = breiten[j] if breiten else 0.0
        if b[0] == "M":
            teile.append([(*ziel, neu)])
        else:
            if b[0] == "Z":
                ziel = teile[-1][0][:2]
            ort = teile[-1][-1][:2]
            ecken = [ort, b[1:3], b[3:5], ziel] if b[0] == "C" else [ort, ziel]
            lang = sum(math.dist(p, q) for p, q in zip(ecken, ecken[1:]))
            gesamt += lang + 0.25
            if not gesamt <= 1e5:
                raise FormatFehler("Pfad: zu lang zum Zerlegen")
            n = max(1, math.ceil(lang * 4))     # Schritte von hoechstens 0,25 Einheiten, etwa 0,05 mm
            for k in range(1, n + 1):
                t = k / n
                s = 1 - t
                if b[0] == "C":
                    p = [s * s * s * w0 + 3 * s * s * t * w1 + 3 * s * t * t * w2 + t * t * t * w3
                         for w0, w1, w2, w3 in zip(*ecken)]
                else:
                    p = [s * w0 + t * w1 for w0, w1 in zip(*ecken)]
                teile[-1].append((*p, breite + (neu - breite) * t))
        breite = neu
    return teile


def _stuecke(teile, sichtbar):
    """Behaelt die sichtbaren Punkte; sichtbar(teil) liefert je Punkt wahr oder falsch. -> Pfad, Breiten"""
    pfad, breiten = [], []
    for teil in teile:
        for da, stueck in itertools.groupby(zip(teil, sichtbar(teil)), lambda x: bool(x[1])):
            stueck = [p for p, _ in stueck]
            if da and (len(stueck) > 1 or len(teil) == 1):
                pfad += _polylinie([p[:2] for p in stueck])
                breiten += [p[2] for p in stueck]
    return pfad, breiten


def _gestrichelt(pfad, muster):
    """Vertrag kennt keine Strichelung, also wird der Pfad zerlegt. muster: Strich, Luecke, ..."""
    muster = list(muster) * (1 + len(muster) % 2)
    gesamt = sum(muster)
    if not muster:
        return pfad
    if not (min(muster) >= 0 and 0.1 < gesamt < 1e6):
        raise FormatFehler("Strichelung ungueltig")

    def sichtbar(teil):
        weg = 0.0
        for a, b in zip([teil[0], *teil], teil):
            weg += math.dist(a[:2], b[:2])
            rest, j = weg % gesamt, 0
            while j < len(muster) - 1 and rest >= muster[j]:
                rest -= muster[j]
                j += 1
            yield j % 2 == 0
    return _stuecke(_flach(pfad), sichtbar)[0]


def _ausserhalb(radierer):
    """Prueft Punkte gegen die Umrisse der Radierer (Windungszahl je Teilpfad)."""
    flaechen, arbeit = [], [0]
    for umriss in radierer:
        for teil in _flach(umriss):
            p = np.array(teil[::4] + teil[:1])[:, :2]
            flaechen.append((p.min(0), p.max(0), p[:-1], p[1:]))

    def sichtbar(teil):
        p = np.array(teil)[:, :2]
        weg = np.zeros(len(p), bool)
        for klein, gross, a, b in flaechen:
            nah = np.flatnonzero(((p >= klein) & (p <= gross)).all(1) & ~weg)
            arbeit[0] += len(nah) * len(a) + len(p)
            if arbeit[0] > 1e9:
                raise FormatFehler("Radierer: zu aufwendig")
            for k in range(0, len(nah), 256):
                q = p[nah[k:k + 256], None]
                seite = (b[:, 0] - a[:, 0]) * (q[..., 1] - a[:, 1]) - (q[..., 0] - a[:, 0]) * (b[:, 1] - a[:, 1])
                hoch, runter = (a[:, 1] <= q[..., 1]) & (b[:, 1] > q[..., 1]), (a[:, 1] > q[..., 1]) & (b[:, 1] <= q[..., 1])
                weg[nah[k:k + 256]] = ((hoch & (seite > 0)).sum(1) - (runter & (seite < 0)).sum(1)) != 0
        return ~weg
    return sichtbar


def _hobby(punkte):
    """Kurve durch alle Punkte nach Hobby (1986), offene Enden mit curl 1."""
    n = len(punkte) - 1
    if n == 1:
        return _polylinie(punkte)
    if n > 200:
        raise FormatFehler("Linie: zu viele Punkte")
    z = [complex(*p) for p in punkte]
    if any(a == b for a, b in zip(z, z[1:])):
        raise FormatFehler("Linie: doppelter Punkt")
    d = [abs(b - a) for a, b in zip(z, z[1:])]
    knick = [0.0] + [cmath.phase((z[k + 1] - z[k]) / (z[k] - z[k - 1])) for k in range(1, n)] + [0.0]
    m, r = np.zeros((n + 1, n + 1)), np.zeros(n + 1)
    m[0, :2], m[n, n - 1:] = 1, 1
    r[0] = -knick[1]
    for k in range(1, n):
        a, b = 1 / d[k - 1], 1 / d[k]
        m[k, k - 1:k + 2] = a, 2 * (a + b), b
        r[k] = -2 * knick[k] * a - knick[k + 1] * b
    ab = np.linalg.solve(m, r)

    def rho(a, b):
        return (2 + math.sqrt(2) * (math.sin(a) - math.sin(b) / 16) * (math.sin(b) - math.sin(a) / 16)
                * (math.cos(a) - math.cos(b))) / (3 + 1.5 * (math.sqrt(5) - 1) * math.cos(a)
                                                  + 1.5 * (3 - math.sqrt(5)) * math.cos(b))
    pfad = [("M", *punkte[0])]
    for k in range(n):
        a, b = float(ab[k]), float(-knick[k + 1] - ab[k + 1])
        u = z[k] + cmath.exp(1j * a) * (z[k + 1] - z[k]) * rho(a, b)
        v = z[k + 1] - cmath.exp(-1j * b) * (z[k + 1] - z[k]) * rho(b, a)
        pfad.append(("C", u.real, u.imag, v.real, v.imag, *punkte[k + 1]))
    return pfad


def _runde_ecken(ecken):
    """Geschlossenes Vieleck; ecken: (x, y, radius)."""
    pfad = []
    for j, (x, y, r) in enumerate(ecken):
        an = []
        for nx, ny, _ in (ecken[j - 1], ecken[(j + 1) % len(ecken)]):
            lang = math.dist((x, y), (nx, ny)) or 1.0
            t = min(max(r, 0.0) / lang, 0.5)
            an.append((x + (nx - x) * t, y + (ny - y) * t))
        pfad.append(("L" if pfad else "M", *an[0]))
        if r > 0:
            pfad.append(_quad(an[0], (x, y), an[1]))
    return pfad + [("Z",)]


# --- Objekte -------------------------------------------------------------------------------------

def _farbe(b):
    f = _zahlen(b, 4)
    if not all(-0.01 <= w <= 1.01 for w in f):
        raise FormatFehler("Farbe ausserhalb von 0 bis 1")
    return tuple(min(max(w, 0.0), 1.0) for w in f)


def _pinselform(b):
    """PenStrokeShape -> Pfad, Breite, Strichelung"""
    f = _felder(b)
    if set(f) - {1, 2, 3, 4, 5, 15} or len(set(f) & {1, 2, 3, 4}) != 1:
        raise FormatFehler(f"Form: Art {sorted(f)}")
    if 1 in f:
        punkte = _punkte(_unter(f, 1), 1)
        pfad = _polylinie(punkte[:-1], True) if len(punkte) > 3 and punkte[0] == punkte[-1] else _polylinie(punkte)
    elif 2 in f:
        k = _unter(f, 2)
        a, c, e = (_zahlen(_wert(k, n, bytes), 2) for n in (1, 2, 3))
        pfad = [("M", *a), _quad(a, c, e)]
    else:
        k = _unter(f, 3 if 3 in f else 4)
        (x, y), (b1, b2), winkel = _zahlen(_wert(k, 1, bytes), 2), _zahlen(_wert(k, 2, bytes), 2), _wert(k, 3, float)
        if 4 in f:
            pfad = _ellipse(x, y, b1, b2, winkel)
        else:
            co, si = math.cos(winkel), math.sin(winkel)
            pfad = _polylinie([(x + u * co - v * si, y + u * si + v * co) for u, v in
                               ((-b1 / 2, -b2 / 2), (b1 / 2, -b2 / 2), (b1 / 2, b2 / 2), (-b1 / 2, b2 / 2))], True)
    return pfad, _wert(f, 15, float), _gepackte(_unter(f, 5), 1)


def _gepackte(f, nr):
    """repeated float, gepackt oder einzeln"""
    aus = []
    for w in f.get(nr, []):
        if type(w) is bytes and len(w) % 4 == 0:
            aus += [x[0] for x in struct.iter_unpack("<f", w)]
        elif type(w) is float:
            aus.append(w)
        else:
            raise FormatFehler("Strichelung ungueltig")
    return aus


KONSTANT = "vuA(v)A(S(uu))A(S(uuuu))"
UMRISS = "vA(v)A(u)A(u)A(v)A(v)A(u)A(u)A(u)A(u)A(v)"
BLEISTIFT = "vuA(v)A(S(uuuuu))A(S(uuuuuuuuuuu))A(S(uu))A(v)A(S(uu))A(S(uuuu))A(u)"


def _tupel(liste, n):
    if len(liste) % n:
        raise FormatFehler("Strich: Punktzahl geht nicht auf")
    return list(zip(*[iter(liste)] * n))


def _strich(f, welt):
    farbe, mischen = _farbe(_wert(f, 4, bytes)), _wert(f, 5, int)
    if mischen > 1:
        raise FormatFehler(f"Strich: Mischmodus {mischen}")
    if _wert(f, 20, bytes):
        return []                           # Klebeband: bewusst weggelassen, darf nichts verdecken
    dx, dy = welt["eltern"](f, 100)
    tx, ty = _zahlen(_wert(f, 6, bytes), 2)
    signatur, w = _tpl(_wert(f, 2, bytes))
    breite, breiten, umriss = 0.0, None, None
    muster = _gepackte(_unter(f, 11), 1)
    if signatur in (KONSTANT, KONSTANT + "vA(f)"):
        breite, pfad = w[1], _mittellinie(w[2], w[3], w[4])
        muster = muster or w[6:] and w[6]
        if form := _wert(f, 9, bytes):
            if pfad:
                raise FormatFehler("Strich: Pfad und Form zugleich")
            pfad, breite, eigenes = _pinselform(form)
            muster = eigenes or muster
    elif signatur == BLEISTIFT:
        # ponytail: Neigung und Druck je Punkt (faellt nur an der Spitze unter 1) und Koernung bleiben weg
        if any(w[5:]):
            raise FormatFehler("Bleistift: unbekannte Zusatzdaten")
        breite, pfad = w[1], _mittellinie(w[2], [p[:2] for p in w[3]], [p[1:3] + p[6:8] for p in w[4]])
    elif signatur == UMRISS:
        umriss = _umriss(w[4], w[5], *w[6:10], uhr=w[10])
        starts, quads = _tupel(w[2], 3), _tupel(w[3], 6)
        pfad = _mittellinie(w[1], [p[:2] for p in starts], [p[:2] + p[3:5] for p in quads])
        starts, quads = iter(starts), iter(quads)
        breiten = [2 * (next(quads)[5] if b else next(starts)[2]) for b in w[1]]     # gespeichert ist die halbe Breite
        if pfad and not umriss:
            raise FormatFehler("Strich: Umriss fehlt")
    else:
        raise FormatFehler(f"Strich: Signatur {signatur[:80]!r}")
    if muster and umriss is None:
        pfad = _gestrichelt(pfad, muster)
    elif muster:
        raise FormatFehler("Strich: Strichelung an einem Umriss")
    radierer = []
    for r in _alle(f, 16, bytes):
        art, r = _tpl(r)
        if art != "vS(vvvvvvvv)S(uuuuuu)" or not all(abs(m - e) < 1e-3 for m, e in zip(r[2], (1, 0, 0, 1))):
            raise FormatFehler("Radierer: unbekannter oder gedrehter Verweis")
        kennung = str(uuid.UUID(bytes=struct.pack("<8H", *r[1]))).upper()
        if kennung not in welt["radierer"]:
            raise FormatFehler("Radierer: Verweis ohne Objekt")
        radierer.append(_verschoben(welt["radierer"][kennung], *r[2][4:]))
    if radierer and pfad:
        # Goodnotes speichert Strich und Radierer getrennt; mit seiner Matrix liegt der Radierer im System des Strichs
        # ponytail: an der Mittellinie geschnitten, das runde Ende ragt um die halbe Strichbreite in die Luecke
        pfad, neu = _stuecke(_flach(pfad, breiten), _ausserhalb(radierer))
        umriss, breiten = None, neu if breiten else None
    pfad = umriss or pfad
    if not pfad:
        return []
    if not umriss and not breiten and not breite > 0:
        raise FormatFehler("Strich: keine Breite")
    return [Strich(_verschoben(pfad, dx + tx, dy + ty), farbe, 0.0 if umriss else breite or max(breiten),
                   None if umriss else breiten, mischen == 1)]


def _bild(f, welt):
    if _wert(f, 7, bytes):
        return []                           # Sticker aus der Elemente-Sammlung: bewusst weggelassen
    if welt["eltern"](f, 100) != (0.0, 0.0):
        raise FormatFehler("Bild auf einem Notizzettel")
    f3 = _unter(f, 3)
    (x, y), (b, h) = _zahlen(_wert(f3, 1, bytes), 2), _zahlen(_wert(f3, 2, bytes), 2)
    if not (b > 0 and h > 0):
        raise FormatFehler("Bild ohne Groesse")
    return [Bild(_zeichen(_wert(f, 4, bytes)), (x - b / 2, y - h / 2, b, h), math.degrees(_wert(f3, 3, float)))]


def _formel(f, welt):
    return _bild({k: v for k, v in f.items() if k != 7}, welt)      # Aufbau wie ein Bild, nur Feld 7 ist die Version


def _fuellung(f, welt):
    if welt["eltern"](f, 100) != (0.0, 0.0):
        raise FormatFehler("Fuellung auf einem Notizzettel")
    tx, ty = _zahlen(_wert(f, 6, bytes), 2)
    farbe, formen = _farbe(_wert(f, 7, bytes)), _alle(f, 4, bytes)
    if not formen:
        raise FormatFehler("Fuellung ohne Form")
    return [Form(_verschoben(_pinselform(s)[0], tx, ty), None, 0.0, farbe) for s in formen]


def _zeichen(b):
    try:
        return b.decode()
    except UnicodeDecodeError:
        raise FormatFehler("Text ist kein UTF-8") from None


def _ganz(f, nr, sonst):
    w = _wert(f, nr, int, sonst)
    return w - (1 << 64) if w >> 63 else w


def _text(b, kasten):
    """RichTextRaw im aeusseren Kasten (x, y, breite, hoehe) -> [Text]"""
    f = _felder(b)
    roh = _wert(_unter(f, 1), 2, bytes)
    if not roh:
        return []
    grund = _unter(_unter(f, 5), 1)
    text, stile, nummer, absatz = "", {}, 0, True
    for lauf in _alle(_felder(_entpacken(roh)), 1, bytes):
        lauf = _felder(lauf)
        stueck, stil, block = _zeichen(_wert(lauf, 1, bytes)), _unter(lauf, 2), _unter(lauf, 3)
        if absatz and stueck:
            liste = _unter(block, 3) if 3 in block else {1: [(1 << 64) - 1]}
            art, start = _ganz(liste, 1, 0), _ganz(liste, 2, 0)
            if art not in (-1, 0, 1):
                raise FormatFehler(f"Text: Listenart {art}")
            # Die gespeicherte Startnummer gilt nur am Listenanfang; mitten in der Liste ist sie in echten Daten veraltet
            nummer = (nummer + 1 if nummer or start < 1 else start) if art == 1 else 0
            if stueck.strip():
                text += "    " * min(max(_ganz(block, 7, 0), 0), 20) + {-1: "", 0: "\u2022 ", 1: f"{nummer}. "}[art]
        text += stueck
        absatz = stueck.endswith("\n") if stueck else absatz
        gross = _wert(stil, 40, float, -404.0)
        gross = gross if gross > 0 else _wert(grund, 40, float)
        farbe = _farbe(_wert(stil if 3 in stil else grund, 3, bytes))
        stile[gross, farbe] = stile.get((gross, farbe), 0) + len(stueck.strip())
    if not text.strip():
        return []
    # ponytail: der Vertrag kennt eine Groesse und Farbe je Text, es gilt die haeufigste
    gross, farbe = max(stile, key=stile.get)
    if not 0 < gross < 1e4:
        raise FormatFehler("Text: Schriftgroesse")
    oben, links, unten, rechts = _zahlen(_wert(f, 10, bytes), 4)
    x, y, b, h = kasten
    b, h, hoch = b - links - rechts, h - oben - unten, _zahlen(_wert(f, 2, bytes), 2)[1]
    return [Text(text.rstrip("\n"), (x + links, y + oben + max(0.0, h - hoch) / 2, b, max(h, hoch) if hoch > h else hoch),
                 farbe, gross)]


_RTF = re.compile(rb"\\([a-zA-Z]+)(-?\d{1,9})? ?|\\'([0-9a-fA-F]{2})|\\(.)|([{}])|([^\\{}\r\n]+)|[\r\n]+", re.S)


def _rtf(b):
    """RTF, wie Cocoa es schreibt -> Text, haeufigste Groesse, haeufigste Farbe"""
    aus, farben, stile, stapel = [], [[0, 0, 0]], {}, []
    ziel, gross, farbe, ersatz, durch, ueber, ort = "", 12.0, 0, 1, False, 0, 0       # ziel: "" = sichtbarer Text
    for m in _RTF.finditer(b):
        if m.start() != ort:
            break
        ort = m.end()
        wort, zahl, hexa, zeichen, klammer, klar = m.groups()
        wort, zahl, stueck = (wort or b"").decode(), int(zahl or 0), ""
        if klammer == b"{":
            stapel.append((ziel, gross, farbe, ersatz, durch))
        elif klammer:
            if not stapel:
                raise FormatFehler("RTF: Klammern")
            ziel, gross, farbe, ersatz, durch = stapel.pop()
        elif hexa:
            stueck = bytes.fromhex(hexa.decode()).decode("cp1252", "replace")
        elif klar:
            stueck = klar.decode("cp1252", "replace")
            if ziel == "colortbl":
                farben += [[0, 0, 0] for _ in range(klar.count(b";"))]
        elif zeichen == b"*" or wort in ("fonttbl", "stylesheet", "info", "colortbl"):
            ziel = wort or "*"
        elif zeichen:
            stueck = "\n" if zeichen in b"\r\n" else {b"~": "\u00a0", b"_": "-", b"-": ""}.get(zeichen, zeichen.decode("cp1252", "replace"))
        elif wort in ("red", "green", "blue") and ziel == "colortbl":
            farben[-1][("red", "green", "blue").index(wort)] = min(max(zahl, 0), 255) / 255
        elif wort == "ansicpg" and zahl != 1252 or wort in ("pict", "NeXTGraphic"):
            raise FormatFehler(f"RTF: {wort} {zahl}")
        elif wort == "fs":
            gross = zahl / 2
        elif wort in ("cf", "plain"):
            farbe = zahl
        elif wort == "strike":
            durch = m.group(2) != b"0"                                      # Durchgestrichenes gilt nicht
        elif wort == "uc":
            ersatz = zahl
        elif wort == "u":
            stueck = chr(zahl & 0xffff)
        else:
            stueck = {"par": "\n", "line": "\n", "tab": "\t", "emdash": "\u2014", "endash": "\u2013", "bullet": "\u2022"}.get(wort, "")
        if stueck and not ziel:
            stueck, ueber = (stueck, ersatz) if wort == "u" else (stueck[ueber:], max(0, ueber - len(stueck)))
            if durch:
                continue
            aus.append(stueck)
            stile[gross, farbe] = stile.get((gross, farbe), 0) + len(stueck.strip())
    if ort != len(b) or stapel or not b.startswith(b"{\\rtf1"):
        raise FormatFehler("RTF: abgeschnitten oder unbekannt")
    gross, farbe = max(stile, key=stile.get, default=(12.0, 0))
    if not 0 <= farbe < len(farben):
        raise FormatFehler("RTF: Farbe fehlt")
    text = "".join(aus).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return text, gross, (*farben[farbe], 1.0)


def _textfeld(f, welt):
    if welt["eltern"](f, 100) != (0.0, 0.0):
        raise FormatFehler("Text auf einem Notizzettel")

    def rechteck(nr):
        r = _unter(f, nr)
        return (*_zahlen(_wert(r, 1, bytes), 2), *_zahlen(_wert(r, 2, bytes), 2))

    (x, y, b, h), (u, v, m, n) = rechteck(2), rechteck(3)
    a, c, d, e, tx, ty = _zahlen(_wert(f, 4, bytes), 6)
    mx, my = u + m / 2, v + n / 2
    mx, my = a * mx + d * my + tx, c * mx + e * my + ty
    mass = math.hypot(a, c)
    # Das aeussere Rechteck muss zur Matrix passen, sonst ist unsere Lesart falsch
    if not (mass > 0 and math.dist((mx, my), (x + b / 2, y + h / 2)) < 2 and abs(a - e) + abs(c + d) < 1e-2):
        raise FormatFehler("Text: Lage")
    winkel = math.degrees(math.atan2(c, a))
    grund, rand, breite = _farbe(_wert(f, 9, bytes)), _farbe(_wert(f, 7, bytes)), _wert(f, 8, float)
    rand = rand if rand[3] > 0 and breite > 0 else None
    aus = []
    if grund[3] > 0 or rand:
        if abs(winkel) > 0.01:
            raise FormatFehler("Text: gedrehter Hintergrund")
        r = _wert(f, 16, float)
        aus.append(Form(_runde_ecken([(x, y, r), (x + b, y, r), (x + b, y + h, r), (x, y + h, r)]), rand,
                        breite if rand else 0.0, grund if grund[3] > 0 else None))
    text, gross, farbe = _rtf(_wert(f, 6, bytes))
    if text.strip():
        aus.append(Text(text.rstrip("\n"), (mx - m * mass / 2, my - n * mass / 2, m * mass, n * mass), farbe,
                        gross * mass, winkel))
    return aus


def _kasten(f, text):
    """Lage aus transform (20) und sizingStrategy (21)"""
    lage, mass = _unter(f, 20), _unter(f, 21)
    if _wert(lage, 2, float) or _wert(lage, 3, float) != 1.0:
        raise FormatFehler("Form: Drehung oder Massstab")
    inhalt, polster = _zahlen(_wert(text, 2, bytes), 2), _zahlen(_wert(text, 10, bytes), 4)
    breit, hoch = inhalt[0] + polster[1] + polster[3], inhalt[1] + polster[0] + polster[2]
    if len(mass) != 1:
        raise FormatFehler("Form: Groesse fehlt")
    if 1 in mass:
        breit, hoch = _zahlen(_wert(mass, 1, bytes), 2)
    elif 2 in mass:
        breit, klein, gross = _zahlen(_wert(mass, 2, bytes), 3)
        hoch = min(max(hoch, klein), gross)
    elif 3 in mass:
        b1, b2, h1, h2 = _zahlen(_wert(mass, 3, bytes), 4)
        breit, hoch = min(max(breit, b1), b2), min(max(hoch, h1), h2)
    else:
        raise FormatFehler(f"Form: Groessenart {list(mass)}")
    return (*_zahlen(_wert(lage, 1, bytes), 2), breit, hoch)


def _rand(b):
    """SerializedShapeStroke -> Farbe, Breite, Strichelung"""
    f = _felder(b)
    muster = _unter(f, 2)
    if set(muster) - {1, 2}:
        raise FormatFehler("Rand: Muster")
    return _schattierung(_unter(f, 3)), _wert(f, 1, float), _zahlen(_wert(muster, 2, bytes), 2) if 2 in muster else ()


def _schattierung(f):
    if set(f) - {1}:
        raise FormatFehler("Farbe: Art der Schattierung")
    return _farbe(_wert(f, 1, bytes))


def _form(f, welt):
    if welt["eltern"](f, 6) != (0.0, 0.0):
        raise FormatFehler("Form auf einem Notizzettel")
    x, y, b, h = welt["kaesten"][_wert(f, 1, bytes)]
    art = _unter(f, 22)
    if list(art) == [1]:
        r = min(max(_wert(_unter(art, 1), 1, float), 0.0), b / 2, h / 2)
        ecken = [(x, y, r), (x + b, y, r), (x + b, y + h, r), (x, y + h, r)]
        pfad = _runde_ecken(ecken)
    elif list(art) == [2] and not _wert(art, 2, bytes):
        pfad = _ellipse(x + b / 2, y + h / 2, b / 2, h / 2)
    elif list(art) == [3]:
        pfad = []
        for zug in _alle(_unter(art, 3), 1, bytes):
            zug = _felder(zug)
            punkte = [_felder(p) for p in _alle(zug, 1, bytes)]
            if not _wert(zug, 2, int) or not all(_wert(p, 2, int) for p in punkte):
                raise FormatFehler("Form: offene oder geschwungene Kontur")
            pfad += _runde_ecken([(x + u * b, y + v * h, _wert(p, 3, float))
                                  for p in punkte for u, v in [_zahlen(_wert(p, 1, bytes), 2)]])
    else:
        raise FormatFehler(f"Form: Geometrie {list(art)}")
    fuellung = _schattierung(_unter(_unter(f, 30), 1))
    rand, breite, muster = _rand(_wert(f, 31, bytes))
    fuellung, rand = fuellung if fuellung[3] > 0 else None, rand if rand[3] > 0 and breite > 0 else None
    aus = []
    if muster and rand:
        aus, rand = [Form(_gestrichelt(pfad, muster), rand, breite, None)], None
    if fuellung or rand:
        aus.insert(0, Form(pfad, rand, breite if rand else 0.0, fuellung))
    return aus + _text(_wert(f, 32, bytes), (x, y, b, h))


def _notizzettel(f, welt):
    x, y, b, h = welt["kaesten"][_wert(f, 1, bytes)]
    ecken = [(x, y, 4.0), (x + b, y, 4.0), (x + b, y + h, 4.0), (x, y + h, 4.0)]
    return [Form(_runde_ecken(ecken), None, 0.0, _farbe(_wert(f, 30, bytes))), *_text(_wert(f, 31, bytes), (x, y, b, h))]


def _linie(f, welt):
    if welt["eltern"](f, 6) != (0.0, 0.0):
        raise FormatFehler("Linie auf einem Notizzettel")
    if (20 in f) == (21 in f):
        raise FormatFehler("Linie: Geometrie")
    g = _unter(f, 20 if 20 in f else 21)

    def ende(nr):
        e = _unter(g, nr)
        if list(e) == [1]:
            return _zahlen(_wert(e, 1, bytes), 2)
        if list(e) != [2]:
            raise FormatFehler("Linie: Endpunkt")
        e = _unter(e, 2)
        kasten = welt["kaesten"].get(_wert(_unter(e, 1), 1, bytes))
        if kasten is None:
            raise FormatFehler("Linie: verbundene Form fehlt")
        x, y, b, h = kasten
        w = _wert(e, 2, float)
        return x + b / 2 + b / 2 * math.cos(w), y + h / 2 - h / 2 * math.sin(w)     # Winkel mit y nach oben

    punkte = [ende(1), *_punkte(g, 2), ende(3)]
    if 20 in f:
        pfad = _hobby(punkte)
    else:
        if _wert(_unter(g, 5), 1, float):
            raise FormatFehler("Linie: gedrehter Winkelzug")
        senkrecht, ecken = _wert(g, 4, int), punkte[:1]
        for x, y in punkte[1:]:
            u, v = ecken[-1]
            if abs(u - x) > 0.01 and abs(v - y) > 0.01:
                ecken.append((u, y) if senkrecht else (x, v))
                senkrecht = not senkrecht
            else:
                senkrecht = abs(u - x) <= 0.01
            ecken.append((x, y))
        pfad = _polylinie(ecken)
    farbe, breite, muster = _rand(_wert(f, 32, bytes))
    aus = [Form(_gestrichelt(pfad, muster), farbe, breite, None)]
    enden = [w for b in pfad for w in zip(b[1::2], b[2::2])]
    for nr, reihe in ((30, enden), (31, enden[::-1])):
        art, spitze = _wert(f, nr, int), reihe[0]
        if art > 2:
            raise FormatFehler(f"Linie: Pfeil {art}")
        hinten = next((p for p in reihe if math.dist(p, spitze) > 1e-3), None)
        if art and hinten:
            # ponytail: Laenge 14 und 34 Grad sind an einem fremden Bild abgelesen, nicht aus den Daten
            w = math.atan2(spitze[1] - hinten[1], spitze[0] - hinten[0])
            a, b = ((spitze[0] - 14 * math.cos(w + d), spitze[1] - 14 * math.sin(w + d)) for d in (0.593, -0.593))
            aus.append(Form(_polylinie([a, spitze, b], art == 2), farbe, breite, farbe if art == 2 else None))
    return aus


# --- Textdokumente (Yjs, Update-Format 1) --------------------------------------------------------

class _Yjs:
    """Setzt ein Yjs-Update zusammen und liefert den Text der Wurzel "content".

    Jeder Block wird in Einheiten der Laenge 1 zerlegt; die Reihenfolge folgt YATA wie in Yjs.
    """
    def __init__(self, b):
        self.b, self.i = b, 0
        self.einheiten, self.anfang, self.weiter = {}, {}, {}      # Kennung -> Einheit; Elternteil -> erste; -> naechste
        warten = []
        for _ in range(self.zahl()):
            bloecke, wer, takt = self.zahl(), self.zahl(), self.zahl()
            reihe = []
            for _ in range(bloecke):
                neu = self.block(wer, takt)
                takt += len(neu)
                reihe += neu
                if len(reihe) > 1_000_000:
                    raise FormatFehler("Yjs: zu gross")
            warten.append(reihe[::-1])
        weg = []
        for _ in range(self.zahl()):
            wer = self.zahl()
            weg += [(wer, self.zahl(), self.zahl()) for _ in range(self.zahl())]
        if self.i != len(b):
            raise FormatFehler("Yjs: Reste am Ende")
        while any(warten):
            stand = len(self.einheiten)
            for reihe in warten:
                while reihe and all(k is None or k in self.einheiten for k in reihe[-1]["braucht"]):
                    self.einfuegen(reihe.pop())
            if stand == len(self.einheiten):
                raise FormatFehler("Yjs: Aenderungen fehlen")
        for wer, ab, n in weg:
            for k in range(ab, ab + min(n, len(self.einheiten) + 1)):
                if (wer, k) in self.einheiten:
                    self.einheiten[wer, k]["wert"] = None

    def byte(self):
        self.i += 1
        if self.i > len(self.b):
            raise FormatFehler("Yjs: abgeschnitten")
        return self.b[self.i - 1]

    def zahl(self):
        wert, self.i = _varint(self.b, self.i)
        return wert

    def bytes(self):
        n = self.zahl()
        self.i += n
        if self.i > len(self.b):
            raise FormatFehler("Yjs: abgeschnitten")
        return self.b[self.i - n:self.i]

    def kennung(self):
        return self.zahl(), self.zahl()

    def irgendwas(self, tiefe=0):
        """Ueberliest einen lib0-Any-Wert (Attribute und Ablageorte tragen keinen Text)."""
        art = self.byte()
        if tiefe > 50 or art < 116:
            raise FormatFehler("Yjs: Wertart")
        if art == 125:
            while self.byte() > 127:
                pass
        elif art in (122, 123, 124):
            for _ in range(4 if art == 124 else 8):
                self.byte()
        elif art in (116, 119):
            self.bytes()
        elif art in (117, 118):
            for _ in range(self.zahl()):
                if art == 118:
                    self.bytes()
                self.irgendwas(tiefe + 1)

    def block(self, wer, takt):
        """Ein Block -> Einheiten. wert: UTF-16-Bytes, ("typ", nr) oder None fuer unsichtbar."""
        info = self.byte()
        art = info & 31
        if art == 0:
            n = self.zahl()
            if n > 1_000_000:
                raise FormatFehler("Yjs: zu gross")
            return [{"id": (wer, takt + k), "braucht": (), "gc": True, "wert": None} for k in range(n)]
        links = self.kennung() if info & 128 else None
        rechts = self.kennung() if info & 64 else None
        eltern, attribut = None, False
        if not info & 192:
            eltern = _zeichen(self.bytes()) if self.zahl() else self.kennung()
            if info & 32:
                self.bytes()
                attribut = True
        if art == 1:
            n = self.zahl()
            if n > 1_000_000:
                raise FormatFehler("Yjs: zu gross")
            werte = [None] * n
        elif art == 4:
            roh = _zeichen(self.bytes()).encode("utf-16-le")
            werte = [roh[k:k + 2] for k in range(0, len(roh), 2)]
        elif art == 6:
            self.bytes(), self.bytes()
            werte = [None]
        elif art == 7:
            typ = self.zahl()
            if typ in (3, 5):
                self.bytes()
            werte = [("typ", typ)]
        elif art == 8:
            werte = [("wert", 0)] * min(self.zahl(), len(self.b))
            for _ in werte:
                self.irgendwas()
        elif art == 5:
            self.bytes()
            werte = [("eingebettet", 0)]
        else:
            raise FormatFehler(f"Yjs: Inhalt {art}")
        aus = []
        for k, wert in enumerate(werte):
            vor = (wer, takt + k - 1) if k else links
            aus.append({"id": (wer, takt + k), "links": vor, "rechts": rechts, "eltern": eltern, "attribut": attribut,
                        "gc": False, "wert": wert,
                        "braucht": (vor, rechts, eltern if type(eltern) is tuple else None)})
        return aus

    def einfuegen(self, e):
        wer, takt = e["id"]
        if e["id"] in self.einheiten or takt and (wer, takt - 1) not in self.einheiten:
            raise FormatFehler("Yjs: Luecke oder Doppelung")
        self.einheiten[e["id"]] = e
        nachbarn = [self.einheiten[k] for k in e["braucht"] if k]
        if e["gc"] or any(n["gc"] for n in nachbarn):
            e["gc"], e["wert"] = True, None
            return
        vorbild = next((self.einheiten[k] for k in (e["links"], e["rechts"]) if k), None)
        if vorbild:
            e["eltern"], e["attribut"] = vorbild["eltern"], vorbild["attribut"]
        if e["attribut"]:
            return
        links = e["links"]
        o = self.weiter.get(links) if links else self.anfang.get(e["eltern"])
        davor, strittig = set(), set()
        while o and o != e["rechts"]:
            davor.add(o)
            strittig.add(o)
            anderer = self.einheiten[o]
            if anderer["links"] == e["links"]:
                if o[0] < wer:
                    links = o
                    strittig.clear()
                elif anderer["rechts"] == e["rechts"]:
                    break
            elif anderer["links"] in davor:
                if anderer["links"] not in strittig:
                    links = o
                    strittig.clear()
            else:
                break
            o = self.weiter.get(o)
        if links:
            self.weiter[e["id"]], self.weiter[links] = self.weiter.get(links), e["id"]
        else:
            self.weiter[e["id"]], self.anfang[e["eltern"]] = self.anfang.get(e["eltern"]), e["id"]

    def text(self, eltern="content", tiefe=0):
        if tiefe > 50:
            raise FormatFehler("Yjs: zu tief")
        if not tiefe and {k for k in self.anfang if type(k) is str} - {"content"}:
            raise FormatFehler("Yjs: unbekannte Wurzel")
        absaetze, lauf, k = [], b"", self.anfang.get(eltern)
        while k:
            wert = self.einheiten[k]["wert"]
            if type(wert) is bytes:
                lauf += wert
            elif wert:
                if wert[0] != "typ" or wert[1] not in (2, 3, 4, 6):
                    raise FormatFehler("Yjs: eingebetteter Inhalt")
                absaetze += [lauf.decode("utf-16-le", "replace")] * bool(lauf) + [self.text(k, tiefe + 1)]
                lauf = b""
            k = self.weiter.get(k)
        return "\n".join(absaetze + [lauf.decode("utf-16-le", "replace")] * bool(lauf))


def _dokument(f, welt):
    text = _Yjs(_wert(f, 10, bytes)).text() if 10 in f else ""
    # ponytail: ohne Lage in den Daten; Textfeld der Standardseite 834 x 1078, laengere Texte laufen unten hinaus
    return [Text(text, (44.0, 58.67, 746.24, 961.49))] if text.strip() else []


# --- Seite ---------------------------------------------------------------------------------------

# Objektart: (Name, Uebersetzer, bekannte Felder, Feld der Zeichenreihenfolge, Feld "geloescht")
ARTEN = {
    1: ("Bild", _bild, {*range(1, 8), *range(14, 22), 100}, 5, 14),
    7: ("Strich", _strich, {*range(1, 8), *range(9, 12), *range(14, 23), 100}, 7, 14),
    8: ("Text", _textfeld, {*range(1, 11), *range(13, 26), 27, 100}, 5, 14),
    9: ("Fuellung", _fuellung, {*range(1, 9), *range(14, 19), 100}, 3, 14),
    10: ("Radierer", lambda f, welt: [], {1, 2, 3, 10, 14, 15, 16}, 3, None),
    11: ("Formel", _formel, {*range(1, 13), 25, 26, 100}, 5, 6),
    13: ("Textdokument", _dokument, {1, 2, 3, 4, 5, 10, 11, 12, 13}, None, 4),
    20: ("Notizzettel", _notizzettel, {*range(1, 9), 10, 20, 21, 30, 31, 32, 33, 40, 41}, 7, 4),
    21: ("Form", _form, {*range(1, 11), 20, 21, 22, *range(30, 34)}, 7, 4),
    22: ("Linie", _linie, {*range(1, 9), 20, 21, 30, 31, 32}, 7, 4),
}


def _pruefe(o):
    """Letzte Sperre: nur endliche, vernuenftige Zahlen verlassen dieses Modul."""
    zahlen = [getattr(o, "breite", 0.0), getattr(o, "groesse", 0.0), getattr(o, "winkel", 0.0),
              *(getattr(o, "breiten", None) or ()), *getattr(o, "kasten", ())]
    for b in getattr(o, "pfad", ()):
        zahlen += b[1:]
    if not all(-1e7 < z < 1e7 for z in zahlen):
        raise FormatFehler("Koordinate ausserhalb des Bereichs")
    return o


def objekte(rohdaten):
    """(Beschreibung, Inhalt) je Objekt -> Strich, Form, Text, Bild; unterstes zuerst."""
    seite, welt = [], {"radierer": {}, "kaesten": {}}
    zettel = {}
    for _, inhalt in rohdaten:
        aussen = {k: v for k, v in _felder(inhalt).items() if k != 15}      # 15: mitgelieferte Anhaenge
        if len(aussen) != 1 or not set(aussen) <= set(ARTEN):
            raise FormatFehler(f"Objektart {sorted(aussen)}")
        (art, _), = aussen.items()
        f = _unter(aussen, art)
        name, bau, bekannt, z, weg = ARTEN[art]
        if fremd := set(f) - bekannt:
            raise FormatFehler(f"{name}: unbekannte Felder {sorted(fremd)}")
        if weg and _wert(f, weg, int):
            continue
        ebene = [tuple(_wert(e, n, int) for n in (1, 2, 3))
                 for e in map(_felder, _alle(_unter(f, z), 1, bytes))] if z else []
        seite.append((ebene, bau, f))
        kennung = _wert(f, 1, bytes)
        if art == 10:
            signatur, w = _tpl(_wert(f, 2, bytes))
            if signatur != UMRISS:
                raise FormatFehler(f"Radierer: Signatur {signatur[:80]!r}")
            welt["radierer"][_zeichen(kennung).upper()] = _umriss(w[4], w[5], *w[6:10], uhr=w[10])
        elif art in (20, 21):
            welt["kaesten"][kennung] = _kasten(f, _unter(f, 31 if art == 20 else 32))
            if art == 20:
                zettel[kennung] = welt["kaesten"][kennung][:2]

    def eltern(f, nr):
        """Verschiebung durch den Notizzettel, auf dem das Objekt liegt"""
        kennung = _wert(_unter(f, nr), 1, bytes)
        if kennung and kennung not in zettel:
            raise FormatFehler("Elternobjekt fehlt")
        return zettel.get(kennung, (0.0, 0.0))

    welt["eltern"] = eltern
    seite.sort(key=lambda s: s[0])
    return [_pruefe(o) for _, bau, f in seite for o in bau(f, welt)]
