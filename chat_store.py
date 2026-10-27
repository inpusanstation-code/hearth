"""대화 세션 저장 — data/chats/<id>.json 하나가 대화 하나.

화면(localStorage)에 두지 않는 이유: 포트가 바뀌면(8765가 쓰이고 있으면 8766…) 브라우저 저장소가 통째로 바뀐다.
메시지: {"role": "user"|"assistant", "content", "mode", "sources"?, "ts"}
"""
import json
import threading
import time
import uuid
from pathlib import Path

from config import DATA_DIR

CHATS_DIR = DATA_DIR / "chats"
CHATS_DIR.mkdir(parents=True, exist_ok=True)
_lock = threading.Lock()


def _path(chat_id: str) -> Path:
    if not chat_id or not all(c.isalnum() for c in chat_id):
        raise ValueError("잘못된 대화 id")
    return CHATS_DIR / f"{chat_id}.json"


def _read(chat_id: str) -> dict:
    p = _path(chat_id)
    if not p.exists():
        raise FileNotFoundError(chat_id)
    return json.loads(p.read_text(encoding="utf-8"))


def _write(chat: dict) -> None:
    p = _path(chat["id"])
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(chat, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def _summary(chat: dict) -> dict:
    """사이드바용: 제목·시각과 질문 목록(펼치면 보이는 항목). index는 messages 안의 위치"""
    questions = [{"index": i, "text": m["content"][:120], "mode": m.get("mode", "rag")}
                 for i, m in enumerate(chat.get("messages", [])) if m.get("role") == "user"]
    return {"id": chat["id"], "title": chat.get("title") or "새 대화", "created": chat.get("created", 0),
            "updated": chat.get("updated", 0), "pinned": bool(chat.get("pinned")), "questions": questions}


def list_chats() -> list:
    out = []
    with _lock:
        for p in CHATS_DIR.glob("*.json"):
            try:
                out.append(_summary(json.loads(p.read_text(encoding="utf-8"))))
            except (OSError, ValueError, KeyError):
                continue
    out.sort(key=lambda c: (not c["pinned"], -c["updated"]))
    return out


def get_chat(chat_id: str) -> dict:
    with _lock:
        return _read(chat_id)


def create_chat(title: str = "") -> dict:
    now = time.time()
    chat = {"id": uuid.uuid4().hex[:12], "title": title.strip()[:80], "created": now, "updated": now, "messages": []}
    with _lock:
        _write(chat)
    return _summary(chat)


def update_chat(chat_id: str, title: str | None = None, pinned: bool | None = None) -> dict:
    with _lock:
        chat = _read(chat_id)
        if title is not None:
            chat["title"] = title.strip()[:80]
        if pinned is not None:
            chat["pinned"] = pinned
        _write(chat)
    return _summary(chat)


def delete_chat(chat_id: str) -> None:
    with _lock:
        p = _path(chat_id)
        if p.exists():
            p.unlink()


def append_messages(chat_id: str, messages: list) -> dict:
    """메시지를 덧붙인다. 제목이 비어 있으면 첫 질문으로 정한다."""
    now = time.time()
    with _lock:
        chat = _read(chat_id)
        for m in messages:
            m = {k: v for k, v in m.items() if k in ("role", "content", "mode", "sources")}
            m["ts"] = now
            chat.setdefault("messages", []).append(m)
        if not chat.get("title"):
            first = next((m["content"] for m in chat["messages"] if m.get("role") == "user"), "")
            chat["title"] = " ".join(first.split())[:40] or "새 대화"
        chat["updated"] = now
        _write(chat)
    return _summary(chat)
