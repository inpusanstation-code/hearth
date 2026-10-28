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
    """
    FRONTMATTER_PATTERN = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
    WIKILINK_PATTERN = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
    HASHTAG_PATTERN = re.compile(r"(?<!\S)#([a-zA-Z0-9가-힣_\-/]+)")

    def __init__(self, max_chunk_size: int = 800, chunk_overlap: int = 100):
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

        sections = self._split_by_headers(body)
        chunks: List[NoteChunk] = []

        for idx, (header_path, section_text) in enumerate(sections):
            sub_texts = self._split_large_text(section_text)
            for sub_idx, sub_text in enumerate(sub_texts):
                clean_text = sub_text.strip()
                if not clean_text:
                    continue

                chunk_id = f"{file_id}::sec{idx}_part{sub_idx}"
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
