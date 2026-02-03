# EPUB to PDF Converter (Python)

Simple CLI to convert `.epub` files to `.pdf` using `EbookLib` + `WeasyPrint`, then merge chapters with `pypdf`.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

If `WeasyPrint` fails to import, install its system dependencies for Cairo/Pango (see WeasyPrint docs for your OS).

## Usage

```bash
python convert.py /path/to/book.epub
# or
python convert.py /path/to/book.epub /path/to/output.pdf
```

## Performance & Progress

By default, the converter renders the whole book in a single pass so internal links point to the correct pages.
You can enable chapter-splitting for speed, but internal links may break.

Options:

```bash
python convert.py book.epub book.pdf --split-render --workers 4
python convert.py book.epub book.pdf --no-progress
```

If you need correct internal links, avoid `--split-render`.

## TOC & Images

- The PDF TOC page is rebuilt from the EPUB navigation data, so links point to the correct chapters.
- Images are scaled to fit the PDF width while preserving aspect ratio.

## Language Support (CJK/Unicode)

If Traditional Chinese or other languages render as tofu (□), install fonts or provide them explicitly.

Example with custom fonts:

```bash
python convert.py book.epub book.pdf \\
  --font-dir /path/to/fonts \\
  --font-family "Noto Sans CJK TC, Noto Sans CJK SC" \\
  --force-fonts
```

You can also pass explicit font files:

```bash
python convert.py book.epub book.pdf \\
  --font-file /path/to/NotoSansCJKtc-Regular.otf \\
  --font-file /path/to/NotoSansCJKtc-Bold.otf \\
  --force-fonts
```

By default, fonts bundled inside the EPUB are embedded, and the converter also auto-embeds common CJK fonts from your system if present. Use `--no-epub-fonts` or `--no-system-fonts` to disable those behaviors.

On Debian/Ubuntu you can install the Noto CJK fonts:

```bash
sudo apt-get install -y fonts-noto-cjk fonts-noto-color-emoji
```

## Notes

- DRM-protected EPUB files cannot be converted.
- Complex layouts may render differently depending on CSS support.
- Use `--keep-temp` to inspect extracted EPUB contents and intermediate PDFs.
