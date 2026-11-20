import csv
import hashlib
import html
import io
import json
import logging
import re
import struct
import zipfile
import datetime as _dt
import zlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import xml.etree.ElementTree as ET

logger = logging.getLogger("PrivateRAG.DocExtractor")

# 프로그래밍·설정 파일(2026-10-29): 글 그대로 읽고, 조각은 함수·클래스 단위로(note_parser), 가져온 라이브러리를 기록한다.
# .env처럼 비밀이 들어 있을 수 있는 파일은 넣지 않는다
CODE_LANGUAGES: Dict[str, str] = {
    ".py": "python", ".pyw": "python", ".ipynb": "python",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".tsx": "typescript", ".vue": "vue", ".svelte": "svelte",
    ".java": "java", ".kt": "kotlin", ".kts": "kotlin", ".scala": "scala", ".groovy": "groovy", ".gradle": "groovy",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp",
    ".cs": "csharp", ".go": "go", ".rs": "rust", ".rb": "ruby", ".php": "php", ".swift": "swift",
    ".m": "objectivec", ".r": "r", ".lua": "lua", ".dart": "dart", ".pl": "perl",
    ".sh": "bash", ".bash": "bash", ".zsh": "bash", ".ps1": "powershell", ".bat": "batch", ".cmd": "batch",
    ".sql": "sql", ".css": "css", ".scss": "scss", ".less": "less",
    ".xml": "xml", ".toml": "toml", ".cfg": "ini", ".conf": "ini", ".properties": "ini",
    ".proto": "protobuf", ".graphql": "graphql", ".tf": "terraform",
    # 원래 글로 읽던 설정 형식도 조각은 코드처럼(# 줄이 머리말·태그로 잘못 읽히지 않게)
    ".json": "json", ".yaml": "yaml", ".yml": "yaml", ".ini": "ini",
}
CODE_MAX_BYTES = 1_500_000   # 이보다 큰 코드 파일은 생성물일 가능성이 커서 앞부분만


def is_code_document(path_or_name: "str | Path") -> bool:
    return Path(path_or_name).suffix.lower() in CODE_LANGUAGES


def code_language(path_or_name: "str | Path") -> str:
    return CODE_LANGUAGES.get(Path(path_or_name).suffix.lower(), "")

# 마크다운처럼 직접 텍스트로 편집/저장 가능한 확장자 — 화면에 보이는 글이 파일 내용 그대로인 형식만.
# csv·tsv·html·smi·srt는 읽을 때 표·글로 바꿔 보여 주므로 여기서 뺐다(2026-11-02): 예전엔 저장하면 그 바꾼 글로 원본을 덮어썼다.
# 이제 PDF처럼 고친 글은 '이름.md'로 따로 저장된다
EDITABLE_TEXT_EXTENSIONS = {
    ".md",
    ".markdown",
    ".txt",
    ".json",
    ".yaml",
    ".yml",
    ".log",
    ".ini",
}

# 추출기를 통해 내용을 읽어오고 분석할 수 있는 모든 문서 확장자
SUPPORTED_DOCUMENT_EXTENSIONS = {
    ".md",
    ".markdown",
    ".txt",
    ".csv",
    ".tsv",
    ".json",
    ".yaml",
    ".yml",
    ".html",
    ".htm",
    ".docx",
    ".doc",
    ".hwp",
    ".hwpx",
    ".xlsx",
    ".xlsm",
    ".xls",
    ".pdf",
    ".epub",
    ".mobi",
    ".azw",
    ".azw3",
    ".fb2",
    ".pptx",
    ".ppt",
    ".rtf",
    ".smi",
    ".srt",
    ".log",
    ".ini",
}

SUPPORTED_DOCUMENT_EXTENSIONS |= set(CODE_LANGUAGES)
EDITABLE_TEXT_EXTENSIONS |= {e for e in CODE_LANGUAGES if e != ".ipynb"}
SUPPORTED_EXTENSIONS = SUPPORTED_DOCUMENT_EXTENSIONS

FORMAT_LABELS: Dict[str, str] = {
    ".md": "MD",
    ".markdown": "MD",
    ".txt": "TXT",
    ".csv": "CSV",
    ".tsv": "TSV",
    ".json": "JSON",
    ".yaml": "YAML",
    ".yml": "YAML",
    ".html": "HTML",
    ".htm": "HTML",
    ".docx": "DOCX",
    ".doc": "DOC",
    ".hwp": "HWP",
    ".hwpx": "HWPX",
    ".xlsx": "XLSX",
    ".xlsm": "XLSX",
    ".xls": "XLS",
    ".pdf": "PDF",
    ".epub": "EPUB",
    ".mobi": "MOBI",
    ".azw": "AZW",
    ".azw3": "AZW3",
    ".fb2": "FB2",
    ".pptx": "PPTX",
    ".ppt": "PPT",
    ".rtf": "RTF",
    ".smi": "SMI",
    ".srt": "SRT",
    ".log": "LOG",
    ".ini": "INI",
}
for _ext in CODE_LANGUAGES:
    FORMAT_LABELS.setdefault(_ext, _ext.lstrip(".").upper())


def is_supported_document(path_or_name: str | Path) -> bool:
    ext = Path(path_or_name).suffix.lower()
    return ext in SUPPORTED_DOCUMENT_EXTENSIONS


def is_editable_text_document(path_or_name: str | Path) -> bool:
    ext = Path(path_or_name).suffix.lower()
    return ext in EDITABLE_TEXT_EXTENSIONS


def get_document_format_label(path_or_name: str | Path) -> str:
    ext = Path(path_or_name).suffix.lower()
    return FORMAT_LABELS.get(ext, ext.lstrip(".").upper() or "DOC")


def decode_bytes_with_fallback(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp949", "euc-kr", "utf-16", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _clean_extracted_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", "", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    text = text.strip()
    # 예전엔 30만 자에서 잘랐다 — 긴 문서의 뒷부분이 검색에서 빠지면 RAG 의미가 없다(사용자 지적). 이제 다 읽는다
    return text


def _format_markdown_table(rows: List[List[str]]) -> str:
    if not rows:
        return ""
    col_count = max(len(r) for r in rows)
    if col_count == 0:
        return ""

    normalized: List[List[str]] = []
    for r in rows:
        padded = [
            re.sub(r"\s+", " ", str(cell or "").strip()).replace("|", "\\|")
            for cell in r
        ] + [""] * (col_count - len(r))
        normalized.append(padded)

    header = normalized[0]
    if not any(header):
        header = [f"열 {i + 1}" for i in range(col_count)]
        body = normalized
    else:
        body = normalized[1:]

    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(["---"] * col_count) + " |",
    ]
    for row in body:
        if any(row):
            lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _wrap_with_frontmatter(
    title: str,
    fmt_label: str,
    body: str,
    extra_meta: Optional[Dict[str, Any]] = None,
) -> str:
    tags = [fmt_label.lower(), "문서추출"]
    safe_title = title.replace('"', '\\"')
    meta_lines = [
        "---",
        f'title: "{safe_title}"',
        f"format: {fmt_label}",
        f"tags: [{', '.join(tags)}]",
    ]
    if extra_meta:
        for k, v in extra_meta.items():
            if v is not None and v != "":
                meta_lines.append(f"{k}: {v}")
    meta_lines.append("---")
    cleaned_body = _clean_extracted_text(body)
    if not cleaned_body:
        cleaned_body = "*(이 문서에서 추출 가능한 텍스트를 찾지 못했습니다.)*"
    if not re.match(r"^#\s+", cleaned_body):
        cleaned_body = f"# {title}\n\n{cleaned_body}"
    return "\n".join(meta_lines) + "\n\n" + cleaned_body + "\n"


# =====================================================================
# 1. TXT / CSV / JSON / YAML / HTML / RTF 추출기
# =====================================================================

def _extract_txt(path: Path) -> str:
    raw = path.read_bytes()
    text = _clean_extracted_text(decode_bytes_with_fallback(raw))
    if path.suffix.lower() in {".md", ".markdown"}:
        return text
    return _wrap_with_frontmatter(path.stem, get_document_format_label(path), text)


def _extract_csv(path: Path) -> str:
    raw = path.read_bytes()
    text = decode_bytes_with_fallback(raw)
    delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [row for row in reader if any(cell.strip() for cell in row)]
    if not rows:
        return _wrap_with_frontmatter(path.stem, get_document_format_label(path), "")

    header = rows[0]
    data_rows = rows[1:]
    sections: List[str] = [
        f"- **전체 행 수**: {len(data_rows):,}행",
        f"- **컬럼 목록**: {', '.join(h for h in header if h)}",
        "",
    ]

    chunk_size = 50
    for idx in range(0, max(1, len(data_rows)), chunk_size):
        batch = data_rows[idx : idx + chunk_size]
        end_row = idx + len(batch)
        sections.append(f"## 데이터 행 {idx + 1} ~ {end_row}")
        sections.append(_format_markdown_table([header] + batch))
        sections.append("")

    return _wrap_with_frontmatter(
        path.stem,
        get_document_format_label(path),
        "\n".join(sections),
        {"rows": len(data_rows), "columns": len(header)},
    )


def _extract_html(raw_html: str, default_title: str = "") -> Tuple[str, str]:
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(raw_html, "html.parser")
        for tag in soup(["script", "style", "noscript", "head", "svg"]):
            tag.decompose()

        title = default_title
        if soup.title and soup.title.string:
            title = soup.title.string.strip() or default_title

        lines: List[str] = []
        block_tags = ["h1", "h2", "h3", "h4", "p", "li", "tr", "pre", "blockquote"]
        for elem in soup.find_all(block_tags):
            name = elem.name.lower()
            # 중첩된 미닫힘 <p>/<li>/<blockquote> 태그로 인한 O(N^2) 텍스트 중복 방지
            if name in ("p", "li", "blockquote") and elem.find(block_tags):
                continue
            txt = re.sub(r"\s+", " ", elem.get_text(" ", strip=True)).strip()
            if not txt:
                continue
            if name == "h1":
                lines.append(f"\n# {txt}\n")
            elif name == "h2":
                lines.append(f"\n## {txt}\n")
            elif name == "h3":
                lines.append(f"\n### {txt}\n")
            elif name == "h4":
                lines.append(f"\n#### {txt}\n")
            elif name == "li":
                lines.append(f"- {txt}")
            elif name == "blockquote":
                lines.append(f"> {txt}")
            elif name == "tr":
                cells = [
                    re.sub(r"\s+", " ", c.get_text(" ", strip=True)).replace("|", "\\|")
                    for c in elem.find_all(["th", "td"])
                ]
                if any(cells):
                    lines.append("| " + " | ".join(cells) + " |")
            else:
                lines.append(txt)

        if not lines:
            fallback = soup.get_text("\n", strip=True)
            return title, fallback
        return title, "\n".join(lines)
    except Exception:
        cleaned = re.sub(r"<[^>]+>", " ", raw_html)
        return default_title, re.sub(r"\s+", " ", cleaned).strip()


def _extract_rtf(path: Path) -> str:
    raw = decode_bytes_with_fallback(path.read_bytes())
    text = re.sub(r"\\par[d]?\b", "\n", raw)
    text = re.sub(r"\\'[0-9a-fA-F]{2}", "", text)
    text = re.sub(r"\\[a-zA-Z]+-?\d*\s?", "", text)
    text = text.replace("{", "").replace("}", "")
    return _wrap_with_frontmatter(path.stem, "RTF", text)


# =====================================================================
# 2. DOCX 추출기 (문단 + 제목 계층 + 표 마크다운 변환)
# =====================================================================

def _extract_docx(path: Path) -> str:
    parts: List[str] = []
    para_count = 0
    table_count = 0

    try:
        import docx
        from docx.oxml.table import CT_Tbl
        from docx.oxml.text.paragraph import CT_P
        from docx.table import Table
        from docx.text.paragraph import Paragraph

        doc = docx.Document(str(path))
        # 스타일 이름은 한 번만 표로 — p.style은 문단마다 스타일 목록 전체를 훑어(문단 3천 개 문서에서 글 뽑기의 2/3)
        style_by_id = {}
        for st in doc.styles:
            try:
                style_by_id[st.style_id] = (st.name or "").lower()
            except Exception:
                pass
        for child in doc.element.body.iterchildren():
            if isinstance(child, CT_P):
                p = Paragraph(child, doc)
                txt = (p.text or "").strip()
                if not txt:
                    continue
                para_count += 1
                sid = child.style   # 문단의 pStyle 값(없으면 None = 기본 문단 스타일)
                style_name = style_by_id.get(sid, "") if sid else ""
                if "heading 1" in style_name or "제목 1" in style_name or style_name == "title":
                    parts.append(f"\n# {txt}\n")
                elif "heading 2" in style_name or "제목 2" in style_name:
                    parts.append(f"\n## {txt}\n")
                elif "heading 3" in style_name or "제목 3" in style_name:
                    parts.append(f"\n### {txt}\n")
                elif "heading" in style_name or "제목" in style_name:
                    parts.append(f"\n#### {txt}\n")
                elif "list" in style_name or "목록" in style_name:
                    parts.append(f"- {txt}")
                else:
                    parts.append(txt)
            elif isinstance(child, CT_Tbl):
                tbl = Table(child, doc)
                rows_data: List[List[str]] = []
                for row in tbl.rows:
                    rows_data.append([cell.text.strip() for cell in row.cells])
                if rows_data:
                    table_count += 1
                    parts.append("\n" + _format_markdown_table(rows_data) + "\n")
    except Exception as exc:
        logger.warning(f"python-docx 파싱 폴백 실행 ({path.name}): {exc}")
        try:
            with zipfile.ZipFile(path, "r") as zf:
                if "word/document.xml" in zf.namelist():
                    xml_bytes = zf.read("word/document.xml")
                    root = ET.fromstring(xml_bytes)
                    for p_elem in root.iter():
                        if p_elem.tag.endswith("}p"):
                            texts = [t.text for t in p_elem.iter() if t.tag.endswith("}t") and t.text]
                            if texts:
                                parts.append("".join(texts))
        except Exception as inner_exc:
            parts.append(f"DOCX 추출 오류: {inner_exc}")

    return _wrap_with_frontmatter(
        path.stem,
        "DOCX",
        "\n\n".join(parts),
        {"paragraphs": para_count, "tables": table_count},
    )


# =====================================================================
# 3. HWP (v5.0 OLE2) 및 HWPX (OWPML ZIP) 추출기
# =====================================================================

# HWP 5.0 HWPTAG_PARA_TEXT 내 16바이트(8 uint16)를 차지하는 확장/인라인 제어문자 코드
_HWP_EXTENDED_CONTROLS = {
    1, 2, 3, 4, 5, 6, 7, 8, 9,
    11, 12, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23,
}


def _decode_hwp_para_text(payload: bytes) -> str:
    """HWP 5.0 HWPTAG_PARA_TEXT 레코드 바이트에서 제어문자를 제외한 순수 유니코드 텍스트를 복원합니다."""
    u16_count = len(payload) // 2
    if u16_count == 0:
        return ""
    codes = struct.unpack(f"<{u16_count}H", payload[: u16_count * 2])
    chars: List[str] = []
    idx = 0
    while idx < u16_count:
        code = codes[idx]
        if code == 0:
            break
        elif code in _HWP_EXTENDED_CONTROLS:
            if code == 9:
                chars.append("\t")
            idx += 8
            continue
        elif code in (10, 13):
            chars.append("\n")
        elif code == 24:
            chars.append("-")
        elif code in (30, 31):
            chars.append(" ")
        elif code >= 32:
            chars.append(chr(code))
        idx += 1
    return "".join(chars).strip()


def _parse_hwp5_section_stream(raw_stream: bytes, is_compressed: bool) -> List[str]:
    if is_compressed:
        try:
            data = zlib.decompress(raw_stream, -15)
        except Exception:
            try:
                data = zlib.decompress(raw_stream)
            except Exception:
                return []
    else:
        data = raw_stream

    paragraphs: List[str] = []
    pos = 0
    total = len(data)
    HWPTAG_PARA_TEXT = 67

    while pos + 4 <= total:
        header = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        tag_id = header & 0x3FF
        size = (header >> 20) & 0xFFF
        if size == 0xFFF:
            if pos + 4 > total:
                break
            size = struct.unpack_from("<I", data, pos)[0]
            pos += 4

        if pos + size > total:
            break

        payload = data[pos : pos + size]
        pos += size

        if tag_id == HWPTAG_PARA_TEXT and payload:
            para = _decode_hwp_para_text(payload)
            if para:
                paragraphs.append(para)

    return paragraphs


def _extract_hwpx_zip(path: Path) -> str:
    sections_output: List[str] = []
    with zipfile.ZipFile(path, "r") as zf:
        names = sorted(
            [
                n
                for n in zf.namelist()
                if re.match(r"^Contents/section\d+\.xml$", n, re.IGNORECASE)
            ]
        )
        if not names:
            names = [n for n in zf.namelist() if n.lower().endswith(".xml")]

        for sec_idx, name in enumerate(names, start=1):
            try:
                xml_bytes = zf.read(name)
                root = ET.fromstring(xml_bytes)
            except Exception:
                continue

            sec_lines: List[str] = []
            for elem in root.iter():
                tag = elem.tag.split("}")[-1].lower()
                if tag == "p":
                    runs = [
                        t.text
                        for t in elem.iter()
                        if t.tag.split("}")[-1].lower() == "t" and t.text
                    ]
                    if runs:
                        line = "".join(runs).strip()
                        if line:
                            sec_lines.append(line)
            if sec_lines:
                if len(names) > 1:
                    sections_output.append(f"## [섹션 {sec_idx}]")
                sections_output.extend(sec_lines)

        if not sections_output and "Preview/PrvText.txt" in zf.namelist():
            prv = decode_bytes_with_fallback(zf.read("Preview/PrvText.txt"))
            sections_output.append(prv)

    return _wrap_with_frontmatter(
        path.stem,
        get_document_format_label(path),
        "\n\n".join(sections_output),
    )


def _extract_hwp(path: Path) -> str:
    if zipfile.is_zipfile(path):
        return _extract_hwpx_zip(path)

    import olefile

    if not olefile.isOleFile(str(path)):
        # HWPML 또는 텍스트형 HWP인 경우
        raw_text = decode_bytes_with_fallback(path.read_bytes())
        if "<" in raw_text and ">" in raw_text:
            _, body = _extract_html(raw_text, path.stem)
            return _wrap_with_frontmatter(path.stem, "HWP", body)
        return _wrap_with_frontmatter(path.stem, "HWP", raw_text)

    sections_md: List[str] = []
    with olefile.OleFileIO(str(path)) as ole:
        is_compressed = True
        if ole.exists("FileHeader"):
            hdr = ole.openstream("FileHeader").read()
            if len(hdr) >= 40:
                flags = struct.unpack_from("<I", hdr, 36)[0]
                is_compressed = bool(flags & 0x01)

        entries = ole.listdir()
        body_sections = sorted(
            [
                e
                for e in entries
                if len(e) == 2 and e[0] == "BodyText" and e[1].startswith("Section")
            ],
            key=lambda x: int(re.sub(r"\D", "", x[1]) or "0"),
        )

        for idx, sec_entry in enumerate(body_sections, start=1):
            raw_stream = ole.openstream(sec_entry).read()
            paras = _parse_hwp5_section_stream(raw_stream, is_compressed)
            if paras:
                if len(body_sections) > 1:
                    sections_md.append(f"## [섹션 {idx}]")
                sections_md.append("\n\n".join(paras))

        # 배포용 문서(ViewText) 등으로 BodyText가 비어있다면 PrvText(미리보기 텍스트) 폴백
        if not sections_md and ole.exists("PrvText"):
            prv_bytes = ole.openstream("PrvText").read()
            prv_text = prv_bytes.decode("utf-16le", errors="replace").strip()
            if prv_text:
                sections_md.append("## [미리보기 텍스트 (PrvText)]")
                sections_md.append(prv_text)

    return _wrap_with_frontmatter(
        path.stem,
        "HWP",
        "\n\n".join(sections_md),
        {"sections": len(body_sections)},
    )


# =====================================================================
# 4. XLSX / XLS 스프레드시트 추출기
# =====================================================================

def _extract_xls_xlrd(path: Path) -> str:
    import sheet_view
    sheets = sheet_view._read_xlrd(path)
    blocks, total_rows = [], 0
    for sh in sheets:
        rows = sh["rows"]
        if not rows:
            continue
        total_rows += len(rows)
        blocks.append(f"## [시트: {sh['name']}]")
        header, data_rows = rows[0], rows[1:]
        if not data_rows:
            blocks.append(_format_markdown_table([header]))
            continue
        for idx in range(0, len(data_rows), 50):
            batch = data_rows[idx: idx + 50]
            if len(data_rows) > 50:
                blocks.append(f"### {sh['name']} (행 {idx + 1} ~ {idx + len(batch)})")
            blocks.append(_format_markdown_table([header] + batch))
            blocks.append("")
    return _wrap_with_frontmatter(path.stem, "XLS", "\n\n".join(blocks), {"sheets": len(sheets), "rows": total_rows})


def _extract_xlsx(path: Path) -> str:
    if path.suffix.lower() == ".xls" and not zipfile.is_zipfile(path):
        raw = path.read_bytes()
        if b"<table" in raw[:4096].lower() or b"<html" in raw[:4096].lower():
            title, body = _extract_html(decode_bytes_with_fallback(raw), path.stem)
            return _wrap_with_frontmatter(title or path.stem, "XLS", body)
        try:   # 예전 .xls(Excel 97–2003): xlrd로 시트·칸 그대로(예전엔 바이너리에서 글자만 훑었다)
            return _extract_xls_xlrd(path)
        except Exception as exc:
            logger.warning(f"xlrd로 열지 못해 글자만 훑습니다 ({path.name}): {exc}")
            return _extract_legacy_ole_office(path)

    sheets = None
    try:
        sheets = _xlsx_sheets_calamine(path)
    except Exception as exc:
        logger.info(f"calamine으로 못 읽어 openpyxl로 ({path.name}): {exc}")
    if sheets is None:
        import openpyxl
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        try:
            sheets = [(name, [list(r) for r in wb[name].iter_rows(values_only=True)]) for name in wb.sheetnames]
        finally:
            wb.close()
    sheet_blocks: List[str] = []
    total_rows = 0

    for sheet_name, sheet_rows in sheets:
        rows: List[List[str]] = []
        for row in sheet_rows:
            str_row = [
                "" if cell is None else str(cell).strip()
                for cell in row[:40]
            ]
            while str_row and str_row[-1] == "":
                str_row.pop()
            if any(str_row):
                rows.append(str_row)

        if not rows:
            continue

        total_rows += len(rows)
        sheet_blocks.append(f"## [시트: {sheet_name}]")
        header = rows[0]
        data_rows = rows[1:]
        if not data_rows:
            sheet_blocks.append(_format_markdown_table([header]))
            continue

        chunk_size = 50
        for idx in range(0, len(data_rows), chunk_size):
            batch = data_rows[idx : idx + chunk_size]
            if len(data_rows) > chunk_size:
                sheet_blocks.append(f"### {sheet_name} (행 {idx + 1} ~ {idx + len(batch)})")
            sheet_blocks.append(_format_markdown_table([header] + batch))
            sheet_blocks.append("")

    return _wrap_with_frontmatter(
        path.stem,
        "XLSX",
        "\n\n".join(sheet_blocks),
        {"sheets": len(sheets), "rows": total_rows},
    )


def _calamine_value(v):
    """calamine 값을 openpyxl(data_only)과 같은 꼴로 — 추출 글이 한 글자라도 달라지면 임베딩 캐시를 못 써 다시 계산한다.
    정수는 1.0이 아니라 1, 날짜만 있는 칸은 자정 datetime, 빈 칸은 None"""
    if v == "" or v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, float) and v.is_integer() and abs(v) < 2 ** 53:
        return int(v)
    if isinstance(v, _dt.date) and not isinstance(v, _dt.datetime):
        return _dt.datetime(v.year, v.month, v.day)
    return v


def _xlsx_sheets_calamine(path: Path):
    """python-calamine(Rust로 짠 엑셀 읽기, 미리 빌드된 휠)으로 시트마다 행 — openpyxl보다 약 5배 빠르다(3만 행 1.37초 → 0.25초).
    없거나 못 읽으면 None/예외 → openpyxl로"""
    try:
        from python_calamine import CalamineWorkbook
    except ImportError:
        return None
    wb = CalamineWorkbook.from_path(str(path))
    out = []
    try:
        for name in wb.sheet_names:
            rows = wb.get_sheet_by_name(name).to_python(skip_empty_area=False)
            out.append((name, [[_calamine_value(v) for v in r[:40]] for r in rows]))
    finally:
        try:
            wb.close()
        except Exception:
            pass
    return out


# =====================================================================
# 5. PDF 추출기
# =====================================================================

def _pdf_pages_pdfium(path: Path, max_pages: int):
    """pypdfium2(크롬의 PDF 엔진, C): pypdf보다 수 배~수십 배 빠르다(930쪽 사전 50쪽: 28.7초 → 1초)"""
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(str(path))
    try:
        total = len(doc)
        for i in range(min(total, max_pages)):
            page = doc[i]
            try:
                tp = page.get_textpage()
                try:
                    yield total, i, (tp.get_text_bounded() or "").replace("\r\n", "\n").replace("\r", "\n")
                finally:
                    tp.close()
            finally:
                page.close()
    finally:
        doc.close()


def _pdf_pages_pypdf(path: Path, max_pages: int):
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    from pypdf import PdfReader
    reader = PdfReader(str(path), strict=False)
    total = len(reader.pages)
    for i in range(min(total, max_pages)):
        try:
            txt = reader.pages[i].extract_text() or ""
        except Exception as exc:
            txt = f"*(페이지 {i + 1} 텍스트 추출 오류: {exc})*"
        yield total, i, txt


def _extract_pdf(path: Path, max_pages: int = 1_000_000, max_chars: int = 1_000_000_000) -> str:
    """쪽마다 '## [페이지 n / 전체]' 제목을 붙인다(조각 나누기가 쪽 경계·머리말을 다룬다 — note_parser).
    예전 한도(50쪽·8만 자 → 300쪽·40만 자)는 긴 PDF의 뒷부분을 검색에서 뺐다 — 이제 전부 읽는다"""
    page_blocks: List[str] = []
    total_pages = 0
    try:
        pages = list(_pdf_pages_pdfium(path, max_pages))
    except Exception as exc:   # pypdfium2가 못 여는 PDF는 예전 방식으로
        logger.warning(f"pypdfium2로 열지 못해 pypdf로 읽습니다 ({path.name}): {exc}")
        pages = list(_pdf_pages_pypdf(path, max_pages))
    accumulated_chars = 0
    for total_pages, idx, txt in pages:
        page_num = idx + 1
        txt = txt.strip()
        if txt:
            page_blocks.append(f"## [페이지 {page_num} / {total_pages}]\n\n{txt}")
            accumulated_chars += len(txt)
            if accumulated_chars >= max_chars:
                if page_num < total_pages:
                    page_blocks.append(
                        f"> *(참고: 본문 용량 제한으로 전체 {total_pages}페이지 중 {page_num}페이지까지만 추출되었습니다.)*"
                    )
                break
    else:
        if total_pages > max_pages:
            page_blocks.append(
                f"> *(참고: 빠른 인덱싱을 위해 전체 {total_pages}페이지 중 앞부분 {max_pages}페이지까지만 추출되었습니다.)*"
            )

    return _wrap_with_frontmatter(
        path.stem,
        "PDF",
        "\n\n".join(page_blocks),
        {"pages": total_pages},
    )


# =====================================================================
# 6. EPUB 전자책 추출기
# =====================================================================

def _extract_epub(path: Path) -> str:
    chapters: List[str] = []
    book_title = path.stem

    with zipfile.ZipFile(path, "r") as zf:
        namelist = zf.namelist()
        opf_path: Optional[str] = None

        if "META-INF/container.xml" in namelist:
            try:
                container_root = ET.fromstring(zf.read("META-INF/container.xml"))
                for elem in container_root.iter():
                    if elem.tag.endswith("rootfile") and elem.attrib.get("full-path"):
                        opf_path = elem.attrib["full-path"]
                        break
            except Exception:
                pass

        if not opf_path:
            opf_candidates = [n for n in namelist if n.lower().endswith(".opf")]
            if opf_candidates:
                opf_path = opf_candidates[0]

        ordered_html_files: List[str] = []
        if opf_path and opf_path in namelist:
            try:
                opf_dir = Path(opf_path).parent.as_posix()
                if opf_dir == ".":
                    opf_dir = ""
                opf_root = ET.fromstring(zf.read(opf_path))

                for elem in opf_root.iter():
                    tag = elem.tag.split("}")[-1].lower()
                    if tag == "title" and elem.text and elem.text.strip():
                        book_title = elem.text.strip()
                        break

                manifest: Dict[str, str] = {}
                spine_ids: List[str] = []
                for elem in opf_root.iter():
                    tag = elem.tag.split("}")[-1].lower()
                    if tag == "item":
                        item_id = elem.attrib.get("id", "")
                        href = elem.attrib.get("href", "")
                        media = elem.attrib.get("media-type", "")
                        if item_id and href and ("html" in media or href.lower().endswith((".xhtml", ".html", ".htm"))):
                            full_href = f"{opf_dir}/{href}".lstrip("/") if opf_dir else href
                            manifest[item_id] = full_href
                    elif tag == "itemref":
                        idref = elem.attrib.get("idref", "")
                        if idref:
                            spine_ids.append(idref)

                for sid in spine_ids:
                    target = manifest.get(sid)
                    if target and target in namelist:
                        ordered_html_files.append(target)
            except Exception as exc:
                logger.warning(f"EPUB OPF 파싱 폴백 ({path.name}): {exc}")

        if not ordered_html_files:
            ordered_html_files = sorted(
                [
                    n
                    for n in namelist
                    if n.lower().endswith((".xhtml", ".html", ".htm"))
                    and "nav" not in Path(n).stem.lower()
                ]
            )

        for idx, html_file in enumerate(ordered_html_files, start=1):
            try:
                raw_html = decode_bytes_with_fallback(zf.read(html_file))
                ch_title, ch_body = _extract_html(raw_html, f"챕터 {idx}")
                ch_body = ch_body.strip()
                if not ch_body:
                    continue
                header_label = ch_title if ch_title and ch_title != book_title else f"챕터 {idx}"
                chapters.append(f"## [{header_label}]\n\n{ch_body}")
            except Exception:
                continue

    return _wrap_with_frontmatter(
        book_title,
        "EPUB",
        "\n\n".join(chapters),
        {"chapters": len(chapters)},
    )


# =====================================================================
# 7. MOBI / AZW / AZW3 (PalmDOC LZ77 & HTML) 추출기
# =====================================================================

def _decompress_palmdoc_lz77(data: bytes) -> bytes:
    """PalmDOC LZ77 압축 레코드를 순수 파이썬으로 고속 해제합니다."""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        c = data[i]
        i += 1
        if c == 0x00:
            out.append(0x00)
        elif 0x01 <= c <= 0x08:
            out.extend(data[i : i + c])
            i += c
        elif 0x09 <= c <= 0x7F:
            out.append(c)
        elif 0x80 <= c <= 0xBF:
            if i >= n:
                break
            c2 = data[i]
            i += 1
            pair = ((c << 8) | c2) & 0x3FFF
            distance = pair >> 3
            length = (pair & 0x07) + 3
            if distance == 0 or distance > len(out):
                continue
            for _ in range(length):
                out.append(out[-distance])
        else:  # 0xC0 <= c <= 0xFF: 공백(' ') + (c ^ 0x80) 아스키 문자
            out.append(0x20)
            out.append(c ^ 0x80)
    return bytes(out)


def _trim_mobi_trailing_entries(record: bytes, extra_flags: int) -> bytes:
    if not extra_flags or not record:
        return record
    # 상위 비트들: 가변 길이 뒤쪽 엔트리 제거
    flags = extra_flags >> 1
    while flags:
        if flags & 1:
            # 뒤에서부터 variable-width integer 크기 읽기
            size = 0
            shift = 0
            pos = len(record) - 1
            while pos >= 0:
                b = record[pos]
                size |= (b & 0x7F) << shift
                shift += 7
                pos -= 1
                if b & 0x80:
                    break
            if 0 < size <= len(record):
                record = record[:-size]
        flags >>= 1
    # 최하위 비트(bit 0): multibyte character overlap
    if extra_flags & 1 and record:
        trim_count = (record[-1] & 0x03) + 1
        if trim_count <= len(record):
            record = record[:-trim_count]
    return record


def _extract_mobi(path: Path) -> str:
    raw = path.read_bytes()
    if len(raw) < 78:
        return _wrap_with_frontmatter(path.stem, "MOBI", decode_bytes_with_fallback(raw))

    pdb_name = raw[:32].split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()
    num_records = struct.unpack_from(">H", raw, 76)[0]
    if num_records == 0 or 78 + num_records * 8 > len(raw):
        return _wrap_with_frontmatter(path.stem, "MOBI", decode_bytes_with_fallback(raw))

    offsets: List[int] = []
    for i in range(num_records):
        rec_offset = struct.unpack_from(">I", raw, 78 + i * 8)[0]
        offsets.append(rec_offset)
    offsets.append(len(raw))

    rec0 = raw[offsets[0] : offsets[1]]
    if len(rec0) < 16:
        return _wrap_with_frontmatter(path.stem, "MOBI", decode_bytes_with_fallback(raw))

    compression, _unused, _text_len, text_rec_count, _rec_size = struct.unpack_from(
        ">HHIHH", rec0, 0
    )

    encoding = "utf-8"
    book_title = pdb_name or path.stem
    extra_flags = 0

    if len(rec0) >= 32 and rec0[16:20] == b"MOBI":
        mobi_hdr_len = struct.unpack_from(">I", rec0, 20)[0]
        codepage = struct.unpack_from(">I", rec0, 28)[0]
        if codepage == 1252:
            encoding = "cp1252"
        elif codepage == 949:
            encoding = "cp949"
        elif codepage == 65001:
            encoding = "utf-8"

        if len(rec0) >= 92:
            full_name_offset, full_name_len = struct.unpack_from(">II", rec0, 84)
            if 0 < full_name_len < 512 and full_name_offset + full_name_len <= len(rec0):
                extracted_title = (
                    rec0[full_name_offset : full_name_offset + full_name_len]
                    .decode(encoding, errors="ignore")
                    .strip()
                )
                if extracted_title:
                    book_title = extracted_title

        if mobi_hdr_len >= 0xE4 and len(rec0) >= 16 + 0xE4:
            extra_flags = struct.unpack_from(">H", rec0, 16 + 0xE2)[0]

    max_rec = min(num_records - 1, max(1, text_rec_count))
    decompressed_chunks: List[bytes] = []

    for r_idx in range(1, max_rec + 1):
        rec_bytes = raw[offsets[r_idx] : offsets[r_idx + 1]]
        rec_bytes = _trim_mobi_trailing_entries(rec_bytes, extra_flags)
        if compression == 1:
            decompressed_chunks.append(rec_bytes)
        elif compression == 2:
            decompressed_chunks.append(_decompress_palmdoc_lz77(rec_bytes))
        else:
            decompressed_chunks.append(rec_bytes)

    joined_bytes = b"".join(decompressed_chunks)
    try:
        decoded_text = joined_bytes.decode(encoding, errors="replace")
    except Exception:
        decoded_text = decode_bytes_with_fallback(joined_bytes)

    _, body_md = _extract_html(decoded_text, book_title)
    return _wrap_with_frontmatter(
        book_title,
        get_document_format_label(path),
        body_md,
        {"records": max_rec},
    )


# =====================================================================
# 8. PPTX 프레젠테이션 추출기
# =====================================================================

def _extract_pptx(path: Path) -> str:
    slides_md: List[str] = []
    with zipfile.ZipFile(path, "r") as zf:
        slide_files = sorted(
            [
                n
                for n in zf.namelist()
                if re.match(r"^ppt/slides/slide\d+\.xml$", n, re.IGNORECASE)
            ],
            key=lambda x: int(re.sub(r"\D", "", x) or "0"),
        )
        for idx, s_file in enumerate(slide_files, start=1):
            try:
                root = ET.fromstring(zf.read(s_file))
                paras: List[str] = []
                for elem in root.iter():
                    if elem.tag.endswith("}p"):
                        texts = [
                            t.text
                            for t in elem.iter()
                            if t.tag.endswith("}t") and t.text
                        ]
                        if texts:
                            line = "".join(texts).strip()
                            if line:
                                paras.append(f"- {line}")
                if paras:
                    slides_md.append(f"## [슬라이드 {idx}]\n\n" + "\n".join(paras))
            except Exception:
                continue

    return _wrap_with_frontmatter(
        path.stem,
        "PPTX",
        "\n\n".join(slides_md),
        {"slides": len(slide_files)},
    )


# =====================================================================
# 통합 추출 및 디스크 캐시 매니저
# =====================================================================

# 형식별 추출 판 — 추출 방식이나 한도를 바꾸면 올린다(그 형식의 예전 캐시는 다시 뽑는다)
EXTRACT_VERSION = {".pdf": 2, ".xlsx": 3, ".xlsm": 3, ".xls": 4}   # xls 4: 예전 형식을 xlrd로
# 예전 한도로 잘린 추출본 — 이 표시가 있으면 캐시를 버리고 다시 뽑는다(형식마다 판을 올리면 멀쩡한 것까지 다시 뽑는다)
_TRUNCATED_MARKS = ("(대용량 문서 본문 일부 생략)", "까지만 추출되었습니다.)")
CACHE_MAX_BYTES = 64_000_000   # 예전 2MB — 넘는 긴 문서의 추출본은 저장도 못 하고 매번 다시 뽑았다


class DocumentExtractionCache:
    """바이너리 문서의 텍스트 추출 결과를 mtime/size 기반으로 캐싱하여 반복 조회 및 동기화 속도를 높입니다."""

    def __init__(self, cache_dir: Optional[Path] = None):
        self.cache_dir = cache_dir
        self._mem_cache: Dict[str, Tuple[int, int, str]] = {}

    def set_cache_dir(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _disk_cache_path(self, key_str: str) -> Optional[Path]:
        if not self.cache_dir:
            return None
        digest = hashlib.sha256(key_str.encode("utf-8")).hexdigest()[:24]
        return self.cache_dir / f"{digest}.json"

    def has_cached_text(self, path: Path) -> bool:
        """파일 내용을 읽지 않고 추출 캐시 파일(또는 메모리 캐시)이 존재하는지 빠르게 확인합니다."""
        ext = path.suffix.lower()
        if ext in {".md", ".markdown"}:
            return True
        abs_key = str(path.resolve())
        if abs_key in self._mem_cache:
            return True
        disk_path = self._disk_cache_path(abs_key)
        return bool(disk_path and disk_path.exists() and disk_path.stat().st_size <= CACHE_MAX_BYTES)

    def peek_cached_text(self, path: Path) -> Optional[str]:
        """추출 작업을 수행하지 않고 메모리/디스크 캐시에 유효한 추출본이 있는지만 즉시 확인합니다."""
        ext = path.suffix.lower()
        if ext in {".md", ".markdown"}:
            try:
                return _extract_txt(path)
            except Exception:
                return None

        try:
            stat = path.stat()
        except Exception:
            return None
        mtime_ns = getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1e9))
        size = stat.st_size
        abs_key = str(path.resolve())

        cached = self._mem_cache.get(abs_key)
        if cached and cached[0] == mtime_ns and cached[1] == size:
            return cached[2]

        disk_path = self._disk_cache_path(abs_key)
        if disk_path and disk_path.exists():
            try:
                if disk_path.stat().st_size > CACHE_MAX_BYTES:
                    disk_path.unlink(missing_ok=True)
                    return None
                payload = json.loads(disk_path.read_text(encoding="utf-8"))
                if (payload.get("mtime_ns") == mtime_ns and payload.get("size") == size
                        and payload.get("v", 1) == EXTRACT_VERSION.get(ext, 1)):
                    content = payload.get("content", "")
                    if content and not any(m in content for m in _TRUNCATED_MARKS):
                        content = re.sub(r"[\ud800-\udfff]", "", content)
                        self._mem_cache[abs_key] = (mtime_ns, size, content)
                        return content
            except Exception:
                pass
        return None

    def extract_text(self, path: Path) -> str:
        cached = self.peek_cached_text(path)
        if cached is not None:
            return cached

        ext = path.suffix.lower()
        if ext in {".md", ".markdown"}:
            return _extract_txt(path)

        stat = path.stat()
        mtime_ns = getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1e9))
        size = stat.st_size
        abs_key = str(path.resolve())
        disk_path = self._disk_cache_path(abs_key)

        content = extract_document_to_markdown(path)
        self._mem_cache[abs_key] = (mtime_ns, size, content)

        if disk_path:
            try:
                disk_path.write_text(
                    json.dumps(
                        {
                            "path": abs_key,
                            "mtime_ns": mtime_ns,
                            "size": size,
                            "v": EXTRACT_VERSION.get(ext, 1),
                            "content": content,
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
            except Exception:
                pass

        return content


_DEFAULT_CACHE = DocumentExtractionCache()


def configure_extraction_cache(cache_dir: Path) -> None:
    _DEFAULT_CACHE.set_cache_dir(cache_dir)


def has_cached_document_content(path: Path) -> bool:
    """파일 내용을 디스크에서 읽지 않고 추출 캐시가 존재하는지 빠르게 확인합니다."""
    return _DEFAULT_CACHE.has_cached_text(path)


def peek_cached_document_content(path: Path) -> Optional[str]:
    """디스크/메모리 캐시에 이미 추출된 내용이 있으면 반환하고, 없으면 None을 즉시 반환합니다."""
    return _DEFAULT_CACHE.peek_cached_text(path)


def read_document_content(path: Path) -> str:
    """모든 지원 문서 포맷(.md, .txt, .docx, .hwp, .hwpx, .xlsx, .pdf, .epub, .mobi 등)을 마크다운 텍스트로 읽어옵니다."""
    return _DEFAULT_CACHE.extract_text(path)


def _extract_subtitle(path: Path) -> str:
    raw = decode_bytes_with_fallback(path.read_bytes())
    ext = path.suffix.lower()
    if ext == ".smi":
        text = re.sub(r"(?is)<head>.*?</head>", "", raw)
        text = re.sub(r"(?is)<style>.*?</style>", "", text)
        text = re.sub(r"(?is)<!--.*?-->", "", text)
        text = re.sub(r"(?i)<br\s*/?>", "\n", text)
        text = re.sub(r"(?i)</?(?:sync|p|body|sami)\b[^>]*>", "\n", text)
        text = re.sub(r"<[^>]+>", "", text)
        text = html.unescape(text)
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines()]
        lines = [ln for ln in lines if ln and ln.lower() != "&nbsp;"]
        return _wrap_with_frontmatter(path.stem, "SMI", "\n".join(lines))
    lines: List[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.isdigit() or "-->" in s:
            continue
        s = re.sub(r"<[^>]+>", "", s).strip()
        if s:
            lines.append(s)
    return _wrap_with_frontmatter(path.stem, "SRT", "\n".join(lines))


def _extract_legacy_ole_office(path: Path) -> str:
    """구형 MS Office(.doc, .ppt) OLE 바이너리에서 유니코드/한글 텍스트 스트림을 복원합니다."""
    raw = path.read_bytes()
    if zipfile.is_zipfile(io.BytesIO(raw)):
        try:
            with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
                names = set(zf.namelist())
                if "word/document.xml" in names:
                    return _extract_docx(path)
                if any(n.startswith("ppt/slides/") for n in names):
                    return _extract_pptx(path)
        except Exception:
            pass

    scan_bytes = raw[: 2 * 1024 * 1024]
    chunks: List[str] = []
    try:
        u16_text = scan_bytes.decode("utf-16le", errors="ignore")
        for m in re.finditer(r"[가-힣A-Za-z0-9\s.,?!:;()\[\]\-\"'/]{10,}", u16_text):
            seg = re.sub(r"\s+", " ", m.group(0)).strip()
            if len(seg) >= 10 and re.search(r"[가-힣A-Za-z]{3,}", seg):
                chunks.append(seg)
                if len(chunks) >= 300:
                    break
    except Exception:
        pass

    for m in re.finditer(rb"[\x20-\x7e\r\n\t]{16,}", scan_bytes):
        try:
            ascii_txt = m.group(0).decode("ascii", errors="ignore").strip()
            if len(ascii_txt) >= 16 and not re.match(r"^[A-Za-z0-9+/=_.\-]+$", ascii_txt):
                chunks.append(ascii_txt)
                if len(chunks) >= 400:
                    break
        except Exception:
            continue

    body = "\n\n".join(chunks[:400])
    return _wrap_with_frontmatter(path.stem, get_document_format_label(path), body)


def _extract_code(path: Path) -> str:
    """코드는 그대로(머리말을 붙이지 않는다 — 화면이 코드로 보여 주고, 조각은 note_parser가 함수 단위로 나눈다)"""
    raw = path.read_bytes()
    cut = len(raw) > CODE_MAX_BYTES
    text = decode_bytes_with_fallback(raw[:CODE_MAX_BYTES])
    lines = text.splitlines()
    if lines and sum(len(l) for l in lines) / len(lines) > 400:   # 한 줄이 아주 긴 압축(minified) 파일
        text = text[:4000]
        cut = True
    if cut:
        text += "\n\n# … (파일이 커서 앞부분만 읽었습니다)\n"
    return text


def _extract_ipynb(path: Path) -> str:
    """주피터 노트북: 셀을 순서대로(마크다운 셀은 주석으로) — 파이썬 코드처럼 조각낸다"""
    data = json.loads(decode_bytes_with_fallback(path.read_bytes()))
    out = []
    for i, cell in enumerate(data.get("cells", []), 1):
        src = "".join(cell.get("source", [])) if isinstance(cell.get("source"), list) else str(cell.get("source", ""))
        if not src.strip():
            continue
        if cell.get("cell_type") == "code":
            out.append(f"# %% [셀 {i}]\n{src}")
        else:
            out.append(f"# %% [셀 {i} · 설명]\n" + "\n".join("# " + ln for ln in src.splitlines()))
    return "\n\n".join(out)


def extract_document_to_markdown(path: Path) -> str:
    ext = path.suffix.lower()
    try:
        if ext == ".ipynb":
            return _extract_ipynb(path)
        if ext in CODE_LANGUAGES:
            return _extract_code(path)
        if ext in {".md", ".markdown", ".txt", ".json", ".yaml", ".yml", ".log", ".ini"}:
            return _extract_txt(path)
        if ext in {".smi", ".srt"}:
            return _extract_subtitle(path)
        if ext in {".csv", ".tsv"}:
            return _extract_csv(path)
        if ext in {".html", ".htm"}:
            raw_html = decode_bytes_with_fallback(path.read_bytes())
            title, body = _extract_html(raw_html, path.stem)
            return _wrap_with_frontmatter(title or path.stem, "HTML", body)
        if ext == ".rtf":
            return _extract_rtf(path)
        if ext == ".docx":
            return _extract_docx(path)
        if ext in {".doc", ".ppt"}:
            return _extract_legacy_ole_office(path)
        if ext in {".hwp", ".hwpx"}:
            return _extract_hwp(path)
        if ext in {".xlsx", ".xlsm", ".xls"}:
            return _extract_xlsx(path)
        if ext == ".pdf":
            return _extract_pdf(path)
        if ext == ".epub":
            return _extract_epub(path)
        if ext in {".mobi", ".azw", ".azw3"}:
            return _extract_mobi(path)
        if ext == ".fb2":
            import doc_render
            return _wrap_with_frontmatter(path.stem, "FB2", doc_render.fb2_markdown(path))
        if ext == ".pptx":
            return _extract_pptx(path)
        return _extract_txt(path)
    except Exception as exc:
        logger.error(f"문서 텍스트 추출 실패 ({path}): {exc}", exc_info=True)
        return _wrap_with_frontmatter(
            path.stem,
            get_document_format_label(path),
            f"⚠️ **`{path.name}` 문서에서 텍스트를 추출하는 중 오류가 발생했습니다.**\n\n- 오류 상세: `{exc}`",
        )
