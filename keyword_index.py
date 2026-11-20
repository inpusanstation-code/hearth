"""키워드 색인 — SQLite FTS5(BM25)로 모든 조각에서 질문 단어를 찾는다(data/chroma_db/keywords.sqlite).

벡터 검색은 뜻이 비슷한 조각은 잘 찾지만 고유명사·코드명·숫자처럼 '그 말'이 들어간 조각을 놓친다.
예전엔 조각이 2,000개 이하일 때만 모든 조각을 훑어 키워드로 보완했다(이 볼트는 1만~3만 조각이라 꺼져 있었다).
FTS5는 디스크 색인이라 몇만 조각에서도 몇 ms 안에 찾는다.

한국어: FTS5 기본 토크나이저는 '피고인은'과 '피고인'을 다른 말로 본다 → 색인할 때 낱말마다 조사를 뗀 꼴을 함께 넣고,
찾을 때는 앞부분 일치(피고인*)로 찾는다. (autonomous_rag_manus의 FTS5 + RRF를 한국어에 맞춰 들여옴, 2026-10-30)
"""
import re
import queue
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
        try:
            _conn = _open()
        except sqlite3.DatabaseError as e:
            # 상한 파일(전원이 나간 뒤 등): 옆으로 치우고 새로 — 조각 수와 안 맞아 조각 저장소에서 다시 만든다(rag_engine._keyword_search)
            print(f"[키워드 색인] 파일이 상해 새로 만듭니다: {e}")
            for suf in ("", "-wal", "-shm"):
                f = DB_FILE.with_name(DB_FILE.name + suf)
                try:
                    if f.exists():
                        f.replace(f.with_name(f.name + ".broken"))
                except OSError:
                    pass
            _conn = _open()
    return _conn


def _open() -> sqlite3.Connection:
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(DB_FILE), check_same_thread=False, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    # fsync 하지 않는다 — 쓰는 시간의 대부분이었다. 앱이 꺼지는 것엔 안전, 전원이 나가 상하면 위에서 새로 만든다(다시 만들 수 있는 색인)
    c.execute("PRAGMA synchronous=OFF")
    c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS k USING fts5(cid UNINDEXED, fid UNINDEXED, body, "
                  "tokenize='unicode61 remove_diacritics 2')")
    c.execute("CREATE TABLE IF NOT EXISTS info (key TEXT PRIMARY KEY, value TEXT)")
    # 조각 줄(rowid) → 문서. fid는 FTS 표에서 UNINDEXED라 'WHERE fid = ?' 지우기가 표 전체를 훑었다 —
    # 색인이 커질수록 문서 하나 다시 넣기가 느려져 6천 문서 색인에서 89초(2026-11-20). 이 표로 그 문서 줄만 지운다
    c.execute("CREATE TABLE IF NOT EXISTS kmap (rid INTEGER PRIMARY KEY, fid TEXT)")
    c.execute("CREATE INDEX IF NOT EXISTS kmap_fid ON kmap(fid)")
    if not c.execute("SELECT 1 FROM info WHERE key = 'kmap'").fetchone():   # 예전 색인: 한 번 채운다
        c.execute("DELETE FROM kmap")
        c.execute("INSERT INTO kmap (rid, fid) SELECT rowid, fid FROM k")
        c.execute("INSERT OR REPLACE INTO info (key, value) VALUES ('kmap', '1')")
        c.commit()
    c.execute("SELECT 1 FROM k LIMIT 1").fetchall()   # 상했는지 가볍게 확인
    return c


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
    flush()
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


# ---------- 뒤에서 쓰기 ----------
# 색인 묶음마다 키워드 색인 쓰기(낱말 나누기 + FTS5 넣기·합치기)가 6천 문서에 7초 — 색인을 붙잡을 이유가 없다.
# SQLite는 일하는 동안 GIL을 놓으므로, GPU 임베딩을 기다리는 동안 뒤 스레드가 쓴다. 차례는 지킨다(한 줄로 차례대로).
# 쓰기 전에 앱이 꺼지면(창 닫기 = os._exit) 남은 몫을 잃을 수 있다 → 'pending' 표시를 남겨 두고 다 쓰면 지운다,
# 다음에 켤 때 표시가 남아 있으면 조각 저장소에서 다시 만든다(needs_rebuild → rag_engine).
_jobs: "queue.Queue" = queue.Queue()
_writer: Optional[threading.Thread] = None
_writer_lock = threading.Lock()


def _set_pending(on: bool) -> None:
    with _lock:
        db = _db()
        if on:
            db.execute("INSERT OR REPLACE INTO info (key, value) VALUES ('pending', '1')")
        else:
            db.execute("DELETE FROM info WHERE key = 'pending'")
        db.commit()


def _combine(jobs: List[tuple]) -> tuple:
    """밀린 묶음들을 하나로 — 차례대로 적용한 것과 같게(문서마다 마지막 묶음이 이긴다: 지움 또는 새 조각)"""
    state: Dict[str, Optional[tuple]] = {}
    for drop, files in jobs:
        for f in drop:
            state[f] = None
        for f, ids, texts in files:
            state[f] = (ids, texts)
    drop = [f for f, v in state.items() if v is None]
    files = [(f, v[0], v[1]) for f, v in state.items() if v is not None]
    return drop, files


def _write_loop() -> None:
    while True:
        jobs = [_jobs.get()]
        while True:   # 밀린 묶음은 한 번에(트랜잭션 하나)
            try:
                jobs.append(_jobs.get_nowait())
            except queue.Empty:
                break
        try:
            replace_files(*_combine(jobs))
        except Exception as e:
            print(f"[키워드 색인] 뒤에서 쓰기 실패: {e}")
        finally:
            with _writer_lock:   # 표시 지우기와 새 일 맡기기가 엇갈리지 않게(맡기는 쪽도 이 잠금 안에서 표시하고 넣는다)
                for _ in jobs:
                    _jobs.task_done()
                if _jobs.unfinished_tasks == 0:
                    try:
                        _set_pending(False)
                    except Exception:
                        pass


def replace_files_later(drop: Sequence[str], files: Sequence[tuple]) -> None:
    """replace_files를 뒤 스레드에 맡긴다(곧바로 돌아옴). 읽기(찾기·개수)·지우기 전엔 flush()가 기다린다"""
    global _writer
    if not drop and not files:
        return
    with _writer_lock:
        if _writer is None or not _writer.is_alive():
            _writer = threading.Thread(target=_write_loop, name="keyword-writer", daemon=True)
            _writer.start()
        if _jobs.unfinished_tasks == 0:
            _set_pending(True)
        _jobs.put((list(drop), list(files)))


def flush() -> None:
    """뒤에 맡긴 쓰기가 다 끝날 때까지 기다린다"""
    if _jobs.unfinished_tasks:
        _jobs.join()


def busy() -> bool:
    return _jobs.unfinished_tasks > 0


def needs_rebuild() -> bool:
    """지난번에 뒤에서 쓰던 중 앱이 꺼졌다(남은 쓰기를 잃었을 수 있음) — 조각 저장소에서 다시 만들어야"""
    if busy():
        return False
    try:
        with _lock:
            return bool(_db().execute("SELECT 1 FROM info WHERE key = 'pending'").fetchone())
    except Exception:
        return False


def delete_file(file_id: str) -> None:
    flush()
    with _lock:
        db = _db()
        _delete_fids(db, [file_id])
        db.commit()


def clear() -> None:
    flush()
    with _lock:
        db = _db()
        db.execute("DELETE FROM k")
        db.execute("DELETE FROM kmap")
        db.execute("DELETE FROM info WHERE key != 'kmap'")
        db.commit()


def count() -> int:
    flush()
    try:
        with _lock:
            return int(_db().execute("SELECT COUNT(*) FROM k").fetchone()[0])
    except Exception:
        return 0


def rebuild(rows: Iterable[tuple]) -> int:
    """(cid, file_id, text)로 처음부터 — 키워드 색인이 없던 예전 색인을 업그레이드할 때"""
    n = 0
    flush()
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
        db.execute("DELETE FROM info WHERE key = 'pending'")   # 다시 만들었으니 '쓰다 꺼짐' 표시도 지운다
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
