import collections
import json
import os
import stat as stat_mod
import io
import re
import threading
import time
from pathlib import Path
from typing import List, Dict, Any, Optional
from dataclasses import dataclass
from datetime import datetime

from config import BASE_DIR, DATA_DIR, LOGS_DIR, VAULT_CACHE_DIR, SYNC_STATE_FILE, load_settings, get_active_local_vault_dir, AppSettings
from extract_worker import CHEAP as CHEAP_EXTS, ExtractWorker

PF_MAX = 6   # 미리 읽기 프로세스 최대 수(하나에 100~200MB — 메모리에 맞춰 더 줄인다: _total_ram_gb)
STATE_SAVE_SEC = 5   # 색인하는 동안 색인 기록(sync_state.json)을 쓰는 간격(초)
SCAN_REUSE_SEC = 20   # 색인 묶음 사이 볼트 훑기 결과를 다시 쓰는 최소 시간(초, 훑기가 오래 걸리면 그 10배 — _reuse_sec) — 그사이 바뀐·새 파일은 다음 훑기에서
from note_parser import NoteParser
from document_extractor import (
    SUPPORTED_DOCUMENT_EXTENSIONS,
    configure_extraction_cache,
    is_code_document,
    get_document_format_label,
    has_cached_document_content,
    is_editable_text_document,
    is_supported_document,
    peek_cached_document_content,
    read_document_content,
)


IGNORED_DIRS = {".obsidian", ".git", ".trash", ".venv", "venv", "node_modules", "__pycache__",
                # 코드 폴더의 의존성·빌드 결과물(색인해 봐야 남의 코드·생성물이라 답을 흐린다)
                "site-packages", "dist", "build", "out", "target", ".next", ".nuxt", ".gradle", ".idea", ".vs",
                ".mypy_cache", ".pytest_cache", ".tox", "bower_components", "vendor", "Pods", "DerivedData"}
# 잠금 파일·압축(minified) 파일 — 크고 쓸모없다
IGNORED_FILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "Pipfile.lock", "Cargo.lock",
                 "uv.lock", "composer.lock", "Gemfile.lock", "go.sum"}
SOURCE_MARK = "@"   # 추가 자료 소스의 문서 경로는 '@이름/…' — 기본 볼트의 경로(접두사 없음)는 그대로라 예전 색인·대화·링크 기록이 맞는다


def extra_sources(settings: AppSettings) -> List[Dict[str, Any]]:
    """설정의 추가 자료 소스를 정리해 돌려준다: 이름 겹침·빈 값 정리, 켜 둔 것만 enabled=True"""
    out, seen = [], set()
    for raw in (getattr(settings, "extra_sources", None) or []):
        if not isinstance(raw, dict):
            continue
        path = str(raw.get("path") or "").strip()
        if not path:
            continue
        name = re.sub(r'[\\/:*?"<>|]+', " ", str(raw.get("name") or "").strip() or Path(path).name or "자료").strip() or "자료"
        base, i = name, 2
        while name.lower() in seen:
            name, i = f"{base} {i}", i + 1
        seen.add(name.lower())
        out.append({"name": name, "path": path, "enabled": raw.get("enabled", True) is not False})
    return out


def _total_ram_gb() -> float:
    """이 PC의 전체 메모리(GB) — 모르면 0"""
    try:
        if os.name == "nt":
            import ctypes

            class _MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            ms = _MS()
            ms.dwLength = ctypes.sizeof(_MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                return ms.ullTotalPhys / 2 ** 30
            return 0.0
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2 ** 30
    except Exception:
        return 0.0


def _rel_inside(target: Path, root: Path) -> Optional[Path]:
    """target이 root 안(같은 폴더 아님)이면 root 기준 상대 경로, 아니면 None"""
    try:
        rel = Path(target).resolve().relative_to(Path(root).expanduser().resolve())
    except (ValueError, OSError):
        return None
    return rel if rel.parts else None


def _app_inside(root: Path) -> Optional[Path]:
    """훑지 않을 Hearth 자리(root 기준 상대 경로): root가 Hearth 폴더를 품으면 Hearth 폴더 통째로,
    root가 Hearth 폴더 자체면 data 폴더(추출·서식 캐시·대화·색인), 그 밖(기본 볼트 data/vault_cache 등)은 None"""
    return _rel_inside(BASE_DIR, root) or _rel_inside(DATA_DIR, root)


def split_source(rel_path: str):
    """'@이름/폴더/파일' → ('이름', '폴더/파일'), 기본 볼트 경로 → (None, 경로)"""
    rp = (rel_path or "").strip().replace("\\", "/").lstrip("/")
    if rp.startswith(SOURCE_MARK) and "/" in rp:
        name, inner = rp[1:].split("/", 1)
        return name, inner
    return None, rp


def is_read_only_path(rel_path: str) -> bool:
    return split_source(rel_path)[0] is not None


@dataclass
class SyncedFileEvent:
    file_id: str
    file_name: str
    action: str  # 'upsert' 또는 'delete'
    content: str = ""
    provider: str = "local_vault"
    rel_path: str = ""


class CloudSyncManager:
    """
    로컬 볼트 폴더 / Google Drive API / OneDrive (MS Graph Delta API) 동기화 매니저.
    - 사용자가 지정한 로컬 볼트 경로(local_vault_path) 또는 클라우드 드라이브에서 .md 파일을 증분 감지합니다.
    - 마지막 동기화 토큰/타임스탬프를 sync_state.json에 기록합니다.
    """
    def __init__(self):
        configure_extraction_cache(DATA_DIR / "extracted_cache")
        self.parser = NoteParser()
        self.state = self._load_state()
        self.last_error: Optional[str] = None
        self.pending_local_count: int = 0
        self.total_local_count: int = 0
        self._note_meta_cache: Dict[str, Any] = {}
        self._notes_cache = None          # (시각, 볼트·소스, 목록) — 문서 열기·상태 확인마다 600여 개 파일을 다시 훑지 않게(10초)
        self.priority: set = set()        # 사용자가 연 문서 — 색인 대기열 맨 앞으로
        self.current_file = ""            # 지금 색인하려고 읽는 문서(화면 진행 표시)
        self.missing_folders: List[str] = []   # 지금 안 보이는 볼트·자료 소스 폴더
        self.batch = {"n": 0, "read": 0}       # 지금 묶음의 문서 수·글을 다 읽은 수(실시간 진행)
        # 볼트 훑기 결과(시각, 폴더들, [(경로, 앱 경로, file_id, mtime, 크기, 우선순위)]) — 색인은 10개 묶음마다 sync_now를 부르는데
        # 매번 볼트 전체를 훑고(rglob + stat) 있었다: 1만 9천 문서면 묶음 1,900번 × 전체 훑기. 색인이 이어지는 동안 잠깐 다시 쓴다
        self._scan = None
        self._queue = None   # 새로 훑은 뒤의 대기열(정렬된 대기 문서·다음 자리) — _next_from_queue
        # 문서 글 뽑기는 별도 프로세스에서(extract_worker.py): 문서 열기(fg)와 백그라운드 색인(bg)을 나눈다
        self.fg_worker = ExtractWorker("fg", DATA_DIR / "extracted_cache", LOGS_DIR)
        self.bg_worker = ExtractWorker("bg", DATA_DIR / "extracted_cache", LOGS_DIR)
        # 미리 읽기(pf): 여러 프로세스가 **동시에** 글을 뽑아 추출 캐시에 둔다(2026-11-20, 사용자: "병렬로 읽게" — 1만 9천 문서 색인에서
        # 글 뽑기가 한 프로세스씩이라 CPU 28%·GPU는 거의 놀았다). 수 = CPU 코어 절반(최대 PF_MAX). 임베딩과도 겹쳐 돈다.
        cores = os.cpu_count() or 4
        # 코어 절반, 최대 PF_MAX, 메모리 3GB에 하나(8GB → 2, 16GB → 5, 32GB → 6) — 예전엔 최대 4라 12코어 PC에서도 4개였다
        ram = _total_ram_gb()
        self.pf_count = max(1, min(PF_MAX, cores // 2, int(ram // 3) if ram else PF_MAX))
        self.pf_workers = [ExtractWorker(f"pf{i}", DATA_DIR / "extracted_cache", LOGS_DIR) for i in range(self.pf_count)]
        self._pf_queue: "collections.deque[Path]" = collections.deque()
        self._pf_threads: List[threading.Thread] = []
        self._pf_lock = threading.Lock()
        self._pf_todo: set = set()
        self._pf_last = 0.0
        settings = load_settings()
        self._source_roots: Dict[str, Path] = {}
        self.refresh_sources(settings)
        if settings.create_sample_notes:
            self._ensure_sample_notes()

    def _load_state(self) -> Dict[str, Any]:
        if SYNC_STATE_FILE.exists():
            try:
                with open(SYNC_STATE_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {
            "active_local_path": "",
            "local_mtimes": {},
            "gdrive_mtimes": {},
            "gdrive_page_token": None,
            "onedrive_delta_link": None,
            "onedrive_mtimes": {},
            "code_chunk_rev": 2,   # 새 색인 기록은 지금 코드 조각 판으로 만든다(note_parser.CODE_CHUNK_REV)
            "last_sync_time": None,
            "last_error": None,
        }

    def _save_state(self, throttle: bool = False):
        """색인 기록 저장. 색인 묶음마다(throttle) 1만 9천 문서의 수정 시각을 통째로 다시 쓰던 몫이 컸다(6천 문서에 10초) —
        색인 중엔 5초에 한 번만. 그사이 앱이 꺼지면 마지막 몇 초 문서만 다음에 다시 색인한다(임베딩 캐시로 금방).
        들여쓰기 없이, 임시 파일에 쓴 뒤 바꿔 넣는다(쓰다 꺼져도 파일이 깨지지 않게)"""
        self.state["last_sync_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.state["last_error"] = self.last_error
        now = time.time()
        if throttle and now - getattr(self, "_state_saved_at", 0.0) < STATE_SAVE_SEC:
            return
        tmp = SYNC_STATE_FILE.with_name(SYNC_STATE_FILE.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, SYNC_STATE_FILE)
        self._state_saved_at = now

    def _ensure_sample_notes(self):
        """최초 실행 시 시험용 예시 노트를 data/vault_cache에 만든다"""
        sample1 = VAULT_CACHE_DIR / "AI_RAG_아키텍처_설계.md"
        sample2 = VAULT_CACHE_DIR / "Hearth_단축키_및_팁.md"
        sample3 = VAULT_CACHE_DIR / "하이브리드_검색_및_벡터DB_가이드.md"
        # 예전 판의 예시 노트(Obsidian_단축키_및_팁.md)는 새 이름으로 옮기고 예시 노트들의 링크·글도 바꾼다(2026-10-28)
        old2 = VAULT_CACHE_DIR / "Obsidian_단축키_및_팁.md"
        if old2.exists() and not sample2.exists():
            old2.replace(sample2)
            for f in (sample1, sample2, sample3):
                if f.exists():
                    t = f.read_text(encoding="utf-8", errors="ignore")
                    f.write_text(t.replace("Obsidian_단축키_및_팁", "Hearth_단축키_및_팁").replace("Obsidian", "Hearth"), encoding="utf-8")

        if not any(VAULT_CACHE_DIR.glob("*.md")):
            sample1.write_text(
                "---\n"
                "title: 개인용 하이브리드 RAG 아키텍처\n"
                "tags: [AI, RAG, Hearth, Cloud]\n"
                "---\n"
                "# 프로젝트 개요\n"
                "내 컴퓨터가 꺼져 있어도 Google Drive와 OneDrive의 Hearth 노트를 실시간 동기화하여 답변하는 시스템이다.\n\n"
                "## 핵심 구성 요소\n"
                "1. **데스크톱 앱**: `pywebview`와 `FastAPI`를 결합하여 가볍게 구동한다.\n"
                "2. **모바일 확장**: 향후 안드로이드 앱은 동일한 FastAPI 엔드포인트(`/api/chat`)를 호출한다.\n"
                "3. **LLM 라우터**: 로컬 `Ollama` 모델과 클라우드 `OpenAI / Gemini API`를 실시간으로 전환한다.\n\n"
                "관련 노트: [[Hearth_단축키_및_팁]], [[하이브리드_검색_및_벡터DB_가이드]] #아키텍처 #개발노트\n",
                encoding="utf-8",
            )
            sample2.write_text(
                "---\n"
                "title: Hearth 활용 및 제텔카스텐 팁\n"
                "tags: [Hearth, 생산성, 노트정리]\n"
                "---\n"
                "# 제텔카스텐 메모법\n"
                "하나의 노트에는 하나의 아이디어만 기록하고 `[[위키링크]]`를 통해 생각을 연결한다.\n\n"
                "## 자주 쓰는 문법\n"
                "- 내부 링크: `[[AI_RAG_아키텍처_설계]]`, `[[하이브리드_검색_및_벡터DB_가이드]]`\n"
                "- 태그 달기: #지식관리 #제텔카스텐\n"
                "- 메타데이터는 문서 최상단 YAML Frontmatter에 작성한다.\n",
                encoding="utf-8",
            )
        if not sample3.exists() and sample1.exists() and sample2.exists():
            sample3.write_text(
                "---\n"
                "title: 하이브리드 검색 및 벡터 DB 가이드\n"
                "tags: [RAG, ChromaDB, 검색최적화, AI]\n"
                "---\n"
                "# 하이브리드 검색 원리\n"
                "의미 기반의 **벡터 유사도 검색(Semantic Search)**과 정확한 용어를 잡아내는 **키워드 매칭(Lexical Search)**을 결합하여 한국어 고유명사 및 태그 검색 정확도를 높인다.\n\n"
                "## 청킹(Chunking) 전략\n"
                "- 마크다운 헤더(`#`, `##`, `###`) 계층 구조를 보존하여 문맥 손실을 최소화한다.\n"
                "- 문서의 YAML Frontmatter 태그와 `[[AI_RAG_아키텍처_설계]]`, `[[Hearth_단축키_및_팁]]` 같은 위키링크를 메타데이터로 함께 색인한다.\n\n"
                "## LLM 오프라인 폴백\n"
                "- 로컬 Ollama나 Cloud API가 연결되지 않은 상태에서도 검색된 핵심 문단과 출처를 즉시 요약해 보여준다.\n",
                encoding="utf-8",
            )
        # 기존 기본 샘플 노트에 양방향 링크가 누락되어 있으면 보강
        if sample1.exists():
            s1_text = sample1.read_text(encoding="utf-8", errors="ignore")
            if "[[Hearth_단축키_및_팁]]" in s1_text and "[[하이브리드_검색_및_벡터DB_가이드]]" not in s1_text:
                sample1.write_text(
                    s1_text.replace(
                        "[[Hearth_단축키_및_팁]]",
                        "[[Hearth_단축키_및_팁]], [[하이브리드_검색_및_벡터DB_가이드]]",
                    ),
                    encoding="utf-8",
                )
        if sample2.exists():
            s2_text = sample2.read_text(encoding="utf-8", errors="ignore")
            if "[[AI_RAG_아키텍처_설계]]" in s2_text and "[[하이브리드_검색_및_벡터DB_가이드]]" not in s2_text:
                sample2.write_text(
                    s2_text.replace(
                        "`[[AI_RAG_아키텍처_설계]]`",
                        "`[[AI_RAG_아키텍처_설계]]`, `[[하이브리드_검색_및_벡터DB_가이드]]`",
                    ),
                    encoding="utf-8",
                )

    def read_doc(self, path: Path, fg: bool = False) -> str:
        """문서의 글. 가벼운 글 파일·이미 뽑아 둔 문서는 바로, 그 밖(PDF·HWP·DOCX…)은 작업 프로세스에서 뽑는다.
        실패하면(시간 초과 등) 오류 안내 글을 돌려준다 — 같은 문서를 계속 다시 뽑으며 색인이 멈추지 않게"""
        p = Path(path)
        if p.suffix.lower() in CHEAP_EXTS or (is_code_document(p) and p.suffix.lower() != ".ipynb"):
            return read_document_content(p)
        cached = peek_cached_document_content(p)
        if cached is not None:
            return cached
        if not fg and p in self._pf_todo and self._pf_alive():
            # 미리 읽기가 이 문서를 맡았으면(뽑는 중·차례 기다림) 두 번 뽑지 않고 기다린다
            while p in self._pf_todo and self._pf_alive():
                time.sleep(0.05)
            cached = peek_cached_document_content(p)
            if cached is not None:
                return cached
        try:
            return (self.fg_worker if fg else self.bg_worker).extract(p, timeout=120 if fg else 300)
        except Exception as e:
            print(f"[Extract] {p.name}: {e}")
            return f"---\ntitle: \"{p.stem}\"\n---\n\n⚠️ **`{p.name}` 문서에서 글을 뽑지 못했습니다.** {e}\n"

    def _pf_alive(self) -> bool:
        return any(t.is_alive() for t in self._pf_threads)

    def _prefetch(self, paths: List[Path]) -> None:
        """이 문서들의 글을 여러 작업 프로세스가 동시에 뽑아 추출 캐시에 둔다(앞에 준 것부터). 이미 맡은 문서는 다시 넣지 않는다"""
        todo = [p for p in paths if p.suffix.lower() not in CHEAP_EXTS and not is_code_document(p)
                and p not in self._pf_todo and not has_cached_document_content(p)]
        with self._pf_lock:
            for p in todo:
                self._pf_todo.add(p)
                self._pf_queue.append(p)
            self._pf_threads = [t for t in self._pf_threads if t.is_alive()]
            busy = {getattr(t, "worker_idx", -1) for t in self._pf_threads}
            want = min(self.pf_count, len(self._pf_queue) + len(self._pf_threads))
            for i in range(self.pf_count):
                if len(self._pf_threads) >= want:
                    break
                if i in busy:
                    continue
                t = threading.Thread(target=self._pf_run, args=(i,), name=f"extract-prefetch-{i}", daemon=True)
                t.worker_idx = i
                self._pf_threads.append(t)
                t.start()
        self._pf_last = time.time()

    def _pf_run(self, i: int) -> None:
        w = self.pf_workers[i]
        while True:
            with self._pf_lock:
                if not self._pf_queue:
                    return
                p = self._pf_queue.popleft()
            try:
                if peek_cached_document_content(p) is None:
                    w.extract(p, timeout=300)
            except Exception as e:
                print(f"[Extract 미리 읽기 {i}] {p.name}: {e}")
            finally:
                self._pf_todo.discard(p)

    def _pf_idle_cleanup(self) -> None:
        """색인할 게 없을 때: 쉬는 미리 읽기 프로세스를 끝내 메모리를 돌려준다(다음에 필요하면 다시 켠다)"""
        if self._pf_alive() or time.time() - self._pf_last < 60:
            return
        for w in self.pf_workers:
            if w.proc is not None and not w.lock.locked():
                w._kill()

    def invalidate_notes(self) -> None:
        self._notes_cache = None

    # ---------- 추가 자료 소스(읽기 전용) ----------
    def refresh_sources(self, settings: Optional[AppSettings] = None) -> Dict[str, Path]:
        """켜 둔 추가 소스의 이름 → 폴더. 설정을 바꿀 때·목록·색인 때마다 다시 읽는다"""
        settings = settings or load_settings()
        roots = {s["name"]: Path(s["path"]).expanduser() for s in extra_sources(settings) if s["enabled"]}
        if roots != getattr(self, "_source_roots", None):
            self._notes_cache = None
        self._source_roots = roots
        return self._source_roots

    def _roots(self, settings: Optional[AppSettings] = None):
        """(경로 접두사, 폴더, 소스 이름) — 기본 볼트 먼저"""
        settings = settings or load_settings()
        yield "", get_active_local_vault_dir(settings), None
        for name, root in self.refresh_sources(settings).items():
            yield f"{SOURCE_MARK}{name}/", root, name

    def _rel_of(self, target: Path, vault_dir: Path) -> str:
        """디스크 경로 → 앱 경로(기본 볼트면 그대로, 추가 소스면 '@이름/…')"""
        t = target.resolve()
        try:
            return t.relative_to(vault_dir.resolve()).as_posix()
        except ValueError:
            pass
        for name, root in self._source_roots.items():
            try:
                return f"{SOURCE_MARK}{name}/" + t.relative_to(root.resolve()).as_posix()
            except ValueError:
                continue
        raise ValueError("유효하지 않은 노트 경로입니다.")

    @staticmethod
    def _file_id(rel_path: str) -> str:
        name, inner = split_source(rel_path)
        return f"src:{name}::{inner}" if name else f"local::{inner}"

    @staticmethod
    def _ensure_writable(rel_path: str) -> None:
        if is_read_only_path(rel_path):
            raise ValueError("읽기 전용 자료 소스의 문서입니다. 앱에서 고치거나 지우거나 링크를 걸 수 없습니다(원본 폴더에서 직접 고치세요).")

    def _is_ignored(self, path: Path, root: Path) -> bool:
        try:
            rel_parts = path.relative_to(root).parts
            return any(part in IGNORED_DIRS or part.startswith(".") for part in rel_parts[:-1])
        except Exception:
            return False

    def _iter_supported_files(self, root: Path) -> List[Path]:
        return [p for p, _, _ in self._walk_supported(root)]

    def _walk_supported(self, root: Path) -> List[tuple]:
        """[(경로, 볼트 기준 '/' 경로, stat)] — Hearth가 읽는 형식의 파일. os.scandir로 직접 훑는다:
        Windows는 폴더 목록이 파일 크기·시각을 같이 주므로 파일마다 stat을 따로 하지 않고(NTFS·Drive 데스크톱 G:·네트워크 드라이브에서 큰 몫),
        건너뛸 폴더(IGNORED_DIRS·점 폴더·Hearth 폴더)는 들어가지도 않는다(예전 rglob은 node_modules·.git 안까지 다 훑은 뒤 걸렀다).
        결과·차례는 예전 rglob('*') + 거르기와 같다(폴더마다 그 폴더 항목, 그다음 하위 폴더 — 링크된 폴더는 따라가지 않음, 못 여는 폴더는 건너뜀)."""
        try:
            if not root.is_dir():
                return []
        except OSError:
            return []
        # 볼트·소스가 Hearth 폴더를 품고 있으면(예: 앱을 볼트 안에 두었거나 볼트를 그 위 폴더로) Hearth 폴더 안은 훑지 않는다.
        # 안 그러면 data/의 추출 캐시(<해시>.json)·서식 캐시·대화 JSON까지 색인하고, 색인할 때마다 캐시 파일이 늘어 대상이 끝없이 불어난다
        # (2026-11-20, 사용자: "추가 소스도 없는데 9만 개 넘는 색인이 멋대로 돈다"). 기본 볼트 data/vault_cache는 Hearth 폴더 안이라 그대로 훑는다.
        app_rel = _app_inside(root)   # 볼트 기준 Hearth 폴더의 상대 경로(품고 있지 않으면 None)
        mk = type(app_rel) if app_rel is not None else None
        exts = SUPPORTED_DOCUMENT_EXTENSIONS
        results: List[tuple] = []

        def walk(d: Path, rel: tuple) -> None:
            try:
                with os.scandir(d) as it:
                    entries = list(it)
            except OSError:   # 못 여는 폴더(권한 등)
                return
            subdirs = []
            for e in entries:
                name = e.name
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                except OSError:
                    is_dir = False
                if is_dir:
                    subdirs.append(e)
                    continue
                dot = name.rfind(".")   # Path.suffix와 같은 규칙(점으로 시작하는 이름·점으로 끝나는 이름은 확장자 없음)
                if not (0 < dot < len(name) - 1):
                    continue
                if name[dot:].lower() not in exts or name in IGNORED_FILES or name.endswith((".min.js", ".min.css", ".map")):
                    continue
                try:
                    st = e.stat()   # 링크면 따라감(예전 is_file()처럼) — Windows는 폴더 목록에서 바로
                except OSError:
                    continue
                if not stat_mod.S_ISREG(st.st_mode):
                    continue
                results.append((d / name, "/".join(rel + (name,)), st))
            for e in subdirs:
                name = e.name
                if name in IGNORED_DIRS or name.startswith("."):
                    continue
                r = rel + (name,)
                if app_rel is not None and len(r) == len(app_rel.parts) and mk(*r) == app_rel:   # WindowsPath 비교는 대소문자를 가리지 않는다
                    continue
                walk(d / name, r)

        walk(root, ())
        return results

    def reset_sync_state(self):
        self.state = {
            "active_local_path": "",
            "local_mtimes": {},
            "gdrive_mtimes": {},
            "gdrive_page_token": None,
            "onedrive_delta_link": None,
            "onedrive_mtimes": {},
            "code_chunk_rev": 2,   # 새 색인 기록은 지금 코드 조각 판으로 만든다(note_parser.CODE_CHUNK_REV)
            "last_sync_time": None,
            "last_error": None,
        }
        self.last_error = None
        self._save_state()

    def sync_now(self, force_full: bool = False) -> List[SyncedFileEvent]:
        settings = load_settings()
        provider = settings.sync_provider
        if provider == "local_mock":
            provider = "local_vault"

        if force_full:
            self.reset_sync_state()

        self.last_error = None
        events: List[SyncedFileEvent] = []

        if provider == "local_vault":
            events.extend(self._sync_local_vault(settings, force_full=force_full))
        elif provider == "gdrive":
            events.extend(self._sync_google_drive(settings, force_full=force_full))
        elif provider == "onedrive":
            events.extend(self._sync_onedrive(settings, force_full=force_full))
        elif provider == "multi":
            events.extend(self._sync_local_vault(settings, force_full=force_full))
            if (settings.gdrive_folder_id or "").strip():
                events.extend(self._sync_google_drive(settings, force_full=force_full))
            if (settings.onedrive_access_token or "").strip():
                events.extend(self._sync_onedrive(settings, force_full=force_full))

        self._save_state(throttle=self.pending_local_count > 0)   # 남은 문서가 없으면(색인 끝) 바로 저장
        return events

    def _sync_local_vault(
        self,
        settings: Optional[AppSettings] = None,
        force_full: bool = False,
        max_batch_files: int = 10,
    ) -> List[SyncedFileEvent]:
        """지정된 로컬 볼트 폴더 내의 지원 문서(.md, .txt, .docx, .hwp, .xlsx, .pdf, .epub, .mobi 등) 생성/수정/삭제를 배치 단위로 증분 감지"""
        if settings is None:
            settings = load_settings()

        vault_dir = get_active_local_vault_dir(settings)
        vault_dir_str = str(vault_dir)
        events: List[SyncedFileEvent] = []

        # 훑기 결과를 다시 쓰는 동안은 줄 세워 둔 대기열에서 다음 묶음만 꺼낸다 — 묶음마다 볼트 전체(기록 복사·대기 목록·정렬)를
        # 다시 만들면 문서 수의 제곱으로 늘었다(6천 문서: 정렬 열쇠 180만 번, 1만 9천이면 약 10배)
        if not force_full:
            fast = self._next_from_queue(settings, max_batch_files)
            if fast is not None:
                return fast

        prev_mtimes: Dict[str, float] = dict(self.state.get("local_mtimes", {}))
        prev_vault_path = self.state.get("active_local_path", "")

        try:
            vault_ok = vault_dir.is_dir()
        except OSError:
            vault_ok = False
        # 볼트 경로가 변경되었으면 이전 볼트의 파일들을 삭제 이벤트로 처리(추가 소스 문서는 그대로).
        # 지금 볼트가 안 보이면(드라이브 연결 전) 바뀐 걸로 보지 않는다 — 다시 보이면 그대로 이어서
        if vault_ok and prev_vault_path and prev_vault_path != vault_dir_str:
            for old_id in [k for k in prev_mtimes if k.startswith("local::")]:
                events.append(
                    SyncedFileEvent(
                        file_id=old_id,
                        file_name=old_id.split("::")[-1],
                        action="delete",
                        provider="local_vault",
                    )
                )
            prev_mtimes = {k: v for k, v in prev_mtimes.items() if not k.startswith("local::")}

        if force_full:
            prev_mtimes = {}

        all_disk_mtimes: Dict[str, float] = {}
        updated_mtimes: Dict[str, float] = {}
        pending_candidates = []

        roots = list(self._roots(settings))
        scan_key = tuple(str(r) for _, r, _ in roots)
        sc = self._scan
        reuse = (not force_full and sc is not None and sc[1] == scan_key and time.time() - sc[0] < self._reuse_sec())
        if reuse:
            entries, missing_ids, missing = sc[2], sc[3], sc[4]
        else:
            scan_t0 = time.time()
            files, missing, missing_ids = [], [], []
            for prefix, root, name in roots:
                try:
                    ok = root.is_dir()
                except OSError:
                    ok = False
                if not ok:
                    # 폴더가 지금 안 보이면(드라이브 연결 전 등) 그 폴더의 색인은 지우지 않고 그대로 둔다 — 다시 보이면 이어서
                    missing_ids.append("local::" if name is None else f"src:{name}::")
                    missing.append(str(root))
                    continue
                files.extend((doc_path, prefix + rel, st) for doc_path, rel, st in self._walk_supported(root))
            entries = []
            for doc_path, rel_posix, stat in files:   # stat은 훑을 때 받은 것(Windows는 폴더 목록에서 — 파일마다 다시 묻지 않음)
                ext = doc_path.suffix.lower()
                if ext in {".md", ".markdown"}:
                    prio = 0
                elif ext in {".txt", ".csv", ".tsv", ".json", ".yaml", ".yml", ".html", ".htm", ".docx", ".hwp", ".hwpx", ".xlsx", ".xlsm", ".xls", ".epub", ".mobi", ".azw", ".azw3", ".pptx"}:
                    prio = 2
                else:
                    prio = 3
                entries.append((doc_path, rel_posix, self._file_id(rel_posix), stat.st_mtime, stat.st_size, prio))
            self._scan_secs = time.time() - scan_t0
        for id_prefix in missing_ids:
            for k, v in prev_mtimes.items():
                if k.startswith(id_prefix):
                    all_disk_mtimes[k] = updated_mtimes[k] = v
        self.missing_folders = missing
        if missing:
            self.last_error = "폴더를 찾을 수 없습니다(연결되면 저절로 이어서 색인): " + ", ".join(missing)
        for doc_path, rel_posix, rel_id, mtime, size, prio in entries:
            all_disk_mtimes[rel_id] = mtime
            if rel_id in prev_mtimes and prev_mtimes[rel_id] >= mtime:
                updated_mtimes[rel_id] = prev_mtimes[rel_id]
            else:
                pending_candidates.append((prio, size, doc_path, rel_posix, rel_id, mtime))
        # 추출 캐시가 있는 문서는 먼저(우선순위 1) — 대기 중인 문서만, 한 번 본 건 기억(묶음마다 수천 개를 다시 확인하지 않게)
        cached_seen = self._cached_seen if reuse else set()
        for k, c in enumerate(pending_candidates):
            if c[0] >= 2 and (c[4] in cached_seen or (not reuse and has_cached_document_content(c[2]))):
                cached_seen.add(c[4])
                pending_candidates[k] = (1,) + c[1:]
        self._cached_seen = cached_seen
        if not reuse:
            self._scan = (time.time(), scan_key, entries, missing_ids, missing)

        self.total_local_count = len(all_disk_mtimes)
        # 사용자가 열어 본(아직 색인 안 된) 문서를 맨 앞으로
        pending_paths = {c[3] for c in pending_candidates}
        self.priority &= pending_paths
        pending_candidates.sort(key=lambda item: (item[3] not in self.priority, item[0], item[1]))
        batch_items = pending_candidates[:max_batch_files]
        self.pending_local_count = max(0, len(pending_candidates) - len(batch_items))
        if not reuse:
            # 다음 묶음들은 이 대기열에서(_next_from_queue) — 사용자가 연 문서는 그때그때 앞으로 뺀다
            items = sorted(pending_candidates, key=lambda c: (c[0], c[1]))
            self._queue = {"t": self._scan[0], "key": scan_key, "items": items, "pos": 0,
                           "by_rel": {c[3]: c for c in items}, "taken": {c[4] for c in batch_items},
                           "remaining": self.pending_local_count}

        self.batch = {"n": len(batch_items), "read": 0}
        # 이번 묶음 + 다음 문서들을 여러 프로세스가 동시에 뽑게 먼저 맡긴다(이번 묶음부터 차례대로) — 아래 읽기는 다 뽑힌 것을 바로 가져간다
        ahead = max(max_batch_files * 2, self.pf_count * 6)
        if pending_candidates:
            self._prefetch([c[2] for c in pending_candidates[:len(batch_items) + ahead]])
        else:
            self._pf_idle_cleanup()
        for _, _, doc_path, rel_posix, rel_id, mtime in batch_items:
            self.current_file = rel_posix
            content = self.read_doc(doc_path)
            self.priority.discard(rel_posix)
            self.batch["read"] += 1
            events.append(
                SyncedFileEvent(
                    file_id=rel_id,
                    file_name=doc_path.name,
                    action="upsert",
                    content=content,
                    provider="local_vault",
                    rel_path=rel_posix,
                )
            )
            updated_mtimes[rel_id] = mtime
        self.current_file = ""
        if events or batch_items:
            self._notes_cache = None
        self._prefetch([c[2] for c in pending_candidates[len(batch_items):len(batch_items) + ahead]])

        # 삭제된 파일 감지 — 다시 쓴 훑기 결과로는 하지 않는다(그사이 앱이 만든 파일이 없다고 잘못 볼 수 있다). 기록은 그대로 둔다
        for old_id in list(prev_mtimes.keys()):
            if old_id in all_disk_mtimes:
                continue
            if reuse:
                updated_mtimes[old_id] = prev_mtimes[old_id]
                continue
            events.append(
                SyncedFileEvent(
                    file_id=old_id,
                    file_name=old_id.split("::")[-1],
                    action="delete",
                    provider="local_vault",
                )
            )

        if vault_ok:
            self.state["active_local_path"] = vault_dir_str
        self.state["local_mtimes"] = updated_mtimes
        return events

    def _reuse_sec(self) -> float:
        """훑기 결과를 다시 쓰는 시간 — 적어도 SCAN_REUSE_SEC, 훑기가 오래 걸리는 볼트(Drive 데스크톱 G:·네트워크 드라이브·수만 파일)는
        훑는 데 든 시간의 10배(색인 시간의 1할 넘게 훑기에 쓰지 않게)"""
        return max(SCAN_REUSE_SEC, 10 * getattr(self, "_scan_secs", 0.0))

    def _next_from_queue(self, settings: AppSettings, max_batch_files: int) -> Optional[List[SyncedFileEvent]]:
        """훑기 결과를 다시 쓰는 동안(SCAN_REUSE_SEC) 다음 묶음 — 대기열(새로 훑을 때 정렬해 둠)에서 차례대로, 사용자가 연 문서는 먼저.
        이미 색인한 문서(기록의 수정 시각이 같거나 새로움 — 그사이 앱이 저장·문서 열기로 색인함)는 건너뛴다.
        지우기·새 파일은 다음 새 훑기에서(그래서 다시 쓰는 동안은 기록을 지우지 않는다). 쓸 수 없으면 None → 보통 길"""
        q, sc = self._queue, self._scan
        if q is None or sc is None or q["t"] != sc[0] or time.time() - sc[0] >= self._reuse_sec():
            return None
        if q["key"] != tuple(str(r) for _, r, _ in self._roots(settings)):
            return None
        if self.missing_folders:   # sync_now가 묶음마다 비운다 — 안 보이는 폴더 안내는 그대로
            self.last_error = "폴더를 찾을 수 없습니다(연결되면 저절로 이어서 색인): " + ", ".join(self.missing_folders)
        mt = self.state.setdefault("local_mtimes", {})
        items, taken = q["items"], q["taken"]

        def todo(c) -> bool:
            return c[4] not in taken and mt.get(c[4], -1.0) < c[5]

        batch = []
        for rel in list(self.priority):
            c = q["by_rel"].get(rel)
            if c is None or not todo(c):
                self.priority.discard(rel)
            elif len(batch) < max_batch_files:
                batch.append(c)
                taken.add(c[4])
        while len(batch) < max_batch_files and q["pos"] < len(items):
            c = items[q["pos"]]
            q["pos"] += 1
            if todo(c):
                batch.append(c)
                taken.add(c[4])
            elif c[4] not in taken:   # 그사이 다른 길로 색인됨 — 남은 수에서 뺀다
                taken.add(c[4])
                q["remaining"] -= 1
        q["remaining"] = max(0, q["remaining"] - len(batch))
        self.pending_local_count = q["remaining"]

        def ahead_paths(n: int) -> List[Path]:
            out, i = [], q["pos"]
            while len(out) < n and i < len(items):
                if todo(items[i]):
                    out.append(items[i][2])
                i += 1
            return out

        ahead = max(max_batch_files * 2, self.pf_count * 6)
        if batch or q["remaining"]:
            self._prefetch([c[2] for c in batch] + ahead_paths(ahead))
        else:
            self._pf_idle_cleanup()
        self.batch = {"n": len(batch), "read": 0}
        events: List[SyncedFileEvent] = []
        for _, _, doc_path, rel_posix, rel_id, mtime in batch:
            self.current_file = rel_posix
            if not doc_path.exists():   # 그사이 지워짐 — 다음 새 훑기가 기록에서 지운다
                self.batch["read"] += 1
                continue
            content = self.read_doc(doc_path)
            self.priority.discard(rel_posix)
            self.batch["read"] += 1
            events.append(SyncedFileEvent(file_id=rel_id, file_name=doc_path.name, action="upsert",
                                          content=content, provider="local_vault", rel_path=rel_posix))
            mt[rel_id] = mtime
        self.current_file = ""
        if batch:
            self._notes_cache = None
        self._prefetch(ahead_paths(ahead))
        return events

    def sync_single_local_file(self, rel_path: str, settings: Optional[AppSettings] = None) -> Optional[SyncedFileEvent]:
        """사용자가 열람하거나 분석을 요청한 개별 문서를 즉시 추출하고 증분 동기화 이벤트로 반환합니다."""
        if settings is None:
            settings = load_settings()
        vault_dir = get_active_local_vault_dir(settings)
        target = self._resolve_safe_note_path(rel_path, vault_dir)
        if not target.exists() or not target.is_file():
            return None
        rel_posix = self._rel_of(target, vault_dir)
        rel_id = self._file_id(rel_posix)
        mtime = target.stat().st_mtime
        local_mtimes = self.state.setdefault("local_mtimes", {})
        content = self.read_doc(target)
        if rel_id in local_mtimes and local_mtimes[rel_id] >= mtime:
            return None
        local_mtimes[rel_id] = mtime
        self.state["active_local_path"] = str(vault_dir)
        self._save_state()
        return SyncedFileEvent(
            file_id=rel_id,
            file_name=target.name,
            action="upsert",
            content=content,
            provider="local_vault",
            rel_path=rel_posix,
        )

    def _build_gdrive_service(self, settings: AppSettings):
        from googleapiclient.discovery import build

        cred_path = Path(settings.gdrive_credentials_path)
        if cred_path.exists():
            cred_data = json.loads(cred_path.read_text(encoding="utf-8"))
            cred_type = cred_data.get("type", "")
            SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
            if cred_type == "service_account":
                from google.oauth2 import service_account
                creds = service_account.Credentials.from_service_account_file(str(cred_path), scopes=SCOPES)
                return build("drive", "v3", credentials=creds)
            elif "refresh_token" in cred_data or cred_type == "authorized_user":
                from google.oauth2.credentials import Credentials
                creds = Credentials.from_authorized_user_file(str(cred_path), SCOPES)
                return build("drive", "v3", credentials=creds)

        if settings.gdrive_api_key.strip():
            return build("drive", "v3", developerKey=settings.gdrive_api_key.strip())

        return None

    def _sync_google_drive(self, settings: AppSettings, force_full: bool = False) -> List[SyncedFileEvent]:
        """
        Google Drive API 기반 마크다운 증분 동기화.
        서비스 계정 JSON, OAuth 자격증명 JSON, 또는 API Key(공유 폴더용)를 지원합니다.
        """
        events: List[SyncedFileEvent] = []
        folder_id = (settings.gdrive_folder_id or "").strip()
        if not folder_id:
            self.last_error = "Google Drive 폴더 ID가 설정되지 않았습니다."
            return events

        try:
            from googleapiclient.http import MediaIoBaseDownload

            service = self._build_gdrive_service(settings)
            if service is None:
                self.last_error = "Google Drive 인증 정보(Credentials JSON 또는 API Key)가 없습니다."
                return events

            query = f"'{folder_id}' in parents and trashed = false"
            results = service.files().list(
                q=query,
                fields="files(id, name, modifiedTime)",
                pageSize=200,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ).execute()
            files = results.get("files", [])

            gdrive_mtimes: Dict[str, str] = {} if force_full else self.state.get("gdrive_mtimes", {})
            new_gdrive_mtimes: Dict[str, str] = {}

            for f in files:
                if not is_supported_document(f["name"]):
                    continue
                fid = f"gdrive::{f['id']}"
                mtime = f["modifiedTime"]
                new_gdrive_mtimes[fid] = mtime

                if force_full or gdrive_mtimes.get(fid) != mtime:
                    request = service.files().get_media(fileId=f["id"])
                    fh = io.BytesIO()
                    downloader = MediaIoBaseDownload(fh, request)
                    done = False
                    while not done:
                        _, done = downloader.next_chunk()
                    raw_bytes = fh.getvalue()
                    cache_file = VAULT_CACHE_DIR / f["name"]
                    cache_file.write_bytes(raw_bytes)
                    content = self.read_doc(cache_file)
                    events.append(
                        SyncedFileEvent(
                            file_id=fid,
                            file_name=f["name"],
                            action="upsert",
                            content=content,
                            provider="gdrive",
                            rel_path=f["name"],
                        )
                    )

            for old_fid in list(gdrive_mtimes.keys()):
                if old_fid not in new_gdrive_mtimes:
                    events.append(
                        SyncedFileEvent(
                            file_id=old_fid,
                            file_name=old_fid.split("::")[-1],
                            action="delete",
                            provider="gdrive",
                        )
                    )

            self.state["gdrive_mtimes"] = new_gdrive_mtimes
        except Exception as e:
            self.last_error = f"Google Drive 동기화 오류: {e}"
            print(f"[GoogleDrive Sync Error] {e}")

        return events

    def _sync_onedrive(self, settings: AppSettings, force_full: bool = False) -> List[SyncedFileEvent]:
        """
        Microsoft Graph API (OneDrive Delta Query) 기반 마크다운 증분 동기화.
        """
        events: List[SyncedFileEvent] = []
        token = (settings.onedrive_access_token or "").strip() or self.state.get("onedrive_access_token", "")
        if not token:
            self.last_error = "OneDrive Access Token이 설정되지 않았습니다."
            return events

        try:
            import requests

            headers = {"Authorization": f"Bearer {token}"}
            folder_path = (settings.onedrive_folder_path or "/HearthVault").strip()
            if not folder_path.startswith("/"):
                folder_path = "/" + folder_path
            folder_path = folder_path.rstrip("/")

            delta_url = (
                None if force_full else self.state.get("onedrive_delta_link")
            ) or f"https://graph.microsoft.com/v1.0/me/drive/root:{folder_path}:/delta"

            resp = requests.get(delta_url, headers=headers, timeout=15)
            if resp.status_code != 200:
                self.last_error = f"OneDrive API 응답 오류 ({resp.status_code}): {resp.text[:200]}"
                return events

            data = resp.json()
            onedrive_mtimes: Dict[str, str] = {} if force_full else self.state.get("onedrive_mtimes", {})

            for item in data.get("value", []):
                name = item.get("name", "")
                if not is_supported_document(name):
                    continue
                fid = f"onedrive::{item['id']}"
                mtime = item.get("lastModifiedDateTime", "")

                if "deleted" in item:
                    onedrive_mtimes.pop(fid, None)
                    events.append(
                        SyncedFileEvent(file_id=fid, file_name=name, action="delete", provider="onedrive")
                    )
                elif "@microsoft.graph.downloadUrl" in item:
                    if force_full or onedrive_mtimes.get(fid) != mtime:
                        dl_resp = requests.get(item["@microsoft.graph.downloadUrl"], timeout=15)
                        cache_file = VAULT_CACHE_DIR / name
                        cache_file.write_bytes(dl_resp.content)
                        content = self.read_doc(cache_file)
                        onedrive_mtimes[fid] = mtime
                        events.append(
                            SyncedFileEvent(
                                file_id=fid,
                                file_name=name,
                                action="upsert",
                                content=content,
                                provider="onedrive",
                                rel_path=name,
                            )
                        )

            self.state["onedrive_mtimes"] = onedrive_mtimes
            if "@odata.deltaLink" in data:
                self.state["onedrive_delta_link"] = data["@odata.deltaLink"]
        except Exception as e:
            self.last_error = f"OneDrive 동기화 오류: {e}"
            print(f"[OneDrive Sync Error] {e}")

        return events

    def _resolve_safe_note_path(self, rel_path: str, vault_dir: Path) -> Path:
        clean_rel = (rel_path or "").strip().replace("\\", "/").lstrip("/")
        if not clean_rel:
            raise ValueError("노트 파일 경로가 비어 있습니다.")
        src, inner = split_source(clean_rel)
        if src is not None:   # 추가 자료 소스의 문서
            root = self._source_roots.get(src)
            if root is None:
                raise FileNotFoundError(f"자료 소스 '{src}'를 찾을 수 없습니다(설정에서 꺼졌거나 지워짐).")
            vault_dir, clean_rel = root, inner
        if not is_supported_document(clean_rel):
            clean_rel += ".md"
        target = (vault_dir / clean_rel).resolve()
        vault_resolved = vault_dir.resolve()
        if vault_resolved not in target.parents and target != vault_resolved:
            raise ValueError("유효하지 않은 노트 경로입니다.")
        return target

    def list_local_notes(self, settings: Optional[AppSettings] = None) -> List[Dict[str, Any]]:
        """현재 활성화된 로컬 볼트의 지원 문서(.md, .txt, .docx, .hwp, .xlsx, .pdf, .epub, .mobi 등) 목록 및 메타데이터 반환"""
        if settings is None:
            settings = load_settings()
        key = (str(get_active_local_vault_dir(settings)), tuple(sorted((k, str(v)) for k, v in self.refresh_sources(settings).items())))
        if self._notes_cache and self._notes_cache[1] == key and time.time() - self._notes_cache[0] < 10:
            return list(self._notes_cache[2])
        notes: List[Dict[str, Any]] = []
        files = []
        for prefix, root, name in self._roots(settings):
            files.extend((doc_path, prefix + rel, name, st) for doc_path, rel, st in self._walk_supported(root))
        files.sort(key=lambda x: x[3].st_mtime, reverse=True)   # stat은 훑을 때 받은 것(파일마다 두 번 묻던 것)

        for doc_path, rel_posix, source_name, stat in files:
            mtime_ns = getattr(stat, "st_mtime_ns", int(stat.st_mtime * 1e9))
            fmt_label = get_document_format_label(doc_path)
            editable = is_editable_text_document(doc_path)
            ext = doc_path.suffix.lower()
            is_cached = has_cached_document_content(doc_path)
            cache_sig = (mtime_ns, stat.st_size, is_cached)
            cached_meta_entry = self._note_meta_cache.get(rel_posix)

            if cached_meta_entry and cached_meta_entry[0] == cache_sig:
                meta = cached_meta_entry[1]
            else:
                try:
                    cached_content = peek_cached_document_content(doc_path) if is_cached else None
                    if cached_content is not None:
                        meta = self.parser.extract_note_metadata(doc_path.name, cached_content)
                    elif ext in {".md", ".markdown"} or (editable and stat.st_size <= 32768):
                        raw_content = read_document_content(doc_path)
                        meta = self.parser.extract_note_metadata(doc_path.name, raw_content)
                    else:
                        size_kb = max(0.1, stat.st_size / 1024.0)
                        meta = {
                            "title": doc_path.stem,
                            "tags": [fmt_label.lower(), "문서추출"],
                            "wikilinks": [],
                            "frontmatter": {},
                            "body_preview": f"[{fmt_label} 문서 · {size_kb:.1f} KB] 클릭 시 본문 자동 추출 및 분석",
                        }
                except Exception:
                    meta = {
                        "title": doc_path.stem,
                        "tags": [fmt_label.lower()],
                        "wikilinks": [],
                        "frontmatter": {},
                        "body_preview": "",
                    }
                self._note_meta_cache[rel_posix] = (cache_sig, meta)
            notes.append(
                {
                    "file_id": self._file_id(rel_posix),
                    "file_name": doc_path.name,
                    "rel_path": rel_posix,
                    "source": source_name or "",
                    "read_only": source_name is not None,
                    "ext": ext,
                    "title": meta["title"],
                    "format": fmt_label,
                    "is_editable": editable,
                    "is_binary": not editable,
                    "tags": meta["tags"],
                    "wikilinks": meta["wikilinks"],
                    "annotates": (meta.get("frontmatter") or {}).get("annotates", ""),
                    "preview": meta["body_preview"],
                    "size_bytes": stat.st_size,
                    "modified_at": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                }
            )
        notes = _merge_companions(notes)
        self._notes_cache = (time.time(), key, notes)
        return list(notes)

    def get_note_detail(self, rel_path: str, settings: Optional[AppSettings] = None) -> Dict[str, Any]:
        """단일 문서/노트의 전체 원문(또는 추출된 마크다운), 메타데이터, 백링크 조회"""
        if settings is None:
            settings = load_settings()
        vault_dir = get_active_local_vault_dir(settings)
        target = self._resolve_safe_note_path(rel_path, vault_dir)
        all_notes = self.list_local_notes(settings)

        if not target.exists() or not target.is_file():
            # 파일 경로로 직접 찾지 못한 경우 제목(title)이나 파일명(stem)으로 폴백 검색
            query_key = (rel_path or "").strip().replace("\\", "/").lstrip("/")
            if query_key.lower().endswith(".md"):
                query_key = query_key[:-3]
            query_lower = query_key.lower()
            matched_rel = None
            for n in all_notes:
                n_stem = Path(n["file_name"]).stem.lower()
                n_title = (n.get("title") or "").strip().lower()
                if query_lower in (n_stem, n_title, n["rel_path"].lower(), n["file_name"].lower()):
                    matched_rel = n["rel_path"]
                    break
            if matched_rel:
                target = self._resolve_safe_note_path(matched_rel, vault_dir)
            if not target.exists() or not target.is_file():
                raise FileNotFoundError(f"노트를 찾을 수 없습니다: {rel_path}")

        rel_posix = self._rel_of(target, vault_dir)
        content = self.read_doc(target, fg=True)
        meta = self.parser.extract_note_metadata(target.name, content)
        stat = target.stat()

        # 백링크 계산 (이 노트의 파일명이나 제목을 [[...]]로 참조하는 다른 노트들)
        stem = target.stem
        title = meta["title"]
        rel_no_ext = rel_posix[: -len(target.suffix)] if target.suffix else rel_posix
        candidate_keys = {k.lower() for k in (stem, title, target.name, rel_posix, rel_no_ext) if k}
        backlinks = []
        for n in all_notes:
            # 연결 메모의 링크는 원본 문서에 합쳐져 있으므로(_merge_companions) 메모 자체는 건너뛴다
            if n["rel_path"] == rel_posix or n.get("companion_of"):
                continue
            for wl in n.get("wikilinks", []):
                wl_clean = wl.strip().lower()
                if wl_clean in candidate_keys:
                    backlinks.append(
                        {
                            "rel_path": n["rel_path"],
                            "title": n["title"],
                            "file_name": n["file_name"],
                            "preview": n.get("preview", ""),
                        }
                    )
                    break

        editable = is_editable_text_document(target)
        merged = next((n for n in all_notes if n["rel_path"] == rel_posix), None)
        read_only = is_read_only_path(rel_posix)
        return {
            "annotations": [] if read_only else self.read_annotations(rel_posix, settings),
            "companion_path": companion_rel_path(rel_posix),
            "companion_of": (merged or {}).get("companion_of", ""),
            "source": split_source(rel_posix)[0] or "",
            "read_only": read_only,
            "file_id": self._file_id(rel_posix),
            "file_name": target.name,
            "rel_path": rel_posix,
            "ext": target.suffix.lower(),
            "title": meta["title"],
            "format": get_document_format_label(target),
            "is_editable": editable,
            "is_binary": not editable,
            "tags": (merged or meta)["tags"],
            "wikilinks": (merged or meta)["wikilinks"],
            "frontmatter": meta["frontmatter"],
            "language": meta.get("language", ""),      # 코드 파일이면 언어(화면이 코드로 보여 준다)
            "imports": meta.get("imports", []),        # 코드 파일이 가져다 쓰는 라이브러리
            "backlinks": backlinks,
            "content": content,
            "size_bytes": stat.st_size,
            "modified_at": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        }

    # ---------- 연결 메모: 원본을 고칠 수 없는 문서(PDF·HWP·DOCX…)에 건 링크·태그 ----------
    def read_annotations(self, rel_path: str, settings: Optional[AppSettings] = None) -> List[Dict[str, Any]]:
        """'파일 (연결).md'의 '- 「고른 글」 → [[대상]]' / '→ #태그' 줄들"""
        if settings is None:
            settings = load_settings()
        vault_dir = get_active_local_vault_dir(settings)
        try:
            p = self._resolve_safe_note_path(companion_rel_path(rel_path), vault_dir)
        except ValueError:
            return []
        if not p.exists():
            return []
        out = []
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            m = ANNOTATION_LINE.match(line.strip())
            if m:
                out.append({"text": m.group(1), "nth": int(m.group(2)) - 1 if m.group(2) else None,
                            "target": m.group(3) or "", "tag": m.group(4) or ""})
        return out

    def write_annotations(self, rel_path: str, items: List[Dict[str, Any]],
                          settings: Optional[AppSettings] = None) -> List["SyncedFileEvent"]:
        """연결 목록을 메모 파일로 다시 쓴다(비면 메모를 지운다). 색인에 반영할 이벤트를 돌려준다"""
        if settings is None:
            settings = load_settings()
        self._ensure_writable(rel_path)
        comp = companion_rel_path(rel_path)
        if not items:
            try:
                return [self.delete_local_note(comp, settings)]
            except FileNotFoundError:
                return []
        name = rel_path.rsplit("/", 1)[-1]
        lines = [
            "---",
            f'title: "{name} 연결"',
            f'annotates: "{rel_path}"',
            "tags: [연결메모]",
            "---",
            f"원본 문서: [[{name}]]",
            "",
            "이 메모는 앱이 관리합니다. 원본 문서의 글에 건 링크·태그입니다(원본 파일은 고치지 않음).",
            "",
        ]
        for it in items:
            text = " ".join(str(it.get("text", "")).split()).replace("「", "").replace("」", "")
            # 같은 글이 문서에 여러 번 나오면 고른 그 자리만 잇도록 몇 번째인지 적는다
            where = f" ({it['nth'] + 1}번째)" if isinstance(it.get("nth"), int) and it["nth"] >= 0 else ""
            if it.get("target"):
                lines.append(f"- 「{text}」{where} → [[{it['target']}]]")
            elif it.get("tag"):
                lines.append(f"- 「{text}」{where} → #{it['tag']}")
        return self.save_local_note(comp, "\n".join(lines) + "\n", settings)

    def save_local_note(
        self,
        rel_path: str,
        content: str,
        settings: Optional[AppSettings] = None,
        previous_path: Optional[str] = None,
    ) -> List[SyncedFileEvent]:
        """노트 생성/수정(및 파일명 변경) 후 즉시 벡터 인덱싱에 사용할 이벤트 목록 반환"""
        if settings is None:
            settings = load_settings()
        self._ensure_writable(rel_path)
        if previous_path:
            self._ensure_writable(previous_path)
        vault_dir = get_active_local_vault_dir(settings)
        events: List[SyncedFileEvent] = []

        target = self._resolve_safe_note_path(rel_path, vault_dir)
        # 바이너리 문서(.pdf, .docx, .hwp, .xlsx, .epub, .mobi 등)의 추출 텍스트를 편집해 저장할 때는
        # 원본 바이너리 파일을 손상시키지 않고 마크다운(.md) 노트로 저장합니다.
        if not is_editable_text_document(target):
            target = target.with_suffix(".md")

        new_rel_posix = target.relative_to(vault_dir).as_posix()

        if previous_path and previous_path.strip():
            try:
                old_target = self._resolve_safe_note_path(previous_path, vault_dir)
                old_rel_posix = old_target.relative_to(vault_dir).as_posix()
                if (
                    old_rel_posix != new_rel_posix
                    and old_target.exists()
                    and old_target.is_file()
                    and is_editable_text_document(old_target)
                ):
                    old_id = f"local::{old_rel_posix}"
                    old_name = old_target.name
                    old_target.unlink()
                    local_mtimes = self.state.get("local_mtimes", {})
                    local_mtimes.pop(old_id, None)
                    self.state["local_mtimes"] = local_mtimes
                    events.append(
                        SyncedFileEvent(
                            file_id=old_id,
                            file_name=old_name,
                            action="delete",
                            provider="local_vault",
                            rel_path=old_rel_posix,
                        )
                    )
            except Exception:
                pass

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self._notes_cache = None
        extracted_content = read_document_content(target)

        rel_id = f"local::{new_rel_posix}"
        mtime = target.stat().st_mtime

        local_mtimes = self.state.get("local_mtimes", {})
        local_mtimes[rel_id] = mtime
        self.state["local_mtimes"] = local_mtimes
        self.state["active_local_path"] = str(vault_dir)
        self._save_state()

        events.append(
            SyncedFileEvent(
                file_id=rel_id,
                file_name=target.name,
                action="upsert",
                content=extracted_content,
                provider="local_vault",
                rel_path=new_rel_posix,
            )
        )
        return events

    def save_uploaded_document(
        self,
        rel_path: str,
        raw_bytes: bytes,
        settings: Optional[AppSettings] = None,
    ) -> Dict[str, Any]:
        """다양한 문서 포맷(md, txt, docx, hwp, hwpx, xlsx, pdf, epub, mobi 등) 바이너리를 저장하고 텍스트를 추출합니다."""
        if settings is None:
            settings = load_settings()
        self._ensure_writable(rel_path)
        vault_dir = get_active_local_vault_dir(settings)
        target = self._resolve_safe_note_path(rel_path, vault_dir)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw_bytes)
        self._notes_cache = None

        new_rel_posix = target.relative_to(vault_dir).as_posix()
        extracted_content = self.read_doc(target, fg=True)
        meta = self.parser.extract_note_metadata(target.name, extracted_content)

        rel_id = f"local::{new_rel_posix}"
        mtime = target.stat().st_mtime

        local_mtimes = self.state.get("local_mtimes", {})
        local_mtimes[rel_id] = mtime
        self.state["local_mtimes"] = local_mtimes
        self.state["active_local_path"] = str(vault_dir)
        self._save_state()

        event = SyncedFileEvent(
            file_id=rel_id,
            file_name=target.name,
            action="upsert",
            content=extracted_content,
            provider="local_vault",
            rel_path=new_rel_posix,
        )
        editable = is_editable_text_document(target)
        return {
            "event": event,
            "file_id": rel_id,
            "file_name": target.name,
            "rel_path": new_rel_posix,
            "ext": target.suffix.lower(),
            "title": meta["title"],
            "format": get_document_format_label(target),
            "is_editable": editable,
            "is_binary": not editable,
            "tags": meta["tags"],
            "extracted_chars": len(extracted_content),
            "preview": meta["body_preview"],
        }

    def delete_local_note(self, rel_path: str, settings: Optional[AppSettings] = None) -> SyncedFileEvent:
        """노트 삭제 후 즉시 벡터 DB에서 제거할 이벤트 반환"""
        if settings is None:
            settings = load_settings()
        self._ensure_writable(rel_path)
        vault_dir = get_active_local_vault_dir(settings)
        target = self._resolve_safe_note_path(rel_path, vault_dir)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"삭제할 노트를 찾을 수 없습니다: {rel_path}")

        rel_posix = target.relative_to(vault_dir).as_posix()
        rel_id = f"local::{rel_posix}"
        file_name = target.name
        _move_to_trash(target)   # 영구 삭제하지 않고 Windows 휴지통으로(되살릴 수 있게)
        self._notes_cache = None

        local_mtimes = self.state.get("local_mtimes", {})
        local_mtimes.pop(rel_id, None)
        self.state["local_mtimes"] = local_mtimes
        self._save_state()

        return SyncedFileEvent(
            file_id=rel_id,
            file_name=file_name,
            action="delete",
            provider="local_vault",
            rel_path=rel_posix,
        )

    def delete_document(self, rel_path: str, settings: Optional[AppSettings] = None) -> List[SyncedFileEvent]:
        """문서를 휴지통으로 — 그 문서에 건 연결 메모('파일 (연결).md')가 있으면 함께"""
        events = [self.delete_local_note(rel_path, settings)]
        try:
            events.append(self.delete_local_note(companion_rel_path(events[0].rel_path), settings))
        except FileNotFoundError:
            pass
        return events

    def test_source_connection(self, settings: AppSettings) -> Dict[str, Any]:
        """선택된 동기화 소스의 연결 가능 여부와 마크다운 파일 개수를 진단"""
        provider = settings.sync_provider
        if provider in ("local_vault", "local_mock"):
            p = Path((settings.local_vault_path or "").strip() or str(VAULT_CACHE_DIR)).expanduser()
            if not p.exists() or not p.is_dir():
                return {
                    "ok": False,
                    "provider": "local_vault",
                    "message": f"지정한 폴더가 존재하지 않습니다: {p}",
                    "file_count": 0,
                    "sample_files": [],
                }
            doc_files = [
                f.relative_to(p).as_posix()
                for f in self._iter_supported_files(p)
            ]
            return {
                "ok": True,
                "provider": "local_vault",
                "message": f"로컬 볼트 연결 성공 ({len(doc_files)}개의 문서/노트 발견)",
                "path": str(p.resolve()),
                "file_count": len(doc_files),
                "sample_files": doc_files[:10],
            }

        elif provider == "gdrive":
            folder_id = (settings.gdrive_folder_id or "").strip()
            if not folder_id:
                return {"ok": False, "provider": "gdrive", "message": "Google Drive 폴더 ID를 입력해 주세요.", "file_count": 0}
            try:
                service = self._build_gdrive_service(settings)
                if service is None:
                    return {
                        "ok": False,
                        "provider": "gdrive",
                        "message": "Google Drive 인증 정보(서비스 계정 JSON 또는 API Key)가 설정되지 않았습니다.",
                        "file_count": 0,
                    }
                query = f"'{folder_id}' in parents and trashed = false"
                res = service.files().list(
                    q=query,
                    fields="files(id, name)",
                    pageSize=50,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                ).execute()
                files = [f["name"] for f in res.get("files", []) if is_supported_document(f["name"])]
                return {
                    "ok": True,
                    "provider": "gdrive",
                    "message": f"Google Drive 연결 성공 ({len(files)}개의 지원 문서 확인)",
                    "file_count": len(files),
                    "sample_files": files[:10],
                }
            except Exception as e:
                return {"ok": False, "provider": "gdrive", "message": f"Google Drive 연결 실패: {e}", "file_count": 0}

        elif provider == "onedrive":
            token = (settings.onedrive_access_token or "").strip() or self.state.get("onedrive_access_token", "")
            if not token:
                return {"ok": False, "provider": "onedrive", "message": "OneDrive Access Token을 입력해 주세요.", "file_count": 0}
            try:
                import requests
                folder_path = (settings.onedrive_folder_path or "/HearthVault").strip()
                if not folder_path.startswith("/"):
                    folder_path = "/" + folder_path
                url = f"https://graph.microsoft.com/v1.0/me/drive/root:{folder_path.rstrip('/')}:"
                auth_header = "Bearer " + token
                resp = requests.get(url, headers={"Authorization": auth_header}, timeout=10)
                if resp.status_code == 200:
                    return {
                        "ok": True,
                        "provider": "onedrive",
                        "message": f"OneDrive 폴더({folder_path}) 연결 성공",
                        "file_count": resp.json().get("folder", {}).get("childCount", 0),
                    }
                return {
                    "ok": False,
                    "provider": "onedrive",
                    "message": f"OneDrive 응답 오류 ({resp.status_code}): {resp.text[:150]}",
                    "file_count": 0,
                }
            except Exception as e:
                return {"ok": False, "provider": "onedrive", "message": f"OneDrive 연결 실패: {e}", "file_count": 0}

        p = get_active_local_vault_dir(settings)
        md_files = [
            f.relative_to(p).as_posix()
            for f in self._iter_supported_files(p)
        ] if p.exists() else []
        active_clouds = ["로컬 볼트"]
        if (settings.gdrive_folder_id or "").strip():
            active_clouds.append("Google Drive")
        if (settings.onedrive_access_token or "").strip():
            active_clouds.append("OneDrive")
        return {
            "ok": True,
            "provider": provider,
            "message": f"통합 동기화 활성화 ({' + '.join(active_clouds)}, 로컬 {len(md_files)}개 문서 확인)",
            "path": str(p),
            "file_count": len(md_files),
            "sample_files": md_files[:10],
        }


# ---------- 연결 메모 도우미 ----------
COMPANION_SUFFIX = " (연결).md"
ANNOTATION_LINE = re.compile(r"^-\s*「(.+?)」(?:\s*\((\d+)번째\))?\s*→\s*(?:\[\[(.+?)\]\]|#(\S+))\s*$")


def companion_rel_path(rel_path: str) -> str:
    """'폴더/보고서.pdf' → '폴더/보고서.pdf (연결).md'"""
    return f"{rel_path}{COMPANION_SUFFIX}"


def _merge_companions(notes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """연결 메모의 링크·태그를 원본 문서 항목에 합친다 — 그래프·역방향 링크·태그 거르기에서 원본이 연결된 것으로 보이게.
    메모 항목에는 companion_of를 달아 목록·그래프에서 숨길 수 있게 한다."""
    by_rel = {n["rel_path"]: n for n in notes}
    for n in notes:
        src_rel = (n.get("annotates") or "").strip()
        src = by_rel.get(src_rel)
        if not src or src is n:
            continue
        n["companion_of"] = src_rel
        self_keys = {src["file_name"].lower(), src_rel.lower(), Path(src["file_name"]).stem.lower()}
        src["wikilinks"] = sorted(set(src.get("wikilinks", [])) | {w for w in n.get("wikilinks", []) if w.strip().lower() not in self_keys})
        src["tags"] = sorted(set(src.get("tags", [])) | {t for t in n.get("tags", []) if t != "연결메모"})
        src["has_companion"] = True
    return notes


def _move_to_trash(path: Path) -> None:
    """휴지통으로 옮긴다. 옮기지 못하면 지우지 않고 오류를 낸다(원본을 되살릴 수 없게 지우는 일은 하지 않는다)"""
    try:
        from send2trash import send2trash
    except ImportError:
        raise ValueError("휴지통으로 옮기는 기능(send2trash)이 없어 지우지 않았습니다. run.bat으로 다시 실행하세요.") from None
    try:
        send2trash(str(path))
    except Exception as e:
        raise ValueError(f"휴지통으로 옮기지 못해 지우지 않았습니다: {e}") from None
