from __future__ import annotations

import io
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

import pymupdf  # pymupdf
from docx import Document as DocxDocument
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table
from docx.text.paragraph import Paragraph

from app.exceptions import EmptyDocumentError, UnsupportedFileTypeError

BlockType = Literal["heading", "paragraph", "table"]

_PAGE_NUM_RE = re.compile(
    r"^\s*(?:page\s*)?\d+(?:\s*(?:/|of)\s*\d+)?\s*$",
    re.IGNORECASE,
)
_NUMBERED_HEADING_RE = re.compile(r"^(?:\d+(?:\.\d+)*\.?|section\s+\d+|chapter\s+\d+)\s+\S", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


@dataclass(slots=True)
class ParsedBlock:
    block_type: BlockType
    content: str


@dataclass(slots=True)
class ParsedDocument:
    suggested_title: str | None
    blocks: list[ParsedBlock]


class DocumentParser(Protocol):
    def parse(self, data: bytes, filename: str, max_words: int = 350) -> ParsedDocument: ...


# --- Shared Normalization Helpers ---


def _rejoin_wrapped_lines(lines: list[str]) -> str:
    """Rejoins PDF/text hard line wraps while fixing hyphenated word breaks."""
    merged = ""
    for raw in lines:
        line = " ".join(raw.split())
        if not line:
            continue
        if not merged:
            merged = line
        elif merged.endswith("-") and len(merged) >= 2 and merged[-2].isalpha() and line[0].islower():
            merged = merged[:-1] + line
        else:
            merged = f"{merged} {line}"
    return merged.strip()


def _split_paragraph(text: str, max_words: int) -> list[str]:
    """Splits oversized paragraphs on sentence boundaries so every cell fits within 512 tokens."""
    words = text.split()
    if len(words) <= max_words:
        return [text]

    sentences = _SENTENCE_SPLIT_RE.split(text)
    chunks: list[str] = []
    current: list[str] = []
    current_words = 0

    for sent in sentences:
        sent_words = sent.split()
        if not sent_words:
            continue

        # Fallback if a single run-on sentence exceeds max_words
        if len(sent_words) > max_words:
            if current:
                chunks.append(" ".join(current))
                current, current_words = [], 0
            for i in range(0, len(sent_words), max_words):
                chunks.append(" ".join(sent_words[i : i + max_words]))
            continue

        if current and current_words + len(sent_words) > max_words:
            chunks.append(" ".join(current))
            current = [sent]
            current_words = len(sent_words)
        else:
            current.append(sent)
            current_words += len(sent_words)

    if current:
        chunks.append(" ".join(current))
    return chunks


def _rows_to_markdown_table(rows: list[list[str | None]]) -> str | None:
    """Serializes a 2D table grid into a clean Markdown pipe table."""
    cleaned: list[list[str]] = []
    for row in rows:
        cells = [" ".join((cell or "").split()).replace("|", "\\|") for cell in row]
        if any(cells):
            cleaned.append(cells)

    if len(cleaned) < 2:
        return None

    col_count = max(len(r) for r in cleaned)
    if col_count < 2:
        return None

    padded = [r + [""] * (col_count - len(r)) for r in cleaned]
    header = "| " + " | ".join(padded[0]) + " |"
    divider = "| " + " | ".join(["---"] * col_count) + " |"
    body = ["| " + " | ".join(r) + " |" for r in padded[1:]]
    return "\n".join([header, divider, *body])


def _pick_suggested_title(blocks: list[ParsedBlock], metadata_title: str | None) -> str | None:
    for b in blocks:
        if b.block_type == "heading":
            clean = re.sub(r"^#{1,6}\s+", "", b.content).strip()
            if 1 <= len(clean) <= 120:
                return clean
    if metadata_title and metadata_title.strip():
        return metadata_title.strip()[:120]
    return None


def _box_inside_any(bbox: tuple[float, float, float, float], table_boxes: list[tuple[float, float, float, float]]) -> bool:
    cx = (bbox[0] + bbox[2]) / 2.0
    cy = (bbox[1] + bbox[3]) / 2.0
    for tx0, ty0, tx1, ty1 in table_boxes:
        if tx0 - 2 <= cx <= tx1 + 2 and ty0 - 2 <= cy <= ty1 + 2:
            return True
    return False


# --- Format Parsers ---


class PDFParser:
    def parse(self, data: bytes, filename: str, max_words: int = 350) -> ParsedDocument:
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            metadata_title = (doc.metadata or {}).get("title")
            page_count = len(doc)

            # Pass 1: estimate body font size and detect running headers/footers (3+ pages)
            size_weights: Counter[float] = Counter()
            edge_line_counts: Counter[str] = Counter()
            page_dicts: list[dict] = []

            for page in doc:
                pdict = page.get_text("dict")
                page_dicts.append(pdict)

                page_lines: list[tuple[float, str]] = []
                for blk in pdict.get("blocks", []):
                    if blk.get("type") != 0:
                        continue
                    for line in blk.get("lines", []):
                        spans = line.get("spans", [])
                        text = "".join(s.get("text", "") for s in spans).strip()
                        if not text:
                            continue
                        page_lines.append((line["bbox"][1], text))
                        for s in spans:
                            stext = s.get("text", "").strip()
                            if stext:
                                size_weights[round(float(s.get("size", 11.0)), 1)] += len(stext)

                if page_count >= 3 and page_lines:
                    page_lines.sort(key=lambda item: item[0])
                    candidates = {t for _, t in page_lines[:2] + page_lines[-2:]}
                    for cand in candidates:
                        edge_line_counts[cand] += 1

            body_size = size_weights.most_common(1)[0][0] if size_weights else 11.0
            repeated_edges = {
                text for text, count in edge_line_counts.items() if count >= 3
            }

            # Pass 2: extract tables + headings + paragraphs in vertical reading order
            blocks: list[ParsedBlock] = []
            for page, pdict in zip(doc, page_dicts):
                page_items: list[tuple[float, float, ParsedBlock]] = []
                table_boxes: list[tuple[float, float, float, float]] = []

                try:
                    finder = page.find_tables()
                    for tbl in finder.tables:
                        md_table = _rows_to_markdown_table(tbl.extract())
                        if md_table:
                            table_boxes.append(tbl.bbox)
                            page_items.append(
                                (tbl.bbox[1], tbl.bbox[0], ParsedBlock("table", md_table))
                            )
                except Exception:
                    # Gracefully continue with text extraction if table detection fails on a page
                    pass

                for blk in pdict.get("blocks", []):
                    if blk.get("type") != 0:
                        continue
                    bbox = tuple(blk["bbox"])
                    if _box_inside_any(bbox, table_boxes):
                        continue

                    raw_lines: list[str] = []
                    max_size = 0.0
                    bold_chars = 0
                    total_chars = 0

                    for line in blk.get("lines", []):
                        spans = line.get("spans", [])
                        line_text = "".join(s.get("text", "") for s in spans).strip()
                        if not line_text:
                            continue
                        if line_text in repeated_edges or _PAGE_NUM_RE.match(line_text):
                            continue
                        raw_lines.append(line_text)
                        for s in spans:
                            stext = s.get("text", "").strip()
                            if not stext:
                                continue
                            sz = float(s.get("size", body_size))
                            max_size = max(max_size, sz)
                            total_chars += len(stext)
                            if int(s.get("flags", 0)) & 16:  # PyMuPDF bold bit
                                bold_chars += len(stext)

                    text = _rejoin_wrapped_lines(raw_lines)
                    if not text:
                        continue

                    words = text.split()
                    is_bold = total_chars > 0 and (bold_chars / total_chars) >= 0.7
                    is_heading = (
                        len(words) <= 20
                        and len(text) <= 180
                        and (
                            max_size >= body_size * 1.15
                            or (
                                is_bold
                                and max_size >= body_size * 0.98
                                and (not text.endswith(".") or bool(_NUMBERED_HEADING_RE.match(text)))
                            )
                        )
                    )

                    if is_heading:
                        if max_size >= body_size * 1.45:
                            prefix = "# "
                        elif max_size >= body_size * 1.15:
                            prefix = "## "
                        else:
                            prefix = "### "
                        page_items.append((bbox[1], bbox[0], ParsedBlock("heading", f"{prefix}{text}")))
                    else:
                        for idx, piece in enumerate(_split_paragraph(text, max_words)):
                            page_items.append((bbox[1] + idx * 0.001, bbox[0], ParsedBlock("paragraph", piece)))

                page_items.sort(key=lambda item: (item[0], item[1]))
                blocks.extend(item[2] for item in page_items)

        return ParsedDocument(
            suggested_title=_pick_suggested_title(blocks, metadata_title),
            blocks=blocks,
        )


class DocxParser:
    def parse(self, data: bytes, filename: str, max_words: int = 350) -> ParsedDocument:
        doc = DocxDocument(io.BytesIO(data))
        metadata_title = doc.core_properties.title if doc.core_properties else None
        blocks: list[ParsedBlock] = []

        # Walk XML children directly to preserve exact interleaving of paragraphs & tables
        for child in doc.element.body.iterchildren():
            if isinstance(child, CT_P):
                para = Paragraph(child, doc)
                text = " ".join(para.text.split())
                if not text:
                    continue
                style_name = (para.style.name or "").lower() if para.style else ""
                if style_name.startswith("heading") or style_name in {"title", "subtitle"}:
                    if style_name == "title" or style_name.startswith("heading 1"):
                        prefix = "# "
                    elif style_name == "subtitle" or style_name.startswith("heading 2"):
                        prefix = "## "
                    else:
                        prefix = "### "
                    blocks.append(ParsedBlock("heading", f"{prefix}{text}"))
                else:
                    for piece in _split_paragraph(text, max_words):
                        blocks.append(ParsedBlock("paragraph", piece))

            elif isinstance(child, CT_Tbl):
                tbl = Table(child, doc)
                grid = [[cell.text for cell in row.cells] for row in tbl.rows]
                md_table = _rows_to_markdown_table(grid)
                if md_table:
                    blocks.append(ParsedBlock("table", md_table))

        return ParsedDocument(
            suggested_title=_pick_suggested_title(blocks, metadata_title),
            blocks=blocks,
        )


class MarkdownParser:
    def parse(self, data: bytes, filename: str, max_words: int = 350) -> ParsedDocument:
        text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
        lines = text.split("\n")
        blocks: list[ParsedBlock] = []

        para_buf: list[str] = []
        table_buf: list[str] = []
        code_buf: list[str] = []
        in_code = False

        def flush_para() -> None:
            if not para_buf:
                return
            merged = _rejoin_wrapped_lines(para_buf)
            para_buf.clear()
            if merged:
                for piece in _split_paragraph(merged, max_words):
                    blocks.append(ParsedBlock("paragraph", piece))

        def flush_table() -> None:
            if not table_buf:
                return
            if len(table_buf) >= 2 and any("---" in ln for ln in table_buf[1:2]):
                blocks.append(ParsedBlock("table", "\n".join(table_buf)))
            else:
                para_buf.extend(table_buf)
                flush_para()
            table_buf.clear()

        for line in lines:
            stripped = line.strip()

            if stripped.startswith("```"):
                flush_para()
                flush_table()
                if in_code:
                    code_buf.append(line)
                    blocks.append(ParsedBlock("paragraph", "\n".join(code_buf)))
                    code_buf.clear()
                    in_code = False
                else:
                    in_code = True
                    code_buf.append(line)
                continue

            if in_code:
                code_buf.append(line)
                continue

            if not stripped:
                flush_para()
                flush_table()
                continue

            heading_match = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", stripped)
            if heading_match:
                flush_para()
                flush_table()
                level = min(3, len(heading_match.group(1)))
                blocks.append(ParsedBlock("heading", f"{'#' * level} {heading_match.group(2).strip()}"))
                continue

            if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2:
                flush_para()
                table_buf.append(stripped)
                continue

            flush_table()
            para_buf.append(line)

        if code_buf:
            blocks.append(ParsedBlock("paragraph", "\n".join(code_buf)))
        flush_table()
        flush_para()

        return ParsedDocument(
            suggested_title=_pick_suggested_title(blocks, None),
            blocks=blocks,
        )


class PlainTextParser:
    def parse(self, data: bytes, filename: str, max_words: int = 350) -> ParsedDocument:
        text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
        raw_sections = re.split(r"\n\s*\n", text)
        blocks: list[ParsedBlock] = []

        for section in raw_sections:
            lines = [ln.strip() for ln in section.split("\n") if ln.strip()]
            if not lines:
                continue
            # Setext-style underlined heading (e.g. Title\n====)
            if len(lines) == 2 and set(lines[1]) <= {"=", "-"} and len(lines[1]) >= 3:
                prefix = "# " if lines[1][0] == "=" else "## "
                blocks.append(ParsedBlock("heading", f"{prefix}{lines[0]}"))
                continue
            merged = _rejoin_wrapped_lines(lines)
            if merged:
                for piece in _split_paragraph(merged, max_words):
                    blocks.append(ParsedBlock("paragraph", piece))

        return ParsedDocument(
            suggested_title=_pick_suggested_title(blocks, None),
            blocks=blocks,
        )


PARSERS: dict[str, DocumentParser] = {
    ".pdf": PDFParser(),
    ".docx": DocxParser(),
    ".md": MarkdownParser(),
    ".markdown": MarkdownParser(),
    ".txt": PlainTextParser(),
}


def parse_uploaded_file(data: bytes, filename: str, max_words: int = 350) -> ParsedDocument:
    ext = Path(filename).suffix.lower()
    parser = PARSERS.get(ext)
    if parser is None:
        supported = ", ".join(sorted(PARSERS.keys()))
        raise UnsupportedFileTypeError(f"Unsupported file type '{ext or '(none)'}'. Supported: {supported}")

    parsed = parser.parse(data=data, filename=filename, max_words=max_words)
    if not parsed.blocks:
        raise EmptyDocumentError(
            f"No extractable text found in '{filename}'. Scanned image-only PDFs require OCR."
        )
    return parsed
