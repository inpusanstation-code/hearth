"""평가 결과 두 개를 견준 표(마크다운)를 만든다.

    uv run python eval/compare.py                          # eval/results/의 가장 최근 classic·graph
    uv run python eval/compare.py A.csv B.csv --out 표.md
"""
import argparse
import csv
import sys
from pathlib import Path

RESULTS = Path(__file__).resolve().parent / "results"
# 이것이 다르면 엔진 말고 다른 것이 점수를 바꿨을 수 있다
SAME = {"exam": "질문·gold", "top_k": "top_k", "chunks": "색인 조각 수", "provider": "AI", "runs": "횟수"}


def load(path: Path):
    """(문항별 줄, TOTAL 줄)"""
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = {r["id"]: r for r in csv.DictReader(f)}
    return rows, rows.pop("TOTAL")


def latest(engine: str) -> Path:
    found = sorted(RESULTS.glob(f"{engine}-*.csv"))
    if not found:
        sys.exit(f"{RESULTS}에 {engine} 결과가 없습니다 — eval/run_eval.py --engine {engine}을 먼저 돌려 주세요.")
    return found[-1]


def table(a_path: Path, b_path: Path) -> str:
    (a, at), (b, bt) = load(a_path), load(b_path)
    n = len(a)
    lines = [f"# {at['engine']} ↔ {bt['engine']}", "", f"- {a_path.name} · {b_path.name}",
             f"- {at['provider']} · {at['runs']}회 평균 · top_k {at['top_k']} · 조각 {at['chunks']}개", ""]
    diff = [f"{name}({at[k]} / {bt[k]})" for k, name in SAME.items() if at[k] != bt[k]]
    if diff:
        lines += [f"> ⚠ 같은 조건이 아닙니다: {', '.join(diff)} — 차이가 엔진 때문이라고 볼 수 없습니다.", ""]
    for t in (at, bt):
        if int(t["ai_failed"]):
            lines += [f"> ⚠ {t['engine']}: AI 호출 {t['ai_failed']}번 실패 — 다시 재는 게 좋습니다.", ""]
    lines += [f"| | {at['engine']} | {bt['engine']} | 차이 |", "|---|---:|---:|---:|"]
    for key, name, digits in (("hit1", f"Hit@1 (/{n})", 2), ("hit4", f"Hit@4 (/{n})", 2), ("mrr", "MRR", 3),
                              ("seconds", "질문당 시간(초)", 2), ("ai_calls", "질문당 AI 호출", 2)):
        x, y = float(at[key]), float(bt[key])
        lines.append(f"| {name} | {x:.{digits}f} | {y:.{digits}f} | {y - x:+.{digits}f} |")
    lines += ["", "회마다의 정답 순위(- = 못 찾음):", "", f"| 문항 | 종류 | {at['engine']} | {bt['engine']} | |", "|---|---|---|---|---|"]
    for qid in list(a) + [q for q in b if q not in a]:
        x, y = a.get(qid), b.get(qid)
        mark = ""
        if x and y and x["mrr"] != y["mrr"]:
            mark = "▲" if float(y["mrr"]) > float(x["mrr"]) else "▼"
        lines.append(f"| {qid} | {(x or y)['type']} | {x['ranks'] if x else '없음'} | {y['ranks'] if y else '없음'} | {mark} |")
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description="평가 결과 비교표")
    ap.add_argument("files", nargs="*", type=Path, help="CSV 두 개(비우면 가장 최근 classic·graph)")
    ap.add_argument("--out", type=Path, help="표를 저장할 .md")
    args = ap.parse_args()
    if len(args.files) not in (0, 2):
        ap.error("CSV는 두 개를 주거나 모두 비워 주세요")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    text = table(*(args.files or (latest("classic"), latest("graph"))))
    print(text)
    if args.out:
        args.out.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
