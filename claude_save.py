"""⬇ claude.ai 결과물을 볼트에 저장 (2026-11-20, 휴대폰 앱 v1.23 `ClaudeSave.kt`와 같은 규칙).

claude.ai/artifact/… 화면은 결과물을 다른 주소의 상자(<uuid>.frame.claudeusercontent.com/_f/<판>/?__frame_v=…)에 그린다.
그 상자 문서 = claude.ai 실행 틀(<!-- frame-runtime --> … <!-- /frame-runtime -->) + 결과물 HTML 그대로이고,
그 주소는 로그인·쿠키 없이 받힌다(목록 API만 Cloudflare 확인) → Hearth 창이 claude.ai 화면의 iframe#frame-content src를 읽어 여기로 넘긴다.
저장본: 실행 틀을 빼고, 바깥 스크립트·CSS(CDN)는 글 안에 넣어 인터넷 없이도 돈다(Google 글꼴만 링크로).
여러 파일 결과물: HTML이 상대 경로로 가리키는 파일을 같은 상자 폴더에서 받아 '받은 문서/<제목>/'에 index.html과 함께.
"""
from __future__ import annotations

import html as _html
import re
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote, urljoin, urlparse

MAX_DOC = 60 * 1024 * 1024
MAX_RES = 15 * 1024 * 1024        # 바깥 파일 하나
MAX_INLINE = 40 * 1024 * 1024     # 넣는 바깥 파일 모두
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36 Hearth"
_RT = re.compile(r"<!--\s*frame-runtime\s*-->.*?<!--\s*/frame-runtime\s*-->", re.S)
_FRAME = re.compile(r"^https://[0-9a-z-]+\.frame\.claudeusercontent\.com/_f/[^/?#]+/", re.I)

# claude.ai 화면(상위 창)에서 결과물 상자 주소 읽기 — 상자 안은 다른 출처라 못 읽어도 iframe의 src는 읽힌다
PROBE_JS = r"""(function(){var f=document.querySelector('iframe#frame-content');
if(!f||!/\.frame\.claudeusercontent\.com\/_f\//.test(f.src||'')){f=[].slice.call(document.querySelectorAll('iframe')).filter(function(x){return /\.frame\.claudeusercontent\.com\/_f\/.*__frame_v=/.test(x.src||'');})[0];}
return f?f.src:'';})()"""

Getter = Callable[[str, int], bytes]


def is_frame_doc(url: str) -> bool:
    return bool(url) and bool(_FRAME.match(url)) and "__frame_v=" in url


def fetch(url: str, max_bytes: int = MAX_DOC) -> bytes:
    import requests
    r = requests.get(url, timeout=(10, 60), stream=True, allow_redirects=True, headers={"User-Agent": UA})
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}")
    data = bytearray()
    for part in r.iter_content(256 * 1024):
        data += part
        if len(data) > max_bytes:
            raise RuntimeError("너무 큰 파일")
    return bytes(data)


def clean(raw: str) -> str:
    """실행 틀을 빼고 결과물 HTML만. 결과물이 온전한 문서(<!doctype>/<html>)면 그것만, 조각이면 틀의 기본 머리(글자·여백)와 함께"""
    m = _RT.search(raw)
    if not m:
        raise ValueError("claude.ai 결과물 모양이 아닙니다(실행 틀을 찾지 못함) — claude.ai가 바뀌었을 수 있어요.")
    no_rt = raw[:m.start()] + raw[m.end():]
    after = raw[m.end():]
    b = re.search(r"<body[^>]*>", after, re.I)
    if not b:
        return no_rt
    content = re.sub(r"\s*</body>\s*</html>\s*$", "", after[b.end():], flags=re.I)
    t = content.lstrip().lower()
    return content.strip() + "\n" if t.startswith("<!doctype") or t.startswith("<html") else no_rt


def _attr(tag: str, name: str) -> Optional[str]:
    m = re.search(r"\b" + name + r"""\s*=\s*("([^"]*)"|'([^']*)'|([^\s>]+))""", tag, re.I)
    if not m:
        return None
    return (m.group(2) if m.group(2) is not None else m.group(3) if m.group(3) is not None else m.group(4)).replace("&amp;", "&")


def inline_external(html: str, get: Getter) -> str:
    """<script src="https://…">(모듈 빼고)·<link rel=stylesheet href="https://…">를 글 안에 넣는다. 못 받으면 원래 태그 그대로"""
    total = [0]
    cache: Dict[str, Optional[str]] = {}

    def load(u: str) -> Optional[str]:
        if u not in cache:
            if total[0] > MAX_INLINE:
                cache[u] = None
            else:
                try:
                    cache[u] = get(u, MAX_RES).decode("utf-8", errors="replace")
                    total[0] += len(cache[u])
                except Exception:
                    cache[u] = None
        return cache[u]

    def js(m: re.Match) -> str:
        tag, attrs = m.group(0), m.group(1)
        src = _attr(attrs, "src")
        if not src or not src.startswith("https://") or (_attr(attrs, "type") or "").lower() == "module":
            return tag
        code = load(src)
        if code is None:
            return tag
        keep = re.sub(r"""\s(src|integrity|crossorigin|referrerpolicy)\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)""", "", attrs, flags=re.I)
        keep = re.sub(r"\s(async|defer)\b", "", keep, flags=re.I)
        return f"<!-- {src} -->\n<script{keep}>" + re.sub(r"</(script)", r"<\\/\1", code, flags=re.I) + "\n</script>"

    html = re.sub(r"<script\b([^>]*)>\s*</script>", js, html, flags=re.I)

    def css(m: re.Match) -> str:
        tag = m.group(0)
        if "stylesheet" not in (_attr(tag, "rel") or "").lower().split():
            return tag
        href = _attr(tag, "href")
        if not href or not href.startswith("https://") or "fonts.googleapis.com" in href:
            return tag
        text = load(href)
        if text is None:
            return tag

        def absu(u: re.Match) -> str:   # CSS 안 상대 주소(글꼴·그림)는 원래 주소 기준 절대 주소로
            v = u.group(2)
            if v.startswith(("data:", "#")) or re.match(r"^[a-z]+:", v, re.I):
                return u.group(0)
            return f'url("{urljoin(href, v)}")'
        text = re.sub(r"""url\(\s*(['"]?)([^'")]+)\1\s*\)""", absu, text)
        media = _attr(tag, "media")
        return f"<!-- {href} -->\n<style" + (f' media="{media}"' if media else "") + ">" + re.sub(r"</(style)", r"<\\/\1", text, flags=re.I) + "\n</style>"

    return re.sub(r"<link\b[^>]*>", css, html, flags=re.I)


def title_of(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", "", m.group(1)))).strip() if m else ""


def stamp(html: str, source: str) -> str:
    """어디서 저장했는지 주석(<!doctype> 바로 뒤). 시각은 넣지 않는다 — 다시 저장해도 같은 내용이면 같은 파일"""
    note = f"<!-- Hearth: claude.ai 결과물 {source.replace('--', '%2D%2D')} 에서 저장 -->"
    m = re.match(r"\s*<!doctype[^>]*>", html, re.I)
    return html[:m.end()] + "\n" + note + html[m.end():] if m else note + "\n" + html


def relative_refs(html: str) -> List[str]:
    """HTML이 상대 경로로 가리키는 파일(여러 파일 결과물의 CSS·JS·그림). 스크립트 안 문자열은 보지 않는다"""
    out: List[str] = []
    for m in re.finditer(r"""<(?:script|link|img|source|video|audio|iframe)\b[^>]*?\s(?:src|href)\s*=\s*("([^"]*)"|'([^']*)')""", html, re.I):
        v = (m.group(2) if m.group(2) is not None else m.group(3) or "").strip()
        if not v or v.startswith(("#", "//", "data:", "blob:", "javascript:")) or re.match(r"^[a-z][a-z0-9+.-]*:", v, re.I):
            continue
        v = v.split("#")[0].split("?")[0]
        if v and v not in out:
            out.append(v)
    return out


def safe_name(t: str, fallback: str = "Claude 결과물") -> str:
    return re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", t or "").strip(" .")[:80] or fallback


def build(frame_url: str, source: str, get: Getter = fetch) -> Tuple[str, str, Dict[str, bytes]]:
    """→ (저장할 HTML, 제목, {상대 경로: 내용})"""
    if not is_frame_doc(frame_url):
        raise ValueError("claude.ai 결과물 상자 주소가 아닙니다.")
    raw = get(frame_url, MAX_DOC).decode("utf-8", errors="replace")
    if "challenge-platform" in raw and len(raw) < 60000 and "frame-runtime" not in raw:
        raise ValueError("claude.ai가 봇 확인 화면만 돌려줬습니다 — 결과물이 다 뜬 뒤 다시 눌러 주세요.")
    html = clean(raw)
    base = frame_url.split("?")[0].split("#")[0]
    base = base[:base.rfind("/") + 1]
    extras: Dict[str, bytes] = {}
    for ref in relative_refs(html):
        full = urljoin(base, ref)
        if not full.startswith(base) or full == base:
            continue
        rel = unquote(urlparse(full).path[len(urlparse(base).path):])
        if not rel or rel.startswith("_") or any(p in ("", ".", "..") for p in rel.split("/")):
            continue
        try:
            extras[rel] = get(full, MAX_RES)
        except Exception:
            pass
    html = inline_external(html, get)
    return stamp(html, source), title_of(html), extras


def save_to_vault(vault: Path, frame_url: str, source: str, folder: str = "받은 문서", get: Getter = fetch) -> Dict[str, object]:
    """볼트 '받은 문서/<제목>.html'(여러 파일이면 '받은 문서/<제목>/index.html')에 저장 → {path(볼트 기준), name, title, files, written}"""
    html, title, extras = build(frame_url, source, get)
    name = safe_name(title)
    body = html.encode("utf-8")
    dest_dir = vault / folder
    dest_dir.mkdir(parents=True, exist_ok=True)
    written = False
    if not extras:
        dest = dest_dir / f"{name}.html"
        n = 2
        while dest.exists() and dest.read_bytes() != body:
            dest = dest_dir / f"{name} ({n}).html"
            n += 1
        if not dest.exists():
            dest.write_bytes(body)
            written = True
    else:
        root = dest_dir / name
        for rel, data in extras.items():
            p = (root / rel).resolve()
            if root.resolve() not in p.parents:
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        dest = root / "index.html"
        written = not dest.exists() or dest.read_bytes() != body
        if written:
            dest.write_bytes(body)
    return {"path": dest.relative_to(vault).as_posix(), "name": dest.name, "title": name, "files": len(extras), "written": written}
