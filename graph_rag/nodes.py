"""그래프의 단계들 — 함수 하나가 노드 하나, 바뀐 값만 돌려준다.

점수·고르기 규칙은 rag_engine의 함수를 그대로 부른다(classic과 같은 결과 — tests/test_graph_parity.py가 견준다).
classic의 retrieve()를 고치면 여기 같은 단계도 고친다.
"""
import llm
import prompts
from langgraph.runtime import Runtime
from rag_engine import (_MULTI_HINT, _kw_bonus, _llm_notice, _pick_diverse, _query_terms, _trim_history, _weak,
                        provider_label, score_candidates)

from .lc import to_messages
from .state import GraphContext, RagState

Ctx = Runtime[GraphContext]


def _say(runtime: Ctx, text: str) -> None:
    """오래 걸리는 단계를 화면에 알린다"""
    runtime.stream_writer({"type": "status", "text": text})


def guard(state: RagState, runtime: Ctx) -> dict:
    """찾을 수 있는 상태인가(모델 받음·색인 맞음·노트 있음) — 아니면 안내문을 answer로"""
    settings = runtime.context.settings
    out = {"sources": [], "provider": provider_label(settings), "llm_error": False}
    problem = runtime.context.source.not_ready(settings)
    return {**out, "answer": problem} if problem else out


def rewrite(state: RagState, runtime: Ctx) -> dict:
    """이어 묻는 질문("그건 왜?")을 앞 대화를 넣은 온전한 질문으로"""
    settings = runtime.context.settings
    if not (state.get("history") and settings.query_rewrite):
        return {}
    _say(runtime, "이어지는 질문을 다듬는 중…")
    better = runtime.context.judge.rewrite(settings, state["question"], state["history"])
    if not better or better == state["question"]:
        return {}
    return {"question": better, "search_query": better}


def gather(state: RagState, runtime: Ctx) -> dict:
    """후보 조각 모으기(벡터 + 폴더·파일 이름 + 키워드)"""
    ctx, top_k = runtime.context, state["top_k"]
    fetch_k = min(max(top_k * 4, 16) if state.get("tag_filter") else max(top_k * 3, 12), ctx.source.count())
    terms = _query_terms(state["question"])
    try:
        candidates, kw_rank = ctx.source.gather(state["question"], terms, fetch_k, ctx.settings)
    except Exception as e:
        return {"answer": f"⚠️ 벡터 검색 중 오류가 발생했습니다: `{e}`\n\n임베딩 모델을 바꿨다면 **볼트 전체 재색인**을 눌러 주세요.",
                "llm_error": True}
    return {"terms": terms, "fetch_k": fetch_k, "candidates": candidates, "kw_rank": kw_rank}


def library(state: RagState, runtime: Ctx) -> dict:
    """질문에 라이브러리 이름이 나오면 그것을 가져다 쓰는 코드 파일마다 사용 부분을 고루 더한다"""
    ctx = runtime.context
    smart = state["mode"] == "rag" and ctx.settings.smart_search
    lib, extra = ctx.source.library(state["terms"], ctx.settings)
    if not extra:
        return {"smart": smart, "note": ""}
    term, n_all = lib["term"], len(lib["files"])
    n_shown = len({it["meta"].get("rel_path") for it in extra.values()})
    return {
        "smart": False,   # 파일별로 정리하는 질문 — 나누거나 줄이지 않는다
        "candidates": {**state["candidates"], **{cid: it for cid, it in extra.items() if cid not in state["candidates"]}},
        "top_k": max(state["top_k"], min(24, n_shown * 2)),
        "terms": state["terms"] + [{term}],
        "search_query": (state.get("search_query") or state["question"]) + f" — '{term}'을(를) 쓰는 파일 {n_all}개에서",
        "note": (f"질문에 나온 '{term}'을(를) 가져다 쓰는 코드 파일 {n_all}개 중 {n_shown}개의 사용 부분입니다(파일마다 최대 2조각). "
                 "파일별로 무엇을 위해 어떻게 쓰는지 정리하고, 공통된 쓰임새가 있으면 묶어 설명하세요."),
    }


def plan(state: RagState, runtime: Ctx) -> dict:
    """비교·종합 질문을 작은 질문 2~4개로. 나눌 필요가 없으면 빈 목록"""
    _say(runtime, "여러 가지를 묻는 질문인지 살펴보는 중…")
    subs = runtime.context.judge.plan(runtime.context.settings, state["question"])
    return {"sub_queries": subs} if subs else {}


def split_search(state: RagState, runtime: Ctx) -> dict:
    """작은 질문마다 따로 찾아 번갈아 섞는다. 하나도 못 찾으면 나누지 않은 길(score)로 돌아간다"""
    ctx, subs = runtime.context, state["sub_queries"]
    _say(runtime, "질문을 나눠 찾는 중: " + " · ".join(subs))
    items = ctx.source.gather_parts(subs, state["top_k"], state["fetch_k"], state.get("tag_filter"), ctx.settings)
    if not items:
        return {"sub_queries": []}
    return {
        "top_items": items,
        "search_query": "나눠 찾음: " + " · ".join(subs),
        "note": ("질문을 아래 작은 질문들로 나눠 자료를 찾았습니다: " + " / ".join(f"{i}) {q}" for i, q in enumerate(subs, 1))
                 + ". 작은 질문마다 자료에 근거해 답한 뒤, 질문이 요구하는 비교·종합을 하세요. 자료가 없는 부분은 없다고 밝히세요."),
    }


def score(state: RagState, runtime: Ctx) -> dict:
    """후보에 하이브리드 점수 + 키워드 순위 가산"""
    ctx = runtime.context
    return {
        "scored": _kw_bonus(score_candidates(state["question"], state["candidates"], state.get("tag_filter"), state["terms"]),
                            state["kw_rank"]),
        "use_rerank": state["mode"] == "rag" and not state["note"] and ctx.judge.rerank_on(ctx.settings),
    }


def rerank(state: RagState, runtime: Ctx) -> dict:
    """AI가 쓸모 있는 조각을 고르고, 답하기에 모자란지도 판단한다"""
    ctx, top_k = runtime.context, state["top_k"]
    _say(runtime, "AI가 찾은 조각 중 쓸모 있는 것을 고르는 중…")
    pool = _pick_diverse(state["scored"], max(top_k * 3, 12), state["terms"])
    items, judged_empty = ctx.judge.rerank(ctx.settings, state["question"], pool, top_k)
    out = {"judged_empty": judged_empty}
    return {**out, "top_items": items, "reranked": True} if items else out


def retry(state: RagState, runtime: Ctx) -> dict:
    """찾은 게 약하면 다른 검색어로 한 번 더. rerank로 돌아가지 않는다(classic과 같음 — 생각하는 모델에서 8초 남짓)"""
    ctx, question = runtime.context, state["question"]
    _say(runtime, "찾은 자료가 부족해 다르게 바꿔 찾는 중…")
    alts = ctx.judge.alternatives(ctx.settings, question)
    if not alts:
        return {}
    candidates, kw_rank, terms = dict(state["candidates"]), dict(state["kw_rank"]), list(state["terms"])
    for alt in alts:
        alt_terms = _query_terms(alt)
        terms += alt_terms
        try:
            more, more_rank = ctx.source.gather(alt, alt_terms, state["fetch_k"], ctx.settings)
        except Exception:
            continue
        for cid, it in more.items():
            if cid not in candidates or it["vec_sim"] > candidates[cid]["vec_sim"]:
                candidates[cid] = it
        for cid, r in more_rank.items():
            kw_rank[cid] = min(kw_rank.get(cid, r), r)
    scored = _kw_bonus(score_candidates(question + " " + " ".join(alts), candidates, state.get("tag_filter"), terms), kw_rank)
    # 앞에서 AI가 고른 조각은 맨 앞에 두고, 나머지는 다시 찾은 순위로
    top_k, keep = max(1, state["top_k"]), state.get("top_items") or []
    kept = {it["source"]["chunk_id"] for it in keep}
    items = (keep + [it for it in _pick_diverse(scored, top_k * 2, terms) if it["source"]["chunk_id"] not in kept])[:top_k]
    out = {"candidates": candidates, "kw_rank": kw_rank, "terms": terms, "scored": scored, "retried": alts,
           "search_query": (state.get("search_query") or question) + " → 다시 찾음: " + " · ".join(alts)}
    return {**out, "top_items": items, "reranked": True} if items else out


def finalize(state: RagState, runtime: Ctx) -> dict:
    """출처를 정하고, 찾기 모드면 결과 글을, 묻기 모드면 답 프롬프트를 만든다"""
    settings = runtime.context.settings
    items = state.get("top_items") or _pick_diverse(state["scored"], max(1, state["top_k"]), state["terms"])
    sources = [it["source"] for it in items]
    if not sources:
        tag = (state.get("tag_filter") or "").strip().lstrip("#").lower()
        return {"answer": f"선택한 태그(`#{tag}`) 또는 조건에 일치하는 노트 조각을 찾지 못했습니다."}
    if state["mode"] == "search":
        return {"sources": sources, "answer": _search_summary(state["question"], sources), "provider": "벡터 + 키워드 검색"}
    # 로컬 모델(Ollama·내부망)은 문맥이 작다 → 조각마다 길이를 줄여 보낸다
    per_chunk = 1800 if llm.is_local(settings.llm_config()) else 6000
    context_text = "\n\n---\n\n".join((it["doc"] or "")[:per_chunk] for it in items)
    return {"sources": sources, "top_items": items, "system": prompts.rag_system(settings.system_prompt),
            "user": prompts.rag_user(context_text, state["asked"], state["note"])}


def _search_summary(question: str, sources: list) -> str:
    lines = [f"### 🔍 하이브리드 검색 결과 (`{question}`)\n"
             f"볼트에서 관련도가 높은 노트 조각 **{len(sources)}개**를 찾았습니다.\n"]
    for i, src in enumerate(sources, 1):
        tags = " ".join(f"`#{t.strip()}`" for t in src["tags"].split(",") if t.strip()) if src["tags"] else ""
        badge = f" · {tags}" if src["tags"] else ""
        lines.append(f"#### {i}. [[{src['title']}]] — *{src['header_path']}* (`{src['score']}%` · {src['match_type']}){badge}\n"
                     f"> {src['snippet']}\n")
    return "\n".join(lines)


def meta_event(state: RagState) -> dict:
    return {"type": "meta", "sources": state["sources"], "provider": state["provider"], "mode": state["mode"],
            "search_query": state.get("search_query", ""), "reranked": state.get("reranked", False)}


def generate(state: RagState, runtime: Ctx) -> dict:
    """답 쓰기: 출처(meta)를 먼저 보내고 답을 받는 대로 흘린다. AI가 첫 글자도 못 보내면 노트 원문 요약으로 대신한다"""
    ctx, send = runtime.context, runtime.stream_writer
    send(meta_event(state))
    parts, error = [], None
    try:
        model = ctx.chat_model(ctx.settings, ctx.stop)
        for chunk in model.stream(to_messages(state["system"], state["user"], _trim_history(state.get("history")))):
            if chunk.text:
                parts.append(str(chunk.text))
                send({"type": "chunk", "text": parts[-1]})
        if not parts and not ctx.stop.is_set():
            error = llm.LLMError("AI가 빈 답을 보냈습니다. 다른 모델로 바꿔 보세요.")
    except Exception as e:   # 예상 못 한 오류(연결 끊김 등)도 화면이 기다리지 않게 끝을 알린다
        error = e
    if error is None:
        text = "".join(parts)
        send({"type": "done", "llm_error": False, "answer": text, "stopped": ctx.stop.is_set()})
        return {"answer": text}
    if parts:
        note = f"\n\n> ⚠️ 답변을 받는 중에 끊겼습니다: {error}"
        text = "".join(parts) + note
        send({"type": "chunk", "text": note})
        send({"type": "done", "llm_error": True, "answer": text, "cut": True})
        return {"answer": text, "llm_error": True}
    text = ctx.fallback(state["asked"], state["top_items"], _llm_notice(ctx.settings, error))
    provider = f"{state['provider']} (노트 요약으로 대신함)"
    send({"type": "replace", "text": text})
    send({"type": "done", "llm_error": True, "answer": text, "provider": provider})
    return {"answer": text, "llm_error": True, "provider": provider}


# ---------- 갈림길 ----------
def after_check(next_node: str):
    """answer가 이미 있으면(안내문·오류) 거기서 끝"""
    return lambda state: "end" if state.get("answer") else next_node


def after_library(state: RagState) -> str:
    return "plan" if state["smart"] and _MULTI_HINT.search(state["question"]) else "score"


def after_plan(state: RagState) -> str:
    return "split_search" if state.get("sub_queries") else "score"


def after_split(state: RagState) -> str:
    return "finalize" if state.get("top_items") else "score"


def after_rerank(state: RagState) -> str:
    return "retry" if state["smart"] and _weak(state["scored"], state.get("judged_empty", False)) else "finalize"


def after_score(state: RagState) -> str:
    return "rerank" if state["use_rerank"] else after_rerank(state)


def after_finalize(state: RagState) -> str:
    return "end" if state.get("answer") or not state["answer_wanted"] else "generate"
