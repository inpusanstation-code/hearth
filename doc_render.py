"""📄 문서를 서식 그대로 보기(데스크톱 노트 화면의 '서식 보기', 휴대폰 PC 연결 모드의 문서 모양 보기):
DOCX(mammoth — 제목·굵게·목록·표·그림) · EPUB(차례대로 장을 이어 붙임, 그림은 data: 주소, 책 CSS·스크립트는 뺌) · FB2 · HTML(원문 그대로, 같은 폴더 파일은 /api/notes/asset).
돌려주는 HTML은 화면이 스크립트를 막은 상자(iframe sandbox)에 넣는다. 위험한 것(script·on…=·javascript:)은 여기서도 걷는다.
"""
import base64
import json
import os
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from urllib.parse import quote, unquote

from bs4 import BeautifulSoup

RICH_EXTS = {".pptx", ".docx", ".epub", ".fb2", ".html", ".htm", ".hwp", ".hwpx", ".xlsx", ".xlsm"}
IMG_MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp", "svg": "image/svg+xml", "bmp": "image/bmp"}
IMG_MAX = 4_000_000   # 이보다 큰 그림은 넣지 않는다(문서 하나가 너무 커지지 않게)


def _clean(soup: BeautifulSoup) -> BeautifulSoup:
    for t in soup(["script", "iframe", "object", "embed", "form", "base", "meta"]):
        t.decompose()
    for t in soup.find_all(True):
        for a in list(t.attrs):
            v = t.attrs[a]
            if a.lower().startswith("on") or (isinstance(v, str) and v.strip().lower().startswith("javascript:")):
                del t.attrs[a]
    return soup


def docx_html(path: Path) -> str:
    import mammoth
    style_map = "p[style-name='Title'] => h1.doc-title:fresh\np[style-name='제목'] => h1.doc-title:fresh\np[style-name='Subtitle'] => h2:fresh"
    with open(path, "rb") as f:
        r = mammoth.convert_to_html(f, style_map=style_map)
    return str(_clean(BeautifulSoup(r.value, "html.parser")))


def _data_uri(zf: zipfile.ZipFile, name: str):
    try:
        info = zf.getinfo(name)
    except KeyError:
        return None
    if info.file_size > IMG_MAX:
        return None
    ext = name.rsplit(".", 1)[-1].lower()
    return f"data:{IMG_MIME.get(ext, 'application/octet-stream')};base64,{base64.b64encode(zf.read(name)).decode()}"


def epub_html(path: Path) -> tuple:
    """(책 제목, 저자, 본문 HTML)"""
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        opf = None
        try:
            root = ET.fromstring(zf.read("META-INF/container.xml"))
            opf = next((e.attrib["full-path"] for e in root.iter() if e.tag.endswith("rootfile") and e.attrib.get("full-path")), None)
        except Exception:
            pass
        opf = opf or next((n for n in names if n.lower().endswith(".opf")), None)
        title, author, manifest, spine = path.stem, "", {}, []
        if opf:
            base = posixpath.dirname(opf)
            o = ET.fromstring(zf.read(opf))
            for e in o.iter():
                tag = e.tag.split("}")[-1].lower()
                if tag == "title" and (e.text or "").strip() and title == path.stem:
                    title = e.text.strip()
                elif tag == "creator" and (e.text or "").strip() and not author:
                    author = e.text.strip()
                elif tag == "item":
                    manifest[e.attrib.get("id", "")] = (posixpath.normpath(posixpath.join(base, unquote(e.attrib.get("href", "")))), e.attrib.get("media-type", ""))
                elif tag == "itemref":
                    spine.append(e.attrib.get("idref", ""))
        files = [manifest[i][0] for i in spine if i in manifest and manifest[i][0] in names]
        if not files:
            files = sorted(n for n in names if n.lower().endswith((".xhtml", ".html", ".htm")))
        if any("META-INF/encryption.xml" == n for n in names):
            enc = zf.read("META-INF/encryption.xml").decode("utf-8", "ignore")
            if any(f in enc for f in files[:3]):
                return title, author, '<p class="bk-note">🔒 이 책은 DRM(복제 방지)이 걸려 있어 열 수 없습니다.</p>'
        parts = []
        for fn in files:
            soup = BeautifulSoup(zf.read(fn).decode("utf-8", "ignore"), "html.parser")
            body = soup.body or soup
            for t in body(["style", "link"]):
                t.decompose()
            d = posixpath.dirname(fn)
            for img in body.find_all(["img", "image"]):
                attr = "src" if img.name == "img" else next((a for a in img.attrs if a.endswith("href")), None)
                if not attr or not img.get(attr):
                    continue
                uri = _data_uri(zf, posixpath.normpath(posixpath.join(d, unquote(img[attr]))))
                if uri:
                    img[attr] = uri
                else:
                    img.decompose()
            for a in body.find_all("a", href=True):
                if not re.match(r"^https?:", a["href"]):
                    a.attrs.pop("href", None)   # 책 안 링크는 상자 안에서 갈 곳이 없다
            _clean(body)
            parts.append(f'<section class="bk-ch">{"".join(str(c) for c in body.contents)}</section>')
        return title, author, '<hr class="bk-sep">'.join(parts)


def fb2_html(path: Path) -> tuple:
    raw = path.read_bytes()
    root = ET.fromstring(raw)
    ns = lambda t: t.split("}")[-1]
    binaries = {e.attrib.get("id"): (e.attrib.get("content-type", "image/jpeg"), (e.text or "").strip()) for e in root.iter() if ns(e.tag) == "binary"}
    title = next((e.text for e in root.iter() if ns(e.tag) == "book-title" and e.text), path.stem)
    author = " ".join((e.text or "") for a in root.iter() if ns(a.tag) == "author" for e in a if ns(e.tag) in ("first-name", "last-name")).strip()

    def conv(e, depth):
        t = ns(e.tag)
        inner = (e.text or "")
        inner = _esc(inner) + "".join(conv(c, depth + (1 if t == "section" else 0)) + _esc(c.tail or "") for c in e)
        if t == "section":
            return f"<section>{inner}</section>"
        if t == "title":
            return f"<h{min(6, depth + 1)}>{re.sub(r'</?p>', ' ', inner)}</h{min(6, depth + 1)}>"
        if t == "p":
            return f"<p>{inner}</p>"
        if t in ("emphasis",):
            return f"<em>{inner}</em>"
        if t == "strong":
            return f"<strong>{inner}</strong>"
        if t == "empty-line":
            return "<br>"
        if t in ("poem", "stanza", "cite", "epigraph"):
            return f"<blockquote>{inner}</blockquote>"
        if t == "v":
            return f"{inner}<br>"
        if t == "image":
            href = next((v for k, v in e.attrib.items() if k.endswith("href")), "").lstrip("#")
            b = binaries.get(href)
            return f'<img src="data:{b[0]};base64,{b[1]}">' if b and len(b[1]) < IMG_MAX * 1.4 else ""
        return inner

    bodies = [e for e in root if ns(e.tag) == "body" and e.attrib.get("name") != "notes"]
    return title, author, "".join(conv(b, 0) for b in bodies)


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fb2_markdown(path: Path) -> str:
    """색인용 글: 장 제목은 ## , 문단은 문단으로"""
    title, author, html = fb2_html(path)
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for el in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "blockquote"]):
        if el.find_parent(["p", "blockquote"]) and el.name != "blockquote":
            continue
        txt = re.sub(r"\s+", " ", el.get_text("")).strip()
        if not txt:
            continue
        out.append(("## " + txt) if el.name.startswith("h") else (("> " + txt) if el.name == "blockquote" else txt))
    return (f"저자: {author}\n\n" if author else "") + "\n\n".join(out)


RENDER_VERSION = 2   # 그리는 방식을 바꾸면 올린다(예전 그림 캐시를 버림)
RENDER_CACHE_KEEP = 60


def render_cached(path: Path, rel_path: str, cache_dir: Path, worker=None) -> Path:
    """그린 결과(JSON 파일)의 경로 — 같은 파일(경로·수정 시각·크기)이면 다시 그리지 않는다(2026-11-20, 사용자: "엑셀이 열리기까지 오래 걸린다").
    worker(ExtractWorker)가 있으면 그 프로세스에서 그린다 — 색인 중에도 서버 프로세스와 다투지 않게"""
    import hashlib
    st = path.stat()
    key = hashlib.sha1(f"{RENDER_VERSION}|{path.resolve()}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8")).hexdigest()
    cache_dir.mkdir(parents=True, exist_ok=True)
    out = cache_dir / f"{key}.json"
    if out.exists() and out.stat().st_size > 0:
        try:
            os.utime(out, None)   # 최근에 쓴 것으로(정리할 때 남게)
        except OSError:
            pass
        return out
    tmp = cache_dir / f"{key}.{os.getpid()}.tmp"
    if worker is not None:
        worker.render(path, rel_path, tmp)
    else:
        tmp.write_text(json.dumps(render(path, rel_path), ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, out)
    try:   # 오래 안 본 것부터 지워 RENDER_CACHE_KEEP개만
        files = sorted(cache_dir.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
        for f in files[RENDER_CACHE_KEEP:]:
            f.unlink(missing_ok=True)
    except OSError:
        pass
    return out


def render(path: Path, rel_path: str) -> dict:
    """{kind: docx|sheet|hwp|slides|ebook|html, html, title, author}"""
    ext = path.suffix.lower()
    if ext == ".docx":
        return {"kind": "docx", "html": docx_html(path)}
    if ext in (".xlsx", ".xlsm"):   # 엑셀 문서 모양: 병합·너비·채움·테두리·글꼴·그림(xlsx_render)
        import xlsx_render
        r = xlsx_render.render(path)
        return {"kind": "sheet", "html": r["html"], "sheets": r["sheets"]}
    if ext in (".hwp", ".hwpx"):   # 한글: 표·그림·글자 모양(hwp_render — 휴대폰 화면의 변환을 옮긴 것)
        import hwp_render
        return {"kind": "hwp", "html": hwp_render.hwp_html(path) if ext == ".hwp" else hwp_render.hwpx_html(path)}
    if ext == ".pptx":   # 슬라이드 모양: 도형·글·그림·표·배경(pptx_render)
        import pptx_render
        r = pptx_render.render(path)
        return {"kind": "slides", "html": r["html"], "slides": r["slides"]}
    if ext == ".epub":
        t, a, h = epub_html(path)
        return {"kind": "ebook", "html": h, "title": t, "author": a}
    if ext == ".fb2":
        t, a, h = fb2_html(path)
        return {"kind": "ebook", "html": h, "title": t, "author": a}
    if ext in (".html", ".htm"):
        raw = path.read_bytes()
        m = re.search(rb'charset=["\']?([\w-]+)', raw[:3000])
        try:
            text = raw.decode((m.group(1).decode() if m else "utf-8"), "replace")
        except LookupError:
            text = raw.decode("utf-8", "replace")
        has_script = bool(re.search(r"<script\b", text, re.I))
        soup = _clean(BeautifulSoup(text, "html.parser"))
        d = posixpath.dirname(rel_path)
        base = "/api/notes/asset/" + quote((d + "/") if d else "", safe="/@")
        # 🔗 링크로 가져온 웹 문서: 원래 사이트 주소의 <base> — 그 사이트의 CSS·그림을 그대로(같은 폴더 파일 대신)
        mb = re.search(r'<base\s[^>]*href=["\'](https?://[^"\']+)["\']', text[:20000], re.I)
        if mb:
            import html as _h
            base = _h.unescape(mb.group(1))
        # claude.ai 화면을 Ctrl+S로 저장한 파일: 바깥 틀(제목 줄·공유 단추)만 있고 결과물은 다른 주소(claudeusercontent)의 상자라 빠져 있다
        claude_shell = bool(re.search(r"claudeusercontent\.com|assets-proxy\.anthropic\.com|사용자가 생성한 것으로 검증되지 않았습니다", text[:400000]))
        return {"kind": "html", "html": str(soup), "base": base, "has_script": has_script, "claude_shell": claude_shell}
    raise ValueError("서식 보기를 지원하지 않는 형식입니다.")
