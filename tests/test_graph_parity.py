"""LangGraph 판(graph_rag/)이 classic과 같은 결과를 내는지 — 같은 색인·같은 (가짜) AI 답으로 둘을 돌려 통째로 견준다.

    uv run --extra graph python tests/test_graph_parity.py

임시 폴더에 작은 색인을 만들므로 data/의 볼트·설정은 건드리지 않고, AI·검색 모델·인터넷도 쓰지 않는다.
classic의 retrieve()나 그래프의 단계를 고치면 이걸 다시 돌린다.
"""
import itertools
import sys
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402

_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
config.DATA_DIR = Path(_tmp.name)
config.CHROMA_DB_DIR = config.DATA_DIR / "chroma_db"
config.CHROMA_DB_DIR.mkdir()
SETTINGS = config.AppSettings(embedding_provider="fake", llm_provider="openai", openai_base_url="https://example.invalid/v1", rerank="on")
config.load_settings = lambda: SETTINGS
config.save_settings = lambda s: None

import llm  # noqa: E402
import prompts  # noqa: E402
import rag_engine  # noqa: E402
import graph_rag  # noqa: E402
from cloud_sync import SyncedFileEvent  # noqa: E402

DOCS = {
    "박물관/대항해시대 전시안내.md": "# 대항해시대 전시\n#전시 토르데시야스 조약은 포르투갈과 스페인이 맺었다.\n\n## 일정\n전시는 봄에 열린다.",
    "박물관/대항해 패널원고.md": "# 패널\n#전시 정화의 대원정은 일곱 번이었다.\n\n## 마젤란\n마젤란은 세계 일주 항해를 이끌었다.",
    "박물관/찬란한 도전 기획전.md": "# 찬란한 도전\n#전시 조선업의 역사를 다루는 기획전.",
    "법정/통역인 편람.md": "# 편람\n법정 통역인은 재판장에게 먼저 알린다. 증인신문은 순차통역으로.",
    "코드/chain.py": "from langchain_core.prompts import PromptTemplate\n\ndef build():\n    return 'langchain'\n",
    "코드/agent.py": "import langchain\n\ndef run():\n    return langchain.run('x')\n",
    **{f"잡동사니/메모 {i}.md": f"# 메모 {i}\n장보기 목록 {i}번과 날씨 이야기, 숫자 {i * 37}." for i in range(20)},
}
HISTORY = [{"role": "user", "content": "마젤란은 누구야?"}, {"role": "assistant", "content": "항해가야."}]
QUESTIONS = [
    ("토르데시야스 조약은 누가 맺었어?", None),
    ("대항해시대 전시와 찬란한 도전 기획전은 어떻게 달라?", None),
    ("langchain을 import한 코드들은 어디에 썼어?", None),
    ("그 사람은 무엇을 이끌었어?", HISTORY),
    ("zzz qqq", None),
]


def fake_embed(texts, query=False):
    """글자 두 개씩의 해시로 만든 벡터 — 글이 비슷하면 벡터도 비슷하고 늘 같은 값"""
    out = []
    for t in texts:
        v = [0.01] * 64
        for a, b in zip(t, t[1:]):
            v[zlib.crc32((a + b).encode()) % 64] += 1.0
        out.append(v)
    return out


class FakeAI:
    """프롬프트 종류마다 정해 둔 답. 부른 순서를 남긴다"""
    KINDS = {prompts.REWRITE_SYSTEM: "rewrite", prompts.PLAN_SYSTEM: "plan", prompts.ALT_SYSTEM: "alt", prompts.RERANK_SYSTEM: "rerank"}

    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def quick_json(self, _llm, system, user, max_tokens=400, timeout=20):
        kind = self.KINDS[system]
        self.calls.append((kind, user))
        return self.answers.get(kind)


REWRITE = {"query": "마젤란은 무엇을 이끌었어?"}
PLAN = {"queries": ["대항해시대 전시", "찬란한 도전 기획전"]}
ALT = {"queries": ["세계 일주 항해", "first circumnavigation"]}
AIS = {
    "AI 실패": {},
    "좋음": dict(rewrite=REWRITE, plan=PLAN, alt=ALT, rerank={"ids": [2, 0, 1], "enough": True}),
    "모자람": dict(rewrite=REWRITE, plan={"queries": []}, alt=ALT, rerank={"ids": [1], "enough": False}),
    "쓸모없음": dict(rewrite=REWRITE, plan={"queries": []}, alt=ALT, rerank={"ids": []}),
    "다른 말도 없음": dict(rewrite=None, plan={"queries": ["하나뿐"]}, alt={"queries": []}, rerank={"ids": []}),
}


class Parity(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        rag_engine.HybridRAGEngine._compute_embeddings = lambda self, texts, query=False: fake_embed(texts)
        cls.engine = rag_engine.HybridRAGEngine()
        cls.engine.apply_sync_events([SyncedFileEvent(action="upsert", file_id=p, file_name=p.split("/")[-1], content=t,
                                                      provider="local_vault", rel_path=p) for p, t in DOCS.items()])
        cls.engine._keyword_search([], 1)

    def run_one(self, engine_name, call, ai):
        """(결과, 화면 안내, AI 호출)"""
        fake = FakeAI(**ai)
        with mock.patch.object(llm.LLM, "quick_json", lambda s, *a, **k: fake.quick_json(s, *a, **k)):
            return call(SETTINGS.model_copy(update={"engine": engine_name})), fake.calls

    def both(self, call, ai):
        a, b = self.run_one("classic", call, ai), self.run_one("graph", call, ai)
        self.assertEqual(a, b)
        return a[0]

    def test_retrieve(self):
        seen = set()
        opts = itertools.product(QUESTIONS, AIS.items(), ("rag", "search"), (None, "#전시", "없는태그"), (2, 4),
                                 ({}, {"rerank": "off"}, {"smart_search": False}, {"query_rewrite": False}))
        for (q, hist), (ai_name, ai), mode, tag, top_k, change in opts:
            def call(s):
                said = []
                r = self.engine.retrieve(q, top_k, mode, tag, s.model_copy(update=change), history=hist, on_status=said.append)
                return r, said

            with self.subTest(q=q, ai=ai_name, mode=mode, tag=tag, top_k=top_k, change=change):
                r, said = self.both(call, ai)
                seen |= {k for k in ("sub_queries", "retried", "reranked", "search_query", "top_items") if r.get(k)}
                seen |= {"library"} if "을(를) 쓰는 파일" in r.get("search_query", "") else set()
                seen |= {"split 실패"} if any("나눠 찾는 중" in t for t in said) and "sub_queries" not in r else set()
        # 문항이 모든 갈림길을 지나갔는지 — 안 지나간 길은 견준 것이 아니다
        self.assertEqual(seen, {"sub_queries", "retried", "reranked", "search_query", "top_items", "library", "split 실패"})

    def test_not_ready_and_errors(self):
        for broken in (mock.patch.object(self.engine, "index_signature", lambda: "다른 모델"),
                       mock.patch.object(self.engine, "get_chunk_count", lambda: 0),
                       mock.patch.object(self.engine, "_gather", side_effect=RuntimeError("고장"))):
            with broken:
                self.assertIn("answer", self.both(lambda s: self.engine.retrieve(QUESTIONS[0][0], settings=s), AIS["좋음"]))

    def stream_events(self, answer, mode="rag", stop=None):
        def call(s):
            if stop is not None:
                stop.clear()
            with mock.patch.object(rag_engine, "load_settings", lambda: s), mock.patch.object(llm.LLM, "stream", answer):
                return list(self.engine.stream_query(*QUESTIONS[3][:1], history=HISTORY, mode=mode, stop=stop))
        return self.both(call, AIS["좋음"])

    def test_stream(self):
        got = {}

        def ok(_llm, system, user, **k):
            got.setdefault("args", []).append((system, user, k["history"], k["max_tokens"], k["temperature"], k["timeout"]))
            yield from ("답", "입니다")

        def fail(_llm, *a, **k):
            raise llm.LLMError("연결 안 됨")
            yield

        def cut(_llm, *a, **k):
            yield "반쯤"
            raise llm.LLMError("끊김")

        self.assertEqual([e["type"] for e in self.stream_events(ok) if e["type"] != "status"], ["meta", "chunk", "chunk", "done"])
        self.assertEqual(got["args"][0], got["args"][1])   # AI에 보낸 글·한도도 같다
        self.assertEqual(self.stream_events(fail)[-2]["type"], "replace")
        self.assertTrue(self.stream_events(cut)[-1]["cut"])
        self.assertEqual([e["type"] for e in self.stream_events(ok, mode="search") if e["type"] != "status"], ["meta", "replace", "done"])

        stop = threading.Event()

        def stopped(_llm, *a, stop=None, **k):
            yield "여기까지"
            stop.set()

        self.assertTrue(self.stream_events(stopped, stop=stop)[-1]["stopped"])

    def test_query(self):
        for chat, stream in ((lambda *a, **k: "답입니다", lambda *a, **k: iter(["답", "입니다"])),
                             (mock.Mock(side_effect=llm.LLMError("안 됨")), mock.Mock(side_effect=llm.LLMError("안 됨")))):
            def call(s):
                with mock.patch.object(rag_engine, "load_settings", lambda: s), \
                        mock.patch.object(llm.LLM, "chat", chat), mock.patch.object(llm.LLM, "stream", stream):
                    return self.engine.query(QUESTIONS[0][0])
            self.both(call, AIS["좋음"])

    def test_replace_node(self):
        with self.assertRaises(ValueError):
            graph_rag.build_graph(없는단계=lambda s, r: {})
        graph_rag.build_graph(rerank=lambda state, runtime: {})

    def test_missing_package(self):
        with mock.patch.object(rag_engine.importlib.util, "find_spec", lambda name: None):
            r = self.engine.retrieve("질문", settings=SETTINGS.model_copy(update={"engine": "graph"}))
        self.assertTrue(r["llm_error"])
        self.assertIn("uv sync --extra graph", r["answer"])


if __name__ == "__main__":
    unittest.main()
