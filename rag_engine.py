from typing import List, Dict, Any, Optional, Sequence
import importlib.util
import json
import re
import threading
import time
import httpx
import numpy as np
from openai import OpenAI

import llm
import model_setup
import keyword_index
import vector_store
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


def _graph_on(settings: AppSettings) -> bool:
    """LangGraph 판(graph_rag/)으로 답할까 — 설정 engine=graph이고 패키지가 깔려 있을 때"""
    return settings.engine == "graph" and importlib.util.find_spec("langgraph") is not None


def provider_label(settings: AppSettings) -> str:
    return make_llm(settings).label


INDEX_INFO_FILE = CHROMA_DB_DIR / "hearth_index.json"
VECTOR_DB_FILE = CHROMA_DB_DIR / "hearth_vectors.sqlite"   # 조각 저장소(vector_store) — 폴더 이름은 예전 그대로
UPSERT_ROWS = 4000   # ChromaDB에 한 번에 넣는 조각 수(묶음 하나는 대개 이보다 작다 — 아주 긴 문서만 나눠 넣는다)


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
        # GPU 판(fp16)은 양자화 판과 결과가 조금 달라(코사인 0.996) 다른 이름 — 바꾸면 한 번 전체 재색인
        gpu = model_setup.wanted("local_ko", settings.embed_gpu) == "local_ko_gpu"
        return "local_ko:e5-small-256" + ("-fp16" if gpu else "")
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
        # 조각 저장소: ChromaDB 대신 SQLite 표 하나(vector_store.py — 왜인지는 그 파일 머리). 예전 ChromaDB 색인은 처음 한 번 옮긴다
        self.collection = vector_store.VectorStore(VECTOR_DB_FILE)
        if self.collection.recovered:   # 상한 저장소를 새로 만듦 — 색인 기록은 '다 했다'로 남아 있으니 전체 재색인으로
            self.collection.set_info("migrated", "1")
            self._stamp("store-recovered")
        if not self.collection.info("migrated"):
            t = time.time()
            try:
                n = vector_store.migrate_from_chroma(
                    self.collection, CHROMA_DB_DIR,
                    on_progress=lambda i, total: print(f"[조각 저장소] 예전 ChromaDB 색인 옮기는 중 {i}/{total}"))
                if n:
                    print(f"[조각 저장소] 예전 ChromaDB 색인 조각 {n}개를 옮김({time.time() - t:.1f}초)")
            except Exception as e:
                # 옮기지 못하면 빈 저장소로 — 다음 색인이 처음부터 만든다(임베딩 캐시가 있어 계산은 대부분 건너뜀)
                print(f"[조각 저장소] 예전 색인을 옮기지 못함 — 다시 색인합니다: {e}")
                self.collection.clear()
                self.collection.set_info("migrated", "1")
                self._stamp("migration-failed")   # 지금 설정과 다르게 → 다음 색인이 전체 재색인(색인 기록은 '다 했다'로 남아 있으므로)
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

    def _get_all(self, include: List[str], page: int = 5000) -> Dict[str, Any]:
        """모든 조각을 나눠 읽는다 — 한 번에 get()하면 조각이 수만 개일 때 ChromaDB가 'too many SQL variables'로 실패한다
        (긴 문서 한도를 없앤 뒤 6만 조각에서 검색이 통째로 안 됐다). 결과 모양은 collection.get()과 같다"""
        out: Dict[str, Any] = {"ids": []}
        for k in include:
            out[k] = []
        with self._lock:
            total = self.collection.count()
            for off in range(0, total, page):
                g = self.collection.get(include=include, limit=page, offset=off)
                out["ids"].extend(g.get("ids") or [])
                for k in include:
                    v = g.get(k)
                    if v is not None:
                        out[k].extend(list(v))
        return out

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

    def _index_embed_name(self) -> str:
        """지금 색인의 벡터를 만든 임베딩 이름(기록의 '|chunk' 앞부분)"""
        return (self.index_signature() or "").split("|chunk")[0]

    def _harvest_to_cache(self, where: Optional[Dict[str, Any]] = None) -> int:
        """지우기 전에 색인의 (글, 벡터)를 임베딩 캐시로 옮긴다 — 다시 색인할 때 글이 같은 조각은 계산하지 않게.
        지금 설정과 같은 임베딩으로 만든 색인일 때만(다른 모델 벡터를 섞지 않게)"""
        name = _embed_name(load_settings())
        if self._index_embed_name() != name:
            return 0
        import embed_cache
        moved = 0
        try:
            with self._lock:
                if where is not None:
                    g = self.collection.get(where=where, include=["documents", "embeddings"])
                    embed_cache.put_many(name, g.get("documents") or [], list(g.get("embeddings") if g.get("embeddings") is not None else []))
                    return len(g.get("ids") or [])
                total = self.collection.count()
                for off in range(0, total, 2000):
                    g = self.collection.get(include=["documents", "embeddings"], limit=2000, offset=off)
                    embs = g.get("embeddings")
                    embed_cache.put_many(name, g.get("documents") or [], list(embs if embs is not None else []))
                    moved += len(g.get("ids") or [])
        except Exception as e:
            print(f"[임베딩 캐시] 색인 벡터 옮기기 실패: {e}")
        return moved

    def reset_collection(self):
        with self._lock:
            n = self._harvest_to_cache()
            if n:
                print(f"[임베딩 캐시] 재색인 전에 조각 {n}개의 벡터를 보관")
            self.collection.clear()
            keyword_index.clear()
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
                    res = self._get_all(["metadatas"])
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
                g = self._get_all(["embeddings", "metadatas"])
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
        if q_emb is None and settings.embedding_provider in ("local", "chromadb_default"):
            q_emb = self._default_query_embedding(question)
        if q_emb is None:
            return {**base, "answer": "질문을 벡터로 바꾸지 못했습니다. 설정 → 검색에서 임베딩을 확인해 주세요."}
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

    _default_ef = None

    def _default_query_embedding(self, text: str):
        """예전 기본 임베딩('local' — ChromaDB 기본 all-MiniLM)일 때 질문 벡터. 색인도 이 모델로 만들어졌으니 그대로 비교된다
        (예전엔 None이라 아이디어 발굴이 '한국어 임베딩에서만 됩니다'로 멈췄다)"""
        try:
            if HybridRAGEngine._default_ef is None:
                from chromadb.utils.embedding_functions import DefaultEmbeddingFunction
                HybridRAGEngine._default_ef = DefaultEmbeddingFunction()
            return [list(map(float, HybridRAGEngine._default_ef([text])[0]))]
        except Exception as e:
            print(f"[RAG] 기본 임베딩으로 질문을 바꾸지 못함: {e}")
            return None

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

    def _exact_candidates(self, q, fetch_k: int, q_terms: List[set], settings: AppSettings,
                          extra_ids: Sequence[str] = ()) -> Dict[str, Dict[str, Any]]:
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
        if extra_ids:   # 키워드 색인에 걸린 조각(벡터 점수는 실제 유사도로)
            pos = vc.get("pos")
            if pos is None:
                pos = vc["pos"] = {cid: i for i, cid in enumerate(ids)}
            for cid in extra_ids:
                i = pos.get(cid)
                if i is not None and i not in seen:
                    picked.append(i)
                    seen.add(i)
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
            res = self._get_all(["embeddings", "documents", "metadatas"])
        embs = res.get("embeddings")
        if embs is None or len(embs) == 0:
            raise ValueError("색인된 조각이 없어 내보낼 것이 없습니다.")
        return portable_index.write(path, res["ids"], embs, res.get("documents") or [], res.get("metadatas") or [],
                                    self.index_signature() or "", sources)

    def _doc_index(self) -> Dict[str, Any]:
        """문서 단위 색인(그래프 '이 문서 위주로 보기'용, 색인이 바뀌면 _vector_cache와 함께 다시 만든다):
        - 핵심어: 문서마다 TF-IDF 상위 말 — 그 문서에 자주 나오면서 볼트 전체에선 드문 말(대항해시대·구술시험 같은 것)
        - 문서 벡터: 조각 벡터 평균
        - 조각 글: 왜 비슷한지 보여 줄 문단을 고를 때"""
        vc = self._vector_cache()
        if "docidx" in vc:
            return vc["docidx"]
        import math
        from collections import Counter
        with self._lock:
            g = self._get_all(["documents", "metadatas"])
        texts: Dict[str, List[str]] = {}
        counts: Dict[str, Counter] = {}
        for d, m in zip(g.get("documents") or [], g.get("metadatas") or []):
            rp = (m or {}).get("rel_path", "")
            if not rp:
                continue
            body = self._strip_enriched_prefix(d or "")
            texts.setdefault(rp, []).append(body)
            c = counts.setdefault(rp, Counter())
            if len(texts[rp]) == 1:   # 제목 말은 세 번 센다
                for w in _term_list((m or {}).get("title") or "") * 3:
                    c[w] += 1
            c.update(_term_list(body))
        n = max(1, len(counts))
        df = Counter(w for c in counts.values() for w in c)
        max_df = max(4, int(n * 0.06))   # 문서의 6% 넘게 나오는 말은 '공통 주제'가 못 된다
        vecs: Dict[str, Dict[str, float]] = {}
        inv: Dict[str, List[tuple]] = {}
        for rp, c in counts.items():
            ws = {w: (1 + math.log(tf)) * math.log((n + 1) / (df[w] + 1)) for w, tf in c.items() if 2 <= df[w] <= max_df}
            top = sorted(ws.items(), key=lambda x: -x[1])[:80]
            norm = math.sqrt(sum(v * v for _, v in top)) or 1.0
            vecs[rp] = {w: v / norm for w, v in top}
            for w, v in vecs[rp].items():
                inv.setdefault(w, []).append((rp, v))
        order = [p for p in vc["paths"] if p]
        E = vc["E"]
        D = np.zeros((len(order), E.shape[1] if len(E) else 1), np.float32)
        for i, p in enumerate(order):
            D[i] = E[vc["paths"][p]].mean(axis=0)
        D /= np.clip(np.linalg.norm(D, axis=1, keepdims=True), 1e-12, None)
        tag_df = Counter(t for p in order for t in vc["tags"].get(p, set()))
        # 흔한 태그(#문서추출·#hwp 같은 자동 태그, 언어 태그)는 '같은 태그' 이유가 못 된다
        rare_tags = {t for t, c in tag_df.items() if c <= max_df and t not in _LANG_TAGS}
        vc["docidx"] = {"vecs": vecs, "inv": inv, "texts": texts, "order": order, "rare_tags": rare_tags,
                        "pos": {p: i for i, p in enumerate(order)}, "D": D}
        return vc["docidx"]

    def doc_relations(self, paths: List[str], max_pairs: int = 40) -> List[Dict[str, Any]]:
        """문서들끼리 서로 어떻게 이어지나 — 답변 그래프에서 인용한 문서들 사이의 선(2026-11-02).
        연관 문서(similar_documents)와 같은 핵심어(TF-IDF) 겹침: 둘 다에서 비중이 큰 드문 말이 2개 이상이고 겹침 ≥ 0.03일 때만"""
        try:
            di = self._doc_index()
        except Exception as e:
            print(f"[RAG] 문서 관계 계산 실패: {e}")
            return []
        vecs = di["vecs"]
        paths = [p for p in dict.fromkeys(paths) if p in vecs][:60]
        out = []
        for i, a in enumerate(paths):
            va = vecs[a]
            for b in paths[i + 1:]:
                vb = vecs[b]
                common = sorted(((va[w] * vb[w], w) for w in va.keys() & vb.keys()), reverse=True)
                score = sum(x for x, _ in common)
                if len(common) >= 2 and score >= 0.03:
                    out.append({"a": a, "b": b, "score": round(score, 3), "shared": [w for _, w in common[:4]]})
        out.sort(key=lambda x: -x["score"])
        return out[:max_pairs]

    def similar_documents(self, rel_path: str, k: int = 15) -> List[Dict[str, Any]]:
        """이 문서와 연관된 문서들(그래프 '이 문서 위주로 보기').
        예전엔 조각 벡터 평균 하나로만 찾았는데, 영어 중심 기본 모델(local)에선 한국어 뜻을 거의 못 잡아
        '영어 문서끼리' 같은 엉뚱한 묶음이 나왔다(사용자 지적). 이제 납득할 수 있는 이유가 있어야 넣는다:
        - 핵심어가 겹침(TF-IDF: 두 문서 모두에서 비중이 크고 볼트에선 드문 말) — 가장 큰 몫
        - 같은 태그(언어 태그 말고) / 검색 모델이 보는 내용 유사도(한국어·외부 임베딩일 때 몫을 더 준다)
        결과마다 이유(reason), 겹치는 핵심어(shared), 그 말이 가장 많이 든 문단 한 쌍(mine ↔ theirs)."""
        try:
            di = self._doc_index()
        except Exception as e:
            print(f"[RAG] 비슷한 문서 찾기 실패: {e}")
            return []
        if rel_path not in di["pos"]:
            return []
        vc = self._vector_cache()
        me = di["vecs"].get(rel_path, {})
        lex: Dict[str, float] = {}
        why: Dict[str, List[tuple]] = {}
        for w, v in me.items():
            for p, v2 in di["inv"].get(w, []):
                if p != rel_path:
                    lex[p] = lex.get(p, 0.0) + v * v2
                    why.setdefault(p, []).append((v * v2, w))
        sims = di["D"] @ di["D"][di["pos"][rel_path]]
        others = np.delete(sims, di["pos"][rel_path]) if len(sims) > 1 else sims
        lo, hi = (float(np.percentile(others, 50)), float(np.percentile(others, 99.5))) if len(others) else (0.0, 1.0)
        good_embed = load_settings().embedding_provider not in ("local", "chromadb_default")
        my_tags = vc["tags"].get(rel_path, set()) & di["rare_tags"]
        scored = []
        for p, i in di["pos"].items():
            if p == rel_path:
                continue
            terms = [w for _, w in sorted(why.get(p, []), reverse=True)]
            l = lex.get(p, 0.0)
            v = max(0.0, min(1.0, (float(sims[i]) - lo) / ((hi - lo) or 1.0)))
            tags = sorted(my_tags & vc["tags"].get(p, set()))
            ok_lex = len(terms) >= 2 and l >= 0.03
            ok_vec = good_embed and v >= 0.9
            if not (ok_lex or tags or ok_vec):
                continue   # 이유를 댈 수 없는 문서는 넣지 않는다
            score = 0.6 * min(1.0, l / 0.25) + (0.3 if good_embed else 0.15) * v + (0.15 if tags else 0)
            scored.append((score, p, terms[:6], tags, l, v))
        scored.sort(key=lambda x: -x[0])
        out = []
        for score, p, terms, tags, l, v in scored[:k]:
            parts = []
            if terms and l >= 0.03:
                parts.append(f"핵심어 {len(why.get(p, []))}개 겹침")
            if tags:
                parts.append("같은 태그 " + " ".join("#" + t for t in tags[:3]))
            if v >= 0.9 and good_embed:
                parts.append("내용이 비슷함(검색 모델)")
            shown = terms or tags
            mine = _best_para(di["texts"].get(rel_path, []), shown)
            theirs = _best_para(di["texts"].get(p, []), shown)
            title = p.rsplit("/", 1)[-1]
            out.append({"rel_path": p, "title": title, "score": round(score * 100, 1), "reason": " · ".join(parts),
                        "shared": terms, "tags": tags, "mine": _snip(mine, shown), "theirs": _snip(theirs, shown)})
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
        """묶음(문서 10개 안팎)을 색인한다. ChromaDB·키워드 색인은 묶음 전체를 **한 번에** 쓴다 —
        예전엔 문서마다 get·delete·upsert·count를 따로 불렀는데, ChromaDB는 부를 때마다 드는 몫이 커서
        (색인이 커질수록 한 번에 수백 ms) 임베딩을 빼도 문서 하나에 0.3초 가까이 걸렸다(2026-11-20 측정)."""
        upserted_files = 0
        deleted_files = 0
        total_chunks = 0
        if events:
            self._paths = None
            self._vec = None
        self.progress = {"file": "", "i": 0, "n": len(events)}   # 화면 진행 표시(지금 색인하는 문서·몇 번째)
        parsed = []      # (사건, 조각 id, 글, 메타) — 다 나눈 뒤 한꺼번에 임베딩
        drop_ids = []    # 색인에서 지울 문서(지운 문서·조각이 없는 문서)
        # 묶음 문서들을 한꺼번에 나눈다(note_parser.parse_many — 토큰 재기를 묶음 전체로 모아 토크나이저를 크게 한 번씩)
        self.parser.new_batch()
        ups = [ev for ev in events if ev.action != "delete"]
        chunk_lists = dict(zip((id(ev) for ev in ups), self.parser.parse_many([
            dict(file_id=ev.file_id, file_name=ev.file_name, raw_content=ev.content,
                 source_provider=ev.provider, rel_path=ev.rel_path or ev.file_name) for ev in ups])))

        for ev in events:
            self.progress["file"] = ev.rel_path or ev.file_name
            if ev.action == "delete":
                drop_ids.append(ev.file_id)
                deleted_files += 1
                continue
            chunks = chunk_lists[id(ev)]
            if not chunks:
                drop_ids.append(ev.file_id)
                continue
            # 파일당 조각 상한은 없앴다(예전 300개) — 긴 문서의 뒷부분이 검색에서 빠지면 RAG 의미가 없다(사용자 지적)
            parsed.append((ev, [c.chunk_id for c in chunks], [c.text for c in chunks], [c.metadata for c in chunks]))

        up_ids = [ev.file_id for ev, _, _, _ in parsed]
        if up_ids:
            # 고친 문서: 바뀌지 않은 문단의 벡터는 그대로 쓴다(지우기 전에 캐시로)
            self._harvest_to_cache({"file_id": {"$in": up_ids}})

        # 묶음의 조각을 한꺼번에 벡터로 — 문서마다 따로 하면 짧은 문서는 몇 조각뿐이라 GPU가 놀았다
        all_ids = [i for _, ids, _, _ in parsed for i in ids]
        all_docs = [d for _, _, docs, _ in parsed for d in docs]
        all_metas = [m for _, _, _, metas in parsed for m in metas]
        all_vecs = self._embed_passages(all_docs) if all_docs else []

        with self._lock:
            gone = drop_ids + up_ids
            for k in range(0, len(gone), 500):
                try:
                    self.collection.delete(where={"file_id": {"$in": gone[k:k + 500]}})
                except Exception:
                    pass
            for k in range(0, len(all_ids), UPSERT_ROWS):
                sl = slice(k, k + UPSERT_ROWS)
                part = dict(ids=all_ids[sl], documents=all_docs[sl], metadatas=all_metas[sl])
                if all_vecs is not None:
                    part["embeddings"] = all_vecs[sl]
                try:
                    self.collection.upsert(**part)
                except Exception as e:
                    if "dimension" in str(e).lower():
                        print(f"[RAG] 임베딩 차원 변경 감지, 컬렉션 재생성 후 재시도: {e}")
                        self.reset_collection()
                        self.collection.upsert(**part)
                    else:
                        raise
            try:
                self._cached_chunk_count = self.collection.count()
            except Exception:
                pass

        # 키워드 색인은 뒤 스레드가(GPU 임베딩·다음 묶음과 겹쳐서) — 찾기·개수 확인은 다 쓸 때까지 기다린다(keyword_index.flush)
        keyword_index.replace_files_later(drop_ids, [(ev.file_id, ids, docs) for ev, ids, docs, _ in parsed])
        for ev, ids, _, _ in parsed:
            upserted_files += 1
            total_chunks += len(ids)
        self.progress["i"] = len(parsed)
        self.progress["file"] = ""
        return {
            "upserted_files": upserted_files,
            "deleted_files": deleted_files,
            "indexed_chunks": total_chunks,
            "total_db_chunks": self.get_chunk_count(),
        }

    def _embed_passages(self, documents: List[str]):
        """색인할 조각들의 벡터 — 캐시에 있는 건 꺼내고 없는 것만 계산한다(embed_cache).
        기본 모델(local)도 여기서 직접 계산해 넘긴다(ChromaDB 안에서 계산하면 캐시에 남길 수 없다; 같은 모델이라 결과는 같다)"""
        import embed_cache
        settings = load_settings()
        name = _embed_name(settings)
        vecs = embed_cache.get_many(name, documents)
        todo = [i for i, v in enumerate(vecs) if v is None]
        self.progress["cached"] = self.progress.get("cached", 0) + len(documents) - len(todo)
        if todo:
            texts = [documents[i] for i in todo]
            if settings.embedding_provider in ("local", "chromadb_default"):
                new = self._default_passage_embeddings(texts)
            else:
                new = self._compute_embeddings(texts)
            if new is None:
                return None   # 계산 실패 → 예전처럼 ChromaDB에 맡긴다
            embed_cache.put_many(name, texts, new)
            for i, v in zip(todo, new):
                vecs[i] = v
        return vecs

    def _default_passage_embeddings(self, texts: List[str]):
        try:
            if HybridRAGEngine._default_ef is None:
                from chromadb.utils.embedding_functions import DefaultEmbeddingFunction
                HybridRAGEngine._default_ef = DefaultEmbeddingFunction()
            return [list(map(float, v)) for v in HybridRAGEngine._default_ef(list(texts))]
        except Exception as e:
            print(f"[RAG] 기본 임베딩 계산 실패: {e}")
            return None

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
        on_status=None,
    ) -> Dict[str, Any]:
        """on_status(글): 오래 걸리는 단계(AI로 질문 나누기·다시 찾기 등)를 화면에 알린다.
        질문에 맞는 노트 조각을 찾는다. AI 답이 필요 없으면(검색 모드·결과 없음·오류) answer까지 채워 돌려준다.
        AI 답이 필요하면 system/user 프롬프트와 top_items를 돌려준다(query·stream_query가 같이 쓴다)."""
        settings = settings or load_settings()
        if _graph_on(settings):
            import graph_rag
            return graph_rag.retrieve(self, question, top_k, mode, tag_filter, settings, history=history, on_status=on_status)
        db_count = self.get_chunk_count()
        base = {"sources": [], "provider": provider_label(settings), "mode": mode, "llm_error": False}
        if settings.engine == "graph":   # 조용히 classic으로 답하면 어느 판의 답인지 알 수 없다
            return {**base, "llm_error": True, "answer": "⚠️ 설정이 LangGraph 판(engine=graph)인데 패키지가 없습니다. 앱을 끄고 `uv sync --extra graph`를 "
                                                         "실행하거나, data/settings.json의 engine을 classic으로 바꿔 주세요."}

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

        say = on_status or (lambda _t: None)
        asked = question
        if history and settings.query_rewrite:
            say("이어지는 질문을 다듬는 중…")
            question = self._rewrite_query(settings, question, history) or question
        if question != asked:
            base["search_query"] = question   # 화면에 "이렇게 찾았어요"로 보여 준다

        fetch_k = min(max(top_k * 4, 16) if tag_filter else max(top_k * 3, 12), db_count)
        q_terms = _query_terms(question)
        try:
            candidates, kw_rank = self._gather(question, q_terms, fetch_k, settings)
        except Exception as e:
            return {**base, "answer": f"⚠️ 벡터 검색 중 오류가 발생했습니다: `{e}`\n\n임베딩 모델을 바꿨다면 **볼트 전체 재색인**을 눌러 주세요.",
                    "llm_error": True}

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

        smart = mode == "rag" and settings.smart_search and not lib_note
        # 비교·종합 질문("A와 B 차이", "여러 문서 종합")은 작은 질문으로 나눠 따로 찾는다 — 한 번 찾으면 한쪽 자료만 올라온다
        if smart and _MULTI_HINT.search(question or ""):
            say("여러 가지를 묻는 질문인지 살펴보는 중…")
        subs = self._plan_subqueries(settings, question) if smart else []
        clean_tag_filter = (tag_filter or "").strip().lstrip("#").lower()
        top_items = None
        if subs:
            say("질문을 나눠 찾는 중: " + " · ".join(subs))
            top_items = self._retrieve_parts(subs, top_k, fetch_k, tag_filter, settings)
            if top_items:
                base["search_query"] = "나눠 찾음: " + " · ".join(subs)
                base["sub_queries"] = subs
                lib_note = ("질문을 아래 작은 질문들로 나눠 자료를 찾았습니다: " + " / ".join(f"{i}) {q}" for i, q in enumerate(subs, 1))
                            + ". 작은 질문마다 자료에 근거해 답한 뒤, 질문이 요구하는 비교·종합을 하세요. 자료가 없는 부분은 없다고 밝히세요.")
        if not top_items:
            scored_items = _kw_bonus(score_candidates(question, candidates, tag_filter, q_terms), kw_rank)
            rerank_on = mode == "rag" and self._rerank_on(settings) and not lib_note   # 라이브러리 정리는 고루 봐야 해서 줄이지 않는다
            judged_empty = False
            if rerank_on:
                say("AI가 찾은 조각 중 쓸모 있는 것을 고르는 중…")
                top_items, judged_empty = self._rerank(settings, question, _pick_diverse(scored_items, max(top_k * 3, 12), q_terms), top_k)
            # 찾은 게 약하면(AI가 쓸모 있는 조각이 없다고 했거나 점수가 낮으면) 질문을 다르게 바꿔 한 번 더 찾는다
            if smart and _weak(scored_items, judged_empty):
                say("찾은 자료가 부족해 다르게 바꿔 찾는 중…")
                alts = self._alt_queries(settings, question)
                if alts:
                    all_terms = list(q_terms)
                    for aq in alts:
                        at = _query_terms(aq)
                        all_terms += at
                        try:
                            c2, k2 = self._gather(aq, at, fetch_k, settings)
                        except Exception:
                            continue
                        for cid, it in c2.items():
                            if cid not in candidates or it["vec_sim"] > candidates[cid]["vec_sim"]:
                                candidates[cid] = it
                        for cid, r in k2.items():
                            kw_rank[cid] = min(kw_rank.get(cid, r), r)
                    scored_items = _kw_bonus(score_candidates(question + " " + " ".join(alts), candidates, tag_filter, all_terms), kw_rank)
                    base["search_query"] = (base.get("search_query") or question) + " → 다시 찾음: " + " · ".join(alts)
                    base["retried"] = alts
                    q_terms = all_terms
                    # 앞에서 AI가 고른 쓸모 있는 조각은 맨 앞에 두고, 나머지는 다시 찾은 순위로(AI를 한 번 더 부르지 않는다 — 생각하는 모델에서 8초 남짓)
                    keep = top_items or []
                    kept = {it["source"]["chunk_id"] for it in keep}
                    top_items = (keep + [it for it in _pick_diverse(scored_items, max(1, top_k) * 2, q_terms)
                                         if it["source"]["chunk_id"] not in kept])[:max(1, top_k)]
            if top_items:
                base["reranked"] = True
            else:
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

    def _gather(self, text: str, q_terms: List[set], fetch_k: int, settings: AppSettings):
        """한 검색어로 후보 조각 모으기 → (후보, 키워드 순위). 질문 나누기·다시 찾기도 이걸 그대로 쓴다.
        ① 벡터: 모든 조각과 정확 비교(기본 모델 local도 같은 MiniLM으로 질문 벡터를 만들어 정확 검색)
        ② 폴더·파일 이름에 질문 단어가 든 노트 안에서 벡터로 ③ 키워드 색인(FTS5 BM25)에 걸린 조각"""
        q_emb = self._compute_embeddings([text], query=True)
        if q_emb is None and settings.embedding_provider in ("local", "chromadb_default"):
            q_emb = self._default_query_embedding(text)
        kw_ids = self._keyword_search(q_terms, max(40, fetch_k * 2))
        kw_rank = {cid: r for r, cid in enumerate(kw_ids)}
        if q_emb is not None:
            # 정확 검색: 모든 조각과 비교한다(11,000조각에 1ms 안팎). ChromaDB의 근사 검색(HNSW)은 한국어 모델처럼 유사도가
            # 촘촘한 벡터에서 진짜 가까운 조각을 절반쯤 놓쳤다(상위 15개 중 7~10개만 일치). 모바일용 색인 검색과 같은 결과가 된다
            return self._exact_candidates(q_emb[0], fetch_k, q_terms, settings, extra_ids=kw_ids), kw_rank
        with self._lock:
            results = self.collection.query(query_texts=[text], n_results=fetch_k, include=["documents", "metadatas", "distances"])
        candidates: Dict[str, Dict[str, Any]] = {}
        for cid, doc, meta, dist in zip(results.get("ids", [[]])[0], results.get("documents", [[]])[0],
                                        results.get("metadatas", [[]])[0], results.get("distances", [[]])[0]):
            candidates[cid] = {"chunk_id": cid, "doc": doc, "meta": meta or {}, "vec_sim": _calibrate(1.0 - float(dist or 0.0), settings)}
        missing = [c for c in kw_ids if c not in candidates]
        if missing:
            with self._lock:
                got = self.collection.get(ids=missing, include=["documents", "metadatas"])
            for cid, d, m in zip(got.get("ids") or [], got.get("documents") or [], got.get("metadatas") or []):
                candidates[cid] = {"chunk_id": cid, "doc": d, "meta": m or {}, "vec_sim": 0.25}
        return candidates, kw_rank

    _warm_lock = threading.Lock()
    _warm_timer = None

    def warm_up(self) -> None:
        """뒤에서 미리: 정확 검색용 벡터(6만 조각 약 6초) + 문서 단위 색인(그래프 '이 문서 위주로 보기'의 연관 문서, 약 8초) +
        키워드 색인 확인 — 첫 질문·문서 위주 그래프가 기다리지 않게. 앱을 켤 때, 색인이 끝났을 때, 노트를 저장한 뒤(request_warm_up)"""
        if not self._warm_lock.acquire(blocking=False):
            return
        try:
            if self.get_chunk_count() and self.index_signature() == embed_signature(load_settings()):
                t = time.time()
                self._vector_cache()
                self._keyword_search([], 1)   # 조각 수와 안 맞으면 다시 만들기 시작
                self._doc_index()
                print(f"[RAG] 검색 준비 {time.time() - t:.1f}초")
        except Exception as e:
            print(f"[RAG] 검색 준비 실패(첫 질문 때 다시): {e}")
        finally:
            self._warm_lock.release()

    def request_warm_up(self, delay: float = 3.0) -> None:
        """노트를 저장하는 등 색인이 조금 바뀐 뒤: 몇 초 기다렸다가(연달아 저장하면 마지막 한 번만) 뒤에서 warm_up"""
        if self._warm_timer is not None:
            self._warm_timer.cancel()
        self._warm_timer = threading.Timer(delay, self.warm_up)
        self._warm_timer.daemon = True
        self._warm_timer.start()

    # ---------- 키워드 색인(FTS5) ----------
    _kw_building = False

    def _keyword_search(self, q_terms: List[set], limit: int) -> List[str]:
        """키워드 색인에서 찾기. 색인이 조각 수와 안 맞거나(예전 판에서 올라옴) 지난번 뒤에서 쓰던 중 꺼졌으면(needs_rebuild)
        뒤에서 다시 만들고 이번엔 건너뛴다"""
        n = self._cached_chunk_count
        if n and (keyword_index.needs_rebuild() or abs(keyword_index.count() - n) > max(5, n // 100)):
            self._start_keyword_rebuild()
            return []
        return keyword_index.search(q_terms, limit)

    def _start_keyword_rebuild(self) -> None:
        if HybridRAGEngine._kw_building:
            return
        HybridRAGEngine._kw_building = True

        def run():
            try:
                t = time.time()
                with self._lock:
                    g = self._get_all(["documents", "metadatas"])
                rows = ((cid, (m or {}).get("file_id", ""), d or "")
                        for cid, d, m in zip(g.get("ids") or [], g.get("documents") or [], g.get("metadatas") or []))
                n = keyword_index.rebuild(rows)
                print(f"[키워드 색인] 조각 {n}개 색인 ({time.time() - t:.1f}초)")
            except Exception as e:
                print(f"[키워드 색인] 다시 만들기 실패: {e}")
            finally:
                HybridRAGEngine._kw_building = False

        threading.Thread(target=run, name="keyword-index", daemon=True).start()

    # ---------- 찾기 보강: 질문 나누기·다시 찾기 (autonomous_rag_manus의 Planner·Self-RAG 개념, 2026-10-30) ----------
    def _plan_subqueries(self, settings: AppSettings, question: str) -> List[str]:
        """비교·종합처럼 여러 대상을 묻는 질문이면 작은 검색 질문 2~4개로. 표시가 없는 질문은 AI를 부르지 않는다"""
        if not _MULTI_HINT.search(question or ""):
            return []
        res = make_llm(settings).quick_json(prompts.PLAN_SYSTEM, prompts.plan_user(question), max_tokens=1500, timeout=25)
        subs = []
        for q in (res or {}).get("queries") or []:
            q = str(q).strip()
            if 2 <= len(q) <= 200 and q not in subs:
                subs.append(q)
        return subs[:4] if len(subs) >= 2 else []

    def _alt_queries(self, settings: AppSettings, question: str) -> List[str]:
        """찾은 자료가 약할 때 다르게 표현한 검색어 2~3개(동의어·한영 번역·핵심 명사)"""
        res = make_llm(settings).quick_json(prompts.ALT_SYSTEM, prompts.alt_user(question), max_tokens=1500, timeout=25)
        alts = []
        for q in (res or {}).get("queries") or []:
            q = str(q).strip()
            if 2 <= len(q) <= 200 and q != question and q not in alts:
                alts.append(q)
        return alts[:3]

    def _retrieve_parts(self, subs: List[str], top_k: int, fetch_k: int,
                        tag_filter: Optional[str], settings: AppSettings) -> List[Dict[str, Any]]:
        """작은 질문마다 따로 찾아 몫만큼 고르고 번갈아 섞는다 — 어느 한쪽 자료만 올라오지 않게"""
        total = min(14, max(top_k, 3 * len(subs)))
        per = max(2, -(-total // len(subs)))
        groups, seen = [], set()
        for sq in subs:
            st = _query_terms(sq)
            try:
                c, kr = self._gather(sq, st, fetch_k, settings)
            except Exception:
                continue
            items = _kw_bonus(score_candidates(sq, c, tag_filter, st), kr)
            picked = []
            for it in _pick_diverse(items, per * 3, st):
                cid = it["source"]["chunk_id"]
                if cid not in seen:
                    picked.append(it)
                    seen.add(cid)
                if len(picked) >= per:
                    break
            groups.append(picked)
        out = []
        for i in range(per):
            for g in groups:
                if i < len(g):
                    out.append(g[i])
        return out[:total]

    def _rewrite_query(self, settings: AppSettings, question: str, history: List[Dict[str, str]]) -> Optional[str]:
        """이어 묻는 질문("그건 언제야?")을 앞 대화를 넣은 온전한 검색 질문으로. 실패하면 None(원래 질문으로 찾는다)"""
        turns = [h for h in history if h.get("role") in ("user", "assistant") and (h.get("content") or "").strip()][-4:]
        if not turns:
            return None
        text = "\n".join(f"{'사용자' if h['role'] == 'user' else 'AI'}: {h['content'].strip()[:400]}" for h in turns)
        res = make_llm(settings).quick_json(prompts.REWRITE_SYSTEM, prompts.rewrite_user(text, question),
                                            max_tokens=1200, timeout=20)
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
        """찾은 후보(점수 순 최대 12~20개)를 AI가 질문에 쓸모 있는 순서로 다시 줄 세운다 → (고른 것, 빈 판정).
        AI가 답하지 않으면 (None, False) — 원래 순서. 하나도 쓸모없다고 하면 (None, True) — 다시 찾기로.
        AI가 쓸모없다고 뺀 조각은 넣지 않는다(최소 2개는 채운다)."""
        pool = pool[:20]
        if len(pool) <= 1:
            return None, False
        items = [(i, it["source"]["title"], it["source"]["header_path"], (it["clean_body"] or "")[:500])
                 for i, it in enumerate(pool)]
        # 생각하는 모델(Gemini 등)은 생각도 출력 한도에 들어가 600이면 JSON이 잘렸다 → 넉넉히
        res = make_llm(settings).quick_json(prompts.RERANK_SYSTEM, prompts.rerank_user(question, items),
                                            max_tokens=1500, timeout=25)
        if not isinstance(res, dict) or "ids" not in res:
            return None, False   # AI가 답하지 않음 → 원래 순서
        ids = []
        for x in (res or {}).get("ids") or []:
            try:
                x = int(x)
            except (TypeError, ValueError):
                continue
            if 0 <= x < len(pool) and x not in ids:
                ids.append(x)
        if not ids:
            return None, True    # 쓸모 있는 조각이 없다고 판단 → 다시 찾기 대상
        if res.get("enough") is False:
            return [pool[i] for i in ids[:max(1, top_k)]], True   # 쓸 만한 건 있지만 답하기엔 모자람 → 다시 찾기
        picked = [pool[i] for i in ids[:max(1, top_k)]]
        for it in pool:
            if len(picked) >= min(2, top_k):
                break
            if it not in picked:
                picked.append(it)
        return picked, False

    def query(
        self,
        question: str,
        top_k: int = 4,
        history: Optional[List[Dict[str, str]]] = None,
        mode: str = "rag",
        tag_filter: Optional[str] = None,
    ) -> Dict[str, Any]:
        settings = load_settings()
        if _graph_on(settings):
            import graph_rag
            return graph_rag.query(self, question, top_k, mode, tag_filter, settings, history=history)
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
        if mode != "idea" and _graph_on(settings):   # 아이디어 발굴은 아직 classic만
            import graph_rag
            yield from graph_rag.stream(self, question, top_k, mode, tag_filter, settings, history=history, stop=stop)
            return
        if mode == "idea":
            r = self.idea_retrieve(question, scope, settings)
            temp = max(0.2, min(1.5, float(temperature if temperature is not None else 1.0)))
        else:
            # 찾는 동안(질문 나누기·다시 찾기는 AI를 불러 몇 초) 무엇을 하는지 화면에 알린다
            import queue
            q: "queue.Queue" = queue.Queue()
            box: Dict[str, Any] = {}

            def work():
                try:
                    box["r"] = self.retrieve(question, top_k, mode, tag_filter, settings, history=history, on_status=q.put)
                except Exception as e:
                    box["e"] = e
                finally:
                    q.put(None)

            threading.Thread(target=work, name="retrieve", daemon=True).start()
            while True:
                t = q.get()
                if t is None:
                    break
                yield {"type": "status", "text": t}
            if "e" in box:
                raise box["e"]
            r = box["r"]
            temp = 0.3
        yield {"type": "meta", "sources": r["sources"], "provider": r["provider"], "mode": r["mode"],
               "search_query": r.get("search_query", ""), "reranked": r.get("reranked", False)}
        if "answer" in r:
            yield {"type": "replace", "text": r["answer"]}
            yield {"type": "done", "llm_error": r["llm_error"], "answer": r["answer"]}
            return
        got, parts = False, []
        try:
            for piece in make_llm(settings).stream(r["system"], r["user"], max_tokens=5000 if mode == "idea" else 4000,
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
        max_tokens: int = 4000,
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

        a = self._analysis_parts(file_name, rel_path, content, mode, custom_prompt, settings)
        title, fmt, body, sections, user_prompt = a["title"], a["fmt"], a["body"], a["sections"], a["user_prompt"]
        llm_reply, fallback_used = self._generate_llm_response(
            settings=settings,
            system_prompt=prompts.DOC_SYSTEM,
            user_prompt=user_prompt,
            top_items=None,
            question=f"{title} 문서 분석",
            max_tokens=4000,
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
            analysis_md = a["header_fm"] + llm_reply.strip()

        return {
            "ok": True,
            "title": title,
            "file_name": file_name,
            "rel_path": rel_path,
            "source_format": fmt,
            "section_count": len(sections),
            "char_count": len(body),
            "fallback_used": fallback_used,
            "suggested_note_path": a["suggested_note_path"],
            "suggested_md_path": a["suggested_note_path"],
            "analysis_markdown": analysis_md,
        }

    def stream_analysis(self, file_name: str, rel_path: str, content: str, mode: str = "summary",
                        custom_prompt: str = "", settings: Optional[AppSettings] = None,
                        stop: Optional[threading.Event] = None):
        """문서 분석을 받는 대로: meta → chunk… → done(analysis_markdown). 화면이 '분석 중 · n초'와 글을 바로 보여 줄 수 있게
        (예전엔 다 끝날 때까지 한 번에 받아 30~60초 동안 아무 반응이 없어 보였다 — 사용자 지적)"""
        settings = settings or load_settings()
        a = self._analysis_parts(file_name, rel_path, content, mode, custom_prompt, settings)
        yield {"type": "meta", "title": a["title"], "file_name": file_name, "rel_path": rel_path, "source_format": a["fmt"],
               "section_count": len(a["sections"]), "char_count": len(a["body"]), "sampled": a["sampled"],
               "provider": provider_label(settings)}
        parts: List[str] = []
        fallback = False
        try:
            for piece in make_llm(settings).stream(prompts.DOC_SYSTEM, a["user_prompt"], max_tokens=4000, temperature=0.3,
                                                   timeout=180, stop=stop):
                parts.append(piece)
                yield {"type": "chunk", "text": piece}
        except Exception as e:
            if not parts:   # 첫 글도 못 받았으면 노트 원문으로 만든 요약으로 대신
                md = self._build_document_analysis_fallback(title=a["title"], file_name=file_name, rel_path=rel_path,
                                                            raw_content=content, mode=mode, reason_notice=f"⚠️ AI 응답 실패: {e}")
                fallback = True
                parts = [md]
                yield {"type": "replace", "text": md}
            else:
                note = f"\n\n> ⚠️ 받다가 끊겼습니다: {e}"
                parts.append(note)
                yield {"type": "chunk", "text": note}
        text = "".join(parts).strip()
        yield {"type": "done", "stopped": bool(stop and stop.is_set()), "fallback": fallback,
               "analysis_markdown": text if fallback else (a["header_fm"] + text if text else ""),
               "suggested_note_path": a["suggested_note_path"]}

    def _analysis_parts(self, file_name: str, rel_path: str, content: str, mode: str, custom_prompt: str,
                        settings: AppSettings) -> Dict[str, Any]:
        """문서 분석 프롬프트와 정보(한 번에 받기·흘려 받기가 같이 쓴다)"""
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
        header_fm = (
            "---\n"
            f'title: "{title} - AI 분석 노트"\n'
            f'source_document: "{rel_path}"\n'
            f'source_format: "{fmt}"\n'
            f"tags: [문서분석, {fmt.lower()}, AI요약]\n"
            "---\n\n"
        )
        stem_no_ext = rel_path.rsplit(".", 1)[0] if "." in rel_path else rel_path
        return {"title": title, "fmt": fmt, "body": body, "sections": sections, "user_prompt": user_prompt,
                "header_fm": header_fm, "sampled": len(body) > max_prompt_chars,
                "suggested_note_path": f"{stem_no_ext}_분석정리.md"}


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
# 이름 뒤에 붙는 말(중국어판·학생용·한글본) — 파일 이름엔 보통 없다
_NOUN_SUFFIX = re.compile(r"(판|본|용|쪽|측)$")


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
        core = _NOUN_SUFFIX.sub("", stem)
        if len(core) >= 2 and core != stem and len(stem) >= 4:
            alts.add(core)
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


def _term_list(text: str) -> List[str]:
    """_words와 같은 규칙인데 몇 번 나왔는지 셀 수 있게 목록으로"""
    out = []
    for tok in re.findall(r"[가-힣]{2,}|[A-Za-z]{4,}", text or ""):
        w = _PARTICLES.sub("", tok.lower())
        if len(w) >= 2 and w not in _WHY_STOP and w not in _WHY_STOP_EN and w not in _QUERY_STOPWORDS:
            out.append(w)
    return out


# 코드 파일의 언어 태그(python 등)는 '같은 태그' 이유로 치지 않는다 — 같은 언어라는 것만으로는 연관이 아니다
_LANG_TAGS = {"python", "javascript", "typescript", "java", "c", "cpp", "csharp", "go", "rust", "kotlin", "php", "ruby", "sql",
              "shell", "powershell", "html", "css", "xml", "json", "yaml", "toml", "ini", "markdown", "jupyter"}


def _best_para(chunks: List[str], terms: List[str]) -> str:
    """겹치는 말이 가장 많이 든 조각"""
    if not chunks:
        return ""
    if not terms:
        return chunks[0]
    return max(chunks, key=lambda t: sum(t.lower().count(w) for w in terms))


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


def _kw_bonus(items: List[Dict[str, Any]], kw_rank: Dict[str, int]) -> List[Dict[str, Any]]:
    """키워드 색인(BM25) 순위를 더한다 — RRF처럼 순위로(1위 +0.2, 10위 +0.1 …). 벡터가 놓친 '그 말'이 든 조각이 올라온다"""
    if not kw_rank:
        return items
    for it in items:
        r = kw_rank.get(it["source"]["chunk_id"])
        if r is not None:
            it["rank"] += 0.2 * 10 / (10 + r)
            it["source"]["score"] = round(max(it["source"]["score"], min(99.5, it["rank"] * 100)), 1)
            if it["source"]["match_type"] == "Semantic":
                it["source"]["match_type"] = "Keyword"
    items.sort(key=lambda x: x["rank"], reverse=True)
    return items


WEAK_RANK = 0.45   # 가장 좋은 조각 점수가 이보다 낮으면 '약하다' — 다시 찾는다


def _weak(items: List[Dict[str, Any]], judged_empty: bool) -> bool:
    return judged_empty or not items or items[0]["rank"] < WEAK_RANK


# 여러 대상을 묻는 질문의 표시 — 걸리면 AI가 나눌지 정한다(나눌 필요 없으면 AI가 빈 목록)
_MULTI_HINT = re.compile(r"비교|차이|다른 ?점|공통|각각|모두|전부|종합|장단점|\bvs\b|대비|어떻게 달라|달라\?|목록|정리해|요약해"
                         r"|[가-힣A-Za-z0-9]+(와|과|랑|하고) [가-힣A-Za-z0-9]+")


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
