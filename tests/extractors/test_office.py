import zipfile
from io import BytesIO

import pytest
from defusedxml.common import EntitiesForbidden

from omnisearch.extractors.office import (
    _MAX_XLSX_ROWS_PER_SHEET,
    detect_office_format,
    extract_office,
)


def _zip_bytes(entries: dict[str, str | bytes]) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_extracts_docx_headings_tables_and_core_metadata() -> None:
    content = _zip_bytes(
        {
            "docProps/core.xml": (
                '<cp:coreProperties '
                'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/'
                'core-properties" '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                "<dc:title>Design Spec</dc:title><dc:creator>Omni Team</dc:creator>"
                "</cp:coreProperties>"
            ),
            "word/document.xml": (
                '<w:document '
                'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body>"
                '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
                "<w:r><w:t>Architecture</w:t></w:r></w:p>"
                "<w:p><w:r><w:t>Dual-channel pipeline.</w:t></w:r></w:p>"
                "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Module</w:t></w:r></w:p></w:tc>"
                "<w:tc><w:p><w:r><w:t>Status</w:t></w:r></w:p></w:tc></w:tr>"
                "<w:tr><w:tc><w:p><w:r><w:t>SiteMapper</w:t></w:r></w:p></w:tc>"
                "<w:tc><w:p><w:r><w:t>Ready</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
                "</w:body></w:document>"
            ),
        }
    )

    assert detect_office_format(None, content) == "docx"
    text, pages, meta = extract_office(content)
    assert "# Architecture" in text
    assert "Dual-channel pipeline." in text
    assert "| Module | Status |" in text
    assert "| SiteMapper | Ready |" in text
    assert len(pages) == 1
    assert meta["format"] == "docx"
    assert meta["title"] == "Design Spec"
    assert meta["creator"] == "Omni Team"


def test_extracts_xlsx_sheets_and_truncates_large_sheets() -> None:
    rows_xml = [
        '<row r="1"><c r="A1" t="s"><v>0</v></c>'
        '<c r="B1" t="inlineStr"><is><t>Score</t></is></c></row>'
    ]
    for idx in range(2, _MAX_XLSX_ROWS_PER_SHEET + 5):
        rows_xml.append(
            f'<row r="{idx}"><c r="A{idx}" t="s"><v>1</v></c>'
            f'<c r="B{idx}"><v>{idx}</v></c></row>'
        )
    content = _zip_bytes(
        {
            "xl/sharedStrings.xml": (
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<si><t>Engine</t></si><si><t>Omni</t></si></sst>"
            ),
            "xl/workbook.xml": (
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Benchmarks" sheetId="1" r:id="rId1"/></sheets></workbook>'
            ),
            "xl/_rels/workbook.xml.rels": (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>'
            ),
            "xl/worksheets/sheet1.xml": (
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"<sheetData>{''.join(rows_xml)}</sheetData></worksheet>"
            ),
        }
    )

    assert detect_office_format(None, content) == "xlsx"
    text, pages, meta = extract_office(content)
    assert "## Sheet: Benchmarks" in text
    assert "| Engine | Score |" in text
    assert "| Omni | 2 |" in text
    assert len(pages) == 1
    assert meta["format"] == "xlsx"
    assert meta["truncated"] is True


def test_extracts_pptx_slides_in_numeric_order_with_notes() -> None:
    content = _zip_bytes(
        {
            "ppt/presentation.xml": '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>',
            "ppt/slides/slide10.xml": (
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Conclusion</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
            ),
            "ppt/slides/slide2.xml": (
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Method</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
            ),
            "ppt/notesSlides/notesSlide2.xml": (
                '<p:notes xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>Speaker note</a:t>"
                "</a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:notes>"
            ),
        }
    )

    assert detect_office_format(None, content) == "pptx"
    text, pages, meta = extract_office(content)
    assert len(pages) == 2
    assert pages[0].startswith("## Slide 2")
    assert "> Notes: Speaker note" in pages[0]
    assert pages[1].startswith("## Slide 10")
    assert meta["section_count"] == 2
    assert text.index("## Slide 2") < text.index("## Slide 10")


def test_rejects_non_ooxml_zip_zip_bombs_and_xxe() -> None:
    plain_zip = _zip_bytes({"hello.txt": "world"})
    assert detect_office_format("application/zip", plain_zip) is None

    too_many = _zip_bytes({f"file_{i}.txt": "x" for i in range(505)})
    with pytest.raises(ValueError, match="member count"):
        detect_office_format(None, too_many)

    xxe_docx = _zip_bytes(
        {
            "word/document.xml": (
                '<?xml version="1.0"?>'
                '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
                "<w:document><w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>"
            )
        }
    )
    with pytest.raises(EntitiesForbidden):
        extract_office(xxe_docx, fmt="docx")
