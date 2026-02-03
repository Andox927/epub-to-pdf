#!/usr/bin/env python3
"""Convert EPUB to PDF using EbookLib + WeasyPrint, then merge pages with pypdf."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from urllib.parse import urlsplit, urlunsplit

from lxml import etree, html as lxml_html
from pathlib import Path

import ebooklib
from ebooklib import epub
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, FloatObject, NameObject, NullObject
from weasyprint import CSS, HTML

FALLBACK_FAMILY = "__EPUB_FALLBACK__"
CJK_KEYWORDS = [
    "cjk",
    "noto",
    "sourcehan",
    "source han",
    "songti",
    "fangsong",
    "heiti",
    "kaiti",
    "simsun",
    "simhei",
    "msyh",
    "msjh",
    "mingliu",
    "pmingliu",
    "pingfang",
    "hiragino",
    "meiryo",
    "yugothic",
    "yu gothic",
]
DEFAULT_FONT_FALLBACK = [
    "Noto Sans CJK SC",
    "Noto Sans CJK TC",
    "Noto Sans CJK JP",
    "Noto Sans CJK KR",
    "Noto Sans",
    "DejaVu Sans",
    "Arial Unicode MS",
    "sans-serif",
]
DOC_ANCHOR_PREFIX = "epub-doc-"


def extract_epub_items(book: epub.EpubBook, output_dir: str) -> None:
    """Write all EPUB items to disk to preserve relative resource paths."""
    for item in book.get_items():
        rel_path = item.get_name()
        if not rel_path:
            continue
        abs_path = os.path.join(output_dir, rel_path)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        with open(abs_path, "wb") as f:
            f.write(item.get_content())


def iter_spine_documents(book: epub.EpubBook) -> list[epub.EpubHtml]:
    """Return document items ordered by spine, with a fallback if spine is empty."""
    docs: list[epub.EpubHtml] = []

    for spine_item in book.spine:
        item_id = spine_item[0] if isinstance(spine_item, tuple) else spine_item
        if isinstance(item_id, str):
            item = book.get_item_with_id(item_id)
        else:
            item = item_id
        if item and item.get_type() == ebooklib.ITEM_DOCUMENT:
            docs.append(item)  # type: ignore[arg-type]

    if not docs:
        docs = [
            item
            for item in book.get_items()
            if item.get_type() == ebooklib.ITEM_DOCUMENT
        ]

    return docs


def collect_font_files(font_dirs: list[str]) -> list[Path]:
    font_files: list[Path] = []
    for font_dir in font_dirs:
        path = Path(font_dir).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"Font dir not found: {font_dir}")
        if not path.is_dir():
            raise NotADirectoryError(f"Font dir is not a directory: {font_dir}")
        for ext in (".ttf", ".otf", ".ttc", ".woff", ".woff2"):
            font_files.extend(path.rglob(f"*{ext}"))
    return sorted(set(font_files))


def collect_epub_font_files(epub_root: str) -> list[Path]:
    root = Path(epub_root).resolve()
    if not root.exists():
        return []
    font_files: list[Path] = []
    for ext in (".ttf", ".otf", ".ttc", ".woff", ".woff2"):
        font_files.extend(root.rglob(f"*{ext}"))
    return sorted(set(font_files))


def system_font_dirs() -> list[str]:
    if sys.platform.startswith("linux"):
        return [
            "/usr/share/fonts",
            "/usr/local/share/fonts",
            "~/.local/share/fonts",
        ]
    if sys.platform == "darwin":
        return [
            "/System/Library/Fonts",
            "/Library/Fonts",
            "~/Library/Fonts",
        ]
    if sys.platform.startswith("win"):
        windir = os.environ.get("WINDIR", "C:\\Windows")
        return [os.path.join(windir, "Fonts")]
    return []


def collect_system_cjk_fonts() -> list[Path]:
    candidates: list[Path] = []
    for font_dir in system_font_dirs():
        path = Path(font_dir).expanduser().resolve()
        if not path.exists() or not path.is_dir():
            continue
        for ext in (".ttf", ".otf", ".ttc", ".woff", ".woff2"):
            for font_path in path.rglob(f"*{ext}"):
                name = font_path.name.lower()
                if any(key in name for key in CJK_KEYWORDS):
                    candidates.append(font_path)
    return sorted(set(candidates))


def font_format(font_path: Path) -> str | None:
    ext = font_path.suffix.lower()
    if ext in {".ttf", ".ttc"}:
        return "truetype"
    if ext == ".otf":
        return "opentype"
    if ext == ".woff":
        return "woff"
    if ext == ".woff2":
        return "woff2"
    return None


def build_font_css(
    font_dirs: list[str],
    font_files: list[str],
    embed_epub_fonts: list[Path],
    embed_system_fonts: list[Path],
    font_families: list[str],
    force_fonts: bool,
) -> str | None:
    if (
        not font_dirs
        and not font_files
        and not embed_epub_fonts
        and not embed_system_fonts
        and not font_families
    ):
        return None

    rules: list[str] = []
    families: list[str] = []

    embedded_fonts: list[Path] = []
    if font_dirs:
        embedded_fonts.extend(collect_font_files(font_dirs))
    if font_files:
        for font_file in font_files:
            path = Path(font_file).expanduser().resolve()
            if not path.exists():
                raise FileNotFoundError(f"Font file not found: {font_file}")
            embedded_fonts.append(path)
    if embed_epub_fonts:
        embedded_fonts.extend(embed_epub_fonts)
    if embed_system_fonts:
        embedded_fonts.extend(embed_system_fonts)

    if embedded_fonts:
        families.append(f"'{FALLBACK_FAMILY}'")
        for font_path in sorted(set(embedded_fonts)):
            fmt = font_format(font_path)
            fmt_str = f" format('{fmt}')" if fmt else ""
            rules.append(
                "@font-face {"
                f"font-family: '{FALLBACK_FAMILY}';"
                f"src: url('{font_path.as_uri()}'){fmt_str};"
                "font-weight: normal;"
                "font-style: normal;"
                "}"
            )

    if font_families:
        for family in font_families:
            family = family.strip()
            if not family:
                continue
            if family.startswith("'") or family.startswith('"'):
                families.append(family)
            else:
                families.append(f"'{family}'")

    # Always include known fallbacks.
    for fallback in DEFAULT_FONT_FALLBACK:
        families.append(f"'{fallback}'" if " " in fallback else fallback)

    family_list = ", ".join(dict.fromkeys(families))
    important = " !important" if force_fonts or embedded_fonts else ""
    rules.append(f"body, body * {{ font-family: {family_list}{important}; }}")

    return "\n".join(rules)


def render_doc_to_pdf(
    doc_path: str,
    pdf_path: str,
    stylesheets_spec: list[tuple[str, str]] | None = None,
) -> None:
    """Render a single XHTML/HTML document to PDF via WeasyPrint."""
    with open(doc_path, "rb") as f:
        data = f.read()

    text = decode_html_bytes(data)
    base_url = os.path.dirname(os.path.abspath(doc_path))
    stylesheets: list[CSS] = []
    if stylesheets_spec:
        for kind, value in stylesheets_spec:
            if kind == "string":
                stylesheets.append(CSS(string=value))
            elif kind == "file":
                stylesheets.append(CSS(filename=value))
            else:
                raise ValueError(f"Unknown stylesheet type: {kind}")

    HTML(string=text, base_url=base_url).write_pdf(
        os.path.abspath(pdf_path), stylesheets=stylesheets
    )


def render_html_to_pdf(
    html_text: str,
    base_url: str,
    pdf_path: str,
    stylesheets_spec: list[tuple[str, str]] | None = None,
) -> None:
    stylesheets: list[CSS] = []
    if stylesheets_spec:
        for kind, value in stylesheets_spec:
            if kind == "string":
                stylesheets.append(CSS(string=value))
            elif kind == "file":
                stylesheets.append(CSS(filename=value))
            else:
                raise ValueError(f"Unknown stylesheet type: {kind}")

    HTML(string=html_text, base_url=base_url).write_pdf(
        os.path.abspath(pdf_path), stylesheets=stylesheets
    )


def detect_encoding_from_bytes(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"

    head = data[:2048].decode("ascii", errors="ignore").lower()

    xml_match = re.search(r"encoding=[\"']([^\"']+)[\"']", head)
    if xml_match:
        return xml_match.group(1)

    meta_charset = re.search(r"<meta[^>]+charset=([a-z0-9_\\-]+)", head)
    if meta_charset:
        return meta_charset.group(1)

    meta_http = re.search(
        r"<meta[^>]+http-equiv=[\"']content-type[\"'][^>]+charset=([a-z0-9_\\-]+)",
        head,
    )
    if meta_http:
        return meta_http.group(1)

    return "utf-8"


def decode_html_bytes(data: bytes) -> str:
    encoding = detect_encoding_from_bytes(data)
    try:
        return data.decode(encoding)
    except (LookupError, UnicodeDecodeError):
        return data.decode("utf-8", errors="replace")


def render_progress(current: int, total: int, prefix: str = "") -> None:
    if total <= 0:
        return
    length = 28
    filled = int(length * current / total)
    bar = "#" * filled + "-" * (length - filled)
    pct = int(100 * current / total)
    msg = f"{prefix} [{bar}] {current}/{total} {pct:3d}%"
    end = "\n" if current >= total else "\r"
    print(msg, end=end, file=sys.stderr, flush=True)


def normalize_rel_path(path: str) -> str:
    return os.path.normpath(path).replace(os.sep, "/")


def is_external_url(url: str) -> bool:
    split = urlsplit(url)
    if split.scheme or split.netloc:
        return True
    if url.startswith("//"):
        return True
    return False


def rewrite_resource_url(url: str, doc_dir: str, root_dir: str) -> str:
    if not url or is_external_url(url):
        return url
    if url.startswith("#"):
        return url

    split = urlsplit(url)
    path = split.path
    if not path:
        return url

    if path.startswith("/"):
        target_abs = os.path.normpath(os.path.join(root_dir, path.lstrip("/")))
    else:
        target_abs = os.path.normpath(os.path.join(doc_dir, path))
    target_rel = os.path.relpath(target_abs, root_dir).replace(os.sep, "/")
    return urlunsplit(("", "", target_rel, split.query, split.fragment))


def rewrite_href_url(
    url: str,
    doc_idx: int,
    doc_dir: str,
    root_dir: str,
    doc_map: dict[str, int],
) -> str:
    if not url or is_external_url(url):
        return url

    split = urlsplit(url)
    if url.startswith("#"):
        frag = split.fragment
        if frag:
            return f"#{DOC_ANCHOR_PREFIX}{doc_idx}-{frag}"
        return f"#{DOC_ANCHOR_PREFIX}{doc_idx}"

    path = split.path
    if not path:
        return url

    if path.startswith("/"):
        target_abs = os.path.normpath(os.path.join(root_dir, path.lstrip("/")))
    else:
        target_abs = os.path.normpath(os.path.join(doc_dir, path))
    target_rel = os.path.relpath(target_abs, root_dir).replace(os.sep, "/")

    if target_rel in doc_map:
        target_idx = doc_map[target_rel]
        frag = split.fragment
        if frag:
            return f"#{DOC_ANCHOR_PREFIX}{target_idx}-{frag}"
        return f"#{DOC_ANCHOR_PREFIX}{target_idx}"

    return rewrite_resource_url(url, doc_dir, root_dir)


def rewrite_css_urls(css_text: str, doc_dir: str, root_dir: str) -> str:
    def repl(match: re.Match[str]) -> str:
        raw = match.group(1).strip().strip("\"'")
        if not raw or is_external_url(raw) or raw.startswith("data:"):
            return match.group(0)
        new_url = rewrite_resource_url(raw, doc_dir, root_dir)
        return f"url('{new_url}')"

    return re.sub(r"url\\(([^)]+)\\)", repl, css_text)


def build_toc_html(
    toc_items: list,
    root_dir: str,
    doc_map: dict[str, int],
    number_map: dict[str, str] | None = None,
) -> str:
    def toc_href_to_anchor(url: str) -> str | None:
        if not url or is_external_url(url):
            return None
        split = urlsplit(url)
        path = split.path
        if not path:
            return None
        if path.startswith("/"):
            target_abs = os.path.normpath(os.path.join(root_dir, path.lstrip("/")))
        else:
            target_abs = os.path.normpath(os.path.join(root_dir, path))
        target_rel = os.path.relpath(target_abs, root_dir).replace(os.sep, "/")
        if target_rel not in doc_map:
            return None
        target_idx = doc_map[target_rel]
        frag = split.fragment
        if frag:
            return f"#{DOC_ANCHOR_PREFIX}{target_idx}-{frag}"
        return f"#{DOC_ANCHOR_PREFIX}{target_idx}"

    def render_items(items: list) -> str:
        parts: list[str] = ["<ul>"]
        for item in items:
            if isinstance(item, epub.Link):
                href = toc_href_to_anchor(item.href) or ""
                title = item.title or ""
                num = ""
                if number_map:
                    path = item.href.split("#")[0] if item.href else ""
                    path = normalize_rel_path(path) if path else ""
                    num = number_map.get(path, "")
                num_html = f"<span class=\"toc-num\">{num}</span> " if num else ""
                if href:
                    parts.append(f"<li><a href=\"{href}\">{num_html}{title}</a></li>")
                else:
                    parts.append(f"<li><span>{num_html}{title}</span></li>")
            elif isinstance(item, epub.Section):
                title = item.title or ""
                href = toc_href_to_anchor(item.href) if item.href else ""
                num = ""
                if number_map and item.href:
                    path = item.href.split("#")[0]
                    path = normalize_rel_path(path) if path else ""
                    num = number_map.get(path, "")
                num_html = f"<span class=\"toc-num\">{num}</span> " if num else ""
                if href:
                    parts.append(f"<li><a href=\"{href}\">{num_html}{title}</a>")
                else:
                    parts.append(f"<li><span>{num_html}{title}</span>")
                if item.subitems:
                    parts.append(render_items(list(item.subitems)))
                parts.append("</li>")
            elif isinstance(item, (list, tuple)):
                parts.append(render_items(list(item)))
        parts.append("</ul>")
        return "".join(parts)

    return f"<div class=\"toc\"><h1>目錄</h1>{render_items(toc_items)}</div>"


def build_combined_html(
    docs: list[epub.EpubHtml],
    root_dir: str,
    show_progress: bool = True,
    toc_override_html: str | None = None,
    number_map: dict[str, str] | None = None,
    keep_summary_layout: bool = True,
) -> str:
    doc_map: dict[str, int] = {}
    for idx, doc in enumerate(docs):
        doc_map[normalize_rel_path(doc.get_name())] = idx

    head_links: list[tuple[str, str | None, str | None]] = []
    head_styles: list[str] = []
    body_classes: set[str] = set()
    sections: list[str] = []

    total = len(docs)
    start = time.time()

    toc_customized = False

    for idx, doc in enumerate(docs, 1):
        doc_idx = idx - 1
        rel_path = doc.get_name()
        doc_path = os.path.join(root_dir, rel_path)
        doc_dir = os.path.dirname(doc_path)

        if not os.path.exists(doc_path):
            os.makedirs(os.path.dirname(doc_path), exist_ok=True)
            with open(doc_path, "wb") as f:
                f.write(doc.get_content())

        with open(doc_path, "rb") as f:
            data = f.read()

        tree = lxml_html.fromstring(data)

        head = tree.find(".//head")
        if head is not None:
            for link in head.findall(".//link"):
                rel = (link.get("rel") or "").lower()
                if "stylesheet" in rel:
                    href = link.get("href")
                    if href:
                        head_links.append(
                            (
                                rewrite_resource_url(href, doc_dir, root_dir),
                                link.get("media"),
                                link.get("type"),
                            )
                        )
            for style in head.findall(".//style"):
                css_text = "".join(style.itertext())
                if css_text.strip():
                    head_styles.append(rewrite_css_urls(css_text, doc_dir, root_dir))

        body = tree.find(".//body")
        body_class = ""
        if body is not None:
            body_class = body.get("class") or ""
            for token in body_class.split():
                body_classes.add(token)

        # Optionally normalize SUMMARY.html (when we rebuild a custom TOC)
        if body is not None and rel_path.lower().endswith("summary.html") and not keep_summary_layout:
            toc_customized = True
            for el in list(body.findall(".//*[@class]")):
                classes = (el.get("class") or "").split()
                if "page1" in classes:
                    parent = el.getparent()
                    if parent is not None:
                        parent.remove(el)
            # Remove empty list items
            for li in list(body.findall(".//li")):
                if (li.text or "").strip():
                    continue
                if len(li) == 0:
                    parent = li.getparent()
                    if parent is not None:
                        parent.remove(li)
                        continue
            for ol in list(body.findall(".//ol")):
                ol.tag = "ul"
                style = ol.get("style") or ""
                style = style.rstrip(";") + "; list-style: none; padding-left: 0; margin-left: 0;"
                ol.set("style", style)
            for li in list(body.findall(".//li")):
                style = li.get("style") or ""
                style = style.rstrip(";") + "; list-style: none;"
                li.set("style", style)
            # Ensure every TOC line is a link by wrapping non-linked items
            lis = list(body.findall(".//li"))
            li_hrefs: list[str | None] = []
            for li in lis:
                a = li.find(".//a[@href]")
                li_hrefs.append(a.get("href") if a is not None else None)

            next_href: str | None = None
            for i in range(len(lis) - 1, -1, -1):
                if li_hrefs[i]:
                    next_href = li_hrefs[i]
                elif next_href:
                    li_hrefs[i] = next_href

            for li, href in zip(lis, li_hrefs):
                if not href:
                    continue
                a = li.find(".//a[@href]")
                if a is None:
                    new_a = etree.Element("a")
                    new_a.set("href", href)
                    if li.text:
                        new_a.text = li.text
                        li.text = None
                    for child in list(li):
                        li.remove(child)
                        new_a.append(child)
                    li.append(new_a)

        # Remove duplicate headings in each document (same text, adjacent)
        if body is not None:
            def is_hidden_heading(el: etree.Element) -> bool:
                classes = (el.get("class") or "").split()
                if "book-chapter" in classes:
                    return True
                style = (el.get("style") or "").replace(" ", "").lower()
                if "display:none" in style:
                    return True
                return False

            for parent in body.iter():
                children = list(parent)
                if len(children) < 2:
                    continue
                i = 1
                while i < len(children):
                    prev = children[i - 1]
                    curr = children[i]
                    if (
                        prev.tag in {"h1", "h2", "h3", "h4", "h5", "h6"}
                        and curr.tag in {"h1", "h2", "h3", "h4", "h5", "h6"}
                    ):
                        prev_text = "".join(prev.itertext()).strip()
                        curr_text = "".join(curr.itertext()).strip()
                        if prev_text and prev_text == curr_text:
                            prev_hidden = is_hidden_heading(prev)
                            curr_hidden = is_hidden_heading(curr)
                            if prev_hidden and not curr_hidden:
                                parent.remove(prev)
                                children.pop(i - 1)
                                i = max(i - 1, 1)
                                continue
                            if curr_hidden and not prev_hidden:
                                parent.remove(curr)
                                children.pop(i)
                                continue
                            prev_id = prev.get("id")
                            curr_id = curr.get("id")
                            # Prefer to keep heading with id
                            if curr_id and not prev_id:
                                parent.remove(prev)
                                children.pop(i - 1)
                                i = max(i - 1, 1)
                                continue
                            if prev_id and not curr_id:
                                parent.remove(curr)
                                children.pop(i)
                                continue
                            # Default: remove the second duplicate
                            parent.remove(curr)
                            children.pop(i)
                            continue
                    i += 1

            # De-duplicate the first few headings in a chapter (common in EPUB exports)
            heading_tags = {"h1", "h2", "h3", "h4", "h5", "h6"}
            headings = []
            for el in body.iter():
                if el.tag in heading_tags:
                    text = " ".join("".join(el.itertext()).split())
                    if text:
                        headings.append((el, text))
                if len(headings) >= 4:
                    break
            to_remove = set()
            seen = {}
            for el, text in headings:
                if text in seen:
                    prev = seen[text]
                    prev_hidden = is_hidden_heading(prev)
                    curr_hidden = is_hidden_heading(el)
                    if prev_hidden and not curr_hidden:
                        to_remove.add(prev)
                        seen[text] = el
                    elif curr_hidden and not prev_hidden:
                        to_remove.add(el)
                    else:
                        prev_id = prev.get("id")
                        curr_id = el.get("id")
                        if curr_id and not prev_id:
                            to_remove.add(prev)
                            seen[text] = el
                        else:
                            to_remove.add(el)
                else:
                    seen[text] = el
            for el in to_remove:
                parent = el.getparent()
                if parent is not None:
                    parent.remove(el)

            # Inject chapter number into the first visible heading if available
            if number_map:
                key = normalize_rel_path(rel_path)
                chapter_num = number_map.get(key, "")
                if chapter_num:
                    for el in body.iter():
                        if el.tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                            if is_hidden_heading(el):
                                continue
                            existing = " ".join("".join(el.itertext()).split())
                            if existing.startswith(chapter_num):
                                break
                            span = etree.Element("span")
                            span.set("class", "chapter-num")
                            span.text = f"{chapter_num} "
                            if el.text:
                                span.tail = el.text
                                el.text = ""
                            el.insert(0, span)
                            break

        # Rewrite ids and urls inside body
        if body is not None:
            added_ids: set[str] = set()

            def ensure_anchor_before(element: etree.Element, anchor_id: str) -> None:
                if anchor_id in added_ids:
                    return
                added_ids.add(anchor_id)
                anchor = etree.Element("a")
                anchor.set("id", anchor_id)
                parent = element.getparent()
                if parent is None:
                    # Fallback: prepend to body
                    body.insert(0, anchor)
                else:
                    element.addprevious(anchor)

            for el in body.iter():
                el_id = el.get("id")
                if el_id:
                    ensure_anchor_before(el, f"{DOC_ANCHOR_PREFIX}{doc_idx}-{el_id}")
                if el.tag == "a":
                    name = el.get("name")
                    if name:
                        ensure_anchor_before(el, f"{DOC_ANCHOR_PREFIX}{doc_idx}-{name}")

                for attr in list(el.attrib):
                    if attr in {"href", "src", "poster"} or attr.endswith("}href"):
                        val = el.get(attr)
                        if not val:
                            continue
                        if attr == "href":
                            new_val = rewrite_href_url(
                                val,
                                doc_idx,
                                doc_dir,
                                root_dir,
                                doc_map,
                            )
                        else:
                            new_val = rewrite_resource_url(val, doc_dir, root_dir)
                        el.set(attr, new_val)

                if el.tag == "img":
                    # Remove explicit sizing to allow CSS to control image width
                    if "width" in el.attrib:
                        del el.attrib["width"]
                    if "height" in el.attrib:
                        del el.attrib["height"]
                    style = el.get("style") or ""
                    if "width" not in style:
                        style = style.rstrip(";") + "; width: 100%; height: auto;"
                        el.set("style", style)

        body_inner_parts: list[str] = []
        if body is not None:
            if rel_path.lower().endswith("summary.html") and toc_override_html:
                body_inner_parts.append(toc_override_html)
            else:
                if body.text and body.text.strip():
                    body_inner_parts.append(body.text)
                for child in body:
                    body_inner_parts.append(
                        etree.tostring(child, encoding="unicode", method="html")
                    )

        classes = "doc"
        if rel_path.lower().endswith("summary.html"):
            classes += " toc-page"
        if body_class:
            classes += f" {body_class}"
        section = (
            f"<section id=\"{DOC_ANCHOR_PREFIX}{doc_idx}\" class=\"{classes}\">"
            f"<a id=\"{DOC_ANCHOR_PREFIX}{doc_idx}\"></a>"
            + "".join(body_inner_parts)
            + "</section>"
        )
        sections.append(section)

        if show_progress:
            render_progress(idx, total, prefix="Prep")

    if show_progress:
        elapsed = time.time() - start
        print(f"Prepared {total} chapters in {elapsed:.1f}s", file=sys.stderr)

    # Deduplicate links while preserving order
    seen = set()
    unique_links: list[tuple[str, str | None, str | None]] = []
    for href, media, mime in head_links:
        key = (href, media, mime)
        if key not in seen:
            seen.add(key)
            unique_links.append((href, media, mime))

    head_parts: list[str] = ["<meta charset=\"utf-8\">"]
    for href, media, mime in unique_links:
        attrs = [f"rel=\"stylesheet\"", f"href=\"{href}\""]
        if media:
            attrs.append(f"media=\"{media}\"")
        if mime:
            attrs.append(f"type=\"{mime}\"")
        head_parts.append(f"<link {' '.join(attrs)}>")
    for css in head_styles:
        head_parts.append(f"<style>{css}</style>")
    if toc_customized:
        head_parts.append(
            "<style>"
            ".toc-page ol, .toc-page ul { list-style: none !important; padding-left: 0 !important; margin-left: 0 !important; }"
            ".toc-page li { list-style: none !important; }"
            ".toc-page li::marker { content: '' !important; }"
            ".toc-page .page1 { display: none !important; }"
            ".toc-page a { display: block; text-decoration: none; color: inherit; }"
            ".toc-page .toc-num { display: inline-block; min-width: 3em; color: #666; }"
            ".doc .chapter-num { display: inline-block; min-width: 3em; color: #666; }"
            ".doc img { width: 100% !important; height: auto !important; }"
            ".doc svg { max-width: 100% !important; height: auto !important; }"
            "</style>"
        )
    else:
        head_parts.append(
            "<style>"
            ".toc-page ol, .toc-page ul { list-style: none !important; padding-left: 0 !important; margin-left: 0 !important; }"
            ".toc-page li { list-style: none !important; }"
            ".toc-page li::marker { content: '' !important; }"
            ".doc img { width: 100% !important; height: auto !important; }"
            ".doc svg { max-width: 100% !important; height: auto !important; }"
            ".toc-page .toc-num { display: inline-block; min-width: 3em; color: #666; }"
            ".doc .chapter-num { display: inline-block; min-width: 3em; color: #666; }"
            "</style>"
        )

    body_class_attr = " ".join(sorted(body_classes)) if body_classes else ""
    body_attr = f" class=\"{body_class_attr}\"" if body_class_attr else ""

    html = (
        "<!DOCTYPE html><html><head>"
        + "".join(head_parts)
        + "</head><body"
        + body_attr
        + ">"
        + "".join(sections)
        + "</body></html>"
    )
    return html


def extract_toc_numbers(summary_bytes: bytes, root_dir: str) -> dict[str, str]:
    """Extract chapter numbers from SUMMARY.html (e.g., <span class=\"page1\">1.2</span>)."""
    mapping: dict[str, str] = {}
    try:
        tree = lxml_html.fromstring(summary_bytes)
    except Exception:
        return mapping

    for li in tree.findall(".//li"):
        a = li.find(".//a[@href]")
        if a is None:
            continue
        href = a.get("href") or ""
        if not href:
            continue
        span = None
        for cand in li.findall(".//span"):
            classes = (cand.get("class") or "").split()
            if "page1" in classes or "page" in classes:
                span = cand
                break
        if span is None:
            continue
        num = " ".join("".join(span.itertext()).split())
        if not num:
            continue
        path = href.split("#")[0]
        if not path:
            continue
        mapping[normalize_rel_path(path)] = num

    return mapping


def merge_pdfs(pdf_paths: list[str], output_pdf: str) -> None:
    """Merge multiple PDFs into a single file."""
    if not pdf_paths:
        raise RuntimeError("No PDF parts were created.")
    if len(pdf_paths) == 1:
        os.makedirs(os.path.dirname(output_pdf) or ".", exist_ok=True)
        shutil.copyfile(pdf_paths[0], output_pdf)
        return

    writer = PdfWriter()
    for path in pdf_paths:
        reader = PdfReader(path)
        for page in reader.pages:
            writer.add_page(page)
    os.makedirs(os.path.dirname(output_pdf) or ".", exist_ok=True)
    with open(output_pdf, "wb") as f:
        writer.write(f)


def make_links_explicit(pdf_path: str) -> None:
    """Convert named GoTo destinations into explicit page destinations for better viewer support."""
    reader = PdfReader(pdf_path)
    writer = PdfWriter()

    # Copy pages first to get writer page references
    for page in reader.pages:
        writer.add_page(page)

    # Map reader page ids to indices for lookup
    page_id_to_index: dict[int, int] = {}
    content_id_to_index: dict[int, int] = {}
    for i, page in enumerate(reader.pages):
        ref = getattr(page, "indirect_reference", None)
        if ref is not None:
            page_id_to_index[ref.idnum] = i
        cont = page.get("/Contents")
        if cont is not None:
            content_id_to_index[cont.idnum] = i

    # Build name -> destination array map using writer pages
    dest_map: dict[str, ArrayObject] = {}
    for name, dest in reader.named_destinations.items():
        page = dest.page
        idx = None
        ref = getattr(page, "indirect_reference", None)
        if ref is not None:
            idx = page_id_to_index.get(ref.idnum)
        if idx is None:
            cont = page.get("/Contents") if hasattr(page, "get") else None
            if cont is not None:
                idx = content_id_to_index.get(cont.idnum)
        if idx is None or idx >= len(reader.pages):
            continue

        writer_page = writer.pages[idx]
        arr = ArrayObject([writer_page.indirect_reference, NameObject("/XYZ")])
        arr.append(FloatObject(dest.left) if dest.left is not None else NullObject())
        arr.append(FloatObject(dest.top) if dest.top is not None else NullObject())
        arr.append(FloatObject(dest.zoom) if dest.zoom is not None else NullObject())
        dest_map[name] = arr

    # Rewrite annotations on writer pages
    def dest_key(obj: object) -> str | None:
        if isinstance(obj, str):
            return obj.lstrip("/")
        if isinstance(obj, NameObject):
            return str(obj).lstrip("/")
        return None

    for page in writer.pages:
        annots = page.get("/Annots")
        if annots:
            for annot_ref in annots:
                annot = annot_ref.get_object()
                if annot.get("/Subtype") != "/Link":
                    continue
                if "/A" in annot:
                    action = annot["/A"]
                    if action.get("/S") == "/GoTo":
                        dest = action.get("/D")
                        key = dest_key(dest)
                        if key and key in dest_map:
                            action[NameObject("/D")] = dest_map[key]
                if "/Dest" in annot:
                    dest = annot["/Dest"]
                    key = dest_key(dest)
                    if key and key in dest_map:
                        annot[NameObject("/Dest")] = dest_map[key]

    with open(pdf_path, "wb") as f:
        writer.write(f)


def convert_epub_to_pdf(
    epub_path: str,
    output_pdf: str,
    keep_temp: bool = False,
    font_dirs: list[str] | None = None,
    font_files: list[str] | None = None,
    font_families: list[str] | None = None,
    force_fonts: bool = False,
    extra_css: list[str] | None = None,
    use_epub_fonts: bool = True,
    use_system_fonts: bool = True,
    workers: int = 0,
    show_progress: bool = True,
    split_render: bool = False,
) -> None:
    if not os.path.isfile(epub_path):
        raise FileNotFoundError(f"EPUB not found: {epub_path}")

    tmp_dir = tempfile.mkdtemp(prefix="epub_to_pdf_")
    try:
        book = epub.read_epub(epub_path)
        extract_epub_items(book, tmp_dir)

        docs = iter_spine_documents(book)
        if not docs:
            raise RuntimeError("No document items found in EPUB spine.")

        stylesheets_spec: list[tuple[str, str]] = []
        epub_fonts = collect_epub_font_files(tmp_dir) if use_epub_fonts else []
        system_fonts: list[Path] = []
        if use_system_fonts and not (font_dirs or font_files):
            system_fonts = collect_system_cjk_fonts()

        font_css = build_font_css(
            font_dirs or [],
            font_files or [],
            epub_fonts,
            system_fonts,
            font_families or [],
            force_fonts,
        )
        if font_css:
            stylesheets_spec.append(("string", font_css))
        elif not (font_dirs or font_files or font_families):
            print(
                "Warning: No embedded fonts specified or found. "
                "If CJK/Unicode text is missing, install fonts or use --font-dir/--font-file.",
                file=sys.stderr,
            )
        for css_path in extra_css or []:
            css_file = Path(css_path).expanduser().resolve()
            if not css_file.exists():
                raise FileNotFoundError(f"CSS file not found: {css_path}")
            stylesheets_spec.append(("file", str(css_file)))
        if extra_css:
            for css_path in extra_css:
                css_file = Path(css_path).expanduser().resolve()
                if not css_file.exists():
                    raise FileNotFoundError(f"CSS file not found: {css_path}")
                stylesheets.append(CSS(filename=str(css_file)))

        if not split_render:
            doc_map = {normalize_rel_path(doc.get_name()): i for i, doc in enumerate(docs)}
            # Extract chapter numbers from SUMMARY.html if present
            number_map: dict[str, str] = {}
            summary_path = None
            for item in book.get_items():
                if item.get_type() == ebooklib.ITEM_DOCUMENT and item.get_name().lower().endswith(
                    "summary.html"
                ):
                    summary_path = os.path.join(tmp_dir, item.get_name())
                    break
            if summary_path and os.path.exists(summary_path):
                with open(summary_path, "rb") as f:
                    number_map = extract_toc_numbers(f.read(), tmp_dir)

            # Use SUMMARY.html as the TOC to keep original layout, unless it's missing
            toc_html = None
            keep_summary_layout = True
            if not summary_path or not os.path.exists(summary_path):
                keep_summary_layout = False
                toc_html = (
                    build_toc_html(list(book.toc), tmp_dir, doc_map, number_map)
                    if book.toc
                    else None
                )
            combined_html = build_combined_html(
                docs,
                tmp_dir,
                show_progress=show_progress,
                toc_override_html=toc_html,
                number_map=number_map,
                keep_summary_layout=keep_summary_layout,
            )
            render_html_to_pdf(combined_html, tmp_dir, output_pdf, stylesheets_spec)
        else:
            part_paths: list[str] = []
            jobs: list[tuple[str, str]] = []
            for idx, doc in enumerate(docs):
                rel_path = doc.get_name()
                doc_path = os.path.join(tmp_dir, rel_path)

                # Ensure the document file exists on disk.
                if not os.path.exists(doc_path):
                    os.makedirs(os.path.dirname(doc_path), exist_ok=True)
                    with open(doc_path, "wb") as f:
                        f.write(doc.get_content())

                part_pdf = os.path.join(tmp_dir, f"part_{idx:04d}.pdf")
                part_paths.append(part_pdf)
                jobs.append((doc_path, part_pdf))

            total = len(jobs)
            start = time.time()
            if workers <= 0:
                workers = min(4, os.cpu_count() or 1)
            workers = max(1, min(workers, total))

            if workers == 1:
                for i, (doc_path, part_pdf) in enumerate(jobs, 1):
                    render_doc_to_pdf(
                        doc_path, part_pdf, stylesheets_spec=stylesheets_spec
                    )
                    if show_progress:
                        render_progress(i, total, prefix="Render")
            else:
                with ProcessPoolExecutor(max_workers=workers) as executor:
                    futures = [
                        executor.submit(
                            render_doc_to_pdf,
                            doc_path,
                            part_pdf,
                            stylesheets_spec,
                        )
                        for doc_path, part_pdf in jobs
                    ]
                    for i, fut in enumerate(as_completed(futures), 1):
                        fut.result()
                        if show_progress:
                            render_progress(i, total, prefix=f"Render[{workers}]")

            if show_progress:
                elapsed = time.time() - start
                print(f"Rendered {total} parts in {elapsed:.1f}s", file=sys.stderr)

            merge_pdfs(part_paths, output_pdf)

        # Make internal links more robust across PDF viewers
        make_links_explicit(output_pdf)
    finally:
        if keep_temp:
            print(f"Temp files kept at: {tmp_dir}")
        else:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Convert EPUB to PDF.")
    parser.add_argument("epub_path", help="Path to input .epub file")
    parser.add_argument(
        "output_pdf",
        nargs="?",
        help="Path to output .pdf file (default: same name as input)",
    )
    parser.add_argument(
        "--font-dir",
        action="append",
        default=[],
        help="Directory with fonts to embed (can be repeated)",
    )
    parser.add_argument(
        "--font-file",
        action="append",
        default=[],
        help="Font file(s) to embed directly (can be repeated)",
    )
    parser.add_argument(
        "--font-family",
        action="append",
        default=[],
        help="Font family names to prefer (can be repeated)",
    )
    parser.add_argument(
        "--force-fonts",
        action="store_true",
        help="Force the font list with !important (overrides EPUB CSS)",
    )
    parser.add_argument(
        "--extra-css",
        action="append",
        default=[],
        help="Extra CSS file(s) to apply (can be repeated)",
    )
    parser.add_argument(
        "--no-epub-fonts",
        action="store_true",
        help="Do not embed fonts bundled inside the EPUB",
    )
    parser.add_argument(
        "--no-system-fonts",
        action="store_true",
        help="Do not auto-embed system CJK fonts",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=0,
        help="Number of worker processes for rendering (default: auto)",
    )
    parser.add_argument(
        "--split-render",
        action="store_true",
        help="Render each chapter separately (faster, but internal links may break)",
    )
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="Disable progress output",
    )
    parser.add_argument(
        "--keep-temp",
        action="store_true",
        help="Keep temporary files for debugging",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    epub_path = args.epub_path
    font_families: list[str] = []
    for entry in args.font_family:
        font_families.extend([part.strip() for part in entry.split(",") if part.strip()])

    if args.output_pdf:
        output_pdf = args.output_pdf
    else:
        base, _ = os.path.splitext(epub_path)
        output_pdf = base + ".pdf"

    try:
        convert_epub_to_pdf(
            epub_path,
            output_pdf,
            keep_temp=args.keep_temp,
            font_dirs=args.font_dir,
            font_files=args.font_file,
            font_families=font_families,
            force_fonts=args.force_fonts,
            extra_css=args.extra_css,
            use_epub_fonts=not args.no_epub_fonts,
            use_system_fonts=not args.no_system_fonts,
            workers=args.workers,
            show_progress=not args.no_progress,
            split_render=args.split_render,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"Saved: {output_pdf}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
