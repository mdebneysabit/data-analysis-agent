"""Text documents: read .txt/.md/.docx (and .pdf when pypdf is installed) into short, citable passages.

A document becomes a list of passages of up to ~900 characters, each with an id (p1, p2 ...), the
heading it sits under and, for PDFs, the page. Passages are what search returns and what an answer
quotes; the quote is checked against the passage text, so a citation can't be made up.

Word files are read straight from their XML with defusedxml (no macros, no external entities), and the
unpacked size is capped against zip bombs.
"""
from __future__ import annotations

import re
import zipfile
from pathlib import Path

from defusedxml import ElementTree

from .parse import DOCUMENT_KINDS, IngestError  # noqa: F401  (DOCUMENT_KINDS re-exported)
MAX_PASSAGE = 900
MAX_PASSAGES = 6000            # ~5 MB of text per document
MAX_DOCX_XML = 50 * 2**20      # unpacked word/document.xml
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def pdf_supported() -> bool:
    try:
        import pypdf  # noqa: F401
        return True
    except ImportError:
        return False


def _blocks_text(raw: bytes) -> list[tuple[str, str]]:
    """(kind, text) blocks from plain text or Markdown: '#' lines are headings, blank lines end paragraphs."""
    text = None
    for enc in ("utf-8-sig", "utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise IngestError("Could not read the text encoding of this file.")
    blocks, para = [], []
    for line in text.replace("\r\n", "\n").split("\n"):
        m = re.match(r"^\s{0,3}(#{1,6})\s+(.*)$", line)
        if m or not line.strip():
            if para:
                blocks.append(("p", " ".join(para)))
                para = []
            if m:
                blocks.append(("h", m.group(2).strip()))
        elif re.match(r"^\s*([-*•]|\d+[.)])\s+", line) and para:
            blocks.append(("p", " ".join(para)))   # list items stay separate lines
            para = [line.strip()]
        else:
            para.append(line.strip())
    if para:
        blocks.append(("p", " ".join(para)))
    return blocks


def _blocks_docx(path: Path) -> list[tuple[str, str]]:
    try:
        with zipfile.ZipFile(path) as z:
            info = z.getinfo("word/document.xml")
            if info.file_size > MAX_DOCX_XML:
                raise IngestError("This Word file is too large once unpacked.")
            xml = z.read(info)
    except (zipfile.BadZipFile, KeyError):
        raise IngestError("This .docx file is not a valid Word document.")
    root = ElementTree.fromstring(xml)
    body = root.find(f"{W}body")
    blocks: list[tuple[str, str]] = []
    for el in list(body) if body is not None else []:
        if el.tag == f"{W}p":
            text = "".join(t.text or "" for t in el.iter(f"{W}t")).strip()
            if not text:
                continue
            style = el.find(f"{W}pPr/{W}pStyle")
            sval = (style.get(f"{W}val") or "") if style is not None else ""
            blocks.append(("h" if re.match(r"(?i)(heading|title)", sval) else "p", text))
        elif el.tag == f"{W}tbl":
            for row in el.iter(f"{W}tr"):
                cells = ["".join(t.text or "" for t in c.iter(f"{W}t")).strip() for c in row.iter(f"{W}tc")]
                if any(cells):
                    blocks.append(("p", " | ".join(cells)))
    return blocks


def _blocks_pdf(path: Path) -> list[tuple[str, str, int]]:
    import pypdf
    try:
        reader = pypdf.PdfReader(str(path))
        if reader.is_encrypted:
            raise IngestError("This PDF is password-protected. Remove the password and upload again.")
        out = []
        for n, page in enumerate(reader.pages, start=1):
            for para in re.split(r"\n\s*\n", page.extract_text() or ""):
                if para.strip():
                    out.append(("p", " ".join(para.split()), n))
        if not out:
            raise IngestError("No text found in this PDF. It may be a scan; scanned PDFs need OCR (not yet supported).")
        return out
    except IngestError:
        raise
    except Exception as e:
        raise IngestError(f"Could not read this PDF ({type(e).__name__}).")


def read_document(path: Path, kind: str) -> list[dict]:
    """Return passages: [{id, heading, page, text}]."""
    if kind == "text":
        blocks = [(k, t, None) for k, t in _blocks_text(path.read_bytes())]
    elif kind == "docx":
        blocks = [(k, t, None) for k, t in _blocks_docx(path)]
    elif kind == "pdf":
        if not pdf_supported():
            raise IngestError("Reading PDF files needs the pypdf package, which is not installed yet. "
                              "Save the document as .docx or .txt, or ask your administrator to install pypdf.")
        blocks = _blocks_pdf(path)
    else:
        raise IngestError(f"Unknown document kind {kind}.")

    passages: list[dict] = []
    heading, page, buf = "", None, []

    def flush():
        nonlocal buf
        if buf:
            passages.append({"id": f"p{len(passages) + 1}", "heading": heading, "page": page, "text": "\n".join(buf)})
            buf = []

    for kind_, text, pg in blocks:
        if pg != page:
            flush()
            page = pg
        if kind_ == "h":
            flush()
            heading = text[:200]
            continue
        while len(text) > MAX_PASSAGE:             # split very long paragraphs at a sentence end
            cut = max(text.rfind(". ", 0, MAX_PASSAGE), text.rfind("; ", 0, MAX_PASSAGE))
            cut = cut + 1 if cut > MAX_PASSAGE // 3 else MAX_PASSAGE
            flush()
            buf = [text[:cut].strip()]
            flush()
            text = text[cut:].strip()
        if sum(len(b) for b in buf) + len(text) > MAX_PASSAGE:
            flush()
        buf.append(text)
        if len(passages) > MAX_PASSAGES:
            raise IngestError("This document is too long (over about 5 MB of text).")
    flush()
    if not passages:
        raise IngestError("No readable text found in this document.")
    return passages


# ---- search ------------------------------------------------------------------------------------
STOP = set("""a an the and or of to in on for with by at from is are was were be been it this that these those as
what which who whom when where why how do does did can could should would will shall may might our we you your
their they them its about into than then there here not no yes any all some me my i""".split())


SUFFIXES = ("ing", "ance", "ence", "ment", "er", "ed")


def stem(word: str) -> str:
    """A very light stemmer, so "blockers", "blocked" and "blocker" all match "block"."""
    if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-3] + "y" if word.endswith("ies") else word[:-1]
    for suf in SUFFIXES:
        if word.endswith(suf) and len(word) - len(suf) >= 3:
            return word[: -len(suf)]
    return word


def tokens(text: str) -> list[str]:
    return [stem(t) for t in re.findall(r"\w+", text.lower()) if t not in STOP and len(t) > 1]


def normalise(text: str) -> str:
    """For quote checks: lower case, straight quotes, single spaces."""
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return " ".join(text.lower().split())
