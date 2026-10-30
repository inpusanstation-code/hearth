"""한국어 검색 모델(multilingual-e5-small)로 글을 벡터로 바꾼다 — 임베딩 'local_ko'.

ChromaDB와 함께 깔리는 onnxruntime·tokenizers만 쓴다(torch 없음). 모델 파일은 model_setup이 받아 둔다.
- e5는 문서에 "passage: ", 질문에 "query: "를 붙여야 제 실력이 나온다.
- 256토큰에서 자른다: 이 볼트(조각 평균 약 350토큰)에서 512와 찾는 정확도는 같고 3배 빠르다.
- 길이가 비슷한 글끼리 묶어 돌린다(빈칸 채우기 낭비가 적다).
- 두 판(model_setup.wanted()가 고른다):
  · CPU: 양자화 판(model_quantized.onnx), 8개씩 — 초당 약 37조각(코어를 더 줘도 안 빨라진다)
  · GPU(DirectML, local_ko_gpu): fp16 판(model_fp16.onnx), 64개씩 — RTX 3060에서 초당 약 400조각.
    GPU를 못 열면 같은 fp16 판을 CPU로(양자화 판과 결과가 조금 달라 한 색인에 섞지 않는다)
"""
import os
import threading

import numpy as np

import model_setup

MAX_TOKENS = 256
BATCH = 8
GPU_BATCH = 64

_model = None
_load_lock = threading.Lock()


class _E5:
    def __init__(self, variant: str):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.variant = variant
        d = model_setup.model_dir("local_ko")
        self.tok = Tokenizer.from_file(str(d / "tokenizer.json"))
        self.tok.enable_truncation(MAX_TOKENS)
        self.tok.enable_padding(pad_id=1, pad_token="<pad>")
        so = ort.SessionOptions()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.device = "CPU"
        self.batch = BATCH
        if variant == "local_ko_gpu":
            path = d / "model_fp16.onnx"
            self.sess = None
            if "DmlExecutionProvider" in ort.get_available_providers():
                try:
                    so.enable_mem_pattern = False                       # DirectML이 요구하는 옵션
                    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                    self.sess = ort.InferenceSession(str(path), so, providers=["DmlExecutionProvider", "CPUExecutionProvider"])
                    if "DmlExecutionProvider" in self.sess.get_providers():
                        self.device, self.batch = "GPU", GPU_BATCH
                except Exception as e:
                    print(f"[검색 모델] GPU로 열지 못해 CPU로: {e}")
                    self.sess = None
            if self.sess is None:
                so = ort.SessionOptions()
                so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                so.intra_op_num_threads = max(1, (os.cpu_count() or 2) // 2)
                self.sess = ort.InferenceSession(str(path), so, providers=["CPUExecutionProvider"])
        else:
            # CPU 코어 절반만 — 색인하는 동안에도 화면·문서 열기가 굼뜨지 않게(코어 수가 적은 PC에서 특히)
            so.intra_op_num_threads = max(1, (os.cpu_count() or 2) // 2)
            self.sess = ort.InferenceSession(str(d / "model_quantized.onnx"), so, providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.sess.get_inputs()}
        self._run_lock = threading.Lock()   # DirectML 세션은 여러 스레드가 동시에 돌리면 안 된다(색인 중 질문)
        print(f"[검색 모델] {variant} · {self.device} · {self.batch}개씩")

    def embed(self, texts, prefix):
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        out = [None] * len(texts)
        for s in range(0, len(order), self.batch):
            idx = order[s:s + self.batch]
            enc = self.tok.encode_batch([prefix + (texts[i] or "") for i in idx])
            ids = np.array([e.ids for e in enc], dtype=np.int64)
            mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self.inputs:
                feed["token_type_ids"] = np.zeros_like(ids)
            with self._run_lock:
                hidden = self.sess.run(None, feed)[0].astype(np.float32)
            m = mask[..., None].astype(np.float32)
            v = (hidden * m).sum(1) / np.clip(m.sum(1), 1e-9, None)   # 평균 풀링
            v /= np.clip(np.linalg.norm(v, axis=1, keepdims=True), 1e-12, None)
            for j, i in enumerate(idx):
                out[i] = v[j].tolist()
        return out


def _get():
    """지금 설정에 맞는 판(CPU 양자화 / GPU fp16)을 연다 — 설정을 바꾸면 다음 호출에서 새로 연다"""
    global _model
    variant = "local_ko_gpu" if model_setup.wanted("local_ko") == "local_ko_gpu" else "local_ko"
    if _model is None or _model.variant != variant:
        with _load_lock:
            if _model is None or _model.variant != variant:
                if not model_setup.model_ready(variant):
                    raise RuntimeError("한국어 검색 모델을 아직 받지 못했습니다.")
                _model = _E5(variant)
    return _model


def device() -> str:
    """지금 연 모델이 도는 곳(GPU/CPU) — 아직 안 열었으면 \"\""""
    return _model.device if _model is not None else ""


def embed_passages(texts):
    return _get().embed(list(texts), "passage: ")


def embed_query(text):
    return _get().embed([text], "query: ")[0]
