import re
import zipfile
from io import BytesIO
from typing import Any
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element

from omnisearch.extractors.office_zip import (
    MAX_ARCHIVE_MEMBERS,
    MAX_MEMBER_BYTES,
    MAX_UNCOMPRESSED_BYTES,
    ZIP_MAGIC,
    OfficeSecurityError,
    ReadBudget,
    has_ooxml_marker,
    local_name,
    read_core_properties,
    read_xml_member,
    render_markdown_table,
    resolve_slide_notes_path,
    resolve_xlsx_sheets,
    validate_zip_limits,
)

__all__ = [
    "OFFICE_CONTENT_TYPES",
    "OFFICE_EXTENSIONS",
    "OfficeSecurityError",
    "detect_office_format",
    "extract_office",
    "has_ooxml_marker",
    "looks_like_office_url",
]

OFFICE_CONTENT_TYPES: dict[str, str] = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
}
OFFICE_EXTENSIONS: dict[str, str] = {
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".pptx": "pptx",
}

_MAX_ARCHIVE_MEMBERS = MAX_ARCHIVE_MEMBERS
_MAX_UNCOMPRESSED_BYTES = MAX_UNCOMPRESSED_BYTES
_MAX_MEMBER_BYTES = MAX_MEMBER_BYTES
_MAX_XLSX_SHEETS = 50
_MAX_XLSX_ROWS_PER_SHEET = 500
_MAX_XLSX_COLS_PER_SHEET = 200
_MAX_XLSX_COL_LETTERS = 3
_MAX_PPTX_SLIDES = 200
_CELL_COL_RE = re.compile(r"^([A-Za-z]+)")
_SLIDE_INDEX_RE = re.compile(r"ppt/slides/slide(\d+)\.xml$")
_HEADING_STYLE_RE = re.compile(r"^heading\s*([1-6])$", re.IGNORECASE)


def _local_name(tag: str) -> str:
    return local_name(tag)


def detect_office_format(
    content_type: str | None,
    content: bytes,
    url: str = "",
) -> str | None:
    """Detect OOXML format from ZIP magic bytes and required OOXML archive members."""
    if not content.startswith(ZIP_MAGIC):
        return None
    try:
        with zipfile.ZipFile(BytesIO(content)) as zf:
            validate_zip_limits(
                zf,
                max_members=_MAX_ARCHIVE_MEMBERS,
                max_total_bytes=_MAX_UNCOMPRESSED_BYTES,
                max_member_bytes=_MAX_MEMBER_BYTES,
            )
            names = set(zf.namelist())
    except zipfile.BadZipFile:
        return None
    if "word/document.xml" in names:
        return "docx"
    if "xl/workbook.xml" in names:
        return "xlsx"
    if "ppt/presentation.xml" in names:
        return "pptx"
    return None


def looks_like_office_url(url: str) -> bool:
    path = urlsplit(url).path.lower()
    return any(path.endswith(ext) for ext in OFFICE_EXTENSIONS)


# Table rendering and core metadata helpers live in office_zip to keep modules concise.


def _extract_docx_paragraph(paragraph: Element) -> str:
    heading_level = 0
    for child in paragraph.iter():
        if _local_name(child.tag) == "pStyle":
            for attr_key, attr_val in child.attrib.items():
                if _local_name(attr_key) == "val":
                    matched = _HEADING_STYLE_RE.match(attr_val.strip())
                    if matched:
                        heading_level = int(matched.group(1))
                    elif attr_val.strip().lower() == "title":
                        heading_level = 1
    parts: list[str] = []
    for node in paragraph.iter():
        tag = _local_name(node.tag)
        if tag == "t" and node.text:
            parts.append(node.text)
        elif tag == "tab":
            parts.append("\t")
        elif tag == "br":
            parts.append("\n")
    text = "".join(parts).strip()
    if not text:
        return ""
    if heading_level:
        return f"{'#' * heading_level} {text}"
    return text


def _extract_docx_table(table: Element) -> str:
    rows: list[list[str]] = []
    for child in table:
        if _local_name(child.tag) != "tr":
            continue
        cells: list[str] = []
        for cell in child:
            if _local_name(cell.tag) != "tc":
                continue
            cell_lines = [
                _extract_docx_paragraph(p)
                for p in cell
                if _local_name(p.tag) == "p"
            ]
            cells.append(" ".join(line for line in cell_lines if line))
        if cells:
            rows.append(cells)
    return render_markdown_table(rows)


def _extract_docx(
    zf: zipfile.ZipFile,
    budget: ReadBudget,
) -> tuple[str, list[str], dict[str, Any]]:
    root = read_xml_member(zf, "word/document.xml", budget)
    if root is None:
        raise ValueError("DOCX archive is missing word/document.xml")
    blocks: list[str] = []
    body = next((elem for elem in root if _local_name(elem.tag) == "body"), root)
    for child in body:
        tag = _local_name(child.tag)
        if tag == "p":
            rendered = _extract_docx_paragraph(child)
            if rendered:
                blocks.append(rendered)
        elif tag == "tbl":
            rendered = _extract_docx_table(child)
            if rendered:
                blocks.append(rendered)
    text = "\n\n".join(blocks).strip()
    pages = [text] if text else []
    metadata: dict[str, Any] = {
        "format": "docx",
        "section_count": len(blocks),
        **read_core_properties(zf, budget),
    }
    return text, pages, metadata


def _col_letters_to_index(col: str) -> int:
    index = 0
    for ch in col.upper():
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return max(0, index - 1)


def _read_shared_strings(zf: zipfile.ZipFile, budget: ReadBudget) -> list[str]:
    root = read_xml_member(zf, "xl/sharedStrings.xml", budget)
    if root is None:
        return []
    strings: list[str] = []
    for si in root:
        if _local_name(si.tag) != "si":
            continue
        texts = [
            node.text or ""
            for node in si.iter()
            if _local_name(node.tag) == "t"
        ]
        strings.append("".join(texts))
    return strings


# Sheet and note relationship resolution lives in office_zip.py.


def _extract_xlsx_cell_value(cell: Element, shared_strings: list[str]) -> str:
    cell_type = cell.attrib.get("t", "")
    if cell_type == "inlineStr":
        return "".join(
            node.text or ""
            for node in cell.iter()
            if _local_name(node.tag) == "t"
        )
    value_node = next((child for child in cell if _local_name(child.tag) == "v"), None)
    if value_node is None or value_node.text is None:
        return ""
    raw = value_node.text
    if cell_type == "s":
        try:
            return shared_strings[int(raw)]
        except (ValueError, IndexError):
            return raw
    if cell_type == "b":
        return "TRUE" if raw == "1" else "FALSE"
    return raw


def _extract_xlsx(
    zf: zipfile.ZipFile,
    budget: ReadBudget,
) -> tuple[str, list[str], dict[str, Any]]:
    shared_strings = _read_shared_strings(zf, budget)
    sheets, sheets_truncated = resolve_xlsx_sheets(zf, budget, max_sheets=_MAX_XLSX_SHEETS)
    pages: list[str] = []
    truncated = sheets_truncated

    for name, path in sheets:
        sheet_root = read_xml_member(zf, path, budget)
        if sheet_root is None:
            continue
        sheet_data = next(
            (elem for elem in sheet_root.iter() if _local_name(elem.tag) == "sheetData"),
            sheet_root,
        )
        rows: list[list[str]] = []
        max_cols = 0
        row_elems = [elem for elem in sheet_data if _local_name(elem.tag) == "row"]
        if len(row_elems) > _MAX_XLSX_ROWS_PER_SHEET:
            truncated = True
            row_elems = row_elems[:_MAX_XLSX_ROWS_PER_SHEET]
        for row_elem in row_elems:
            row_cells: dict[int, str] = {}
            next_col = 0
            for cell in row_elem:
                if _local_name(cell.tag) != "c":
                    continue
                ref = cell.attrib.get("r", "")
                matched = _CELL_COL_RE.match(ref)
                if matched:
                    letters = matched.group(1)
                    if len(letters) > _MAX_XLSX_COL_LETTERS:
                        truncated = True
                        continue
                    col_idx = _col_letters_to_index(letters)
                else:
                    col_idx = next_col
                if col_idx >= _MAX_XLSX_COLS_PER_SHEET:
                    truncated = True
                    continue
                next_col = col_idx + 1
                row_cells[col_idx] = _extract_xlsx_cell_value(cell, shared_strings)
            if not row_cells:
                continue
            row_width = max(row_cells) + 1
            max_cols = max(max_cols, row_width)
            row_list = [row_cells.get(idx, "") for idx in range(row_width)]
            if any(cell.strip() for cell in row_list):
                rows.append(row_list)
        if not rows:
            continue
        normalized_rows = [row + [""] * (max_cols - len(row)) for row in rows]
        table_md = render_markdown_table(normalized_rows)
        if table_md:
            pages.append(f"## Sheet: {name}\n\n{table_md}")

    text = "\n\n".join(pages).strip()
    metadata: dict[str, Any] = {
        "format": "xlsx",
        "section_count": len(pages),
        "truncated": truncated,
        **read_core_properties(zf, budget),
    }
    return text, pages, metadata


def _extract_a_paragraphs(root: Element) -> list[str]:
    lines: list[str] = []
    for elem in root.iter():
        if _local_name(elem.tag) != "p":
            continue
        texts = [
            node.text
            for node in elem.iter()
            if _local_name(node.tag) == "t" and node.text
        ]
        line = "".join(texts).strip()
        if line:
            lines.append(line)
    return lines


def _extract_pptx(
    zf: zipfile.ZipFile,
    budget: ReadBudget,
) -> tuple[str, list[str], dict[str, Any]]:
    slide_entries: list[tuple[int, str, str]] = []
    seen_slides: set[str] = set()
    for name in zf.namelist():
        matched = _SLIDE_INDEX_RE.match(name)
        if matched and name not in seen_slides:
            seen_slides.add(name)
            slide_entries.append((int(matched.group(1)), matched.group(1), name))
    slide_entries.sort(key=lambda item: item[0])
    truncated = len(slide_entries) > _MAX_PPTX_SLIDES
    slide_entries = slide_entries[:_MAX_PPTX_SLIDES]

    pages: list[str] = []
    for slide_num, slide_str, slide_path in slide_entries:
        slide_root = read_xml_member(zf, slide_path, budget)
        if slide_root is None:
            continue
        body_lines = _extract_a_paragraphs(slide_root)
        notes_lines: list[str] = []
        notes_path = resolve_slide_notes_path(zf, slide_str, budget)
        if notes_path:
            notes_root = read_xml_member(zf, notes_path, budget)
            if notes_root is not None:
                notes_lines = _extract_a_paragraphs(notes_root)
        parts = [f"## Slide {slide_num}"]
        if body_lines:
            parts.append("\n".join(body_lines))
        if notes_lines:
            parts.append("> Notes: " + " ".join(notes_lines))
        if body_lines or notes_lines:
            pages.append("\n\n".join(parts))

    text = "\n\n".join(pages).strip()
    metadata: dict[str, Any] = {
        "format": "pptx",
        "section_count": len(pages),
        "truncated": truncated,
        **read_core_properties(zf, budget),
    }
    return text, pages, metadata


def extract_office(
    content: bytes,
    fmt: str | None = None,
) -> tuple[str, list[str], dict[str, Any]]:
    """Extract DOCX, XLSX, or PPTX OOXML bytes into Markdown text, pages, and metadata."""
    detected = fmt or detect_office_format(None, content)
    if detected not in {"docx", "xlsx", "pptx"}:
        raise ValueError("content is not a supported OOXML document")
    budget = ReadBudget(
        max_total_bytes=_MAX_UNCOMPRESSED_BYTES,
        max_member_bytes=_MAX_MEMBER_BYTES,
    )
    try:
        with zipfile.ZipFile(BytesIO(content)) as zf:
            validate_zip_limits(
                zf,
                max_members=_MAX_ARCHIVE_MEMBERS,
                max_total_bytes=_MAX_UNCOMPRESSED_BYTES,
                max_member_bytes=_MAX_MEMBER_BYTES,
            )
            if detected == "docx":
                return _extract_docx(zf, budget)
            if detected == "xlsx":
                return _extract_xlsx(zf, budget)
            return _extract_pptx(zf, budget)
    except zipfile.BadZipFile as error:
        raise ValueError("invalid OOXML ZIP archive") from error
