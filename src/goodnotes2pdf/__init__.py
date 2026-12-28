"""Read Goodnotes notebooks (local Mac library or .goodnotes files) and draw them as vector PDFs."""
from .bild import heft_pdf as notebook_pdf
from .db import Bibliothek as Library
from .db import Datei as NotebookFile
from .db import kopie as snapshot
from .striche import objekte as decode_page
from .typen import FormatFehler as FormatError

__version__ = "0.1.0"
__all__ = ["FormatError", "Library", "NotebookFile", "decode_page", "notebook_pdf", "snapshot"]
