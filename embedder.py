"""한국어 검색 모델(multilingual-e5-small, 양자화 ONNX)로 글을 벡터로 바꾼다 — 임베딩 'local_ko'.

ChromaDB와 함께 깔리는 onnxruntime·tokenizers만 쓴다(torch 없음). 모델 파일은 model_setup이 받아 둔다.
- e5는 문서에 "passage: ", 질문에 "query: "를 붙여야 제 실력이 나온다.
- 256토큰에서 자른다: 이 볼트(조각 평균 약 350토큰)에서 512와 찾는 정확도는 같고 3배 빠르다(초당 약 30조각).
- 길이가 비슷한 글끼리 8개씩 묶어 돌린다(빈칸 채우기 낭비가 적다).
"""
import os
import threading

import numpy as np

import model_setup

MAX_TOKENS = 256
BATCH = 8

_model = None
_load_lock = threading.Lock()


class _E5:
    def __init__(self):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        d = model_setup.model_dir("local_ko")
        self.tok = Tokenizer.from_file(str(d / "tokenizer.json"))
        self.tok.enable_truncation(MAX_TOKENS)
        self.tok.enable_padding(pad_id=1, pad_token="<pad>")
        so = ort.SessionOptions()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        # CPU 코어 절반만 — 색인하는 동안에도 화면·문서 열기가 굼뜨지 않게(코어 수가 적은 PC에서 특히)
        so.intra_op_num_threads = max(1, (os.cpu_count() or 2) // 2)
        self.sess = ort.InferenceSession(str(d / "model_quantized.onnx"), so, providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.sess.get_inputs()}

    def embed(self, texts, prefix):
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        out = [None] * len(texts)
        for s in range(0, len(order), BATCH):
            idx = order[s:s + BATCH]
            enc = self.tok.encode_batch([prefix + (texts[i] or "") for i in idx])
            ids = np.array([e.ids for e in enc], dtype=np.int64)
            mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self.inputs:
                feed["token_type_ids"] = np.zeros_like(ids)
            hidden = self.sess.run(None, feed)[0]
            m = mask[..., None].astype(np.float32)
            v = (hidden * m).sum(1) / np.clip(m.sum(1), 1e-9, None)   # 평균 풀링
            v /= np.clip(np.linalg.norm(v, axis=1, keepdims=True), 1e-12, None)
            for j, i in enumerate(idx):
                out[i] = v[j].tolist()
        return out


def _get():
    global _model
    if _model is None:
        with _load_lock:
            if _model is None:
                if not model_setup.model_ready("local_ko"):
                    raise RuntimeError("한국어 검색 모델을 아직 받지 못했습니다.")
                _model = _E5()
    return _model


def embed_passages(texts):
    return _get().embed(list(texts), "passage: ")


def embed_query(text):
    return _get().embed([text], "query: ")[0]
