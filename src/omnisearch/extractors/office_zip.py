from __future__ import annotations

import posixpath
import zipfile
from dataclasses import dataclass
from io import BytesIO
from xml.etree.ElementTree import Element

from defusedxml import ElementTree as ET

ZIP_MAGIC = b"PK\x03\x04"
OOXML_MARKERS = ("word/document.xml", "xl/workbook.xml", "ppt/presentation.xml")
MAX_ARCHIVE_MEMBERS = 500
MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_MEMBER_BYTES = 20 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024


class OfficeSecurityError(ValueError):
    """Raised when an OOXML archive violates ZIP or path security limits."""


@dataclass
class ReadBudget:
    """Cumulative decompressed byte budget across one OOXML extraction."""

    max_total_bytes: int = MAX_UNCOMPRESSED_BYTES
    max_member_bytes: int = MAX_MEMBER_BYTES
    total_bytes: int = 0


def _has_unsafe_member_path(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name:
        return True
    parts = [part for part in name.split("/") if part]
    return ".." in parts


def has_ooxml_marker(content: bytes) -> bool:
    """Return True if ZIP bytes declare any core OOXML entry without decompressing."""
    if not content.startswith(ZIP_MAGIC):
        return False
    try:
        with zipfile.ZipFile(BytesIO(content)) as zf:
            names = set(zf.namelist())
    except zipfile.BadZipFile:
        return False
    return any(marker in names for marker in OOXML_MARKERS)


def validate_zip_limits(
    zf: zipfile.ZipFile,
    *,
    max_members: int = MAX_ARCHIVE_MEMBERS,
    max_total_bytes: int = MAX_UNCOMPRESSED_BYTES,
    max_member_bytes: int = MAX_MEMBER_BYTES,
) -> None:
    """Reject ZIP bombs and unsafe member paths before reading XML entries."""
    infos = zf.infolist()
    if len(infos) > max_members:
        raise OfficeSecurityError("OOXML archive exceeds maximum allowed member count")
    total_size = 0
    for info in infos:
        if _has_unsafe_member_path(info.filename):
            raise OfficeSecurityError(
                f"unsafe OOXML archive member path: {info.filename}"
            )
        if info.file_size < 0 or info.file_size > max_member_bytes:
            raise OfficeSecurityError(
                "OOXML archive exceeds maximum uncompressed size limit"
            )
        total_size += info.file_size
        if total_size > max_total_bytes:
            raise OfficeSecurityError(
                "OOXML archive exceeds maximum uncompressed size limit"
            )


def read_xml_member(
    zf: zipfile.ZipFile,
    member: str,
    budget: ReadBudget | None = None,
) -> Element | None:
    """Stream-read an OOXML member within byte caps and parse safely with defusedxml."""
    if _has_unsafe_member_path(member):
        raise OfficeSecurityError(f"unsafe OOXML archive member path: {member}")
    try:
        info = zf.getinfo(member)
    except KeyError:
        return None
    active_budget = budget or ReadBudget()
    member_bytes = 0
    chunks: list[bytes] = []
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(READ_CHUNK_BYTES)
            if not chunk:
                break
            chunk_len = len(chunk)
            member_bytes += chunk_len
            if member_bytes > active_budget.max_member_bytes:
                raise OfficeSecurityError(
                    "OOXML archive exceeds maximum uncompressed size limit"
                )
            active_budget.total_bytes += chunk_len
            if active_budget.total_bytes > active_budget.max_total_bytes:
                raise OfficeSecurityError(
                    "OOXML archive exceeds maximum uncompressed size limit"
                )
            chunks.append(chunk)
    return ET.fromstring(b"".join(chunks))


def resolve_rel_target(
    base_dir: str,
    root_prefix: str,
    target: str,
) -> str | None:
    """Resolve an internal OOXML relationship target confined under root_prefix."""
    stripped = target.strip()
    if not stripped or "\\" in stripped:
        return None
    head = stripped.split("/", 1)[0]
    if ":" in head:
        return None
    clean = stripped.split("#", 1)[0].lstrip("/")
    if clean.startswith(f"{root_prefix}/"):
        normalized = posixpath.normpath(clean)
    else:
        normalized = posixpath.normpath(posixpath.join(base_dir, clean))
    if (
        normalized.startswith("/")
        or ".." in normalized.split("/")
        or not normalized.startswith(f"{root_prefix}/")
    ):
        return None
    return normalized


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def escape_md_cell(value: str) -> str:
    return " ".join(value.replace("|", "\\|").split())


def render_markdown_table(rows: list[list[str]]) -> str:
    """Format parsed OOXML table rows as clean GitHub-Flavored Markdown."""
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    if width == 0:
        return ""
    padded = [row + [""] * (width - len(row)) for row in rows]
    header = "| " + " | ".join(escape_md_cell(cell) for cell in padded[0]) + " |"
    separator = "| " + " | ".join("---" for _ in range(width)) + " |"
    body = [
        "| " + " | ".join(escape_md_cell(cell) for cell in row) + " |"
        for row in padded[1:]
    ]
    return "\n".join([header, separator, *body])


def read_core_properties(
    zf: zipfile.ZipFile,
    budget: ReadBudget,
) -> dict[str, str]:
    """Read title and creator metadata from docProps/core.xml within ReadBudget."""
    core = read_xml_member(zf, "docProps/core.xml", budget)
    if core is None:
        return {}
    meta: dict[str, str] = {}
    for elem in core.iter():
        name = local_name(elem.tag)
        text = (elem.text or "").strip()
        if name == "title" and text:
            meta["title"] = text
        elif name == "creator" and text:
            meta["creator"] = text
    return meta


def resolve_xlsx_sheets(
    zf: zipfile.ZipFile,
    budget: ReadBudget,
    *,
    max_sheets: int = 50,
) -> tuple[list[tuple[str, str]], bool]:
    """Resolve unique internal worksheet paths capped at max_sheets."""
    workbook = read_xml_member(zf, "xl/workbook.xml", budget)
    if workbook is None:
        raise ValueError("XLSX archive is missing xl/workbook.xml")
    rel_map: dict[str, str] = {}
    rels = read_xml_member(zf, "xl/_rels/workbook.xml.rels", budget)
    if rels is not None:
        for rel in rels:
            if local_name(rel.tag) != "Relationship":
                continue
            if (rel.attrib.get("TargetMode") or "").strip().lower() == "external":
                continue
            rid = rel.attrib.get("Id")
            target = rel.attrib.get("Target")
            if rid and target:
                resolved = resolve_rel_target("xl", "xl", target)
                if resolved is not None:
                    rel_map[rid] = resolved

    sheets: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    truncated = False
    for elem in workbook.iter():
        if local_name(elem.tag) != "sheet":
            continue
        name = elem.attrib.get("name") or f"Sheet{len(sheets) + 1}"
        rid = next(
            (val for key, val in elem.attrib.items() if local_name(key) == "id"),
            None,
        )
        if rid and rid in rel_map:
            target_path = rel_map[rid]
            if target_path in seen_paths:
                continue
            if len(sheets) >= max_sheets:
                truncated = True
                break
            seen_paths.add(target_path)
            sheets.append((name, target_path))
    if not sheets:
        sheet_paths = sorted(
            name
            for name in zf.namelist()
            if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
        )
        if len(sheet_paths) > max_sheets:
            truncated = True
            sheet_paths = sheet_paths[:max_sheets]
        sheets = [(f"Sheet{i + 1}", path) for i, path in enumerate(sheet_paths)]
    return sheets, truncated


def resolve_slide_notes_path(
    zf: zipfile.ZipFile,
    slide_number: str,
    budget: ReadBudget,
) -> str | None:
    """Resolve an internal speaker-notes XML path for a PPTX slide."""
    rels_path = f"ppt/slides/_rels/slide{slide_number}.xml.rels"
    rels = read_xml_member(zf, rels_path, budget)
    names = set(zf.namelist())
    if rels is not None:
        for rel in rels:
            if local_name(rel.tag) != "Relationship":
                continue
            if (rel.attrib.get("TargetMode") or "").strip().lower() == "external":
                continue
            rel_type = rel.attrib.get("Type", "")
            target = rel.attrib.get("Target", "")
            if rel_type.endswith("/notesSlide") and target:
                resolved = resolve_rel_target("ppt/slides", "ppt", target)
                if resolved is not None and resolved in names:
                    return resolved
    fallback = f"ppt/notesSlides/notesSlide{slide_number}.xml"
    return fallback if fallback in names else None
