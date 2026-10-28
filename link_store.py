"""링크 모아 보기 — 탐색기의 🔗 링크 구역.

- 앱에서 링크·태그를 만들면 만든 시각을 data/link_log.json에 남긴다
  (PDF 등에 건 연결은 거는 순간, .md·.txt 노트는 저장할 때 이전 내용과 비교해 새로 생긴 것만).
- 목록은 늘 볼트의 '지금' 링크로 만든다. 기록에 있는 것은 '최근 만든 링크'(시각 순), 나머지는 문서별로.
  지운 링크는 기록이 있어도 나오지 않는다.
"""
import json
import re
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List

from config import DATA_DIR, get_active_local_vault_dir
from document_extractor import is_editable_text_document, read_document_content

LOG_FILE = DATA_DIR / "link_log.json"
LOG_LIMIT = 1000
_lock = threading.Lock()

FRONTMATTER = re.compile(r"^---\s*\n.*?\n---\s*\n", re.DOTALL)
CODE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
WIKILINK = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|([^\]]+))?\]\]")
HASHTAG = re.compile(r"(?<!\S)#([a-zA-Z0-9가-힣_\-/]+)")


def parse_links(content: str) -> List[Dict[str, Any]]:
    """본문의 [[대상|글]]과 #태그 (머리말·코드는 뺀다). 숫자뿐인 #1 같은 건 태그로 보지 않는다"""
    body = CODE.sub(" ", FRONTMATTER.sub("", content or "", count=1))
    out = []
    for m in WIKILINK.finditer(body):
        target = m.group(1).strip()
        out.append({"kind": "link", "target": target, "tag": "", "text": (m.group(2) or target).strip()})
    for m in HASHTAG.finditer(body):
        tag = m.group(1)
        if not tag.isdigit():
            out.append({"kind": "tag", "target": "", "tag": tag, "text": "#" + tag})
    return out


def _masked(content: str) -> str:
    """머리말·코드를 같은 길이의 빈칸으로 — 찾은 위치가 원문 위치와 그대로 맞게"""
    blank = lambda m: re.sub(r"[^\n]", " ", m.group(0))
    return CODE.sub(blank, FRONTMATTER.sub(blank, content or "", count=1))


def unlink(content: str, kind: str, target: str, tag: str, text: str, occ: int = 0):
    """노트 본문에서 그 링크·태그(같은 것이 여럿이면 occ번째)를 풀어 글만 남긴다.
    [[대상|글]] → 글, [[대상]] → 대상, #태그 → 태그. 못 찾으면 None"""
    body = _masked(content)
    hits = []
    if kind == "link":
        for m in WIKILINK.finditer(body):
            t = m.group(1).strip()
            if t == target and (m.group(2) or t).strip() == text:
                hits.append((m.start(), m.end(), (m.group(2) or t).strip()))
    else:
        for m in HASHTAG.finditer(body):
            if m.group(1) == tag:
                hits.append((m.start(), m.end(), tag))
    if not 0 <= occ < len(hits):
        return None
    start, end, plain = hits[occ]
    return content[:start] + plain + content[end:]


def _key(source: str, it: Dict[str, Any]):
    return (source, it.get("kind") or ("link" if it.get("target") else "tag"), it.get("target") or "", it.get("tag") or "", it.get("text") or "")


def _read_log() -> List[Dict[str, Any]]:
    try:
        return json.loads(LOG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _append(entries: List[Dict[str, Any]]) -> None:
    if not entries:
        return
    with _lock:
        log = _read_log() + entries
        tmp = LOG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(log[-LOG_LIMIT:], ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(LOG_FILE)


def log_items(source: str, items: List[Dict[str, Any]]) -> None:
    now = time.time()
    _append([{"ts": now, "source": source, "kind": it.get("kind") or ("link" if it.get("target") else "tag"),
              "target": it.get("target") or "", "tag": it.get("tag") or "", "text": it.get("text") or ""} for it in items])


def log_note_save(source: str, old_content: str, new_content: str) -> None:
    """노트를 저장할 때: 새 내용에만 있는 링크·태그를 기록한다(같은 링크가 늘어난 만큼만)"""
    old = Counter(_key(source, it) for it in parse_links(old_content))
    new_items = parse_links(new_content)
    added = Counter(_key(source, it) for it in new_items) - old
    picked = []
    for it in new_items:
        k = _key(source, it)
        if added[k] > 0:
            added[k] -= 1
            picked.append(it)
    log_items(source, picked)


def collect(notes: List[Dict[str, Any]], sync_manager, settings) -> Dict[str, Any]:
    """지금 볼트의 링크 전부 → {recent: [...], others: [...]}"""
    vault = get_active_local_vault_dir(settings)
    log = _read_log()
    logged_ts: Dict[tuple, float] = {}
    logged_sources = set()
    for e in log:
        logged_ts[_key(e["source"], e)] = max(logged_ts.get(_key(e["source"], e), 0), e.get("ts", 0))
        logged_sources.add(e["source"])
    titles = {n["rel_path"]: n["title"] for n in notes}

    current: List[Dict[str, Any]] = []
    for n in notes:
        rel = n["rel_path"]
        if n.get("companion_of"):
            src = n["companion_of"]
            for i, a in enumerate(sync_manager.read_annotations(src, settings)):
                current.append({"source": src, "kind": "link" if a["target"] else "tag", "target": a["target"], "tag": a["tag"],
                                "text": a["text"], "nth": a.get("nth"), "ann_index": i, "editable": False})
            continue
        if not is_editable_text_document(rel) or not (n.get("wikilinks") or rel in logged_sources):
            continue
        try:
            content = read_document_content(sync_manager._resolve_safe_note_path(rel, vault))   # '@소스/…'도 그 폴더에서
        except Exception:
            continue
        occ: Counter = Counter()
        for it in parse_links(content):
            k = _key(rel, it)
            occ[k] += 1   # 같은 링크가 여럿일 때 몇 번째인지(지울 때 그 자리만)
            # 텍스트 노트의 태그는 앱에서 단 것만(원래 있던 #태그는 태그 구역에서 본다)
            if it["kind"] == "tag" and k not in logged_ts:
                continue
            current.append({"source": rel, **it, "editable": True, "occ": occ[k] - 1})

    recent, others, seen = [], [], set()
    for it in current:
        it["source_title"] = titles.get(it["source"], Path(it["source"]).stem)
        k = _key(it["source"], it)
        if k in logged_ts and k not in seen:
            seen.add(k)   # 같은 링크가 여러 번 있으면 '최근'에는 하나만
            recent.append({**it, "ts": logged_ts[k]})
        else:
            others.append(it)
    recent.sort(key=lambda x: -x["ts"])
    others.sort(key=lambda x: (x["source_title"].lower(), x["text"]))
    return {"recent": recent, "others": others}
