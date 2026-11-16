"""📄 한글(HWP·HWPX) 문서 모양 HTML — 휴대폰 화면 `hwpHtml`/`hwpxHtml`(hearth-mobile ui/mobile.html)을 파이썬으로 옮긴 것.
데스크톱 노트 화면의 서식 보기와 휴대폰 PC 연결 모드의 문서 모양 보기(`/api/notes/rendered`)가 쓴다.

HWP 5: OLE 묶음 → BodyText/Section* (보통 deflate 압축) → 레코드(머리 32비트: 태그 10·수준 10·크기 12비트), 수준(level)으로 나무.
문단 66 · 글 67 · 글자 모양 위치 68 · 조종 71('tbl ' 표 = TABLE 77 + 칸마다 LIST_HEADER 72 + 그 칸 문단 / 'gso ' 그림 = PICTURE 85의 BinData 번호).
DocInfo: CHAR_SHAPE 21(굵게·기울임·밑줄·크기·색) · PARA_SHAPE 25(정렬·들여쓰기) · BIN_DATA 18(그림 → BinData/BIN000N.확장자).
그림은 data: 주소로 넣는다(데스크톱 화면·휴대폰 상자 모두 따로 받을 길이 없어서).
"""
import base64
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from html import escape as _esc
from pathlib import Path

IMG_MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif", "bmp": "image/bmp", "webp": "image/webp"}
IMG_MAX = 6_000_000
ALIGN = ["justify", "left", "right", "center", "justify", "justify"]
EXT_CTRL = {1, 2, 3, 11, 12, 14, 15, 16, 17, 18, 21, 22, 23}
INL_CTRL = {4, 5, 6, 7, 8, 9, 19, 20}
STYLE = ("<style>.hw-tw{overflow-x:auto;margin:.6em 0}.hw-t{border-collapse:collapse;font-size:.92em}"
         ".hw-t td{border:1px solid #999;padding:4px 6px;vertical-align:top;min-width:2.6em;background:none!important;font-weight:inherit}"
         ".hw-t td p{margin:.15em 0}.hw-pic{margin:.5em 0}.hw-pic img{max-width:100%;height:auto;display:inline-block;margin:0}"
         ".hw-box{border:1px dashed #bbb;padding:6px;margin:.5em 0}</style>")


def _inflate(data: bytes) -> bytes:
    """압축 끝 뒤에 남은 바이트가 있어도 된다(실제 한글 파일에서 흔함)"""
    try:
        return zlib.decompressobj(-15).decompress(data)
    except zlib.error:
        return data


def _img_uri(data: bytes, ext: str) -> str:
    """그림 → data: 주소. Pillow가 있으면 1200px 넘는 그림은 줄이고 BMP 같은 무압축은 JPEG(투명하면 PNG)로 — 한 문서가 수십 MB가 되지 않게"""
    mime = IMG_MIME.get(ext, "image/png")
    try:
        from io import BytesIO
        from PIL import Image
        im = Image.open(BytesIO(data))
        big = max(im.size) > 1200
        if big or ext == "bmp" or len(data) > 400_000:
            if big:
                im.thumbnail((1200, 1200))
            buf = BytesIO()
            if im.mode in ("RGBA", "LA", "P") and ("transparency" in im.info or im.mode != "P"):
                im.save(buf, "PNG", optimize=True); mime = "image/png"
            else:
                im.convert("RGB").save(buf, "JPEG", quality=82, optimize=True); mime = "image/jpeg"
            if buf.tell() < len(data):
                data = buf.getvalue()
            else:
                mime = IMG_MIME.get(ext, "image/png")
    except Exception:
        pass
    if len(data) > IMG_MAX:
        return ""
    return f"data:{mime};base64," + base64.b64encode(data).decode()


def _px(hu: int) -> int:
    return round(hu / 75)   # HWPUNIT(1/7200인치) → 화면 px(96dpi)


class _Rec:
    __slots__ = ("tag", "level", "data")

    def __init__(self, tag, level, data):
        self.tag, self.level, self.data = tag, level, data

    def u16(self, o):
        return struct.unpack_from("<H", self.data, o)[0] if o + 2 <= len(self.data) else 0

    def u32(self, o):
        return struct.unpack_from("<I", self.data, o)[0] if o + 4 <= len(self.data) else 0

    def i32(self, o):
        return struct.unpack_from("<i", self.data, o)[0] if o + 4 <= len(self.data) else 0


def _records(data: bytes) -> list:
    out, off, n = [], 0, len(data)
    while off + 4 <= n:
        h = struct.unpack_from("<I", data, off)[0]
        off += 4
        size = (h >> 20) & 0xFFF
        if size == 0xFFF:
            if off + 4 > n:
                break
            size = struct.unpack_from("<I", data, off)[0]
            off += 4
        out.append(_Rec(h & 0x3FF, (h >> 10) & 0x3FF, data[off:off + size]))
        off += size
    return out


def hwp_html(path: Path) -> str:
    import olefile
    ole = olefile.OleFileIO(str(path))
    try:
        fh = ole.openstream("FileHeader").read()
        props = fh[36] if len(fh) > 36 else 1
        if props & 2:
            raise ValueError("암호가 걸린 한글 문서라 열 수 없습니다.")
        if props & 4:
            raise ValueError("배포용(읽기 전용) 한글 문서라 글이 암호화돼 있어 열 수 없습니다 — 한글 프로그램에서 열어 주세요.")
        compressed = bool(props & 1)
        unz = (lambda b: _inflate(b)) if compressed else (lambda b: b)
        streams = {"/".join(e): e for e in ole.listdir()}
        char_shapes, para_shapes, bins = [], [], []
        if "DocInfo" in streams:
            for r in _records(unz(ole.openstream("DocInfo").read())):
                if r.tag == 21:
                    char_shapes.append((r.i32(42), r.u32(46), r.u32(52)))
                elif r.tag == 25:
                    para_shapes.append(((r.u32(0) >> 2) & 7, r.i32(4)))
                elif r.tag == 18:
                    p = r.u16(0)
                    typ, ext = p & 0xF, ""
                    if typ == 1:
                        n = r.u16(4)
                        ext = "".join(chr(r.u16(6 + i * 2)) for i in range(n)).lower()
                    bins.append((typ, r.u16(2) if typ == 1 else 0, ext, (p >> 4) & 3))
        lower = {k.lower(): k for k in streams}
        pic_cache = {}

        def pic_src(bin_id):
            if bin_id in pic_cache:
                return pic_cache[bin_id]
            url = ""
            if 0 < bin_id <= len(bins):
                typ, sid, ext, comp = bins[bin_id - 1]
                name = lower.get(f"bindata/bin{sid:04x}.{ext}")
                if typ == 1 and name and ext in IMG_MIME:
                    data = ole.openstream(name).read()
                    if comp == 1 or (comp == 0 and compressed):
                        data = _inflate(data)
                    url = _img_uri(data, ext)
            pic_cache[bin_id] = url
            return url

        def ctrl_id(r):
            v = r.u32(0)
            return bytes([(v >> 24) & 255, (v >> 16) & 255, (v >> 8) & 255, v & 255]).decode("latin-1")

        def paras(R, i, level, end):
            html = []
            while i < end:
                r = R[i]
                if r.level < level:
                    break
                if r.tag != 66 or r.level != level:
                    i += 1
                    continue
                j = i + 1
                while j < end and not (R[j].level < level or (R[j].level == level and R[j].tag in (66, 72))):
                    j += 1
                html.append(para(R, i, j, level))
                i = j
                if i < end and R[i].level == level and R[i].tag == 72:
                    break
            return "".join(html), i

        def para(R, i, j, level):
            head = R[i]
            ps = para_shapes[head.u16(8)] if head.u16(8) < len(para_shapes) else (0, 0)
            text, shapes, ctrls = None, [], []
            for k in range(i + 1, j):
                r = R[k]
                if r.level != level + 1:
                    continue
                if r.tag == 67:
                    text = r
                elif r.tag == 68:
                    shapes += [(r.u32(o), r.u32(o + 4)) for o in range(0, len(r.data) - 7, 8)]
                elif r.tag == 71:
                    ctrls.append(k)
            out, run, run_shape, blocks, ci = [], [], -1, [], 0

            def flush():
                if not run:
                    return
                s = _esc("".join(run))
                st = []
                if 0 <= run_shape < len(char_shapes):
                    size, prop, color = char_shapes[run_shape]
                    if prop & 2:
                        st.append("font-weight:700")
                    if prop & 1:
                        st.append("font-style:italic")
                    if ((prop >> 2) & 7) == 1:
                        st.append("text-decoration:underline")
                    if size and size != 1000:
                        st.append(f"font-size:{size / 1000:.2f}em")
                    if color and color != 0xFFFFFFFF:
                        st.append(f"color:rgb({color & 255},{(color >> 8) & 255},{(color >> 16) & 255})")
                out.append(f'<span style="{";".join(st)}">{s}</span>' if st else s)
                run.clear()

            def shape_at(p):
                s = shapes[0][1] if shapes else -1
                for at, sid in shapes:
                    if at <= p:
                        s = sid
                    else:
                        break
                return s

            if text is not None:
                d, o, pos = text.data, 0, 0
                while o + 1 < len(d):
                    c = struct.unpack_from("<H", d, o)[0]
                    sh = shape_at(pos)
                    if sh != run_shape:
                        flush()
                        run_shape = sh
                    if c < 32:
                        if c in EXT_CTRL:
                            if ci < len(ctrls):
                                flush()
                                blocks.append(ctrl(R, ctrls[ci], j))
                                ci += 1
                            o += 14
                            pos += 7
                        elif c in INL_CTRL:
                            if c == 9:
                                run.append("\t")
                            o += 14
                            pos += 7
                        elif c == 10:
                            flush()
                            out.append("<br>")
                        elif c == 24:
                            run.append("-")
                        elif c in (30, 31):
                            run.append(" ")
                    else:
                        run.append(chr(c))
                    o += 2
                    pos += 1
                flush()
            st = []
            al = ALIGN[ps[0]] if ps[0] < len(ALIGN) else ""
            if al and al != "justify":
                st.append("text-align:" + al)
            if ps[1] > 0:
                st.append(f"margin-left:{_px(ps[1] // 2)}px")
            body = re.sub(r"(<br>)+$", "", "".join(out)).strip()
            p = f'<p{" style=" + chr(34) + ";".join(st) + chr(34) if st else ""}>{body}</p>' if body else ""
            return p + "".join(blocks)

        def ctrl(R, k, end):
            r, lv = R[k], R[k].level
            j = k + 1
            while j < end and R[j].level > lv:
                j += 1
            cid = ctrl_id(r)
            if cid == "tbl ":
                return table(R, k, j)
            if cid == "gso ":
                w = _px(r.u32(16))
                for m in range(k + 1, j):
                    if R[m].tag == 85:
                        src = pic_src(R[m].u16(71))
                        if src:
                            return f'<div class="hw-pic"><img src="{src}" style="width:{str(w) + "px" if w > 0 else "auto"}"></div>'
                for m in range(k + 1, j):
                    if R[m].tag == 72:
                        h, _ = paras(R, m + 1, R[m].level, j)
                        if h:
                            return f'<div class="hw-box">{h}</div>'
            return ""

        def table(R, k, j):
            lv = R[k].level + 1
            rows = cols = 0
            cells = []
            for m in range(k + 1, j):
                r = R[m]
                if r.level != lv:
                    continue
                if r.tag == 77:
                    rows, cols = r.u16(4), r.u16(6)
                elif r.tag == 72:
                    h, _ = paras(R, m + 1, lv, j)
                    cells.append((r.u16(10), r.u16(8), r.u16(12) or 1, r.u16(14) or 1, h))
            if not cells:
                return ""
            rows = max([rows] + [c[0] + c[3] for c in cells])
            out = ['<div class="hw-tw"><table class="hw-t">']
            for y in range(rows):
                out.append("<tr>")
                for row, col, cs, rs, h in sorted((c for c in cells if c[0] == y), key=lambda c: c[1]):
                    out.append(f'<td{f" colspan={chr(34)}{cs}{chr(34)}" if cs > 1 else ""}{f" rowspan={chr(34)}{rs}{chr(34)}" if rs > 1 else ""}>{h}</td>')
                out.append("</tr>")
            return "".join(out) + "</table></div>"

        secs = sorted((k for k in streams if re.fullmatch(r"BodyText/Section\d+", k, re.I)), key=lambda k: int(re.search(r"(\d+)$", k).group(1)))
        body = []
        for name in secs:
            R = _records(unz(ole.openstream(name).read()))
            h, _ = paras(R, 0, 0, len(R))
            body.append(h)
        return STYLE + "".join(body)
    finally:
        ole.close()


def hwpx_html(path: Path) -> str:
    z = zipfile.ZipFile(path)
    names = {n.lower(): n for n in z.namelist()}
    read = lambda n: z.read(names[n.lower()]) if n.lower() in names else None
    local = lambda el: el.tag.rsplit("}", 1)[-1]
    kids = lambda el, n: [c for c in el if local(c) == n]
    find_all = lambda el, n: [c for c in el.iter() if local(c) == n]
    items = {}
    hpf = read("Contents/content.hpf")
    if hpf:
        for it in find_all(ET.fromstring(hpf), "item"):
            items[it.get("id")] = (it.get("href"), it.get("media-type") or "image/png")
    para_align, chars = {}, {}
    head = read("Contents/header.xml")
    if head:
        root = ET.fromstring(head)
        for pp in find_all(root, "paraPr"):
            a = next(iter(find_all(pp, "align")), None)
            if a is not None:
                para_align[pp.get("id")] = (a.get("horizontal") or "").lower()
        for cp in find_all(root, "charPr"):
            chars[cp.get("id")] = (int(cp.get("height") or 1000), bool(find_all(cp, "bold")), bool(find_all(cp, "italic")), cp.get("textColor"))
    img_cache = {}

    def img(i):
        if i not in img_cache:
            url = ""
            if i in items:
                href, mime = items[i]
                d = read(href) or read("Contents/" + href)
                if d:
                    url = _img_uri(d, href.rsplit(".", 1)[-1].lower())
            img_cache[i] = url
        return img_cache[i]

    def para(p):
        out, blocks = [], []
        for run in kids(p, "run"):
            h, b, it, color = chars.get(run.get("charPrIDRef"), (1000, False, False, None))
            st = (["font-weight:700"] if b else []) + (["font-style:italic"] if it else [])
            if h and h != 1000:
                st.append(f"font-size:{h / 1000:.2f}em")
            if color and color.lower() not in ("#000000", "none"):
                st.append("color:" + color)
            t = []
            for c in run:
                n = local(c)
                if n == "t":
                    t.append(_esc("".join(c.itertext())).replace("\n", "<br>"))
                elif n == "tbl":
                    blocks.append(table(c))
                elif n == "pic":
                    im = next(iter(find_all(c, "img")), None)
                    sz = next(iter(find_all(c, "curSz") or find_all(c, "sz")), None)
                    src = img(im.get("binaryItemIDRef")) if im is not None else ""
                    w = _px(int(sz.get("width") or 0)) if sz is not None else 0
                    if src:
                        blocks.append(f'<div class="hw-pic"><img src="{src}" style="width:{str(w) + "px" if w > 0 else "auto"}"></div>')
            s = "".join(t)
            if s:
                out.append(f'<span style="{";".join(st)}">{s}</span>' if st else s)
        al = para_align.get(p.get("paraPrIDRef"), "")
        style = f' style="text-align:{al}"' if al and al not in ("justify", "left") else ""
        body = "".join(out)
        return (f"<p{style}>{body}</p>" if body.strip() else "") + "".join(blocks)

    def sub(el):
        sl = next(iter(kids(el, "subList")), el)
        return "".join(para(p) for p in kids(sl, "p"))

    def table(t):
        out = ['<div class="hw-tw"><table class="hw-t">']
        for tr in kids(t, "tr"):
            out.append("<tr>")
            for tc in kids(tr, "tc"):
                sp = next(iter(kids(tc, "cellSpan")), None)
                cs = int(sp.get("colSpan") or 1) if sp is not None else 1
                rs = int(sp.get("rowSpan") or 1) if sp is not None else 1
                out.append(f'<td{f" colspan={chr(34)}{cs}{chr(34)}" if cs > 1 else ""}{f" rowspan={chr(34)}{rs}{chr(34)}" if rs > 1 else ""}>{sub(tc)}</td>')
            out.append("</tr>")
        return "".join(out) + "</table></div>"

    secs = sorted((n for n in z.namelist() if re.fullmatch(r"Contents/section\d+\.xml", n, re.I)), key=lambda n: int(re.search(r"(\d+)\.xml$", n, re.I).group(1)))
    body = []
    for n in secs:
        root = ET.fromstring(z.read(n))
        body.append("".join(para(p) for p in kids(root, "p")))
    return STYLE + "".join(body)
