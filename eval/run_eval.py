"""찾기 평가 — eval/questions.json의 문항을 HybridRAGEngine.retrieve(mode="rag")로 돌려 출처 순위로 채점한다.

    uv run python eval/run_eval.py                     # 지금 판(classic), 3회 평균
    uv run --extra graph python eval/run_eval.py --engine graph
    uv run python eval/run_eval.py --check             # AI를 부르지 않고 gold가 색인의 문서와 맞는지만 본다

- gold: 정답 문서 경로의 일부(여럿이면 하나만 맞아도 정답). 빈 문항은 건너뛴다. no_answer는 점수에 넣지 않는다.
- 순위 = 답에 붙는 출처(sources) 목록에서 처음 나온 정답의 자리. 같은 문서의 조각 둘이면 자리도 둘이다.
- 찾기만 잰다(답 쓰기는 하지 않음). AI 호출 = 찾는 동안의 quick_json(질문 다듬기·나누기·순위 매기기·다시 찾기).
- 볼트·색인·설정은 앱이 쓰는 data/를 그대로 읽는다. 결과: eval/results/<engine>-<날짜-시각>.csv
"""
import argparse
import csv
import hashlib
import json
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

QUESTIONS = ROOT / "eval" / "questions.json"
RESULTS = ROOT / "eval" / "results"
UNWRITTEN = "(Dan이 채움"   # 아직 질문을 쓰지 않은 문항의 표시
FIELDS = ["id", "type", "question", "hit1", "hit4", "mrr", "seconds", "ai_calls", "ai_failed", "ranks", "top_source",
          "engine", "provider", "runs", "top_k", "chunks", "exam"]


def norm(path: str) -> str:
    """경로 비교용: 한글 자모 분리(NFD, Mac·일부 Drive)·역슬래시·대소문자 차이를 없앤다"""
    return unicodedata.normalize("NFC", path or "").replace("\\", "/").lower().strip()


def gold_of(q: dict) -> list:
    return [g for g in (norm(x) for x in q.get("gold") or []) if g]   # 빈 글은 모든 경로와 맞으므로 버린다


def rank_of(sources: list, gold: list) -> int:
    """정답이 처음 나온 자리(1부터), 없으면 0"""
    for i, s in enumerate(sources, 1):
        path = norm(s.get("rel_path", ""))
        if any(g in path for g in gold):
            return i
    return 0


def exam_id(questions: list) -> str:
    """시험지 지문 — 두 결과를 견줄 때 같은 질문·정답으로 잰 것인지 본다"""
    key = [[q["id"], q["question"], q.get("history") or [], sorted(gold_of(q))] for q in questions]
    return hashlib.sha1(json.dumps(key, ensure_ascii=False).encode("utf-8")).hexdigest()[:10]


def split_questions(questions: list):
    """(채점할 문항, 건너뛸 문항)"""
    ready = [q for q in questions if gold_of(q) and not q["question"].startswith(UNWRITTEN)]
    ids = {q["id"] for q in ready}
    return ready, [q for q in questions if q["id"] not in ids]


def count_ai_calls() -> dict:
    """찾기 중의 AI 호출은 모두 LLM.quick_json을 거친다 → 그 앞에서 센다. 실패(None)는 앱에선 조용히 넘어가므로 따로 센다"""
    import llm
    n = {"calls": 0, "failed": 0}
    real = llm.LLM.quick_json

    def counted(self, *a, **k):
        n["calls"] += 1
        res = real(self, *a, **k)
        if res is None:
            n["failed"] += 1
        return res

    llm.LLM.quick_json = counted
    return n


def prepare(engine, settings) -> str:
    """재기 전에 벡터·키워드 색인·임베딩 모델을 올려 둔다 — 첫 문항에 준비 시간이 섞이지 않고, 키워드 색인이 빠진 채 재지 않게.
    찾을 수 없는 상태(모델 없음·재색인 필요·빈 색인)면 앱의 안내문을 돌려준다"""
    engine._vector_cache()
    engine._keyword_search([], 1)   # 조각 수와 안 맞으면 뒤에서 다시 만들기 시작한다
    if engine._kw_building:
        print("키워드 색인을 다시 만드는 중 — 끝날 때까지 기다립니다…")
        while engine._kw_building:
            time.sleep(0.5)
    r = engine.retrieve("준비", mode="search", settings=settings)   # 찾기 모드 — AI를 부르지 않는다
    return "" if r["sources"] else r["answer"]


def check_gold(paths: list, questions: list) -> int:
    """gold마다 맞는 문서 수. 하나도 없으면 오타이거나 색인에 없는 문서 → 그 수를 돌려준다"""
    missing = 0
    paths = [(p, norm(p)) for p in paths]
    for q in questions:
        for g in q.get("gold") or []:
            if not norm(g):
                continue
            hit = [p for p, n in paths if norm(g) in n]
            missing += not hit
            mark = "⚠ 맞는 문서 없음" if not hit else f"문서 {len(hit)}개 — {hit[0]}" + (" …" if len(hit) > 1 else "")
            print(f"  {q['id']}  {g}  →  {mark}")
    return missing


def main() -> int:
    ap = argparse.ArgumentParser(description="Hearth 찾기 평가")
    ap.add_argument("--engine", choices=("classic", "graph"), default="classic")
    ap.add_argument("--runs", type=int, default=3, help="문항마다 몇 번(순위 다시 매기기가 매번 조금 다르다)")
    ap.add_argument("--top-k", type=int, default=4)
    ap.add_argument("--questions", type=Path, default=QUESTIONS)
    ap.add_argument("--out", type=Path, help="CSV 자리(기본 eval/results/)")
    ap.add_argument("--check", action="store_true", help="gold가 색인의 문서와 맞는지만 본다(AI 안 부름)")
    args = ap.parse_args()
    if args.runs < 1 or args.top_k < 4:
        ap.error("--runs는 1 이상, --top-k는 4 이상이어야 합니다(Hit@4)")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # Windows 콘솔(cp949)에서 ⚠ 등으로 멈추지 않게

    exam = json.loads(args.questions.read_text(encoding="utf-8"))
    questions = exam["questions"]
    ready, skipped = split_questions(questions)
    print(f"문항 {len(questions)}개 중 {len(ready)}개 채점, gold가 비어 건너뜀 {len(skipped)}개"
          + (f" ({', '.join(q['id'] for q in skipped)})" if skipped else "")
          + f" · no_answer {len(exam.get('no_answer') or [])}개는 점수에서 제외")
    if not ready:
        print("채점할 문항이 없습니다 — eval/questions.json의 gold를 먼저 채워 주세요.")
        return 1

    from config import load_settings
    from rag_engine import HybridRAGEngine
    settings = load_settings().model_copy(update={"engine": args.engine})
    engine = HybridRAGEngine()

    print("gold 확인:")
    missing = check_gold(list(engine._path_index()), ready)
    if missing:
        print(f"⚠ 맞는 문서가 없는 gold {missing}개 — 오타이거나 아직 색인되지 않은 문서입니다.")
    if args.check:
        return 1 if missing else 0

    calls = count_ai_calls()
    problem = prepare(engine, settings)
    if problem:
        print(f"멈춤 — 지금은 잴 수 없습니다: {problem}")
        return 2
    rows = []
    const = {"engine": args.engine, "runs": args.runs, "top_k": args.top_k, "chunks": engine.get_chunk_count(), "exam": exam_id(ready)}
    for q in ready:
        gold, ranks, secs, tops = gold_of(q), [], [], []
        c0, f0 = calls["calls"], calls["failed"]
        for _ in range(args.runs):
            t = time.perf_counter()
            r = engine.retrieve(q["question"], top_k=args.top_k, mode="rag", settings=settings, history=q.get("history") or None)
            secs.append(time.perf_counter() - t)
            if not r["sources"]:
                # 색인 준비 전·모델 없음·검색 오류는 '못 찾음'(0점)이 아니라 잴 수 없는 상태다
                print(f"\n멈춤 — {q['id']}에서 찾기가 되지 않았습니다: {r.get('answer', '')}")
                return 2
            ranks.append(rank_of(r["sources"], gold))
            tops.append(r["sources"][0].get("rel_path", ""))
            const["provider"] = r["provider"]
        n = args.runs
        row = {**const, "id": q["id"], "type": q["type"], "question": q["question"],
               "hit1": sum(x == 1 for x in ranks) / n, "hit4": sum(1 <= x <= 4 for x in ranks) / n,
               "mrr": sum(1 / x for x in ranks if x) / n, "seconds": sum(secs) / n,
               "ai_calls": (calls["calls"] - c0) / n, "ai_failed": calls["failed"] - f0,
               "ranks": " ".join(str(x or "-") for x in ranks), "top_source": tops[0]}
        rows.append(row)
        print(f"{q['id']}  순위 {row['ranks']:<8} {row['seconds']:6.2f}초  AI {row['ai_calls']:.1f}회  {q['question'][:40]}")

    n = len(rows)
    total = {**const, "id": "TOTAL", "type": f"{n}문항", "question": "hit1·hit4는 합계, 나머지는 문항 평균(ai_failed는 합계)",
             "hit1": sum(r["hit1"] for r in rows), "hit4": sum(r["hit4"] for r in rows), "ranks": "", "top_source": "",
             **{k: sum(r[k] for r in rows) / n for k in ("mrr", "seconds", "ai_calls")}, "ai_failed": sum(r["ai_failed"] for r in rows)}
    out = args.out or RESULTS / f"{args.engine}-{datetime.now():%Y%m%d-%H%M%S}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8-sig", newline="") as f:   # BOM: 엑셀에서 한글이 깨지지 않게
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        for r in rows + [total]:
            w.writerow({k: round(v, 4) if isinstance(v, float) else v for k, v in r.items()})

    print(f"\n[{args.engine}] {const['provider']} · {args.runs}회 평균 · 조각 {const['chunks']}개")
    print(f"Hit@1 {total['hit1']:.2f}/{n} · Hit@4 {total['hit4']:.2f}/{n} · MRR {total['mrr']:.3f} · "
          f"질문당 {total['seconds']:.2f}초 · AI {total['ai_calls']:.2f}회")
    if n < len(questions):
        print(f"⚠ 전체 {len(questions)}문항이 아니라 {n}문항으로 잰 점수입니다.")
    if total["ai_failed"]:
        print(f"⚠ AI 호출 {total['ai_failed']}번이 실패해 그 단계 없이 찾았습니다 — 점수가 낮게 나올 수 있으니 다시 재는 게 좋습니다.")
    print(f"저장: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
