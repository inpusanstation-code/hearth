"""모바일용 색인 파일 — 데스크톱이 만든 색인을 휴대폰이 그대로 쓰게 파일 하나로 내보내고, 그 파일만으로 검색한다.

휴대폰은 ChromaDB를 돌리기 어려워서 단순한 형식으로 내보낸다(zip 하나):
- manifest.json : 형식·판, 색인을 만든 임베딩 이름(embed — 휴대폰이 다른 모델이면 쓰지 않는다), 차원, 조각 수, 만든 시각, 자료 소스
- vectors.f16   : 조각 벡터(float16, 행 우선, little-endian, 길이 1로 맞춘 것) — 조각 수 × 차원
- chunks.jsonl  : 한 줄에 조각 하나 {"id", "doc"(색인한 글), "meta"(경로·제목·머리말·태그·링크…)}, vectors와 같은 순서

검색(search)은 데스크톱 retrieve와 같은 규칙·같은 점수 함수(rag_engine.score_candidates)를 쓴다 —
휴대폰 판(JS 등)으로 옮길 때 이 파일을 기준으로 삼는다. 질문은 같은 모델(embedder.embed_query)로 벡터로 바꾼다.
"""
import io
import json
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

FORMAT = "hearth-index"
VERSION = 1
FILE_NAME = "hearth_index.zip"


def write(path: Path, ids: List[str], vectors, docs: List[str], metas: List[Dict[str, Any]],
          embed: str, sources: List[str]) -> Dict[str, Any]:
    """색인을 파일 하나로 쓴다(임시 파일에 쓴 뒤 바꿔 끼워, 쓰는 도중 휴대폰이 반쪽 파일을 읽지 않게)"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    V = np.asarray(vectors, dtype=np.float32)
    if V.ndim != 2 or len(V) != len(ids):
        raise ValueError("색인 벡터 모양이 맞지 않습니다.")
    V /= np.clip(np.linalg.norm(V, axis=1, keepdims=True), 1e-12, None)
    manifest = {
        "format": FORMAT, "version": VERSION, "app": "Hearth",
        "embed": embed, "dim": int(V.shape[1]), "count": len(ids),
        "vector_dtype": "float16", "vector_layout": "row-major little-endian, unit length",
        "created": time.strftime("%Y-%m-%d %H:%M:%S"), "sources": sources,
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w") as z:
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1), compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("vectors.f16", V.astype("<f2").tobytes(), compress_type=zipfile.ZIP_STORED)
        buf = io.StringIO()
        for cid, doc, meta in zip(ids, docs, metas):
            buf.write(json.dumps({"id": cid, "doc": doc or "", "meta": meta or {}}, ensure_ascii=False))
            buf.write("\n")
        z.writestr("chunks.jsonl", buf.getvalue().encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
    tmp.replace(path)
    return {**manifest, "path": str(path), "size": path.stat().st_size}


class PortableIndex:
    """내보낸 파일을 읽어 검색한다(ChromaDB 없이)"""

    def __init__(self, path: Path):
        with zipfile.ZipFile(path) as z:
            self.manifest = json.loads(z.read("manifest.json").decode("utf-8"))
            if self.manifest.get("format") != FORMAT:
                raise ValueError("Hearth 색인 파일이 아닙니다.")
            raw = z.read("vectors.f16")
            lines = z.read("chunks.jsonl").decode("utf-8").splitlines()
        dim = int(self.manifest["dim"])
        self.vectors = np.frombuffer(raw, dtype="<f2").astype(np.float32).reshape(-1, dim)
        chunks = [json.loads(l) for l in lines if l.strip()]
        self.ids = [c["id"] for c in chunks]
        self.docs = [c["doc"] for c in chunks]
        self.metas = [c["meta"] for c in chunks]
        self.paths: Dict[str, List[int]] = {}
        for i, m in enumerate(self.metas):
            self.paths.setdefault(m.get("rel_path", ""), []).append(i)

    @property
    def embed(self) -> str:
        return self.manifest.get("embed", "")

    def search(self, question: str, top_k: int = 4, tag_filter: Optional[str] = None,
               query_vector=None) -> List[Dict[str, Any]]:
        """데스크톱 retrieve(검색 모드)와 같은 순서로 조각을 고른다. 돌려주는 것은 retrieve의 top_items와 같은 모양"""
        import rag_engine as R

        n = len(self.ids)
        if not n:
            return []
        if query_vector is None:
            if not self.embed.startswith("local_ko"):
                raise ValueError(f"이 색인({self.embed})은 질문을 벡터로 바꿀 모델이 이 기기에 없습니다.")
            import embedder
            query_vector = embedder.embed_query(question)
        q = np.asarray(query_vector, dtype=np.float32)
        q /= (np.linalg.norm(q) or 1.0)
        sims = self.vectors @ q
        provider = self.embed.split(":", 1)[0]
        lo, hi = R._SIM_RANGE.get(provider, (0.0, 1.0))
        cal = lambda s: max(0.0, min(1.0, (float(s) - lo) / (hi - lo)))

        fetch_k = min(max(top_k * 4, 16) if tag_filter else max(top_k * 3, 12), n)
        candidates: Dict[str, Dict[str, Any]] = {}
        for i in np.argsort(-sims)[:fetch_k]:
            candidates[self.ids[i]] = {"chunk_id": self.ids[i], "doc": self.docs[i], "meta": self.metas[i], "vec_sim": cal(sims[i])}

        # 폴더·파일 이름에 질문 단어가 든 노트 안에서도 찾는다(데스크톱과 같은 규칙)
        q_terms = R._query_terms(question)
        matched = R.paths_matching(self.paths.keys(), q_terms)
        if matched:
            idx = np.array([i for rp in matched for i in self.paths.get(rp, [])], dtype=np.int64)
            if len(idx):
                k = max(1, min(fetch_k * 2, len(idx)))
                for i in idx[np.argsort(-sims[idx])[:k]]:
                    cid = self.ids[i]
                    if cid not in candidates:
                        candidates[cid] = {"chunk_id": cid, "doc": self.docs[i], "meta": self.metas[i], "vec_sim": cal(sims[i])}
        # 작은 볼트는 키워드만 맞는 조각도 후보에(데스크톱과 같은 2,000조각 기준)
        if n <= 2000:
            for i in range(n):
                if self.ids[i] not in candidates:
                    candidates[self.ids[i]] = {"chunk_id": self.ids[i], "doc": self.docs[i], "meta": self.metas[i], "vec_sim": 0.25}

        scored = R.score_candidates(question, candidates, tag_filter, q_terms)
        return R._pick_diverse(scored, max(1, top_k), q_terms)
