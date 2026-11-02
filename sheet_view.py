"""표 문서(xlsx·xlsm·xls·csv·tsv)를 화면에 표로 보여 주려고 시트·행을 그대로 읽는다(2026-11-02, 사용자: "읽기 모드에서 제대로 볼 수 있게").

색인용 추출(document_extractor)은 표를 50행씩 마크다운으로 바꾸지만, 화면은 그 마크다운을 표로 그리지 못해 '| a | b |' 줄만 보였다.
여기서는 원본을 시트·행·칸 그대로 읽어 /api/notes/sheet가 몇백 행씩 나눠 준다(화면이 엑셀처럼 그린다).
- xlsx·xlsm(그리고 실제로는 zip인 .xls): openpyxl(읽기 전용, 수식 대신 계산된 값)
- 예전 .xls(Excel 97–2003): xlrd — 날짜 칸은 날짜로
- HTML로 저장된 .xls: 표마다 시트 하나
- csv·tsv: 글자 인코딩을 맞춰 읽고, csv는 구분자(, ; 탭 |)를 알아낸다
읽은 결과는 파일(경로·수정 시각·크기)마다 기억한다(최근 3개).
"""
import csv
import datetime as _dt
import io
import threading
import zipfile
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List

SHEET_EXTS = {".xlsx", ".xlsm", ".xls", ".csv", ".tsv"}
_cache: "OrderedDict[tuple, List[Dict]]" = OrderedDict()
_lock = threading.Lock()


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() and abs(v) < 1e15 else f"{v:.10g}"
    if isinstance(v, _dt.datetime):
        return v.strftime("%Y-%m-%d") if (v.hour, v.minute, v.second) == (0, 0, 0) else v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, (_dt.date, _dt.time)):
        return v.isoformat()
    return str(v)


def _trim(rows: List[List[str]]) -> List[List[str]]:
    """끝의 빈 행·빈 칸을 걷는다(서식만 있는 칸 때문에 수천 칸이 비어 오는 시트가 흔하다)"""
    while rows and not any(c.strip() for c in rows[-1]):
        rows.pop()
    width = max((max((i + 1 for i, c in enumerate(r) if c.strip()), default=0) for r in rows), default=0)
    return [r[:width] + [""] * (width - len(r[:width])) for r in rows]


def _read_openpyxl(path: Path) -> List[Dict]:
    import openpyxl
    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        out = []
        for ws in wb.worksheets:
            rows = [[_cell(v) for v in row] for row in ws.iter_rows(values_only=True)]
            out.append({"name": ws.title, "rows": _trim(rows)})
        return out
    finally:
        wb.close()


def _read_xlrd(path: Path) -> List[Dict]:
    import xlrd
    book = xlrd.open_workbook(str(path), on_demand=True)
    out = []
    try:
        for sh in book.sheets():
            rows = []
            for r in range(sh.nrows):
                row = []
                for c in range(sh.ncols):
                    cell = sh.cell(r, c)
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        try:
                            row.append(_cell(xlrd.xldate_as_datetime(cell.value, book.datemode)))
                            continue
                        except Exception:
                            pass
                    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
                        row.append(_cell(bool(cell.value)))
                    else:
                        row.append(_cell(cell.value))
                rows.append(row)
            out.append({"name": sh.name, "rows": _trim(rows)})
    finally:
        book.release_resources()
    return out


def _read_html_tables(raw: bytes) -> List[Dict]:
    from bs4 import BeautifulSoup
    from document_extractor import decode_bytes_with_fallback
    soup = BeautifulSoup(decode_bytes_with_fallback(raw), "html.parser")
    out = []
    for i, t in enumerate(soup.find_all("table"), 1):
        rows = [[" ".join(td.get_text(" ", strip=True).split()) for td in tr.find_all(["td", "th"])] for tr in t.find_all("tr")]
        out.append({"name": f"표 {i}", "rows": _trim(rows)})
    return out


def _read_csv(path: Path) -> List[Dict]:
    from document_extractor import decode_bytes_with_fallback
    text = decode_bytes_with_fallback(path.read_bytes())
    if path.suffix.lower() == ".tsv":
        delim = "\t"
    else:
        try:
            delim = csv.Sniffer().sniff(text[:20000], delimiters=",;\t|").delimiter
        except csv.Error:
            delim = ","
    rows = [list(r) for r in csv.reader(io.StringIO(text), delimiter=delim)]
    return [{"name": path.name, "rows": _trim(rows)}]


def load(path: Path) -> List[Dict]:
    """[{name, rows}] — 파일이 바뀌지 않았으면 기억해 둔 것"""
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    ext = path.suffix.lower()
    if ext in (".csv", ".tsv"):
        sheets = _read_csv(path)
    elif ext == ".xls" and not zipfile.is_zipfile(path):
        raw = path.read_bytes()
        head = raw[:4096].lower()
        sheets = _read_html_tables(raw) if (b"<table" in head or b"<html" in head) else _read_xlrd(path)
    else:
        sheets = _read_openpyxl(path)
    with _lock:
        _cache[key] = sheets
        while len(_cache) > 3:
            _cache.popitem(last=False)
    return sheets


def page(path: Path, sheet: int = 0, offset: int = 0, limit: int = 300) -> Dict:
    sheets = load(path)
    if not sheets:
        return {"sheets": [], "sheet": 0, "rows": [], "offset": 0, "total": 0, "cols": 0}
    sheet = max(0, min(sheet, len(sheets) - 1))
    rows = sheets[sheet]["rows"]
    return {
        "sheets": [{"name": s["name"], "rows": len(s["rows"]), "cols": len(s["rows"][0]) if s["rows"] else 0} for s in sheets],
        "sheet": sheet,
        "offset": offset,
        "total": len(rows),
        "cols": len(rows[0]) if rows else 0,
        "rows": rows[offset:offset + max(1, min(limit, 2000))],
    }
