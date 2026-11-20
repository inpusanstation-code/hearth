"""조각 저장소 — ChromaDB 대신 SQLite 표 하나(data/chroma_db/hearth_vectors.sqlite): 조각 id · 문서 · 경로 · 메타(JSON) · 벡터(float32) · 글.

왜 ChromaDB를 뺐나(2026-11-20, 사용자: "저장소 바꿔서 더 빠르게"):
- 검색은 이미 ChromaDB가 아니라 Hearth가 직접 한다 — 모든 벡터와 정확 비교(rag_engine._exact_candidates; ChromaDB의 근사 검색 HNSW는
  이 한국어 모델에서 진짜 상위 15개 중 7~10개만 찾았다), 키워드는 keyword_index. ChromaDB는 사실상 '넣고 꺼내는 곳'이었다.
- 그런데 넣는 데 조각 하나에 1.1ms(글을 뺀 뒤에도 — HNSW 그래프·메타 색인·로그), 6천 문서 색인의 절반 이상.
  SQLite 한 줄 넣기는 수십 µs. 전체 읽기(앱을 켤 때 검색 준비)도 ChromaDB 6만 조각 약 6초 → 1초 안.

ChromaDB 컬렉션과 같은 모양으로 부른다(rag_engine이 쓰는 것만): upsert/add · get(ids, where, limit, offset, include) ·
delete(ids, where) · count · query(query_embeddings | query_texts, n_results, include). where는 {키: 값}, {키: {"$in"|"$eq"|"$ne"|"$nin": …}}, {"$and"|"$or": [...]}.
결과도 ChromaDB처럼 dict(ids, documents, metadatas, embeddings(numpy 2차원), distances(query)), 넣은 순서대로.
"""
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

_DEFAULT_GET = ["metadatas", "documents"]
_DEFAULT_QUERY = ["metadatas", "documents", "distances"]
_COLS = {"file_id": "fid", "rel_path": "rel"}   # 자주 거르는 메타는 따로 칸(색인 있음)


class VectorStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.recovered = False   # 상한 파일을 치우고 새로 만들었다 → rag_engine이 전체 재색인
        try:
            self._open()
        except sqlite3.DatabaseError as e:
            print(f"[조각 저장소] 파일이 상해 새로 만듭니다(전체 다시 색인): {e}")
            try:
                self._db.close()
            except Exception:
                pass
            for suf in ("", "-wal", "-shm"):
                f = self.path.with_name(self.path.name + suf)
                try:
                    if f.exists():
                        f.replace(f.with_name(f.name + ".broken"))
                except OSError:
                    pass
            self._open()
            self.recovered = True

    def _open(self) -> None:
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._db.execute("PRAGMA journal_mode=WAL")
        # fsync 하지 않는다: 색인 묶음마다 커밋하는 시간의 대부분이 fsync였다(6천 문서 1.6초, Windows는 fsync가 더 비싸다).
        # 앱이 꺼지는 것(창 닫기 = os._exit)엔 안전하다 — 쓴 것은 OS에 있다. 전원이 나가 파일이 상하면 위에서 치우고 새로 만들어
        # 다시 색인한다(볼트에서 다시 만들 수 있는 색인이고, 임베딩 캐시가 있어 계산은 대부분 건너뛴다)
        self._db.execute("PRAGMA synchronous=OFF")
        self._db.execute("CREATE TABLE IF NOT EXISTS v (n INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, fid TEXT, rel TEXT, "
                         "meta TEXT, vec BLOB, doc TEXT)")
        self._db.execute("CREATE INDEX IF NOT EXISTS v_fid ON v(fid)")
        self._db.execute("CREATE INDEX IF NOT EXISTS v_rel ON v(rel)")
        self._db.execute("CREATE TABLE IF NOT EXISTS info (key TEXT PRIMARY KEY, value TEXT)")
        self._db.commit()
        self._db.execute("SELECT n FROM v LIMIT 1").fetchall()   # 상했는지 가볍게 확인

    # ---------- 기록 ----------
    def info(self, key: str) -> Optional[str]:
        with self._lock:
            r = self._db.execute("SELECT value FROM info WHERE key = ?", (key,)).fetchone()
        return r[0] if r else None

    def set_info(self, key: str, value: Optional[str]) -> None:
        with self._lock:
            if value is None:
                self._db.execute("DELETE FROM info WHERE key = ?", (key,))
            else:
                self._db.execute("INSERT OR REPLACE INTO info (key, value) VALUES (?, ?)", (key, value))
            self._db.commit()

    def _dim(self) -> Optional[int]:
        d = self.info("dim")
        return int(d) if d else None

    # ---------- 쓰기 ----------
    def upsert(self, ids: Sequence[str], documents: Optional[Sequence[str]] = None,
               metadatas: Optional[Sequence[Optional[Dict[str, Any]]]] = None, embeddings=None, **_kw) -> None:
        if not len(ids):
            return
        if embeddings is None:
            if documents is None:
                raise ValueError("벡터도 글도 없이 넣을 수 없습니다")
            embeddings = _default_embed(list(documents))   # ChromaDB가 하던 것처럼 기본 모델(MiniLM)로
        E = np.asarray(embeddings, dtype=np.float32)
        if E.ndim != 2 or E.shape[0] != len(ids):
            raise ValueError(f"embedding shape {E.shape} does not match {len(ids)} ids")
        with self._lock:
            dim = self._dim()
            if dim is None:
                self.set_info("dim", str(E.shape[1]))
            elif dim != E.shape[1]:
                # rag_engine이 'dimension'을 보고 컬렉션을 새로 만든 뒤 다시 넣는다(ChromaDB 오류와 같은 뜻)
                raise ValueError(f"Embedding dimension {E.shape[1]} does not match collection dimensionality {dim}")
            metas = list(metadatas) if metadatas is not None else [None] * len(ids)
            docs = list(documents) if documents is not None else [None] * len(ids)
            rows = []
            for k, cid in enumerate(ids):
                m = metas[k] or {}
                rows.append((cid, m.get("file_id"), m.get("rel_path"), json.dumps(m, ensure_ascii=False) if m else None,
                             E[k].tobytes(), docs[k]))
            # 이미 있는 id는 줄 번호(n)를 지키며 바꾼다 — 글·메타를 주지 않으면(None) 예전 값을 둔다(ChromaDB upsert처럼)
            self._db.executemany(
                "INSERT INTO v (id, fid, rel, meta, vec, doc) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET fid = COALESCE(excluded.fid, fid), rel = COALESCE(excluded.rel, rel), "
                "meta = COALESCE(excluded.meta, meta), vec = excluded.vec, doc = COALESCE(excluded.doc, doc)", rows)
            self._db.commit()

    add = upsert

    def delete(self, ids: Optional[Sequence[str]] = None, where: Optional[Dict[str, Any]] = None, **_kw) -> None:
        with self._lock:
            if ids:
                ids = list(ids)
                for s in range(0, len(ids), 500):
                    part = ids[s:s + 500]
                    self._db.execute(f"DELETE FROM v WHERE id IN ({','.join('?' * len(part))})", part)
            if where:
                sql, args = _where_sql(where)
                self._db.execute(f"DELETE FROM v WHERE {sql}", args)
            self._db.commit()

    def clear(self) -> None:
        with self._lock:
            self._db.execute("DELETE FROM v")
            self._db.execute("DELETE FROM info WHERE key = 'dim'")
            self._db.commit()

    # ---------- 읽기 ----------
    def count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM v").fetchone()[0])

    def get(self, ids: Optional[Sequence[str]] = None, where: Optional[Dict[str, Any]] = None,
            limit: Optional[int] = None, offset: Optional[int] = None, include: Optional[List[str]] = None,
            **_kw) -> Dict[str, Any]:
        inc = list(_DEFAULT_GET if include is None else include)
        cols = ["id"] + [c for c, k in (("meta", "metadatas"), ("doc", "documents"), ("vec", "embeddings")) if k in inc]
        conds, args = [], []
        if ids is not None:
            ids = list(ids)
            if not ids:
                return self._result([], inc)
            if len(ids) > 500:   # SQL 변수 한도를 넘지 않게 나눠서
                parts = [self.get(ids=ids[s:s + 500], where=where, include=inc) for s in range(0, len(ids), 500)]
                return _merge(parts, inc)
            conds.append(f"id IN ({','.join('?' * len(ids))})")
            args += ids
        if where:
            sql, a = _where_sql(where)
            conds.append(sql)
            args += a
        q = f"SELECT {', '.join(cols)} FROM v"
        if conds:
            q += " WHERE " + " AND ".join(f"({c})" for c in conds)
        q += " ORDER BY n"
        if limit is not None or offset:
            q += " LIMIT ? OFFSET ?"
            args += [int(limit) if limit is not None else -1, int(offset or 0)]
        with self._lock:
            rows = self._db.execute(q, args).fetchall()
        return self._result(rows, inc, cols)

    def _result(self, rows, inc, cols=("id",)) -> Dict[str, Any]:
        pos = {c: i for i, c in enumerate(cols)}
        out: Dict[str, Any] = {"ids": [r[0] for r in rows], "included": inc,
                               "metadatas": None, "documents": None, "embeddings": None}
        if "metadatas" in inc:
            out["metadatas"] = [json.loads(r[pos["meta"]]) if r[pos["meta"]] else None for r in rows]
        if "documents" in inc:
            out["documents"] = [r[pos["doc"]] for r in rows]
        if "embeddings" in inc:
            dim = self._dim() or 0
            out["embeddings"] = (np.frombuffer(b"".join(r[pos["vec"]] for r in rows), dtype=np.float32).reshape(len(rows), -1)
                                 if rows else np.zeros((0, dim), np.float32))
        return out

    def query(self, query_embeddings=None, query_texts=None, n_results: int = 10,
              where: Optional[Dict[str, Any]] = None, include: Optional[List[str]] = None, **_kw) -> Dict[str, Any]:
        """모든 조각과 코사인 정확 비교(ChromaDB 'cosine' 공간처럼 distance = 1 - 유사도). 검색은 rag_engine이 직접 하므로 드물게만 쓰인다"""
        inc = list(_DEFAULT_QUERY if include is None else include)
        if query_embeddings is None:
            query_embeddings = _default_embed(list(query_texts or []))
        Q = np.asarray(query_embeddings, dtype=np.float32)
        allv = self.get(where=where, include=["embeddings"])
        E = allv["embeddings"]
        out: Dict[str, Any] = {"ids": [], "documents": [] if "documents" in inc else None,
                               "metadatas": [] if "metadatas" in inc else None,
                               "distances": [] if "distances" in inc else None,
                               "embeddings": [] if "embeddings" in inc else None, "included": inc}
        for q in Q:
            if not len(E):
                sims, order = np.zeros(0), np.zeros(0, dtype=int)
            else:
                En = E / np.clip(np.linalg.norm(E, axis=1, keepdims=True), 1e-12, None)
                sims = En @ (q / max(float(np.linalg.norm(q)), 1e-12))
                order = np.argsort(-sims)[:n_results]
            pick = [allv["ids"][i] for i in order]
            got = self.get(ids=pick, include=[x for x in inc if x in ("documents", "metadatas", "embeddings")])
            by = {cid: k for k, cid in enumerate(got["ids"])}
            out["ids"].append(pick)
            for key in ("documents", "metadatas"):
                if out[key] is not None:
                    out[key].append([got[key][by[c]] for c in pick])
            if out["embeddings"] is not None:
                out["embeddings"].append([got["embeddings"][by[c]] for c in pick])
            if out["distances"] is not None:
                out["distances"].append([float(1.0 - sims[i]) for i in order])
        return out


def _merge(parts: List[Dict[str, Any]], inc: List[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"ids": [], "included": inc, "metadatas": None, "documents": None, "embeddings": None}
    for p in parts:
        out["ids"] += p["ids"]
    for key in ("metadatas", "documents"):
        if key in inc:
            out[key] = [x for p in parts for x in p[key]]
    if "embeddings" in inc:
        mats = [p["embeddings"] for p in parts if len(p["embeddings"])]
        out["embeddings"] = np.concatenate(mats) if mats else parts[0]["embeddings"]
    return out


def _col(key: str) -> str:
    if key in _COLS:
        return _COLS[key]
    if not key.replace("_", "").isalnum():
        raise ValueError(f"지원하지 않는 메타 이름: {key}")
    return f"json_extract(meta, '$.{key}')"


def _where_sql(where: Dict[str, Any]) -> Tuple[str, List[Any]]:
    """ChromaDB where(필요한 만큼) → SQL. 값이 None인 칸(메타에 없음)은 $ne·$nin에 걸리지 않는다(ChromaDB처럼)"""
    parts, args = [], []
    for key, cond in where.items():
        if key in ("$and", "$or"):
            subs = [_where_sql(w) for w in cond]
            if not subs:
                continue
            parts.append("(" + (" AND " if key == "$and" else " OR ").join(s for s, _ in subs) + ")")
            for _, a in subs:
                args += a
            continue
        col = _col(key)
        if not isinstance(cond, dict):
            cond = {"$eq": cond}
        for op, val in cond.items():
            if op == "$eq":
                parts.append(f"{col} = ?")
                args.append(val)
            elif op == "$ne":
                parts.append(f"{col} != ?")
                args.append(val)
            elif op in ("$in", "$nin"):
                vals = list(val)
                if not vals:
                    parts.append("0" if op == "$in" else "1")
                    continue
                parts.append(f"{col} {'IN' if op == '$in' else 'NOT IN'} ({','.join('?' * len(vals))})")
                args += vals
            else:
                raise ValueError(f"지원하지 않는 조건: {op}")
    return (" AND ".join(parts) or "1"), args


_ef = None


def _default_embed(texts: List[str]):
    """벡터 없이 넣거나 글로 찾을 때 — ChromaDB 기본 모델(all-MiniLM-L6-v2, 예전과 같은 것)"""
    global _ef
    if _ef is None:
        from chromadb.utils.embedding_functions import DefaultEmbeddingFunction
        _ef = DefaultEmbeddingFunction()
    return np.asarray(_ef(list(texts)), dtype=np.float32)


def migrate_from_chroma(store: VectorStore, chroma_dir: Path, page: int = 2000, on_progress=None) -> int:
    """예전 ChromaDB 색인(obsidian_vault + chunk_store의 글)을 그대로 옮긴다 — 다시 색인(임베딩)하지 않게. 한 번만(info 'migrated').
    ChromaDB 파일은 지우지 않는다(혹시 예전 판으로 돌아가도 쓰게)"""
    if store.info("migrated"):
        return 0
    n = 0
    if (Path(chroma_dir) / "chroma.sqlite3").exists():
        import chromadb
        import chunk_store
        client = chromadb.PersistentClient(path=str(chroma_dir))
        try:
            col = chunk_store.StoredCollection(client.get_collection("obsidian_vault"))
        except Exception:
            col = None
        if col is not None:
            total = col.count()
            store.clear()
            for off in range(0, total, page):
                g = col.get(include=["documents", "metadatas", "embeddings"], limit=page, offset=off)
                if not g["ids"]:
                    break
                store.upsert(ids=g["ids"], documents=g["documents"], metadatas=g["metadatas"], embeddings=g["embeddings"])
                n += len(g["ids"])
                if on_progress:
                    on_progress(n, total)
    store.set_info("migrated", "1")
    return n
