# goodnotes2pdf

Turns Goodnotes notebooks into vector PDFs without clicking through the app. It reads the library that the Goodnotes
app keeps on your Mac (synced from the iPad by iCloud), or single `.goodnotes` files.

Unofficial. Not affiliated with or endorsed by Goodnotes. "Goodnotes" is a trademark of its owner.

## Use

```sh
pip install "git+https://github.com/krivecfranz/goodnotes2pdf"

goodnotes2pdf list
goodnotes2pdf export -o ~/Desktop/notes
goodnotes2pdf export -o ~/Desktop/notes --folder School
goodnotes2pdf export -o ~/Desktop/notes shared.goodnotes
```

Existing PDFs are kept unless you pass `--overwrite`. The exit code is 1 if a notebook is incomplete or was skipped.

```python
from goodnotes2pdf import NotebookFile, decode_page, notebook_pdf

source = NotebookFile("shared.goodnotes")
notebook = source.hefte()[0]
pdf = notebook_pdf([(page, decode_page(source.rohdaten(page))) for page in notebook.seiten], source.anhang)
```

## What it does

- Pen, pencil, highlighter, shapes, typed text, images, whiteboards, PDF and image backgrounds.
- Nothing is sent anywhere. The library is copied first and the original is only read.
- A page it does not fully understand is left out and reported, never guessed.

## Limits

- macOS only (fonts, `cp -c`). Tested with Goodnotes 7.2.2; an update of the app can change the format.
- Stickers, tape and audio are left out on purpose. Rotated pages and some old object types are not supported.
- Typed text has one font and size per box, left aligned. Paper color of plain templates is not reproduced.
- Checksums of the database's table files are not verified.

## Development

```sh
pip install -e .
for t in tests/test_*.py; do python "$t"; done
```

Identifiers and comments inside the modules are German; `goodnotes2pdf/__init__.py` has the English names.
`GN_BEISPIELE=<folder>` also runs the tests against real notebooks.

## Credits

Written by krivecfranz together with Claude (Anthropic). Facts about the undocumented format come from the
descriptions in [oenderg/gnreader](https://github.com/oenderg/gnreader) and
[timi2506/KindleGoodnotes](https://github.com/timi2506/KindleGoodnotes); no code was taken from either.

MIT license. It depends on [PyMuPDF](https://pymupdf.readthedocs.io), which is AGPL or commercial: keep that in mind
if you ship the combination in your own product.
