from typing import List, Dict, Any, Optional
import json
import re
import threading
import time
import chromadb
import httpx
import numpy as np
from openai import OpenAI

import llm
import model_setup
import prompts
from config import CHROMA_DB_DIR, AppSettings, load_settings, save_settings
from note_parser import NoteParser
from cloud_sync import SyncedFileEvent


def _remember_ollama_url(url: str) -> None:
    """저장해 둔 다른 Ollama 주소로 바꿔 연결됐으면 설정에 남긴다(다음부터 그 주소로 먼저 간다)"""
    s = load_settings()
    if s.ollama_base_url != url:
        s.ollama_base_url = url
        save_settings(s)


llm.OLLAMA_SWITCHED = _remember_ollama_url


def make_llm(settings: AppSettings) -> llm.LLM:
    return llm.LLM(settings.llm_config())


def provider_label(settings: AppSettings) -> str:
    return make_llm(settings).label


INDEX_INFO_FILE = CHROMA_DB_DIR / "hearth_index.json"


MAX_CHUNKS_PER_FILE = 300


def embed_signature(settings: AppSettings) -> str:
    """색인을 만든 임베딩·조각 나누기의 이름. 바뀌면 전체를 다시 색인해야 한다
    (예전 모델과 한국어 모델은 둘 다 384차원이라 섞여도 오류 없이 엉뚱한 결과만 나온다).
    조각 나누기 판(NoteParser.CHUNKER_VERSION)을 붙인다 — 판이 바뀌면 다음 색인이 한 번 전체 재색인"""
    from note_parser import NoteParser
    return _embed_name(settings) + f"|chunk{NoteParser.CHUNKER_VERSION}"


def _embed_name(settings: AppSettings) -> str:
    p = settings.embedding_provider
    if p == "chromadb_default":
        p = "local"
    if p == "ollama":
        return f"ollama:{settings.ollama_embed_model}"
    if p == "openai":
        return f"openai:{settings.openai_embed_model}"
    if p == "local_ko":
        return "local_ko:e5-small-256"
    return p


class HybridRAGEngine:
    """
    - ChromaDB 기반 영구 벡터 스토어
    - Obsidian 마크다운 청킹 및 증분 인덱싱 (Upsert / Delete)
    - 로컬 Ollama 및 Cloud API (OpenAI / Gemini 등) 실시간 전환 질의응답
    """
    def __init__(self):
        self._lock = threading.RLock()
        self._cached_chunk_count: int = 0
        self._paths: Optional[Dict[str, int]] = None   # rel_path → 청크 수 (폴더·파일 이름 검색용, 색인이 바뀌면 비움)
        self._vec: Optional[Dict[str, Any]] = None     # 정확 검색용 벡터 전체(메모리, 색인이 바뀌면 비움)
        self.progress: Dict[str, Any] = {"file": "", "i": 0, "n": 0}
        self.parser = NoteParser()
        self.chroma_client = chromadb.PersistentClient(path=str(CHROMA_DB_DIR))
        self.collection = self._get_or_create_collection()
        try:
            self._cached_chunk_count = self.collection.count()
        except Exception:
            self._cached_chunk_count = 0
        self._index_sig: Optional[str] = None
        if self.index_signature() is None:   # 기록이 없던 예전 판의 색인: 지금 설정으로 만든 것으로 본다
            self._stamp(embed_signature(load_settings()))

    def index_signature(self) -> Optional[str]:
        if self._index_sig is None:
            try:
                self._index_sig = json.loads(INDEX_INFO_FILE.read_text(encoding="utf-8")).get("embed")
            except Exception:
                return None
        return self._index_sig

    def _stamp(self, sig: str) -> None:
        self._index_sig = sig
        try:
            INDEX_INFO_FILE.write_text(json.dumps({"embed": sig}), encoding="utf-8")
        except Exception:
            pass

    def _get_or_create_collection(self):
        with self._lock:
            return self.chroma_client.get_or_create_collection(
                name="obsidian_vault",
                metadata={"hnsw:space": "cosine"},
            )

    def get_chunk_count(self) -> int:
        acquired = self._lock.acquire(timeout=0.25)
        if not acquired:
            return self._cached_chunk_count
        try:
            try:
                self._cached_chunk_count = self.collection.count()
            except Exception:
                self.collection = self._get_or_create_collection()
                self._cached_chunk_count = self.collection.count()
            return self._cached_chunk_count
        finally:
            self._lock.release()

    def reset_collection(self):
        with self._lock:
            try:
                self.chroma_client.delete_collection("obsidian_vault")
            except Exception:
                pass
            self.collection = self._get_or_create_collection()
            self._cached_chunk_count = 0
            self._paths = None
            self._vec = None
            self._stamp(embed_signature(load_settings()))

    def _path_index(self) -> Dict[str, int]:
        """색인된 노트 경로 목록(rel_path → 청크 수). 메타데이터만 읽고, 색인이 바뀔 때까지 재사용한다."""
        with self._lock:
            if self._paths is None:
                paths: Dict[str, int] = {}
                try:
                    res = self.collection.get(include=["metadatas"])
                    for m in res.get("metadatas") or []:
                        rp = (m or {}).get("rel_path")
                        if rp:
                            paths[rp] = paths.get(rp, 0) + 1
                except Exception:
                    pass
                self._paths = paths
            return self._paths

    def _paths_matching(self, terms: List[set], limit: int = 150) -> List[str]:
        """질문 단어가 폴더 이름이나 파일 이름에 들어 있는 노트 경로들 — 많이 맞는 순서로"""
        return paths_matching(self._path_index(), terms, limit)

    def _vector_cache(self) -> Dict[str, Any]:
        """정확 검색용: 모든 조각 벡터(길이 1로 맞춤)와 경로별 조각 번호. 색인이 바뀌면 다음 질문 때 다시 읽는다(1~2초)"""
        with self._lock:
            if self._vec is None:
                g = self.collection.get(include=["embeddings", "metadatas"])
                embs = g.get("embeddings")
                E = np.asarray(embs, dtype=np.float32) if embs is not None and len(embs) else np.zeros((0, 1), np.float32)
                if len(E):
                    E /= np.clip(np.linalg.norm(E, axis=1, keepdims=True), 1e-12, None)
                paths: Dict[str, List[int]] = {}
                imports: Dict[str, List[str]] = {}   # 코드 파일 → 가져온 라이브러리(소문자)
                tags_of: Dict[str, set] = {}         # 경로 → 태그(소문자)
                for i, m in enumerate(g.get("metadatas") or []):
                    rp = (m or {}).get("rel_path", "")
                    paths.setdefault(rp, []).append(i)
                    if rp not in tags_of:
                        tags_of[rp] = {t.strip().lower() for t in ((m or {}).get("tags") or "").split(",") if t.strip()}
                    if rp not in imports and (m or {}).get("imports"):
                        imports[rp] = [x.strip().lower() for x in m["imports"].split(",") if x.strip()]
                self._vec = {"ids": list(g.get("ids") or []), "E": E, "paths": paths, "imports": imports, "tags": tags_of}
            return self._vec

    # ---------- 💡 아이디어 발굴: 정한 범위 안에서, 관련 깊은 조각 + 서로 먼 조각을 섞어 높은 temperature로 ----------
    def scope_paths(self, scope: Optional[Dict[str, Any]]) -> List[str]:
        """범위(폴더·태그·문서)에 드는 색인된 문서 경로. 범위가 비면 전체.
        폴더는 그 아래 전부, 태그는 그 태그가 달린 문서, 문서는 그대로 — 여러 개면 합친다(합집합)"""
        vc = self._vector_cache()
        allp = [p for p in vc["paths"] if p]
        scope = scope or {}
        folders = [f.strip().strip("/") for f in scope.get("folders") or [] if f and f.strip()]
        tags = [t.strip().lstrip("#").lower() for t in scope.get("tags") or [] if t and t.strip()]
        docs = set(scope.get("paths") or [])
        if not (folders or tags or docs):
            return allp
        out = []
        for p in allp:
            if p in docs or any(p == f or p.startswith(f + "/") for f in folders) or (tags and vc["tags"].get(p, set()) & set(tags)):
                out.append(p)
        return out

    def idea_retrieve(self, question: str, scope: Optional[Dict[str, Any]], settings: AppSettings,
                      n_related: int = 8, n_far: int = 6) -> Dict[str, Any]:
        """요청과 가까운 조각(파일마다 2개까지) + 범위 안에서 그것들과 가장 먼, 다른 문서의 조각 —
        비슷한 것만 모으면 아는 얘기만 나온다. 서로 먼 자료를 엮어야 새 조합이 나온다"""
        base = {"sources": [], "provider": provider_label(settings), "mode": "idea", "llm_error": False}
        need = model_setup.wanted(settings.embedding_provider)
        if need and not model_setup.model_ready(need):
            return {**base, "answer": "⏳ 검색 모델을 내려받는 중입니다. 다 받은 뒤 다시 해 주세요."}
        q_emb = self._compute_embeddings([question], query=True)
        if q_emb is None:
            return {**base, "answer": "아이디어 발굴은 한국어 임베딩(설정 → 검색)이나 Ollama·OpenAI 임베딩에서 됩니다."}
        paths = self.scope_paths(scope)
        vc = self._vector_cache()
        idx = np.array([i for p in paths for i in vc["paths"].get(p, [])], dtype=np.int64)
        if not len(idx):
            return {**base, "answer": "정한 범위에 색인된 문서가 없습니다. 범위를 바꾸거나 색인이 끝난 뒤 다시 해 주세요."}
        E = vc["E"]
        qv = np.asarray(q_emb[0], dtype=np.float32)
        qv /= (np.linalg.norm(qv) or 1.0)
        sims = E[idx] @ qv
        ids = vc["ids"]
        path_of = {i: p for p in paths for i in vc["paths"].get(p, [])}
        picked, per_file = [], {}
        for j in np.argsort(-sims):
            i = int(idx[j])
            if per_file.get(path_of[i], 0) >= 2:
                continue
            picked.append(i)
            per_file[path_of[i]] = per_file.get(path_of[i], 0) + 1
            if len(picked) >= n_related:
                break
        # 서로 먼 조각: 아직 안 고른 문서에서, 이미 고른 것들과 가장 덜 닮은 조각을 하나씩(무작위 600개 안에서)
        rng = np.random.default_rng()
        pool = [int(i) for i in idx if path_of[int(i)] not in per_file]
        if pool:
            pool = list(rng.choice(pool, size=min(600, len(pool)), replace=False))
            used_files = set(per_file)
            for _ in range(n_far):
                cand = [i for i in pool if path_of[i] not in used_files]
                if not cand or not picked:
                    break
                C = E[cand]
                closest = (C @ E[picked].T).max(axis=1)   # 이미 고른 것 중 가장 닮은 정도
                i = cand[int(np.argmin(closest))]
                picked.append(i)
                used_files.add(path_of[i])
        sel = [ids[i] for i in picked]
        with self._lock:
            got = self.collection.get(ids=sel, include=["documents", "metadatas"])
        by = {cid: (d, m) for cid, d, m in zip(got.get("ids") or [], got.get("documents") or [], got.get("metadatas") or [])}
        top_items, sources = [], []
        for n, i in enumerate(picked):
            cid = ids[i]
            if cid not in by:
                continue
            d, m = by[cid]
            far = n >= n_related
            clean = strip_enriched_prefix(m.get("clean_snippet") or d)
            src = {"chunk_id": cid, "file_id": m.get("file_id", ""), "file_name": m.get("file_name", ""),
                   "rel_path": m.get("rel_path", ""), "title": m.get("title", ""), "header_path": m.get("header_path", "본문"),
                   "tags": m.get("tags", ""), "wikilinks": m.get("wikilinks", ""),
                   "score": round(_calibrate(float(E[i] @ qv), settings) * 100, 1),
                   "match_type": "먼 자료" if far else "관련", "snippet": clean[:260]}
            top_items.append({"doc": d, "source": src, "clean_body": strip_enriched_prefix(d)})
            sources.append(src)
        per_chunk = 1500 if llm.is_local(settings.llm_config()) else 4000
        blocks = []
        for n, it in enumerate(top_items):
            kind = "먼 자료(발상 전환용)" if it["source"]["match_type"] == "먼 자료" else "관련 자료"
            blocks.append(f"### 자료 {n + 1} · {kind} · [[{it['source']['title']}]]\n{(it['doc'] or '')[:per_chunk]}")
        scope_desc = describe_scope(scope, len(paths))
        return {**base, "sources": sources, "top_items": top_items, "scope_docs": len(paths),
                "system": prompts.idea_system(settings.system_prompt),
                "user": prompts.idea_user("\n\n---\n\n".join(blocks), question, scope_desc)}

    def _library_files(self, q_terms: List[set]) -> Dict[str, Any]:
        """질문에 나온 라이브러리 이름(영문)을 가져다 쓰는 코드 파일들 — {"term", "files": {경로: [맞은 import]}}.
        'langchain' → langchain, langchain_core.prompts, langchain_openai … 처럼 이름 앞부분이 같으면 같은 라이브러리로 본다"""
        imports = self._vector_cache().get("imports", {})
        if not imports:
            return {}
        best = {}
        for alts in q_terms:
            for t in alts:
                if not re.fullmatch(r"[a-z][a-z0-9_.\-]{2,}", t):
                    continue
                files = {}
                for rp, names in imports.items():
                    hit = [n for n in names if n == t or re.split(r"[./:\\]", n)[0] == t or n.startswith(t + "_") or n.startswith(t + ".")
                           or n.startswith(t + "-") or n.startswith(t + "/")]
                    if hit:
                        files[rp] = hit
                if len(files) > len(best.get("files", {})):
                    best = {"term": t, "files": files}
        return best

    def _library_candidates(self, lib: Dict[str, Any], settings: AppSettings, max_files: int = 16) -> Dict[str, Dict[str, Any]]:
        """라이브러리를 쓰는 파일마다 그 이름이 가장 많이 나오는 조각 2개씩(가져오기 줄만 있는 첫 조각은 뒤로)"""
        term = lib["term"]
        files = sorted(lib["files"], key=lambda rp: (-len(lib["files"][rp]), rp))[:max_files]
        with self._lock:
            got = self.collection.get(where={"rel_path": {"$in": files}}, include=["documents", "metadatas"])
        per: Dict[str, List[tuple]] = {}
        for cid, d, m in zip(got.get("ids") or [], got.get("documents") or [], got.get("metadatas") or []):
            body = strip_enriched_prefix_code(d or "")
            n = len(re.findall(re.escape(term), body, re.IGNORECASE))
            if not n:
                continue
            only_imports = all(re.match(r"\s*(?:import|from|#\s*include|using|use|require)\b", ln) or not ln.strip() for ln in body.splitlines())
            per.setdefault(m.get("rel_path", ""), []).append((only_imports, -n, cid, d, m))
        out: Dict[str, Dict[str, Any]] = {}
        for rp in files:
            for _, _, cid, d, m in sorted(per.get(rp, []))[:2]:
                out[cid] = {"chunk_id": cid, "doc": d, "meta": m or {}, "vec_sim": 0.9}
        return out

    def _exact_candidates(self, q, fetch_k: int, q_terms: List[set], settings: AppSettings) -> Dict[str, Dict[str, Any]]:
        """질문 벡터와 가장 가까운 조각 fetch_k개 + 폴더·파일 이름이 맞는 노트 안에서 가까운 조각(portable_index.search와 같은 규칙)"""
        vc = self._vector_cache()
        ids, E = vc["ids"], vc["E"]
        if not ids:
            return {}
        qv = np.asarray(q, dtype=np.float32)
        qv /= (np.linalg.norm(qv) or 1.0)
        sims = E @ qv
        picked = [int(i) for i in np.argsort(-sims)[:fetch_k]]
        seen = set(picked)
        matched = paths_matching(vc["paths"].keys(), q_terms)
        if matched:
            idx = np.array([i for rp in matched for i in vc["paths"].get(rp, [])], dtype=np.int64)
            if len(idx):
                for i in idx[np.argsort(-sims[idx])[:max(1, min(fetch_k * 2, len(idx)))]]:
                    if int(i) not in seen:
                        picked.append(int(i))
                        seen.add(int(i))
        sel = [ids[i] for i in picked]
        with self._lock:
            got = self.collection.get(ids=sel, include=["documents", "metadatas"])
        by = {cid: (d, m) for cid, d, m in zip(got.get("ids") or [], got.get("documents") or [], got.get("metadatas") or [])}
        out: Dict[str, Dict[str, Any]] = {}
        for i in picked:
            cid = ids[i]
            if cid not in by:
                continue
            d, m = by[cid]
            out[cid] = {"chunk_id": cid, "doc": d, "meta": m or {}, "vec_sim": _calibrate(float(sims[i]), settings)}
        return out

    def export_portable_index(self, path, sources: List[str]) -> Dict[str, Any]:
        """모바일용 색인 파일로 내보낸다(portable_index.py 형식)"""
        import portable_index
        with self._lock:
            res = self.collection.get(include=["embeddings", "documents", "metadatas"])
        embs = res.get("embeddings")
        if embs is None or len(embs) == 0:
            raise ValueError("색인된 조각이 없어 내보낼 것이 없습니다.")
        return portable_index.write(path, res["ids"], embs, res.get("documents") or [], res.get("metadatas") or [],
                                    self.index_signature() or "", sources)

    def similar_documents(self, rel_path: str, k: int = 15) -> List[Dict[str, Any]]:
        """이 문서와 내용이 비슷한 문서들 — 이 문서 조각들의 벡터 평균으로 찾는다(그래프 '이 문서 위주로 보기').
        이 볼트는 [[위키링크]]가 적어 링크만으로는 이웃이 거의 없다.
        왜 비슷한지도 함께 돌려준다: 두 문서에서 서로 가장 닮은 조각 한 쌍(mine ↔ theirs)과 둘 다에 나오는 말(shared).
        예전엔 '비슷한 내용 n위'만 보여 줘서 무엇이 비슷한지 알 수 없었다(사용자 지적)."""
        import numpy as np
        with self._lock:
            try:
                got = self.collection.get(where={"rel_path": rel_path}, include=["embeddings", "documents"])
                embs = got.get("embeddings")
                if embs is None or len(embs) == 0:
                    return []
                mine_E = np.array(embs, dtype=np.float32)
                mine_docs = [self._strip_enriched_prefix(d or "") for d in (got.get("documents") or [])]
                v = mine_E.mean(axis=0)
                v /= (np.linalg.norm(v) or 1.0)
                res = self.collection.query(query_embeddings=[v.tolist()], n_results=min(120, max(1, self.collection.count())),
                                            include=["metadatas", "distances", "embeddings", "documents"])
            except Exception as e:
                print(f"[RAG] 비슷한 문서 찾기 실패: {e}")
                return []
        settings = load_settings()
        metas = res.get("metadatas", [[]])[0]
        dists = res.get("distances", [[]])[0]
        cand_E = res.get("embeddings", [[]])[0]
        cand_docs = [self._strip_enriched_prefix(d or "") for d in res.get("documents", [[]])[0]]
        # 흔한 말 거르기: 찾은 조각들 사이에서 많이 나오는 말일수록 '왜 비슷한지' 설명이 못 된다
        df: Dict[str, int] = {}
        for t in cand_docs:
            for w in _words(t):
                df[w] = df.get(w, 0) + 1
        best: Dict[str, Dict[str, Any]] = {}
        for i, (m, d) in enumerate(zip(metas, dists)):
            rp = (m or {}).get("rel_path")
            if not rp or rp == rel_path:
                continue
            sim = _calibrate(1.0 - float(d or 0.0), settings)
            if rp not in best or sim > best[rp]["sim"]:
                best[rp] = {"rel_path": rp, "title": m.get("title") or rp, "sim": sim, "i": i}
        out = []
        for x in sorted(best.values(), key=lambda x: -x["sim"])[:k]:
            theirs = cand_docs[x["i"]]
            # 이 문서의 조각 중 그 조각과 가장 닮은 것
            j = int(np.argmax(mine_E @ np.asarray(cand_E[x["i"]], dtype=np.float32))) if len(mine_docs) else 0
            mine = mine_docs[j] if mine_docs else ""
            shared = [w for w in _words(mine) & _words(theirs) if df.get(w, 0) <= max(3, len(cand_docs) // 6)]
            shared.sort(key=lambda w: (not re.match(r"[가-힣]", w), df.get(w, 0), -len(w)))   # 한국어 말 먼저, 드문 말 먼저
            shared = shared[:6]
            out.append({"rel_path": x["rel_path"], "title": x["title"], "score": round(x["sim"] * 100, 1),
                        "shared": shared, "mine": _snip(mine, shared), "theirs": _snip(theirs, shared)})
        return out

    def get_chunks_for_file(self, file_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            try:
                res = self.collection.get(where={"file_id": file_id}, include=["documents", "metadatas"])
                docs = res.get("documents") or []
                metas = res.get("metadatas") or []
                ids = res.get("ids") or []
                return [
                    {
                        "chunk_id": cid,
                        "header_path": m.get("header_path", "본문"),
                        "text": d,
                        "snippet": m.get("clean_snippet") or d[:240],
                    }
                    for cid, d, m in zip(ids, docs, metas)
                ]
            except Exception:
                return []

    def apply_sync_events(self, events: List[SyncedFileEvent]) -> Dict[str, int]:
        upserted_files = 0
        deleted_files = 0
        total_chunks = 0
        if events:
            self._paths = None
            self._vec = None
        self.progress = {"file": "", "i": 0, "n": len(events)}   # 화면 진행 표시(지금 색인하는 문서·몇 번째)

        for ev in events:
            self.progress["file"] = ev.rel_path or ev.file_name
            if ev.action == "delete":
                with self._lock:
                    try:
                        self.collection.delete(where={"file_id": ev.file_id})
                        self._cached_chunk_count = self.collection.count()
                    except Exception:
                        pass
                deleted_files += 1
                continue

            chunks = self.parser.parse_markdown(
                file_id=ev.file_id,
                file_name=ev.file_name,
                raw_content=ev.content,
                source_provider=ev.provider,
                rel_path=ev.rel_path or ev.file_name,
            )
            if not chunks:
                with self._lock:
                    try:
                        self.collection.delete(where={"file_id": ev.file_id})
                    except Exception:
                        pass
                continue

            # 파일당 조각 상한(전자책 등): 예전 60개(약 4만 자)는 문서 78개의 뒷부분을 검색에서 뺐다 → 300개(약 18만 자)
            if len(chunks) > MAX_CHUNKS_PER_FILE:
                chunks = chunks[:MAX_CHUNKS_PER_FILE]

            ids = [c.chunk_id for c in chunks]
            documents = [c.text for c in chunks]
            metadatas = [c.metadata for c in chunks]

            embeddings = self._compute_embeddings(documents)
            with self._lock:
                try:
                    self.collection.delete(where={"file_id": ev.file_id})
                except Exception:
                    pass
                try:
                    if embeddings is not None:
                        self.collection.upsert(ids=ids, documents=documents, metadatas=metadatas, embeddings=embeddings)
                    else:
                        self.collection.upsert(ids=ids, documents=documents, metadatas=metadatas)
                except Exception as e:
                    if "dimension" in str(e).lower():
                        print(f"[RAG] 임베딩 차원 변경 감지, 컬렉션 재생성 후 재시도: {e}")
                        self.reset_collection()
                        if embeddings is not None:
                            self.collection.upsert(ids=ids, documents=documents, metadatas=metadatas, embeddings=embeddings)
                        else:
                            self.collection.upsert(ids=ids, documents=documents, metadatas=metadatas)
                    else:
                        raise
                try:
                    self._cached_chunk_count = self.collection.count()
                except Exception:
                    pass

            upserted_files += 1
            total_chunks += len(chunks)
            self.progress["i"] += 1
            time.sleep(0.01)

        self.progress["file"] = ""
        return {
            "upserted_files": upserted_files,
            "deleted_files": deleted_files,
            "indexed_chunks": total_chunks,
            "total_db_chunks": self.get_chunk_count(),
        }

    def _compute_embeddings(self, texts: List[str], query: bool = False):
        settings = load_settings()
        if settings.embedding_provider in ("chromadb_default", "local"):
            return None
        if settings.embedding_provider == "local_ko":
            # 실패해도 ChromaDB 기본 모델로 넘기지 않는다(다른 모델 벡터가 섞이면 검색이 조용히 망가진다)
            import embedder
            return [embedder.embed_query(texts[0])] if query else embedder.embed_passages(texts)

        if settings.embedding_provider == "ollama":
            try:
                embeddings = []
                with httpx.Client(timeout=30.0) as client:
                    for t in texts:
                        resp = client.post(
                            f"{settings.ollama_base_url.rstrip('/')}/api/embeddings",
                            json={"model": settings.ollama_embed_model, "prompt": t},
                        )
                        resp.raise_for_status()
                        embeddings.append(resp.json()["embedding"])
                return embeddings
            except Exception as e:
                print(f"[Embedding Fallback] Ollama 임베딩 실패, 기본 임베딩 사용: {e}")
                return None

        if settings.embedding_provider == "openai" and settings.openai_api_key:
            try:
                base_url = settings.openai_base_url.strip()
                embed_model = self._normalize_cloud_model_id(base_url, settings.openai_embed_model)
                client = OpenAI(api_key=settings.openai_api_key.strip(), base_url=base_url)
                resp = client.embeddings.create(model=embed_model, input=texts)
                return [item.embedding for item in resp.data]
            except Exception as e:
                print(f"[Embedding Fallback] OpenAI 임베딩 실패, 기본 임베딩 사용: {e}")
                return None

        return None

    def retrieve(
        self,
        question: str,
        top_k: int = 4,
        mode: str = "rag",
        tag_filter: Optional[str] = None,
        settings: Optional[AppSettings] = None,
        history: Optional[List[Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """질문에 맞는 노트 조각을 찾는다. AI 답이 필요 없으면(검색 모드·결과 없음·오류) answer까지 채워 돌려준다.
        AI 답이 필요하면 system/user 프롬프트와 top_items를 돌려준다(query·stream_query가 같이 쓴다)."""
        settings = settings or load_settings()
        db_count = self.get_chunk_count()
        base = {"sources": [], "provider": provider_label(settings), "mode": mode, "llm_error": False}

        need = model_setup.wanted(settings.embedding_provider)
        if need and not model_setup.model_ready(need):
            st = model_setup.STATE
            pct = f" ({st['done'] / st['total'] * 100:.0f}%)" if st.get("total") else ""
            return {**base, "answer": f"⏳ 검색 모델을 내려받는 중입니다{pct}. 다 받으면 문서를 색인하고 바로 질문할 수 있어요. "
                                      "진행 상황은 화면 맨 아래 줄에 보입니다."}
        if self.index_signature() != embed_signature(settings):
            return {**base, "answer": "⏳ 검색 색인을 새로 만들기 시작하는 중입니다(검색 모델이나 조각 나누기 방식이 바뀜). 잠시 뒤 다시 물어봐 주세요. "
                                      "진행 상황은 화면 맨 아래 줄에 보입니다."}
        if db_count == 0:
            return {**base, "answer": "아직 색인된 노트가 없습니다. 색인이 진행 중이면 화면 맨 아래 줄에 진행 상황이 보입니다. "
                                      "왼쪽 리본의 🔄(동기화)로 다시 시작할 수도 있어요."}

        asked = question
        if history and settings.query_rewrite:
            question = self._rewrite_query(settings, question, history) or question
        if question != asked:
            base["search_query"] = question   # 화면에 "이렇게 찾았어요"로 보여 준다

        fetch_k = min(max(top_k * 4, 16) if tag_filter else max(top_k * 3, 12), db_count)
        q_emb = self._compute_embeddings([question], query=True)
        q_terms = _query_terms(question)
        if q_emb is not None:
            # 정확 검색: 모든 조각과 비교한다(11,000조각에 1ms 안팎). ChromaDB의 근사 검색(HNSW)은 한국어 모델처럼 유사도가
            # 촘촘한 벡터에서 진짜 가까운 조각을 절반쯤 놓쳤다(상위 15개 중 7~10개만 일치). 모바일용 색인 검색과 같은 결과가 된다
            try:
                candidates = self._exact_candidates(q_emb[0], fetch_k, q_terms, settings)
            except Exception as e:
                return {**base, "answer": f"⚠️ 벡터 검색 중 오류가 발생했습니다: `{e}`\n\n임베딩 모델을 바꿨다면 **볼트 전체 재색인**을 눌러 주세요.",
                        "llm_error": True}
        else:
            try:
                with self._lock:
                    if q_emb is not None:
                        results = self.collection.query(
                            query_embeddings=q_emb,
                            n_results=fetch_k,
                            include=["documents", "metadatas", "distances"],
                        )
                    else:
                        results = self.collection.query(
                            query_texts=[question],
                            n_results=fetch_k,
                            include=["documents", "metadatas", "distances"],
                        )
            except Exception as e:
                return {
                    **base,
                    "answer": (
                        f"⚠️ 벡터 검색 중 임베딩 차원 불일치 또는 오류가 발생했습니다: `{e}`\n\n"
                        "임베딩 모델을 바꿨다면 **설정 → 볼트 전체 재색인** 버튼을 눌러 벡터 DB를 다시 만들어 주세요."
                    ),
                    "llm_error": True,
                }

            ids = results.get("ids", [[]])[0]
            docs = results.get("documents", [[]])[0]
            metas = results.get("metadatas", [[]])[0]
            dists = results.get("distances", [[]])[0]

            candidates: Dict[str, Dict[str, Any]] = {}
            for cid, doc, meta, dist in zip(ids, docs, metas, dists):
                vec_sim = _calibrate(1.0 - float(dist or 0.0), settings)
                candidates[cid] = {
                    "chunk_id": cid,
                    "doc": doc,
                    "meta": meta or {},
                    "vec_sim": vec_sim,
                }

            # 폴더·파일 이름에 질문 단어가 들어 있는 노트는 벡터 검색이 놓쳐도 후보에 넣는다
            # (예: "번역 DB에는 어떤 자료가 있어?" → '번역 DB/' 폴더 안에서 다시 찾는다)
            q_terms = _query_terms(question)
            matched_paths = self._paths_matching(q_terms)
            if matched_paths:
                n_in_paths = sum(self._path_index().get(rp, 0) for rp in matched_paths)
                try:
                    with self._lock:
                        kw = dict(n_results=max(1, min(fetch_k * 2, n_in_paths)),
                                  where={"rel_path": {"$in": matched_paths}},
                                  include=["documents", "metadatas", "distances"])
                        pres = (self.collection.query(query_embeddings=q_emb, **kw) if q_emb is not None
                                else self.collection.query(query_texts=[question], **kw))
                    for cid, doc, meta, dist in zip(pres.get("ids", [[]])[0], pres.get("documents", [[]])[0],
                                                    pres.get("metadatas", [[]])[0], pres.get("distances", [[]])[0]):
                        if cid not in candidates:
                            candidates[cid] = {"chunk_id": cid, "doc": doc, "meta": meta or {},
                                               "vec_sim": _calibrate(1.0 - float(dist or 0.0), settings)}
                except Exception as e:
                    print(f"[RAG] 경로 검색 실패(무시하고 계속): {e}")

        # 하이브리드 검색: 소규모/중규모 볼트에서 키워드 매칭 누락 방지를 위해 전체 청크 어휘 스캔 병합
        if db_count <= 2000:
            try:
                with self._lock:
                    all_res = self.collection.get(include=["documents", "metadatas"])
                for cid, doc, meta in zip(
                    all_res.get("ids") or [],
                    all_res.get("documents") or [],
                    all_res.get("metadatas") or [],
                ):
                    if cid not in candidates:
                        candidates[cid] = {
                            "chunk_id": cid,
                            "doc": doc,
                            "meta": meta or {},
                            "vec_sim": 0.25,
                        }
            except Exception:
                pass

        # 점수 매기기는 모바일용 색인 검색(portable_index.py)과 같은 함수 — 데스크톱과 결과가 같게
        # 코드 질문: "langchain을 import한 코드들이 어디에 썼나" → 그 라이브러리를 쓰는 파일마다 사용 부분을 고루 모은다
        # (보통 검색은 비슷한 조각 몇 개만 골라 여러 파일을 두루 정리할 수 없었다)
        lib = self._library_files(q_terms)
        lib_note = ""
        if lib.get("files"):
            try:
                extra = self._library_candidates(lib, settings)
            except Exception as e:
                print(f"[RAG] 라이브러리 사용 부분 모으기 실패(무시): {e}")
                extra = {}
            if extra:
                for cid, it in extra.items():
                    candidates.setdefault(cid, it)
                n_all, n_shown = len(lib["files"]), len({it["meta"].get("rel_path") for it in extra.values()})
                top_k = max(top_k, min(24, n_shown * 2))
                lib_note = (f"질문에 나온 '{lib['term']}'을(를) 가져다 쓰는 코드 파일 {n_all}개 중 {n_shown}개의 사용 부분입니다(파일마다 최대 2조각). "
                            "파일별로 무엇을 위해 어떻게 쓰는지 정리하고, 공통된 쓰임새가 있으면 묶어 설명하세요.")
                base["search_query"] = (base.get("search_query") or question) + f" — '{lib['term']}'을(를) 쓰는 파일 {n_all}개에서"
                q_terms = q_terms + [{lib["term"]}]

        scored_items = score_candidates(question, candidates, tag_filter, q_terms)
        clean_tag_filter = (tag_filter or "").strip().lstrip("#").lower()
        top_items = None
        if mode == "rag" and self._rerank_on(settings) and not lib_note:   # 라이브러리 정리는 고루 봐야 해서 순위 다시 매기기로 줄이지 않는다
            top_items = self._rerank(settings, question, _pick_diverse(scored_items, max(top_k * 3, 12), q_terms), top_k)
            if top_items:
                base["reranked"] = True
        if not top_items:
            top_items = _pick_diverse(scored_items, max(1, top_k), q_terms)
        sources = [it["source"] for it in top_items]

        if not sources:
            return {**base, "answer": f"선택한 태그(`#{clean_tag_filter}`) 또는 조건에 일치하는 노트 조각을 찾지 못했습니다."}

        if mode == "search":
            summary_lines = [
                f"### 🔍 하이브리드 검색 결과 (`{question}`)\n"
                f"볼트에서 관련도가 높은 노트 조각 **{len(sources)}개**를 찾았습니다.\n"
            ]
            for idx, it in enumerate(top_items, 1):
                src = it["source"]
                tag_badge = (
                    " · " + " ".join(f"`#{t.strip()}`" for t in src["tags"].split(",") if t.strip())
                    if src["tags"]
                    else ""
                )
                summary_lines.append(
                    f"#### {idx}. [[{src['title']}]] — *{src['header_path']}* (`{src['score']}%` · {src['match_type']}){tag_badge}\n"
                    f"> {src['snippet']}\n"
                )
            return {**base, "answer": "\n".join(summary_lines), "sources": sources,
                    "provider": "벡터 + 키워드 검색", "mode": "search"}

        # 로컬 모델(Ollama·내부망)은 문맥이 작다 → 조각마다 길이를 줄여 보낸다
        per_chunk = 1800 if llm.is_local(settings.llm_config()) else 6000
        context_text = "\n\n---\n\n".join((it["doc"] or "")[:per_chunk] for it in top_items)
        return {
            **base,
            "sources": sources,
            "mode": "rag",
            "top_items": top_items,
            "system": prompts.rag_system(settings.system_prompt),
            "user": prompts.rag_user(context_text, asked, lib_note),
        }

    def _rewrite_query(self, settings: AppSettings, question: str, history: List[Dict[str, str]]) -> Optional[str]:
        """이어 묻는 질문("그건 언제야?")을 앞 대화를 넣은 온전한 검색 질문으로. 실패하면 None(원래 질문으로 찾는다)"""
        turns = [h for h in history if h.get("role") in ("user", "assistant") and (h.get("content") or "").strip()][-4:]
        if not turns:
            return None
        text = "\n".join(f"{'사용자' if h['role'] == 'user' else 'AI'}: {h['content'].strip()[:400]}" for h in turns)
        res = make_llm(settings).quick_json(prompts.REWRITE_SYSTEM, prompts.rewrite_user(text, question),
                                            max_tokens=600, timeout=15)
        q = str((res or {}).get("query") or "").strip()
        return q if 0 < len(q) <= 300 else None

    def _rerank_on(self, settings: AppSettings) -> bool:
        mode = (settings.rerank or "auto").lower()
        if mode == "auto":
            # 이 PC에서 도는 모델(Ollama·LM Studio)은 조각 20개를 읽는 데 오래 걸려 기본으로는 끈다.
            # Tailscale 너머 프록시(…ts.net)는 대개 클라우드 모델로 넘겨 주므로 켠다(llm.is_local과 다르게 본다)
            if settings.llm_provider == "ollama":
                return False
            if settings.llm_provider == "openai":
                host = re.sub(r"^https?://", "", settings.openai_base_url or "").split("/")[0].split(":")[0]
                return host not in ("localhost", "127.0.0.1")
            return True
        return mode == "on"

    def _rerank(self, settings: AppSettings, question: str, pool: List[Dict[str, Any]], top_k: int):
        """찾은 후보(점수 순 최대 12~20개)를 AI가 질문에 쓸모 있는 순서로 다시 줄 세운다.
        실패·빈 답이면 None(원래 순서). AI가 쓸모없다고 뺀 조각은 넣지 않는다(최소 2개는 채운다)."""
        pool = pool[:20]
        if len(pool) <= 1:
            return None
        items = [(i, it["source"]["title"], it["source"]["header_path"], (it["clean_body"] or "")[:500])
                 for i, it in enumerate(pool)]
        res = make_llm(settings).quick_json(prompts.RERANK_SYSTEM, prompts.rerank_user(question, items),
                                            max_tokens=600, timeout=25)
        ids = []
        for x in (res or {}).get("ids") or []:
            try:
                x = int(x)
            except (TypeError, ValueError):
                continue
            if 0 <= x < len(pool) and x not in ids:
                ids.append(x)
        if not ids:
            return None
        picked = [pool[i] for i in ids[:max(1, top_k)]]
        for it in pool:
            if len(picked) >= min(2, top_k):
                break
            if it not in picked:
                picked.append(it)
        return picked

    def query(
        self,
        question: str,
        top_k: int = 4,
        history: Optional[List[Dict[str, str]]] = None,
        mode: str = "rag",
        tag_filter: Optional[str] = None,
    ) -> Dict[str, Any]:
        settings = load_settings()
        r = self.retrieve(question, top_k, mode, tag_filter, settings, history=history)
        if "answer" in r:
            return r
        answer, llm_error = self._generate_llm_response(
            settings, r["system"], r["user"], history=history, top_items=r["top_items"], question=question,
        )
        return {
            "answer": answer,
            "sources": r["sources"],
            "provider": r["provider"] if not llm_error else f"{r['provider']} (노트 요약으로 대신함)",
            "mode": "rag",
            "search_query": r.get("search_query", ""),
            "llm_error": llm_error,
        }

    def stream_query(
        self,
        question: str,
        top_k: int = 4,
        history: Optional[List[Dict[str, str]]] = None,
        mode: str = "rag",
        tag_filter: Optional[str] = None,
        stop: Optional[threading.Event] = None,
        scope: Optional[Dict[str, Any]] = None,
        temperature: Optional[float] = None,
    ):
        """답변을 조각으로 내보낸다: {"type": "meta"} → {"type": "chunk", "text"}… → {"type": "done"}.
        AI가 첫 조각도 못 보내고 실패하면 노트 원문 요약(폴백)을 {"type": "replace"}로 보낸다."""
        settings = load_settings()
        if mode == "idea":
            r = self.idea_retrieve(question, scope, settings)
            temp = max(0.2, min(1.5, float(temperature if temperature is not None else 1.0)))
        else:
            r = self.retrieve(question, top_k, mode, tag_filter, settings, history=history)
            temp = 0.3
        yield {"type": "meta", "sources": r["sources"], "provider": r["provider"], "mode": r["mode"],
               "search_query": r.get("search_query", ""), "reranked": r.get("reranked", False)}
        if "answer" in r:
            yield {"type": "replace", "text": r["answer"]}
            yield {"type": "done", "llm_error": r["llm_error"], "answer": r["answer"]}
            return
        got, parts = False, []
        try:
            for piece in make_llm(settings).stream(r["system"], r["user"], max_tokens=2600 if mode == "idea" else 2000,
                                                   temperature=temp, timeout=180, history=_trim_history(history), stop=stop):
                got = True
                parts.append(piece)
                yield {"type": "chunk", "text": piece}
        except llm.LLMError as e:
            if not got:
                text = self._build_extractive_fallback(question, r["top_items"], _llm_notice(settings, e))
                yield {"type": "replace", "text": text}
                yield {"type": "done", "llm_error": True, "answer": text,
                       "provider": f"{r['provider']} (노트 요약으로 대신함)"}
                return
            note = f"\n\n> ⚠️ 답변을 받는 중에 끊겼습니다: {e}"
            parts.append(note)
            yield {"type": "chunk", "text": note}
            yield {"type": "done", "llm_error": True, "answer": "".join(parts), "cut": True}
            return
        except Exception as e:  # 예상 못 한 오류(연결 끊김 등)도 화면이 기다리지 않게 끝을 알린다
            note = f"\n\n> ⚠️ 오류: {e}"
            if not got:
                text = self._build_extractive_fallback(question, r["top_items"], _llm_notice(settings, e))
                yield {"type": "replace", "text": text}
                yield {"type": "done", "llm_error": True, "answer": text}
                return
            parts.append(note)
            yield {"type": "chunk", "text": note}
            yield {"type": "done", "llm_error": True, "answer": "".join(parts)}
            return
        yield {"type": "done", "llm_error": False, "answer": "".join(parts), "stopped": bool(stop and stop.is_set())}

    def _strip_enriched_prefix(self, text: str) -> str:
        return strip_enriched_prefix(text)

    def _compute_lexical_score(self, question: str, q_tokens: List[str], doc: str, meta: Dict[str, Any]) -> float:
        return lexical_score(question, q_tokens, doc, meta)

    def _build_extractive_fallback(
        self,
        question: str,
        top_items: List[Dict[str, Any]],
        reason_notice: str,
    ) -> str:
        lines = [
            f"### 💡 노트 기반 핵심 요약 답변 (`{question}`)",
            "",
            "현재 연결된 Hearth 볼트에서 질문과 가장 관련성이 높은 노트 내용을 분석하여 정리했습니다.",
            "",
        ]
        seen_links = set()
        seen_tags = set()

        for idx, it in enumerate(top_items, 1):
            s = it["source"]
            body = it["clean_body"]
            lines.append(f"#### {idx}. [[{s['title']}]] — *{s['header_path']}* (`{s['score']}%` 일치)")
            for raw_ln in body.splitlines():
                ln = raw_ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                lines.append(f"- {ln}" if not ln.startswith(("-", "*", "1.", "2.", "3.", ">")) else f"  {ln}")
            lines.append("")

            for wl in (s.get("wikilinks") or "").split(","):
                if wl.strip():
                    seen_links.add(wl.strip())
            for tg in (s.get("tags") or "").split(","):
                if tg.strip():
                    seen_tags.add(tg.strip())

        if seen_links or seen_tags:
            meta_parts = []
            if seen_links:
                meta_parts.append("**연관 노트**: " + ", ".join(f"[[{w}]]" for w in sorted(seen_links)))
            if seen_tags:
                meta_parts.append("**관련 태그**: " + " ".join(f"`#{t}`" for t in sorted(seen_tags)))
            lines.append(" · ".join(meta_parts))
            lines.append("")

        lines.append("---")
        lines.append(reason_notice)
        return "\n".join(lines)

    def _generate_llm_response(
        self,
        settings: AppSettings,
        system_prompt: str,
        user_prompt: str,
        history: Optional[List[Dict[str, str]]] = None,
        top_items: Optional[List[Dict[str, Any]]] = None,
        question: str = "",
        max_tokens: int = 2000,
    ) -> tuple[str, bool]:
        """(답, 실패했는지). 서버가 붐비면 llm.py가 기다렸다가 다시 보낸다(화면은 /api/ai/wait로 안내·취소).
        실패하면 노트 원문 요약(폴백)을 돌려준다."""
        try:
            text = make_llm(settings).chat(system_prompt, user_prompt, max_tokens=max_tokens, temperature=0.3,
                                           timeout=180, history=_trim_history(history))
            if text.strip():
                return text, False
            raise llm.LLMError("AI가 빈 답을 보냈습니다. 다른 모델로 바꿔 보세요.")
        except Exception as e:
            notice = _llm_notice(settings, e)
            if top_items:
                return self._build_extractive_fallback(question, top_items, notice), True
            return notice, True

    def _normalize_cloud_model_id(self, base_url: str, model_id: str) -> str:
        m = (model_id or "").strip()
        if "generativelanguage.googleapis.com" in (base_url or "").lower() and m.startswith("models/"):
            return m[len("models/"):]
        return m

    def _rank_and_filter_cloud_models(self, raw_ids: List[str], base_url: str) -> tuple[List[str], List[str]]:
        """원시 모델 ID 목록에서 채팅 생성 모델과 임베딩 모델을 분류하고 추천순으로 정렬"""
        seen = set()
        normalized: List[str] = []
        for rid in raw_ids:
            norm = self._normalize_cloud_model_id(base_url, rid)
            if norm and norm not in seen:
                seen.add(norm)
                normalized.append(norm)

        embed_keywords = ("embed", "embedding", "text-embedding", "bge-", "e5-")
        non_chat_keywords = (
            "whisper",
            "tts",
            "dall-e",
            "imagen",
            "veo",
            "moderation",
            "omni-moderation",
            "babbage",
            "davinci",
            "aqa",
            "audio",
            "realtime",
            "transcribe",
            "guard",
            "canary",
            "sora",
            "computer-use",
            "learnlm",
        )

        embedding_models: List[str] = []
        chat_models: List[str] = []

        for m in normalized:
            ml = m.lower()
            if any(k in ml for k in embed_keywords):
                embedding_models.append(m)
                continue
            if any(k in ml for k in non_chat_keywords):
                continue
            chat_models.append(m)

        if not chat_models and normalized:
            chat_models = [m for m in normalized if m not in embedding_models] or list(normalized)

        preferred_prefixes = (
            "gemini-3",
            "gemini-2.5-flash",
            "gemini-2.5-pro",
            "gemini-2.0-flash",
            "gemini-1.5-pro",
            "gemini-1.5-flash",
            "gpt-4.1-mini",
            "gpt-4.1",
            "gpt-4o-mini",
            "gpt-4o",
            "o4-mini",
            "o3-mini",
            "o3",
            "o1",
            "llama-3.3-70b",
            "llama-3.1-8b",
            "deepseek-r1",
            "deepseek-chat",
            "qwen",
            "claude-3-7",
            "claude-3-5",
            "gemma",
        )

        def sort_key(model_name: str):
            ml = model_name.lower()
            p_rank = len(preferred_prefixes)
            for idx, pref in enumerate(preferred_prefixes):
                if ml == pref or ml.startswith(pref):
                    p_rank = idx
                    break
            # 날짜 스냅샷(-2024-..., -001, -exp, -preview, -latest)보다 기본 별칭을 우선 배치
            is_dated_or_exp = bool(
                re.search(r"(-\d{4}-\d{2}-\d{2}|-\d{4}$|-00\d$|-exp|-preview|-tuning)", ml)
            )
            return (p_rank, 1 if is_dated_or_exp else 0, len(ml), ml)

        chat_models.sort(key=sort_key)
        embedding_models.sort()
        return chat_models, embedding_models

    def list_cloud_models(self, settings: AppSettings) -> Dict[str, Any]:
        """Cloud API Key와 Base URL을 사용해 해당 제공자에서 사용 가능한 모델 목록을 조회"""
        api_key = (settings.openai_api_key or "").strip()
        base_url = (settings.openai_base_url or "https://api.openai.com/v1").strip().rstrip("/")
        if not api_key:
            # 내 PC·내부망 서버(LM Studio 등)는 키 없이도 목록을 준다
            local_ids = llm.openai_models(base_url, "") if llm.is_local(settings.llm_config()) else []
            if local_ids:
                return {"ok": True, "provider": "openai", "message": f"모델 {len(local_ids)}개", "models": local_ids,
                        "embedding_models": [], "all_models": local_ids, "recommended_model": local_ids[0]}
            return {
                "ok": False,
                "provider": "openai",
                "message": "API 키를 넣으면 쓸 수 있는 모델 목록을 불러옵니다.",
                "models": [],
                "embedding_models": [],
                "all_models": [],
            }

        raw_ids: List[str] = []
        last_err: Optional[Exception] = None

        # 1차: OpenAI 호환 SDK의 models.list() 호출
        try:
            client = OpenAI(api_key=api_key, base_url=base_url, timeout=10.0)
            model_page = client.models.list()
            for item in getattr(model_page, "data", []) or []:
                mid = getattr(item, "id", None)
                if mid:
                    raw_ids.append(str(mid))
        except Exception as e:
            last_err = e

        # 2차 폴백: 직접 HTTP GET {base_url}/models
        if not raw_ids:
            try:
                with httpx.Client(timeout=10.0) as http_client:
                    resp = http_client.get(
                        f"{base_url}/models",
                        headers={"Authorization": f"Bearer {api_key}"},
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    items = payload.get("data") or payload.get("models") or []
                    for it in items:
                        if isinstance(it, dict):
                            mid = it.get("id") or it.get("name")
                            if mid:
                                raw_ids.append(str(mid))
            except Exception as e:
                if last_err is None:
                    last_err = e

        # 3차 폴백: Google Gemini 네이티브 모델 목록 엔드포인트
        if not raw_ids and "generativelanguage.googleapis.com" in base_url.lower():
            try:
                with httpx.Client(timeout=10.0) as http_client:
                    resp = http_client.get(
                        "https://generativelanguage.googleapis.com/v1beta/models",
                        params={"key": api_key},
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    for it in payload.get("models", []) or []:
                        if not isinstance(it, dict):
                            continue
                        methods = it.get("supportedGenerationMethods") or []
                        name = it.get("name") or ""
                        if not name:
                            continue
                        if not methods or "generateContent" in methods or "embedContent" in methods:
                            raw_ids.append(str(name))
            except Exception as e:
                if last_err is None:
                    last_err = e

        if not raw_ids:
            return {
                "ok": False,
                "provider": "openai",
                "message": f"모델 목록 조회 실패: {last_err or '응답에 모델 데이터가 없습니다.'}",
                "models": [],
                "embedding_models": [],
                "all_models": [],
            }

        chat_models, embedding_models = self._rank_and_filter_cloud_models(raw_ids, base_url)
        current_model = self._normalize_cloud_model_id(base_url, settings.openai_model or "")
        recommended = current_model if current_model in chat_models else (chat_models[0] if chat_models else "")

        return {
            "ok": True,
            "provider": "openai",
            "message": f"사용 가능한 생성 모델 {len(chat_models)}개를 불러왔습니다.",
            "models": chat_models,
            "embedding_models": embedding_models,
            "all_models": [self._normalize_cloud_model_id(base_url, r) for r in raw_ids],
            "recommended_model": recommended,
        }

    def test_llm_connection(self, settings: AppSettings) -> Dict[str, Any]:
        """지금 고른 공급자로만 짧게 시험한다(다른 공급자의 설정은 보지 않는다). 모델 목록도 함께 돌려준다."""
        provider = settings.llm_config()["provider"]
        models = self.list_models(provider, settings).get("models", [])
        bot = make_llm(settings)
        saved = provider_label(load_settings())   # 위쪽 표시는 저장한 설정 — 시험한 값과 다르면 화면에 알린다
        try:
            # 한도를 넉넉히: 먼저 생각하는 모델(gemini-3.x-pro 등)은 20토큰을 생각에 다 써서 빈 답이 왔다("응답 확인 ()")
            reply = bot.chat("Reply with exactly: OK", "ping", max_tokens=600, temperature=0, timeout=60)
        except llm.LLMError as e:
            return {"ok": False, "provider": provider, "message": f"연결 안 됨 — {e}", "models": models,
                    "recommended_model": models[0] if models else "", "saved_label": saved}
        reply = reply.strip()
        said = f'답: "{reply[:30]}"' if reply else "답이 비어 있었습니다(연결은 됨)"
        suffix = f" · 쓸 수 있는 모델 {len(models)}개" if models else ""
        return {"ok": True, "provider": provider, "connected_model": bot.label,
                "message": f"연결됨 — {bot.label} · {said}{suffix}", "models": models,
                "recommended_model": models[0] if models else "",
                "saved_label": saved, "unsaved": bot.label != saved}

    def list_models(self, provider: str, settings: AppSettings) -> Dict[str, Any]:
        """공급자별 모델 목록. 키·주소는 넘겨받은 설정(시험 중인 화면 값 또는 저장된 값)에서 읽는다."""
        if provider == "ollama":
            models = llm.ollama_models(settings.ollama_base_url)
            msg = "" if models else f"Ollama({settings.ollama_base_url})에서 모델 목록을 받지 못했습니다. Ollama가 켜져 있는지 확인하세요."
        elif provider == "gemini":
            models = llm.gemini_models(settings.gemini_api_key)
            msg = "" if models else ("Gemini API 키를 넣으면 모델 목록을 불러옵니다." if not settings.gemini_api_key
                                     else "Gemini 모델 목록을 받지 못했습니다. 키를 확인하세요.")
        elif provider == "openrouter":
            models = llm.openrouter_models()
            msg = "" if models else "OpenRouter 모델 목록을 받지 못했습니다. 인터넷 연결을 확인하세요."
        elif provider == "anthropic":
            models = ["claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5", "claude-fable-5-1"]
            msg = ""
        else:
            info = self.list_cloud_models(settings)
            return {**info, "ok": bool(info.get("models"))}
        return {"ok": bool(models), "provider": provider, "models": models, "message": msg or f"모델 {len(models)}개"}

    def _build_document_analysis_fallback(
        self,
        title: str,
        file_name: str,
        rel_path: str,
        raw_content: str,
        mode: str = "summary",
        reason_notice: str = "",
    ) -> str:
        """LLM 미연결 시에도 문서의 구조(헤더, 문단, 표, 키워드)를 분석·정리해 마크다운 노트로 생성"""
        info = self.parser.extract_note_metadata(file_name, raw_content)
        frontmatter, body = self.parser._extract_frontmatter(raw_content)
        sections = self.parser._split_by_headers(body)
        fmt = str(frontmatter.get("source_format") or (file_name.rsplit(".", 1)[-1].upper() if "." in file_name else "MD"))

        # 키워드 빈도 추출 (불용어 제외 2글자 이상 한글/영문 단어)
        words = re.findall(r"[가-힣]{2,}|[A-Za-z][A-Za-z0-9_-]{2,}", body)
        stopwords = {
            "문서", "페이지", "섹션", "시트", "슬라이드", "내용", "경우", "위해", "통해", "대한",
            "에서", "으로", "그리고", "하지만", "또한", "있습니다", "합니다", "있는", "하는",
            "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "have", "has",
        }
        freq: Dict[str, int] = {}
        for w in words:
            wl = w.lower()
            if wl in stopwords or len(wl) < 2:
                continue
            freq[w] = freq.get(w, 0) + 1
        top_keywords = [k for k, _ in sorted(freq.items(), key=lambda item: (-item[1], item[0]))[:12]]

        # 마크다운 표 감지
        table_blocks: List[List[str]] = []
        cur_table: List[str] = []
        for ln in body.splitlines():
            if ln.strip().startswith("|") and ln.strip().endswith("|"):
                cur_table.append(ln.strip())
            else:
                if len(cur_table) >= 2:
                    table_blocks.append(cur_table)
                cur_table = []
        if len(cur_table) >= 2:
            table_blocks.append(cur_table)

        lines: List[str] = [
            "---",
            f'title: "{title} - 핵심 분석 정리"',
            f'source_document: "{rel_path}"',
            f'source_format: "{fmt}"',
            f"tags: [문서분석, {fmt.lower()}, 자동정리]",
            "---",
            "",
            f"# 📊 {title} — 문서 분석 및 핵심 정리",
            "",
            f"- **원본 파일**: `{rel_path}` ({fmt})",
            f"- **문서 규모**: 총 {len(body):,}자 · {len(sections)}개 섹션 · 표 {len(table_blocks)}개",
        ]
        if top_keywords:
            lines.append("- **핵심 키워드**: " + ", ".join(f"`{kw}`" for kw in top_keywords[:10]))
        lines.append("")

        lines.append("## 1. 📑 문서 구조 및 섹션별 핵심 내용")
        lines.append("")
        shown_sections = 0
        for sec_idx, (header_path, sec_text) in enumerate(sections, 1):
            bullet_lines: List[str] = []
            for raw_ln in sec_text.splitlines():
                ln = raw_ln.strip()
                if not ln or ln.startswith("#") or ln.startswith("---"):
                    continue
                if re.match(r"^\|\s*---", ln):
                    continue
                bullet_lines.append(ln)
                if len(bullet_lines) >= 5:
                    break
            if not bullet_lines:
                continue
            shown_sections += 1
            lines.append(f"### {shown_sections}. {header_path}")
            for bl in bullet_lines:
                if bl.startswith(("-", "*", "1.", "2.", "3.", ">", "|")):
                    lines.append(f"{bl}")
                else:
                    snippet = bl if len(bl) <= 220 else bl[:217] + "..."
                    lines.append(f"- {snippet}")
            lines.append("")
            if shown_sections >= 15:
                if len(sections) > 15:
                    lines.append(f"> *(이하 {len(sections) - 15}개 추가 섹션 생략)*")
                    lines.append("")
                break

        if table_blocks:
            lines.append("## 2. 📋 주요 표 / 데이터 요약")
            lines.append("")
            for t_idx, tbl in enumerate(table_blocks[:5], 1):
                lines.append(f"#### 표 {t_idx} (상위 행 미리보기)")
                for r_ln in tbl[:10]:
                    lines.append(r_ln)
                if len(tbl) > 10:
                    lines.append(f"\n*... 외 {len(tbl) - 10}행*")
                lines.append("")

        lines.append("## 3. 💡 종합 정리 및 활용 포인트")
        lines.append("")
        lines.append(f"- 원본 문서 [[{title}]]에서 총 **{len(sections)}개 섹션**의 텍스트가 추출되어 지식베이스에 인덱싱되었습니다.")
        if top_keywords:
            lines.append(f"- 주요 주제어({', '.join(top_keywords[:6])})를 중심으로 RAG 질의응답에서 즉시 검색할 수 있습니다.")
        if reason_notice:
            lines.append("")
            lines.append("---")
            lines.append(reason_notice)

        return "\n".join(lines)

    def analyze_document(
        self,
        file_name: str,
        rel_path: str,
        content: str,
        mode: str = "summary",
        custom_prompt: str = "",
        settings: Optional[AppSettings] = None,
    ) -> Dict[str, Any]:
        """특정 문서(PDF, DOCX, HWP, XLSX, EPUB, MOBI, TXT, MD 등)의 추출 내용을 읽고 분석·정리"""
        if settings is None:
            settings = load_settings()

        info = self.parser.extract_note_metadata(file_name, content)
        frontmatter, body = self.parser._extract_frontmatter(content)
        sections = self.parser._split_by_headers(body)
        title = info.get("title") or (file_name.rsplit(".", 1)[0] if "." in file_name else file_name)
        fmt = str(frontmatter.get("source_format") or (file_name.rsplit(".", 1)[-1].upper() if "." in file_name else "MD"))

        instruction = custom_prompt.strip() or prompts.DOC_MODES.get(mode, prompts.DOC_MODES["summary"])

        # 긴 문서는 앞부분 + 뒷부분을 골라 보낸다. 로컬 모델(문맥이 작음)은 더 짧게
        max_prompt_chars = 6000 if llm.is_local(settings.llm_config()) else 12000
        if len(body) <= max_prompt_chars:
            sampled_body = body
        else:
            head_n = int(max_prompt_chars * 0.6)
            tail_n = int(max_prompt_chars * 0.33)
            sampled_body = (
                f"{body[:head_n]}\n\n"
                f"... [중간 생략: 전체 {len(body):,}자 중 앞뒤 일부만 보냄] ...\n\n"
                f"{body[-tail_n:]}"
            )

        user_prompt = prompts.doc_user(file_name, rel_path, fmt, title, len(body), len(sections), instruction, sampled_body)
        llm_reply, fallback_used = self._generate_llm_response(
            settings=settings,
            system_prompt=prompts.DOC_SYSTEM,
            user_prompt=user_prompt,
            top_items=None,
            question=f"{title} 문서 분석",
            max_tokens=3000,
        )

        if fallback_used or not llm_reply.strip():
            analysis_md = self._build_document_analysis_fallback(
                title=title,
                file_name=file_name,
                rel_path=rel_path,
                raw_content=content,
                mode=mode,
                reason_notice=llm_reply if fallback_used else "",
            )
            fallback_used = True
        else:
            header_fm = (
                "---\n"
                f'title: "{title} - AI 분석 노트"\n'
                f'source_document: "{rel_path}"\n'
                f'source_format: "{fmt}"\n'
                f"tags: [문서분석, {fmt.lower()}, AI요약]\n"
                "---\n\n"
            )
            analysis_md = header_fm + llm_reply.strip()

        stem_no_ext = rel_path.rsplit(".", 1)[0] if "." in rel_path else rel_path
        suggested_note_path = f"{stem_no_ext}_분석정리.md"

        return {
            "ok": True,
            "title": title,
            "file_name": file_name,
            "rel_path": rel_path,
            "source_format": fmt,
            "section_count": len(sections),
            "char_count": len(body),
            "fallback_used": fallback_used,
            "suggested_note_path": suggested_note_path,
            "suggested_md_path": suggested_note_path,
            "analysis_markdown": analysis_md,
        }


def _trim_history(history: Optional[List[Dict[str, str]]]) -> List[Dict[str, str]]:
    """이어 묻기 맥락: 최근 6턴, 한 턴은 1500자까지"""
    out = []
    for h in (history or [])[-6:]:
        role = h.get("role", "user")
        content = (h.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            out.append({"role": role, "content": content[:1500]})
    return out


def _llm_notice(settings: AppSettings, e: Exception) -> str:
    return (
        f"> ℹ️ **AI 답변을 받지 못했습니다** ({provider_label(settings)}): {e}\n>\n"
        "> 대신 노트 원문에서 관련 부분을 모아 보여 드립니다. 상단의 AI 이름을 누르면 AI 설정이 열립니다."
    )


# 질문에 흔히 붙는 말(검색어가 아닌 것) — 점수를 희석하지 않게 뺀다
_QUERY_STOPWORDS = {
    "어떤", "무슨", "무엇", "뭐야", "뭐가", "뭔가요", "있어", "있나", "있나요", "있는", "있을까", "알려줘", "알려", "정리해줘",
    "정리", "해줘", "내용", "폴더", "관련", "대해", "대한", "자료", "문서", "노트", "그리고", "어디", "좀",
}
# 한국어 조사·어미 (긴 것부터 — 정규식은 같은 위치에서 먼저 쓴 것을 고른다)
_PARTICLES = re.compile(r"(에서는|으로는|이란|에는|에서|에게|한테|으로|까지|부터|이랑|하고|이나|뭐야|뭔가요|알려줘|은|는|이|가|을|를|의|에|로|과|와|란|도|만|들)$")


def _query_terms(question: str) -> List[set]:
    """질문 → 검색어들. 단어마다 {원래 모양, 조사를 뗀 모양} 집합 하나 (둘 중 하나만 맞아도 그 단어는 맞은 것)"""
    terms = []
    for tok in re.findall(r"[a-zA-Z0-9가-힣_\-]+", question or ""):
        tok = tok.lower()
        if len(tok) < 2:
            continue
        stem = _PARTICLES.sub("", tok)
        if tok in _QUERY_STOPWORDS or stem in _QUERY_STOPWORDS:
            continue
        alts = {tok}
        if len(stem) >= 2:
            alts.add(stem)
        terms.append(alts)
    return terms


_WHY_STOP = {"있다", "했다", "한다", "있는", "하는", "것으로", "이번", "지난", "위해", "통해", "따르면", "밝혔다", "그리고", "하지만",
             "있습니다", "합니다", "입니다", "때문에", "가장", "또한", "있고", "있으며", "하고", "했고", "되고", "하며", "우리", "여러분", "그것",
             "이것", "모든", "많은", "새로운", "함께", "오늘", "지금", "다시", "계속"}
# 영어는 흔한 말이 많아 4글자 이상 + 아래 말 제외
_WHY_STOP_EN = set("""about above after again also always another because been before being both came come could does doing done down
each even every from further have having here into just like made make making many more most much must never only other over same
should since some such than that their them then there these they this those through today under until very want well were what
when where which while will with within would year years your however still last first next said says just""".split())


def _words(text: str) -> set:
    """'왜 비슷한가'에 쓸 말들: 2글자 이상 한글(조사를 뗀 꼴)·3글자 이상 영어, 흔한 말 제외"""
    out = set()
    for tok in re.findall(r"[가-힣]{2,}|[A-Za-z]{4,}", text or ""):
        w = _PARTICLES.sub("", tok.lower())
        if len(w) >= 2 and w not in _WHY_STOP and w not in _WHY_STOP_EN and w not in _QUERY_STOPWORDS:
            out.add(w)
    return out


def _snip(text: str, terms: List[str], n: int = 140) -> str:
    """겹치는 말이 처음 나오는 자리 둘레를 n자쯤 — 왜 비슷한지 보이게"""
    t = " ".join((text or "").split())
    pos = min([p for p in (t.lower().find(w) for w in terms) if p >= 0], default=0)
    start = max(0, pos - n // 3)
    piece = t[start:start + n]
    return ("…" if start > 0 else "") + piece + ("…" if start + n < len(t) else "")


def describe_scope(scope: Optional[Dict[str, Any]], n_docs: int) -> str:
    scope = scope or {}
    parts = []
    if scope.get("folders"):
        parts.append("폴더 " + ", ".join(f"'{f}'" for f in scope["folders"]))
    if scope.get("tags"):
        parts.append("태그 " + ", ".join("#" + t.lstrip("#") for t in scope["tags"]))
    if scope.get("paths"):
        parts.append(f"문서 {len(scope['paths'])}개")
    return (" + ".join(parts) or "볼트 전체") + f" (문서 {n_docs}개)"


def strip_enriched_prefix_code(text: str) -> str:
    """코드 조각 앞의 [코드: …]·[가져온 것: …]·[위치: …] 줄을 뗀 본문"""
    return "\n".join(ln for ln in (text or "").splitlines() if not re.match(r"^\[(코드|가져온 것|위치):", ln))


def strip_enriched_prefix(text: str) -> str:
    """색인 조각 앞의 [태그:…]·[문서:…] 줄을 뗀 본문"""
    lines = (text or "").splitlines()
    body_lines = [ln for ln in lines if not ln.startswith(("[태그:", "[문서:", "[코드:", "[가져온 것:", "[위치:"))]
    return "\n".join(body_lines).strip() or (text or "").strip()


def lexical_score(question: str, q_tokens: List[str], doc: str, meta: Dict[str, Any]) -> float:
    """질문 단어가 제목·경로·태그·본문에 얼마나 들어 있나 (0~1)"""
    if not q_tokens:
        return 0.0
    haystack_body = (doc or "").lower()
    haystack_title = (meta.get("title", "") + " " + meta.get("header_path", "")).lower()
    haystack_tags = (meta.get("tags", "") + " " + meta.get("wikilinks", "") + " " + meta.get("imports", "")).lower()
    haystack_path = _path_haystack(meta.get("rel_path", ""))
    terms = _query_terms(question)
    if not terms:
        return 0.0
    matched = 0.0
    for candidates_tok in terms:
        tok_score = 0.0
        for c_tok in candidates_tok:
            if c_tok in haystack_title:
                tok_score = max(tok_score, 1.0)
            elif c_tok in haystack_path:
                tok_score = max(tok_score, 0.95)
            elif c_tok in haystack_tags:
                tok_score = max(tok_score, 0.9)
            elif c_tok in haystack_body:
                tok_score = max(tok_score, 0.7)
        matched += tok_score
    return min(1.0, matched / len(terms))


def paths_matching(paths, terms: List[set], limit: int = 150) -> List[str]:
    """질문 단어가 폴더 이름이나 파일 이름에 들어 있는 노트 경로들 — 많이 맞는 순서로"""
    if not terms:
        return []
    scored = []
    for rp in paths:
        hay = _path_haystack(rp)
        hits = sum(1 for alts in terms if any(t in hay for t in alts))
        if hits:
            scored.append((hits, rp))
    if not scored:
        return []
    best = max(h for h, _ in scored)
    # 가장 많이 맞는 경로들 위주로 (한 단어만 겹치는 경로가 수백 개 끼어들지 않게)
    keep = [rp for h, rp in scored if h >= max(1, best - 1)]
    keep.sort(key=lambda rp: (-sum(1 for alts in terms if any(t in _path_haystack(rp) for t in alts)), rp))
    return keep[:limit]


def score_candidates(question: str, candidates: Dict[str, Dict[str, Any]], tag_filter: Optional[str],
                     q_terms: List[set]) -> List[Dict[str, Any]]:
    """후보 조각({chunk_id: {doc, meta, vec_sim}})에 하이브리드 점수를 매겨 높은 순으로"""
    q_tokens = [tok.lower() for tok in re.findall(r"[a-zA-Z0-9가-힣_\-]+", question) if len(tok) >= 2]
    clean_tag_filter = (tag_filter or "").strip().lstrip("#").lower()
    scored_items = []
    for cid, item in candidates.items():
        meta = item["meta"]
        doc = item["doc"] or ""
        tags_str = meta.get("tags", "")
        if clean_tag_filter:
            tag_list = [t.strip().lower() for t in tags_str.split(",") if t.strip()]
            if clean_tag_filter not in tag_list:
                continue
        lex_score = lexical_score(question, q_tokens, doc, meta)
        path_score = _path_score(q_terms, meta.get("rel_path", ""))
        vec_sim = item["vec_sim"]
        # 하이브리드 점수: 벡터 유사도 + 키워드/제목/태그 가중치 + 폴더·파일 이름 일치
        # 정렬은 상한 없는 점수(rank)로 — 상한에 붙으면 같은 폴더 안에서 순서가 뭉개진다. 화면 표시만 99.5%까지
        rank = (vec_sim * 0.68) + (lex_score * 0.32) + (0.12 if lex_score >= 0.5 else 0.0) + 0.3 * path_score
        similarity = round(max(vec_sim, min(0.995, rank)) * 100, 1)
        clean_snip = strip_enriched_prefix(meta.get("clean_snippet") or doc)
        scored_items.append({
            "doc": doc,
            "rank": rank,
            "clean_body": strip_enriched_prefix(doc),
            "source": {
                "chunk_id": cid,
                "file_id": meta.get("file_id", ""),
                "file_name": meta.get("file_name", "Unknown"),
                "rel_path": meta.get("rel_path", meta.get("file_name", "Unknown")),
                "title": meta.get("title", meta.get("file_name", "Unknown")),
                "header_path": meta.get("header_path", "본문"),
                "tags": tags_str,
                "wikilinks": meta.get("wikilinks", ""),
                "score": similarity,
                "match_type": "Path" if path_score >= 0.5 else ("Hybrid" if lex_score > 0.15 else "Semantic"),
                "snippet": clean_snip[:260] + ("..." if len(clean_snip) > 260 else ""),
            },
        })
    scored_items.sort(key=lambda x: x["rank"], reverse=True)
    return scored_items


def _path_haystack(rel_path: str) -> str:
    """'번역 DB/박물관/용어집.pdf' → '번역 db/박물관/용어집' (확장자는 빼고 소문자로)"""
    rp = (rel_path or "").replace("\\", "/").lower()
    return re.sub(r"\.[a-z0-9]{1,5}$", "", rp)


def _path_score(terms: List[set], rel_path: str) -> float:
    """질문 단어 중 폴더·파일 이름에 들어 있는 비율 (0~1)"""
    if not terms or not rel_path:
        return 0.0
    hay = _path_haystack(rel_path)
    return sum(1 for alts in terms if any(t in hay for t in alts)) / len(terms)


# 한국어 모델(e5)은 유사도가 늘 0.75~0.9 사이에 몰려 있다 → 그대로 쓰면 키워드 점수가 순위를 다 정해 버려
# 영어 문서에 한국어로 물은 질문처럼 키워드가 안 겹치는 맞는 문서가 밀려난다. 예전 모델 눈금(0~1)으로 펴 준다.
_SIM_RANGE = {"local_ko": (0.74, 0.90)}


def _calibrate(sim: float, settings: AppSettings) -> float:
    lo, hi = _SIM_RANGE.get(settings.embedding_provider, (0.0, 1.0))
    return max(0.0, min(1.0, (sim - lo) / (hi - lo)))


PER_FILE_LIMIT = 2   # 한 파일이 결과 자리를 다 차지하지 않게 — 질문에 그 파일 이름이 나오면 제한하지 않는다


def _pick_diverse(items: List[Dict[str, Any]], k: int, terms: List[set]) -> List[Dict[str, Any]]:
    """점수 순으로 k개를 고르되 같은 파일 조각은 PER_FILE_LIMIT개까지.
    질문 단어가 파일 이름(폴더 제외)에 들어 있으면 그 파일을 콕 집어 물은 것 → 제한 없이 넣는다.
    파일이 모자라 k개가 안 차면 남은 자리는 넘겼던 조각으로 채운다."""
    picked, skipped, per_file = [], [], {}
    for it in items:
        rp = it["source"].get("rel_path", "")
        stem = _path_haystack(rp).rsplit("/", 1)[-1]
        targeted = any(any(t in stem for t in alts) for alts in terms)
        if targeted or per_file.get(rp, 0) < PER_FILE_LIMIT:
            picked.append(it)
            per_file[rp] = per_file.get(rp, 0) + 1
            if len(picked) == k:
                return picked
        else:
            skipped.append(it)
    return picked + skipped[: k - len(picked)]
