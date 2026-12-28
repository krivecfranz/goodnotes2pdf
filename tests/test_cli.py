import pathlib
import tempfile
from types import SimpleNamespace as N

import pymupdf

from goodnotes2pdf import FormatError, __main__ as cli
from goodnotes2pdf.typen import Heft, Seite

assert cli.safe_name("../../a:b/c") == "-..-a-b-c" and cli.safe_name("..") == "Untitled" and len(cli.safe_name("ä" * 300).encode()) <= 200


def raw(page):
    if page.id == "bad":
        raise FormatError("unknown")
    return []


page = lambda i: Seite(i, 800, 1000, None, "")
source = N(rohdaten=raw, anhang=None, hefte=lambda: [
    Heft("1", "../Notes", ("School", "Math"), "heft", [page("a"), page("bad"), page("b")]),
    Heft("2", "../notes", ("School", "Math"), "heft", [page("a")]), Heft("3", "Private", (), "heft", [page("a")])])
with tempfile.TemporaryDirectory() as t:
    out = pathlib.Path(t) / "out"
    assert cli.export(source, out, "school") == 1  # one incomplete notebook
    files = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert len(files) == 2 and all(f.startswith("School/Math/") for f in files) and len(list(pathlib.Path(t).iterdir())) == 1, files
    assert sorted(len(pymupdf.open(out / f)) for f in files) == [1, 2]
    keep = out / files[0]
    keep.write_bytes(b"mine")
    assert cli.export(source, out, "school") == 2 and keep.read_bytes() == b"mine"  # never overwrites unasked
    assert cli.export(source, out, "school", overwrite=True) == 1 and keep.read_bytes() != b"mine"
print("ok")
