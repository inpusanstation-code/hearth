"""에이전트가 쓰는 도구 — 함수 하나가 도구 하나.

읽기 도구는 그대로 실행하고, 쓰는 도구(save_note)는 **제안만** 한다(화면에서 사용자가 눌러야 저장). 지우는 도구는 두지 않는다.
도구를 더하려면 Tool을 만들어 make_agent_context(tools=[…])에 넣는다 — 웹 검색·외부 DB·사내 API도 같은 모양.
"""
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from rag_engine import strip_enriched_prefix

SAVE_DIR = "Hearth 에이전트"   # save_note가 제안하는 노트 자리(기본 볼트)


@dataclass
class ToolResult:
    text: str                                   # AI가 읽는 결과
    brief: str = ""                             # 화면의 '한 일' 한 줄
    sources: List[Dict[str, Any]] = field(default_factory=list)   # 답 아래 출처 카드
    proposal: Optional[Dict[str, str]] = None   # 사용자 확인이 필요한 일(지금은 노트 저장)


@dataclass
class Tool:
    name: str
    about: str                 # AI에게 보이는 설명
    args: str                  # AI에게 보이는 인자 모양
    run: Callable[..., ToolResult]   # (ctx, args) → ToolResult
    doing: Callable[[Dict[str, Any]], str] = lambda a: ""   # 하는 동안 화면에 보일 글


def _s(args: Dict[str, Any], key: str, limit: int = 300) -> str:
    v = args.get(key)
    return str(v).strip()[:limit] if isinstance(v, (str, int, float)) else ""


def _search(ctx, args) -> ToolResult:
    query, tag = _s(args, "query"), _s(args, "tag", 60).lstrip("#")
    if not query:
        return ToolResult("query가 비었습니다.", "검색어 없음")
    res = ctx.engine.retrieve(query, top_k=6, mode="search", tag_filter=tag or None, settings=ctx.settings)
    sources = res.get("sources") or []
    if not sources:
        return ToolResult(f"'{query}'로 찾은 조각이 없습니다. " + (res.get("answer") or "")[:200], f"찾기 “{query}” → 0개")
    bodies = {}
    try:   # 조각 글 전체(출처 카드의 snippet은 260자뿐)
        with ctx.engine._lock:
            got = ctx.engine.collection.get(ids=[s["chunk_id"] for s in sources], include=["documents"])
        bodies = dict(zip(got.get("ids") or [], got.get("documents") or []))
    except Exception:
        pass
    lines = []
    for n, s in enumerate(sources, 1):
        body = strip_enriched_prefix(bodies.get(s["chunk_id"]) or "") or s.get("snippet", "")
        lines.append(f"{n}. 경로: {s['rel_path']} · 위치: {s.get('header_path', '')} · 점수 {s.get('score')}\n{body[:ctx.per_item]}")
    return ToolResult("\n\n".join(lines), f"찾기 “{query}” → {len(sources)}조각", sources)


def _read(ctx, args) -> ToolResult:
    path = _s(args, "path", 400)
    try:
        start = max(0, int(args.get("start") or 0))
    except (TypeError, ValueError):
        start = 0
    if not path:
        return ToolResult("path가 비었습니다.", "경로 없음")
    try:
        d = ctx.vault.get_note_detail(path, ctx.settings)
    except (FileNotFoundError, ValueError) as e:
        return ToolResult(f"문서를 열 수 없습니다: {path} ({e}). 경로는 search·list 결과에 나온 것을 쓰세요.", f"읽기 실패: {path}")
    text = d.get("content") or ""
    part = text[start:start + ctx.read_chars]
    end = start + len(part)
    more = f"\n\n(전체 {len(text):,}자 중 {start:,}–{end:,}자. 이어 읽으려면 start={end})" if end < len(text) else f"\n\n(전체 {len(text):,}자, 끝까지 읽음)"
    src = {"chunk_id": f"read:{d['rel_path']}:{start}", "file_id": d.get("file_id", ""), "file_name": d.get("file_name", ""),
           "rel_path": d["rel_path"], "title": d.get("title") or d.get("file_name", ""), "header_path": f"{start:,}–{end:,}자",
           "tags": ", ".join(d.get("tags") or []), "wikilinks": "", "score": 100.0, "match_type": "읽음",
           "snippet": re.sub(r"\s+", " ", part)[:260]}
    return ToolResult(f"문서: {d['rel_path']}\n{part}{more}", f"읽기 {d['rel_path']} ({start:,}–{end:,}자)", [src])


def _similar(ctx, args) -> ToolResult:
    path = _s(args, "path", 400)
    found = ctx.engine.similar_documents(path, 8) if path else []
    if not found:
        return ToolResult(f"'{path}'와 연관된 문서를 찾지 못했습니다(경로가 틀렸거나 이유를 댈 만한 문서가 없음).", f"연관 문서 {path} → 0개")
    lines = [f"- {r.get('rel_path')} — {r.get('reason', '')}" + (f" (겹치는 말: {', '.join((r.get('shared') or [])[:8])})" if r.get("shared") else "")
             for r in found]
    return ToolResult("\n".join(lines), f"연관 문서 {path} → {len(found)}개")


def _list(ctx, args) -> ToolResult:
    folder, tag, name = _s(args, "folder").strip("/").lower(), _s(args, "tag", 60).lstrip("#").lower(), _s(args, "name").lower()
    notes = ctx.vault.list_local_notes(ctx.settings)
    if not (folder or tag or name):   # 조건 없음 → 볼트 얼개
        folders, tags = {}, {}
        for n in notes:
            top = n["rel_path"].split("/")[0] if "/" in n["rel_path"] else "(맨 위)"
            folders[top] = folders.get(top, 0) + 1
            for t in n.get("tags") or []:
                tags[t] = tags.get(t, 0) + 1
        f = ", ".join(f"{k}({v})" for k, v in sorted(folders.items(), key=lambda x: -x[1])[:40])
        t = ", ".join(f"#{k}({v})" for k, v in sorted(tags.items(), key=lambda x: -x[1])[:40])
        return ToolResult(f"문서 {len(notes):,}개.\n맨 위 폴더: {f}\n많이 쓴 태그: {t}", f"볼트 얼개 → 문서 {len(notes):,}개")
    hit = [n for n in notes
           if (not folder or n["rel_path"].lower().startswith(folder + "/") or f"/{folder}/" in "/" + n["rel_path"].lower())
           and (not tag or tag in [str(x).lower() for x in n.get("tags") or []])
           and (not name or name in n["rel_path"].lower() or name in str(n.get("title", "")).lower())]
    shown = hit[:40]   # 최근 고친 순
    cond = " · ".join(x for x in (folder and f"폴더 {folder}", tag and f"#{tag}", name and f"이름 {name}") if x)
    body = "\n".join(f"- {n['rel_path']}" for n in shown) or "(없음)"
    return ToolResult(f"{cond}: {len(hit):,}개" + (f" (최근 {len(shown)}개만)" if len(hit) > len(shown) else "") + "\n" + body,
                      f"목록 {cond} → {len(hit):,}개")


def _save_note(ctx, args) -> ToolResult:
    title = re.sub(r'[\\/:*?"<>|\s]+', " ", _s(args, "title", 80)).strip(" .") or "에이전트 노트"
    content = args.get("content") if isinstance(args.get("content"), str) else ""
    if len(content.strip()) < 20:
        return ToolResult("content가 너무 짧습니다. 저장할 노트 글 전체(마크다운)를 content에 넣으세요.", "저장 제안 실패(글 없음)")
    return ToolResult("저장 제안을 화면에 올렸습니다. 사용자가 [저장]을 눌러야 실제로 저장됩니다. 이제 done으로 마치세요.",
                      f"노트 저장 제안: {title}", proposal={"file_name": f"{SAVE_DIR}/{title}.md", "content": content})


DEFAULT_TOOLS: List[Tool] = [
    Tool("search", "볼트에서 질문과 가까운 노트 조각을 찾는다(벡터 + 키워드 + 파일 이름). 가장 먼저, 그리고 검색어를 바꿔 여러 번 쓸 수 있다.",
         '{"query": "검색어", "tag": "(선택) 이 태그가 달린 문서만"}', _search, lambda a: f"🔎 찾는 중: {_s(a, 'query', 60)}"),
    Tool("read", "문서 하나를 처음부터(또는 start 글자부터) 읽는다. 조각만으로 모자랄 때.",
         '{"path": "search·list 결과의 경로", "start": 0}', _read, lambda a: f"📖 읽는 중: {_s(a, 'path', 80)}"),
    Tool("similar", "어떤 문서와 내용이 이어지는 다른 문서들(핵심어·태그가 겹치는 것).",
         '{"path": "문서 경로"}', _similar, lambda a: f"🕸️ 연관 문서 찾는 중: {_s(a, 'path', 80)}"),
    Tool("list", "문서 목록. 조건 없이 부르면 볼트 얼개(맨 위 폴더·많이 쓴 태그), 조건을 주면 그 폴더·태그·이름의 문서들.",
         '{"folder": "(선택)", "tag": "(선택)", "name": "(선택) 이름 일부"}', _list, lambda a: "🗂 문서 목록을 보는 중"),
    Tool("save_note", "결과를 새 노트로 남기자고 **제안**한다(사용자가 화면에서 눌러야 저장). 사용자가 노트로 남겨 달라고 했을 때만.",
         '{"title": "노트 제목", "content": "마크다운 글 전체"}', _save_note, lambda a: f"📝 노트를 쓰는 중: {_s(a, 'title', 60)}"),
]
