"""🔖 북마크·💬 주석 — 데스크톱 화면과 휴대폰(PC 연결 모드)이 같은 것을 본다(data/marks.json).

한 표시 = 문서 경로 + 자리(PDF 쪽·문단, 아니면 화면 덩어리 순번) + 고른 글 앞부분(자리가 바뀌어도 글로 다시 찾는다) + 주석.
휴대폰 mobile.html의 표시와 같은 모양: {id, path, title, kind pdf|frame|text, page, para, idx, where, text, note, ts, edited}
"""
import json
import threading
import time

from config import DATA_DIR

STORE = DATA_DIR / "marks.json"
_lock = threading.Lock()
FIELDS = ("id", "path", "title", "kind", "page", "para", "idx", "where", "text", "note", "ts", "edited", "dev")   # dev: phone | desktop — 어디서 달았나


def _load() -> list:
    try:
        d = json.loads(STORE.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _save(marks: list) -> None:
    STORE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(marks, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STORE)


def _clean(m: dict) -> dict:
    out = {k: m.get(k) for k in FIELDS if k in m}
    out["id"] = str(out.get("id") or "")[:40]
    out["path"] = str(out.get("path") or "")[:600]
    out["title"] = str(out.get("title") or "")[:200]
    out["kind"] = out.get("kind") if out.get("kind") in ("pdf", "frame", "text") else "text"
    for k in ("page", "para", "idx"):
        try:
            out[k] = int(out.get(k) if out.get(k) is not None else (0 if k == "page" else -1))
        except (TypeError, ValueError):
            out[k] = 0 if k == "page" else -1
    out["where"] = str(out.get("where") or "")[:120]
    out["dev"] = out.get("dev") if out.get("dev") in ("phone", "desktop") else "desktop"
    out["text"] = str(out.get("text") or "")[:400]
    out["note"] = str(out.get("note") or "")[:20000]
    now = int(time.time() * 1000)
    out["ts"] = int(out.get("ts") or now)
    out["edited"] = int(out.get("edited") or out["ts"])
    return out


def list_marks(path: str = "") -> list:
    with _lock:
        marks = _load()
    return [m for m in marks if not path or m.get("path") == path]


def upsert(mark: dict) -> dict:
    m = _clean(mark)
    if not m["id"] or not m["path"]:
        raise ValueError("id와 path가 필요합니다.")
    with _lock:
        marks = [x for x in _load() if x.get("id") != m["id"]]
        marks.append(m)
        _save(marks)
    return m


def delete(mark_id: str) -> bool:
    with _lock:
        marks = _load()
        left = [x for x in marks if x.get("id") != mark_id]
        if len(left) != len(marks):
            _save(left)
            return True
    return False


def rename_path(old: str, new: str) -> int:
    """문서 이름·자리가 바뀌면 그 문서의 표시도 따라간다"""
    n = 0
    with _lock:
        marks = _load()
        for m in marks:
            if m.get("path") == old:
                m["path"] = new
                n += 1
        if n:
            _save(marks)
    return n
