"""LangGraph 판 찾기·답하기 — 설정 engine="graph"일 때만 불린다(기본은 classic = rag_engine.HybridRAGEngine).

    state.py  그래프가 들고 다니는 값(RagState)과 갈아끼우는 부품의 모양(Source·Judge·GraphContext)
    nodes.py  단계 하나 = 함수 하나
    graph.py  단계를 잇는 길 + 바깥에서 부르는 retrieve·query·stream
    lc.py     Hearth의 AI 연결(llm.py)을 LangChain 채팅 모델로

패키지: uv sync --extra graph
"""
import os

# LangSmith 추적은 끈다: 이 PC에 LANGSMITH_TRACING=true가 있으면 질문·노트 조각이 통째로 바깥 서버로 올라간다.
# langchain이 읽기 전에(값을 기억한다) 정해야 해서 아래 import보다 먼저.
for _name in ("LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING_V2", "LANGSMITH_TRACING", "LANGCHAIN_TRACING"):
    os.environ[_name] = "false"

from .graph import build_graph, query, retrieve, stream  # noqa: E402

__all__ = ["build_graph", "query", "retrieve", "stream"]
