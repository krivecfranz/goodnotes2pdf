"""Test ohne pytest: python3 test_gn_db.py. GN_BEISPIELE = Ordner mit er/rl.goodnotes und .pdf; GN_PROBE = Bibliothekskopie."""
import os
import random
import shutil
import sqlite3
import struct
import tempfile
import threading
import zipfile
from pathlib import Path

from goodnotes2pdf import db as gn_db
from goodnotes2pdf.db import Bibliothek, Datei, FormatFehler, kopie, lz4_block

HEFT, SEITE = "11111111-0000-4000-8000-000000000000", "22222222-0000-4000-8000-0000000000FF"


def scheitert(f, *a):
    try:
        f(*a)
    except FormatFehler as e:
        return str(e)
    raise AssertionError("FormatFehler erwartet")


# --- Schreiber fuer Testdaten ---

def vi(n):
    aus = b""
    while n > 127:
        aus, n = aus + bytes([n & 127 | 128]), n >> 7
    return aus + bytes([n])


def st(b):
    return vi(len(b)) + b


def pb(*felder):
    aus = b""
    for nr, w in felder:
        aus += vi(nr << 3) + vi(w) if isinstance(w, int) else vi(nr << 3 | 2) + st(w.encode() if isinstance(w, str) else w)
    return aus


def lww(wert, zaehler=1):
    return pb((1, wert), (2, pb((1, zaehler), (2, 7))))


def objekt(id, inhalt="x", weg=0):
    return pb((1, id), *[(3, 1)] * weg), pb((7, pb((1, id), (2, inhalt))))


def log(saetze):
    aus = b""
    for s in saetze:
        erst = True
        while True:
            rest = 32768 - len(aus) % 32768
            if rest < 7:
                aus += bytes(rest)
                continue
            stueck, s = s[:rest - 7], s[rest - 7:]
            typ = {(1, 1): 1, (1, 0): 2, (0, 0): 3, (0, 1): 4}[erst, not s]
            aus += struct.pack("<IHB", gn_db._crc32c(bytes([typ]) + stueck), len(stueck), typ) + stueck
            erst = False
            if not s:
                break
    return aus


def batch(folge, *ops):
    return struct.pack("<QI", folge, len(ops)) + b"".join(
        b"\1" + st(k) + st(w) if w is not None else b"\0" + st(k) for k, w in ops)


def block(eintraege, index=False):
    aus, marken = b"", []
    for k, w in eintraege:
        marken.append(len(aus))
        aus += b"\0" + vi(len(k)) + (b"" if index else vi(len(w))) + k + w
    return aus + b"".join(struct.pack("<I", m) for m in marken) + struct.pack("<I", len(marken))


def sst(eintraege, **mehr):
    """eintraege: (Schluessel, Sequenz, Wert oder None = geloescht)"""
    datei = b""

    def dazu(b, lz4=False):
        nonlocal datei
        if lz4:                                 # ein einziges Literal ist gueltiges LZ4
            n, laenge = len(b) - 15, b""
            assert n >= 0
            while n >= 255:
                n, laenge = n - 255, laenge + b"\xff"
            b = vi(len(b)) + b"\xf0" + laenge + bytes([n]) + b
        ab = vi(len(datei)) + vi(len(b))
        datei += b + bytes([4 if lz4 else 0]) + bytes(4)
        return ab, len(b)

    daten = dazu(block([(k + struct.pack("<Q", f << 8 | (w is not None)), w or b"") for k, f, w in sorted(eintraege)]), True)[0]
    index = dazu(block([(b"z", daten)], index=True))[0]
    angaben = dazu(block([(b"rocksdb.num.entries", vi(len(eintraege)))]))[0]
    teile = [(b"rocksdb.index", index), (b"rocksdb.properties", angaben)]
    meta = dazu(block(teile + [(b"rocksdb.range_del", index)] * mehr.get("bereich", 0)))[1]
    return datei + b"\4\x3e\0\x7a\0" + bytes(8) + struct.pack("<I", meta) + bytes(24) + struct.pack("<I", 7) \
        + bytes.fromhex("f7cff485b741e288")


def neu(nr, groesse):
    return vi(103) + vi(0) + vi(nr) + vi(groesse) + st(b"a") + st(b"z") + vi(1) + vi(9) + vi(1)


def rocks(ordner, ssts, logs, geloescht=(), wal=5):
    ordner.mkdir(parents=True, exist_ok=True)
    for p in ordner.iterdir():
        p.unlink()
    for nr, inhalt in ssts.items():
        (ordner / f"{nr:06}.sst").write_bytes(inhalt)
    for nr, inhalt in logs.items():
        (ordner / f"{nr:06}.log").write_bytes(inhalt)
    (ordner / "MANIFEST-000001").write_bytes(log([
        vi(1) + st(b"leveldb.BytewiseComparator") + vi(2) + vi(wal), b"".join(neu(n, len(i)) for n, i in ssts.items()),
        b"".join(vi(6) + vi(0) + vi(n) for n in geloescht) + vi(8193) + st(b"egal")]))
    (ordner / "CURRENT").write_text("MANIFEST-000001\n")


# --- Faelle ---

def test_lz4():
    assert lz4_block(b"\x40abcd", 4) == b"abcd"
    assert lz4_block(b"\x12a\1\0\x50bcdef", 12) == b"a" * 7 + b"bcdef"               # ueberlappend
    assert lz4_block(b"\x40abcd\4\0\x50vwxyz", 13) == b"abcdabcdvwxyz"
    assert lz4_block(b"\0", 0) == b""
    for kaputt, n in ((b"", 0), (b"\x40abc", 4), (b"\x40abcd", 3), (b"\x40abcd", 5), (b"\x12a\0\0\0", 9), (b"\x12a\2\0\0", 9),
                      (b"\x1fa\1\0" + b"\xff" * 999 + b"\0\0", 50), (b"\xf0" + b"\xff" * 99, 9), (b"\0", 1 << 40)):
        scheitert(lz4_block, kaputt, n)


def test_rocksdb(t):
    assert gn_db._crc32c(b"123456789") == ((0xE3069283 >> 15 | 0xE3069283 << 17) + 0xA282EAD8) & 0xFFFFFFFF
    d, lang = t / "rocks", b"L" * 70000
    alt = sst([(b"a", 1, b"alt"), (b"b", 2, b"b"), (b"c", 3, b"c"), (b"w", 8, b"sst")])
    veraltet = sst([(b"geist", 99, b"buh")])
    wal = log([batch(10, (b"a", b"neu"), (b"b", None)), batch(12, (b"lang", lang)), batch(13, (b"d", b"1"), (b"d", b"2"))])
    soll = {b"a": b"neu", b"c": b"c", b"w": b"sst", b"lang": lang, b"d": b"2"}
    bau = lambda **k: rocks(d, {**{8: alt, 9: veraltet}, **k.pop("ssts", {})}, {4: log([batch(1, (b"geist2", b"buh"))]), 5: wal, **k.pop("logs", {})}, [9], **k)
    bau()
    assert gn_db._rocksdb(d) == soll            # 9 ist im MANIFEST geloescht, 4 schon in den SST
    bau(ssts={10: sst([(b"c", 20, None), (b"a", 9, b"mittel")])})
    assert gn_db._rocksdb(d) == {k: w for k, w in soll.items() if k != b"c"}

    def mit_wal(b, **logs):
        bau(logs={5: b, **{int(k[1:]): w for k, w in logs.items()}})
        return gn_db._rocksdb(d)
    ohne_d = {k: w for k, w in soll.items() if k != b"d"}
    for ab in range(1, 30):                     # abgerissenes Ende: der letzte Satz fehlt
        assert mit_wal(wal[:-ab]) == ohne_d
    assert mit_wal(wal + bytes(5000)) == soll
    assert mit_wal(wal[:-3], n6=log([batch(13, (b"e", b"5"))])) == {**ohne_d, b"e": b"5"}
    assert "fehlen" in scheitert(lambda: mit_wal(wal[:-3], n6=log([batch(15, (b"e", b"5"))])))
    for stelle in (0, 9, 40000):
        assert "000005.log" in scheitert(mit_wal, wal[:stelle] + bytes([wal[stelle] ^ 1]) + wal[stelle + 1:])
    assert "Eintragstyp 2" in scheitert(mit_wal, log([struct.pack("<QI", 20, 1) + b"\2" + st(b"a") + st(b"b")]))
    assert "Eintragstyp 15" in scheitert(mit_wal, log([struct.pack("<QI", 20, 1) + b"\x0f" + st(b"a") + st(b"b")]))
    bau(ssts={10: sst([(b"a", 9, b"x")], bereich=1)})
    assert "Aufbau" in scheitert(gn_db._rocksdb, d)
    bau()
    (d / "MANIFEST-000001").write_bytes((d / "MANIFEST-000001").read_bytes()[:-1])
    assert "MANIFEST abgerissen" in scheitert(gn_db._rocksdb, d)
    bau()
    (d / "000008.sst").write_bytes(alt[:-1])
    scheitert(gn_db._rocksdb, d)
    (d / "000008.sst").unlink()
    assert "000008.sst fehlt" in scheitert(gn_db._rocksdb, d)


SCHEMA = """
CREATE TABLE attachments (id TEXT, path TEXT, available INT, page_range_first_page INT, password TEXT, drm_id TEXT);
CREATE TABLE templates (id TEXT, attachment_id TEXT, page_number INT, size_width REAL, size_height REAL);
CREATE TABLE folders (id TEXT, name TEXT, deleted INT);
CREATE TABLE folder_to_folder_items (item_id TEXT, parent_folder_id TEXT, root_folder_id TEXT, deleted INT, item_updated_at REAL);
CREATE TABLE pages (id TEXT, document_id TEXT, template_id TEXT, position TEXT, deleted INT, lww_rotation BLOB, template_type INT);
CREATE TABLE documents (id TEXT, name TEXT, document_type INT, passwordProtected INT, created_at REAL, deleted INT);
"""


def quelle_bauen(q):
    """Kleine Bibliothek; Rueckgabe: Verbindung im WAL-Modus, offen wie bei laufender App."""
    (q / "Databases").mkdir(parents=True)
    (q / "Attachments").mkdir()
    (q / "Attachments/datei1").write_bytes(b"%PDF")
    db = sqlite3.connect(q / "Databases/projection.sqlite", check_same_thread=False)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    n, vorlagenwurzel = gn_db.NUTZER, "237B2F41-E472-40F1-B87B-AEA09822DF85"
    fuell = lambda tab, *zeilen: db.executemany(f"INSERT INTO {tab} VALUES ({','.join('?' * len(zeilen[0]))})", zeilen)
    fuell("attachments", ("a1", "datei1", 1, 1, "", ""), ("a2", "fehlt", 1, 0, "", ""))
    fuell("templates", ("t1", "a1", 3, 100.0, 200.0), ("t2", None, 1, 100.0, 200.0))
    fuell("folders", ("schule", "Schule", 0), ("mathe", "Mathe", 0), ("weg", "Weg", 1), ("s1", "S1", 0), ("s2", "S2", 0))
    fuell("folder_to_folder_items", ("SCHULE", n, n, 0, 1), ("mathe", "schule", n, 0, 1), ("weg", n, n, 0, 1),
          ("s1", "s2", n, 0, 1), ("s2", "s1", n, 0, 1), (HEFT, "MATHE", n, 0, 2), (HEFT, "weg", n, 1, 3),
          ("in-weg", "weg", n, 0, 1), ("schleife", "s1", n, 0, 1), ("vorlage", vorlagenwurzel, vorlagenwurzel, 0, 1), ("board", n, n, 0, 1))
    fuell("documents", (HEFT.lower(), "Heft", 0, 0, 5.0, 0), ("in-weg", "x", 0, 0, 5.0, 0), ("schleife", "Schleife", 0, 0, 5.0, 0),
          ("vorlage", "Kariert", 0, 0, 0.0, 0), ("tot", "x", 0, 0, 5.0, 1), ("board", "Tafel", 4, 0, 5.0, 0))
    fuell("pages", (SEITE, HEFT, "T1", "B", 0, lww(0), 0), (SEITE[:-2] + "0A", HEFT, "t2", "A", 0, None, 0),
          (SEITE[:-2] + "0C", HEFT, "t1", "a", 0, pb((1, 1)), 0), (SEITE[:-2] + "0E", HEFT, "t1", "C", 1, None, 0),
          (SEITE[:-2] + "10", "board", "gibtsnicht", "A", 0, None, 1))
    db.commit()
    schluessel = lambda id, art, weg="normal": f"{SEITE[:-4]}0100.{weg}.{id}.{art}".encode()     # ...00FF + 1 = ...0100
    ops = []
    for id, weg in (("o1", ""), ("o2", ""), ("o3", "deleted")):
        b, i = objekt(id)
        ops += [(schluessel(id, "descriptor", weg or "normal"), b), (schluessel(id, "item", weg or "normal"), i)]
    return db, ops


def test_bibliothek_und_kopie(t):
    q = t / "quelle"
    db, ops = quelle_bauen(q)
    r = q / "Databases/notes_main.db"
    rocks(r, {}, {5: log([batch(1, *ops)])})
    namen = lambda: {str(p.relative_to(q)): p.stat().st_mtime_ns for p in q.rglob("*") if p.is_file()}
    vorher = namen()
    kopie(q, t / "k1")
    assert namen() == vorher                    # nichts angelegt, nichts angefasst
    b = Bibliothek(t / "k1")
    hefte = {h.name: h for h in b.hefte()}
    assert set(hefte) == {"Heft", "Schleife", "Tafel"} and hefte["Tafel"].art == "whiteboard"
    assert hefte["Heft"].ordner == ("Schule", "Mathe") and set(hefte["Schleife"].ordner) == {"S1", "S2"}
    a, s, dreh = hefte["Heft"].seiten           # Reihenfolge A, B, a
    assert (a.id[-2:], s.id[-2:], dreh.id[-2:]) == ("0A", "FF", "0C") and a.vorlage is None
    assert (s.breite, s.hoehe, s.vorlage.anhang, s.vorlage.seite) == (100, 200, "A1", 2)
    assert b.rohdaten(s) == [objekt("o1"), objekt("o2")] and b.rohdaten(a) == []
    assert "gedreht" in scheitert(b.rohdaten, dreh)
    assert hefte["Tafel"].seiten[0].breite == 0 and b.rohdaten(hefte["Tafel"].seiten[0]) == []
    assert b.anhang("a1") == b"%PDF" and "heruntergeladen" in scheitert(b.anhang, "A2")
    scheitert(b.anhang, "a3")

    def stand():
        ziel = Path(tempfile.mkdtemp(dir=t))
        kopie(q, ziel)
        return next(h for h in Bibliothek(ziel).hefte() if h.name == "Heft").seiten[1].stand
    assert stand() == s.stand
    rocks(r, {7: sst([(k, i + 1, w) for i, (k, w) in enumerate(ops)])}, {8: b""}, wal=8)       # Umraeumen aendert nichts
    assert stand() == s.stand
    rocks(r, {7: sst([(k, i + 1, w) for i, (k, w) in enumerate(ops)])}, {8: log([batch(50, (ops[1][0], objekt("o1", "neu")[1]))])}, wal=8)
    neuer = stand()
    assert neuer != s.stand
    db.execute("UPDATE templates SET page_number = 1")
    db.commit()
    assert stand() not in (s.stand, neuer)

    # Goodnotes schreibt ohne Pause: es gibt keinen ruhigen Moment
    halt, logdatei = threading.Event(), r / "000008.log"

    def schreibe():
        while not halt.is_set():
            with logdatei.open("ab") as f:
                f.write(b"\0")
    faden = threading.Thread(target=schreibe)
    faden.start()
    try:
        assert "schreibt gerade" in scheitert(kopie, q, t / "k2", 2)
    finally:
        halt.set()
        faden.join()
    try:
        kopie(q, t / "k1")
        raise AssertionError("volles Ziel muss abgelehnt werden")
    except FileExistsError:
        pass
    db.execute("INSERT INTO documents VALUES ('fremd', 'x', 0, 0, 5.0, 0)")
    db.execute("INSERT INTO folder_to_folder_items VALUES ('fremd', 'neu', 'neu', 0, 1)")
    db.commit()
    assert "Wurzelordner" in scheitert(stand)
    db.execute("DELETE FROM documents WHERE id = 'fremd'")
    db.commit()
    absturz = t / "absturz"                     # WAL-Datei ohne -shm: die Loeschung oben steht nur im WAL
    shutil.copytree(q, absturz, ignore=shutil.ignore_patterns("*-shm"))
    kopie(absturz, t / "k3")
    assert len(Bibliothek(t / "k3").hefte()) == 3 and not list(absturz.rglob("*-shm"))
    db.close()                                  # App beendet: die WAL-Datei ist weg
    assert not (q / "Databases/projection.sqlite-wal").exists()
    vorher = namen()
    stand()
    assert namen() == vorher


def heft_datei(pfad, *mehr, notiz=None):
    er = [pb((30, pb((1, HEFT), (2, lww("Alt"))))), pb((31, pb((1, HEFT), (2, lww("Neu", 2))))),
          pb((6, pb((1, "a1"), (12, b"")))),
          pb((2, pb((2, "t1"), (4, "a1"), (5, 2)) + vi(8 << 3 | 2) + st(b"\x0d" + struct.pack("<f", 100) + b"\x15" + struct.pack("<f", 50))))]
    for i, platz in ((0xFF, "B"), (0x0A, "A"), (0x0C, "C"), (0x0E, "D")):
        er.append(pb((54, pb((2, f"{SEITE[:-2]}{i:02X}"), (3, lww("t1")), (4, lww(platz))))))
    er += [pb((56, pb((2, SEITE[:-2] + "0E"), (3, lww(1))))), pb((55, pb((2, SEITE[:-2] + "0C"), (3, lww("0", 3))))),
           pb((55, pb((2, SEITE[:-2] + "0C"), (3, lww("Z", 2))))), *mehr]
    leer = objekt("o1") + objekt("o2", weg=1)
    with zipfile.ZipFile(pfad, "w") as z:
        z.writestr("index.events.pb", b"".join(map(st, er)))
        z.writestr("index.attachments.pb", st(pb((1, "A1"), (2, "attachments/x"))))
        z.writestr("attachments/x", b"%PDF")
        ids = [SEITE[:-4] + "0100", SEITE[:-2] + "0B", SEITE[:-2] + "0D", SEITE[:-2] + "0F"]
        z.writestr("index.notes.pb", b"".join(st(pb((1, i), (2, "notes/" + i))) for i in ids))
        for i in ids:
            z.writestr("notes/" + i, b"".join(map(st, leer)) if notiz is None else notiz)
    return pfad


def test_datei(t):
    p = t / "h.goodnotes"
    d = Datei(heft_datei(p))
    h, = d.hefte()
    assert (h.name, h.ordner, h.art, [s.id[-2:] for s in h.seiten]) == ("Neu", (), "heft", ["0C", "0A", "FF"])
    s = h.seiten[2]
    assert (s.breite, s.hoehe, s.vorlage.seite) == (100, 50, 1) and d.anhang(s.vorlage.anhang) == b"%PDF"
    assert d.rohdaten(s) == [objekt("o1")]
    assert "Ereignis 52" in scheitert(Datei, heft_datei(p, pb((52, b""))))
    d = Datei(heft_datei(p, notiz=st(objekt("o1")[0]) + st(objekt("o2")[1])))
    assert "zusammen" in scheitert(d.rohdaten, d.hefte()[0].seiten[0])
    p.write_bytes(b"kein zip")
    scheitert(Datei, p)


def test_zufallsschaden(t):
    """Kaputte Bytes duerfen nur FormatFehler ausloesen."""
    zufall, d = random.Random(1), t / "schaden"
    gut = {5: log([batch(20, (b"k", b"w" * 50))])}, {8: sst([(b"abc%d" % i, i, b"wert" * 9) for i in range(20)])}
    for _ in range(1500):
        rocks(d, gut[1], gut[0])
        p = d / zufall.choice(["000005.log", "000008.sst", "MANIFEST-000001"])
        b = bytearray(p.read_bytes())
        b[zufall.randrange(len(b))] = zufall.randrange(256)
        p.write_bytes(b)
        try:
            gn_db._rocksdb(d)
        except FormatFehler:
            pass
    er = b"".join(map(st, [pb((54, pb((2, SEITE), (3, lww("t1")), (4, lww("A"))))), pb((2, pb((2, "t1"), (5, 2), (8, b"abc"))))]))
    for _ in range(300):
        b = bytearray(er)
        b[zufall.randrange(len(b))] = zufall.randrange(256)
        try:
            Datei(heft_datei(t / "z.goodnotes", *[bytes(b)[1:]]))
        except FormatFehler:
            pass


def test_beispiele(ordner):
    import pymupdf
    for name, anzahl in (("er", 16), ("rl", 8)):
        d = Datei(ordner / f"{name}.goodnotes")
        seiten = d.hefte()[0].seiten
        pdf = pymupdf.open(ordner / f"{name}.pdf")
        assert len(seiten) == len(pdf) == anzahl
        for s, p in zip(seiten, pdf):
            assert abs(s.breite / s.hoehe - p.rect.width / p.rect.height) < 0.01
            assert len(d.anhang(s.vorlage.anhang))
        # Jedes Objekt wird eine Zeichnung im PDF (hoechstens eins fehlt), dazu gleich viele fuer die Vorlage. Schon zwei
        # vertauschte Seiten ergaeben eine Spanne ab 2, weil alle Seiten verschieden viele Objekte haben.
        plus = [len(p.get_drawings()) - len(d.rohdaten(s)) for s, p in zip(seiten, pdf)][1:]
        assert max(plus) - min(plus) <= 1, plus
        assert len({len(d.rohdaten(s)) for s in seiten}) == anzahl


def test_probe(ordner):
    b, c = Bibliothek(ordner), Bibliothek(ordner)
    assert 0 < len(b.hefte()) < 100
    for h, g in zip(b.hefte(), c.hefte(), strict=True):
        assert h == g
        for s in h.seiten:
            b.rohdaten(s)
            if s.vorlage:
                b.anhang(s.vorlage.anhang)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as t:
        test_lz4()
        test_rocksdb(Path(t))
        test_bibliothek_und_kopie(Path(t))
        test_datei(Path(t))
        test_zufallsschaden(Path(t))
    for variable, pruefe in (("GN_BEISPIELE", test_beispiele), ("GN_PROBE", test_probe)):
        if os.environ.get(variable):
            pruefe(Path(os.environ[variable]))
        else:
            print(f"{variable} fehlt: nur selbst erzeugte Faelle geprueft")
    print("ok")
