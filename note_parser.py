import re
from pathlib import Path
import yaml
from dataclasses import dataclass
from typing import List, Dict, Any, Optional

from document_extractor import code_language, is_code_document

# ---------- 코드 파일: 가져온 라이브러리(import) · 함수·클래스 위치 ----------
_IMPORT_RES = {
    "python": [r"^\s*import\s+([\w\.]+(?:\s*,\s*[\w\.]+)*)", r"^\s*from\s+([\w\.]+)\s+import\b"],
    "js": [r"\bimport\s+(?:[^'\"]*?\s+from\s+)?['\"]([^'\"]+)['\"]", r"\brequire\(\s*['\"]([^'\"]+)['\"]\s*\)",
           r"\bimport\(\s*['\"]([^'\"]+)['\"]\s*\)"],
    "jvm": [r"^\s*import\s+(?:static\s+)?([\w\.\*]+)"],
    "c": [r"^\s*#\s*include\s*[<\"]([^>\"]+)[>\"]"],
    "go": [r"^\s*import\s+(?:\w+\s+)?\"([^\"]+)\"", r"^\s+(?:\w+\s+)?\"([^\"]+)\"\s*$"],
    "rust": [r"^\s*(?:pub\s+)?use\s+([\w:]+)", r"^\s*extern\s+crate\s+(\w+)"],
    "csharp": [r"^\s*using\s+(?:static\s+)?([\w\.]+)\s*;"],
    "php": [r"^\s*use\s+([\w\\\\]+)", r"\b(?:require|include)(?:_once)?\s*\(?\s*['\"]([^'\"]+)['\"]"],
    "ruby": [r"^\s*require(?:_relative)?\s+['\"]([^'\"]+)['\"]"],
}
_IMPORT_GROUP = {"python": "python", "javascript": "js", "typescript": "js", "vue": "js", "svelte": "js",
                 "java": "jvm", "kotlin": "jvm", "scala": "jvm", "groovy": "jvm", "c": "c", "cpp": "c", "objectivec": "c",
                 "go": "go", "rust": "rust", "csharp": "csharp", "php": "php", "ruby": "ruby"}
# 함수·클래스 정의 줄(대부분의 언어) / C·자바식 메서드 머리
_DEF_LINE = re.compile(r"^(\s*)(?:export\s+)?(?:default\s+)?(?:(?:public|private|protected|internal|static|final|abstract|async|override|"
                       r"virtual|inline|sealed|open|suspend|pub(?:\(crate\))?)\s+)*(def|class|function|func|fun|fn|interface|struct|enum|"
                       r"trait|impl|module|object|namespace|record)\s+([A-Za-z_$][\w$]*)")
_CLIKE_METHOD = re.compile(r"^(\s*)[\w:<>\[\],\*&\s]*?[\w>\]\*&]\s+\**([A-Za-z_]\w*)\s*\([^;{}]*\)\s*(?:const\s*)?(?:->\s*[\w:<>\s]+)?\{?\s*$")
_NOT_DEF = {"if", "for", "while", "switch", "return", "catch", "else", "do", "sizeof", "new", "elif", "with", "foreach"}
# 함수를 낱말(fun·func·fn·def)로 여는 언어는 C식 메서드 짐작을 하지 않는다(코틀린 'JSONObject()' 같은 줄을 메서드로 봤다) — 휴대폰 화면 chunkCode와 같게
_NO_CLIKE = {"python", "yaml", "json", "ini", "toml", "xml", "sql", "kotlin", "swift", "go", "rust", "scala", "ruby"}
# 코드 조각 나누기를 바꾼 판(2: 코틀린 fun·C식 짐작 끔, 2026-12-04) — 전체 재색인 대신 이 형식의 파일만 다시 색인(server._migrate_code_chunks)
CODE_CHUNK_REV = 2
CODE_CHUNK_EXTS = (".kt", ".kts", ".swift", ".go", ".rs", ".scala", ".rb")


def extract_imports(lang: str, text: str) -> List[str]:
    """그 파일이 가져다 쓰는 라이브러리·모듈 이름들(앞쪽 400줄만 본다 — 가져오기는 대개 위에 있다)"""
    group = _IMPORT_GROUP.get(lang)
    if not group:
        return []
    head = "\n".join(text.splitlines()[:400])
    found: List[str] = []
    for pat in _IMPORT_RES[group]:
        for m in re.finditer(pat, head, re.MULTILINE):
            for name in re.split(r"\s*,\s*", m.group(1)):
                name = name.strip().strip(";")
                if name and name not in found and len(name) < 120:
                    found.append(name)
    return found[:80]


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
    CHUNKER_VERSION = 4   # 바꾸면 rag_engine.embed_signature가 달라져 전체 재색인 (3: 코드 파일 함수 단위·가져온 라이브러리, 4: 긴 문서 한도 없앰 — 글이 같은 조각은 임베딩 캐시로)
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
        if is_code_document(file_name):
            # 코드: '#include'·'# 주석'을 태그로, 머리말로 읽지 않는다. 태그 = 언어, 가져온 라이브러리는 따로
            lang = code_language(file_name)
            return {
                "title": file_name,
                "tags": [lang] if lang else [],
                "wikilinks": [],
                "frontmatter": {},
                "imports": extract_imports(lang, raw_content),
                "language": lang,
                "body_preview": re.sub(r"\s+", " ", raw_content[:600]).strip()[:180],
            }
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
        return self.parse_many([dict(file_id=file_id, file_name=file_name, raw_content=raw_content,
                                     source_provider=source_provider, rel_path=rel_path)])[0]

    def parse_many(self, docs: List[Dict[str, Any]]) -> List[List[NoteChunk]]:
        """여러 문서(색인 묶음)를 한꺼번에 나눈다 — 결과는 문서마다 parse_markdown과 같다.
        토큰 재기를 단계마다 묶음 전체로 모은다(조각 머리 → 구역의 문단·문장 → 합치기 전 조각): 문서마다 재면
        토크나이저를 작은 묶음으로 수천 번 불러 한 번에 드는 몫이 컸다(글 하나에 1개씩 459µs, 큰 묶음 약 60µs)"""
        out: List[Optional[List[NoteChunk]]] = [None] * len(docs)
        todo = []   # (자리, 문서, info, 머리말 뺀 글, 기본 메타, 태그, 조각 머리)
        for k, d in enumerate(docs):
            file_id, file_name, raw_content = d["file_id"], d["file_name"], d["raw_content"]
            rel_path = d.get("rel_path") or ""
            info = self.extract_note_metadata(file_name, raw_content)
            _, body = self._extract_frontmatter(raw_content)
            all_tags = info["tags"]
            base_metadata = {
                "file_id": file_id,
                "file_name": file_name,
                "rel_path": rel_path or file_name,
                "source": d.get("source_provider") or "local_vault",
                "tags": ", ".join(all_tags),
                "wikilinks": ", ".join(info["wikilinks"]),
                "title": info["title"],
            }
            if info.get("language") or is_code_document(file_name):
                out[k] = self._parse_code(file_id, rel_path or file_name, raw_content, base_metadata, info)
                continue
            # 이 문서의 조각 머리([태그]·[문서|섹션]) 몫을 뺀 본문 토큰 예산 — 제목이 긴 문서는 머리만 수십 토큰이다
            head = (f"passage: [태그: {', '.join(all_tags)}]\n" if all_tags else "passage: ") + f"[문서: {info['title']} | 섹션: 페이지 999–999 · 본문]\n"
            if self.PAGE_HEADING.search(body):
                text, pages = self._flow_pdf_pages(body)
                sections = [(None, text, pages)]
            else:
                sections = [(hp, st, None) for hp, st in self._split_by_headers(body)]
            todo.append((k, d, info, body, base_metadata, all_tags, head, sections))

        # ① 조각 머리 → 문서마다 예산, 모든 구역의 문단 + 예산을 넘는 문단의 문장을 한 번에
        self._prefetch_costs([t[6] for t in todo])
        budgets = [max(self.MIN_BUDGET, self.MODEL_TOKENS - 18 - self._cost(t[6])) for t in todo]
        self._prefetch_sections([(st, bud) for t, bud in zip(todo, budgets) for _, st, _ in t[7]])
        # ② 문서마다 조각 구간(예산은 문서마다 다르다)
        staged = []
        for k, d, info, body, base_metadata, all_tags, head, sections in todo:
            self._budget = max(self.MIN_BUDGET, self.MODEL_TOKENS - 18 - self._cost(head))   # 18: 단위를 이을 때 줄바꿈 등이 더하는 토큰 여유
            pieces: List[tuple] = []   # (머리 경로, 글)
            for hp, st, pages in sections:
                for start, end, est, n in self._chunk_spans(st):
                    pieces.append(((self._page_label(pages, start, end) if pages is not None else hp), st[start:end], est, n))
            staged.append((k, d, info, base_metadata, all_tags, self._budget, pieces))
        # ③ 짧은 조각 합치기 전: 짧을 수 있는 조각(어림이 MIN_TOKENS 가까이)과 그 앞뒤 조각만 한 번에 잰다 —
        # 예전엔 모든 조각을 다시 쟀다(글 전체를 한 번 더 토큰으로). 나머지는 어림만으로 '짧지 않음'이 확실하다(_maybe_small)
        need = []
        for x in staged:
            ps = x[6]
            for i, pc in enumerate(ps):
                if self._maybe_small(pc):
                    need += [q[1].strip() for q in ps[max(0, i - 1):i + 2]]
        self._prefetch_costs(need)
        for k, d, info, base_metadata, all_tags, budget, pieces in staged:
            self._budget = budget
            out[k] = self._build_chunks(d["file_id"], d["raw_content"], base_metadata, all_tags, self._merge_small(pieces))
        return out  # type: ignore[return-value]

    def _prefetch_sections(self, items: List[tuple]) -> None:
        """[(구역 글, 그 문서의 예산)] — 문단을 모두, 예산을 넘는 문단은 문장까지 한 번에 잰다(_units가 차례로 쓸 것)"""
        paras = [(t, a, b, bud) for t, bud in items if t for a, b in self._paragraphs(t)]
        self._prefetch_costs([t[a:b] for t, a, b, _ in paras])
        memo = NoteParser._cost_memo
        self._prefetch_costs([t[sa:sb] for t, a, b, bud in paras if memo.get(t[a:b], 0) > bud
                              for sa, sb in self._sentences(t, a, b)])

    def _build_chunks(self, file_id: str, raw_content: str, base_metadata: Dict[str, Any], all_tags: List[str],
                      pieces: List[tuple]) -> List[NoteChunk]:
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

    # ---------- 코드 조각 ----------
    def _code_head(self, rel_path: str, lang: str, imports: List[str], where: str) -> str:
        head = f"[코드: {rel_path} · {lang}]\n"
        if imports:
            shown = ", ".join(imports[:12]) + (" …" if len(imports) > 12 else "")
            head += f"[가져온 것: {shown}]\n"
        return head + f"[위치: {where}]\n"

    def _parse_code(self, file_id: str, rel_path: str, text: str, base: Dict[str, Any], info: Dict[str, Any]) -> List[NoteChunk]:
        """함수·클래스 경계를 따라 토큰 예산 안쪽으로. 조각마다 [코드: 경로 · 언어][가져온 것][위치: class A > def b]"""
        lang = info.get("language", "")
        imports = info.get("imports", [])
        self._budget = max(self.MIN_BUDGET, self.MODEL_TOKENS - 18 - self._cost("passage: " + self._code_head(rel_path, lang, imports, "class SomeLongName > def some_method_name")))
        lines = text.splitlines()
        # 줄마다 그 줄에서 열린 정의 경로(들여쓰기로 겹침을 따진다)
        stack: List[tuple] = []   # (들여쓰기, 이름)
        def_at: Dict[int, str] = {}
        path_at: List[str] = []
        for i, ln in enumerate(lines):
            m = _DEF_LINE.match(ln)
            name = None
            if m:
                ind, kind, nm = len(m.group(1).expandtabs(4)), m.group(2), m.group(3)
                name = f"{kind} {nm}"
            else:
                m2 = _CLIKE_METHOD.match(ln) if lang not in _NO_CLIKE else None
                if m2 and m2.group(2) not in _NOT_DEF:
                    ind, name = len(m2.group(1).expandtabs(4)), m2.group(2) + "()"
            if name:
                while stack and stack[-1][0] >= ind:
                    stack.pop()
                stack.append((ind, name))
                def_at[i] = " > ".join(n for _, n in stack)
            path_at.append(" > ".join(n for _, n in stack) if stack else "")
        # 단위: 빈 줄로 나뉜 덩어리, 정의 줄에서도 새로 시작
        units, cur = [], None
        for i, ln in enumerate(lines):
            if not ln.strip():
                if cur:
                    units.append(cur)
                    cur = None
                continue
            if cur and i in def_at:
                units.append(cur)
                cur = None
            if cur is None:
                cur = [i, i]
            cur[1] = i
        if cur:
            units.append(cur)
        cost = lambda a, b: self._cost("\n".join(lines[a:b + 1]))
        self._prefetch_costs(["\n".join(lines[a:b + 1]) for a, b in units])
        long_units = [(a, b) for a, b in units if cost(a, b) > self._budget]
        if long_units:
            self._prefetch_costs([lines[i] for a, b in long_units for i in range(a, b + 1)])
        sized = []
        for a, b in units:
            c = cost(a, b)
            if c <= self._budget:
                sized.append((a, b, c))
                continue
            start = a   # 너무 긴 덩어리는 줄 단위로 예산만큼
            while start <= b:
                end, acc = start, 0
                while end <= b:
                    lc = self._cost(lines[end]) + 1
                    if acc and acc + lc > self._budget:
                        break
                    acc += lc
                    end += 1
                sized.append((start, end - 1, acc))
                start = end
        # 묶기: 예산 안에서, 반쯤 찼으면 새 정의에서 끊는다(조각이 함수 단위로 맞게)
        pieces, cur = [], None
        for a, b, c in sized:
            if cur is None:
                cur = [a, b, c]
            elif cur[2] + c <= self._budget and not (a in def_at and cur[2] >= self._budget * 0.45):
                cur[1], cur[2] = b, cur[2] + c
            else:
                pieces.append(tuple(cur))
                cur = [a, b, c]
        if cur:
            pieces.append(tuple(cur))

        chunks: List[NoteChunk] = []
        imports_str = ", ".join(imports)[:1000]
        for idx, (a, b, _) in enumerate(pieces):
            body = "\n".join(lines[a:b + 1]).strip("\n")
            if not body.strip():
                continue
            inner = [def_at[i] for i in range(a, b + 1) if i in def_at]
            where = path_at[a] or (inner[0] if inner else "파일 앞부분")
            if len(inner) > 1:
                where += " · " + ", ".join(x.split(" > ")[-1] for x in inner[1:4]) + (" …" if len(inner) > 4 else "")
            where = f"{where} (줄 {a + 1}–{b + 1})"
            meta = dict(base)
            meta.update({"header_path": where, "clean_snippet": body[:240], "imports": imports_str, "language": lang,
                         "line_start": a + 1, "line_end": b + 1})
            chunks.append(NoteChunk(chunk_id=f"{file_id}::c{idx}", text=self._code_head(rel_path, lang, imports, where) + body, metadata=meta))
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
    MIN_BUDGET = 110       # 조각 예산의 가장 작은 값(_budget = max(110, …))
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

    _cost_memo: Dict[str, int] = {}   # 글 → 토큰 수(같은 글을 여러 번 잰다: 짧은 조각 합치기 등)
    _COST_MEMO_MAX = 50_000   # 문단 글을 열쇠로 두므로 너무 크게 두지 않는다(묶음마다 비움 — new_batch)

    def _cost(self, text: str) -> int:
        c = NoteParser._cost_memo.get(text)
        if c is not None:
            return c
        tok = self._tokenizer()
        if tok is not None:
            c = len(tok.encode(text, add_special_tokens=False).ids)
        else:
            # 어림: 한글·영문 글자 0.37, 숫자·기호 0.9 토큰쯤
            letters = len(re.findall(r"[가-힣A-Za-z]", text))
            others = len(re.findall(r"[^\s가-힣A-Za-z]", text))
            c = int(letters * 0.37 + others * 0.9) + 1
        self._remember(text, c)
        return c

    @staticmethod
    def _remember(text: str, c: int) -> None:
        if len(NoteParser._cost_memo) >= NoteParser._COST_MEMO_MAX:
            NoteParser._cost_memo.clear()
        NoteParser._cost_memo[text] = c

    def _prefetch_costs(self, texts: List[str]) -> None:
        """토큰 수를 한꺼번에 잰다(토크나이저의 묶음 처리 — 여러 코어, 부르는 몫이 한 번). 하나씩 재면 문서 하나에 수백 번 불러
        조각 나누기 시간의 99%가 토크나이저였다(글 850만 자 14.2초, 2026-11-20). 결과는 하나씩 잰 것과 같다"""
        tok = self._tokenizer()
        if tok is None:
            return
        memo = NoteParser._cost_memo
        todo = list(dict.fromkeys(t for t in texts if t not in memo))
        if not todo:
            return
        enc = getattr(tok, "encode_batch_fast", None) or tok.encode_batch
        for s in range(0, len(todo), 4096):
            part = todo[s:s + 4096]
            for t, e in zip(part, enc(part, add_special_tokens=False)):
                self._remember(t, len(e.ids))

    def new_batch(self) -> None:
        """색인 묶음을 시작할 때 — 앞 묶음의 토큰 수 기억은 다시 쓸 일이 거의 없다(메모리만)"""
        NoteParser._cost_memo.clear()

    _PARA_CUT = re.compile(r"(?<=\S)\n\s*\n")
    _NONSPACE = re.compile(r"\S")

    def _paragraphs(self, text: str) -> List[tuple]:
        """(시작, 끝) — 빈 줄로 나뉜 문단(앞뒤 공백 뺌). 예전 정규식 \\S(?:.*?\\S)?(?=\\n\\s*\\n|\\s*\\Z)와 결과가 같다
        (무작위 40만 가지로 비교 — 글자 하나짜리 문단이 다음 문단과 붙는 버릇까지): 그 정규식은 글자마다 앞보기를 해 2.4배 느렸다"""
        segs, pos = [], 0
        for m in self._PARA_CUT.finditer(text):
            st = self._NONSPACE.search(text, pos, m.start())
            if st:
                segs.append((st.start(), m.start()))
            pos = m.end()
        st = self._NONSPACE.search(text, pos)
        if st:
            e = len(text.rstrip())
            if e > st.start():
                segs.append((st.start(), e))
        out, i = [], 0
        while i < len(segs):
            a, b = segs[i]
            if b - a == 1 and i + 1 < len(segs):   # 글자 하나짜리 문단은 다음 문단과 하나로(예전 정규식과 같게)
                b = segs[i + 1][1]
                i += 1
            out.append((a, b))
            i += 1
        return out

    def _sentences(self, text: str, s0: int, e0: int) -> List[tuple]:
        """예산을 넘는 문단을 문장 구간으로(끝 문장 포함)"""
        out, pos = [], s0
        for sm in self.SENTENCE_END.finditer(text, s0, e0):
            end = sm.start() if sm.start() > pos else sm.end()
            if end > pos:
                out.append((pos, end))
                pos = sm.end()
        if pos < e0:
            out.append((pos, e0))
        return out

    def _fit_cuts(self, text: str, start: int, end: int, c: int) -> List[tuple]:
        """예산을 넘는 문장(토큰 c개)을 글자 수 비율로 자른 구간들(공백에서 자르려 애쓴다)"""
        step = max(40, int((end - start) * self._budget / c * 0.9))
        out, i = [], start
        while i < end:
            j = min(end, i + step)
            if j < end:
                sp = text.rfind(" ", i + step // 2, j)
                if sp > i:
                    j = sp
            out.append((i, j))
            i = j
        return out

    def _units(self, text: str) -> List[tuple]:
        """(시작, 끝, 토큰 수) — 문단(빈 줄로 나뉨) 단위. 너무 긴 문단은 문장으로, 너무 긴 문장은 잘게 자른다.
        단계마다(문단 → 문장 → 잘게) 토큰 수를 묶어서 먼저 잰다"""
        paras = self._paragraphs(text)
        self._prefetch_costs([text[a:b] for a, b in paras])
        long_paras = [(a, b) for a, b in paras if self._cost(text[a:b]) > self._budget]
        sents = {pb: self._sentences(text, *pb) for pb in long_paras}
        self._prefetch_costs([text[a:b] for ss in sents.values() for a, b in ss])
        cuts = {}
        for ss in sents.values():
            for a, b in ss:
                c = self._cost(text[a:b])
                if c > self._budget:
                    cuts[(a, b)] = self._fit_cuts(text, a, b, c)
        self._prefetch_costs([text[i:j] for cs in cuts.values() for i, j in cs])
        out = []
        for a, b in paras:
            if (a, b) not in sents:
                out.append((a, b, self._cost(text[a:b])))
                continue
            for sa, sb in sents[(a, b)]:
                if (sa, sb) in cuts:
                    out.extend((i, j, self._cost(text[i:j])) for i, j in cuts[(sa, sb)])
                else:
                    out.append((sa, sb, self._cost(text[sa:sb])))
        return [u for u in out if u[1] > u[0]]

    def _fit(self, text: str, start: int, end: int) -> List[tuple]:
        """한 문장이 예산을 넘으면 글자 수 비율로 잘게(공백에서 자르려 애쓴다)"""
        c = self._cost(text[start:end])
        if c <= self._budget:
            return [(start, end, c)]
        cs = self._fit_cuts(text, start, end, c)
        self._prefetch_costs([text[i:j] for i, j in cs])
        return [(i, j, self._cost(text[i:j])) for i, j in cs]

    def _chunk_spans(self, text: str) -> List[tuple]:
        """문단·문장 단위를 토큰 예산 안쪽으로 모은다. 다음 조각은 앞 조각의 마지막 문장(60토큰 이내)부터 — 경계 문맥이 끊기지 않게.
        (시작, 끝, 단위 토큰 합, 단위 수) — 합은 그 조각 토큰 수의 어림(_merge_small이 짧은지 가릴 때)"""
        spans, cur = [], None   # cur = [시작, 끝, 토큰 합, 마지막 단위, 단위 수]
        for u in self._units(text):
            if cur is None:
                cur = [u[0], u[1], u[2], u, 1]
            elif cur[2] + u[2] <= self._budget:
                cur[1], cur[2], cur[3], cur[4] = u[1], cur[2] + u[2], u, cur[4] + 1
            else:
                spans.append((cur[0], cur[1], cur[2], cur[4]))
                last = cur[3]
                if last[2] <= self.OVERLAP_TOKENS and last[2] + u[2] <= self._budget:
                    cur = [last[0], u[1], last[2] + u[2], u, 2]
                else:
                    cur = [u[0], u[1], u[2], u, 1]
        if cur is not None:
            spans.append((cur[0], cur[1], cur[2], cur[4]))
        return spans

    def _maybe_small(self, piece: tuple) -> bool:
        """어림(단위 토큰 합)으로 보아 MIN_TOKENS보다 짧을 수 있나 — 넉넉히(단위마다 3 + 3) 잡는다.
        실제 토큰 수는 단위 합과 같았다(조각 3만 600개 모두 차이 0, 2026-11-20) — 단위 경계의 빈칸이 다르게 묶이는 드문 글이 있어도 이 여유 안"""
        if len(piece) < 4 or piece[2] is None:
            return True
        return piece[2] < self.MIN_TOKENS + 3 * piece[3] + 3

    def _merge_small(self, pieces: List[tuple]) -> List[tuple]:
        """짧은 조각(그림만 있는 쪽·제목뿐인 절 등)은 다음 조각 앞에 붙인다(넘치면 앞 조각에, 마지막이면 앞 조각에).
        pieces = [(머리, 글, 어림, 단위 수)] — 어림으로 짧지 않음이 확실한 조각은 토큰을 세지 않는다(결과는 모두 센 것과 같다)"""
        limit = int(self._budget)
        out, carry = [], None
        join = lambda h1, h2: h1 if h1 == h2 else f"{h1} · {h2}"
        for pc in pieces:
            header, text = pc[0], pc[1]
            text = text.strip()
            if not text:
                continue
            merged = False   # 앞의 짧은 조각을 붙여 글이 바뀌었나(그러면 어림이 맞지 않으니 센다)
            if carry:
                if carry[2] + self._cost(text) <= limit:
                    header, text = join(carry[0], header), carry[1] + "\n\n" + text
                    merged = True
                elif out and self._cost(out[-1][1]) + carry[2] <= limit:
                    h, t = out[-1]
                    out[-1] = (join(h, carry[0]), t + "\n\n" + carry[1])
                else:
                    out.append((carry[0], carry[1]))   # 붙일 데가 없으면 짧은 대로
                carry = None
            if not merged and not self._maybe_small(pc):
                out.append((header, text))   # 어림만으로 짧지 않음이 확실
                continue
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
