import re
from pathlib import Path
import yaml
from dataclasses import dataclass
from typing import List, Dict, Any


@dataclass
class NoteChunk:
    chunk_id: str
    text: str
    metadata: Dict[str, Any]


class NoteParser:
    """
    노트(마크다운) 파서 — Obsidian 문법([[위키링크]]·#태그·머리말)을 그대로 읽는다
    - YAML Frontmatter 추출 (tags, aliases, date 등)
    - 본문 내 #태그 및 [[위키링크]] 추출
    - 마크다운 헤더(#, ##, ###) 기준 문맥 보존 분할
    - 조각 나누기(CHUNKER 2, 2026-10-29): 글자 수로 기계적으로 자르지 않고 문단·문장 경계에서,
      600자 안쪽(검색 모델 e5가 읽는 256토큰 ≈ 680자 — 예전 800자 조각은 96%가 뒷부분이 잘려 검색에 안 쓰였다),
      PDF는 페이지 경계를 넘어 문단을 이어 붙이고, 페이지마다 되풀이되는 머리말·쪽 번호를 빼고, 짧은 조각은 이웃과 합친다
    """
    CHUNKER_VERSION = 2   # 바꾸면 rag_engine.embed_signature가 달라져 전체 재색인
    PAGE_HEADING = re.compile(r"^##\s*\[페이지\s*(\d+)\s*/\s*\d+\]\s*$", re.MULTILINE)
    PAGE_NUMBER_LINE = re.compile(r"^\s*(?:[-–—]?\s*\d{1,4}\s*[-–—]?|(?:page|p\.)\s*\d+(?:\s*(?:of|/)\s*\d+)?|\d+\s*/\s*\d+)\s*$", re.IGNORECASE)
    SENTENCE_END = re.compile(r"(?<=[.!?。…])\s+|(?<=[다요죠음함임]\.)\s*")
    MIN_CHUNK = 200
    FRONTMATTER_PATTERN = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
    WIKILINK_PATTERN = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
    HASHTAG_PATTERN = re.compile(r"(?<!\S)#([a-zA-Z0-9가-힣_\-/]+)")

    def __init__(self, max_chunk_size: int = 600, chunk_overlap: int = 150):
        self.max_chunk_size = max_chunk_size
        self.chunk_overlap = chunk_overlap

    def extract_note_metadata(self, file_name: str, raw_content: str) -> Dict[str, Any]:
        raw_content = re.sub(r"[\ud800-\udfff]", "", raw_content or "")
        frontmatter, body = self._extract_frontmatter(raw_content)
        scan_body = body[:50000]
        wikilinks = sorted(list(set(self.WIKILINK_PATTERN.findall(scan_body))))
        inline_tags = list(set(self.HASHTAG_PATTERN.findall(scan_body)))

        fm_tags = frontmatter.get("tags", [])
        if isinstance(fm_tags, str):
            fm_tags = [t.strip().lstrip("#") for t in re.split(r"[,\s]+", fm_tags) if t.strip()]
        elif isinstance(fm_tags, list):
            fm_tags = [str(t).strip().lstrip("#") for t in fm_tags if str(t).strip()]
        else:
            fm_tags = []

        all_tags = sorted(list(set(fm_tags + inline_tags)))
        stem = Path(file_name).stem if "." in file_name else file_name
        title = str(frontmatter.get("title") or stem)

        return {
            "title": title,
            "tags": all_tags,
            "wikilinks": wikilinks,
            "frontmatter": {k: str(v) for k, v in frontmatter.items() if k not in ("tags",)},
            "body_preview": re.sub(r"\s+", " ", re.sub(r"[#*`>\-\[\]]+", " ", body[:1500])).strip()[:180],
        }

    def parse_markdown(
        self,
        file_id: str,
        file_name: str,
        raw_content: str,
        source_provider: str = "local_vault",
        rel_path: str = "",
    ) -> List[NoteChunk]:
        info = self.extract_note_metadata(file_name, raw_content)
        _, body = self._extract_frontmatter(raw_content)
        all_tags = info["tags"]
        wikilinks = info["wikilinks"]

        base_metadata = {
            "file_id": file_id,
            "file_name": file_name,
            "rel_path": rel_path or file_name,
            "source": source_provider,
            "tags": ", ".join(all_tags),
            "wikilinks": ", ".join(wikilinks),
            "title": info["title"],
        }

        # 이 문서의 조각 머리([태그]·[문서|섹션]) 몫을 뺀 본문 토큰 예산 — 제목이 긴 문서는 머리만 수십 토큰이다
        head = (f"passage: [태그: {', '.join(all_tags)}]\n" if all_tags else "passage: ") + f"[문서: {info['title']} | 섹션: 페이지 999–999 · 본문]\n"
        self._budget = max(110, self.MODEL_TOKENS - 18 - self._cost(head))   # 18: 단위를 이을 때 줄바꿈 등이 더하는 토큰 여유
        pieces: List[tuple] = []   # (머리 경로, 글)
        if self.PAGE_HEADING.search(body):
            text, pages = self._flow_pdf_pages(body)
            for start, end in self._chunk_spans(text):
                pieces.append((self._page_label(pages, start, end), text[start:end]))
        else:
            for header_path, section_text in self._split_by_headers(body):
                for start, end in self._chunk_spans(section_text):
                    pieces.append((header_path, section_text[start:end]))
        pieces = self._merge_small(pieces)

        chunks: List[NoteChunk] = []
        for idx, (header_path, piece) in enumerate(pieces):
            clean_text = piece.strip()
            if not clean_text:
                continue
            chunk_id = f"{file_id}::c{idx}"
            meta = dict(base_metadata)
            meta["header_path"] = header_path
            meta["clean_snippet"] = clean_text[:240]
            # 검색 품질 향상을 위해 문서 제목과 헤더 경로를 본문 상단에 컨텍스트로 주입
            enriched_text = f"[문서: {meta['title']} | 섹션: {header_path}]\n{clean_text}"
            if all_tags:
                enriched_text = f"[태그: {', '.join(all_tags)}]\n" + enriched_text
            chunks.append(NoteChunk(chunk_id=chunk_id, text=enriched_text, metadata=meta))

        if not chunks and raw_content.strip():
            chunk_id = f"{file_id}::sec0_part0"
            meta = dict(base_metadata)
            meta["header_path"] = "문서 요약"
            meta["clean_snippet"] = raw_content.strip()[:240]
            enriched_text = f"[문서: {meta['title']}]\n{raw_content.strip()}"
            if all_tags:
                enriched_text = f"[태그: {', '.join(all_tags)}]\n" + enriched_text
            chunks.append(NoteChunk(chunk_id=chunk_id, text=enriched_text, metadata=meta))

        return chunks

    def _extract_frontmatter(self, content: str):
        match = self.FRONTMATTER_PATTERN.match(content)
        if match:
            yaml_text = match.group(1)
            body = content[match.end():]
            try:
                data = yaml.safe_load(yaml_text) or {}
                if isinstance(data, dict):
                    return data, body
            except Exception:
                pass
        return {}, content

    def _split_by_headers(self, body: str):
        lines = body.splitlines()
        current_headers = []
        current_lines = []
        sections = []

        header_regex = re.compile(r"^(#{1,6})\s+(.*)")

        for line in lines:
            m = header_regex.match(line)
            if m:
                if current_lines:
                    header_path = " > ".join(current_headers) if current_headers else "본문"
                    sections.append((header_path, "\n".join(current_lines)))
                    current_lines = []
                level = len(m.group(1))
                title = m.group(2).strip()
                current_headers = current_headers[: level - 1] + [title]
                current_lines.append(line)
            else:
                current_lines.append(line)

        if current_lines:
            header_path = " > ".join(current_headers) if current_headers else "본문"
            sections.append((header_path, "\n".join(current_lines)))

        return sections

    # ---------- 조각 나누기 (CHUNKER 2) ----------
    # 길이는 검색 모델(e5)의 토큰 수로 잰다 — 숫자·기호가 많은 시험지는 같은 600자도 토큰이 훨씬 많다.
    # 조각 앞에 붙는 [태그]·[문서|섹션] 머리 몫(약 30토큰)을 빼고 본문 225토큰 안쪽(모델이 읽는 256토큰 안에 들게)
    MODEL_TOKENS = 256     # embedder.MAX_TOKENS와 같게
    TOKEN_BUDGET = 225     # 문서마다 머리 몫을 빼고 다시 정한다(_budget)
    OVERLAP_TOKENS = 60
    MIN_TOKENS = 70        # 이보다 짧은 조각은 이웃과 합친다
    _tok = None
    _tok_tried = False
    _budget = 225

    @classmethod
    def _tokenizer(cls):
        """한국어 검색 모델의 토크나이저(모델을 받아 둔 경우). 없으면 None → 글자 수로 어림"""
        if not cls._tok_tried:
            cls._tok_tried = True
            try:
                import model_setup
                from tokenizers import Tokenizer
                f = model_setup.model_dir("local_ko") / "tokenizer.json"
                if f.exists():
                    cls._tok = Tokenizer.from_file(str(f))
            except Exception:
                cls._tok = None
        return cls._tok

    def _cost(self, text: str) -> int:
        tok = self._tokenizer()
        if tok is not None:
            return len(tok.encode(text, add_special_tokens=False).ids)
        # 어림: 한글·영문 글자 0.37, 숫자·기호 0.9 토큰쯤
        letters = len(re.findall(r"[가-힣A-Za-z]", text))
        others = len(re.findall(r"[^\s가-힣A-Za-z]", text))
        return int(letters * 0.37 + others * 0.9) + 1

    def _units(self, text: str) -> List[tuple]:
        """(시작, 끝, 토큰 수) — 문단(빈 줄로 나뉨) 단위. 너무 긴 문단은 문장으로, 너무 긴 문장은 잘게 자른다"""
        out = []
        for m in re.finditer(r"\S(?:.*?\S)?(?=\n\s*\n|\s*\Z)", text, re.DOTALL):
            s0, e0 = m.start(), m.end()
            c = self._cost(text[s0:e0])
            if c <= self._budget:
                out.append((s0, e0, c))
                continue
            pos = s0
            for sm in self.SENTENCE_END.finditer(text, s0, e0):
                end = sm.start() if sm.start() > pos else sm.end()
                if end > pos:
                    out.extend(self._fit(text, pos, end))
                    pos = sm.end()
            if pos < e0:
                out.extend(self._fit(text, pos, e0))
        return [u for u in out if u[1] > u[0]]

    def _fit(self, text: str, start: int, end: int) -> List[tuple]:
        """한 문장이 예산을 넘으면 글자 수 비율로 잘게(공백에서 자르려 애쓴다)"""
        c = self._cost(text[start:end])
        if c <= self._budget:
            return [(start, end, c)]
        step = max(40, int((end - start) * self._budget / c * 0.9))
        out, i = [], start
        while i < end:
            j = min(end, i + step)
            if j < end:
                sp = text.rfind(" ", i + step // 2, j)
                if sp > i:
                    j = sp
            out.append((i, j, self._cost(text[i:j])))
            i = j
        return out

    def _chunk_spans(self, text: str) -> List[tuple]:
        """문단·문장 단위를 토큰 예산 안쪽으로 모은다. 다음 조각은 앞 조각의 마지막 문장(60토큰 이내)부터 — 경계 문맥이 끊기지 않게"""
        spans, cur = [], None   # cur = [시작, 끝, 토큰 합, 마지막 단위]
        for u in self._units(text):
            if cur is None:
                cur = [u[0], u[1], u[2], u]
            elif cur[2] + u[2] <= self._budget:
                cur[1], cur[2], cur[3] = u[1], cur[2] + u[2], u
            else:
                spans.append((cur[0], cur[1]))
                last = cur[3]
                if last[2] <= self.OVERLAP_TOKENS and last[2] + u[2] <= self._budget:
                    cur = [last[0], u[1], last[2] + u[2], u]
                else:
                    cur = [u[0], u[1], u[2], u]
        if cur is not None:
            spans.append((cur[0], cur[1]))
        return spans

    def _merge_small(self, pieces: List[tuple]) -> List[tuple]:
        """짧은 조각(그림만 있는 쪽·제목뿐인 절 등)은 다음 조각 앞에 붙인다(넘치면 앞 조각에, 마지막이면 앞 조각에)"""
        limit = int(self._budget)
        out, carry = [], None
        join = lambda h1, h2: h1 if h1 == h2 else f"{h1} · {h2}"
        for header, text in pieces:
            text = text.strip()
            if not text:
                continue
            if carry:
                if carry[2] + self._cost(text) <= limit:
                    header, text = join(carry[0], header), carry[1] + "\n\n" + text
                elif out and self._cost(out[-1][1]) + carry[2] <= limit:
                    h, t = out[-1]
                    out[-1] = (join(h, carry[0]), t + "\n\n" + carry[1])
                else:
                    out.append((carry[0], carry[1]))   # 붙일 데가 없으면 짧은 대로
                carry = None
            c = self._cost(text)
            if c < self.MIN_TOKENS:
                carry = (header, text, c)
                continue
            out.append((header, text))
        if carry:
            if out and self._cost(out[-1][1]) + carry[2] <= limit:
                h, t = out[-1]
                out[-1] = (join(h, carry[0]), t + "\n\n" + carry[1])
            else:
                out.append((carry[0], carry[1]))
        return out

    def _flow_pdf_pages(self, body: str):
        """'## [페이지 n / N]'로 나뉜 PDF 글 → 한 흐름의 글 + [(시작 위치, 쪽)].
        페이지마다 되풀이되는 머리말·꼬리말과 쪽 번호 줄은 빼고, 문장이 안 끝난 채 넘어간 쪽은 문단을 이어 붙인다"""
        marks = list(self.PAGE_HEADING.finditer(body))
        pages = []
        for i, m in enumerate(marks):
            end = marks[i + 1].start() if i + 1 < len(marks) else len(body)
            lines = [ln.rstrip() for ln in body[m.end():end].strip().splitlines()]
            pages.append((int(m.group(1)), lines))
        norm = lambda ln: re.sub(r"\d+", "#", re.sub(r"\s+", " ", ln.strip()))
        edge = {}
        for _, lines in pages:
            nonempty = [ln for ln in lines if ln.strip()]
            for ln in set(nonempty[:2] + nonempty[-2:]):
                edge[norm(ln)] = edge.get(norm(ln), 0) + 1
        repeated = {k for k, c in edge.items() if len(pages) >= 3 and c >= max(3, len(pages) * 0.3) and len(k) <= 120}
        text, offsets = "", []
        for num, lines in pages:
            nonempty_idx = [i for i, ln in enumerate(lines) if ln.strip()]
            edge_idx = set(nonempty_idx[:2] + nonempty_idx[-2:])
            kept = [ln for i, ln in enumerate(lines)
                    if not (i in edge_idx and (norm(ln) in repeated or self.PAGE_NUMBER_LINE.match(ln)))
                    and not re.match(r"^>\s*\*\(참고:", ln)]
            page_text = "\n".join(kept).strip()
            if not page_text:
                continue
            if text:
                # 앞 쪽이 문장 끝으로 안 끝났으면 같은 문단으로 이어 붙인다
                joiner = "\n\n" if re.search(r"[.!?。…:\)\]다요]\s*$", text) else " "
                text += joiner
            offsets.append((len(text), num))
            text += page_text
        return text, offsets

    @staticmethod
    def _page_label(offsets: List[tuple], start: int, end: int) -> str:
        pages = [num for pos, num in offsets if pos < end]
        first = next((num for pos, num in reversed(offsets) if pos <= start), pages[0] if pages else 1)
        last = pages[-1] if pages else first
        return f"페이지 {first}" if first == last else f"페이지 {first}–{last}"

    def _split_large_text(self, text: str) -> List[str]:
        if len(text) <= self.max_chunk_size:
            return [text]
        results = []
        start = 0
        while start < len(text):
            end = start + self.max_chunk_size
            results.append(text[start:end])
            start = end - self.chunk_overlap
            if start < 0:
                start = 0
        return results
