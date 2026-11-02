"""✨ 보기 좋게 정리 — 문서 내용은 그대로 두고 마크다운 모양만 다듬는다(2026-10-30, 사용자 요청).

AI가 내용을 고치거나 보태지 않게 세 겹으로 막는다:
1. 프롬프트(prompts.TIDY_SYSTEM): 글자 하나 바꾸지 말고 줄바꿈·제목·목록·표만.
2. 코드로 확인(check): 원문과 결과의 글자(한글·영문·숫자)를 세어 빠진 비율·새로 생긴 비율을 본다.
   글자 수로 보므로 끊긴 줄을 잇거나(띄어쓰기 변화) 마크다운 기호를 넣는 건 문제가 안 되고, 문장을 빼거나 보태면 걸린다.
3. 걸리면 무엇이 문제였는지 알려 주고 한 번 더 → 그래도 안 되면 그 구역은 원문을 줄만 이어 그대로 둔다(⚠ 표시).

긴 문서는 구역(약 3,000자)으로 나눠 따로 정리하고(빠뜨리기 쉬운 긴 출력을 피함), 구역 결과는 data/tidy_cache에 남긴다
→ 멈췄다 다시 누르면 된 데부터 이어서, 같은 문서를 다시 정리하면 바로.
"""
import hashlib
import json
import re
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Iterator, List, Optional

import prompts
from config import DATA_DIR

CACHE_DIR = DATA_DIR / "tidy_cache"
MIN_KEEP = 0.98    # 원문 글자 중 결과에 남아야 하는 비율
MAX_ADDED = 0.03   # 결과 글자 중 원문에 없던 비율의 한도
_PAGE = re.compile(r"^#{1,6}\s*\[페이지\s*(\d+)\s*/\s*\d+\]\s*$", re.M)
_PAGE_OUT = re.compile(r"^\s*\*?\s*[—-]*\s*p\.\s*\d+\s*[—-]*\s*\*?\s*$", re.M | re.I)
_LETTERS = re.compile(r"[0-9A-Za-z가-힣ㄱ-ㅎㅏ-ㅣ一-鿿぀-ヿ]")


def split_front(content: str):
    """머리말(--- … ---)과 본문"""
    m = re.match(r"^---\n.*?\n---\n?", content or "", re.S)
    return (m.group(0), content[m.end():]) if m else ("", content or "")


def split_sections(body: str, size: int) -> List[str]:
    """문단 경계로 size자 안팎씩. PDF 쪽 표시(## [페이지 n / N]) 앞에서 끊기를 좋아한다. 한 문단이 아주 길면 줄 단위로"""
    paras = re.split(r"(\n\s*\n)", body)
    units, buf = [], ""
    for p in paras:
        buf += p
        if not p.strip():
            continue
        units.append(buf)
        buf = ""
    if buf:
        if units:
            units[-1] += buf
        else:
            units.append(buf)
    out, cur = [], ""
    for u in units:
        if len(u) > size * 1.5:   # 아주 긴 문단은 줄 단위로 쪼갠다
            for line in u.splitlines(keepends=True):
                if cur and len(cur) + len(line) > size:
                    out.append(cur)
                    cur = ""
                cur += line
            continue
        if cur and (len(cur) + len(u) > size or (_PAGE.match(u.strip()) and len(cur) > size * 0.6)):
            out.append(cur)
            cur = ""
        cur += u
    if cur.strip():
        out.append(cur)
    return out


def _letters(text: str, page_out: bool) -> Counter:
    text = (_PAGE_OUT if page_out else _PAGE).sub("", text or "")
    return Counter(_LETTERS.findall(text))


def check(orig: str, out: str) -> Dict[str, float]:
    """원문 글자가 얼마나 남았나(keep)·새 글자가 얼마나 생겼나(added). 쪽 표시(원문 '## [페이지 n / N]' ↔ 결과 '*p. n*')는 빼고 센다"""
    a, b = _letters(orig, False), _letters(out, True)
    na, nb = sum(a.values()), sum(b.values())
    common = sum((a & b).values())
    return {"keep": common / na if na else 1.0, "added": (nb - common) / nb if nb else 0.0}


def ok(c: Dict[str, float]) -> bool:
    return c["keep"] >= MIN_KEEP and c["added"] <= MAX_ADDED


def plain_fallback(text: str) -> str:
    """AI 정리가 원문과 달라질 때: 원문을 그대로 두되 줄 중간에 끊긴 문장만 잇는다(글자는 그대로)"""
    text = _PAGE.sub(lambda m: f"*p. {m.group(1)}*", text)
    lines, out = text.splitlines(), []
    for ln in lines:
        s = ln.strip()
        if out and out[-1] and s and not re.search(r"[.!?。:;)\]」』\"'다요음함]$", out[-1]) \
                and not re.match(r"^([#*>|\-•·①-⑳]|\d+[.)])", s) and not out[-1].startswith(("#", "|", "*p.")):
            out[-1] = out[-1] + " " + s
        else:
            out.append(s)
    return "\n".join(out)


def _clean(out: str) -> str:
    out = (out or "").strip()
    m = re.match(r"^```(?:markdown|md)?\s*\n(.*)\n```$", out, re.S)   # 코드 블록으로 감싸 보내면 벗긴다
    return m.group(1).strip() if m else out


def tidy_section(llm, text: str, max_tokens: int) -> Dict:
    """구역 하나 → {"text", "ok", "fallback", "keep", "added"}"""
    user = prompts.tidy_user(text)
    res = _clean(llm.chat(prompts.TIDY_SYSTEM, user, max_tokens=max_tokens, temperature=0.0, timeout=180))
    c = check(text, res)
    if not ok(c):
        hint = (f"원문 글자의 {100 - c['keep'] * 100:.1f}%가 빠졌고 {c['added'] * 100:.1f}%가 새로 생겼습니다. "
                "빠뜨리거나 보탠 글이 없게, 원문 글을 그대로 두고 모양만 다시 정리하세요.")
        res2 = _clean(llm.chat(prompts.TIDY_SYSTEM, user + "\n\n[다시]\n" + hint, max_tokens=max_tokens, temperature=0.0, timeout=180))
        c2 = check(text, res2)
        if ok(c2):
            return {"text": res2, "ok": True, "fallback": False, **c2}
        return {"text": plain_fallback(text), "ok": False, "fallback": True, **c}
    return {"text": res, "ok": True, "fallback": False, **c}


def _cache_path(content: str):
    key = hashlib.sha1(f"tidy{prompts.TIDY_VERSION}\0{content}".encode("utf-8", "surrogatepass")).hexdigest()
    return CACHE_DIR / f"{key}.json"


def _load_cache(path) -> Dict[str, Dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


_cache_lock = threading.Lock()


def status(content: str, size: int) -> Dict:
    """AI를 부르지 않고: 구역 수·이미 정리해 둔 구역 수·글자 수 — 읽기 모드가 바로 보여 줄지·자동으로 시작할지 정한다"""
    _, body = split_front(content)
    sections = split_sections(body, size)
    cache = _load_cache(_cache_path(content))
    cached = sum(1 for s in sections if hashlib.sha1(s.encode("utf-8", "surrogatepass")).hexdigest()[:16] in cache)
    return {"total": len(sections), "cached": cached, "chars": len(body)}


def run(content: str, llm, parallel: int, size: int, stop: threading.Event) -> Iterator[Dict]:
    """정리 진행을 내보낸다: start → section(구역마다, 순서대로) … → done. 구역은 parallel개씩 동시에, 내보내기는 순서대로"""
    front, body = split_front(content)
    sections = split_sections(body, size)
    cpath = _cache_path(content)
    cache = _load_cache(cpath)
    hashes = [hashlib.sha1(s.encode("utf-8", "surrogatepass")).hexdigest()[:16] for s in sections]
    cached = sum(1 for h in hashes if h in cache)
    yield {"type": "start", "total": len(sections), "cached": cached, "front": front, "chars": len(body)}
    max_tokens = min(16000, max(2000, int(size * 1.6)))

    def work(i):
        if stop.is_set():
            return None
        h = hashes[i]
        if h in cache:
            return cache[h]
        r = tidy_section(llm, sections[i], max_tokens)
        with _cache_lock:
            cache[h] = r
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cpath.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        return r

    completed = 0
    with ThreadPoolExecutor(max_workers=max(1, parallel)) as ex:
        futures = [ex.submit(work, i) for i in range(len(sections))]
        try:
            for i, f in enumerate(futures):
                try:
                    r = f.result()
                except Exception as e:   # AI 오류: 그 구역은 원문 그대로 두고 계속(캐시에 안 남으니 다시 누르면 그 구역만 다시)
                    r = {"text": plain_fallback(sections[i]), "ok": False, "fallback": True, "error": str(e)}
                if r is None:
                    break
                completed = i + 1
                yield {"type": "section", "i": i, **r}
        finally:
            stop.set()   # 멈춤·창 닫힘(연결 끊김)이면 아직 안 한 구역은 시작하지 않는다
            for f in futures:
                f.cancel()
    yield {"type": "done", "stopped": completed < len(sections), "completed": completed}
