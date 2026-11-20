"""PPTX 슬라이드 모양 보기 (2026-11-20, 사용자: "ppt pptx 파일도 원본 보기를 기본으로").

ZIP 안 XML을 직접 읽어 슬라이드마다 HTML로 그린다(python-pptx 없음 — 새 의존성 없이):
- 크기·위치는 슬라이드 크기에 대한 비율(%), 글자 크기는 슬라이드 폭에 대한 비율(cqw) → 창 폭이 바뀌어도 슬라이드 모양 그대로.
- 도형(채움·테두리·글 상자: 문단 정렬·글머리·글자 크기·굵게·기울임·밑줄·색) · 그림(data: 주소, Pillow로 줄임) · 표(칸 채움·병합) · 묶음(자식 좌표) ·
  배경(단색·그림, 슬라이드 → 레이아웃 → 마스터) · 레이아웃·마스터의 장식 도형(자리 표시자는 빼고) · 테마 색(schemeClr + lumMod/lumOff/tint/shade).
- 자리 표시자(제목·본문)가 슬라이드에 위치가 없으면 레이아웃 → 마스터의 같은 자리에서, 글자 크기는 마스터 글 모양(titleStyle·bodyStyle)에서.
- 못 그리는 것: 차트·SmartArt(글만), EMF·WMF 그림(브라우저가 못 그림 — 빈 자리), 그라데이션(첫 색), 도형 모양(사각형으로), 애니메이션.
예전 .ppt(바이너리)는 그리지 못한다 — 뽑은 글만.
"""
from __future__ import annotations

import html
import posixpath
import re
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

from hwp_render import _img_uri

NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}
A = "{%s}" % NS["a"]
P = "{%s}" % NS["p"]
R = "{%s}" % NS["r"]
REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
EMU_PT = 12700          # 1pt = 12700 EMU
SCHEME_ALIAS = {"bg1": "lt1", "tx1": "dk1", "bg2": "lt2", "tx2": "dk2"}
BROWSER_IMG = {"png", "jpg", "jpeg", "gif", "bmp", "webp", "svg"}


def _esc(s: str) -> str:
    return html.escape(s or "", quote=True)


class _Deck:
    def __init__(self, zf: zipfile.ZipFile):
        self.zf = zf
        self.names = set(zf.namelist())
        self._xml: Dict[str, Optional[ET.Element]] = {}
        self._rels: Dict[str, Dict[str, Tuple[str, str]]] = {}
        self.theme: Dict[str, str] = {}

    def xml(self, name: str) -> Optional[ET.Element]:
        if name not in self._xml:
            try:
                self._xml[name] = ET.fromstring(self.zf.read(name)) if name in self.names else None
            except Exception:
                self._xml[name] = None
        return self._xml[name]

    def rels(self, part: str) -> Dict[str, Tuple[str, str]]:
        """part의 관계: rId → (대상 경로, 종류 끝말)"""
        if part not in self._rels:
            d, base = posixpath.split(part)
            root = self.xml(posixpath.join(d, "_rels", base + ".rels"))
            out = {}
            if root is not None:
                for rel in root.findall(REL + "Relationship"):
                    tgt = rel.get("Target") or ""
                    if rel.get("TargetMode") == "External":
                        continue
                    path = posixpath.normpath(tgt.lstrip("/") if tgt.startswith("/") else posixpath.join(d, tgt))
                    out[rel.get("Id")] = (path, (rel.get("Type") or "").rsplit("/", 1)[-1])
            self._rels[part] = out
        return self._rels[part]

    def rel_of(self, part: str, kind: str) -> Optional[str]:
        for path, k in self.rels(part).values():
            if k == kind:
                return path
        return None


# ---------- 색 ----------
def _hex_adj(hex6: str, el: ET.Element) -> str:
    """lumMod·lumOff·tint·shade 반영(어림 — HSL 밝기 대신 RGB 비율)"""
    r, g, b = (int(hex6[i:i + 2], 16) for i in (0, 2, 4))
    for ch in el:
        tag = ch.tag.replace(A, "")
        v = int(ch.get("val", "100000")) / 100000
        if tag == "lumMod":
            r, g, b = r * v, g * v, b * v
        elif tag == "lumOff":
            r, g, b = r + 255 * v, g + 255 * v, b + 255 * v
        elif tag == "tint":
            r, g, b = (255 - (255 - c) * v for c in (r, g, b))
        elif tag == "shade":
            r, g, b = r * v, g * v, b * v
    return "%02x%02x%02x" % tuple(max(0, min(255, int(round(c)))) for c in (r, g, b))


def _color(el: Optional[ET.Element], theme: Dict[str, str]) -> Optional[str]:
    """solidFill 같은 요소 안의 색 → '#rrggbb'(비침 alpha가 있으면 'rgba(…)' — 15% 회색 칸이 짙은 회색으로 칠해지던 것)"""
    col = _color0(el, theme)
    if col and el is not None:
        for ch in el:
            a = ch.find(A + "alpha")
            if a is not None and a.get("val"):
                k = max(0.0, min(1.0, int(a.get("val")) / 100000))
                if k < 0.999:
                    h = col.lstrip("#")
                    return f"rgba({int(h[0:2], 16)},{int(h[2:4], 16)},{int(h[4:6], 16)},{k:.3f})"
            break
    return col


def _color0(el: Optional[ET.Element], theme: Dict[str, str]) -> Optional[str]:
    if el is None:
        return None
    for ch in el:
        tag = ch.tag.replace(A, "")
        if tag == "srgbClr" and ch.get("val"):
            return "#" + _hex_adj(ch.get("val"), ch)
        if tag == "schemeClr" and ch.get("val"):
            name = SCHEME_ALIAS.get(ch.get("val"), ch.get("val"))
            if name in theme:
                return "#" + _hex_adj(theme[name], ch)
        if tag == "sysClr":
            v = ch.get("lastClr") or ("000000" if ch.get("val") == "windowText" else "ffffff")
            return "#" + _hex_adj(v, ch)
        if tag == "prstClr":
            return {"black": "#000000", "white": "#ffffff", "red": "#ff0000", "blue": "#0000ff", "green": "#008000"}.get(ch.get("val"), None)
    return None


def _fill(sppr: Optional[ET.Element], theme) -> Optional[str]:
    if sppr is None:
        return None
    if sppr.find(A + "noFill") is not None:
        return "none"
    sf = sppr.find(A + "solidFill")
    if sf is not None:
        return _color(sf, theme)
    gf = sppr.find(A + "gradFill")
    if gf is not None:
        gs = gf.find(".//" + A + "gs")
        return _color(gs, theme) if gs is not None else None
    return None


def _theme_colors(root: Optional[ET.Element]) -> Dict[str, str]:
    out = {}
    if root is None:
        return out
    cs = root.find(".//" + A + "clrScheme")
    if cs is None:
        return out
    for ch in cs:
        name = ch.tag.replace(A, "")
        for c in ch:
            if c.tag == A + "srgbClr":
                out[name] = c.get("val", "000000")
            elif c.tag == A + "sysClr":
                out[name] = c.get("lastClr", "000000")
    return out


# ---------- 자리 표시자 ----------
def _ph(sp: ET.Element) -> Optional[Tuple[str, str]]:
    ph = sp.find("./*/" + P + "nvPr/" + P + "ph")
    if ph is None:
        return None
    return ph.get("type", "body"), ph.get("idx", "")


def _xfrm(el: ET.Element) -> Optional[Tuple[int, int, int, int]]:
    x = el.find("./" + P + "spPr/" + A + "xfrm")
    if x is None:
        x = el.find("./" + P + "xfrm")   # graphicFrame
    if x is None:
        x = el.find("./" + P + "grpSpPr/" + A + "xfrm")
    if x is None:
        return None
    off, ext = x.find(A + "off"), x.find(A + "ext")
    if off is None or ext is None:
        return None
    return int(off.get("x", 0)), int(off.get("y", 0)), int(ext.get("cx", 0)), int(ext.get("cy", 0))


def _ph_map(root: Optional[ET.Element]) -> Dict:
    """레이아웃·마스터의 자리 표시자: (종류, 번호) → (위치, 도형 요소)"""
    out = {}
    if root is None:
        return out
    for sp in root.iter(P + "sp"):
        ph = _ph(sp)
        if ph:
            out.setdefault(ph, (_xfrm(sp), sp))
            out.setdefault((ph[0], ""), (_xfrm(sp), sp))
            if ph[1]:
                out.setdefault(("", ph[1]), (_xfrm(sp), sp))
    return out


def _find_ph(maps: List[Dict], ph: Tuple[str, str]):
    t, i = ph
    keys = [ph, ("", i)] if i else [ph]
    keys += [(t, ""), ("body" if t in ("obj", "") else t, "")]
    for m in maps:
        for k in keys:
            v = m.get(k)
            if v and v[0]:
                return v
    return None, None


class _Ctx:
    def __init__(self, deck: _Deck, part: str, sw: int, sh: int, ph_maps: List[Dict], styles: Dict, pics: bool = True):
        self.deck, self.part, self.sw, self.sh, self.ph_maps, self.styles = deck, part, sw, sh, ph_maps, styles
        self.theme = deck.theme


def _pct(v: float, total: int) -> str:
    return f"{v * 100 / total:.3f}%" if total else "0"


def _box_style(x, y, w, h, c: _Ctx) -> str:
    return f"left:{_pct(x, c.sw)};top:{_pct(y, c.sh)};width:{_pct(w, c.sw)};height:{_pct(h, c.sh)}"


def _fs(pt: float, c: _Ctx) -> str:
    """글자 크기(pt) → 슬라이드 폭 비율(cqw)"""
    return f"{pt * EMU_PT * 100 / c.sw:.3f}cqw" if c.sw else f"{pt}pt"


# ---------- 글 ----------
def _bu(ppr: Optional[ET.Element]) -> Dict:
    """문단 속성의 글머리: {'bu': 글자} / 없음이면 {'bu': ''} / 말이 없으면 {}(물려받음)"""
    if ppr is None:
        return {}
    if ppr.find(A + "buNone") is not None:
        return {"bu": ""}
    ch = ppr.find(A + "buChar")
    if ch is not None:
        return {"bu": ch.get("char", "•")}
    if ppr.find(A + "buAutoNum") is not None:
        return {"bu": "•"}
    return {}


def _lvl_default(styles: Dict, kind: str, lvl: int) -> Dict:
    return (styles.get(kind) or {}).get(lvl, {})


def _rpr(rpr: Optional[ET.Element], c: _Ctx) -> Dict:
    d = {}
    if rpr is None:
        return d
    if rpr.get("sz"):
        d["sz"] = int(rpr.get("sz")) / 100
    if rpr.get("b") is not None:
        d["b"] = rpr.get("b") in ("1", "true")
    if rpr.get("i") is not None:
        d["i"] = rpr.get("i") in ("1", "true")
    if rpr.get("u") and rpr.get("u") != "none":
        d["u"] = True
    col = _color(rpr.find(A + "solidFill"), c.theme)
    if col:
        d["color"] = col
    for t in ("ea", "latin"):   # 글꼴 이름(테마 글꼴 '+mn-lt' 같은 건 건너뜀) — PC에 있으면 그 글꼴로
        f = rpr.find(A + t)
        if f is not None and f.get("typeface") and not f.get("typeface").startswith("+"):
            d.setdefault("font", f.get("typeface"))
    return d


def _txt_html(body: Optional[ET.Element], c: _Ctx, kind: str, inherited: List[Optional[ET.Element]], font_color: Optional[str] = None) -> str:
    """txBody → HTML. kind: title|body|other — 글자 크기 기본값을 마스터 글 모양에서. inherited: 레이아웃·마스터의 같은 자리 txBody(lstStyle 기본값)"""
    if body is None:
        return ""
    # 상속 순서: 마스터 글 모양 → 레이아웃/마스터 자리 표시자 lstStyle → 이 도형 lstStyle
    def lst_levels(tb: Optional[ET.Element]) -> Dict[int, Dict]:
        out: Dict[int, Dict] = {}
        if tb is None:
            return out
        ls = tb.find(A + "lstStyle")
        if ls is None:
            return out
        for lv in ls:
            m = re.match(r"lvl(\d)pPr", lv.tag.replace(A, ""))
            if m:
                d = _rpr(lv.find(A + "defRPr"), c)
                if lv.get("algn"):
                    d["algn"] = lv.get("algn")
                d.update(_bu(lv))
                out[int(m.group(1)) - 1] = d
        return out
    chain = [lst_levels(t) for t in reversed([t for t in inherited if t is not None])] + [lst_levels(body)]
    bp = body.find(A + "bodyPr")
    na = bp.find(A + "normAutofit") if bp is not None else None
    fscale = int(na.get("fontScale", "100000")) / 100000 if na is not None else 1.0   # 글이 넘쳐 PowerPoint가 줄여 둔 비율(예: 25%)
    anchor = (bp.get("anchor") if bp is not None else None) or ("ctr" if kind == "title" else "t")
    paras = []
    for p in body.findall(A + "p"):
        ppr = p.find(A + "pPr")
        lvl = int(ppr.get("lvl", "0")) if ppr is not None else 0
        base = dict(_lvl_default(c.styles, kind, lvl))
        if font_color:   # 도형 스타일의 글자 색(p:style/a:fontRef) — 레이아웃·도형 lstStyle보다 앞
            base["color"] = font_color
        for ch in chain:
            base.update(ch.get(lvl, {}))
        if ppr is not None:   # 문단 기본 글 모양(pPr/defRPr) — 색·크기·굵기를 여기 적는 덱이 있다(글자마다 rPr 없이)
            base.update(_rpr(ppr.find(A + "defRPr"), c))
        algn = (ppr.get("algn") if ppr is not None and ppr.get("algn") else base.get("algn")) or "l"
        own = _bu(ppr) if ppr is not None else {}
        bullet = own["bu"] if "bu" in own else base.get("bu", "")
        runs, size = [], base.get("sz")
        end_rpr = p.find(A + "endParaRPr")
        for r in p:
            tag = r.tag.replace(A, "")
            if tag == "br":
                runs.append("<br>")
                continue
            if tag not in ("r", "fld"):
                continue
            t = r.find(A + "t")
            if tag == "fld" and r.get("type") == "slidenum":   # 쪽 번호 칸 — 적힌 글은 '‹#›'
                t = ET.Element("t"); t.text = str(getattr(c.deck, "no", "") or "")
            if t is None or t.text is None:
                continue
            d = dict(base)
            d.update(_rpr(r.find(A + "rPr"), c))
            size = size or d.get("sz")
            st = []
            if d.get("sz"):
                st.append(f"font-size:{_fs(d['sz'] * fscale, c)}")
            if d.get("b"):
                st.append("font-weight:700")
            if d.get("i"):
                st.append("font-style:italic")
            if d.get("u"):
                st.append("text-decoration:underline")
            if d.get("color"):
                st.append(f"color:{d['color']}")
            if d.get("font"):
                st.append("font-family:'" + re.sub(r"[^\w \-가-힣]", "", d["font"]) + "'," + FONT_STACK)
            runs.append(f'<span style="{";".join(st)}">{_esc(t.text)}</span>')
        if not size and end_rpr is not None and end_rpr.get("sz"):
            size = int(end_rpr.get("sz")) / 100
        size = size or base.get("sz") or (44 if kind == "title" else 18)
        ta = {"l": "left", "ctr": "center", "r": "right", "just": "justify", "dist": "justify"}.get(algn, "left")
        indent = f"margin-left:{lvl * 1.6:.1f}em;" if lvl else ""
        content = "".join(runs) or "&nbsp;"
        if bullet and runs:
            content = f'<span class="bu">{_esc(bullet)}</span>{content}'
        paras.append(f'<p style="text-align:{ta};font-size:{_fs(size * fscale, c)};{indent}">{content}</p>')
    if not paras:
        return ""
    jc = {"t": "flex-start", "ctr": "center", "b": "flex-end"}.get(anchor, "flex-start")
    vert = bp is not None and (bp.get("vert") or "").startswith(("vert", "eaVert"))
    nw = " nw" if bp is not None and bp.get("wrap") == "none" else ""   # 줄을 바꾸지 않는 상자(제목 등) — 상자 양옆으로 넘친다
    return f'<div class="tx{nw}" style="justify-content:{jc};{"writing-mode:vertical-rl;" if vert else ""}">{"".join(paras)}</div>'


# ---------- 도형 ----------
def _shape(el: ET.Element, c: _Ctx, off=(0, 0), scale=(1.0, 1.0), master_layer=False) -> str:
    tag = el.tag.replace(P, "")
    if tag == "grpSp":
        x = el.find("./" + P + "grpSpPr/" + A + "xfrm")
        out = []
        if x is not None and x.find(A + "chOff") is not None and x.find(A + "chExt") is not None:
            o, e = x.find(A + "off"), x.find(A + "ext")
            co, ce = x.find(A + "chOff"), x.find(A + "chExt")
            sx = int(e.get("cx", 1)) / max(1, int(ce.get("cx", 1))) * scale[0]
            sy = int(e.get("cy", 1)) / max(1, int(ce.get("cy", 1))) * scale[1]
            # 자식 좌표 → 바깥: 바깥 = off + (자식 − chOff) × 배율
            noff = (off[0] + int(o.get("x", 0)) * scale[0] - int(co.get("x", 0)) * sx,
                    off[1] + int(o.get("y", 0)) * scale[1] - int(co.get("y", 0)) * sy)
        else:
            noff, sx, sy = off, scale[0], scale[1]
        for ch in el:
            out.append(_shape(ch, c, noff, (sx, sy), master_layer))
        return "".join(out)
    if tag not in ("sp", "pic", "graphicFrame", "cxnSp"):
        return ""
    ph = _ph(el) if tag in ("sp", "pic") else None
    if master_layer and ph:
        return ""   # 레이아웃·마스터의 자리 표시자는 그리지 않는다(슬라이드가 채운다)
    xf = _xfrm(el)
    inherited_sp = None
    if ph and c.ph_maps:
        pxf, inherited_sp = _find_ph(c.ph_maps, ph)
        xf = xf or pxf
    if not xf:
        return ""
    x, y, w, h = xf
    x, y = off[0] + x * scale[0], off[1] + y * scale[1]
    w, h = w * scale[0], h * scale[1]
    box = _box_style(x, y, w, h, c)
    if tag == "cxnSp":
        ln = el.find("./" + P + "spPr/" + A + "ln")
        col = _color(ln.find(A + "solidFill"), c.theme) if ln is not None else None
        if not col:
            return ""
        horiz = h < w
        return f'<div class="ln" style="{box};{"border-top" if horiz else "border-left"}:max(1px,.15cqw) solid {col}"></div>'
    if tag == "pic":
        blip = el.find(".//" + A + "blip")
        rid = blip.get(R + "embed") if blip is not None else None
        tgt = c.deck.rels(c.part).get(rid, (None,))[0] if rid else None
        uri = ""
        if tgt and tgt in c.deck.names:
            ext = tgt.rsplit(".", 1)[-1].lower()
            if ext in BROWSER_IMG:
                uri = _img_uri(c.deck.zf.read(tgt), "jpg" if ext == "jpeg" else ext)
        if not uri:
            return f'<div class="sh img-miss" style="{box}"></div>' if not master_layer else ""
        return f'<img class="sh" style="{box};object-fit:fill" src="{uri}" alt="">'
    if tag == "graphicFrame":
        tbl = el.find(".//" + A + "tbl")
        if tbl is not None:   # 표는 내용에 맞춰 늘어난다(PowerPoint처럼 — 적힌 높이가 실제보다 작은 파일이 있다)
            return f'<div class="sh tbw" style="{box.rsplit(";height:", 1)[0]};min-height:{_pct(h, c.sh)}">{_table(tbl, c)}</div>'
        chart = _chart(el, c)
        if chart:
            return f'<div class="sh chart" style="{box}">{chart}</div>'
        # SmartArt 등: 안의 글만
        texts = [t.text for t in el.iter(A + "t") if t.text]
        return f'<div class="sh other" style="{box}"><div class="tx">{"".join(f"<p>{_esc(t)}</p>" for t in texts[:40])}</div></div>' if texts else ""
    sppr = el.find(P + "spPr")
    fill = _fill(sppr, c.theme)
    st = [box]
    if fill and fill != "none":
        st.append(f"background:{fill}")
    ln = sppr.find(A + "ln") if sppr is not None else None
    if ln is not None and ln.find(A + "noFill") is None:
        lc = _color(ln.find(A + "solidFill"), c.theme)
        if lc:
            wpt = int(ln.get("w", "12700")) / EMU_PT
            st.append(f"border:max(1px,{wpt * EMU_PT * 100 / c.sw:.3f}cqw) solid {lc}")
    geom = sppr.find(A + "prstGeom") if sppr is not None else None
    if geom is not None and geom.get("prst") in ("ellipse", "flowChartConnector"):
        st.append("border-radius:50%")
    elif geom is not None and geom.get("prst") in ("roundRect",):
        st.append("border-radius:8%")
    kind = "other"
    if ph:
        kind = "title" if ph[0] in ("title", "ctrTitle") else ("body" if ph[0] in ("body", "obj", "subTitle", "") else "other")
    inh = [inherited_sp.find(P + "txBody")] if inherited_sp is not None else []
    for m in c.ph_maps[1:] if ph else []:
        _, msp = _find_ph([m], ph)
        if msp is not None and msp is not inherited_sp:
            inh.append(msp.find(P + "txBody"))
    fref = el.find(P + "style/" + A + "fontRef")
    txt = _txt_html(el.find(P + "txBody"), c, kind, inh, _color(fref, c.theme) if fref is not None else None)
    if not txt and (not fill or fill == "none") and "border:" not in ";".join(st):
        return ""
    return f'<div class="sh" style="{";".join(st)}">{txt}</div>'


CH = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"


def _chart(el: ET.Element, c: _Ctx) -> str:
    """차트: 그림은 못 그리고 제목·계열·값을 작은 표로(원본 모양은 PowerPoint에서)"""
    ref = el.find(".//" + CH + "chart")
    rid = ref.get(R + "id") if ref is not None else None
    part = c.deck.rels(c.part).get(rid, (None,))[0] if rid else None
    root = c.deck.xml(part) if part else None
    if root is None:
        return ""
    def pts(node):
        if node is None:
            return []
        out = {}
        for pt in node.iter(CH + "pt"):
            v = pt.find(CH + "v")
            out[int(pt.get("idx", 0))] = v.text if v is not None else ""
        return [out[k] for k in sorted(out)]
    title = "".join(t.text or "" for t in (root.find(".//" + CH + "title") or ET.Element("x")).iter(A + "t"))
    kinds = {"barChart": "막대", "bar3DChart": "막대", "lineChart": "꺾은선", "pieChart": "원형", "doughnutChart": "도넛", "areaChart": "영역", "scatterChart": "분산", "radarChart": "방사형"}
    kind = next((v for k, v in kinds.items() if root.find(".//" + CH + k) is not None), "")
    series = root.findall(".//" + CH + "ser")
    cats = pts(series[0].find(CH + "cat")) if series else []
    rows = []
    for ser in series[:6]:
        name = "".join(pts(ser.find(CH + "tx"))) or "계열"
        rows.append((name, pts(ser.find(CH + "val")) or pts(ser.find(CH + "yVal"))))
    head = f'<div class="ch-t">📊 {_esc(title) or "차트"}{f" · {kind}" if kind else ""}</div>'
    if not rows:
        return head
    n = min(12, max(len(cats), max(len(v) for _, v in rows)))
    tb = '<table class="ch-tb"><tr><th></th>' + "".join(f"<th>{_esc(cats[i] if i < len(cats) else str(i + 1))}</th>" for i in range(n)) + "</tr>"
    for name, vals in rows:
        tb += f"<tr><th>{_esc(name)}</th>" + "".join(f"<td>{_esc(vals[i] if i < len(vals) else '')}</td>" for i in range(n)) + "</tr>"
    return head + tb + "</table>"


def _table(tbl: ET.Element, c: _Ctx) -> str:
    cols = [int(g.get("w", 0)) for g in tbl.findall("./" + A + "tblGrid/" + A + "gridCol")]
    tot = sum(cols) or 1
    out = ['<table class="tb"><colgroup>' + "".join(f'<col style="width:{w * 100 / tot:.2f}%">' for w in cols) + "</colgroup>"]
    for tr in tbl.findall(A + "tr"):
        out.append("<tr>")
        for tc in tr.findall(A + "tc"):
            if tc.get("hMerge") or tc.get("vMerge"):
                continue
            span = ""
            if tc.get("gridSpan"):
                span += f' colspan="{tc.get("gridSpan")}"'
            if tc.get("rowSpan"):
                span += f' rowspan="{tc.get("rowSpan")}"'
            tcpr = tc.find(A + "tcPr")
            bg = _fill(tcpr, c.theme) if tcpr is not None else None
            st = f' style="background:{bg}"' if bg and bg != "none" else ""
            out.append(f"<td{span}{st}>{_txt_html(tc.find(A + 'txBody'), c, 'other', [])}</td>")
        out.append("</tr>")
    out.append("</table>")
    return "".join(out)


def _bg(root: Optional[ET.Element], c: _Ctx) -> Optional[str]:
    """배경 CSS(단색·그림) — 없으면 None"""
    if root is None:
        return None
    bg = root.find(".//" + P + "bg")
    if bg is None:
        return None
    pr = bg.find(P + "bgPr")
    if pr is not None:
        blip = pr.find(".//" + A + "blip")
        if blip is not None:
            tgt = c.deck.rels(c.part).get(blip.get(R + "embed"), (None,))[0]
            if tgt and tgt in c.deck.names and tgt.rsplit(".", 1)[-1].lower() in BROWSER_IMG:
                ext = tgt.rsplit(".", 1)[-1].lower()
                uri = _img_uri(c.deck.zf.read(tgt), "jpg" if ext == "jpeg" else ext)
                if uri:
                    return f"url({uri}) center/cover no-repeat"
        col = _fill(pr, c.theme)
        if col and col != "none":
            return col
    ref = bg.find(P + "bgRef")
    if ref is not None:
        col = _color(ref, c.theme)
        if col:
            return col
    return None


def _text_styles(master: Optional[ET.Element], c_theme, sw: int) -> Dict:
    """마스터 글 모양: {'title'|'body'|'other': {단계: {sz, b, color, algn, bu}}}"""
    out: Dict[str, Dict[int, Dict]] = {}
    if master is None:
        return out
    ts = master.find(P + "txStyles")
    if ts is None:
        return out
    dummy = type("C", (), {"theme": c_theme, "sw": sw})()
    for key, tag in (("title", "titleStyle"), ("body", "bodyStyle"), ("other", "otherStyle")):
        el = ts.find(P + tag)
        if el is None:
            continue
        lv = {}
        for ch in el:
            m = re.match(r"lvl(\d)pPr", ch.tag.replace(A, ""))
            if not m:
                continue
            d = _rpr(ch.find(A + "defRPr"), dummy)
            if ch.get("algn"):
                d["algn"] = ch.get("algn")
            d.update(_bu(ch))
            lv[int(m.group(1)) - 1] = d
        out[key] = lv
    return out


FONT_STACK = "'Pretendard Variable',-apple-system,'Malgun Gothic','Apple SD Gothic Neo',sans-serif"
CSS = """<style>
html,body{margin:0;background:#e9e9ec;color-scheme:light;font-family:@FONTS@}
.deck{padding:14px;display:flex;flex-direction:column;gap:16px;align-items:center}
.sw{width:100%;max-width:1280px}
.no{color:#666;font-size:12px;margin:0 0 4px 2px}
.slide{position:relative;width:100%;overflow:hidden;container-type:inline-size;background:#fff;color:#000;box-shadow:0 1px 6px rgba(0,0,0,.18);border-radius:3px}
.sh{position:absolute;box-sizing:border-box;display:flex;overflow:hidden}.sh:has(> .tx.nw){overflow:visible}
img.sh{display:block}
.ln{position:absolute;box-sizing:border-box}
.tx{display:flex;flex-direction:column;width:100%;padding:.55cqw .9cqw;box-sizing:border-box;line-height:1.18;word-break:keep-all;overflow-wrap:anywhere}
.tx p{margin:0 0 .25em}
.tx.nw{align-items:center}.tx.nw p{white-space:pre;width:max-content;min-width:100%}
.bu{display:inline-block;width:1.1em;margin-left:-1.1em;text-align:left}
.tx p:has(.bu){padding-left:1.1em}
.tbw{overflow:visible}
.tb{border-collapse:collapse;width:100%;table-layout:fixed}
.chart{flex-direction:column;align-items:center;justify-content:center;gap:.6cqw;background:rgba(255,255,255,.92);border:max(1px,.08cqw) dashed #999;color:#444;font-size:1.25cqw}
.ch-t{font-weight:600}
.ch-tb{border-collapse:collapse;background:#fff;color:#222}.ch-tb th,.ch-tb td{border:1px solid #ccc;padding:.2cqw .5cqw;text-align:right}.ch-tb th{background:#f2f2f2;text-align:center}
.tb td{border:max(1px,.08cqw) solid #9a9a9a;vertical-align:top;padding:0}
.tb .tx{padding:.3cqw .5cqw}
.img-miss{background:repeating-linear-gradient(45deg,#eee,#eee 6px,#f7f7f7 6px,#f7f7f7 12px)}
.other .tx{font-size:1.4cqw;color:#555}
</style>""".replace("@FONTS@", FONT_STACK)


def render(path: Path) -> Dict:
    """{'html': 문서 전체, 'slides': 수}"""
    with zipfile.ZipFile(path) as zf:
        deck = _Deck(zf)
        pres_part = "ppt/presentation.xml"
        pres = deck.xml(pres_part)
        if pres is None:
            raise ValueError("PPTX 구조를 읽지 못했습니다(presentation.xml 없음).")
        sz = pres.find(P + "sldSz")
        sw, sh = (int(sz.get("cx", 12192000)), int(sz.get("cy", 6858000))) if sz is not None else (12192000, 6858000)
        prels = deck.rels(pres_part)
        theme_part = deck.rel_of(pres_part, "theme")
        slides = []
        for s in pres.findall("./" + P + "sldIdLst/" + P + "sldId"):
            rid = s.get(R + "id")
            if rid in prels:
                slides.append(prels[rid][0])
        if not slides:   # 목록이 없으면 이름 순
            slides = sorted((n for n in deck.names if re.match(r"ppt/slides/slide\d+\.xml$", n)), key=lambda n: int(re.sub(r"\D", "", n) or 0))
        out = []
        for no, part in enumerate(slides, 1):
            sroot = deck.xml(part)
            if sroot is None:
                continue
            layout_part = deck.rel_of(part, "slideLayout")
            master_part = deck.rel_of(layout_part, "slideMaster") if layout_part else None
            lroot, mroot = deck.xml(layout_part) if layout_part else None, deck.xml(master_part) if master_part else None
            tpart = (deck.rel_of(master_part, "theme") if master_part else None) or theme_part
            deck.theme = _theme_colors(deck.xml(tpart)) if tpart else {}
            styles = _text_styles(mroot, deck.theme, sw)
            ph_maps = [_ph_map(lroot), _ph_map(mroot)]
            hidden = sroot.get("show") == "0"
            deck.no = no   # 쪽 번호 칸(fld slidenum)에 넣을 번호
            # 배경: 슬라이드 → 레이아웃 → 마스터
            bg = None
            for prt, rt in ((part, sroot), (layout_part, lroot), (master_part, mroot)):
                if rt is not None and prt:
                    bg = _bg(rt, _Ctx(deck, prt, sw, sh, [], styles))
                    if bg:
                        break
            layers = []
            show_master = sroot.get("showMasterSp") != "0" and (lroot is None or lroot.get("showMasterSp") != "0")
            for prt, rt, on in ((master_part, mroot, show_master), (layout_part, lroot, sroot.get("showMasterSp") != "0")):
                if rt is None or not on:
                    continue
                tree = rt.find(".//" + P + "spTree")
                if tree is not None:
                    cx = _Ctx(deck, prt, sw, sh, [], styles)
                    layers.append("".join(_shape(el, cx, master_layer=True) for el in tree))
            tree = sroot.find(".//" + P + "spTree")
            if tree is not None:
                cx = _Ctx(deck, part, sw, sh, ph_maps, styles)
                layers.append("".join(_shape(el, cx) for el in tree))
            style = f"aspect-ratio:{sw}/{sh};" + (f"background:{bg};" if bg else "")
            out.append(f'<div class="sw" id="slide-{no}"><p class="no">슬라이드 {no}{" · 숨김" if hidden else ""}</p>'
                       f'<div class="slide" style="{style}">{"".join(layers)}</div></div>')
        if not out:
            raise ValueError("슬라이드가 없습니다.")
    doc = f'<!doctype html><html><head><meta charset="utf-8">{CSS}</head><body><div class="deck">{"".join(out)}</div></body></html>'
    return {"html": doc, "slides": len(out)}
