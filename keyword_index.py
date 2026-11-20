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
        # 조각 줄(rowid) → 문서. fid는 FTS 표에서 UNINDEXED라 'WHERE fid = ?' 지우기가 표 전체를 훑었다 —
        # 색인이 커질수록 문서 하나 다시 넣기가 느려져 6천 문서 색인에서 89초(2026-11-20). 이 표로 그 문서 줄만 지운다
        _conn.execute("CREATE TABLE IF NOT EXISTS kmap (rid INTEGER PRIMARY KEY, fid TEXT)")
        _conn.execute("CREATE INDEX IF NOT EXISTS kmap_fid ON kmap(fid)")
        if not _conn.execute("SELECT 1 FROM info WHERE key = 'kmap'").fetchone():   # 예전 색인: 한 번 채운다
            _conn.execute("DELETE FROM kmap")
            _conn.execute("INSERT INTO kmap (rid, fid) SELECT rowid, fid FROM k")
            _conn.execute("INSERT OR REPLACE INTO info (key, value) VALUES ('kmap', '1')")
            _conn.commit()
    return _conn


def _delete_fids(db: sqlite3.Connection, fids: Sequence[str]) -> None:
    fids = list(dict.fromkeys(fids))
    for s in range(0, len(fids), 500):
        part = fids[s:s + 500]
        ph = ",".join("?" * len(part))
        rids = [r[0] for r in db.execute(f"SELECT rid FROM kmap WHERE fid IN ({ph})", part)]
        if rids:
            db.executemany("DELETE FROM k WHERE rowid = ?", [(r,) for r in rids])
        db.execute(f"DELETE FROM kmap WHERE fid IN ({ph})", part)


def _insert(db: sqlite3.Connection, rows: Sequence[tuple]) -> None:
    """rows [(cid, fid, 색인할 글)] — rowid를 직접 정해 kmap과 맞춘다"""
    if not rows:
        return
    base = (db.execute("SELECT MAX(rowid) FROM k").fetchone()[0] or 0) + 1
    db.executemany("INSERT INTO k (rowid, cid, fid, body) VALUES (?, ?, ?, ?)",
                   [(base + i, cid, fid, body) for i, (cid, fid, body) in enumerate(rows)])
    db.executemany("INSERT INTO kmap (rid, fid) VALUES (?, ?)", [(base + i, fid) for i, (_, fid, _) in enumerate(rows)])


_HANGUL_START = re.compile(r"[가-힣]")
_tok_cache: Dict[str, str] = {}   # 낱말 → 색인할 꼴("낱말" 또는 "낱말 조사뗀꼴") — 같은 낱말이 수없이 되풀이된다
_TOK_CACHE_MAX = 300_000


def _norm_tok(tok: str) -> str:
    t = tok.lower()
    if _HANGUL_START.match(t):
        s = _PARTICLES.sub("", t)
        if s != t and len(s) >= 2:
            t = t + " " + s
    if len(_tok_cache) >= _TOK_CACHE_MAX:
        _tok_cache.clear()
    _tok_cache[tok] = t
    return t


def normalize(text: str) -> str:
    """색인할 글: 낱말(소문자)과 조사를 뗀 꼴을 함께.
    낱말마다 결과를 기억한다(6천 문서 색인에서 16.4초 → 2.0초) — 결과는 예전과 같다"""
    get = _tok_cache.get
    return " ".join([get(tok) or _norm_tok(tok) for tok in _TOKEN.findall(text or "")])


def add(file_id: str, ids: Sequence[str], texts: Sequence[str]) -> None:
    with _lock:
        db = _db()
        _delete_fids(db, [file_id])
        _insert(db, [(cid, file_id, normalize(t)) for cid, t in zip(ids, texts)])
        db.commit()


def replace_files(drop: Sequence[str], files: Sequence[tuple]) -> None:
    """묶음 하나를 한 번에(트랜잭션 하나): drop 문서는 지우고, files [(file_id, ids, texts)]는 새 조각으로 바꾼다"""
    with _lock:
        db = _db()
        _delete_fids(db, list(drop) + [f for f, _, _ in files])
        _insert(db, [(cid, fid, normalize(t)) for fid, ids, texts in files for cid, t in zip(ids, texts)])
        db.commit()


def delete_file(file_id: str) -> None:
    with _lock:
        db = _db()
        _delete_fids(db, [file_id])
        db.commit()


def clear() -> None:
    with _lock:
        db = _db()
        db.execute("DELETE FROM k")
        db.execute("DELETE FROM kmap")
        db.execute("DELETE FROM info WHERE key != 'kmap'")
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
        db.execute("DELETE FROM kmap")
        batch = []
        for cid, fid, text in rows:
            batch.append((cid, fid, normalize(text)))
            if len(batch) >= 2000:
                _insert(db, batch)
                n += len(batch)
                batch = []
        if batch:
            _insert(db, batch)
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
