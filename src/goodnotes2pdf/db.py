"""Liest die Goodnotes-Bibliothek (Kopie) und .goodnotes-Dateien. Nur lesend, reines Python.

Bibliothek: projection.sqlite kennt Hefte, Ordner, Seiten, Vorlagen; notes_main.db (RocksDB) die Objekte je Seite unter
<Seiten-ID + 1>.<normal|deleted>.<Objekt-ID>.<descriptor|item>.
"""
import hashlib
import shutil
import sqlite3
import struct
import subprocess
import time
import zipfile
from pathlib import Path

from .typen import FormatFehler, Heft, Seite, Vorlage

GRENZE = 256 << 20             # groesster einzelner Block oder ZIP-Eintrag
NUTZER = "5A53E89E-F4C2-4548-8DD3-E9DF9FB4592E"     # Wurzel "Dokumente"; steht fest im Programm von Goodnotes
MITGELIEFERT = {"237B2F41-E472-40F1-B87B-AEA09822DF85", "EC3341E0-3C99-4DEB-A983-DD9D5C00363B",   # Vorlagen, Umschlaege
                "61DBB1C4-A1D4-409D-895B-03CB432BB5A1", "0A923DCC-39A0-4C40-860D-A04F70C0ED32",
                "F6327919-7604-421F-9B60-C38A787F9F42", "F6322919-7634-411F-9B60-B38A787F9F43"}   # Elemente, Muster
ARTEN = {0: "heft", 4: "whiteboard", 5: "text"}


def lz4_block(daten: bytes, groesse: int) -> bytes:
    """LZ4-Blockformat ohne Rahmen; groesse ist die genaue entpackte Laenge."""
    if groesse > GRENZE:
        raise FormatFehler(f"LZ4: {groesse} Bytes sind zu gross")
    aus, i, n = bytearray(), 0, len(daten)

    def laenge(wert):
        nonlocal i
        if wert == 15:
            while True:
                b = daten[i]
                i += 1
                wert += b
                if b != 255:
                    break
        return wert

    try:
        while True:
            token = daten[i]
            i += 1
            lit = laenge(token >> 4)
            if i + lit > n or len(aus) + lit > groesse:
                raise FormatFehler("LZ4: Literal ueber das Ende hinaus")
            aus += daten[i:i + lit]
            i += lit
            if i == n:
                break
            abstand = daten[i] | daten[i + 1] << 8
            i += 2
            lang = laenge(token & 15) + 4
            if not 0 < abstand <= len(aus) or len(aus) + lang > groesse:
                raise FormatFehler("LZ4: ungueltiger Rueckverweis")
            stueck = aus[-abstand:] if abstand <= lang else aus[-abstand:len(aus) - abstand + lang]
            aus += (stueck * (lang // len(stueck) + 1))[:lang]
    except IndexError:
        raise FormatFehler("LZ4: Daten abgeschnitten") from None
    if len(aus) != groesse:
        raise FormatFehler(f"LZ4: {len(aus)} statt {groesse} Bytes")
    return bytes(aus)


# --- Protobuf ---

def _varint(b, p):
    wert = 0
    for schub in range(0, 70, 7):
        if p >= len(b):
            break
        wert |= (b[p] & 127) << schub
        p += 1
        if b[p - 1] < 128:
            return wert, p
    raise FormatFehler("Zahl abgeschnitten oder zu lang")


def _stueck(b, p):
    """Laenge und so viele Bytes."""
    n, p = _varint(b, p)
    if p + n > len(b):
        raise FormatFehler("Daten abgeschnitten")
    return b[p:p + n], p + n


def _felder(b):
    if not isinstance(b, bytes):
        raise FormatFehler("Nachricht erwartet")
    p = 0
    while p < len(b):
        marke, p = _varint(b, p)
        art = marke & 7
        if art == 0:
            wert, p = _varint(b, p)
        elif art == 2:
            wert, p = _stueck(b, p)
        elif art in (1, 5):
            n = 8 if art == 1 else 4
            wert, p = b[p:p + n], p + n
            if p > len(b):
                raise FormatFehler("Daten abgeschnitten")
        else:
            raise FormatFehler(f"Protobuf-Feldart {art} unbekannt")
        yield marke >> 3, wert


def _saetze(b):
    p = 0
    while p < len(b):
        satz, p = _stueck(b, p)
        yield satz


def _text(b):
    try:
        return b.decode()
    except (UnicodeDecodeError, AttributeError):
        raise FormatFehler("Text erwartet") from None


# --- RocksDB ---

_CRC = []
for _i in range(256):
    for _ in range(8):
        _i = _i >> 1 ^ (0x82F63B78 if _i & 1 else 0)
    _CRC.append(_i)


def _crc32c(daten):
    # ponytail: rund 10 MB/s; RocksDB leert das WAL hier ab etwa 16 MB (write_buffer_size)
    c, tafel = 0xFFFFFFFF, _CRC
    for b in daten:
        c = tafel[(c ^ b) & 255] ^ c >> 8
    c ^= 0xFFFFFFFF
    return ((c >> 15 | c << 17) + 0xA282EAD8) & 0xFFFFFFFF     # maskiert wie in RocksDB


def _log(daten, name):
    """Saetze einer Log-Datei (WAL und MANIFEST) und ob das Ende abgerissen ist."""
    saetze, teil, i, n = [], None, 0, len(daten)
    while i < n:
        rest = 32768 - i % 32768
        if rest < 7:
            i += rest
            continue
        if i + 7 > n:
            return saetze, True
        crc, lang, typ = struct.unpack_from("<IHB", daten, i)
        ende = i + 7 + lang
        if not (crc or lang or typ):            # vorbelegter Platz
            if any(daten[i:]):
                raise FormatFehler(f"{name}: Luecke bei {i}")
            return saetze, True
        if lang > rest - 7:
            raise FormatFehler(f"{name}: Laenge bei {i} passt nicht")
        if ende > n:
            return saetze, True
        if _crc32c(daten[i + 6:ende]) != crc:
            if ende == n:
                return saetze, True
            raise FormatFehler(f"{name}: Pruefsumme bei {i} falsch")
        stueck = daten[i + 7:ende]
        i = ende
        if typ in (1, 2):
            if teil is not None:
                raise FormatFehler(f"{name}: Satz vor {i} unvollstaendig")
            teil = [stueck]
        elif typ in (3, 4):
            if teil is None:
                raise FormatFehler(f"{name}: Satz vor {i} ohne Anfang")
            teil.append(stueck)
        elif typ >= 128:                        # laut RocksDB gefahrlos zu ueberspringen
            continue
        else:
            raise FormatFehler(f"{name}: Satztyp {typ} unbekannt")
        if typ in (1, 4):
            saetze.append(b"".join(teil))
            teil = None
    return saetze, teil is not None


def _manifest(ordner):
    """Gueltige SST-Dateien {Nummer: Groesse} und die kleinste noch gueltige WAL-Nummer."""
    name = (ordner / "CURRENT").read_text(errors="replace").strip()
    if Path(name).name != name or not name.startswith("MANIFEST-"):
        raise FormatFehler("CURRENT zeigt auf kein MANIFEST")
    dateien, wal = {}, 0
    saetze, abgerissen = _log((ordner / name).read_bytes(), name)
    if abgerissen:                              # sonst fehlt vielleicht die neueste SST-Datei, ohne dass es auffaellt
        raise FormatFehler("MANIFEST abgerissen")
    for satz in saetze:
        p = 0
        while p < len(satz):
            marke, p = _varint(satz, p)
            if marke == 1:
                vergleich, p = _stueck(satz, p)
                if vergleich != b"leveldb.BytewiseComparator":
                    raise FormatFehler("MANIFEST: fremde Sortierung")
            elif marke in (2, 3, 4, 9, 10, 200, 203):
                wert, p = _varint(satz, p)
                if marke == 2:
                    wal = max(wal, wert)
                elif marke == 200 and wert:
                    raise FormatFehler("MANIFEST: mehrere Spaltenfamilien")
            elif marke == 5:
                _, p = _varint(satz, p)
                _, p = _stueck(satz, p)
            elif marke == 6:
                _, p = _varint(satz, p)
                nummer, p = _varint(satz, p)
                dateien.pop(nummer, None)
            elif marke == 103:
                _, p = _varint(satz, p)
                nummer, p = _varint(satz, p)
                dateien[nummer], p = _varint(satz, p)
                _, p = _stueck(satz, p)
                _, p = _stueck(satz, p)
                _, p = _varint(satz, p)
                _, p = _varint(satz, p)
                while True:
                    zusatz, p = _varint(satz, p)
                    if zusatz == 1:
                        break
                    if zusatz & 64:
                        raise FormatFehler(f"MANIFEST: Dateiangabe {zusatz} unbekannt")
                    _, p = _stueck(satz, p)
            elif marke & 8192:                  # laut RocksDB gefahrlos zu ueberspringen
                _, p = _stueck(satz, p)
            else:
                raise FormatFehler(f"MANIFEST: Eintrag {marke} unbekannt")
    return dateien, wal


def _block(daten, ab, lang, name):
    # ponytail: XXH3-Pruefsumme der SST-Bloecke nicht geprueft (gut 100 Zeilen); Groesse, LZ4 und Eintragszahl fangen das meiste
    if ab + lang + 5 > len(daten):
        raise FormatFehler(f"{name}: Block ausserhalb der Datei")
    roh, art = daten[ab:ab + lang], daten[ab + lang]
    if art == 4:
        groesse, p = _varint(roh, 0)
        return lz4_block(roh[p:], groesse)
    if art:
        raise FormatFehler(f"{name}: Kompression {art} unbekannt")
    return roh


def _eintraege(block, name, index=False):
    """(Schluessel, Wert); im Index-Block ist der Wert (Anfang, Laenge) ohne Laengenangabe davor."""
    if len(block) < 4:
        raise FormatFehler(f"{name}: Block zu kurz")
    marken = int.from_bytes(block[-4:], "little")   # obere vier Bit: Sonderformate, dann passt die Laenge nicht
    ende = len(block) - 4 - 4 * marken
    if ende < 0:
        raise FormatFehler(f"{name}: Blockformat unbekannt")
    block, p, key, n = block[:ende], 0, b"", 0
    while p < ende:
        gleich, p = _varint(block, p)
        neu, p = _varint(block, p)
        if not index:
            lang, p = _varint(block, p)
        if gleich > len(key) or p + neu > ende:
            raise FormatFehler(f"{name}: Schluessel kaputt")
        key = key[:gleich] + block[p:p + neu]
        p += neu
        if index:
            ab, p = _varint(block, p)
            lang, p = _varint(block, p)
            wert = ab, lang
        else:
            wert, p = block[p:p + lang], p + lang
            if p > ende:
                raise FormatFehler(f"{name}: Wert abgeschnitten")
        n += 1
        yield key, wert
    if index and n != marken:                   # sonst waeren die Werte Differenzen
        raise FormatFehler(f"{name}: Indexformat unbekannt")


def _sst(pfad, groesse):
    """(Schluessel, Sequenz, Typ, Wert) aus einer SST-Datei."""
    name = pfad.name
    daten = pfad.read_bytes()
    if len(daten) != groesse or groesse < 58:
        raise FormatFehler(f"{name}: {len(daten)} statt {groesse} Bytes")
    fuss = daten[-53:]
    if fuss[-8:] != bytes.fromhex("f7cff485b741e288") or fuss[1:5] != b"\x3e\x00\x7a\x00" \
            or int.from_bytes(fuss[-12:-8], "little") not in (6, 7):
        raise FormatFehler(f"{name}: SST-Version unbekannt")
    meta = int.from_bytes(fuss[13:17], "little")
    if meta + 58 > groesse:
        raise FormatFehler(f"{name}: SST-Fuss kaputt")
    teile = dict(_eintraege(_block(daten, groesse - 58 - meta, meta, name), name))
    if not {b"rocksdb.index", b"rocksdb.properties"} <= teile.keys() or b"rocksdb.range_del" in teile:
        raise FormatFehler(f"{name}: SST-Aufbau unbekannt")

    def teil(schluessel):
        ab, p = _varint(teile[schluessel], 0)
        return _block(daten, ab, _varint(teile[schluessel], p)[0], name)

    angaben = dict(_eintraege(teil(b"rocksdb.properties"), name))
    if any(angaben.get(b"rocksdb.block.based.table.index.type", b"")) \
            or b"rocksdb.external_sst_file.global_seqno" in angaben:
        raise FormatFehler(f"{name}: SST-Aufbau unbekannt")
    n = 0
    for _, (ab, lang) in _eintraege(teil(b"rocksdb.index"), name, index=True):
        for key, wert in _eintraege(_block(daten, ab, lang, name), name):
            if len(key) < 8:
                raise FormatFehler(f"{name}: Schluessel zu kurz")
            marke = int.from_bytes(key[-8:], "little")
            n += 1
            yield key[:-8], marke >> 8, marke & 255, wert
    if n != _varint(angaben.get(b"rocksdb.num.entries", b""), 0)[0]:
        raise FormatFehler(f"{name}: Eintraege fehlen")


def _wal(satz, name):
    """Ein Schreibvorgang (WriteBatch) als (Schluessel, Sequenz, Typ, Wert)."""
    if len(satz) < 12:
        raise FormatFehler(f"{name}: Satz zu kurz")
    folge, anzahl = struct.unpack_from("<QI", satz)
    p, aus = 12, []
    while p < len(satz):
        typ = satz[p]
        p += 1
        if typ == 13:                           # Fuellbyte
            continue
        key, p = _stueck(satz, p)
        if typ == 3:                            # Bemerkung, kein Eintrag
            continue
        if typ not in (0, 1, 7):
            raise FormatFehler(f"{name}: Eintragstyp {typ} unbekannt")
        wert, p = _stueck(satz, p) if typ == 1 else (b"", p)
        aus.append((key, folge + len(aus), typ, wert))
    if len(aus) != anzahl:
        raise FormatFehler(f"{name}: {len(aus)} statt {anzahl} Eintraege")
    return folge, aus


def _rocksdb(ordner):
    """Aktueller Stand einer RocksDB als {Schluessel: Wert}."""
    # ponytail: alles im Speicher; reicht fuer einige hundert MB, danach je Seite ueber den Index suchen
    stand = {}

    def merke(key, folge, typ, wert):
        if typ not in (0, 1, 7):                # geloescht, gesetzt, einmalig geloescht
            raise FormatFehler(f"Eintragstyp {typ} unbekannt")
        if key not in stand or folge > stand[key][0]:
            stand[key] = folge, typ, wert

    try:
        dateien, ab = _manifest(ordner)
        for nummer, groesse in dateien.items():
            for eintrag in _sst(ordner / f"{nummer:06}.sst", groesse):
                merke(*eintrag)
        logs = sorted((int(p.stem), p) for p in ordner.glob("*.log") if p.stem.isdigit() and int(p.stem) >= ab)
        if not logs:
            raise FormatFehler("WAL fehlt")
        naechste, abgerissen = 0, False
        for _, pfad in logs:
            saetze, ende = _log(pfad.read_bytes(), pfad.name)
            for satz in saetze:
                folge, eintraege = _wal(satz, pfad.name)
                if abgerissen and folge != naechste:
                    raise FormatFehler(f"{pfad.name}: davor fehlen Eintraege")
                abgerissen, naechste = False, folge + len(eintraege)
                for eintrag in eintraege:
                    merke(*eintrag)
            abgerissen = abgerissen or ende
    except FileNotFoundError as e:
        raise FormatFehler(f"{Path(e.filename).name} fehlt") from None
    return {key: wert for key, (_, typ, wert) in stand.items() if typ == 1}


# --- Hefte ---

def _plus1(id):
    """Objekte liegen unter der Seiten-ID plus 1."""
    try:
        h = f"{int(id.replace('-', ''), 16) + 1 & (1 << 128) - 1:032X}"
    except ValueError:
        raise FormatFehler("Seiten-ID ist keine UUID") from None
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def _geprueft(beschreibung, inhalt):
    """Beschreibung und Inhalt muessen dieselbe Objekt-ID tragen; liefert, ob das Objekt noch da ist.

    Die ID im Datenbankschluessel taugt nicht dafuer: in kopierten Heften ist sie neu, die im Objekt bleibt die alte."""
    kopf = dict(_felder(beschreibung))
    innen = [w for _, w in _felder(inhalt)]
    if len(innen) != 1 or not isinstance(innen[0], bytes):
        raise FormatFehler("Objekt hat nicht genau einen Inhalt")
    innen_id = next((w for n, w in _felder(innen[0]) if n == 1), None)
    if not kopf.get(1) or kopf[1] != innen_id:
        raise FormatFehler("Beschreibung und Inhalt gehoeren nicht zusammen")
    return not kopf.get(3)


class _Quelle:
    def __init__(self):
        self._hefte, self._inhalt = [], {}

    def hefte(self):
        return self._hefte

    def rohdaten(self, seite):
        inhalt = self._inhalt[seite.id]
        if isinstance(inhalt, FormatFehler):
            raise inhalt
        return inhalt

    def _seite(self, id, breite, hoehe, vorlage, lies):
        """lies() liefert die Objekte; ein FormatFehler trifft nur diese Seite und kommt bei rohdaten() wieder."""
        try:
            inhalt = lies()
            stuecke = [x for paar in sorted(inhalt) for x in paar]
        except FormatFehler as e:
            inhalt, stuecke = e, [str(e).encode()]
        summe = hashlib.sha256(repr((breite, hoehe, vorlage)).encode())
        for x in stuecke:
            summe.update(len(x).to_bytes(8, "little") + x)
        self._inhalt[id] = inhalt
        return Seite(id, breite, hoehe, vorlage, summe.hexdigest()[:32])


def _wirf(meldung):
    raise FormatFehler(meldung)


class Bibliothek(_Quelle):
    def __init__(self, ordner: Path):
        super().__init__()
        self._ordner = Path(ordner)
        self._objekte = {}                      # Seiten-ID + 1 -> {Objekt-ID: {"descriptor": ..., "item": ...}}
        for key, wert in _rocksdb(self._ordner / "Databases/notes_main.db").items():
            t = key.split(b".")
            if len(t) == 4 and len(t[0]) == 36:
                if t[1] not in (b"normal", b"deleted") or t[3] not in (b"descriptor", b"item"):
                    raise FormatFehler("notes_main.db: Schluesselform unbekannt")
                if t[1] == b"normal":
                    self._objekte.setdefault(_text(t[0]).upper(), {}).setdefault(t[2], {})[t[3]] = wert
        db = sqlite3.connect(f"{(self._ordner / 'Databases/projection.sqlite').absolute().as_uri()}?mode=ro", uri=True)
        try:
            self._lies(db)
        except sqlite3.Error as e:
            raise FormatFehler(f"projection.sqlite: {e}") from None
        finally:
            db.close()

    def _lies(self, db):
        self._anhaenge = {z[0]: z[1:] for z in db.execute(
            "SELECT upper(id), path, available, page_range_first_page, password, drm_id FROM attachments")}
        vorlagen = {z[0]: z[1:] for z in db.execute(
            "SELECT upper(id), upper(attachment_id), page_number, size_width, size_height FROM templates")}
        ordner = {z[0]: z[1:] for z in db.execute("SELECT upper(id), name, deleted FROM folders")}
        # Geloeschtes zuerst, damit bei doppelten Eintraegen der gueltige, neueste gewinnt
        lage = {z[0]: z[1:] for z in db.execute(
            "SELECT upper(item_id), upper(parent_folder_id), upper(root_folder_id), deleted FROM folder_to_folder_items"
            " ORDER BY deleted DESC, item_updated_at")}
        seiten = {}
        for z in db.execute("SELECT upper(document_id), upper(id), upper(template_id), lww_rotation, template_type"
                            " FROM pages WHERE NOT deleted ORDER BY position, id"):
            seiten.setdefault(z[0], []).append(z[1:])
        for id, name, art, gesperrt, erstellt in db.execute(
                "SELECT upper(id), name, document_type, passwordProtected, created_at FROM documents"
                " WHERE NOT deleted ORDER BY id"):
            eltern, wurzel, weg = lage.get(id, (None, NUTZER, 0))
            if wurzel != NUTZER:
                if wurzel not in MITGELIEFERT and erstellt:     # Mitgeliefertes hat kein Erstelldatum
                    raise FormatFehler("Heft in unbekanntem Wurzelordner")
                continue
            pfad, gesehen = [], set()
            while eltern in ordner and eltern not in gesehen:
                gesehen.add(eltern)
                pfad.insert(0, ordner[eltern][0])
                weg = weg or ordner[eltern][1]
                eltern, _, w = lage.get(eltern, (None, None, 0))
                weg = weg or w
            if weg:
                continue
            fehler = "Heft ist passwortgeschuetzt" if gesperrt else \
                None if art in ARTEN else f"Dokumentart {art} unbekannt"
            self._hefte.append(Heft(id, name, tuple(pfad), ARTEN.get(art, "heft"),
                                    [self._baue(*s, vorlagen, fehler) for s in seiten.get(id, [])]))

    def _baue(self, id, vorlage, drehung, flaeche, vorlagen, fehler):
        breite = hoehe = 0.0
        bild = None
        if flaeche != 1:                        # 1 = Whiteboard: keine Groesse, keine Zeile in templates
            if vorlage in vorlagen:
                anhang, nr, breite, hoehe = vorlagen[vorlage]
                if anhang:
                    bild = Vorlage(anhang, (nr or 0) - 1)
                    fehler = fehler or (None if bild.seite >= 0 else "Vorlage ohne Seitenzahl")
            if not (0 < (breite or 0) < 1e6 and 0 < (hoehe or 0) < 1e6):
                fehler = fehler or "Seitengroesse fehlt"

        def lies():
            if fehler:
                raise FormatFehler(fehler)
            if dict(_felder(drehung or b"")).get(1):
                raise FormatFehler("gedrehte Seite")        # ponytail: Seite kennt keine Drehung, kein Muster vorhanden
            aus = []
            for _, teile in sorted(self._objekte.get(_plus1(id), {}).items()):
                if len(teile) != 2:
                    raise FormatFehler("Objekt unvollstaendig")
                paar = teile[b"descriptor"], teile[b"item"]
                if _geprueft(*paar):
                    aus.append(paar)
            return aus
        return self._seite(id, breite, hoehe, bild, lies)

    def anhang(self, id: str) -> bytes:
        if id.upper() not in self._anhaenge:
            raise FormatFehler("Anhang unbekannt")
        pfad, da, erste, passwort, drm = self._anhaenge[id.upper()]
        if passwort or drm:
            raise FormatFehler("Anhang ist geschuetzt")
        if (erste or 0) > 1:
            raise FormatFehler("Anhang beginnt mitten im PDF")      # ponytail: Zaehlweise ungeklaert, kein Muster vorhanden
        datei = self._ordner / "Attachments" / Path(pfad).name
        if not da or not datei.is_file() or not datei.stat().st_size:
            raise FormatFehler("Anhang noch nicht heruntergeladen")
        return datei.read_bytes()


# Ereignisse ohne Einfluss auf Reihenfolge, Groesse, Vorlage und Loeschung; ab 66 kommt laut Schema nichts davon mehr
_EGAL = {4, 5, 7, 10, 11, 12, 13, 15, 16, *range(21, 30), *range(32, 43), 57, 60, 61, 62, 64, 65}


class Datei(_Quelle):
    def __init__(self, pfad: Path):
        super().__init__()
        try:
            self._zip = zipfile.ZipFile(pfad)
        except zipfile.BadZipFile:
            raise FormatFehler("keine .goodnotes-Datei") from None
        try:
            self._baue(pfad)
        except (TypeError, struct.error):
            raise FormatFehler("Feld hat eine andere Art als erwartet") from None

    def _baue(self, pfad):
        self._anhaenge = self._verzeichnis("index.attachments.pb")
        notizen = self._verzeichnis("index.notes.pb")
        vorlagen, seiten, heft, art, namen = {}, {}, None, 0, {}

        def setze(ziel, was, lww):
            """Der hoechste Zeitstempel (Zaehler, Zufallszahl) gewinnt, nicht die Reihenfolge."""
            f = dict(_felder(lww))
            zeit = dict(_felder(f.get(2, b"")))
            neu = (zeit.get(1, 0), zeit.get(2, 0)), f.get(1)
            if was not in ziel or neu[0] >= ziel[was][0]:
                ziel[was] = neu

        for satz in _saetze(self._lies("index.events.pb")):
            for nr, wert in _felder(satz):
                if nr == 1 or nr >= 66 or nr in _EGAL:
                    continue
                if nr not in (2, 3, 6, 30, 31, 54, 55, 56, 59, 63):
                    raise FormatFehler(f"Ereignis {nr} unbekannt")
                f = dict(_felder(wert))
                if nr == 2:
                    gr = dict(_felder(f.get(8, b"")))
                    b, h = (struct.unpack("<f", gr.get(k, bytes(4)))[0] for k in (1, 2))
                    vorlagen[f.get(2)] = f.get(4), f.get(5, 0), b, h
                elif nr == 6:
                    if dict(_felder(f.get(12, b""))).get(1, 0) > 1:
                        self._anhaenge[_text(f.get(1)).upper()] = None      # siehe Bibliothek.anhang
                elif nr in (30, 31):
                    setze(namen, 0, f.get(2, b""))
                    if nr == 30:
                        heft, art = _text(f.get(1)).upper(), f.get(15, 0)
                else:
                    s = seiten.setdefault(_text(f.get(2)).upper(), {})
                    was = {3: "vorlage", 54: "vorlage", 55: "platz", 56: "weg", 59: "weg", 63: "drehung"}[nr]
                    setze(s, was, f.get(3, b""))
                    if nr == 54:
                        setze(s, "platz", f.get(4, b""))
                        s["flaeche"] = 0, f.get(16, 0)
        if heft is None:
            raise FormatFehler("Heft ohne Kopf")
        wert = lambda s, was: s.get(was, (0, None))[1]
        lebend = [(wert(s, "platz") or b"", id, s) for id, s in seiten.items() if "vorlage" in s and not wert(s, "weg")]
        fertig = []
        for _, id, s in sorted(lebend, key=lambda x: x[:2]):
            breite = hoehe = 0.0
            bild = fehler = None
            if art not in ARTEN:
                fehler = f"Dokumentart {art} unbekannt"
            elif wert(s, "drehung"):
                fehler = "gedrehte Seite"
            if wert(s, "flaeche") != 1:
                anhang, nr, breite, hoehe = vorlagen.get(wert(s, "vorlage"), (None, 0, 0.0, 0.0))
                if anhang:
                    bild = Vorlage(_text(anhang).upper(), nr - 1)
                    fehler = fehler or (None if nr else "Vorlage ohne Seitenzahl")
                if not (0 < breite < 1e6 and 0 < hoehe < 1e6):
                    fehler = fehler or "Seitengroesse fehlt"
            fertig.append(self._seite(id, breite, hoehe, bild, lambda: _wirf(fehler) if fehler
                                      else self._objekte(notizen.get(_plus1(id)))))
        name = wert(namen, 0)
        self._hefte = [Heft(heft, _text(name) if name else Path(pfad).stem, (), ARTEN.get(art, "heft"), fertig)]

    def _lies(self, name):
        try:
            if name is None or self._zip.getinfo(name).file_size > GRENZE:
                raise FormatFehler("Eintrag fehlt oder ist zu gross")
            return self._zip.read(name)
        except (KeyError, zipfile.BadZipFile, zipfile.zlib.error, EOFError, NotImplementedError, RuntimeError):
            raise FormatFehler("Eintrag in der .goodnotes-Datei fehlt oder ist kaputt") from None

    def _verzeichnis(self, name):
        saetze = (dict(_felder(s)) for s in _saetze(self._lies(name)))
        return {_text(s.get(1)).upper(): _text(s.get(2)) for s in saetze}

    def _objekte(self, name):
        saetze = list(_saetze(self._lies(name)))
        if len(saetze) % 2:
            raise FormatFehler("Objekt unvollstaendig")
        return [p for p in zip(saetze[::2], saetze[1::2]) if _geprueft(*p)]

    def anhang(self, id: str) -> bytes:
        if id.upper() not in self._anhaenge:
            raise FormatFehler("Anhang unbekannt")
        if self._anhaenge[id.upper()] is None:
            raise FormatFehler("Anhang beginnt mitten im PDF")
        return self._lies(self._anhaenge[id.upper()])


# --- Kopie ---

def _zustand(db):
    """Groesse, Zeit und Nummer aller Dateien, auf die es ankommt."""
    aus = {}
    for p in [*db.glob("projection.sqlite"), *db.glob("projection.sqlite-wal"), *(db / "notes_main.db").iterdir()]:
        if p.suffix in (".sst", ".log", ".sqlite", ".sqlite-wal") or p.name.startswith(("CURRENT", "MANIFEST-")):
            s = p.stat()
            aus[p] = s.st_size, s.st_mtime_ns, s.st_ino
    return aus


def kopie(quelle: Path, ziel: Path, versuche: int = 5):
    """quelle ist .../Data/Library mit Databases/ und Attachments/; ziel darf noch nichts enthalten."""
    quelle, ziel = Path(quelle), Path(ziel)
    db, neu = quelle / "Databases", ziel / "Databases"
    if neu.exists() or (ziel / "Attachments").exists():
        raise FileExistsError(f"{ziel} ist nicht leer")
    for versuch in range(versuche):
        if versuch:
            shutil.rmtree(neu)
            time.sleep(versuch)
        (neu / "notes_main.db").mkdir(parents=True)
        try:
            vorher = _zustand(db)
            # Erst SST, dann MANIFEST und CURRENT, zuletzt das WAL; gueltig nur, wenn sich dabei nichts geaendert hat
            rang = lambda p: (p.suffix != ".sst", p.suffix == ".log", p.name)
            rocks = sorted((p for p in vorher if p.parent != db), key=rang)
            subprocess.run(["/bin/cp", "-c", *rocks, neu / "notes_main.db"], check=True, capture_output=True)
            # Ohne WAL-Datei laeuft Goodnotes nicht; readonly_shm verhindert, dass sqlite in der Quelle etwas anlegt
            sql, art = db / "projection.sqlite", "immutable=1"
            if sql.with_name(sql.name + "-wal") in vorher:
                art = "mode=ro&readonly_shm=1"
                if not sql.with_name(sql.name + "-shm").exists():       # Rest eines Absturzes: nur an einer Kopie lesbar
                    (neu / "roh").mkdir()
                    subprocess.run(["/bin/cp", "-c", sql, f"{sql}-wal", neu / "roh"], check=True, capture_output=True)
                    sql, art = neu / "roh" / sql.name, "mode=rw"
            von = sqlite3.connect(f"{sql.absolute().as_uri()}?{art}", uri=True, timeout=5)
            nach = sqlite3.connect(neu / "projection.sqlite")
            try:
                von.backup(nach)
                nach.execute("PRAGMA journal_mode=DELETE")
            finally:
                nach.close()
                von.close()
            shutil.rmtree(neu / "roh", ignore_errors=True)
            if _zustand(db) == vorher:
                break
            grund = "Goodnotes schreibt gerade"
        except (sqlite3.Error, FileNotFoundError, subprocess.CalledProcessError) as e:
            grund = (getattr(e, "stderr", None) or str(e).encode()).decode(errors="replace").strip()[:200]
    else:
        raise FormatFehler(f"keine stimmige Kopie nach {versuche} Versuchen: {grund}")
    # Anhaenge aendern sich nie; nach der Datenbank kopiert, damit keiner fehlt, den sie schon kennt
    lauf = subprocess.run(["/bin/cp", "-c", "-R", quelle / "Attachments", ziel / "Attachments"], capture_output=True)
    if lauf.returncode:
        raise FormatFehler("Anhaenge nicht kopiert: " + lauf.stderr.decode(errors="replace").strip()[:200])
