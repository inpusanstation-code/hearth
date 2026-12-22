"""🤖 에이전트(graph_rag/agent.py)가 정해진 대로 도는지 — 가짜 AI가 고른 도구를 차례로 쓰고, 한도·되풀이·없는 도구·멈춤·AI 실패에서도 답을 낸다.

    uv run --extra graph python tests/test_agent.py

임시 폴더의 작은 색인만 쓴다(data/·AI·인터넷 안 씀).
"""
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_graph_parity as base  # noqa: E402  (임시 data·가짜 임베딩·시험 문서)

import llm  # noqa: E402
import rag_engine  # noqa: E402
from cloud_sync import SyncedFileEvent  # noqa: E402
from graph_rag import agent, tools  # noqa: E402

SETTINGS = base.SETTINGS.model_copy(update={"agent_max_steps": 4})


class Vault:
    """문서 읽기·목록(cloud_sync.CloudSyncManager의 그 두 함수 모양)"""
    def get_note_detail(self, path, settings=None):
        if path not in base.DOCS:
            raise FileNotFoundError(path)
        return {"rel_path": path, "file_id": path, "file_name": path.split("/")[-1], "title": path.split("/")[-1][:-3],
                "content": base.DOCS[path], "tags": []}

    def list_local_notes(self, settings=None):
        return [{"rel_path": p, "title": p.split("/")[-1], "tags": ["전시"] if "#전시" in t else []} for p, t in base.DOCS.items()]


class Agent(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rag_engine.HybridRAGEngine._compute_embeddings = lambda self, texts, query=False: base.fake_embed(texts)
        cls.engine = rag_engine.HybridRAGEngine()
        cls.engine.apply_sync_events([SyncedFileEvent(action="upsert", file_id=p, file_name=p.split("/")[-1], content=t,
                                                      provider="local_vault", rel_path=p) for p, t in base.DOCS.items()])
        cls.engine._keyword_search([], 1)

    def go(self, picks, question="토르데시야스 조약은 누가 맺었어?", answer=("답", "입니다"), stop=None, settings=SETTINGS, **kw):
        """picks: think가 차례로 받을 답(dict·글·예외). → (사건들, AI에 보낸 think 글들, 답 쓸 때 보낸 글)"""
        picks, asked, wrote = list(picks), [], []

        def chat(_llm, system, user, **k):
            asked.append(user)
            p = picks.pop(0) if picks else {"done": True}
            if isinstance(p, Exception):
                raise p
            return p if isinstance(p, str) else json.dumps(p, ensure_ascii=False)

        def stream(_llm, system, user, **k):
            wrote.append(user)
            if isinstance(answer, Exception):
                raise answer
            yield from answer

        with mock.patch.object(llm.LLM, "chat", chat), mock.patch.object(llm.LLM, "stream", stream):
            evs = list(agent.stream(self.engine, Vault(), question, settings, stop=stop, **kw))
        return evs, asked, wrote

    def test_tools_in_order(self):
        doc = "박물관/대항해시대 전시안내.md"
        evs, asked, wrote = self.go([
            {"tool": "read", "args": {"path": doc}, "why": "조각만으론 모자람"},
            {"tool": "similar", "args": {"path": doc}},
            {"tool": "list", "args": {"folder": "박물관"}},
            {"done": True, "why": "충분"},
        ])
        kinds = [e["type"] for e in evs if e["type"] != "status"]
        self.assertEqual(kinds, ["meta", "chunk", "chunk", "done"])
        meta, done = next(e for e in evs if e["type"] == "meta"), evs[-1]
        self.assertEqual([s["tool"] for s in meta["steps"]], ["search", "read", "similar", "list"])
        self.assertEqual(done["answer"], "답입니다")
        self.assertFalse(done["llm_error"])
        self.assertEqual(done["proposals"], [])
        self.assertIn(doc, [s["rel_path"] for s in meta["sources"]])
        self.assertTrue(any(s["match_type"] == "읽음" for s in meta["sources"]))
        self.assertEqual(len({s["chunk_id"] for s in meta["sources"]}), len(meta["sources"]))
        self.assertIn("포르투갈과 스페인", wrote[0])          # 읽은 글이 답 쓰는 프롬프트에
        self.assertIn("박물관: 3개", wrote[0])
        self.assertIn("[쓸 수 있는 도구]", asked[0])
        self.assertIn("search", asked[0])
        self.assertEqual(len(asked), 3)                       # 4번 쓰면 한도 — 네 번째 think는 AI를 부르지 않는다

    def test_limit_repeat_unknown(self):
        same = {"tool": "search", "args": {"query": "마젤란"}}
        evs, asked, wrote = self.go([same, same, {"tool": "delete_all", "args": {}}, same])
        meta = next(e for e in evs if e["type"] == "meta")
        self.assertEqual([s["brief"].split(":")[0].split(" ")[0] for s in meta["steps"]], ["찾기", "찾기", "되풀이", "없는"])
        self.assertIn("한도", meta["end_why"])
        self.assertIn("이미 불렀습니다", wrote[0])
        self.assertIn("없습니다", wrote[0])

    def test_ai_cannot_pick(self):
        for bad in (llm.LLMError("연결 안 됨"), "JSON이 아닌 글", {"tool": ""}):
            evs, _, wrote = self.go([bad])
            meta = next(e for e in evs if e["type"] == "meta")
            self.assertEqual([s["tool"] for s in meta["steps"]], ["search"])   # 첫 찾기만으로 답한다
            self.assertEqual(evs[-1]["answer"], "답입니다")
            self.assertIn("토르데시야스", wrote[0])

    def test_answer_fails(self):
        evs, _, _ = self.go([{"done": True}], answer=llm.LLMError("연결 안 됨"))
        self.assertEqual([e["type"] for e in evs if e["type"] != "status"], ["meta", "replace", "done"])
        self.assertTrue(evs[-1]["llm_error"])
        self.assertIn("에이전트가 모은 자료", evs[-1]["answer"])

    def test_save_is_only_a_proposal(self):
        note = "# 정리\n토르데시야스 조약은 포르투갈과 스페인이 맺었다."
        evs, _, wrote = self.go([{"tool": "save_note", "args": {"title": "조약: 정리/1", "content": note}},
                                 {"tool": "save_note", "args": {"title": "빈 것", "content": ""}}, {"done": True}])
        self.assertEqual(evs[-1]["proposals"], [{"file_name": f"{tools.SAVE_DIR}/조약 정리 1.md", "content": note}])
        self.assertIn("[저장]", wrote[0])
        self.assertFalse(list(Path(base.config.DATA_DIR).rglob("조약*")))   # 아무것도 쓰지 않았다

    def test_stop_and_bad_path(self):
        stop = threading.Event()
        stop.set()
        evs, asked, wrote = self.go([{"tool": "read", "args": {"path": "x"}}], stop=stop)
        self.assertEqual((asked, wrote), ([], []))
        self.assertTrue(evs[-1]["stopped"])
        evs, _, wrote = self.go([{"tool": "read", "args": {"path": "../../etc/passwd", "start": "abc"}}, {"done": True}])
        self.assertIn("문서를 열 수 없습니다", wrote[0])

    def test_not_ready_and_custom_tools(self):
        evs, asked, _ = self.go([], settings=SETTINGS.model_copy(update={"embedding_provider": "other"}))
        self.assertEqual([e["type"] for e in evs], ["meta", "replace", "done"])
        self.assertIn("색인", evs[-1]["answer"])
        self.assertEqual(asked, [])
        web = tools.Tool("web", "웹에서 찾는다", '{"q": ""}', lambda ctx, a: tools.ToolResult("웹 결과: " + a["q"], "웹 " + a["q"]))
        evs, asked, wrote = self.go([{"tool": "web", "args": {"q": "환율"}}, {"done": True}], tools=[*tools.DEFAULT_TOOLS, web])
        self.assertIn("웹 결과: 환율", wrote[0])
        self.assertIn("- web", asked[0])
        with self.assertRaises(ValueError):
            agent.build_graph(nope=lambda s: {})

    def test_run(self):
        with mock.patch.object(llm.LLM, "chat", lambda *a, **k: '{"done": true}'), \
                mock.patch.object(llm.LLM, "stream", lambda *a, **k: iter(["끝"])):
            out = agent.run(self.engine, Vault(), "마젤란", SETTINGS)
        self.assertEqual((out["answer"], [s["tool"] for s in out["steps"]], out["llm_error"]), ("끝", ["search"], False))
        self.assertTrue(out["sources"])

    def test_first_step_given(self):
        doc = "법정/통역인 편람.md"
        evs, asked, wrote = self.go([{"done": True}], question="이 문서를 요약해 줘", first={"tool": "read", "args": {"path": doc}})
        meta = next(e for e in evs if e["type"] == "meta")
        self.assertEqual([(s["tool"], s["why"]) for s in meta["steps"]], [("read", "정해 준 첫 걸음")])
        self.assertIn("순차통역", wrote[0])
        for bad in ({"tool": "없는 도구", "args": {}}, {"tool": "read", "args": "x"}, {}):   # 못 쓰는 첫 걸음 → 질문 그대로 찾기
            evs, _, _ = self.go([{"done": True}], first=bad)
            self.assertEqual(next(e for e in evs if e["type"] == "meta")["steps"][0]["tool"], "search")


if __name__ == "__main__":
    unittest.main(defaultTest="Agent")
