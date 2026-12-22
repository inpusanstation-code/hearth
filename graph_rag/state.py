"""그래프의 상태와, 갈아끼우는 부품의 모양.

설정·API 키·엔진·모델은 상태가 아니라 GraphContext에 둔다 — 상태는 나중에 저장(체크포인트)하거나 화면에 보일 수 있는 값만.
"""
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple, TypedDict

from config import AppSettings

Candidates = Dict[str, Dict[str, Any]]   # 조각 id → {chunk_id, doc, meta, vec_sim}
Terms = List[set]                        # 검색어마다 {원래 모양, 조사 뗀 모양}


class RagState(TypedDict, total=False):
    # 들어오는 것
    question: str                 # 찾을 때 쓰는 질문(rewrite가 다듬는다)
    asked: str                    # 사용자가 쓴 그대로 — 답 프롬프트에는 이것
    history: List[Dict[str, str]]
    top_k: int
    mode: str                     # rag | search
    tag_filter: Optional[str]
    answer_wanted: bool           # False면 찾기까지만(generate로 가지 않는다)

    # 찾는 동안
    terms: Terms
    fetch_k: int
    candidates: Candidates
    kw_rank: Dict[str, int]
    note: str                     # 자료를 어떻게 모았는지 — 답 프롬프트에 붙는다
    smart: bool                   # 나눠 찾기·다시 찾기를 해도 되는 질문인가
    use_rerank: bool
    scored: List[Dict[str, Any]]
    judged_empty: bool            # 순위 매기기 AI가 '모자라다'고 했나

    # 나가는 것 — classic retrieve()의 결과와 같은 이름(graph.RESULT_KEYS)
    sources: List[Dict[str, Any]]
    provider: str
    llm_error: bool
    search_query: str
    sub_queries: List[str]
    retried: List[str]
    reranked: bool
    top_items: List[Dict[str, Any]]
    system: str
    user: str
    answer: str


class Source(Protocol):
    """자료 소스: 후보 조각을 모아 준다. 지금은 Hearth 색인(graph.HearthParts) — 다른 저장소도 이 모양이면 끼울 수 있다"""
    def count(self) -> int: ...
    def not_ready(self, settings: AppSettings) -> Optional[str]: ...
    def gather(self, text: str, terms: Terms, fetch_k: int, settings: AppSettings) -> Tuple[Candidates, Dict[str, int]]: ...
    def gather_parts(self, subs: List[str], top_k: int, fetch_k: int, tag_filter: Optional[str],
                     settings: AppSettings) -> List[Dict[str, Any]]: ...
    def library(self, terms: Terms, settings: AppSettings) -> Tuple[Dict[str, Any], Candidates]: ...


class Judge(Protocol):
    """찾는 동안의 판단: 질문 다듬기·나누기·다른 검색어·순위. 지금은 모두 AI를 짧게 한 번 부른다"""
    def rewrite(self, settings: AppSettings, question: str, history: List[Dict[str, str]]) -> Optional[str]: ...
    def plan(self, settings: AppSettings, question: str) -> List[str]: ...
    def alternatives(self, settings: AppSettings, question: str) -> List[str]: ...
    def rerank_on(self, settings: AppSettings) -> bool: ...
    def rerank(self, settings: AppSettings, question: str, pool: List[Dict[str, Any]],
               top_k: int) -> Tuple[Optional[List[Dict[str, Any]]], bool]: ...


@dataclass
class GraphContext:
    """한 번 실행하는 동안 노드가 쓰는 부품. 갈아끼울 때는 여기에 다른 것을 넣는다"""
    settings: AppSettings
    source: Source
    judge: Judge
    chat_model: Callable[..., Any]   # (settings, stop_event) → LangChain BaseChatModel
    fallback: Callable[[str, List[Dict[str, Any]], str], str]   # (질문, 조각, 안내문) → AI가 답하지 못할 때 대신 보일 글
    stop: threading.Event = field(default_factory=threading.Event)
