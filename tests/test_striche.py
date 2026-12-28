"""Selbsttest ohne pytest. GN_BEISPIELE=<Ordner> prueft zusaetzlich echte Hefte."""
import math
import os
import random
import struct
import time
import tracemalloc
import uuid
from pathlib import Path

from goodnotes2pdf import striche as gn_striche
from goodnotes2pdf.striche import KONSTANT, UMRISS, _entpacken, _felder, _flach, _hobby, _tpl, _Yjs, objekte
from goodnotes2pdf.typen import Bild, Form, FormatFehler, Strich, Text


# --- Schreiber fuer Testdaten ---

def vi(n):
    aus = b""
    while n > 127:
        aus, n = aus + bytes([n & 127 | 128]), n >> 7
    return aus + bytes([n])


def pb(*felder):
    """(Nummer, Wert): int, float, str/bytes oder Tupel = Unternachricht aus fortlaufenden float-Feldern"""
    aus = b""
    for nr, w in felder:
        if type(w) is int:
            aus += vi(nr << 3) + vi(w)
        elif type(w) is float:
            aus += vi(nr << 3 | 5) + struct.pack("<f", w)
        else:
            w = pb(*enumerate(map(float, w), 1)) if type(w) is tuple else w.encode() if type(w) is str else w
            aus += vi(nr << 3 | 2) + vi(len(w)) + w
    return aus


def roh(b):
    return b"bv4-" + struct.pack("<I", len(b)) + b + b"bv4$"


def tpl(signatur, *teile):
    b = signatur.encode() + b"\0" + b"".join(teile)
    return roh(b"tpl\0" + struct.pack("<I", len(b) + 8) + b)


def feld(form, *werte, je=1):
    return struct.pack(f"<I{len(werte)}{form}", len(werte) // je, *werte)


def z(n):
    return pb((1, pb((1, n), (2, 7))))


def objekt(art, *felder):
    return b"", pb((art, pb(*felder)))


ROT = (1, 0, 0, 1)
GERADE = tpl(KONSTANT, struct.pack("<Hf", 1, 2.0), feld("H", 0, 1), feld("f", 10, 10, je=2), feld("f", 60, 10, 110, 10, je=4))
LEER = tpl(KONSTANT, struct.pack("<Hf", 1, 2.0), feld("H"), feld("f"), feld("f"))
RAD = "00112233-4455-6677-8899-AABBCCDDEEFF"


def scheibe(x, y, r, uhr=1):
    return tpl(UMRISS, struct.pack("<H", 1), feld("H", 0, 1), feld("f", x, y, r), feld("f", x, y, r, x, y, r),
               feld("H", 3), feld("H", 0, 3, 3), feld("f", x + r, y), feld("f"), feld("f"),
               feld("f", *(x, y, r, 0, math.pi, x, y, r, math.pi, 0)), feld("H", uhr, uhr))


def verweis(matrix=(1, 0, 0, 1, 0, 0)):
    return tpl("vS(vvvvvvvv)S(uuuuuu)", struct.pack("<H", 1), uuid.UUID(RAD).bytes, struct.pack("<6f", *matrix))


def lauf(text, liste=-1, start=-1, stil=()):
    return (1, pb((1, text), (2, pb((40, -404.0), *stil)), (3, pb((3, pb((1, liste % 2**64), (2, start % 2**64)))))))


def fliesstext(*laeufe, mass=(100, 29), rand=10):
    return pb((1, pb((2, roh(pb(*laeufe))))), (2, mass), (5, pb((1, pb((3, (0, 0, 1, 1)), (40, 24.0))))), (10, (rand,) * 4))


def ding(kennung, x, y, b, h, *felder, n=1):
    return [(1, kennung), (7, z(n)), (20, pb((1, (x, y)), (3, 1.0))), (21, pb((1, (b, h)))), *felder]


RAND = (31, pb((1, 3.0), (2, pb((1, b""))), (3, pb((1, ROT)))))
OVAL = objekt(21, *ding("oval", 100, 100, 40, 20, (22, pb((2, b""))), RAND, (30, pb((1, pb((1, (0, 1, 0, .5))))))))
RTF = (rb"{\rtf1\ansi\ansicpg1252{\fonttbl\f0 Arial;}{\colortbl;\red255\green0\blue0;}{\*\geheim nein}" b"\n"
       rb"\f0\fs48 \cf1 Gr\'fc\'dfe \{\uc1\u8364 ?\uc0\u-10179 \u-8704 \}\tab x\par y\'95" b"\\\nz}")


def feld_v2(b=RTF, matrix=(1, 0, 0, 1, 5, 6), aussen=(5, 6)):
    return objekt(8, (1, "t"), (2, pb((1, aussen), (2, (120, 49)))), (3, pb((1, (10, 10)), (2, (100, 29)))), (4, matrix),
                  (5, z(3)), (6, b), (7, (1, 1, 1)), (9, (1, 1, 1)))


def fehler(daten, stichwort):
    try:
        objekte(daten)
    except FormatFehler as e:
        assert stichwort in str(e), f"{stichwort!r} erwartet, kam {e}"
    else:
        raise AssertionError(f"kein Fehler: {stichwort}")


def nah(a, b, tol=1e-3):
    return len(a) == len(b) and all(abs(x - y) < tol for x, y in zip(a, b))


# --- Yjs von Hand ---

def ystr(s):
    return vi(len(s.encode())) + s.encode()


def update(*clients, weg=b"\0"):
    return vi(len(clients)) + b"".join(vi(len(b)) + vi(wer) + vi(takt) + b"".join(b) for wer, takt, b in clients) + weg


WURZEL = b"\x07\x01" + ystr("content") + vi(6)                          # Typ XmlText in der Wurzel
ABSATZ = b"\x04\x00" + vi(1) + vi(0) + ystr("Hallo \U0001f600 Welt")     # Text darin, Takte 1 bis 13


def yjs():
    typ = b"\x28\x00" + vi(1) + vi(0) + ystr("type") + b"\x01\x77" + ystr("p")
    assert _Yjs(update((1, 0, [WURZEL, ABSATZ, typ]))).text() == "Hallo \U0001f600 Welt"
    zweiter = b"\x87" + vi(1) + vi(0) + vi(6)
    folge = b"\x04\x00" + vi(1) + vi(14) + ystr("unten")
    assert _Yjs(update((1, 0, [WURZEL, ABSATZ, zweiter, folge]))).text() == "Hallo \U0001f600 Welt\nunten"
    # zwei Geraete fuegen gleichzeitig nach demselben Zeichen ein: kleinere Nummer zuerst, egal in welcher Reihenfolge
    ein = [(c, 0, [b"\xc4" + vi(1) + vi(6) + vi(1) + vi(7) + ystr(t)]) for c, t in ((5, "bb"), (3, "aa"))]
    for reihe in (ein, ein[::-1]):
        assert _Yjs(update(*reihe, (1, 0, [WURZEL, ABSATZ]))).text() == "Hallo aabb\U0001f600 Welt"
    assert _Yjs(update((1, 0, [WURZEL, ABSATZ]), weg=b"\1\1\1" + vi(6) + vi(8))).text() == "Hallo"
    for b in (update((1, 0, [b"\x84" + vi(9) + vi(0) + ystr("x")])), update((1, 3, [WURZEL])), update((1, 0, [b"\0" + vi(2**60)])),
              update((1, 0, [WURZEL, b"\x05\x00" + vi(1) + vi(0) + ystr("{}")]))):
        try:
            _Yjs(b).text()
        except FormatFehler:
            continue
        raise AssertionError("Yjs-Fehler nicht bemerkt")


def einzeln():
    # Reihenfolge, Verschiebung, Quadrik als Kubik, Marker
    oben = objekt(7, (1, "a"), (2, GERADE), (4, ROT), (6, (5, 7)), (7, z(9)))
    unten = objekt(7, (1, "b"), (2, GERADE), (4, (1, 1, 0, .5)), (5, 1), (7, z(2)))
    m, s = objekte([oben, unten])
    assert m.marker and nah(m.farbe, (1, 1, 0, .5)) and not s.marker and s.farbe == (1, 0, 0, 1) and s.breite == 2
    assert s.pfad[0] == ("M", 15, 17) and nah(s.pfad[1][1:], (15 + 100 / 3, 17, 15 + 200 / 3, 17, 115, 17))
    assert objekte([objekt(7, (1, "b"), (2, LEER), (14, 1))]) == [] == objekte([objekt(7, (1, "b"), (2, LEER))])
    # Klebeband und Sticker verschwinden, nichts verdeckt
    assert objekte([objekt(7, (1, "a"), (2, GERADE), (20, pb((1, b""))))]) == []
    assert objekte([objekt(1, (1, "a"), (4, "x"), (7, "sammlung"))]) == []
    # Umriss: uhr=1 laeuft mit fallendem Winkel, also mit y nach unten zuerst nach oben (kleineres y)
    for uhr, vorzeichen in ((1, -1), (0, 1)):
        o, = objekte([objekt(7, (1, "a"), (2, scheibe(50, 50, 10, uhr)), (3, 1), (4, ROT))])
        assert o.breite == 0 and o.breiten is None and nah(o.pfad[1][-2:], (50, 50 + vorzeichen * 10))
        assert all(abs(math.dist(p[:2], (50, 50)) - 10) < .01 for t in _flach(o.pfad) for p in t)
    # halb radiert: Luecke von x=40 bis 60; der Radierer liegt um (-10, 0) daneben und wird per Matrix verschoben
    radierer = objekt(10, (1, RAD), (2, scheibe(60, 10, 10)), (3, z(1)))
    s, = objekte([objekt(7, (1, "a"), (2, GERADE), (4, ROT), (16, verweis((1, 0, 0, 1, -10, 0)))), radierer])
    assert [b[0] for b in s.pfad].count("M") == 2
    luecke = [b[1] for b in s.pfad if 40.3 < b[1] < 59.7]
    assert not luecke and max(b[1] for b in s.pfad if b[1] < 50) > 39 and s.pfad[-1][1] == 110, luecke
    s, = objekte([objekt(7, (1, "a"), (2, scheibe(60, 14, 3)), (4, ROT), (16, verweis((1, 0, 0, 1, -30, 0)))), radierer])
    assert s.breiten and len(s.breiten) == len(s.pfad) and s.breite == 6
    assert objekte([objekt(7, (1, "a"), (2, scheibe(60, 10, 3)), (4, ROT), (16, verweis())), radierer]) == []
    fehler([objekt(7, (1, "a"), (2, GERADE), (4, ROT), (16, verweis()))], "ohne Objekt")
    fehler([objekt(7, (1, "a"), (2, GERADE), (4, ROT), (16, verweis((0, 1, -1, 0, 0, 0)))), radierer], "gedreht")
    # eingerastete Form, gestrichelt: 100 lang, 10 Strich, 10 Luecke -> 5 Teile
    linie = pb((1, pb((1, (0, 0)), (1, (100, 0)))), (5, pb((1, struct.pack("<2f", 10, 10)))), (15, 4.0))
    s, = objekte([objekt(7, (1, "a"), (2, LEER), (4, ROT), (9, linie))])
    assert s.breite == 4 and [b[0] for b in s.pfad].count("M") == 5
    # Fuellung: gedrehtes Rechteck, Ellipse
    f, g = objekte([objekt(9, (1, "f"), (3, z(1)), (4, pb((3, pb((1, (50, 50)), (2, (20, 10)), (3, math.pi / 2))))), (7, (0, 0, 0, .1))),
                    objekt(9, (1, "g"), (3, z(2)), (4, pb((4, pb((1, (50, 50)), (2, (20, 10)), (3, math.pi / 2))))), (6, (1, 2)), (7, ROT))])
    assert f.rand is None and nah(f.pfad[0][1:], (55, 40)) and nah(g.pfad[0][1:], (51, 72))


def texte_und_formen():
    t, = objekte([feld_v2()])
    assert t.text == "Gr\u00fc\u00dfe {\u20ac\U0001f600}\tx\ny\u2022\nz", repr(t.text)
    assert nah(t.kasten, (15, 16, 100, 29)) and t.groesse == 24 and t.farbe == (1, 0, 0, 1) and t.winkel == 0
    # um 90 Grad gedreht: Mitte (60, 24.5) -> (-24.5, 60); aussen muss passen
    t, = objekte([objekt(8, (1, "t"), (2, pb((1, (-49, 0)), (2, (49, 120)))), (3, pb((1, (10, 10)), (2, (100, 29)))),
                         (4, (0, 1, -1, 0, 0, 0)), (6, RTF))])
    assert t.winkel == 90 and nah(t.kasten, (-74.5, 45.5, 100, 29))
    fehler([feld_v2(aussen=(50, 6))], "Lage")
    fehler([feld_v2(RTF[:-1])], "RTF")
    # Textform mit Nummerierung ueber Laeufe hinweg
    tf = fliesstext(lauf("eins", 1), lauf(" weiter\n", 1), lauf("zwei\n", 1, 5), lauf("frei\n"), lauf("punkt", 0))
    t, = objekte([objekt(21, *ding("t", 10, 20, 120, 49, (22, pb((1, b""))), (32, tf)))])
    assert t.text == "1. eins weiter\n2. zwei\nfrei\n\u2022 punkt" and nah(t.kasten, (20, 30, 100, 29)) and t.farbe == (0, 0, 1, 1)
    o, = objekte([OVAL])
    assert nah(o.pfad[0][1:], (140, 110)) and o.breite == 3 and nah(o.fuellung, (0, 1, 0, .5))
    ecken = b"".join(pb((1, pb((1, p), (2, 1), (3, 0.0)))) for p in ((.5, 0), (0, 1), (1, 1)))
    o, = objekte([objekt(21, *ding("d", 0, 0, 40, 20, (22, pb((3, pb((1, ecken + pb((2, 1))))))), RAND))])
    assert [b[1:] for b in o.pfad[:3]] == [(20, 0), (0, 20), (40, 20)] and o.fuellung is None
    # Notizzettel mit Tinte darauf: gespeichert ist die Lage beim Schreiben, der Zettel wurde um 100 verschoben
    zettel = objekt(20, *ding("n", 300, 200, 50, 50, (30, (1, 1, 0, 1)), (31, fliesstext(lauf("Zettel"), rand=0))))
    papier, t, s = objekte([zettel, objekt(7, (1, "a"), (2, GERADE), (4, ROT), (6, (-200, -200)), (7, z(5)), (100, pb((1, "n"))))])
    assert t.text == "Zettel" and papier.fuellung == (1, 1, 0, 1) and s.pfad[0] == ("M", 110, 10)
    fehler([objekt(7, (1, "a"), (2, GERADE), (4, ROT), (100, pb((1, "weg"))))], "Elternobjekt")
    # Linien: verbunden mit dem Oval (rechter Rand), Winkelzug, Pfeil
    fest = pb((1, pb((2, pb((1, pb((1, "oval"))), (2, 0.0))))))
    _, l, v = objekte([OVAL, objekt(22, (1, "l"), (7, z(8)), (21, fest + pb((3, pb((1, (200, 50)))))), (31, 1), (32, RAND[1]))])
    assert nah(l.pfad[0][1:], (140, 110)) and nah(l.pfad[1][1:], (200, 110)) and nah(l.pfad[2][1:], (200, 50))
    assert v.pfad[1][1:] == (200, 50) and v.pfad[0][2] > 50
    kreis = _hobby([(math.cos(w / 3), math.sin(w / 3)) for w in range(6)])
    assert max(abs(math.hypot(*p[:2]) - 1) for p in _flach(kreis)[0]) < .03
    bild, = objekte([objekt(1, (1, "b"), (3, pb((1, (50, 40)), (2, (20, 10)), (3, math.pi / 2))), (4, "ANH"), (5, z(1)))])
    assert bild == Bild("ANH", (40, 35, 20, 10), bild.winkel) and abs(bild.winkel - 90) < 1e-4
    formel, = objekte([objekt(11, (1, "m"), (3, pb((1, (50, 40)), (2, (20, 10)))), (4, "ANH"), (7, pb((1, 4))))])
    assert formel.anhang == "ANH"
    d, = objekte([objekt(13, (1, "n"), (10, update((1, 0, [WURZEL, ABSATZ]))))])
    assert d.text.startswith("Hallo")


def grenzen():
    fehler([objekt(5, (1, "a"))], "Objektart")
    fehler([objekt(7, (1, "a"), (2, GERADE), (4, ROT), (77, 1))], "unbekannte Felder [77]")
    fehler([objekt(7, (1, "a"), (2, GERADE), (4, ROT), (5, 2))], "Mischmodus")
    fehler([objekt(7, (1, "a"), (2, tpl("A(S(uu))A(v)", feld("f"), feld("H"))), (4, ROT))], "Signatur")
    fehler([objekt(7, (1, "a"), (2, GERADE), (4, ROT), (6, (math.nan, 0)))], "Koordinate")
    fehler([objekt(7, (1, "a"), (2, b"bv41" + struct.pack("<II", 2**32 - 1, 4) + b"\x1fa\1\0" + b"bv4$"), (4, ROT))], "bv4")
    fehler([objekt(7, (1, "a"), (2, tpl(KONSTANT, struct.pack("<HfI", 1, 2.0, 2**32 - 1))), (4, ROT))], "abgeschnitten")
    fehler([objekt(7, (1, "a"), (2, GERADE), (4, ROT), (11, pb((1, struct.pack("<2f", 0, 0)))))], "Strichelung")
    zickzack = tpl(KONSTANT, struct.pack("<Hf", 1, 2.0), feld("H", 0, *[1] * 5000), feld("f", 0, 0, je=2),
                   feld("f", *[0, 0, 0, 0, 9e4, 9e4, 9e4, 9e4] * 2500, je=4))
    start = time.time()
    fehler([objekt(7, (1, "a"), (2, zickzack), (4, ROT), (11, pb((1, 5.0))))], "zu lang")
    assert time.time() - start < 3


def verfaelschen(rohdaten, dauer, saat):
    """Zufaellig kuerzen und Bytes kippen, auch im entpackten Inneren; erlaubt sind nur Ergebnis oder FormatFehler."""
    zufall, ende, n, ab, laengste = random.Random(saat), time.time() + dauer, 0, 0, 0.0

    def kaputt(b):
        b = bytearray(b)
        if zufall.random() < .3:
            del b[zufall.randrange(len(b) + 1):]
        for _ in range(zufall.choice((0, 1, 1, 2, 8))):
            if b:
                b[zufall.randrange(len(b))] = zufall.choice((0, 1, 127, 128, 255, zufall.randrange(256)))
        return bytes(b)

    def innen(b):
        """Objekt neu bauen und ein entpacktes tpl oder Feld verfaelschen, damit der Rahmen gueltig bleibt"""
        (art, (f,)), = _felder(b).items()
        teile = []
        for nr, werte in _felder(f).items():
            for w in werte:
                if type(w) is bytes and nr > 1 and zufall.random() < .5:
                    if w[:3] == b"bv4":
                        innen = bytearray(_entpacken(w))
                        if len(innen) > 90:
                            innen[8:] = innen[8:75] + kaputt(innen[75:])
                            innen[4:8] = struct.pack("<I", len(innen))
                        w = roh(bytes(innen))
                    else:
                        w = kaputt(w)
                teile.append((nr, w))
        return pb((art, pb(*teile)))

    while time.time() < ende:
        paare = list(rohdaten)
        k = zufall.randrange(len(paare))
        paare[k] = (b"", (innen if zufall.random() < .6 else kaputt)(paare[k][1]))
        start = time.time()
        try:
            objekte(paare)
        except FormatFehler:
            ab += 1
        laengste = max(laengste, time.time() - start)
        n += 1
    return n, ab, laengste


ALLE = [objekt(7, (1, "a"), (2, GERADE), (4, ROT), (6, (5, 7)), (7, z(9)), (16, verweis())),
        objekt(10, (1, RAD), (2, scheibe(60, 10, 10)), (3, z(1))), objekt(7, (1, "u"), (2, scheibe(60, 14, 3)), (4, ROT)), OVAL, feld_v2(),
        objekt(21, *ding("t", 10, 20, 120, 49, (22, pb((1, b""))), (32, fliesstext(lauf("eins\n", 1), lauf("zwei", 0))))),
        objekt(20, *ding("n", 300, 200, 50, 50, (30, (1, 1, 0, 1)), (31, fliesstext(lauf("Zettel"))))),
        objekt(7, (1, "p"), (2, LEER), (4, ROT), (9, pb((1, pb((1, (0, 0)), (1, (99, 0)))), (5, pb((1, 9.0), (1, 5.0))), (15, 4.0)))),
        objekt(22, (1, "l"), (7, z(8)), (20, pb((1, pb((1, (0, 0)))), (2, (50, 90)), (2, (90, 20)), (3, pb((2, pb((1, pb((1, "oval")))))))))
               , (30, 2), (31, 1), (32, RAND[1])),
        objekt(13, (1, "n"), (10, update((1, 0, [WURZEL, ABSATZ, b"\x87" + vi(1) + vi(0) + vi(6)]), weg=b"\1\1\1\3\2"))),
        objekt(1, (1, "b"), (3, pb((1, (50, 40)), (2, (20, 10)), (3, 1.0))), (4, "ANH"), (5, z(1)))]


def echte_hefte(ordner):
    from goodnotes2pdf.db import Datei
    for name, soll in (("er", {Strich: 21402, Form: 9, Bild: 1}), ("rl", {Strich: 10982}), ("ddca", {Strich: 31499})):
        heft = Datei(ordner / f"{name}.goodnotes")
        zahl, proben = {}, []
        for h in heft.hefte():
            for s in h.seiten:
                daten = heft.rohdaten(s)
                proben += daten[::200]
                for o in objekte(daten):
                    zahl[type(o)] = zahl.get(type(o), 0) + 1
        assert zahl == soll, (name, zahl)
        proben = [p for p in proben if b"vS(vvvvvvvv)" not in p[1]]     # Radierer liegen nicht mit in der Probe
        print(f"  {name}: {sum(zahl.values())} Objekte, verfaelscht:", verfaelschen(proben, 1.0, name))


if __name__ == "__main__":
    los = time.time()
    einzeln()
    texte_und_formen()
    yjs()
    grenzen()
    objekte(ALLE)
    tracemalloc.start()
    n, ab, laengste = verfaelschen(ALLE, 4.0, 1)
    spitze = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    print(f"verfaelscht: {n} Versuche, {ab} FormatFehler, laengster {laengste:.2f} s, Speicher bis {spitze >> 20} MB")
    assert laengste < 3 and spitze < 500 << 20
    ordner = os.environ.get("GN_BEISPIELE")
    if ordner:
        echte_hefte(Path(ordner))
    else:
        print("GN_BEISPIELE fehlt: nur selbst erzeugte Faelle geprueft")
    print(f"ok in {time.time() - los:.1f} s")
