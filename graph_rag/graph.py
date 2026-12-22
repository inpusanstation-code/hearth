"""단계를 잇는 길과, 바깥(rag_engine·평가)에서 부르는 함수.

    guard → rewrite → gather → library ┬→ plan → split_search ┬→ finalize
                                       └→ score ←─(못 나눔)───┘
    score → [rerank] → [약하면 retry 한 번] → finalize → (찾기만이면 끝) generate
"""
import threading
from typing import Any, Callable, Dict, List, Optional

from langgraph.graph import END, START, StateGraph

import model_setup
from config import AppSettings
from rag_engine import embed_signature

from . import nodes
from .lc import hearth_chat_model
from .state import GraphContext, RagState

NODES: Dict[str, Callable] = {f.__name__: f for f in (
    nodes.guard, nodes.rewrite, nodes.gather, nodes.library, nodes.plan, nodes.split_search,
    nodes.score, nodes.rerank, nodes.retry, nodes.finalize, nodes.generate)}

# classic retrieve()가 돌려주는 이름들 — 있는 것만 담는다
RESULT_KEYS = ("sources", "provider", "mode", "llm_error", "search_query", "sub_queries", "retried", "reranked",
               "answer", "top_items", "system", "user")


def build_graph(**replace: Callable):
    """그래프를 만든다. 단계 하나만 바꾸려면 이름으로 넘긴다: build_graph(rerank=내_함수)"""
    unknown = set(replace) - set(NODES)
    if unknown:
        raise ValueError(f"그래프에 없는 단계: {', '.join(sorted(unknown))}")
    g = StateGraph(RagState, context_schema=GraphContext)
    for name, fn in {**NODES, **replace}.items():
        g.add_node(name, fn)

    def fork(src: str, route: Callable, *targets: str) -> None:
        g.add_conditional_edges(src, route, {t: END if t == "end" else t for t in targets})

    g.add_edge(START, "guard")
    fork("guard", nodes.after_check("rewrite"), "rewrite", "end")
    g.add_edge("rewrite", "gather")
    fork("gather", nodes.after_check("library"), "library", "end")
    fork("library", nodes.after_library, "plan", "score")
    fork("plan", nodes.after_plan, "split_search", "score")
    fork("split_search", nodes.after_split, "finalize", "score")
    fork("score", nodes.after_score, "rerank", "retry", "finalize")
    fork("rerank", nodes.after_rerank, "retry", "finalize")
    g.add_edge("retry", "finalize")
    fork("finalize", nodes.after_finalize, "generate", "end")
    g.add_edge("generate", END)
    return g.compile()


GRAPH = build_graph()


class HearthParts:
    """지금 Hearth 엔진을 그래프 부품(state.Source + state.Judge)으로"""
    def __init__(self, engine):
        self.e = engine
        self.count = engine.get_chunk_count
        self.gather = engine._gather
        self.gather_parts = engine._retrieve_parts
        self.rewrite = engine._rewrite_query
        self.plan = engine._plan_subqueries
        self.alternatives = engine._alt_queries
        self.rerank_on = engine._rerank_on
        self.rerank = engine._rerank

    def not_ready(self, settings: AppSettings) -> Optional[str]:
        need = model_setup.wanted(settings.embedding_provider)
        if need and not model_setup.model_ready(need):
            st = model_setup.STATE
            pct = f" ({st['done'] / st['total'] * 100:.0f}%)" if st.get("total") else ""
            return (f"⏳ 검색 모델을 내려받는 중입니다{pct}. 다 받으면 문서를 색인하고 바로 질문할 수 있어요. "
                    "진행 상황은 화면 맨 아래 줄에 보입니다.")
        if self.e.index_signature() != embed_signature(settings):
            return ("⏳ 검색 색인을 새로 만들기 시작하는 중입니다(검색 모델이나 조각 나누기 방식이 바뀜). 잠시 뒤 다시 물어봐 주세요. "
                    "진행 상황은 화면 맨 아래 줄에 보입니다.")
        if self.count() == 0:
            return ("아직 색인된 노트가 없습니다. 색인이 진행 중이면 화면 맨 아래 줄에 진행 상황이 보입니다. "
                    "왼쪽 리본의 🔄(동기화)로 다시 시작할 수도 있어요.")
        return None

    def library(self, terms, settings: AppSettings):
        lib = self.e._library_files(terms)
        if not lib.get("files"):
            return {}, {}
        try:
            return lib, self.e._library_candidates(lib, settings)
        except Exception as e:
            print(f"[RAG] 라이브러리 사용 부분 모으기 실패(무시): {e}")
            return {}, {}


def make_context(engine, settings: AppSettings, stop: Optional[threading.Event] = None) -> GraphContext:
    """부품을 고르는 곳 — 나중에 자료 소스·모델·도구를 설정으로 바꿔 끼울 때 여기서 고른다"""
    parts = HearthParts(engine)
    return GraphContext(settings=settings, source=parts, judge=parts, chat_model=hearth_chat_model,
                        fallback=engine._build_extractive_fallback, stop=stop or threading.Event())


def _run(ctx: GraphContext, question: str, top_k: int, mode: str, tag_filter: Optional[str],
         history: Optional[List[Dict[str, str]]], answer_wanted: bool):
    """그래프를 돌리며 노드가 보낸 사건을 내보내고, 마지막 상태를 돌려준다(yield from의 값)"""
    state: RagState = {"question": question, "asked": question, "top_k": top_k, "mode": mode, "tag_filter": tag_filter,
                       "history": history or [], "answer_wanted": answer_wanted}
    for kind, item in GRAPH.stream(state, context=ctx, stream_mode=["custom", "values"]):
        if kind == "custom":
            yield item
        else:
            state = item
    return state


def _finish(events, on_event=lambda _ev: None) -> RagState:
    while True:
        try:
            on_event(next(events))
        except StopIteration as e:
            return e.value


def retrieve(engine, question: str, top_k: int, mode: str, tag_filter: Optional[str], settings: AppSettings,
             history=None, on_status=None) -> Dict[str, Any]:
    """HybridRAGEngine.retrieve와 같은 결과(답은 쓰지 않는다)"""
    def tell(ev):
        if on_status and ev["type"] == "status":
            on_status(ev["text"])

    s = _finish(_run(make_context(engine, settings), question, top_k, mode, tag_filter, history, False), tell)
    return {k: s[k] for k in RESULT_KEYS if k in s and not (k == "sub_queries" and not s[k])}


def query(engine, question: str, top_k: int, mode: str, tag_filter: Optional[str], settings: AppSettings,
          history=None) -> Dict[str, Any]:
    """HybridRAGEngine.query와 같은 모양의 답"""
    s = _finish(_run(make_context(engine, settings), question, top_k, mode, tag_filter, history, True))
    return {"answer": s["answer"], "sources": s["sources"], "provider": s["provider"], "mode": s["mode"],
            "search_query": s.get("search_query", ""), "llm_error": s["llm_error"]}


def stream(engine, question: str, top_k: int, mode: str, tag_filter: Optional[str], settings: AppSettings,
           history=None, stop: Optional[threading.Event] = None):
    """HybridRAGEngine.stream_query와 같은 사건들: status… → meta → chunk… → done"""
    ctx = make_context(engine, settings, stop)
    answered = False
    events = _run(ctx, question, top_k, mode, tag_filter, history, True)
    try:
        while True:
            try:
                ev = next(events)
            except StopIteration as e:
                last = e.value
                break
            answered = answered or ev["type"] == "done"
            yield ev
    except GeneratorExit:
        ctx.stop.set()   # 창을 닫아 끊기면 AI에게 받던 답도 멈춘다
        raise
    if not answered:     # generate까지 가지 않음(찾기 모드·안내문)
        yield nodes.meta_event(last)
        yield {"type": "replace", "text": last["answer"]}
        yield {"type": "done", "llm_error": last["llm_error"], "answer": last["answer"]}
