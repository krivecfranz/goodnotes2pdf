"""Gemeinsame Datenformen des Goodnotes-Lesers: db liest, striche dekodiert, bild zeichnet.

Koordinaten: Seiteneinheiten von Goodnotes, Ursprung oben links. Farben: (r, g, b, a) von 0 bis 1.
Pfad: Liste aus ("M", x, y), ("L", x, y), ("C", x1, y1, x2, y2, x, y), ("Z",).
"""
from dataclasses import dataclass, field


class FormatFehler(Exception):
    """Die Daten sehen anders aus als erwartet. Die Seite wird uebersprungen und vermerkt, nie geraten."""


@dataclass
class Strich:
    pfad: list
    farbe: tuple
    breite: float = 0.0          # Linienbreite; 0 = der Pfad ist ein Umriss und wird gefuellt
    breiten: list | None = None  # Fueller: eine Breite je Endpunkt des Pfads
    marker: bool = False         # durchscheinend, dunkelt den Untergrund ab


@dataclass
class Form:
    pfad: list
    rand: tuple | None
    breite: float
    fuellung: tuple | None


@dataclass
class Text:
    text: str
    kasten: tuple                # x, y, breite, hoehe
    farbe: tuple = (0, 0, 0, 1)
    groesse: float = 16.0
    winkel: float = 0.0          # Grad


@dataclass
class Bild:
    anhang: str                  # Anhang-ID, db.Bibliothek.anhang() liefert die Bytes
    kasten: tuple
    winkel: float = 0.0


@dataclass
class Vorlage:
    anhang: str | None           # PDF oder Bild hinter der Seite
    seite: int = 0               # Seite im PDF, ab 0


@dataclass
class Seite:
    id: str
    breite: float                # 0 bei Whiteboards: der Zeichner nimmt den Rahmen um den Inhalt
    hoehe: float
    vorlage: Vorlage | None
    stand: str                   # aendert sich genau dann, wenn sich Inhalt oder Vorlage aendern


@dataclass
class Heft:
    id: str
    name: str
    ordner: tuple                # ("Schule", "Mathe")
    art: str                     # "heft", "whiteboard" oder "text"
    seiten: list = field(default_factory=list)
