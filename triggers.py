# -*- coding: utf-8 -*-
"""⚡ 자동 실행: 볼트에 일이 생기는 순간(문서가 들어옴·색인이 끝남·정한 시각) 등록해 둔 일을 한다.

LangGraph로 한 바퀴를 묶는다:  collect(생긴 일 모으기) → match(조건 확인) → run(실행) → record(기록).  맞은 조건이 없으면 match에서 끝난다.
하는 일은 두 가지: 에이전트에게 시키기(graph_rag/agent.py — 결과를 노트로 저장) · trigger_scripts 폴더의 Python 파일 실행.
이 모듈은 서버(server.py)를 모른다 — 필요한 것은 start()가 받은 함수들로 한다. 이 PC에서만 다룬다(휴대폰 API에 없음).
"""
import json
import os
import queue
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from config import BASE_DIR, DATA_DIR

FILE, LOG, SCRIPTS = DATA_DIR / "triggers.json", DATA_DIR / "trigger_log.jsonl", BASE_DIR / "trigger_scripts"
WHEN = {"doc": "문서가 새로 들어오거나 바뀔 때", "index_done": "색인이 다 끝났을 때", "daily": "매일 정한 시각에"}
DO = {"agent": "에이전트에게 시키기", "script": "Python 파일 실행"}
OUT_DIR = "Hearth 자동 실행"                       # 에이전트 결과 노트 자리(기본 볼트)
OWN_DIRS = (OUT_DIR, "Hearth 에이전트")            # 여기 문서는 문서 조건에 걸리지 않는다(자기 결과로 다시 도는 고리 막기)
TICK_S, TIMEOUT_S, DOCS_PER_ROUND, PER_HOUR, BULK = 20, 120, 5, 20, 30
_lock = threading.Lock()         # 한 번에 한 바퀴만
_file_lock = threading.Lock()    # 등록 파일 고치기
_q: "queue.Queue" = queue.Queue()
_state = {"last": {}, "hour": {}, "tick": None, "error": "", "rounds": 0, "skipped": 0, "started": False}
_hooks = {"agent": None, "save": None, "python": None, "vault": None, "file_of": None}


def load():
    try:
        items = json.loads(FILE.read_text(encoding="utf-8"))
        return items if isinstance(items, list) else []
    except (OSError, ValueError):
        return []


def save(items):
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(FILE)


def scripts():
    return sorted(p.name for p in SCRIPTS.glob("*.py")) if SCRIPTS.is_dir() else []


def check(item):
    """등록 전에 모양을 본다. → (고친 항목, 오류 글)"""
    if not isinstance(item, dict):
        return None, "모양이 맞지 않습니다."
    when, do = str(item.get("when", "")), str(item.get("do", ""))
    if when not in WHEN:
        return None, "언제 할지 고르세요."
    if do not in DO:
        return None, "무엇을 할지 고르세요."
    out = {"id": str(item.get("id") or f"t{uuid.uuid4().hex[:10]}")[:40], "on": bool(item.get("on", False)), "when": when, "do": do,
           "folder": "", "ext": "", "at": "", "prompt": "", "script": "", "save": True}
    if when == "doc":
        out["folder"] = str(item.get("folder", "")).replace("\\", "/").strip().strip("/")[:200]
        ext = str(item.get("ext", "")).strip().lower().lstrip("*").lstrip(".")
        if ext and not re.fullmatch(r"[a-z0-9]{1,8}", ext):
            return None, "형식은 pdf, hwp, md처럼 확장자만 적습니다."
        out["ext"] = ext
    if when == "daily":
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(item.get("at", "")).strip())
        if not m or int(m[1]) > 23 or int(m[2]) > 59:
            return None, "시각은 08:30처럼 적습니다."
        out["at"] = f"{int(m[1]):02d}:{m[2]}"
    if do == "agent":
        out["prompt"] = str(item.get("prompt", "")).strip()[:2000]
        if len(out["prompt"]) < 5:
            return None, "에이전트에게 시킬 일을 적으세요. 예: 이 문서를 다섯 줄로 요약하고 관련 문서를 알려 줘"
        out["save"] = bool(item.get("save", True))
    else:
        out["script"] = str(item.get("script", ""))
        if out["script"] not in scripts():
            return None, "실행할 파일은 trigger_scripts 폴더 안의 .py 파일이어야 합니다."
    try:
        out["cooldown_s"] = max(10, min(86400, int(item.get("cooldown_s", 60))))
    except (TypeError, ValueError):
        out["cooldown_s"] = 60
    name = re.sub(r'[\\/:*?"<>|\s]+', " ", str(item.get("name", ""))).strip(" .")[:40]
    out["name"] = name or WHEN[when][:20]
    return out, ""


def put(item):
    """더하거나 고친다(id가 같으면 바꿈) → (항목, 오류 글)"""
    fixed, err = check(item)
    if err:
        return None, err
    with _file_lock:
        items = [t for t in load() if t.get("id") != fixed["id"]]
        save(items + [fixed])
    return fixed, ""


def remove(tid):
    with _file_lock:
        items = load()
        save([t for t in items if t.get("id") != tid])
    return True


def _doc_fits(t, path):
    p = path.replace("\\", "/")
    if any(p == d or p.startswith(d + "/") for d in OWN_DIRS) or p.endswith(" (연결).md"):
        return False
    if t.get("folder") and not (p.lower().startswith(t["folder"].lower() + "/")):
        return False
    return not t.get("ext") or p.lower().endswith("." + t["ext"])


class Round(TypedDict, total=False):
    kind: str        # doc | index_done | tick
    docs: list       # 문서 경로들(kind가 doc일 때)
    now: str         # 시각(시험할 때 정해 줄 수 있다)
    fired: list
    results: list


def _collect(state: Round) -> dict:
    docs = list(dict.fromkeys(d for d in state.get("docs") or [] if isinstance(d, str) and d))
    return {"docs": docs, "now": state.get("now") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")}


def _allow(t, clock, hour):
    """되풀이 막기: 쉬는 시간(cooldown_s)과 한 시간 한도 → 지금 돌려도 되나"""
    if clock - _state["last"].get(t["id"], -1e9) < t.get("cooldown_s", 60):
        return False
    h, n = _state["hour"].get(t["id"], (hour, 0))
    if h == hour and n >= PER_HOUR:
        return False
    _state["last"][t["id"]] = clock
    _state["hour"][t["id"]] = (hour, n + 1 if h == hour else 1)
    return True


def _match(state: Round) -> dict:
    kind, fired, clock, now = state["kind"], [], time.monotonic(), datetime.strptime(state["now"], "%Y-%m-%d %H:%M:%S")
    prev, _state["tick"] = _state["tick"], now if kind == "tick" else _state["tick"]
    for t in load():
        if not t.get("on") or (t["when"] == "daily") != (kind == "tick") or (kind != "tick" and t["when"] != kind):
            continue
        docs, why = [], WHEN[t["when"]]
        if kind == "doc":
            docs = [d for d in state["docs"] if _doc_fits(t, d)]
            if not docs:
                continue
            why = f"새로 들어오거나 바뀐 문서 {len(docs)}개" + (f" (앞의 {DOCS_PER_ROUND}개만)" if len(docs) > DOCS_PER_ROUND else "")
        elif kind == "tick":
            at = now.replace(hour=int(t["at"][:2]), minute=int(t["at"][3:]), second=0)
            if not (prev is not None and prev < at <= now):   # 시각을 '지나는 순간'만 — 늦게 켠 날은 건너뛴다
                continue
            why = f"매일 {t['at']}"
        if _allow(t, clock, now.strftime("%Y-%m-%d %H")):
            fired.append({"trigger": t, "why": why, "docs": docs[:DOCS_PER_ROUND]})
    return {"fired": fired}


def run_script(t, why, docs, at, test=False):
    path = (SCRIPTS / t["script"]).resolve()
    row = {"at": at, "name": t["name"], "why": ("시험 실행 · " if test else "") + why, "do": "script", "what": t["script"], "ok": False, "out": "", "ms": 0}
    if path.parent != SCRIPTS.resolve() or path.suffix != ".py" or not path.is_file():
        row["out"] = "실행할 파일이 trigger_scripts 폴더에 없습니다."
        return row
    info = {"name": t["name"], "why": row["why"], "at": at, "test": test, "vault": str(_hooks["vault"]() if _hooks["vault"] else ""),
            "docs": [{"path": d, "file": str(_hooks["file_of"](d) or "") if _hooks["file_of"] else ""} for d in docs]}
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "HEARTH_TRIGGER": json.dumps(info, ensure_ascii=False)}
    t0 = time.monotonic()
    try:
        r = subprocess.run([_hooks["python"](), "-B", str(path)], cwd=str(SCRIPTS), env=env, capture_output=True, timeout=TIMEOUT_S,
                           stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        row["ok"] = r.returncode == 0
        row["out"] = ((r.stdout or b"").decode("utf-8", "replace") + (r.stderr or b"").decode("utf-8", "replace")).strip()[-600:]
    except subprocess.TimeoutExpired:
        row["out"] = f"{TIMEOUT_S}초 안에 끝나지 않아 멈췄습니다."
    except OSError as e:
        row["out"] = f"실행하지 못했습니다: {type(e).__name__}"
    row["ms"] = int((time.monotonic() - t0) * 1000)
    return row


def run_agent(t, why, doc, at, test=False):
    """에이전트에게 시키고(문서 조건이면 문서 하나에 한 번) 결과를 노트로 저장한다"""
    row = {"at": at, "name": t["name"], "why": ("시험 실행 · " if test else "") + why + (f" · {doc}" if doc else ""), "do": "agent",
           "what": t["prompt"][:80], "ok": False, "out": "", "ms": 0, "note": ""}
    t0 = time.monotonic()
    try:
        res = _hooks["agent"](t["prompt"] + (f"\n\n대상 문서: {doc}" if doc else ""), doc)
        text = (res.get("answer") or "").strip()
        row["ok"] = bool(text) and not res.get("llm_error")
        row["out"] = " → ".join(s.get("brief", "") for s in res.get("steps") or [])[:300] + "\n" + text[:300]
        if row["ok"] and t.get("save", True):
            stem = Path(doc).stem[:60] if doc else "결과"
            head = f"> ⚡ 자동 실행 **{t['name']}** · {at} · {why}" + (f" · [[{Path(doc).name}]]" if doc else "") + "\n\n"
            row["note"] = _hooks["save"](f"{OUT_DIR}/{t['name']}/{at[:16].replace(':', '')} {stem}.md", head + text)
    except Exception as e:
        row["out"] = f"실패: {type(e).__name__}: {e}"[:300]
    row["ms"] = int((time.monotonic() - t0) * 1000)
    return row


def _fire(t, why, docs, at, test=False):
    if t["do"] == "script":
        return [run_script(t, why, docs, at, test)]
    return [run_agent(t, why, d, at, test) for d in (docs or [""])]


def _run(state: Round) -> dict:
    return {"results": [row for f in state["fired"] for row in _fire(f["trigger"], f["why"], f["docs"], state["now"])]}


def _write(rows):
    with LOG.open("a", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _record(state: Round) -> dict:
    _write(state.get("results") or [])
    return {}


def build():
    g = StateGraph(Round)
    for name, fn in (("collect", _collect), ("match", _match), ("run", _run), ("record", _record)):
        g.add_node(name, fn)
    g.add_edge(START, "collect")
    g.add_edge("collect", "match")
    g.add_conditional_edges("match", lambda s: "run" if s.get("fired") else END, {"run": "run", END: END})
    g.add_edge("run", "record")
    g.add_edge("record", END)
    return g.compile()


GRAPH = build()


def recent(n=20):
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()[-n:]
    except OSError:
        return []
    out = []
    for x in reversed(lines):
        try:
            out.append(json.loads(x))
        except ValueError:
            pass
    return out


def feed(kind, docs=None, bulk=False):
    """서버가 생긴 일을 알린다(바로 돌아온다 — 실행은 뒤 스레드가). bulk: 한꺼번에 많이 색인하는 중이면 문서 조건은 건너뛴다
    (볼트 전체를 처음 색인할 때 문서마다 에이전트가 도는 일을 막는다)."""
    if not _state["started"] or not any(t.get("on") for t in load()):
        return
    if kind == "doc" and bulk:
        _state["skipped"] += len(docs or [])
        return
    _q.put({"kind": kind, "docs": list(docs or [])})


def _loop():
    while True:
        try:
            job = _q.get(timeout=TICK_S)
        except queue.Empty:
            job = {"kind": "tick"}
        try:
            if any(t.get("on") for t in load()):
                with _lock:
                    GRAPH.invoke(job)
                _state.update(error="", rounds=_state["rounds"] + 1)
            else:
                _state["tick"] = None
        except Exception as e:      # 한 바퀴가 실패해도 지켜보기는 계속한다
            _state["error"] = f"{type(e).__name__}: {e}"[:160]


def start(agent, save, python, vault, file_of):
    """agent(시킬 글, 대상 문서 경로 또는 "") → {answer, steps, llm_error} · save(경로, 글) → 저장한 경로 · python() → python 실행 파일
    vault() → 기본 볼트 폴더 · file_of(문서 경로) → 디스크의 파일"""
    _hooks.update(agent=agent, save=save, python=python, vault=vault, file_of=file_of)
    if not _state["started"]:
        _state["started"] = True
        threading.Thread(target=_loop, daemon=True, name="hearth-triggers").start()


def test(tid):
    """지금 한 번 돌려 본다(조건·쉬는 시간과 상관없이) → 실행 기록 줄들"""
    t = next((x for x in load() if x.get("id") == tid), None)
    if t is None:
        return None
    at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _lock:
        rows = _fire(t, WHEN[t["when"]], [], at, test=True)
        _write(rows)
    return rows


def status():
    return {"items": load(), "scripts": scripts(), "when": WHEN, "do": DO, "log": recent(), "watching": any(t.get("on") for t in load()),
            "error": _state["error"], "skipped": _state["skipped"], "folder": str(SCRIPTS), "out_dir": OUT_DIR,
            "limits": {"docs_per_round": DOCS_PER_ROUND, "per_hour": PER_HOUR, "bulk": BULK, "timeout_s": TIMEOUT_S},
            "steps": ["생긴 일 모으기", "조건 확인", "실행", "기록"]}
