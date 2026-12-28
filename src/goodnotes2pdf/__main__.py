"""goodnotes2pdf - export Goodnotes notebooks to PDF.

    goodnotes2pdf list                            notebooks in the Goodnotes app on this Mac
    goodnotes2pdf export -o OUT                   all of them, one PDF each, folders kept
    goodnotes2pdf export -o OUT --folder School   only one top-level folder
    goodnotes2pdf export -o OUT a.goodnotes       a shared or backed-up file instead of the library
"""
import argparse
import os
import pathlib
import re
import sys
import tempfile
import unicodedata

from . import FormatError, Library, NotebookFile, decode_page, notebook_pdf, snapshot

LIBRARY = pathlib.Path.home() / "Library/Containers/com.goodnotesapp.x/Data/Library"


def safe_name(name):
    """One path component: no separators, control characters, leading dots; at most 120 characters and 200 bytes."""
    name = re.sub(r'[\x00-\x1f\x7f/\\:*?"<>|]', "-", unicodedata.normalize("NFC", name)).strip(" .")[:120]
    return name.encode()[:200].decode(errors="ignore").strip(" .") or "Untitled"


def convert(source, notebook):
    """-> (PDF bytes or None, [(page number, reason)]). A page that cannot be read exactly is left out, never guessed."""
    good, skipped = [], []
    for n, page in enumerate(notebook.seiten, 1):
        try:
            item = (page, decode_page(source.rohdaten(page)))
            notebook_pdf([item], source.anhang)
            good.append(item)
        except Exception as e:  # one broken page must not stop the others
            skipped.append((n, str(e) or type(e).__name__))
    return notebook_pdf(good, source.anhang) if good else None, skipped


def export(source, out, folder=None, overwrite=False):
    """-> number of notebooks that are incomplete or were not written"""
    problems, used = 0, set()
    for nb in source.hefte():
        if folder and (not nb.ordner or nb.ordner[0].casefold() != folder.casefold()):
            continue
        base = out.joinpath(*map(safe_name, nb.ordner), safe_name(nb.name))
        path, n = base.with_name(base.name + ".pdf"), 2
        while str(path).casefold() in used:
            path, n = base.with_name(f"{base.name} ({n}).pdf"), n + 1
        used.add(str(path).casefold())
        if path.exists() and not overwrite:
            print(f"exists, skipped: {path}", file=sys.stderr)
            problems += 1
            continue
        pdf, skipped = convert(source, nb)
        for page, reason in skipped:
            print(f"{nb.name}: page {page} left out: {reason}", file=sys.stderr)
        problems += bool(skipped)
        if pdf:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{os.getpid()}.tmp")
            tmp.write_bytes(pdf)
            os.replace(tmp, path)
            print(path)
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(prog="goodnotes2pdf", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["list", "export"])
    ap.add_argument("files", nargs="*", type=pathlib.Path, metavar="FILE.goodnotes")
    ap.add_argument("-o", "--out", type=pathlib.Path)
    ap.add_argument("--folder", help="only notebooks in this top-level folder")
    ap.add_argument("--overwrite", action="store_true", help="replace PDFs that already exist")
    ap.add_argument("--library", type=pathlib.Path, default=LIBRARY, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if a.command == "export" and not a.out:
        ap.error("export needs -o OUT")
    problems = 0
    with tempfile.TemporaryDirectory() as tmp:
        try:
            if a.files:
                sources = [NotebookFile(f) for f in a.files]
            elif not a.library.is_dir():
                sys.exit("Goodnotes library not found. Open Goodnotes on this Mac once, or pass a .goodnotes file.")
            else:  # work on a copy, the app's own files are only ever read
                snapshot(a.library, pathlib.Path(tmp) / "copy")
                sources = [Library(pathlib.Path(tmp) / "copy")]
            for source in sources:
                if a.command == "list":
                    for nb in source.hefte():
                        print("/".join((*nb.ordner, nb.name)), f"({len(nb.seiten)} pages)")
                else:
                    problems += export(source, a.out, a.folder, a.overwrite)
        except (FormatError, OSError) as e:
            sys.exit(f"goodnotes2pdf: {e}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
