"""🤖 에이전트 — AI가 도구를 골라 가며 여러 번 찾고 읽은 뒤 답한다.

    guard → search(질문 그대로 한 번) → think ⇄ act → answer
            think: AI가 JSON으로 다음 도구를 고른다(모든 공급자·Ollama에서 돈다 — 공급자별 도구 호출 기능을 쓰지 않음)
            act:   도구 실행(읽기만. 노트 저장은 제안만 — 화면에서 사용자가 눌러야 저장)
            answer: 모은 자료로 답을 흘려 쓴다

RAG 그래프(graph.py)와 따로다: 그쪽은 classic과 같은 결과를 내는 정해진 순서, 이쪽은 AI가 순서를 정한다.
"""
import json
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

import llm
import prompts
from config import AppSettings
from rag_engine import _llm_notice, _trim_history, provider_label

from .graph import HearthParts
from .lc import hearth_chat_model, to_messages
from .tools import DEFAULT_TOOLS, Tool, ToolResult

MAX_STEPS_CAP = 12


class AgentState(TypedDict, total=False):
    question: str
    history: List[Dict[str, str]]
    tag_filter: Optional[str]
    first: Dict[str, Any]            # 첫 걸음을 정해 줄 때 {tool, args} — 없으면 질문 그대로 찾기
    steps: List[Dict[str, Any]]      # [{tool, args, why, text, brief}]
    sources: List[Dict[str, Any]]
    proposals: List[Dict[str, str]]
    next: Dict[str, Any]             # think가 고른 것 {tool, args, why}
    end_why: str
    answer: str
    provider: str
    llm_error: bool
    stopped: bool


@dataclass
class AgentContext:
    """한 번 실행하는 동안 쓰는 부품 — 자료(engine·vault)·도구·모델을 여기서 갈아끼운다"""
    settings: AppSettings
    engine: Any                      # 찾기(retrieve·similar_documents)
    vault: Any                       # 문서 읽기·목록(get_note_detail·list_local_notes)
    tools: Dict[str, Tool]
    decide: Callable[[str, str], Optional[dict]]      # (system, user) → JSON 객체(못 받으면 None)
    chat_model: Callable[..., Any]
    not_ready: Callable[[AppSettings], Optional[str]]
    max_steps: int = 6
    per_item: int = 900              # 찾은 조각 하나에서 AI에게 보일 글자 수
    read_chars: int = 6000           # read 한 번에 읽는 글자 수
    budget: int = 24000              # 답 쓸 때 조사 기록 전체 글자 수
    stop: threading.Event = field(default_factory=threading.Event)


Ctx = Runtime[AgentContext]


def _say(runtime: Ctx, text: str) -> None:
    runtime.stream_writer({"type": "status", "text": text})


def _record(steps: List[Dict[str, Any]], budget: int) -> str:
    """조사 기록 — 예산을 넘으면 오래된 결과부터 줄인다"""
    each = max(400, budget // max(1, len(steps)))
    out = []
    for n, s in enumerate(steps, 1):
        text = s["text"] if len(s["text"]) <= each else s["text"][:each] + " …(줄임)"
        out.append(f"[{n}] {s['tool']} {json.dumps(s['args'], ensure_ascii=False)}\n{text}")
    return "\n\n".join(out)


def _apply(state: AgentState, tool: str, args: dict, why: str, res: ToolResult) -> dict:
    seen = {s["chunk_id"] for s in state.get("sources") or []}
    return {"steps": [*(state.get("steps") or []), {"tool": tool, "args": args, "why": why, "text": res.text, "brief": res.brief}],
            "sources": [*(state.get("sources") or []), *[s for s in res.sources if s["chunk_id"] not in seen]],
            "proposals": [*(state.get("proposals") or []), *([res.proposal] if res.proposal else [])]}


# ---------- 단계 ----------
def guard(state: AgentState, runtime: Ctx) -> dict:
    ctx = runtime.context
    out = {"steps": [], "sources": [], "proposals": [], "provider": f"{provider_label(ctx.settings)} · 에이전트", "llm_error": False}
    problem = ctx.not_ready(ctx.settings)
    return {**out, "answer": problem} if problem else out


def search(state: AgentState, runtime: Ctx) -> dict:
    """첫 걸음은 AI에게 묻지 않고 한다(질문 그대로 찾기, 또는 정해 준 것) — AI가 도구를 고르지 못해도(작은 모델) 답할 자료가 있게"""
    ctx, first = runtime.context, state.get("first") or {}
    name, why = first.get("tool") if first.get("tool") in ctx.tools else "search", "정해 준 첫 걸음"
    args = first.get("args") if name == first.get("tool") and isinstance(first.get("args"), dict) else None
    if args is None:
        name, why = "search", "질문 그대로 먼저 찾기"
        args = {"query": state["question"], **({"tag": state["tag_filter"]} if state.get("tag_filter") else {})}
    _say(runtime, ctx.tools[name].doing(args))
    try:
        res = ctx.tools[name].run(ctx, args)
    except Exception as e:
        res = ToolResult(f"도구 실행 실패: {type(e).__name__}: {e}", f"{name} 실패")
    return _apply(state, name, args, why, res)


def think(state: AgentState, runtime: Ctx) -> dict:
    ctx, steps = runtime.context, state["steps"]
    if ctx.stop.is_set():
        return {"next": {}, "end_why": "멈춤", "stopped": True}
    if len(steps) >= ctx.max_steps:
        return {"next": {}, "end_why": f"도구를 {ctx.max_steps}번 썼습니다(한도)"}
    _say(runtime, f"🤖 다음 할 일을 정하는 중… ({len(steps)}/{ctx.max_steps})")
    tools = "\n".join(f"- {t.name} {t.args} — {t.about}" for t in ctx.tools.values())
    past = "".join(f"{'사용자' if h['role'] == 'user' else 'AI'}: {h['content'][:400]}\n" for h in _trim_history(state.get("history")) or [])
    user = ((f"[앞 대화]\n{past}\n" if past else "") + f"[사용자 요청]\n{state['question']}\n\n[쓸 수 있는 도구]\n{tools}\n\n"
            f"[지금까지 한 일과 결과] (도구 {len(steps)}/{ctx.max_steps}번 씀)\n{_record(steps, ctx.budget)}\n\n다음에 할 일을 JSON 하나로.")
    pick = ctx.decide(prompts.AGENT_SYSTEM, user)
    if not isinstance(pick, dict) or pick.get("done") or not pick.get("tool"):
        return {"next": {}, "end_why": str((pick or {}).get("why") or ("AI가 다음 할 일을 정하지 못함" if pick is None else ""))[:200]}
    args = pick.get("args") if isinstance(pick.get("args"), dict) else {}
    return {"next": {"tool": str(pick["tool"]), "args": args, "why": str(pick.get("why") or "")[:200]}}


def act(state: AgentState, runtime: Ctx) -> dict:
    ctx, nxt = runtime.context, state["next"]
    name, args = nxt["tool"], nxt["args"]
    tool = ctx.tools.get(name)
    if tool is None:
        res = ToolResult(f"'{name}'이라는 도구는 없습니다. 쓸 수 있는 도구: {', '.join(ctx.tools)}", f"없는 도구: {name}")
    elif any(s["tool"] == name and s["args"] == args for s in state["steps"]):
        res = ToolResult("같은 도구를 같은 인자로 이미 불렀습니다. 인자를 바꾸거나 done으로 마치세요.", f"되풀이: {name}")
    else:
        _say(runtime, tool.doing(args) or f"{name} 실행 중")
        try:
            res = tool.run(ctx, args)
        except Exception as e:   # 도구 하나가 실패해도 조사는 이어 간다
            res = ToolResult(f"도구 실행 실패: {type(e).__name__}: {e}", f"{name} 실패")
    return _apply(state, name, args, nxt.get("why", ""), res)


def meta_event(state: AgentState) -> dict:
    return {"type": "meta", "sources": state.get("sources") or [], "provider": state.get("provider", ""), "mode": "agent",
            "steps": [{"tool": s["tool"], "brief": s["brief"], "why": s["why"]} for s in state.get("steps") or []],
            "end_why": state.get("end_why", "")}


def answer(state: AgentState, runtime: Ctx) -> dict:
    ctx, send = runtime.context, runtime.stream_writer
    send(meta_event(state))
    extra = {"proposals": state.get("proposals") or []}
    if state.get("stopped"):
        text = "멈췄습니다. 여기까지 한 일:\n" + "\n".join(f"- {s['brief']}" for s in state["steps"])
        send({"type": "replace", "text": text})
        send({"type": "done", "llm_error": False, "answer": text, "stopped": True, **extra})
        return {"answer": text}
    saved = "\n\n(노트 저장 제안을 화면에 올렸습니다. 답 끝에 '아래 [저장] 버튼을 누르면 노트로 남습니다'라고 한 줄 알려 주세요.)" if extra["proposals"] else ""
    user = f"[조사 기록]\n{_record(state['steps'], ctx.budget)}\n\n[사용자 요청]\n{state['question']}{saved}"
    parts, error = [], None
    try:
        model = ctx.chat_model(ctx.settings, ctx.stop)
        for chunk in model.stream(to_messages(prompts.AGENT_ANSWER_SYSTEM + prompts.FORMAT_RULES, user, _trim_history(state.get("history")) or [])):
            if chunk.text:
                parts.append(str(chunk.text))
                send({"type": "chunk", "text": parts[-1]})
        if not parts and not ctx.stop.is_set():
            error = llm.LLMError("AI가 빈 답을 보냈습니다. 다른 모델로 바꿔 보세요.")
    except Exception as e:
        error = e
    if error is None:
        text = "".join(parts)
        send({"type": "done", "llm_error": False, "answer": text, "stopped": ctx.stop.is_set(), **extra})
        return {"answer": text}
    if parts:
        note = f"\n\n> ⚠️ 답변을 받는 중에 끊겼습니다: {error}"
        send({"type": "chunk", "text": note})
        send({"type": "done", "llm_error": True, "answer": "".join(parts) + note, "cut": True, **extra})
        return {"answer": "".join(parts) + note, "llm_error": True}
    found = "\n".join(f"- [[{s['title']}]] — {s.get('header_path', '')}: {s.get('snippet', '')}" for s in (state.get("sources") or [])[:8])
    text = f"{_llm_notice(ctx.settings, error)}\n\n### 에이전트가 모은 자료\n{found or '(찾은 자료 없음)'}"
    send({"type": "replace", "text": text})
    send({"type": "done", "llm_error": True, "answer": text, **extra})
    return {"answer": text, "llm_error": True}


NODES: Dict[str, Callable] = {f.__name__: f for f in (guard, search, think, act, answer)}


def build_graph(**replace: Callable):
    unknown = set(replace) - set(NODES)
    if unknown:
        raise ValueError(f"에이전트에 없는 단계: {', '.join(sorted(unknown))}")
    g = StateGraph(AgentState, context_schema=AgentContext)
    for name, fn in {**NODES, **replace}.items():
        g.add_node(name, fn)
    g.add_edge(START, "guard")
    g.add_conditional_edges("guard", lambda s: "end" if s.get("answer") else "search", {"end": END, "search": "search"})
    g.add_edge("search", "think")
    g.add_conditional_edges("think", lambda s: "act" if s.get("next") else "answer", {"act": "act", "answer": "answer"})
    g.add_edge("act", "think")
    g.add_edge("answer", END)
    return g.compile()


GRAPH = build_graph()


def make_agent_context(engine, vault, settings: AppSettings, stop: Optional[threading.Event] = None,
                       tools: Optional[List[Tool]] = None) -> AgentContext:
    """부품을 고르는 곳 — 도구(tools)·자료(engine, vault)·모델을 바꿔 끼울 때 여기서"""
    cfg = settings.llm_config()
    local = llm.is_local(cfg)   # 이 PC에서 도는 모델은 문맥이 작다
    client = llm.LLM(cfg)

    def decide(system: str, user: str) -> Optional[dict]:
        try:   # chat: 서버가 붐비면 화면의 기다림 안내·취소가 그대로 돈다
            return llm.as_object(llm.extract_json(client.chat(system, user, max_tokens=2500, temperature=0.0, timeout=90, want_json=True)))
        except Exception as e:
            print(f"[Agent] 다음 할 일을 받지 못함: {type(e).__name__}: {e}")
            return None

    try:
        steps = int(getattr(settings, "agent_max_steps", 6) or 6)
    except (TypeError, ValueError):
        steps = 6
    return AgentContext(settings=settings, engine=engine, vault=vault, tools={t.name: t for t in (tools or DEFAULT_TOOLS)},
                        decide=decide, chat_model=hearth_chat_model, not_ready=HearthParts(engine).not_ready,
                        max_steps=max(1, min(MAX_STEPS_CAP, steps)), per_item=500 if local else 900,
                        read_chars=2500 if local else 6000, budget=6000 if local else 24000, stop=stop or threading.Event())


def stream(engine, vault, question: str, settings: AppSettings, history=None, stop: Optional[threading.Event] = None,
           tag_filter: Optional[str] = None, tools: Optional[List[Tool]] = None, first: Optional[Dict[str, Any]] = None):
    """사건들: status… → meta(steps 포함) → chunk… → done(proposals 포함)"""
    ctx = make_agent_context(engine, vault, settings, stop, tools)
    state: AgentState = {"question": question, "history": history or [], "tag_filter": tag_filter, "first": first or {}}
    answered = False
    try:
        for kind, item in GRAPH.stream(state, context=ctx, stream_mode=["custom", "values"],
                                       config={"recursion_limit": 4 * MAX_STEPS_CAP + 10}):
            if kind == "custom":
                answered = answered or item["type"] == "done"
                yield item
            else:
                state = item
    except GeneratorExit:
        ctx.stop.set()
        raise
    if not answered:   # 안내문(색인 준비 전 등)
        yield meta_event(state)
        yield {"type": "replace", "text": state.get("answer", "")}
        yield {"type": "done", "llm_error": bool(state.get("llm_error")), "answer": state.get("answer", ""), "proposals": []}


def run(engine, vault, question: str, settings: AppSettings, history=None, tools: Optional[List[Tool]] = None,
        first: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """한 번에 받기(자동 실행용) → {answer, sources, steps, proposals, llm_error}"""
    out: Dict[str, Any] = {"answer": "", "sources": [], "steps": [], "proposals": [], "llm_error": False}
    for ev in stream(engine, vault, question, settings, history, tools=tools, first=first):
        if ev["type"] == "meta":
            out.update(sources=ev["sources"], steps=ev["steps"])
        elif ev["type"] == "done":
            out.update(answer=ev.get("answer", ""), proposals=ev.get("proposals") or [], llm_error=bool(ev.get("llm_error")))
    return out
