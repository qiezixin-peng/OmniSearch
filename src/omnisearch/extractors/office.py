import posixpath
import re
import zipfile
from io import BytesIO
from typing import Any
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element

from defusedxml import ElementTree as ET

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

_ZIP_MAGIC = b"PK\x03\x04"
_MAX_ARCHIVE_MEMBERS = 500
_MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
_MAX_XLSX_ROWS_PER_SHEET = 500
_CELL_COL_RE = re.compile(r"^([A-Za-z]+)")
_SLIDE_INDEX_RE = re.compile(r"ppt/slides/slide(\d+)\.xml$")
_HEADING_STYLE_RE = re.compile(r"^heading\s*([1-6])$", re.IGNORECASE)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _validate_zip_limits(zf: zipfile.ZipFile) -> None:
    infos = zf.infolist()
    if len(infos) > _MAX_ARCHIVE_MEMBERS:
        raise ValueError("OOXML archive exceeds maximum allowed member count")
    total_size = sum(max(0, info.file_size) for info in infos)
    if total_size > _MAX_UNCOMPRESSED_BYTES:
        raise ValueError("OOXML archive exceeds maximum uncompressed size limit")


def _read_xml(zf: zipfile.ZipFile, member: str) -> Element | None:
    if member not in zf.namelist():
        return None
    raw = zf.read(member)
    return ET.fromstring(raw)


def detect_office_format(
    content_type: str | None,
    content: bytes,
    url: str = "",
) -> str | None:
    """Detect OOXML format from ZIP magic bytes and required OOXML archive members."""
    if not content.startswith(_ZIP_MAGIC):
        return None
    try:
        with zipfile.ZipFile(BytesIO(content)) as zf:
            _validate_zip_limits(zf)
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


def _escape_md_cell(value: str) -> str:
    return " ".join(value.replace("|", "\\|").split())


def _render_markdown_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    if width == 0:
        return ""
    padded = [row + [""] * (width - len(row)) for row in rows]
    header = "| " + " | ".join(_escape_md_cell(cell) for cell in padded[0]) + " |"
    separator = "| " + " | ".join("---" for _ in range(width)) + " |"
    body = [
        "| " + " | ".join(_escape_md_cell(cell) for cell in row) + " |"
        for row in padded[1:]
    ]
    return "\n".join([header, separator, *body])


def _read_core_properties(zf: zipfile.ZipFile) -> dict[str, str]:
    core = _read_xml(zf, "docProps/core.xml")
    if core is None:
        return {}
    meta: dict[str, str] = {}
    for elem in core.iter():
        name = _local_name(elem.tag)
        text = (elem.text or "").strip()
        if name == "title" and text:
            meta["title"] = text
        elif name == "creator" and text:
            meta["creator"] = text
    return meta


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
    return _render_markdown_table(rows)


def _extract_docx(zf: zipfile.ZipFile) -> tuple[str, list[str], dict[str, Any]]:
    root = _read_xml(zf, "word/document.xml")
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
        **_read_core_properties(zf),
    }
    return text, pages, metadata


def _col_letters_to_index(col: str) -> int:
    index = 0
    for ch in col.upper():
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return max(0, index - 1)


def _read_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    root = _read_xml(zf, "xl/sharedStrings.xml")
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


def _resolve_xlsx_sheets(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    workbook = _read_xml(zf, "xl/workbook.xml")
    if workbook is None:
        raise ValueError("XLSX archive is missing xl/workbook.xml")
    rel_map: dict[str, str] = {}
    rels = _read_xml(zf, "xl/_rels/workbook.xml.rels")
    if rels is not None:
        for rel in rels:
            if _local_name(rel.tag) != "Relationship":
                continue
            rid = rel.attrib.get("Id")
            target = rel.attrib.get("Target")
            if rid and target:
                normalized = target.lstrip("/")
                if not normalized.startswith("xl/"):
                    normalized = posixpath.normpath(posixpath.join("xl", normalized))
                rel_map[rid] = normalized

    sheets: list[tuple[str, str]] = []
    for elem in workbook.iter():
        if _local_name(elem.tag) != "sheet":
            continue
        name = elem.attrib.get("name") or f"Sheet{len(sheets) + 1}"
        rid = None
        for attr_key, attr_val in elem.attrib.items():
            if _local_name(attr_key) == "id":
                rid = attr_val
                break
        if rid and rid in rel_map:
            sheets.append((name, rel_map[rid]))
    if not sheets:
        sheet_paths = sorted(
            name
            for name in zf.namelist()
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        )
        sheets = [(f"Sheet{i + 1}", path) for i, path in enumerate(sheet_paths)]
    return sheets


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


def _extract_xlsx(zf: zipfile.ZipFile) -> tuple[str, list[str], dict[str, Any]]:
    shared_strings = _read_shared_strings(zf)
    sheets = _resolve_xlsx_sheets(zf)
    pages: list[str] = []
    truncated = False

    for name, path in sheets:
        sheet_root = _read_xml(zf, path)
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
                col_idx = _col_letters_to_index(matched.group(1)) if matched else next_col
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
        table_md = _render_markdown_table(normalized_rows)
        if table_md:
            pages.append(f"## Sheet: {name}\n\n{table_md}")

    text = "\n\n".join(pages).strip()
    metadata: dict[str, Any] = {
        "format": "xlsx",
        "section_count": len(pages),
        "truncated": truncated,
        **_read_core_properties(zf),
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


def _resolve_slide_notes_path(zf: zipfile.ZipFile, slide_number: str) -> str | None:
    rels_path = f"ppt/slides/_rels/slide{slide_number}.xml.rels"
    rels = _read_xml(zf, rels_path)
    if rels is not None:
        for rel in rels:
            if _local_name(rel.tag) != "Relationship":
                continue
            rel_type = rel.attrib.get("Type", "")
            target = rel.attrib.get("Target", "")
            if rel_type.endswith("/notesSlide") and target:
                normalized = target.lstrip("/")
                if not normalized.startswith("ppt/"):
                    normalized = posixpath.normpath(
                        posixpath.join("ppt/slides", normalized)
                    )
                if normalized in zf.namelist():
                    return normalized
    fallback = f"ppt/notesSlides/notesSlide{slide_number}.xml"
    return fallback if fallback in zf.namelist() else None


def _extract_pptx(zf: zipfile.ZipFile) -> tuple[str, list[str], dict[str, Any]]:
    slide_entries: list[tuple[int, str, str]] = []
    for name in zf.namelist():
        matched = _SLIDE_INDEX_RE.match(name)
        if matched:
            slide_entries.append((int(matched.group(1)), matched.group(1), name))
    slide_entries.sort(key=lambda item: item[0])

    pages: list[str] = []
    for slide_num, slide_str, slide_path in slide_entries:
        slide_root = _read_xml(zf, slide_path)
        if slide_root is None:
            continue
        body_lines = _extract_a_paragraphs(slide_root)
        notes_lines: list[str] = []
        notes_path = _resolve_slide_notes_path(zf, slide_str)
        if notes_path:
            notes_root = _read_xml(zf, notes_path)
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
        **_read_core_properties(zf),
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
    try:
        with zipfile.ZipFile(BytesIO(content)) as zf:
            _validate_zip_limits(zf)
            if detected == "docx":
                return _extract_docx(zf)
            if detected == "xlsx":
                return _extract_xlsx(zf)
            return _extract_pptx(zf)
    except zipfile.BadZipFile as error:
        raise ValueError("invalid OOXML ZIP archive") from error
