"""엑셀(xlsx·xlsm) 문서 모양 보기 (2026-11-20, 사용자: "이음오피스보다 가독성이 떨어지고 그림이 안 보인다").

예전 표 보기(sheet_view.py)는 값만 뽑아 회색 칸에 늘어놓아서 병합 칸·열 너비·행 높이·채움색·테두리·글꼴·그림이 모두 사라졌다.
여기서는 openpyxl로 서식을 읽어 HTML 표 하나로 그린다:
  - 열 너비(문자 수 → px)·행 높이(pt → px)·숨긴 행/열·병합 칸(rowspan/colspan)
  - 글꼴(굵게·기울임·밑줄·크기·색)·채움색(테마 색 + 밝기)·테두리(종류·색)·맞춤(가로·세로·줄바꿈·들여쓰기)
  - 숫자 서식(#,##0 · 0.00 · % · 통화 · 날짜)
  - **그림**: 칸에 붙은 그림을 그 칸 안에 띄운다(행이 늘어나도 그 칸을 따라간다)
  - 읽기 좋게: 엑셀은 행 높이가 고정이라 긴 글이 잘리는데, 여기서는 잘릴 글(오른쪽 칸이 차 있음·줄바꿈 칸)은 줄을 바꿔 행이 늘어난다.
    오른쪽 칸이 비어 있으면 엑셀처럼 옆으로 넘쳐 보인다.
숨긴 시트는 빼고, 보이는 시트가 여럿이면 차례로 이어 그린다(시트마다 <section id="sheet-n">).
"""
from __future__ import annotations

import colorsys
import datetime as _dt
import html
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

MAX_CELLS = 250_000          # 이보다 큰 시트는 앞부분만(화면이 무거워진다)
EMU_PX = 9525                # 1px = 9525 EMU

_THEME_ORDER = ["lt1", "dk1", "lt2", "dk2", "accent1", "accent2", "accent3", "accent4", "accent5", "accent6", "hlink", "folHlink"]
_BORDER = {"thin": "1px solid", "hair": "1px solid", "medium": "2px solid", "thick": "3px solid", "dashed": "1px dashed",
           "mediumDashed": "2px dashed", "dotted": "1px dotted", "double": "3px double", "dashDot": "1px dashed",
           "mediumDashDot": "2px dashed", "dashDotDot": "1px dotted", "mediumDashDotDot": "2px dotted", "slantDashDot": "2px dashed"}


def _theme_colors(wb) -> Dict[int, str]:
    raw = getattr(wb, "loaded_theme", None)
    out: Dict[int, str] = {}
    if not raw:
        return out
    try:
        txt = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else str(raw)
        for i, name in enumerate(_THEME_ORDER):
            m = re.search(rf"<a:{name}>(.*?)</a:{name}>", txt, re.S)
            if not m:
                continue
            c = re.search(r'srgbClr val="([0-9A-Fa-f]{6})"', m.group(1)) or re.search(r'lastClr="([0-9A-Fa-f]{6})"', m.group(1))
            if c:
                out[i] = c.group(1).upper()
    except Exception:
        pass
    # 엑셀은 테마 색 0·1을 lt1·dk1로 쓰지만 실제로는 바탕(흰)·글(검정) — 파일에 없으면 기본
    out.setdefault(0, "FFFFFF"); out.setdefault(1, "000000")
    return out


def _tint(hex6: str, tint: float) -> str:
    if not tint:
        return hex6
    r, g, b = (int(hex6[i:i + 2], 16) / 255 for i in (0, 2, 4))
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    l = l * (1 + tint) if tint < 0 else l * (1 - tint) + tint
    r, g, b = colorsys.hls_to_rgb(h, max(0, min(1, l)), s)
    return "%02X%02X%02X" % (round(r * 255), round(g * 255), round(b * 255))


def _color(c, theme: Dict[int, str]) -> Optional[str]:
    """openpyxl Color → '#RRGGBB' (없거나 자동이면 None)"""
    if c is None:
        return None
    try:
        t = c.type
        if t == "rgb":
            v = c.rgb
            if not isinstance(v, str) or len(v) < 6:
                return None
            if len(v) == 8 and v[:2] == "00" and v[2:] == "000000":   # 투명 검정(채움 없음으로 쓰임)
                return None
            return "#" + _tint(v[-6:].upper(), c.tint or 0)
        if t == "theme":
            base = theme.get(c.theme)
            return "#" + _tint(base, c.tint or 0) if base else None
        if t == "indexed":
            from openpyxl.styles.colors import COLOR_INDEX
            if c.indexed in (64, 65):   # 시스템 앞/바탕
                return None
            if 0 <= c.indexed < len(COLOR_INDEX):
                return "#" + _tint(COLOR_INDEX[c.indexed][-6:], c.tint or 0)
    except Exception:
        return None
    return None


def _col_px(w: Optional[float]) -> int:
    return max(0, int(round((w if w is not None else 8.43) * 7 + 5)))


# ---------- 숫자 서식 ----------
_DATE_TOKENS = [("yyyy", "%Y"), ("yy", "%y"), ("mmmm", "%B"), ("mmm", "%b"), ("dddd", "%A"), ("ddd", "%a"), ("dd", "%d"), ("hh", "%H"), ("ss", "%S")]


def _fmt_date(v, fmt: str) -> str:
    f = re.sub(r"\[[^\]]*\]|\"|\\", "", fmt or "").lower().split(";")[0]
    if not f or f == "general":
        return v.strftime("%Y-%m-%d %H:%M") if isinstance(v, _dt.datetime) and (v.hour or v.minute) else v.strftime("%Y-%m-%d")
    out = f
    # m은 앞뒤에 h/s가 있으면 분, 아니면 월
    out = re.sub(r"(h+[^a-z]*)mm", r"\1%M", out)
    out = re.sub(r"mm([^a-z]*s)", r"%M\1", out)
    for a, b in _DATE_TOKENS:
        out = out.replace(a, b)
    out = re.sub(r"(?<!%)mm", "%m", out)
    out = re.sub(r"(?<![%a-z])m(?![a-z])", "%-m", out)
    out = re.sub(r"(?<![%a-z])d(?![a-z])", "%-d", out)
    out = re.sub(r"(?<![%a-z])h(?![a-z])", "%-H", out)
    out = out.replace("am/pm", "%p")
    try:
        s = v.strftime(out.replace("%-", "%"))
        return s
    except Exception:
        return str(v)


def _fmt_number(v: float, fmt: str) -> str:
    f = (fmt or "General")
    if f.lower() == "general" or f == "@":
        if isinstance(v, float):
            s = ("%.10g" % v)
            return s
        return str(v)
    parts = f.split(";")
    sec = parts[0]
    if v < 0 and len(parts) > 1 and parts[1].strip():
        sec = parts[1]; v = -v; neg_sec = True
    else:
        neg_sec = False
    if v == 0 and len(parts) > 2 and parts[2].strip():
        sec = parts[2]
    sec_clean = re.sub(r"\[[^\]]*\]", "", sec)   # [빨강] [$-412] 등
    if "-" in sec_clean and sec_clean.strip() in ("-",):
        return "-"
    pct = "%" in sec_clean
    if pct:
        v = v * 100
    num_part = re.search(r"[#0?,.]+", sec_clean)
    if not num_part:
        return re.sub(r'["\\_*]', "", sec_clean).strip() or str(v)
    np_ = num_part.group(0)
    dec = len(np_.split(".")[1]) if "." in np_ else 0
    dec = len(re.sub(r"[^0?]", "", np_.split(".")[1])) if "." in np_ else 0
    comma = "," in np_.split(".")[0]
    s = f"{abs(v):,.{dec}f}" if comma else f"{abs(v):.{dec}f}"
    if v < 0 and not neg_sec:
        s = "-" + s
    pre = sec_clean[:num_part.start()]
    post = sec_clean[num_part.end():]
    clean = lambda t: re.sub(r"_.|\*.|\\|\"", "", t)
    return (clean(pre) + s + clean(post)).strip()


def _display(cell) -> str:
    v = cell.value
    if v is None:
        return ""
    fmt = cell.number_format or "General"
    try:
        if isinstance(v, bool):
            return "TRUE" if v else "FALSE"
        if isinstance(v, (_dt.datetime, _dt.date)):
            return _fmt_date(v, fmt)
        if isinstance(v, _dt.time):
            return v.strftime("%H:%M")
        if isinstance(v, (int, float)):
            return _fmt_number(v, fmt)
    except Exception:
        pass
    return str(v)


def _img_uri(img) -> str:
    try:
        from hwp_render import _img_uri as uri
        data = img._data()
        ext = (getattr(img, "format", "") or "png").lower()
        return uri(data, "jpg" if ext == "jpeg" else ext)
    except Exception:
        return ""


def _anchor(img) -> Optional[Tuple[int, int, int, int, int, int]]:
    """그림 → (행, 열, 칸 안 x, 칸 안 y, 폭 px, 높이 px) — 0부터 세는 행·열"""
    a = img.anchor
    try:
        name = type(a).__name__
        if name == "OneCellAnchor":
            f = a._from
            return f.row, f.col, f.colOff // EMU_PX, f.rowOff // EMU_PX, a.ext.cx // EMU_PX, a.ext.cy // EMU_PX
        if name == "TwoCellAnchor":
            f, t = a._from, a.to
            return f.row, f.col, f.colOff // EMU_PX, f.rowOff // EMU_PX, None, None, t.row, t.col, t.colOff // EMU_PX, t.rowOff // EMU_PX  # type: ignore
        if name == "AbsoluteAnchor":
            return 0, 0, a.pos.x // EMU_PX, a.pos.y // EMU_PX, a.ext.cx // EMU_PX, a.ext.cy // EMU_PX
    except Exception:
        return None
    return None


def _text_px(text: str, font) -> float:
    """글이 한 줄로 차지할 폭 어림(px) — 넘치기·줄바꿈을 정하는 데만 쓴다"""
    try:
        sz = float(font.sz) if font is not None and font.sz else 11.0
    except Exception:
        sz = 11.0
    em = sz * 96 / 72
    w = 0.0
    for line in text.split("\n"):
        lw = 0.0
        for ch in line:
            o = ord(ch)
            wide = (0x1100 <= o <= 0x11FF or 0x2E80 <= o <= 0xA4CF or 0xAC00 <= o <= 0xD7A3 or 0xF900 <= o <= 0xFAFF or 0xFF00 <= o <= 0xFF60)
            lw += em * (0.92 if wide else 0.28 if ch in " .,:;'|!il()" else 0.62 if ch.isupper() else 0.55 if ch.isdigit() else 0.5)
        w = max(w, lw)
    if font is not None and font.b:
        w *= 1.06
    return w


def _sheet_html(ws, theme: Dict[int, str], idx: int) -> Tuple[str, Dict]:
    from openpyxl.utils import get_column_letter
    max_r, max_c = ws.max_row or 0, ws.max_column or 0
    # 열 너비·숨김
    default_w = ws.sheet_format.defaultColWidth or ((ws.sheet_format.baseColWidth or 8) + 0.71)
    widths: Dict[int, int] = {}
    hidden_cols = set()
    for key, d in ws.column_dimensions.items():
        lo, hi = (d.min or 0), (d.max or 0)
        if not lo:
            try:
                from openpyxl.utils import column_index_from_string
                lo = hi = column_index_from_string(key)
            except Exception:
                continue
        for c in range(lo, min(hi, max(max_c, lo) + 64) + 1):   # 그림이 데이터 밖 열까지 걸칠 수 있어 조금 더
            if d.hidden:
                hidden_cols.add(c)
            if d.width is not None and d.customWidth is not False:
                widths[c] = _col_px(d.width)
    # 그림이 끝 칸보다 아래·오른쪽에 있으면 그만큼 늘린다
    imgs = []
    for im in getattr(ws, "_images", []) or []:
        an = _anchor(im)
        if not an:
            continue
        r, c = an[0], an[1]
        uri = _img_uri(im)
        if not uri:
            continue
        w, h = an[4], an[5]
        if w is None:   # 두 칸 고정: 끝 칸까지 크기를 잰다(아래에서 열 너비·행 높이로)
            w = h = None
        to = an[6:] if len(an) > 6 else None
        imgs.append({"r": r + 1, "c": c + 1, "x": an[2], "y": an[3], "w": w, "h": h, "to": to, "src": uri})
        max_r = max(max_r, r + 1); max_c = max(max_c, c + 1)
        if to:   # 끝 칸까지 표를 늘린다 — 안 그러면 그림이 표 밖으로 나가 다음 시트와 겹친다
            max_r = max(max_r, to[0] + 1); max_c = max(max_c, to[1] + 1)
    # 끝의 빈 열 걷기(서식만 있는 열이 수천 개인 파일)
    def col_used(c):
        return any(ws.cell(r, c).value is not None for r in range(1, min(max_r, 2000) + 1))
    img_c = max([i["c"] if not i["to"] else i["to"][1] + 1 for i in imgs] or [0])
    while max_c > 1 and max_c > img_c and not col_used(max_c):
        max_c -= 1
    truncated = False
    if max_r * max(max_c, 1) > MAX_CELLS:
        max_r = max(1, MAX_CELLS // max(max_c, 1)); truncated = True
    colpx = {c: (0 if c in hidden_cols else widths.get(c, _col_px(default_w))) for c in range(1, max_c + 1)}
    def_ht = ws.sheet_format.defaultRowHeight or 15
    def row_px(r):
        d = ws.row_dimensions.get(r) if hasattr(ws.row_dimensions, "get") else ws.row_dimensions[r]
        if d is not None and d.hidden:
            return 0
        ht = d.ht if d is not None and d.ht is not None else def_ht
        return max(1, round(ht * 96 / 72))
    # 두 칸 고정 그림의 크기
    for im in imgs:
        if im["w"] is None and im["to"]:
            tr, tc, tx, ty = im["to"]
            w = sum(colpx.get(c, _col_px(default_w)) for c in range(im["c"], tc + 1)) - im["x"] + tx
            h = sum(row_px(r) for r in range(im["r"], tr + 1)) - im["y"] + ty
            im["w"], im["h"] = max(8, w), max(8, h)
    by_cell: Dict[Tuple[int, int], List[Dict]] = {}
    for im in imgs:
        by_cell.setdefault((im["r"], im["c"]), []).append(im)
    # 병합 칸
    span: Dict[Tuple[int, int], Tuple[int, int]] = {}
    covered = set()
    for mr in ws.merged_cells.ranges:
        r1, c1, r2, c2 = mr.min_row, mr.min_col, mr.max_row, min(mr.max_col, max_c)
        if r1 > max_r or c1 > max_c:
            continue
        span[(r1, c1)] = (min(r2, max_r) - r1 + 1, c2 - c1 + 1)
        for r in range(r1, min(r2, max_r) + 1):
            for c in range(c1, c2 + 1):
                if (r, c) != (r1, c1):
                    covered.add((r, c))
    style_cache: Dict[int, str] = {}

    def cell_css(cell) -> str:
        st = getattr(cell, "_style", None)
        k = tuple(st) if st is not None else id(cell)   # 같은 서식 묶음(StyleArray)이면 같은 CSS
        if k in style_cache:
            return style_cache[k]
        css = []
        f = cell.font
        if f is not None:
            if f.b: css.append("font-weight:700")
            if f.i: css.append("font-style:italic")
            if f.u: css.append("text-decoration:underline")
            if f.strike: css.append("text-decoration:line-through")
            if f.sz and abs(float(f.sz) - 11) > 0.01: css.append(f"font-size:{float(f.sz):g}pt")
            col = _color(f.color, theme)
            if col and col.upper() != "#000000": css.append(f"color:{col}")
        fill = cell.fill
        if fill is not None and fill.fill_type == "solid":
            bg = _color(fill.fgColor, theme) or _color(fill.start_color, theme)
            if bg: css.append(f"background:{bg}")
        b = cell.border
        if b is not None:
            for side, name in (("left", "left"), ("right", "right"), ("top", "top"), ("bottom", "bottom")):
                s = getattr(b, side)
                if s is not None and s.style:
                    col = _color(s.color, theme) or "#000"
                    css.append(f"border-{name}:{_BORDER.get(s.style, '1px solid')} {col}")
        a = cell.alignment
        if a is not None:
            h = a.horizontal
            if h in ("center", "centerContinuous"): css.append("text-align:center")
            elif h == "right": css.append("text-align:right")
            elif h in ("justify", "distributed"): css.append("text-align:justify")
            elif h == "left": css.append("text-align:left")
            v = a.vertical
            css.append("vertical-align:" + ("top" if v == "top" else "middle" if v in ("center", "justify", "distributed") else "bottom"))
            if a.indent: css.append(f"padding-left:{int(a.indent) * 9 + 3}px")
        s = ";".join(css)
        style_cache[k] = s
        return s

    out = [f'<section class="sheet" id="sheet-{idx}"><h2 class="sh-name">{html.escape(ws.title)}</h2>']
    if truncated:
        out.append(f'<div class="sh-note">시트가 커서 앞 {max_r:,}행만 보여 줍니다 — 전체는 [🧮 표] 보기로.</div>')
    total_w = sum(colpx.values())
    out.append(f'<div class="sh-wrap"><table class="xl" style="width:{total_w}px"><colgroup>')
    out.extend(f'<col style="width:{colpx[c]}px">' for c in range(1, max_c + 1))
    out.append("</colgroup><tbody>")
    for r in range(1, max_r + 1):
        hpx = row_px(r)
        if hpx == 0:
            continue
        row_cells = []
        for c in range(1, max_c + 1):
            if (r, c) in covered or colpx[c] == 0:
                continue
            cell = ws.cell(r, c)
            text = _display(cell)
            css = cell_css(cell)
            rs, cs = span.get((r, c), (1, 1))
            attrs = (f' rowspan="{rs}"' if rs > 1 else "") + (f' colspan="{cs}"' if cs > 1 else "")
            a = cell.alignment
            wrap = bool(a and a.wrap_text)
            is_num = isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool)
            if is_num and "text-align" not in css:
                css += ";text-align:right"
            cls = []
            sp_w = 0
            sp_ml = 0
            if text:
                if wrap:
                    cls.append("w")
                else:
                    # 오른쪽 칸이 비어 있으면 엑셀처럼 넘쳐 보이게, 차 있으면 잘리지 않게 줄바꿈(읽기 좋게)
                    nxt = c + cs
                    own = sum(colpx.get(k, 0) for k in range(c, c + cs)) - 6
                    fits = _text_px(text, cell.font) <= own * 1.05   # 어림이라 조금 너그럽게
                    h_al = (a.horizontal if a is not None else None) or "general"
                    def empty(k):
                        return 1 <= k <= max_c and (r, k) not in covered and (r, k) not in span and ws.cell(r, k).value is None
                    def run(k, step):   # k부터 한쪽으로 이어지는 빈 칸 폭
                        t = 0
                        while empty(k):
                            t += colpx[k]; k += step
                        return t
                    if fits:
                        # 들어간다고 어림한 글 — 띄어쓰기 없는 짧은 글(IOC→PLC)·옆이 빈 글은 글꼴 차이로 몇 px 넘쳐도 자르지 않고, 옆이 차 있으면 정말 넘칠 때만 줄바꿈(겹쳐 쓰지 않게)
                        cls.append("ft" if not any(ch.isspace() for ch in text) or empty(c + cs) and (h_al not in ("center", "centerContinuous") or empty(c - 1)) else "w")
                    elif is_num:
                        cls.append("w")
                    elif h_al in ("general", "left", "fill"):
                        right = run(c + cs, 1)
                        if right:   # 엑셀처럼 다음 '찬 칸' 앞까지만 넘친다(겹쳐 쓰지 않게)
                            cls.append("sp"); sp_w = own + right
                        else:
                            cls.append("w")
                    elif h_al == "right":
                        left = run(c - 1, -1)
                        if left:    # 오른쪽 맞춤 글은 왼쪽 빈 칸으로 넘친다
                            cls.append("sp"); sp_w = own + left; sp_ml = -left
                        else:
                            cls.append("w")
                    elif h_al in ("center", "centerContinuous"):
                        side = min(run(c - 1, -1), run(c + cs, 1))
                        if side:    # 가운데 맞춤 글은 양쪽 빈 칸으로 고르게
                            cls.append("sp"); sp_w = own + 2 * side; sp_ml = -side
                        else:
                            cls.append("w")
                    else:
                        cls.append("w")
            inner = html.escape(text).replace("\n", "<br>")
            pics = ""
            for im in by_cell.get((r, c), []):
                pics += (f'<img class="pic" src="{im["src"]}" style="left:{im["x"]}px;top:{im["y"]}px;width:{im["w"]}px;height:{im["h"]}px" alt="">')
            cls = [x for x in cls if x]
            klass = f' class="{" ".join(cls)}"' if cls else ""
            div_style = (f' style="width:{sp_w}px' + (f';margin-left:{sp_ml}px' if sp_ml else "") + '"') if "sp" in cls else ""
            row_cells.append(f'<td{attrs}{klass} style="{css}">{pics}<div{div_style}>{inner}</div></td>' if pics or inner
                             else f'<td{attrs} style="{css}"></td>')
        out.append(f'<tr style="height:{hpx}px">' + "".join(row_cells) + "</tr>")
    out.append("</tbody></table></div></section>")
    info = {"name": ws.title, "rows": max_r, "cols": max_c, "images": len(imgs), "truncated": truncated}
    return "".join(out), info


CSS = """<style>
:root{color-scheme:light}
html,body{margin:0;background:#fff;color:#111}
body{font-family:'Malgun Gothic','맑은 고딕','Apple SD Gothic Neo','Noto Sans KR',sans-serif;font-size:11pt;padding:10px 12px 40px}
.sh-name{font-size:13px;font-weight:600;color:#555;margin:6px 0 8px;padding:3px 10px;border-left:3px solid #217346;background:#f3f7f4;display:inline-block;border-radius:0 6px 6px 0}
.sh-note{font-size:12px;color:#8a5a00;background:#fff6e0;border:1px solid #f0d58a;border-radius:6px;padding:4px 8px;margin:0 0 8px}
.sheet{margin-bottom:28px}
.sh-wrap{overflow-x:auto;padding-bottom:4px}
table.xl{border-collapse:collapse;table-layout:fixed;background:#fff}
table.xl td{border:1px solid #e3e3e3;padding:1px 3px;overflow:hidden;vertical-align:bottom;font-size:inherit;line-height:1.3;position:relative}
table.xl td>div{overflow:hidden;white-space:pre;}
table.xl td.w>div{white-space:pre-wrap;word-break:keep-all;overflow-wrap:anywhere}
table.xl td.sp,table.xl td.ft,table.xl td.ft>div{overflow:visible}
table.xl td.sp>div{overflow:hidden;text-overflow:clip;position:relative;z-index:1}
table.xl td:has(img.pic){overflow:visible}
img.pic{position:absolute;z-index:2;max-width:none;box-shadow:0 1px 4px rgba(0,0,0,.18)}
</style>"""


def render(path: Path) -> Dict:
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True)   # 서식·그림을 읽으려고 read_only가 아님
    theme = _theme_colors(wb)
    parts, sheets = [], []
    for ws in wb.worksheets:
        if getattr(ws, "sheet_state", "visible") != "visible":
            continue
        h, info = _sheet_html(ws, theme, len(sheets))
        parts.append(h); sheets.append(info)
    if not sheets:
        raise ValueError("보이는 시트가 없습니다.")
    doc = '<!doctype html><html><head><meta charset="utf-8">' + CSS + "</head><body>" + "".join(parts) + "</body></html>"
    return {"html": doc, "sheets": sheets}
