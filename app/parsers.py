from __future__ import annotations

import io
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

import pymupdf  
from docx import Document as DocxDocument
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table
from docx.text.paragraph import Paragraph
from statistics import median

from app.exceptions import EmptyDocumentError, UnsupportedFileTypeError

BlockType = Literal["heading", "paragraph", "table"]

_PAGE_NUM_RE = re.compile(
    r"^\s*(?:page\s*)?\d+(?:\s*(?:/|of)\s*\d+)?\s*$",
    re.IGNORECASE,
)
_NUMBERED_HEADING_RE = re.compile(r"^(?:\d+(?:\.\d+)*\.?|section\s+\d+|chapter\s+\d+)\s+\S", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_TERMINAL_PUNCT_RE = re.compile(r'[.!?…]["\'\u201d\u2019)\]]*$')
_BULLET_ITEM_RE = re.compile(r"^[•▪◦‣●○\-*]\s+")
_ORDERED_ITEM_RE = re.compile(r"^(?:\d+[.)]|[a-zA-Z][.)])\s+")
_CALLOUT_LABEL_RE = re.compile(
    r"^(?:design\s+)?(?:note|tip|warning|caution|important|example|summary)\s*:",
    re.IGNORECASE,
)
_DIGIT_NORM_RE = re.compile(r"\d+")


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


@dataclass(slots=True)
class _PdfLine:
    x0: float
    y0: float
    x1: float
    y1: float
    size: float
    is_bold: bool
    starts_bold_label: bool
    text: str
    kind: Literal["heading", "body"]

    @property
    def height(self) -> float:
        return max(self.y1 - self.y0, self.size)


class PDFParser:
    @staticmethod
    def _norm_edge_text(text: str) -> str:
        # Normalizes page numbers inside running headers/footers (e.g. "Title | 2" -> "Title | #")
        return _DIGIT_NORM_RE.sub("#", " ".join(text.split())).lower()

    def parse(self, data: bytes, filename: str, max_words: int = 350) -> ParsedDocument:
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            metadata_title = (doc.metadata or {}).get("title")
            page_count = len(doc)

            # Pass 1: estimate body font size and detect running headers/footers in top/bottom 12% bands
            size_weights: Counter[float] = Counter()
            edge_line_counts: Counter[str] = Counter()
            page_dicts: list[dict] = []

            for page in doc:
                pdict = page.get_text("dict")
                page_dicts.append(pdict)
                page_h = float(page.rect.height) or 792.0
                top_band = page_h * 0.12
                bottom_band = page_h * 0.88

                seen_edge_on_page: set[str] = set()
                for blk in pdict.get("blocks", []):
                    if blk.get("type") != 0:
                        continue
                    for line in blk.get("lines", []):
                        spans = line.get("spans", [])
                        text = "".join(s.get("text", "") for s in spans).strip()
                        if not text:
                            continue
                        ly0, ly1 = float(line["bbox"][1]), float(line["bbox"][3])
                        if page_count >= 2 and (ly0 <= top_band or ly1 >= bottom_band):
                            seen_edge_on_page.add(self._norm_edge_text(text))
                        for s in spans:
                            stext = s.get("text", "").strip()
                            if stext:
                                size_weights[round(float(s.get("size", 11.0)), 1)] += len(stext)

                for norm_text in seen_edge_on_page:
                    edge_line_counts[norm_text] += 1

            body_size = size_weights.most_common(1)[0][0] if size_weights else 11.0
            repeated_edges = {text for text, count in edge_line_counts.items() if count >= 2}

            # Pass 2: extract tables + visual lines, then merge lines into true paragraphs/headings/lists
            merged_blocks: list[ParsedBlock] = []

            for page, pdict in zip(doc, page_dicts):
                page_h = float(page.rect.height) or 792.0
                top_band = page_h * 0.12
                bottom_band = page_h * 0.88

                table_items: list[tuple[float, ParsedBlock]] = []
                table_boxes: list[tuple[float, float, float, float]] = []

                try:
                    finder = page.find_tables()
                    for tbl in finder.tables:
                        md_table = _rows_to_markdown_table(tbl.extract())
                        if md_table:
                            table_boxes.append(tbl.bbox)
                            table_items.append((float(tbl.bbox[1]), ParsedBlock("table", md_table)))
                except Exception:
                    pass

                lines: list[_PdfLine] = []
                for blk in pdict.get("blocks", []):
                    if blk.get("type") != 0:
                        continue
                    for line in blk.get("lines", []):
                        lbbox = tuple(float(v) for v in line["bbox"])
                        if _box_inside_any(lbbox, table_boxes):
                            continue

                        spans = line.get("spans", [])
                        text = " ".join("".join(s.get("text", "") for s in spans).split())
                        if not text or _PAGE_NUM_RE.match(text):
                            continue
                        if (
                            (lbbox[1] <= top_band or lbbox[3] >= bottom_band)
                            and self._norm_edge_text(text) in repeated_edges
                        ):
                            continue

                        max_size = 0.0
                        bold_chars = 0
                        total_chars = 0
                        first_span_bold = False
                        first_seen = False

                        for s in spans:
                            stext = s.get("text", "").strip()
                            if not stext:
                                continue
                            sz = float(s.get("size", body_size))
                            is_span_bold = bool(int(s.get("flags", 0)) & 16)
                            if not first_seen:
                                first_span_bold = is_span_bold
                                first_seen = True
                            max_size = max(max_size, sz)
                            total_chars += len(stext)
                            if is_span_bold:
                                bold_chars += len(stext)

                        is_bold = total_chars > 0 and (bold_chars / total_chars) >= 0.7
                        starts_bold_label = first_span_bold and not is_bold and ":" in text[:40]
                        words = text.split()
                        is_heading = (
                            len(words) <= 18
                            and len(text) <= 160
                            and not _BULLET_ITEM_RE.match(text)
                            and not _CALLOUT_LABEL_RE.match(text)
                            and (
                                max_size >= body_size * 1.15
                                or (
                                    is_bold
                                    and max_size >= body_size * 0.98
                                    and (not text.endswith(".") or bool(_NUMBERED_HEADING_RE.match(text)))
                                )
                            )
                        )

                        lines.append(
                            _PdfLine(
                                x0=lbbox[0],
                                y0=lbbox[1],
                                x1=lbbox[2],
                                y1=lbbox[3],
                                size=max_size or body_size,
                                is_bold=is_bold,
                                starts_bold_label=starts_bold_label,
                                text=text,
                                kind="heading" if is_heading else "body",
                            )
                        )

                page_blocks = self._group_page_lines(lines, body_size, table_items)

                # Stitch cross-page mid-sentence paragraph continuations
                if (
                    merged_blocks
                    and page_blocks
                    and merged_blocks[-1].block_type == "paragraph"
                    and page_blocks[0].block_type == "paragraph"
                    and not _TERMINAL_PUNCT_RE.search(merged_blocks[-1].content)
                    and not merged_blocks[-1].content.startswith("- ")
                    and not page_blocks[0].content.startswith("- ")
                    and page_blocks[0].content[:1].islower()
                ):
                    merged_blocks[-1] = ParsedBlock(
                        "paragraph",
                        _rejoin_wrapped_lines([merged_blocks[-1].content, page_blocks[0].content]),
                    )
                    merged_blocks.extend(page_blocks[1:])
                else:
                    merged_blocks.extend(page_blocks)

            # Apply token-safe 350-word splitting only after full paragraphs are reconstructed
            final_blocks: list[ParsedBlock] = []
            for blk in merged_blocks:
                if blk.block_type == "paragraph" and not blk.content.startswith("- "):
                    for piece in _split_paragraph(blk.content, max_words):
                        final_blocks.append(ParsedBlock("paragraph", piece))
                else:
                    final_blocks.append(blk)

        return ParsedDocument(
            suggested_title=_pick_suggested_title(final_blocks, metadata_title),
            blocks=final_blocks,
        )

    def _group_page_lines(
        self,
        lines: list[_PdfLine],
        body_size: float,
        table_items: list[tuple[float, ParsedBlock]],
    ) -> list[ParsedBlock]:
        if not lines and not table_items:
            return []

        # Measure typical intra-paragraph line gap dynamically from wrapped lines
        intra_gaps: list[float] = []
        body_x1s: list[float] = []
        for i, ln in enumerate(lines):
            if ln.kind == "body":
                body_x1s.append(ln.x1)
            if i == 0:
                continue
            prev = lines[i - 1]
            if prev.kind == "body" and ln.kind == "body" and abs(ln.size - prev.size) <= 1.0:
                gap = ln.y0 - prev.y1
                if 0.0 <= gap <= body_size * 1.5 and not _TERMINAL_PUNCT_RE.search(prev.text):
                    intra_gaps.append(gap)

        typical_gap = median(intra_gaps) if intra_gaps else body_size * 0.45
        body_x1s.sort()
        body_right_edge = body_x1s[int(len(body_x1s) * 0.85)] if body_x1s else 500.0

        grouped: list[tuple[float, ParsedBlock]] = []
        cur_lines: list[_PdfLine] = []

        def flush_current() -> None:
            if not cur_lines:
                return
            first = cur_lines[0]
            if first.kind == "heading":
                text = _rejoin_wrapped_lines([ln.text for ln in cur_lines])
                if first.size >= body_size * 1.45:
                    prefix = "# "
                elif first.size >= body_size * 1.15:
                    prefix = "## "
                else:
                    prefix = "### "
                grouped.append((first.y0, ParsedBlock("heading", f"{prefix}{text}")))
            else:
                text = _rejoin_wrapped_lines([ln.text for ln in cur_lines])
                if _BULLET_ITEM_RE.match(text):
                    text = "- " + _BULLET_ITEM_RE.sub("", text, count=1)
                grouped.append((first.y0, ParsedBlock("paragraph", text)))
            cur_lines.clear()

        for ln in lines:
            if not cur_lines:
                cur_lines.append(ln)
                continue

            prev = cur_lines[-1]
            gap = ln.y0 - prev.y1
            line_h = max(prev.height, ln.height)

            if prev.kind == "heading" and ln.kind == "heading":
                same_heading = (
                    abs(ln.size - prev.size) <= 1.0
                    and ln.is_bold == prev.is_bold
                    and -2.0 <= gap <= line_h * 0.95
                )
                if same_heading:
                    cur_lines.append(ln)
                    continue
                flush_current()
                cur_lines.append(ln)
                continue

            if prev.kind != "body" or ln.kind != "body":
                flush_current()
                cur_lines.append(ln)
                continue

            # Decide whether two consecutive body lines belong to the same paragraph
            is_new_list_item = bool(_BULLET_ITEM_RE.match(ln.text) or _ORDERED_ITEM_RE.match(ln.text))
            is_callout_start = bool(_CALLOUT_LABEL_RE.match(ln.text) or ln.starts_bold_label)
            same_size = abs(ln.size - prev.size) <= 1.2
            same_column = abs(ln.x0 - prev.x0) <= 32.0
            prev_mid_sentence = not _TERMINAL_PUNCT_RE.search(prev.text)
            within_wrap_gap = -line_h * 0.35 <= gap <= max(typical_gap * 1.85, body_size * 1.35)
            within_tight_gap = -line_h * 0.35 <= gap <= typical_gap * 1.30 + 1.5
            prev_filled_line = prev.x1 >= body_right_edge - max(body_size * 5.0, 55.0)
            no_new_indent = (ln.x0 - prev.x0) <= 10.0

            should_merge = (
                same_size
                and same_column
                and not is_new_list_item
                and not is_callout_start
                and (
                    (prev_mid_sentence and within_wrap_gap)
                    or (within_tight_gap and prev_filled_line and no_new_indent)
                )
            )

            if should_merge:
                cur_lines.append(ln)
            else:
                flush_current()
                cur_lines.append(ln)

        flush_current()

        # Interleave tables in vertical reading order, then merge adjacent bullet items into one list block
        combined = sorted(grouped + table_items, key=lambda item: item[0])
        result: list[ParsedBlock] = []
        for _, blk in combined:
            if (
                result
                and result[-1].block_type == "paragraph"
                and blk.block_type == "paragraph"
                and result[-1].content.startswith("- ")
                and blk.content.startswith("- ")
            ):
                result[-1] = ParsedBlock("paragraph", f"{result[-1].content}\n{blk.content}")
            else:
                result.append(blk)

        return result
    
    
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
