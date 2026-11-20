"""임베딩 캐시 — 한 번 벡터로 바꾼 조각 글은 다시 계산하지 않는다(data/embed_cache.sqlite).

색인 시간의 대부분은 임베딩이다(이 PC CPU로 초당 약 30조각, 코어를 더 써도 거의 안 빨라진다).
그래서 '같은 일을 두 번 하지 않는 것'이 가장 큰 단축이다:
- 문서를 고치면 바뀐 문단의 조각만 새로 계산(나머지는 글이 같아 캐시에서)
- 조각 나누기 판이 바뀌어 전체 재색인할 때 글이 같은 조각은 그대로(지우기 전에 색인의 벡터를 캐시로 옮긴다)
- 같은 문서가 여러 폴더에 있을 때(복사본)
열쇠 = sha1(임베딩 이름 + 글). 임베딩 이름이 다르면 다른 벡터다(모델을 바꾸면 처음부터).
"""
import hashlib
import sqlite3
import threading
from typing import Dict, List, Optional, Sequence

import numpy as np

from config import DATA_DIR

DB_FILE = DATA_DIR / "embed_cache.sqlite"
MAX_ROWS = 400_000   # 넘으면 오래 안 쓴 것부터 지운다(384차원 기준 약 650MB 이하)

_lock = threading.Lock()
_conn: Optional[sqlite3.Connection] = None


_rows: Optional[int] = None   # 들어 있는 줄 수 어림(넣을 때마다 COUNT(*)로 표 전체를 세던 것 — 넘칠 듯할 때만 진짜로 센다)


def _open() -> sqlite3.Connection:
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(DB_FILE), check_same_thread=False, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    # fsync를 하지 않는다: 쓰는 시간의 대부분이 fsync였다(색인 묶음마다 커밋). 앱이 꺼지는 것엔 안전하고(글은 OS에 있다),
    # 전원이 나가 파일이 상하면 버리고 새로 만든다(_reset) — 캐시라 잃는 건 다시 계산하는 시간뿐
    c.execute("PRAGMA synchronous=OFF")
    c.execute("CREATE TABLE IF NOT EXISTS v (k TEXT PRIMARY KEY, vec BLOB, used INTEGER)")
    c.execute("SELECT 1 FROM v LIMIT 1").fetchall()
    return c


def _reset(why: Exception) -> None:
    """상한 캐시 파일을 옆으로 치우고 새로"""
    global _conn, _rows
    print(f"[임베딩 캐시] 파일이 상해 새로 만듭니다: {why}")
    try:
        if _conn is not None:
            _conn.close()
    except Exception:
        pass
    _conn, _rows = None, None
    for suf in ("", "-wal", "-shm"):
        f = DB_FILE.with_name(DB_FILE.name + suf)
        try:
            if f.exists():
                f.replace(f.with_name(f.name + ".broken"))
        except OSError:
            pass


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        try:
            _conn = _open()
        except sqlite3.DatabaseError as e:
            _reset(e)
            _conn = _open()
    return _conn


def _broken(e: Exception) -> bool:
    return isinstance(e, sqlite3.DatabaseError) and "malformed" in str(e).lower()


def _key(name: str, text: str) -> str:
    return hashlib.sha1((name + "\0" + (text or "")).encode("utf-8", "surrogatepass")).hexdigest()


def get_many(name: str, texts: Sequence[str]) -> List[Optional[List[float]]]:
    keys = [_key(name, t) for t in texts]
    found: Dict[str, bytes] = {}
    try:
        with _lock:
            db = _db()
            for s in range(0, len(keys), 500):
                part = keys[s:s + 500]
                q = f"SELECT k, vec FROM v WHERE k IN ({','.join('?' * len(part))})"
                found.update(db.execute(q, part).fetchall())
            if found:
                db.executemany("UPDATE v SET used = strftime('%s','now') WHERE k = ?", [(k,) for k in found])
                db.commit()
    except Exception as e:
        print(f"[임베딩 캐시] 읽기 실패: {e}")
        if _broken(e):
            with _lock:
                _reset(e)
        return [None] * len(texts)
    return [np.frombuffer(found[k], dtype=np.float32).tolist() if k in found else None for k in keys]


def put_many(name: str, texts: Sequence[str], vecs: Sequence[Sequence[float]]) -> None:
    rows = [(_key(name, t), np.asarray(v, dtype=np.float32).tobytes()) for t, v in zip(texts, vecs) if v is not None]
    if not rows:
        return
    global _rows
    try:
        with _lock:
            db = _db()
            if _rows is None:
                _rows = db.execute("SELECT COUNT(*) FROM v").fetchone()[0]
            db.executemany("INSERT OR REPLACE INTO v (k, vec, used) VALUES (?, ?, strftime('%s','now'))", rows)
            _rows += len(rows)   # 바꿔 쓴 줄도 더하므로 어림은 늘 실제 이상 — 넘칠 듯할 때만 진짜로 센다
            if _rows > MAX_ROWS:
                _rows = db.execute("SELECT COUNT(*) FROM v").fetchone()[0]
                if _rows > MAX_ROWS:
                    db.execute("DELETE FROM v WHERE k IN (SELECT k FROM v ORDER BY used LIMIT ?)", (_rows - int(MAX_ROWS * 0.9),))
                    _rows = db.execute("SELECT COUNT(*) FROM v").fetchone()[0]
            db.commit()
    except Exception as e:
        print(f"[임베딩 캐시] 쓰기 실패: {e}")
        if _broken(e):
            with _lock:
                _reset(e)
