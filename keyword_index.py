"""키워드 색인 — SQLite FTS5(BM25)로 모든 조각에서 질문 단어를 찾는다(data/chroma_db/keywords.sqlite).

벡터 검색은 뜻이 비슷한 조각은 잘 찾지만 고유명사·코드명·숫자처럼 '그 말'이 들어간 조각을 놓친다.
예전엔 조각이 2,000개 이하일 때만 모든 조각을 훑어 키워드로 보완했다(이 볼트는 1만~3만 조각이라 꺼져 있었다).
FTS5는 디스크 색인이라 몇만 조각에서도 몇 ms 안에 찾는다.

한국어: FTS5 기본 토크나이저는 '피고인은'과 '피고인'을 다른 말로 본다 → 색인할 때 낱말마다 조사를 뗀 꼴을 함께 넣고,
찾을 때는 앞부분 일치(피고인*)로 찾는다. (autonomous_rag_manus의 FTS5 + RRF를 한국어에 맞춰 들여옴, 2026-10-30)
"""
import re
import sqlite3
import threading
from typing import Dict, Iterable, List, Optional, Sequence

from config import CHROMA_DB_DIR

DB_FILE = CHROMA_DB_DIR / "keywords.sqlite"

_TOKEN = re.compile(r"[0-9A-Za-z가-힣_]+")
# rag_engine._PARTICLES와 같은 조사·어미(순환 import를 피해 여기 둔다)
_PARTICLES = re.compile(r"(에서는|으로는|이란|에는|에서|에게|한테|으로|까지|부터|이랑|하고|이나|은|는|이|가|을|를|의|에|로|과|와|란|도|만|들)$")

_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        DB_FILE.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(str(DB_FILE), check_same_thread=False, timeout=30)
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
        _conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS k USING fts5(cid UNINDEXED, fid UNINDEXED, body, "
                      "tokenize='unicode61 remove_diacritics 2')")
        _conn.execute("CREATE TABLE IF NOT EXISTS info (key TEXT PRIMARY KEY, value TEXT)")
    return _conn


def normalize(text: str) -> str:
    """색인할 글: 낱말(소문자)과 조사를 뗀 꼴을 함께"""
    out = []
    for tok in _TOKEN.findall(text or ""):
        t = tok.lower()
        out.append(t)
        if re.match(r"[가-힣]", t):
            s = _PARTICLES.sub("", t)
            if s != t and len(s) >= 2:
                out.append(s)
    return " ".join(out)


def add(file_id: str, ids: Sequence[str], texts: Sequence[str]) -> None:
    with _lock:
        db = _db()
        db.execute("DELETE FROM k WHERE fid = ?", (file_id,))
        db.executemany("INSERT INTO k (cid, fid, body) VALUES (?, ?, ?)",
                       [(cid, file_id, normalize(t)) for cid, t in zip(ids, texts)])
        db.commit()


def replace_files(drop: Sequence[str], files: Sequence[tuple]) -> None:
    """묶음 하나를 한 번에(트랜잭션 하나): drop 문서는 지우고, files [(file_id, ids, texts)]는 새 조각으로 바꾼다"""
    with _lock:
        db = _db()
        gone = list(drop) + [f for f, _, _ in files]
        if gone:
            db.executemany("DELETE FROM k WHERE fid = ?", [(f,) for f in gone])
        rows = [(cid, fid, normalize(t)) for fid, ids, texts in files for cid, t in zip(ids, texts)]
        if rows:
            db.executemany("INSERT INTO k (cid, fid, body) VALUES (?, ?, ?)", rows)
        db.commit()


def delete_file(file_id: str) -> None:
    with _lock:
        db = _db()
        db.execute("DELETE FROM k WHERE fid = ?", (file_id,))
        db.commit()


def clear() -> None:
    with _lock:
        db = _db()
        db.execute("DELETE FROM k")
        db.execute("DELETE FROM info")
        db.commit()


def count() -> int:
    try:
        with _lock:
            return int(_db().execute("SELECT COUNT(*) FROM k").fetchone()[0])
    except Exception:
        return 0


def rebuild(rows: Iterable[tuple]) -> int:
    """(cid, file_id, text)로 처음부터 — 키워드 색인이 없던 예전 색인을 업그레이드할 때"""
    n = 0
    with _lock:
        db = _db()
        db.execute("DELETE FROM k")
        batch = []
        for cid, fid, text in rows:
            batch.append((cid, fid, normalize(text)))
            if len(batch) >= 2000:
                db.executemany("INSERT INTO k (cid, fid, body) VALUES (?, ?, ?)", batch)
                n += len(batch)
                batch = []
        if batch:
            db.executemany("INSERT INTO k (cid, fid, body) VALUES (?, ?, ?)", batch)
            n += len(batch)
        db.commit()
    return n


def _fts_term(t: str) -> str:
    """한국어는 앞부분 일치(피고인* → 피고인은·피고인이), 영어·숫자는 그 낱말만(ITER가 iteration에 걸리지 않게)"""
    t = re.sub(r"[^0-9a-z가-힣_]", "", t.lower())
    if not t:
        return ""
    return f'"{t}"*' if re.match(r"[가-힣]", t) else f'"{t}"'


def search(terms: List[set], limit: int = 40) -> List[str]:
    """질문 단어들(낱말마다 {원래 꼴, 조사 뗀 꼴}) → BM25 순 조각 id. 낱말 중 하나라도 들어 있으면 후보(OR),
    여러 낱말·드문 낱말이 든 조각이 위로"""
    parts = []
    for alts in terms:
        alt = [x for x in (_fts_term(a) for a in alts) if x]
        if alt:
            parts.append("(" + " OR ".join(sorted(set(alt))) + ")")
    if not parts:
        return []
    q = " OR ".join(parts[:12])
    try:
        with _lock:
            rows = _db().execute("SELECT cid FROM k WHERE k MATCH ? ORDER BY bm25(k) LIMIT ?", (q, limit)).fetchall()
        return [r[0] for r in rows]
    except Exception as e:
        print(f"[키워드 색인] 찾기 실패: {e}")
        return []
