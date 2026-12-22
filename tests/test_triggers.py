"""⚡ 자동 실행(triggers.py): 등록 검사·조건(문서·색인 끝·매일 시각)·되풀이 막기·스크립트 실행·에이전트 결과 저장.

    uv run --extra graph python tests/test_triggers.py

임시 폴더만 쓴다(data/·AI 안 씀). 스크립트는 예시 파일(trigger_scripts/example_log.py)의 사본을 돌린다.
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402

_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
config.DATA_DIR = Path(_tmp.name)

import triggers  # noqa: E402

triggers.SCRIPTS = Path(_tmp.name) / "trigger_scripts"
triggers.SCRIPTS.mkdir()
shutil.copy(ROOT / "trigger_scripts" / "example_log.py", triggers.SCRIPTS / "example_log.py")
(triggers.SCRIPTS / "fail.py").write_text("import sys\nprint('안 됨')\nsys.exit(3)\n", encoding="utf-8")

AGENT = {"when": "doc", "do": "agent", "prompt": "이 문서를 요약해 줘", "on": True, "cooldown_s": 10}


class Triggers(unittest.TestCase):
    def setUp(self):
        triggers.save([])
        triggers.LOG.unlink(missing_ok=True)
        triggers._state.update(last={}, hour={}, tick=None, skipped=0)
        self.asked, self.saved, self.docs = [], {}, []

        def agent(prompt, doc=""):
            self.asked.append(prompt)
            self.docs.append(doc)
            return {"answer": "요약입니다", "steps": [{"brief": "찾기 → 3조각"}], "llm_error": prompt.startswith("실패")}

        def save(path, text):
            self.saved[path] = text
            return path

        triggers._hooks.update(agent=agent, save=save, python=lambda: sys.executable, vault=lambda: "/볼트", file_of=lambda p: "/볼트/" + p)

    def add(self, **item):
        fixed, err = triggers.put(item)
        self.assertEqual(err, "")
        return fixed

    def round(self, kind, docs=None, now=None):
        return triggers.GRAPH.invoke({"kind": kind, "docs": docs or [], **({"now": now} if now else {})})

    def test_check(self):
        bad = [({}, "언제"), ({"when": "doc"}, "무엇"), ({"when": "doc", "do": "agent", "prompt": "짧"}, "시킬 일"),
               ({"when": "doc", "do": "script", "script": "../server.py"}, "trigger_scripts"),
               ({"when": "doc", "do": "script", "script": "example_log.py", "ext": "p/df"}, "확장자"),
               ({"when": "daily", "do": "script", "script": "example_log.py", "at": "25:00"}, "시각"), ("x", "모양")]
        for item, word in bad:
            self.assertIn(word, triggers.check(item)[1])
        t = self.add(when="doc", do="agent", prompt="요약해 줘 길게", folder="\\받은 문서/", ext="*.PDF", name='내 / 일: "1"', cooldown_s=1)
        self.assertEqual((t["folder"], t["ext"], t["name"], t["cooldown_s"], t["on"], t["save"]), ("받은 문서", "pdf", "내 일 1", 10, False, True))
        self.assertEqual(self.add(**{**t, "name": "고침"})["id"], t["id"])
        self.assertEqual([x["name"] for x in triggers.load()], ["고침"])   # 같은 id는 바꿈
        triggers.remove(t["id"])
        self.assertEqual(triggers.load(), [])

    def test_doc_agent(self):
        self.add(**AGENT, name="요약", folder="받은 문서", ext="pdf")
        off = self.add(**{**AGENT, "on": False}, name="꺼짐")
        s = self.round("doc", ["받은 문서/a.pdf", "받은 문서/a.pdf", "받은 문서/b.md", "다른 곳/c.pdf", "Hearth 자동 실행/요약/x.pdf"],
                       now="2026-12-22 09:05:00")
        self.assertEqual(self.asked, ["이 문서를 요약해 줘\n\n대상 문서: 받은 문서/a.pdf"])
        self.assertEqual(self.docs, ["받은 문서/a.pdf"])
        (path, text), = self.saved.items()
        self.assertEqual(path, "Hearth 자동 실행/요약/2026-12-22 0905 a.md")
        self.assertIn("요약입니다", text)
        self.assertIn("[[a.pdf]]", text)
        row, = triggers.recent()
        self.assertEqual((row["ok"], row["note"], row["do"]), (True, path, "agent"))
        self.assertEqual(len(s["results"]), 1)
        self.assertNotIn(off["id"], triggers._state["last"])
        # 자기 결과 폴더·연결 메모는 걸리지 않고, 쉬는 시간 안에는 다시 돌지 않는다
        self.assertNotIn("results", self.round("doc", ["Hearth 자동 실행/요약/y.pdf", "Hearth 에이전트/z.pdf", "받은 문서/a (연결).md"]))
        self.assertNotIn("results", self.round("doc", ["받은 문서/d.pdf"]))
        self.assertEqual(len(self.asked), 1)

    def test_limits(self):
        t = self.add(**AGENT, name="많이")
        self.round("doc", [f"x/{i}.md" for i in range(9)])
        self.assertEqual(len(self.asked), triggers.DOCS_PER_ROUND)
        self.assertIn("앞의 5개만", triggers.recent()[0]["why"])
        for _ in range(triggers.PER_HOUR + 3):   # 한 시간 한도
            triggers._state["last"].clear()
            self.round("doc", ["x/1.md"], now="2026-12-22 10:00:00")
        self.assertEqual(triggers._state["hour"][t["id"]][1], triggers.PER_HOUR)
        triggers._state["last"].clear()
        n = len(self.asked)
        self.round("doc", ["x/1.md"], now="2026-12-22 11:00:00")   # 시간이 바뀌면 다시
        self.assertEqual(len(self.asked), n + 1)

    def test_agent_fails_no_save(self):
        self.add(when="index_done", do="agent", prompt="실패하는 일 시키기", on=True, name="실패")
        self.round("index_done")
        self.assertEqual(self.saved, {})
        self.assertFalse(triggers.recent()[0]["ok"])
        triggers._hooks["agent"] = lambda p, d="": 1 / 0
        triggers._state["last"].clear()
        self.round("index_done")
        self.assertIn("ZeroDivisionError", triggers.recent()[0]["out"])
        triggers.save([])
        self.add(when="index_done", do="agent", prompt="저장하지 않는 일", on=True, name="저장 안 함", save=False)
        triggers._hooks["agent"] = lambda p, d="": {"answer": "답", "steps": []}
        triggers._state["last"].clear()
        self.round("index_done")
        self.assertEqual(self.saved, {})

    def test_script_and_kinds(self):
        self.add(when="index_done", do="script", script="example_log.py", on=True, name="끝 기록")
        self.add(when="doc", do="script", script="fail.py", on=True, name="실패 파일")
        self.assertNotIn("results", self.round("tick"))
        self.round("index_done")
        row = triggers.recent()[0]
        self.assertTrue(row["ok"], row)
        self.assertIn("기록함:", row["out"])
        self.assertIn("끝 기록", (triggers.SCRIPTS / "example_log.txt").read_text(encoding="utf-8"))
        self.round("doc", ["a/한글 문서.hwp"])
        row = triggers.recent()[0]
        self.assertEqual((row["ok"], row["out"], row["what"]), (False, "안 됨", "fail.py"))
        (triggers.SCRIPTS / "fail.py").rename(triggers.SCRIPTS / "gone.py")   # 등록 뒤 파일이 사라짐
        try:
            triggers._state["last"].clear()
            self.round("doc", ["a/b.md"])
            self.assertIn("폴더에 없습니다", triggers.recent()[0]["out"])
        finally:
            (triggers.SCRIPTS / "gone.py").rename(triggers.SCRIPTS / "fail.py")

    def test_script_gets_docs(self):
        (triggers.SCRIPTS / "echo.py").write_text("import os\nprint(os.environ['HEARTH_TRIGGER'])\n", encoding="utf-8")
        self.add(when="doc", do="script", script="echo.py", on=True, name="보기")
        self.round("doc", ["a/한글 문서.hwp"], now="2026-12-22 09:00:00")
        info = json.loads(triggers.recent()[0]["out"])
        self.assertEqual(info["docs"], [{"path": "a/한글 문서.hwp", "file": "/볼트/a/한글 문서.hwp"}])
        self.assertEqual((info["vault"], info["test"], info["at"]), ("/볼트", False, "2026-12-22 09:00:00"))

    def test_daily(self):
        self.add(when="daily", do="agent", prompt="오늘 바뀐 문서를 정리해 줘", at="8:30", on=True, name="아침")
        for now, n in (("2026-12-22 08:29:50", 0),   # 처음 본 때는 돌지 않는다(늦게 켠 날 건너뜀)
                       ("2026-12-22 08:30:10", 1), ("2026-12-22 08:30:30", 1), ("2026-12-22 23:59:50", 1),
                       ("2026-12-23 00:00:10", 1), ("2026-12-23 08:31:00", 2)):
            triggers._state["last"].clear()
            self.round("tick", now=now)
            self.assertEqual(len(self.asked), n, now)
        self.assertEqual(list(self.saved), ["Hearth 자동 실행/아침/2026-12-22 0830 결과.md", "Hearth 자동 실행/아침/2026-12-23 0831 결과.md"])
        self.round("doc", ["a.md"])
        self.round("index_done")
        self.assertEqual(len(self.asked), 2)

    def test_feed_and_test_run(self):
        triggers._state["started"] = True
        try:
            triggers.feed("doc", ["a.md"])           # 켠 것이 없으면 쌓지 않는다
            self.assertTrue(triggers._q.empty())
            t = self.add(**AGENT, name="시험")
            triggers.feed("doc", ["a.md"] * 40, bulk=True)   # 한꺼번에 많이 색인하는 중
            self.assertTrue(triggers._q.empty())
            self.assertEqual(triggers._state["skipped"], 40)
            triggers.feed("doc", ["a.md"])
            self.assertEqual(triggers._q.get_nowait(), {"kind": "doc", "docs": ["a.md"]})
        finally:
            triggers._state["started"] = False
        rows = triggers.test(t["id"])
        self.assertTrue(rows[0]["why"].startswith("시험 실행"))
        self.assertEqual(self.asked, ["이 문서를 요약해 줘"])
        self.assertIsNone(triggers.test("없음"))
        st = triggers.status()
        self.assertEqual((len(st["items"]), len(st["log"]), st["watching"]), (1, 1, True))
        self.assertIn("example_log.py", st["scripts"])


if __name__ == "__main__":
    unittest.main()
