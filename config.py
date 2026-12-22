import json
import threading
from pathlib import Path
from pydantic import BaseModel, ConfigDict

import keystore
import prompts

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOGS_DIR = BASE_DIR / "logs"
ERROR_LOG_FILE = LOGS_DIR / "error.log"
APP_LOG_FILE = LOGS_DIR / "app.log"
VAULT_CACHE_DIR = DATA_DIR / "vault_cache"
CHROMA_DB_DIR = DATA_DIR / "chroma_db"
SETTINGS_FILE = DATA_DIR / "settings.json"
SYNC_STATE_FILE = DATA_DIR / "sync_state.json"
DEFAULT_GDRIVE_CREDENTIALS = DATA_DIR / "gdrive_credentials.json"

# 디렉토리 초기화
for d in [DATA_DIR, LOGS_DIR, VAULT_CACHE_DIR, CHROMA_DB_DIR]:
    d.mkdir(parents=True, exist_ok=True)

# API 키·토큰: 설정 파일에는 쓰지 않고 자격 증명 관리자(keystore)에 둔다.
# load_settings가 읽어 끼워 넣으므로 실행 중에는 settings.openai_api_key처럼 그대로 쓸 수 있다.
SECRET_FIELDS = tuple(keystore.SECRETS)

LLM_PROVIDERS = ("ollama", "gemini", "anthropic", "openrouter", "openai")


class AppSettings(BaseModel):
    model_config = ConfigDict(extra="allow")

    # LLM 공급자: ollama | gemini | anthropic | openrouter | openai(OpenAI 호환: OpenAI·Groq·LM Studio·자체 프록시 등)
    llm_provider: str = "ollama"
    ollama_base_url: str = "http://localhost:11434"
    ollama_urls: list = []                     # 저장한 다른 주소들 [{"name", "url"}] — 연결이 안 되면 차례로 시도
    ollama_model: str = "llama3.1"
    ollama_embed_model: str = "nomic-embed-text"

    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = "gpt-4o-mini"
    openai_embed_model: str = "text-embedding-3-small"

    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-5-5"
    openrouter_api_key: str = ""
    openrouter_model: str = ""

    # 임베딩 제공자: 'local_ko'(내장 한국어 모델, 기본) | 'local'(내장 영어 중심, 예전 기본) | 'ollama' | 'openai'
    # 기본값은 model_setup.DEFAULT_EMBEDDING과 같게 둔다(설치 스크립트가 설정 파일 없이도 받을 모델을 안다)
    embedding_provider: str = "local_ko"

    # 찾기 보강 (AI를 한 번 더 부른다 — 실패하면 조용히 건너뛴다)
    query_rewrite: bool = True                 # 이어 묻는 질문("그건 왜?")을 앞 대화를 넣은 온전한 질문으로 바꿔 찾기
    rerank: str = "auto"                       # 찾은 조각을 AI가 다시 순위 매기기: auto(이 PC의 Ollama·LM Studio만 끔) | on | off
    embed_gpu: str = "auto"                    # 한국어 검색 모델을 GPU(DirectML)로: auto(외장 GPU가 있으면) | on | off — 바꾸면 전체 재색인
    smart_search: bool = True                  # 비교·종합 질문은 나눠 찾고, 찾은 게 약하면 다르게 바꿔 한 번 더 찾기

    # 찾기·답하기 엔진: classic(rag_engine.py) | graph(LangGraph 판 graph_rag/ — uv sync --extra graph가 필요)
    engine: str = "classic"
    # 🤖 에이전트(대화의 에이전트 모드)·⚡ 자동 실행(triggers.py) — 같은 LangGraph 패키지를 쓴다. 켜면 다음에 켤 때 run.bat이 깐다
    agent_on: bool = False
    agent_max_steps: int = 6                   # 한 질문에 도구를 몇 번까지(1~12)

    # 동기화 소스 설정: 'local_vault', 'gdrive', 'onedrive', 'multi'
    sync_provider: str = "local_vault"
    sync_interval_seconds: int = 60

    # RAG 검색 및 프롬프트 설정
    top_k: int = 4
    system_prompt: str = prompts.DEFAULT_RAG_SYSTEM

    # 추가 자료 소스(읽기 전용 폴더) [{"name", "path", "enabled"}] — 앱은 읽고 색인해 답에만 쓴다(고치거나 지우지 않음).
    # 문서 경로는 '@이름/폴더/파일'. 기본 볼트(local_vault_path)는 그대로 앱이 만든 노트·메모를 두는 곳(쓰기 가능)
    extra_sources: list = []

    # 모바일용 색인 파일(portable_index.py): 내보낼 폴더(비우면 data/export) · 색인이 바뀌면 자동으로 내보내기
    mobile_index_dir: str = ""
    mobile_index_auto: bool = False

    # 로컬 볼트 경로 (사용자 지정 가능, 기본값은 data/vault_cache)
    local_vault_path: str = str(VAULT_CACHE_DIR)
    create_sample_notes: bool = True

    # Google Drive 설정
    gdrive_folder_id: str = ""
    gdrive_api_key: str = ""
    gdrive_credentials_path: str = str(DEFAULT_GDRIVE_CREDENTIALS)

    # OneDrive (MS Graph API) 설정
    onedrive_client_id: str = ""
    onedrive_tenant_id: str = "common"
    onedrive_access_token: str = ""
    onedrive_folder_path: str = "/HearthVault"

    # 화면
    readable_width: bool = True                # 글을 읽기 좋은 폭(약 52rem)으로 가운데 — 끄면 화면 폭 가득
    ai_scroll: str = "hold"                    # AI가 답을 쓰는 동안: hold(질문·답 첫 부분에 멈춰 둠, 기본) | follow(끝을 따라감)
    ai_scroll_rev: int = 1                     # 2026-11-02 기본을 hold로 바꿀 때 예전 저장값(follow)을 한 번 옮겼다는 표시
    button_labels: bool = True                 # 버튼에 이름 표시(끄면 아이콘만)
    font_scale: float = 1.0                    # 앱 전체 글자 크기 (Ctrl + = / - / 0)
    note_start_mode: str = "last"              # 앱을 켤 때 노트 화면: last(마지막으로 연 노트) | none(열지 않음) | first(목록의 첫 노트)
    last_note_path: str = ""                   # 사용자가 직접 연 마지막 노트 (자동으로 연 것은 기억하지 않음)

    # 오른쪽 버튼 끌기 스크롤 (Code Tutor·Story Writer와 같은 방식)
    drag_scroll: str = "follow"               # follow(마우스를 내리면 아래로) | grab(종이 잡아끌기) | off
    drag_scroll_speed: float = 1.5            # 끈 거리의 몇 배를 스크롤할지 (1 / 1.5 / 2 / 3)

    def public_dump(self) -> dict:
        """화면·API로 내보낼 설정 — 키 값은 빼고 내보낸다(키 상태는 keystore.status())."""
        return {k: v for k, v in self.model_dump().items() if k not in SECRET_FIELDS}

    def llm_config(self) -> dict:
        """llm.LLM에 넘길 설정 (스타터 키트 llm.py의 이름으로)"""
        return {
            "provider": self.llm_provider if self.llm_provider in LLM_PROVIDERS else "ollama",
            "ollama_url": self.ollama_base_url,
            "ollama_urls": self.ollama_urls or [],
            "ollama_model": self.ollama_model,
            "openai_url": self.openai_base_url,
            "openai_model": self.openai_model,
            "openai_key": self.openai_api_key,
            "gemini_model": self.gemini_model,
            "gemini_key": self.gemini_api_key,
            "anthropic_model": self.anthropic_model,
            "anthropic_key": self.anthropic_api_key,
            "openrouter_model": self.openrouter_model,
            "openrouter_key": self.openrouter_api_key,
        }


def get_active_local_vault_dir(settings: AppSettings | None = None) -> Path:
    if settings is None:
        settings = load_settings()
    custom_path = (settings.local_vault_path or "").strip()
    if custom_path:
        # 지정한 폴더가 지금 안 보여도(Drive 데스크톱·외장·네트워크 드라이브가 아직 연결 전) 기본 폴더로 바꾸지 않는다.
        # 예전엔 조용히 data/vault_cache로 넘어가 '설정이 초기화'된 것처럼 보였고, 색인도 볼트가 바뀐 줄 알고 다 지웠다(2026-10-29)
        p = Path(custom_path).expanduser()
        try:
            return p.resolve() if p.exists() else p
        except OSError:
            return p
    VAULT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return VAULT_CACHE_DIR.resolve()


def vault_missing(settings: "AppSettings | None" = None) -> bool:
    """지정한 볼트 폴더가 지금 안 보이나"""
    p = get_active_local_vault_dir(settings)
    try:
        return not p.is_dir()
    except OSError:
        return True


def _fix_moved_paths(data: dict) -> bool:
    """앱 폴더를 옮기면 data/ 안을 가리키던 절대 경로가 옛 폴더를 가리킨다 → 지금 폴더의 data/로 바로잡는다."""
    changed = False
    cred = data.get("gdrive_credentials_path") or ""
    if cred and Path(cred).name == DEFAULT_GDRIVE_CREDENTIALS.name and not Path(cred).exists() \
            and Path(cred).parent.name == "data" and Path(cred) != DEFAULT_GDRIVE_CREDENTIALS:
        data["gdrive_credentials_path"] = str(DEFAULT_GDRIVE_CREDENTIALS)
        changed = True
    vault = data.get("local_vault_path") or ""
    if vault and Path(vault).name == VAULT_CACHE_DIR.name and Path(vault).parent.name == "data" \
            and not Path(vault).exists():
        data["local_vault_path"] = str(VAULT_CACHE_DIR)
        changed = True
    return changed


_OLD_GESTURE_KEYS = (
    "mouse_gesture_enabled", "mouse_gesture_mode", "mouse_gesture_invert_direction", "mouse_pan_vertical_direction",
    "mouse_pan_horizontal_direction", "mouse_gesture_scroll_speed", "mouse_gesture_threshold", "mouse_gesture_show_trail",
    "gesture_left_action", "gesture_right_action", "gesture_up_action", "gesture_down_action",
)


def _migrate_drag_scroll(data: dict) -> bool:
    """예전 우클릭 제스처 설정 → drag_scroll. 방향만 옮기고 배율은 다른 앱과 같은 1.5배로 시작한다
    (예전 엔진은 여러 칸을 함께 움직여 같은 배율도 훨씬 세게 느껴졌다). 바뀌었으면 True"""
    if not any(k in data for k in _OLD_GESTURE_KEYS):
        return False
    if "drag_scroll" not in data:
        if data.get("mouse_gesture_enabled") is False or data.get("mouse_pan_vertical_direction") == "disabled":
            data["drag_scroll"] = "off"
        elif data.get("mouse_pan_vertical_direction") == "scroll":   # 예전 '반전' = 마우스 방향으로 스크롤
            data["drag_scroll"] = "follow"
        else:
            data["drag_scroll"] = "grab"
    for k in _OLD_GESTURE_KEYS:
        data.pop(k, None)
    return True


def load_settings() -> AppSettings:
    data = {}
    if SETTINGS_FILE.exists():
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print(f"[Config] 설정 로드 실패, 기본값 사용: {e}")
            data = {}
    rewrite = not SETTINGS_FILE.exists()
    if data.get("sync_provider") == "local_mock":
        data["sync_provider"] = "local_vault"
    if data.get("embedding_provider") == "chromadb_default":
        data["embedding_provider"] = "local"
    if data.get("system_prompt") in prompts.OLD_RAG_SYSTEMS:   # 손대지 않은 예전 기본 프롬프트 → 새 기본(이름 Hearth)
        data["system_prompt"] = prompts.DEFAULT_RAG_SYSTEM
        rewrite = True
    rewrite |= _migrate_drag_scroll(data)
    if SETTINGS_FILE.exists() and int(data.get("ai_scroll_rev") or 0) < 1:
        # 예전 기본(follow)은 답의 끝만 보여 줘 질문·첫 부분을 놓쳤다(사용자 요청) → 한 번 hold로
        data["ai_scroll"], data["ai_scroll_rev"] = "hold", 1
        rewrite = True
    rewrite |= keystore.migrate_plain(data)   # 예전 판의 평문 키 → 자격 증명 관리자
    rewrite |= _fix_moved_paths(data)
    # keyring이 없어 옮기지 못한 키는 data에 남아 있다 → 그 값을 쓰고, 나머지는 자격 증명 관리자에서
    keys = keystore.all_keys()
    for name in SECRET_FIELDS:
        if not data.get(name):
            data[name] = keys.get(name, "")
    try:
        settings = AppSettings(**data)
    except Exception as e:
        print(f"[Config] 설정 형식 오류, 기본값 사용: {e}")
        settings = AppSettings(**{k: keys.get(k, "") for k in SECRET_FIELDS})
    if rewrite:
        save_settings(settings)
    return settings


_save_lock = threading.Lock()


def save_settings(settings: AppSettings) -> None:
    """키는 빼고 저장한다. 쓰다가 끊겨도 설정 파일이 깨지지 않게 임시 파일에 쓴 뒤 바꿔 끼운다."""
    data = settings.model_dump()
    for name in SECRET_FIELDS:
        # 자격 증명 관리자(또는 환경변수)에 있는 값이면 빼고, 거기 넣지 못한 값(keyring 없음 등)만 남긴다 — 키를 잃지 않게
        v = data.get(name)
        if not v or v == keystore.get(name)[0]:
            data.pop(name, None)
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    with _save_lock:   # 두 요청이 같은 임시 파일을 동시에 쓰면 한쪽의 바꿔 끼우기가 실패한다(500)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp.replace(SETTINGS_FILE)
