"""조각 글 저장소 — 조각의 글(documents)과 clean_snippet을 ChromaDB 밖 SQLite에 둔다(data/chroma_db/chunks.sqlite).

ChromaDB는 넣은 글마다 자기 전문 검색 색인(FTS)을 만든다. Hearth는 그 색인을 쓰지 않는데(where_document 없음 —
키워드 찾기는 keyword_index.py) 저장 시간의 대부분이 거기 들었다(2026-11-20, 실제 크기 조각 2만 개 위에 넣기):
  글 + 메타 전체 6.36ms/조각 · 글 없이 2.55 · 글 없이 + clean_snippet(조각 앞 240자) 뺀 메타 1.12 · 벡터만 0.61.
그래서 ChromaDB에는 벡터와 작은 메타만 넣고, 글은 여기에. `StoredCollection`이 ChromaDB 컬렉션을 감싸
넣을 때 빼고 읽을 때 다시 채우므로 rag_engine의 호출은 그대로다.

예전 색인(글이 ChromaDB 안에 있음)은 다시 색인하지 않는다: 여기 없는 조각은 ChromaDB에서 글을 읽는다.
"""
import sqlite3
import threading
from typing import Any, Dict, List, Optional, Sequence

from config import CHROMA_DB_DIR

DB_FILE = CHROMA_DB_DIR / "chunks.sqlite"
SNIP_KEY = "clean_snippet"
_DEFAULT_INCLUDE = ["metadatas", "documents"]   # ChromaDB get()의 기본

_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        DB_FILE.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(str(DB_FILE), check_same_thread=False, timeout=30)
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
        _conn.execute("CREATE TABLE IF NOT EXISTS c (id TEXT PRIMARY KEY, doc TEXT, snip TEXT)")
    return _conn


def _put(rows: Sequence[tuple]) -> None:
    with _lock:
        db = _db()
        db.executemany("INSERT OR REPLACE INTO c (id, doc, snip) VALUES (?, ?, ?)", rows)
        db.commit()


def _fetch(ids: Sequence[str]) -> Dict[str, tuple]:
    out: Dict[str, tuple] = {}
    ids = list(ids)
    with _lock:
        db = _db()
        for s in range(0, len(ids), 500):
            part = ids[s:s + 500]
            q = f"SELECT id, doc, snip FROM c WHERE id IN ({','.join('?' * len(part))})"
            out.update({i: (d, sn) for i, d, sn in db.execute(q, part)})
    return out


def _remove(ids: Sequence[str]) -> None:
    ids = list(ids)
    if not ids:
        return
    with _lock:
        db = _db()
        for s in range(0, len(ids), 500):
            part = ids[s:s + 500]
            db.execute(f"DELETE FROM c WHERE id IN ({','.join('?' * len(part))})", part)
        db.commit()


def clear() -> None:
    with _lock:
        db = _db()
        db.execute("DELETE FROM c")
        db.commit()


class StoredCollection:
    """ChromaDB 컬렉션 감싸기 — upsert/add는 글·clean_snippet을 여기 저장하고 빼서 넘기고, get/query는 다시 채운다.
    그 밖의 것(count, modify …)은 그대로 넘긴다."""

    def __init__(self, col):
        self._col = col

    def __getattr__(self, name):
        return getattr(self._col, name)

    # ---------- 쓰기 ----------
    def _split(self, ids, documents, metadatas):
        """글·clean_snippet을 여기 저장하고, ChromaDB에 넘길 메타(clean_snippet 뺌)를 돌려준다"""
        metas = None
        snips: List[Optional[str]] = [None] * len(ids)
        if metadatas is not None:
            metas = []
            for k, m in enumerate(metadatas):
                m = dict(m or {})
                snips[k] = m.pop(SNIP_KEY, None)
                metas.append(m or None)
        _put([(i, d, s) for i, d, s in zip(ids, documents, snips)])
        return metas

    def upsert(self, ids, documents=None, metadatas=None, embeddings=None, **kw):
        if documents is None or embeddings is None:
            # 벡터를 ChromaDB가 글로 계산하는 길(임베딩 계산 실패 시)은 글이 있어야 한다 → 예전처럼 그대로
            return self._col.upsert(ids=ids, documents=documents, metadatas=metadatas, embeddings=embeddings, **kw)
        return self._col.upsert(ids=ids, metadatas=self._split(ids, documents, metadatas), embeddings=embeddings, **kw)

    def add(self, ids, documents=None, metadatas=None, embeddings=None, **kw):
        if documents is None or embeddings is None:
            return self._col.add(ids=ids, documents=documents, metadatas=metadatas, embeddings=embeddings, **kw)
        return self._col.add(ids=ids, metadatas=self._split(ids, documents, metadatas), embeddings=embeddings, **kw)

    def delete(self, ids=None, where=None, **kw):
        gone = list(ids or [])
        if where is not None:
            try:
                gone += self._col.get(where=where, include=[])["ids"]
            except Exception:
                pass
        res = self._col.delete(ids=ids, where=where, **kw)
        _remove(gone)
        return res

    # ---------- 읽기 ----------
    def _fill(self, ids: List[str], want_docs: bool, metas: Optional[List[Any]]):
        """ids 순서대로 글 목록을 만들고 metas에 clean_snippet을 다시 넣는다. 여기 없는 조각은 ChromaDB에서 글을(예전 색인)"""
        got = _fetch(ids)
        docs: List[Optional[str]] = []
        missing = []
        for k, i in enumerate(ids):
            row = got.get(i)
            if row is None:
                missing.append(k)
                docs.append(None)
                continue
            docs.append(row[0])
            if metas is not None and row[1] is not None:
                m = metas[k] if metas[k] is not None else {}
                if SNIP_KEY not in m:
                    m = dict(m)
                    m[SNIP_KEY] = row[1]
                metas[k] = m
        if missing and want_docs:
            try:
                old = self._col.get(ids=[ids[k] for k in missing], include=["documents"])
                by = dict(zip(old["ids"], old.get("documents") or []))
                for k in missing:
                    docs[k] = by.get(ids[k])
            except Exception:
                pass
        return docs

    def get(self, ids=None, where=None, limit=None, offset=None, where_document=None, include=None, **kw):
        inc = list(_DEFAULT_INCLUDE if include is None else include)
        want_docs = "documents" in inc
        inner = [x for x in inc if x != "documents"]
        res = self._col.get(ids=ids, where=where, limit=limit, offset=offset, where_document=where_document,
                            include=inner, **kw)
        if not (want_docs or "metadatas" in inc):
            return res
        out = dict(res)
        metas = list(res.get("metadatas")) if res.get("metadatas") is not None else None
        docs = self._fill(list(res.get("ids") or []), want_docs, metas)
        if metas is not None:
            out["metadatas"] = metas
        if want_docs:
            out["documents"] = docs
            out["included"] = inc
        return out

    def query(self, *a, include=None, **kw):
        inc = list(["metadatas", "documents", "distances"] if include is None else include)
        want_docs = "documents" in inc
        inner = [x for x in inc if x != "documents"]
        res = self._col.query(*a, include=inner, **kw)
        if not (want_docs or "metadatas" in inc):
            return res
        out = dict(res)
        id_lists = res.get("ids") or []
        meta_lists = res.get("metadatas")
        all_docs, all_metas = [], []
        for q, ids in enumerate(id_lists):
            metas = list(meta_lists[q]) if meta_lists is not None else None
            all_docs.append(self._fill(list(ids), want_docs, metas))
            all_metas.append(metas)
        if meta_lists is not None:
            out["metadatas"] = all_metas
        if want_docs:
            out["documents"] = all_docs
            out["included"] = inc
        return out
