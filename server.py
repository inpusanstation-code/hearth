from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import importlib.util
import json
import re
import sys
from pathlib import Path
import threading
import time
import win_titlebar
import uuid
from typing import Any, List, Dict, Optional
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel
from apscheduler.schedulers.background import BackgroundScheduler
import uvicorn

import chat_store
import keystore
import model_setup
import link_store
import mobile_link
import llm
import prompts
from config import BASE_DIR, DATA_DIR, VAULT_CACHE_DIR, AppSettings, SECRET_FIELDS, load_settings, save_settings, get_active_local_vault_dir, vault_missing
from cloud_sync import CloudSyncManager, SyncedFileEvent, extra_sources
from document_extractor import SUPPORTED_EXTENSIONS, read_document_content
from rag_engine import HybridRAGEngine, embed_signature, provider_label
import rag_engine as rag_engine_module

BASE_DIR = Path(__file__).resolve().parent
UI_HTML_PATH = BASE_DIR / "ui" / "index.html"
MOBILE_HTML_PATH = BASE_DIR / "ui" / "mobile.html"

sync_manager = CloudSyncManager()
rag_engine = HybridRAGEngine()
scheduler = BackgroundScheduler()
sync_lock = threading.Lock()

last_sync_summary = {
    "upserted_files": 0,
    "deleted_files": 0,
    "indexed_chunks": 0,
    "total_db_chunks": 0,
    "note_count": 0,
    "pending_files": 0,
    "total_files": 0,       # 볼트의 문서 수 (색인 진행률 = total - pending)
    "syncing": False,       # 지금 색인하는 중인가 (화면 아래 진행 표시)
    "waiting_model": False, # 검색 모델을 받는 중이라 색인을 미뤄 둠
    "last_sync_time": "대기 중",
    "last_error": None,
}


# ---------- 모바일용 색인 내보내기 (portable_index.py) ----------
EXPORT_STATE = {"state": "idle", "path": "", "count": 0, "size": 0, "time": "", "error": ""}
_index_dirty = {"v": False}   # 마지막 내보내기 뒤 색인이 바뀌었나(자동 내보내기용)


def mobile_index_path(settings=None) -> Path:
    import portable_index
    s = settings or load_settings()
    d = (s.mobile_index_dir or "").strip()
    return (Path(d).expanduser() if d else DATA_DIR / "export") / portable_index.FILE_NAME


def export_mobile_index_job():
    settings = load_settings()
    EXPORT_STATE.update(state="exporting", error="")
    try:
        from cloud_sync import extra_sources
        info = rag_engine.export_portable_index(mobile_index_path(settings),
                                                ["(기본 볼트)"] + [s["name"] for s in extra_sources(settings) if s["enabled"]])
        EXPORT_STATE.update(state="done", path=info["path"], count=info["count"], size=info["size"], time=info["created"])
        _index_dirty["v"] = False
    except Exception as e:
        EXPORT_STATE.update(state="error", error=str(e))


def request_mobile_export() -> None:
    if scheduler.running:
        scheduler.add_job(export_mobile_index_job, "date", run_date=datetime.now(), id="mobile_export_job", replace_existing=True)


def _embed_device() -> str:
    try:
        import embedder
        return embedder.device()
    except Exception:
        return ""


def _needs_local_model(settings=None) -> bool:
    """지금 임베딩이 Hearth가 받아 두는 모델(한국어 local_ko·예전 local)을 쓰나"""
    s = settings or load_settings()
    return model_setup.wanted(s.embedding_provider) is not None


def request_sync(force_full: bool = False) -> None:
    """색인을 뒤에서 돌리게 예약한다 — 요청(설정 저장·동기화 버튼)은 바로 돌려준다.
    예전엔 요청 안에서 색인을 끝까지 돌려, 큰 볼트나 모델 내려받기 중엔 화면이 '진행 중'으로 멈춰 있었다."""
    if not scheduler.running:
        return
    scheduler.add_job(scheduled_sync_job, "date", run_date=datetime.now(), kwargs={"force_full": force_full},
                      id="full_reindex_job" if force_full else "manual_sync_job", replace_existing=True)


def _apply_events(events):
    """노트 저장·업로드·연결 등에서 바로 색인할 때. 검색 모델이 아직 없으면 기다리지 않고(요청이 멈추지 않게)
    그 파일을 '다시 색인할 것'으로 표시만 해 둔다 — 모델이 준비되면 뒤의 색인이 가져간다. 지우기는 모델 없이도 바로 한다."""
    if _needs_local_model() and not model_setup.model_ready():
        mt = sync_manager.state.get("local_mtimes", {})
        for ev in events:
            if ev.action != "delete":
                mt.pop(ev.file_id, None)
        sync_manager.state["local_mtimes"] = mt
        sync_manager._save_state()
        deletes = [ev for ev in events if ev.action == "delete"]
        stats = rag_engine.apply_sync_events(deletes) if deletes else {}
        last_sync_summary["waiting_model"] = True
        _index_dirty["v"] = True
        return {k: v for k, v in stats.items() if k in ("deleted_files", "total_db_chunks")}
    _index_dirty["v"] = True
    stats = rag_engine.apply_sync_events(events)
    rag_engine.request_warm_up()   # 바뀐 색인으로 검색·문서 위주 그래프 준비를 미리
    _feed_triggers(events)
    return stats


# ---------- ⚡ 자동 실행(triggers.py) ----------
triggers = None   # LangGraph 패키지가 있고 켤 때 불러온다(_start_triggers)


def _feed_triggers(events, pending: int = 0, full: bool = False):
    """색인한 문서를 자동 실행에 알린다. 한꺼번에 많이(전체 재색인·처음 색인) 하는 중이면 문서 조건은 건너뛴다"""
    if not triggers:
        return
    docs = [ev.rel_path for ev in events if ev.action != "delete" and ev.rel_path]
    if docs:
        triggers.feed("doc", docs, bulk=full or len(docs) + pending > triggers.BULK)


def _python_exe() -> str:
    exe = sys.executable
    cand = Path(exe).with_name("python.exe")
    return str(cand) if exe.lower().endswith("pythonw.exe") and cand.exists() else exe


def _trigger_agent(prompt: str, doc: str = "") -> Dict[str, Any]:
    """문서 조건이면 그 문서를 먼저 읽고 시작한다(찾기부터 하면 다른 문서를 집을 수 있다)"""
    from graph_rag import agent
    return agent.run(rag_engine, sync_manager, prompt, load_settings(),
                     first={"tool": "read", "args": {"path": doc}} if doc else None)


def _trigger_save(rel_path: str, content: str) -> str:
    events = sync_manager.save_local_note(rel_path, content, load_settings())
    last_sync_summary.update(_apply_events(events))
    return events[-1].rel_path


def _trigger_file(rel_path: str) -> str:
    try:
        return str(sync_manager._resolve_safe_note_path(rel_path, get_active_local_vault_dir(load_settings())))
    except Exception:
        return ""


def _start_triggers():
    global triggers
    if triggers or not graph_ready():
        return
    try:
        import triggers as mod
        mod.start(_trigger_agent, _trigger_save, _python_exe, lambda: get_active_local_vault_dir(load_settings()), _trigger_file)
        triggers = mod
    except Exception as e:
        print(f"[Triggers] 자동 실행을 켜지 못했습니다: {e}")


def _on_model_ready():
    """검색 모델을 다 받으면 미뤄 둔 색인을 바로 시작"""
    last_sync_summary["waiting_model"] = False
    request_sync(False)


_note_count_at = {"t": 0.0}   # 색인 중 문서 수를 마지막으로 센 시각(scheduled_sync_job)


def scheduled_sync_job(force_full: bool = False):
    global last_sync_summary
    acquired = sync_lock.acquire(blocking=force_full)
    if not acquired:
        return
    try:
        # 검색 모델이 아직 없으면 색인하지 않는다(그사이 ChromaDB가 몰래 79MB를 받으며 멈추던 문제). 문서 목록은 그대로 보인다
        if _needs_local_model() and not model_setup.model_ready():
            last_sync_summary["waiting_model"] = True
            last_sync_summary["note_count"] = len(sync_manager.list_local_notes())
            model_setup.start_background_download()
            return
        last_sync_summary["waiting_model"] = False
        last_sync_summary["syncing"] = True
        # 색인을 만든 모델과 지금 설정이 다르면 전체를 다시(모델을 받는 사이 앱을 껐다 켜도 이어서 맞춘다)
        if rag_engine.index_signature() != embed_signature(load_settings()):
            force_full = True
        if force_full:
            rag_engine.reset_collection()
        events = sync_manager.sync_now(force_full=force_full)
        if events:
            stats = rag_engine.apply_sync_events(events)
            last_sync_summary.update(stats)
            _index_dirty["v"] = True
            _feed_triggers(events, getattr(sync_manager, "pending_local_count", 0), force_full)
        else:
            last_sync_summary["total_db_chunks"] = rag_engine.get_chunk_count()
        # 문서 수(화면이 목록을 다시 받을지 보는 값) — 색인 묶음마다 문서 목록 전체를 만들면(파일마다 stat·캐시 확인) 묶음 수 × 볼트 크기로 늘었다
        # (6천 문서: 한 번 0.2초 × 묶음 600 = 2분, 1만 9천이면 20분 넘게). 색인이 이어지는 동안엔 15초에 한 번만, 끝나면 바로
        now = time.time()
        if not getattr(sync_manager, "pending_local_count", 0) or now - _note_count_at["t"] >= 15:
            last_sync_summary["note_count"] = len(sync_manager.list_local_notes())
            _note_count_at["t"] = now
        last_sync_summary["pending_files"] = getattr(sync_manager, "pending_local_count", 0)
        last_sync_summary["total_files"] = getattr(sync_manager, "total_local_count", 0)
        last_sync_summary["last_sync_time"] = sync_manager.state.get("last_sync_time", "방금 전")
        last_sync_summary["last_error"] = sync_manager.last_error

        # 색인이 다 끝나면 검색 준비(정확 검색 벡터 다시 읽기)를 미리 — 끝난 뒤 첫 질문이 몇 초 기다리지 않게
        if events and not getattr(sync_manager, "pending_local_count", 0):
            rag_engine.request_warm_up(0.5)
            if triggers:
                triggers.feed("index_done")
        # 색인이 다 끝났고 바뀐 게 있으면 모바일용 색인도 새로(설정에서 켰을 때)
        if (_index_dirty["v"] and not getattr(sync_manager, "pending_local_count", 0)
                and load_settings().mobile_index_auto and EXPORT_STATE["state"] != "exporting"):
            request_mobile_export()

        if getattr(sync_manager, "pending_local_count", 0) > 0 and scheduler.running:
            try:
                scheduler.add_job(
                    scheduled_sync_job,
                    "date",
                    run_date=datetime.now() + timedelta(seconds=0.3),   # 예전 2초 쉼은 600여 개 문서에서 2분 넘게 그냥 기다렸다
                    id="progressive_batch_sync_job",
                    replace_existing=True,
                )
            except Exception:
                pass
    except Exception as e:
        last_sync_summary["last_error"] = str(e)
    finally:
        # 남은 문서가 있으면 2초 뒤 다음 묶음이 이어진다 — 그동안도 '색인 중'으로 보이게
        last_sync_summary["syncing"] = bool(last_sync_summary.get("pending_files"))
        sync_lock.release()


def _migrate_code_chunks() -> int:
    """코드 조각 나누기를 바꾼 형식(코틀린 fun 등, note_parser.CODE_CHUNK_EXTS)의 파일만 다시 색인하게 — 전체 재색인(CHUNKER_VERSION) 대신.
    색인 기록에서 그 파일들의 수정 시각을 지우면 다음 색인이 바뀐 파일로 보고 다시 조각 낸다(글이 같은 조각은 임베딩 캐시). 한 번만(code_chunk_rev)"""
    try:
        from note_parser import CODE_CHUNK_EXTS, CODE_CHUNK_REV
        st = sync_manager.state
        if int(st.get("code_chunk_rev", 1)) >= CODE_CHUNK_REV:
            return 0
        mt = st.get("local_mtimes", {})
        drop = [k for k in mt if k.lower().endswith(CODE_CHUNK_EXTS)]
        for k in drop:
            mt.pop(k, None)
        st["local_mtimes"] = mt
        st["code_chunk_rev"] = CODE_CHUNK_REV
        sync_manager._scan = None   # 다음 색인이 새로 훑게(다시 쓰는 훑기 결과로는 이 파일들을 못 본다)
        if hasattr(sync_manager, "_queue"):
            sync_manager._queue = None
        sync_manager._save_state()
        if drop:
            print(f"[Index] 코드 조각 판 {CODE_CHUNK_REV}: {len(drop)}개 파일만 다시 색인합니다(코틀린 fun 등).")
        return len(drop)
    except Exception as e:
        print(f"[WARN] code chunk migration: {e}")
        return 0


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = load_settings()
    _migrate_code_chunks()
    model_setup.ON_READY = _on_model_ready
    if _needs_local_model(settings):
        model_setup.start_background_download()   # 없으면 뒤에서 받는다(화면 아래 진행률)
    threading.Thread(target=rag_engine.warm_up, name="search-warm-up", daemon=True).start()
    try:
        import updater
        updater.start_background()   # 🔔 GitHub에 새 버전이 있는지(켤 때 + 30분마다)
    except Exception:
        pass
    scheduler.add_job(
        scheduled_sync_job,
        "date",
        run_date=datetime.now() + timedelta(seconds=1),
        id="initial_sync_job",
        replace_existing=True,
    )
    scheduler.add_job(
        scheduled_sync_job,
        "interval",
        seconds=max(15, settings.sync_interval_seconds),
        id="cloud_sync_job",
        replace_existing=True,
    )
    scheduler.start()
    _start_triggers()   # ⚡ 자동 실행(패키지가 있을 때만)
    try:
        mobile_link.apply(_app)   # 📱 휴대폰 연결을 켜 두었으면 휴대폰용 입구(0.0.0.0:8766)도 연다
    except Exception as e:
        print(f"[Mobile] 휴대폰용 입구를 열지 못했습니다: {e}")
    yield
    mobile_link.stop_listener()
    scheduler.shutdown(wait=False)


# CORS는 열지 않는다: 화면은 같은 주소(/)에서 뜨므로 필요 없고, 열어 두면 아무 웹사이트나
# 이 PC의 127.0.0.1:8765로 노트를 읽어 갈 수 있다. (모바일 앱은 브라우저가 아니라 CORS와 상관없다)
app = FastAPI(title="Hearth API", lifespan=lifespan)
chat_stops: Dict[str, threading.Event] = {}   # 스트리밍 답변 id → 멈춤


@app.middleware("http")
async def mobile_guard(request: Request, call_next):
    """휴대폰용 포트·이 PC 밖에서 온 요청은 짝지은 기기 토큰이 있어야 하고, 휴대폰용 API만 쓸 수 있다(mobile_link.guard).
    데스크톱 창(127.0.0.1:8765)은 예전처럼 그대로."""
    blocked = mobile_link.guard(request.method, request.url.path, request.headers, dict(request.query_params), request.scope)
    if blocked:
        code, msg = blocked
        if code == 307:
            return RedirectResponse(msg, status_code=307)
        return JSONResponse({"detail": msg}, status_code=code)
    return await call_next(request)


def _with_saved_secrets(s: AppSettings) -> AppSettings:
    """화면이 보낸 설정에는 키가 비어 있다(키는 화면에 내려보내지 않으므로) → 저장된 키로 채운다.
    화면에서 시험 삼아 새 키를 넣었으면 그 값을 그대로 쓴다(저장 전 연결 시험)."""
    saved = load_settings()
    for name in SECRET_FIELDS:
        if not (getattr(s, name, "") or "").strip():
            setattr(s, name, getattr(saved, name, ""))
    return s


class ChatRequest(BaseModel):
    question: str
    top_k: int = 4
    mode: str = "rag"
    tag_filter: Optional[str] = None
    history: Optional[List[Dict[str, str]]] = None
    chat_id: Optional[str] = None      # 이 대화에 질문·답을 저장한다(없으면 저장하지 않음)
    scope: Optional[Dict[str, Any]] = None   # 💡 아이디어 발굴 범위 {folders, tags, paths}
    temperature: Optional[float] = None      # 💡 아이디어 발굴 창의성


class SyncRequest(BaseModel):
    force_full: bool = False


class QuickNoteRequest(BaseModel):
    file_name: str
    content: str
    previous_path: Optional[str] = None


class DocumentAnalyzeRequest(BaseModel):
    path: Optional[str] = None
    rel_path: Optional[str] = None
    mode: str = "summary"
    custom_prompt: Optional[str] = ""
    save_as_note: bool = False
    job_id: str = ""   # 흘려 받기에서 멈춤(/api/chat/stop의 id)


@app.get("/favicon.ico")
def favicon():
    return FileResponse(BASE_DIR / "hearth.ico", media_type="image/x-icon")


@app.get("/hearth.svg")
def app_icon_svg():
    return FileResponse(BASE_DIR / "ui" / "hearth.svg", media_type="image/svg+xml",
                        headers={"Cache-Control": "max-age=86400"})


@app.get("/", response_class=HTMLResponse)
def serve_ui():
    if UI_HTML_PATH.exists():
        return HTMLResponse(
            content=UI_HTML_PATH.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
        )
    return HTMLResponse(content="<h1>UI file not found</h1>", status_code=404)


# ---------- 📱 휴대폰 화면 (ui/mobile.html, mobile_link.py) ----------
_NO_STORE = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}


@app.get("/hearth.png")
def app_icon_png():
    return FileResponse(BASE_DIR / "ui" / "hearth.png", media_type="image/png",
                        headers={"Cache-Control": "max-age=86400"})


@app.get("/m", response_class=HTMLResponse)
@app.get("/m/", response_class=HTMLResponse)
def serve_mobile_ui():
    if MOBILE_HTML_PATH.exists():
        return HTMLResponse(MOBILE_HTML_PATH.read_text(encoding="utf-8"), headers=_NO_STORE)
    return HTMLResponse("<h1>mobile UI not found</h1>", status_code=404)


@app.get("/m/manifest.webmanifest")
def mobile_manifest():
    return JSONResponse({
        "name": "Hearth", "short_name": "Hearth", "lang": "ko",
        "description": "내 노트에 묻는 AI — 데스크톱 Hearth와 연결",
        "start_url": "/m", "scope": "/m", "display": "standalone",
        "background_color": "#1e1e1e", "theme_color": "#1e1e1e",
        "icons": [{"src": "/hearth.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                  {"src": "/hearth.svg", "sizes": "any", "type": "image/svg+xml"}],
    }, media_type="application/manifest+json")


@app.get("/m/sw.js")
def mobile_service_worker():
    # 화면 파일만 들고 있다가 PC에 닿지 않을 때 보여 준다(데이터는 늘 PC에서). HTTPS(또는 localhost)에서만 등록된다
    js = """const C='hearth-m-1';
self.addEventListener('install',e=>{self.skipWaiting();e.waitUntil(caches.open(C).then(c=>c.addAll(['/m','/hearth.png'])).catch(()=>{}))});
self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));
self.addEventListener('fetch',e=>{const u=new URL(e.request.url);
 if(e.request.method!=='GET'||u.pathname.startsWith('/api/'))return;
 e.respondWith(fetch(e.request).then(r=>{if(r.ok&&(u.pathname==='/m'||u.pathname==='/hearth.png')){const k=r.clone();caches.open(C).then(c=>c.put(u.pathname,k))}return r})
  .catch(()=>caches.match(u.pathname)))});"""
    return HTMLResponse(js, media_type="text/javascript", headers={**_NO_STORE, "Service-Worker-Allowed": "/m"})


class MobilePairRequest(BaseModel):
    code: str
    name: str = ""


class MobileLinkRequest(BaseModel):
    enabled: Optional[bool] = None
    port: Optional[int] = None


@app.get("/api/mobile/ping")
def mobile_ping():
    """휴대폰이 주소가 맞는지(이게 Hearth인지) 확인 — 토큰 없이"""
    return {"app": "hearth", "ok": True}


@app.post("/api/mobile/pair")
def mobile_pair(req: MobilePairRequest, request: Request):
    try:
        r = mobile_link.pair(req.code, req.name)
        # 안드로이드 앱은 이 PC의 다른 주소(같은 Wi-Fi·Tailscale)도 기억해 두었다가, 하나가 안 닿으면 다른 주소로 찾아간다
        r["port"] = request.url.port or 80
        r["addresses"] = [a["ip"] for a in mobile_link.local_addresses()]
        return {"ok": True, **r}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    return auth[7:].strip() if auth.lower().startswith("bearer ") else ""


# ---------- 📲 휴대폰 폴더 → PC (사용자: "폰에서는 PC 걸 볼 수 있는데 PC에서는 폰 걸 못 본다") ----------
# 휴대폰 앱(v1.14~)이 고른 폴더의 문서를 볼트 '휴대폰 문서/<기기 이름>/' 아래로 그대로 보낸다(같은 경로, 바뀐 것만, 휴대폰에서 없어진 건 PC 휴지통으로).
# 이 폴더는 휴대폰 것을 비춰 두는 곳 — PC에서 고친 것은 다음 동기화 때 휴대폰 판으로 덮일 수 있다.
PHONE_MIRROR = "휴대폰 문서"
PHONE_MAX_BYTES = 300 * 1024 * 1024


def _phone_root(request: Request) -> Path:
    dev = mobile_link.check_token(_bearer(request))
    if not dev:
        raise HTTPException(401, "짝지은 기기만 보낼 수 있습니다.")
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", (dev.get("name") or "휴대폰").strip()).strip(". ") or "휴대폰"
    return get_active_local_vault_dir(load_settings()) / PHONE_MIRROR / name[:60]


def _phone_file(root: Path, rel: str) -> Path:
    rel = (rel or "").replace("\\", "/").strip("/")
    parts = [x for x in rel.split("/") if x]
    if not parts or any(x in (".", "..") or x.startswith(".") for x in parts) or ":" in rel:
        raise HTTPException(400, "잘못된 경로입니다.")
    if Path(parts[-1]).suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise HTTPException(400, "Hearth가 읽지 않는 형식입니다.")
    p = (root / "/".join(parts)).resolve()
    if root.resolve() not in p.parents:
        raise HTTPException(400, "잘못된 경로입니다.")
    return p


@app.get("/api/mobile/phone-files")
def phone_files_list(request: Request):
    root = _phone_root(request)
    out = []
    if root.is_dir():
        for f in root.rglob("*"):
            if f.is_file() and not any(x.startswith(".") for x in f.relative_to(root).parts):
                st = f.stat()
                out.append({"path": f.relative_to(root).as_posix(), "size": st.st_size, "mtime": int(st.st_mtime * 1000)})
    return {"root": f"{PHONE_MIRROR}/{root.name}", "files": out}


@app.put("/api/mobile/phone-files")
async def phone_file_put(request: Request, path: str = Query(...), mtime: int = Query(0)):
    root = _phone_root(request)
    p = _phone_file(root, path)
    data = await request.body()
    if len(data) > PHONE_MAX_BYTES:
        raise HTTPException(413, "파일이 너무 큽니다(300MB까지).")
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".hearth-part")
    tmp.write_bytes(data)
    tmp.replace(p)
    if mtime > 0:   # 휴대폰 파일의 수정 시각을 그대로 — 다음 동기화에서 '바뀐 것'을 크기·시각으로 가린다
        import os
        os.utime(p, (mtime / 1000, mtime / 1000))
    return {"ok": True, "path": path, "size": len(data)}


@app.delete("/api/mobile/phone-files")
def phone_file_delete(request: Request, path: str = Query(...)):
    root = _phone_root(request)
    p = _phone_file(root, path)
    if p.exists():
        from cloud_sync import _move_to_trash
        try:
            _move_to_trash(p)
        except ValueError as e:
            raise HTTPException(500, str(e))
        d = p.parent   # 비게 된 폴더는 걷는다
        while d != root and d.is_dir() and not any(d.iterdir()):
            d.rmdir(); d = d.parent
    return {"ok": True}


@app.post("/api/mobile/phone-files/done")
def phone_files_done(request: Request):
    """다 보냈으면 색인(바뀐 것만) — 파일마다 하지 않고 한 번에"""
    _phone_root(request)
    sync_manager._notes_cache = None
    request_sync()
    return {"ok": True}


@app.get("/api/mobile/me")
def mobile_me(request: Request):
    return {"ok": True, "device": mobile_link.check_token(_bearer(request))}


@app.post("/api/mobile/unpair")
def mobile_unpair(request: Request):
    """휴대폰에서 '연결 끊기' — 그 기기를 목록에서 뺀다"""
    dev = mobile_link.check_token(_bearer(request))
    if dev:
        mobile_link.remove_device(dev["id"])
    return {"ok": True}


@app.get("/api/mobile/status")
def mobile_status():
    """휴대폰 화면 위쪽 상태: 데스크톱 상태 중 휴대폰에 필요한 것만(설정·키 상태는 보내지 않는다)"""
    settings = load_settings()
    return {
        "ai_label": provider_label(settings),
        "note_count": last_sync_summary.get("note_count", 0),
        "chunks": rag_engine._cached_chunk_count,
        "syncing": bool(last_sync_summary.get("syncing")),
        "last_sync_time": last_sync_summary.get("last_sync_time", ""),
        "work": _live_work(),
        "model": {"ready": model_setup.model_ready(), "needed": _needs_local_model(settings),
                  "state": model_setup.STATE.get("state", ""),
                  "percent": int(100 * model_setup.STATE.get("done", 0) / model_setup.STATE["total"]) if model_setup.STATE.get("total") else 0},
        "vault_missing": vault_missing(settings),
        "top_k": settings.top_k,
    }


# 아래는 데스크톱 화면(설정 → 📱 휴대폰 연결)만 — 휴대폰 토큰으로는 막힌다(mobile_link.ALLOWED에 없음)
@app.get("/api/mobile/link")
def mobile_link_info():
    d = mobile_link.config()
    st = mobile_link.listener_state()
    return {"enabled": d["enabled"], "port": d["port"], "listener": st,
            "addresses": mobile_link.local_addresses(), "devices": mobile_link.devices(),
            "pair": mobile_link.pair_state()}


@app.post("/api/mobile/link")
def mobile_link_update(req: MobileLinkRequest):
    try:
        mobile_link.set_config(req.enabled, req.port)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if req.port is not None:
        mobile_link.stop_listener()   # 포트를 바꾸면 새 포트로 다시 연다
    mobile_link.apply(app)
    if not mobile_link.config()["enabled"]:
        mobile_link.cancel_pair()
    return mobile_link_info()


@app.post("/api/mobile/pair-code")
def mobile_pair_code():
    if not mobile_link.config()["enabled"]:
        raise HTTPException(status_code=400, detail="먼저 휴대폰 연결을 켜세요.")
    return mobile_link.new_pair_code()


@app.delete("/api/mobile/devices/{dev_id}")
def mobile_device_remove(dev_id: str):
    if not mobile_link.remove_device(dev_id):
        raise HTTPException(status_code=404, detail="그 기기를 찾을 수 없습니다.")
    return {"ok": True, "devices": mobile_link.devices()}


def _live_work() -> Dict[str, Any]:
    """색인 진행을 문서 한 개 단위로: 묶음(10개)이 끝날 때만 바뀌던 수를 읽기·색인 단계마다 바로 센다"""
    total = getattr(sync_manager, "total_local_count", 0) or last_sync_summary.get("total_files", 0)
    outside = getattr(sync_manager, "pending_local_count", 0)
    syncing = bool(last_sync_summary.get("syncing"))
    b = sync_manager.batch
    prog = rag_engine.progress
    phase, file = "", ""
    if syncing and sync_manager.current_file:
        phase, file = "reading", sync_manager.current_file
    elif syncing and prog.get("file"):
        phase, file = "indexing", prog["file"]
    if syncing:
        in_batch_done = prog.get("i", 0) if phase == "indexing" else 0
        done = max(0, total - outside - b.get("n", 0) + in_batch_done)
    else:
        done = max(0, total - last_sync_summary.get("pending_files", 0))
    return {"phase": phase, "file": file, "done": min(done, total), "total": total,
            "chunks": rag_engine._cached_chunk_count,
            "indexing_file": sync_manager.current_file, "opening_file": sync_manager.fg_worker.current}


def _folder_warning(p: Path) -> str:
    """색인 폴더로 너무 넓거나 Hearth 폴더를 품은 곳이면 이유(설정 화면 경고), 괜찮으면 ''"""
    try:
        r = p.expanduser().resolve()
    except OSError:
        return ""
    app = BASE_DIR.resolve()
    if r == r.parent:
        return "드라이브 맨 위 폴더입니다 — 드라이브의 모든 문서를 색인합니다."
    try:
        if r == Path.home().resolve():
            return "사용자 폴더 전체입니다 — 문서·다운로드·바탕 화면·프로그램 폴더까지 모두 색인합니다."
    except Exception:
        pass
    if r == app:
        return "Hearth 앱 폴더 자체입니다 — 앱 코드까지 색인합니다(data 폴더는 건너뜀). 문서 폴더를 따로 고르세요."
    if app.is_relative_to(r):
        return "Hearth 앱 폴더를 품은 폴더입니다 — 앱 폴더 안(캐시·대화)은 건너뛰지만, 그 옆 다른 폴더·프로그램까지 모두 색인합니다."
    return ""


def _vault_info(settings: AppSettings, vault_dir: Path) -> Dict[str, Any]:
    """설정 화면: 실제로 색인하는 폴더(기본 볼트 + 켠 자료 소스)와 경고 — 칸이 비어 보여도 실제 값을 알 수 있게"""
    try:
        is_default = vault_dir.resolve() == VAULT_CACHE_DIR.resolve()
    except OSError:
        is_default = False
    srcs = [{"name": s["name"], "path": s["path"], "warn": _folder_warning(Path(s["path"]))}
            for s in extra_sources(settings) if s["enabled"]]
    return {"path": str(vault_dir), "is_default": is_default, "warn": _folder_warning(vault_dir),
            "sources": srcs, "total_files": getattr(sync_manager, "total_local_count", 0)}


@app.get("/api/status")
def get_status():
    settings = load_settings()
    vault_dir = get_active_local_vault_dir(settings)
    last_sync_summary["total_db_chunks"] = rag_engine.get_chunk_count()
    last_sync_summary["last_error"] = sync_manager.last_error
    return {
        "sync": last_sync_summary,
        "settings": settings.public_dump(),
        "vault_path": str(vault_dir),
        "ai_label": provider_label(settings),
        "ai_local": llm.is_local(settings.llm_config()),
        "model": {**model_setup.STATE, "needed": _needs_local_model(settings), "ready": model_setup.model_ready()},
        # 검색 모델을 GPU로 돌리나: 찾은 외장 GPU 이름, 설정상 쓰는지, 실제로 연 곳(GPU/CPU — 아직 안 열었으면 "")
        "gpu": {"name": model_setup.gpu_name(), "use": model_setup.use_gpu(settings.embed_gpu), "device": _embed_device()},
        "mobile_index": {**EXPORT_STATE, "target": str(mobile_index_path(settings))},
        # 지금 뒤에서 하는 일(화면 진행 표시): 문서마다 바로 바뀌는 진행 수, 읽는 중/색인 중인 문서, 사용자가 열어 글을 뽑는 중인 문서
        "work": _live_work(),
        "vault_missing": vault_missing(settings),
        "missing_folders": sync_manager.missing_folders,
        "vault_info": _vault_info(settings, vault_dir),
        "keys": keystore.status(),
        "keyring": keystore.available(),
        "default_system_prompt": prompts.DEFAULT_RAG_SYSTEM,
        # 연결 프로그램으로 연 파일(30초 안) — 창이 막 뜬 때는 evaluate_js보다 화면이 늦게 준비되므로 여기서도 넘긴다
        "open_request": OPEN_REQUEST if OPEN_REQUEST and datetime.now().timestamp() - OPEN_REQUEST.get("ts", 0) < 30 else None,
    }


@app.post("/api/sync")
def trigger_sync(req: Optional[SyncRequest] = None):
    force_full = bool(req and req.force_full)
    request_sync(force_full)   # 뒤에서 — 진행은 /api/status의 sync로 본다
    return {"status": "started", "sync": last_sync_summary}


@app.get("/api/notes")
def list_notes():
    settings = load_settings()
    notes = sync_manager.list_local_notes(settings)
    last_sync_summary["note_count"] = len(notes)

    tag_counts: Dict[str, int] = {}
    nodes = []
    edges = []
    title_to_path: Dict[str, str] = {}

    for n in notes:
        rel_path = n["rel_path"]
        n["origin"] = note_origin(rel_path)
        stem = Path(n["file_name"]).stem
        title_to_path[stem.lower()] = rel_path
        title_to_path[n["title"].lower()] = rel_path
        title_to_path[rel_path.lower()] = rel_path
        title_to_path[n["file_name"].lower()] = rel_path       # [[보고서.pdf]]처럼 확장자까지 쓴 링크
        if n.get("companion_of"):
            continue   # 연결 메모는 그래프에 따로 그리지 않는다(링크·태그는 원본 문서에 합쳐져 있음)

        for t in n.get("tags", []):
            tag_counts[t] = tag_counts.get(t, 0) + 1

        nodes.append(
            {
                "id": rel_path,
                "label": n["title"],
                "file_name": n["file_name"],
                "ext": n.get("ext", ".md"),
                "is_binary": n.get("is_binary", False),
                "tags": n.get("tags", []),
                "link_count": len(n.get("wikilinks", [])),
            }
        )

    for n in notes:
        if n.get("companion_of"):
            continue
        src = n["rel_path"]
        for wl in n.get("wikilinks", []):
            target_key = wl.strip().lower()
            dst = title_to_path.get(target_key) or title_to_path.get(f"{target_key}.md")
            if dst and dst != src:
                edges.append({"source": src, "target": dst})

    sorted_tags = [{"name": k, "count": v} for k, v in sorted(tag_counts.items(), key=lambda x: (-x[1], x[0]))]
    return {
        "notes": notes,
        "tags": sorted_tags,
        "graph": {"nodes": nodes, "edges": edges},
        "vault_path": str(get_active_local_vault_dir(settings)),
    }


@app.get("/api/notes/sheet")
def note_sheet(path: str = Query(...), sheet: int = Query(0, ge=0), offset: int = Query(0, ge=0), limit: int = Query(300, ge=1, le=2000)):
    """표 문서(xlsx·xls·csv·tsv)의 시트·행 그대로 — 읽기 모드가 엑셀처럼 그린다(sheet_view.py). 몇백 행씩 나눠 준다"""
    import sheet_view
    try:
        target = sync_manager._resolve_safe_note_path(path, get_active_local_vault_dir(load_settings()))
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=404, detail=str(e))
    if target.suffix.lower() not in sheet_view.SHEET_EXTS or not target.is_file():
        raise HTTPException(status_code=404, detail="표로 볼 수 없는 문서입니다.")
    try:
        return sheet_view.page(target, sheet, offset, limit)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"표를 읽지 못했습니다: {e}")


class RevealRequest(BaseModel):
    path: str
    folder: bool = False   # 폴더 줄에서: 그 폴더 자체를 연다


# ---------- Windows '연결 프로그램'으로 연 파일 (win_assoc.py · Hearth.exe) ----------
WINDOW = None          # start.py가 창을 만든 뒤 넣는다(앞으로 가져오기·화면에 바로 알리기)
OPEN_REQUEST: Dict[str, Any] = {}
RECEIVED_DIR = "받은 문서"


class OpenExternalRequest(BaseModel):
    path: str


def _external_rel(src: Path, settings: AppSettings):
    """볼트·자료 소스 안의 파일이면 그 앱 경로, 밖이면 기본 볼트 '받은 문서/'에 복사한 경로(같은 파일이면 다시 쓰지 않음)"""
    import shutil
    vault = get_active_local_vault_dir(settings)
    sync_manager.refresh_sources(settings)
    try:
        return sync_manager._rel_of(src, vault), False
    except ValueError:
        pass
    dest_dir = vault / RECEIVED_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    n = 2
    while dest.exists():
        try:
            same = dest.stat().st_size == src.stat().st_size and dest.read_bytes() == src.read_bytes()
        except OSError:
            same = False
        if same:
            break
        dest = dest_dir / f"{src.stem} ({n}){src.suffix}"
        n += 1
    if not dest.exists():
        shutil.copy2(src, dest)
        sync_manager._notes_cache = None
        request_sync()
    return dest.relative_to(vault).as_posix(), True


def _focus_window(req: Dict[str, Any]) -> None:
    w = WINDOW
    if w is None:
        return
    try:
        w.restore()
    except Exception:
        pass
    try:
        w.show()
        w.on_top = True      # Windows는 다른 프로그램이 앞에 있으면 창을 앞으로 못 가져오게 한다 → 잠깐 맨 위로
        threading.Timer(0.4, lambda: setattr(w, "on_top", False)).start()
    except Exception:
        pass
    try:
        w.evaluate_js(f"window.hearthOpenExternal && window.hearthOpenExternal({json.dumps(req, ensure_ascii=False)})")
    except Exception:
        pass


class RunHtmlRequest(BaseModel):
    path: str
    browser: bool = False   # 기본 브라우저로


RUN_WINDOWS: List[Any] = []


@app.post("/api/notes/run")
def note_run_html(request: Request, req: RunHtmlRequest):
    """▶ 실행해서 보기(2026-11-20): 스크립트가 든 HTML을 따로 창에서 실제로 돌린다.
    file:// 주소로 열어 앱(127.0.0.1:8765)과 출처가 다르다 — 그 페이지의 스크립트는 노트·설정·키 API의 답을 읽을 수 없다.
    같은 폴더의 CSS·그림·스크립트는 상대 경로로 그대로. 이 PC 화면에서만(휴대폰 ALLOWED에 없음)."""
    import os as _os
    import sys as _sys
    if mobile_link.needs_token(request.scope):
        raise HTTPException(403, "이 PC에서만")
    try:
        target = sync_manager._resolve_safe_note_path(req.path, get_active_local_vault_dir(load_settings()))
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(404, str(e))
    if not target.is_file() or target.suffix.lower() not in (".html", ".htm", ".xhtml", ".svg"):
        raise HTTPException(400, "HTML 파일만 실행해서 볼 수 있습니다.")
    url = target.resolve().as_uri()
    if not req.browser and WINDOW is not None:
        try:
            import webview
            RUN_WINDOWS[:] = [w for w in RUN_WINDOWS if getattr(w, "gui", True)]
            w = webview.create_window(f"▶ {target.name} — Hearth", url=url, width=1280, height=820,
                                      min_size=(480, 360), text_select=True, zoomable=True)
            win_titlebar.follow(w)
            RUN_WINDOWS.append(w)
            return {"ok": True, "where": "window"}
        except Exception as e:
            print(f"[WARN] run window failed, opening in browser: {e}")
    try:
        if _sys.platform == "win32":
            _os.startfile(str(target))
        else:
            import webbrowser
            webbrowser.open(url)
    except Exception as e:
        raise HTTPException(500, f"열지 못했습니다: {e}")
    return {"ok": True, "where": "browser"}


class ImportUrlRequest(BaseModel):
    url: str


_CLAUDE_PRIVATE = re.compile(r"^https?://(www\.)?claude\.(ai|com)/", re.I)
_CT_EXT = {"text/html": ".html", "application/xhtml+xml": ".html", "application/pdf": ".pdf", "text/markdown": ".md",
           "text/plain": ".txt", "text/csv": ".csv", "application/epub+zip": ".epub", "image/svg+xml": ".svg",
           "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
           "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx"}
IMPORT_MAX = 60 * 1024 * 1024


@app.post("/api/notes/import-url")
def note_import_url(request: Request, req: ImportUrlRequest):
    """🔗 링크로 가져오기(2026-11-20): 웹 주소의 HTML·PDF·문서를 받아 기본 볼트 '받은 문서/'에 저장하고 색인.
    HTML은 <base href=원래 주소>를 끼워 그 사이트의 CSS·그림이 그대로 보이게(▶ 실행해서 보기도 그대로).
    claude.ai 링크는 내용이 로그인·내부 API 뒤에 있어 받을 수 없다 → 결과물 내려받기 안내.
    이 PC 화면 + 짝지은 휴대폰(PC 연결 모드, mobile_link.ALLOWED — 토큰은 문지기가 확인)."""
    import html as _html
    import requests as _rq
    from urllib.parse import urlparse, unquote
    url = (req.url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        raise HTTPException(400, "http:// 또는 https://로 시작하는 주소를 넣어 주세요.")
    if _CLAUDE_PRIVATE.match(url):
        raise HTTPException(400, "claude.ai 링크는 내용을 직접 받을 수 없습니다(로그인·Claude 내부에서만 그려짐). "
                                 "Claude 대화에서 그 결과물의 ⋯(또는 ⬇) → 내려받기로 .html 파일을 받아 [📤 가져오기]로 넣어 주세요.")
    try:
        r = _rq.get(url, timeout=(10, 60), stream=True, allow_redirects=True, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36 Hearth",
            "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8"})
    except Exception as e:
        raise HTTPException(502, f"주소에 닿지 못했습니다: {e}")
    if r.status_code >= 400:
        raise HTTPException(502, f"사이트가 HTTP {r.status_code}로 답했습니다(로그인이 필요하거나 막힌 페이지일 수 있습니다).")
    data = bytearray()
    for part in r.iter_content(256 * 1024):
        data += part
        if len(data) > IMPORT_MAX:
            raise HTTPException(413, "60MB 넘는 파일은 받지 않습니다.")
    ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
    final = urlparse(r.url)
    path_name = unquote(final.path.rstrip("/").split("/")[-1]) if final.path.strip("/") else ""
    ext = Path(path_name).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        ext = _CT_EXT.get(ct, "")
    if not ext:
        raise HTTPException(400, f"Hearth가 읽지 못하는 형식입니다({ct or '알 수 없음'}).")
    body = bytes(data)
    title = Path(path_name).stem if path_name else ""
    if ext in (".html", ".htm"):
        enc = r.encoding if r.encoding and r.encoding.lower() != "iso-8859-1" else None
        text = body.decode(enc or "utf-8", errors="replace")
        m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        if m and m.group(1).strip():
            title = _html.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
        if "challenge-platform" in text and len(re.sub(r"<[^>]+>", "", text).strip()) < 2000:
            raise HTTPException(502, "사이트가 봇 확인 화면(Cloudflare 등)만 돌려줬습니다 — 브라우저에서 열어 '다른 이름으로 저장'으로 받아 넣어 주세요.")
        if not re.search(r"<base\b", text, re.I):
            tag = f'<base href="{_html.escape(r.url, quote=True)}">'
            text = re.sub(r"(<head[^>]*>)", lambda mm: mm.group(1) + tag, text, count=1, flags=re.I) if re.search(r"<head[^>]*>", text, re.I) else tag + text
        text = f"<!-- Hearth: {r.url} 에서 가져옴 -->\n" + text   # 시각을 넣지 않는다 — 다시 가져와도 같은 내용이면 같은 파일
        body = text.encode("utf-8")
        ext = ".html"
    title = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title or final.netloc).strip(" .")[:80] or "웹 문서"
    vault = get_active_local_vault_dir(load_settings())
    dest_dir = vault / RECEIVED_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{title}{ext}"
    n = 2
    while dest.exists():
        if dest.read_bytes() == body:
            break
        dest = dest_dir / f"{title} ({n}){ext}"
        n += 1
    if not dest.exists():
        dest.write_bytes(body)
        sync_manager._notes_cache = None
        request_sync()
    return {"ok": True, "path": dest.relative_to(vault).as_posix(), "name": dest.name, "url": r.url,
            "has_script": ext == ".html" and bool(re.search(rb"<script\b", body, re.I))}


class TitlebarRequest(BaseModel):
    theme: str


@app.post("/api/ui/titlebar")
def ui_titlebar(request: Request, req: TitlebarRequest):
    """창 제목 줄 색을 화면 테마(dark|light)에 맞춘다 — Windows만(win_titlebar.py), 이 PC 화면에서만"""
    if mobile_link.needs_token(request.scope):
        raise HTTPException(403, "이 PC에서만")
    if req.theme not in ("dark", "light"):
        raise HTTPException(400, "dark 또는 light")
    return {"ok": True, "windows": win_titlebar.apply_all(req.theme)}


class OpenLinkRequest(BaseModel):
    url: str
    save: bool = False   # ⬇ 결과물이 뜨면 바로 볼트에 저장(claude.ai 결과물)


# ---------- ⬇ claude.ai 결과물을 볼트에 (claude_save.py, 휴대폰 앱 v1.23과 같은 방식) ----------
# 링크 창(claude.ai 화면)의 iframe#frame-content src = 결과물 상자 주소(로그인 없이 받힘)를 evaluate_js로 읽어
# 왼쪽 위에 [⬇ Hearth에 저장] 단추를 끼운다. 단추 → 창의 js_api.save() → claude_save.save_to_vault → 본 창이 그 문서를 연다.
_CLAUDE_BTN_JS = r"""(function(){if(document.getElementById('hearth-save'))return 1;var b=document.createElement('button');b.id='hearth-save';
b.textContent='\u2B07 Hearth\uC5D0 \uC800\uC7A5';b.title='\uACB0\uACFC\uBB3C HTML\uC744 Hearth \uBCFC\uD2B8(\uBC1B\uC740 \uBB38\uC11C)\uC5D0 \uC800\uC7A5 \u2014 \uC778\uD130\uB137 \uC5C6\uC774 \u25B6 \uC2E4\uD589\uD574\uC11C \uBCF4\uAE30';
var st=b.style;st.position='fixed';st.left='12px';st.bottom='14px';st.zIndex='2147483647';st.padding='8px 14px';st.borderRadius='999px';
st.border='1px solid rgba(255,255,255,.35)';st.background='#1e6b52';st.color='#fff';st.font='600 13px system-ui,sans-serif';st.cursor='pointer';st.boxShadow='0 2px 10px rgba(0,0,0,.35)';
b.addEventListener('click',function(){if(b.disabled)return;b.disabled=true;b.textContent='\u23F3 \uC800\uC7A5\uD558\uB294 \uC911\u2026';
var api=window.pywebview&&window.pywebview.api;if(!api||!api.save){b.textContent='\u26A0 \uC800\uC7A5 \uC548 \uB428';return;}
api.save().then(function(r){b.disabled=false;b.textContent=r&&r.ok?'\u2705 \uC800\uC7A5\uB428 \u00B7 \uBC1B\uC740 \uBB38\uC11C':'\u26A0 '+((r&&r.error)||'\uC2E4\uD328')+' \u2014 \uB2E4\uC2DC';},
function(e){b.disabled=false;b.textContent='\u26A0 '+e+' \u2014 \uB2E4\uC2DC';});});
document.body.appendChild(b);return 1;})()"""


# 링크 창마다 상태(창·원래 링크·상자 주소)는 api 객체 밖 표에 둔다 — pywebview는 JS가 부른 이름을 getattr로 따라가므로
# (밑줄 이름도) api에 창 객체를 붙여 두면 claude.ai 화면이 그 창의 기능을 부를 수 있다. api에는 save와 열쇠 문자열만.
_CLAUDE_LINKS: Dict[str, Dict[str, Any]] = {}


class _ClaudeLinkApi:
    """링크 창의 window.pywebview.api — 이 창이 보고 있는 결과물만 저장한다(인자 없음, 상자 주소는 서버가 창에서 다시 읽음)"""
    def __init__(self, key: str):
        self._key = key

    def save(self):
        st = _CLAUDE_LINKS.get(self._key)
        return _claude_save_now(st) if st else {"ok": False, "error": "창을 다시 열어 주세요"}


def _claude_frame_of(st: Dict[str, Any]) -> str:
    import claude_save
    try:
        src = st["window"].evaluate_js(claude_save.PROBE_JS) or ""
    except Exception:
        src = ""
    if claude_save.is_frame_doc(src):
        st["frame"] = src
    return st.get("frame", "")


def _claude_save_now(st: Dict[str, Any]) -> Dict[str, Any]:
    import claude_save
    if not st["lock"].acquire(blocking=False):
        return {"ok": False, "error": "저장하는 중"}
    try:
        frame = _claude_frame_of(st)
        if not frame:
            return {"ok": False, "error": "결과물이 아직 뜨지 않았어요"}
        vault = get_active_local_vault_dir(load_settings())
        r = claude_save.save_to_vault(vault, frame, st["source"], RECEIVED_DIR)
        sync_manager._notes_cache = None
        request_sync()
        req = {"id": uuid.uuid4().hex[:12], "path": r["path"], "name": r["name"], "title": r["title"], "claude": True}
        w = WINDOW
        if w is not None:
            try:
                w.evaluate_js(f"window.hearthClaudeSaved && window.hearthClaudeSaved({json.dumps(req, ensure_ascii=False)})")
            except Exception:
                pass
        return {"ok": True, **r}
    except Exception as e:
        print(f"[WARN] claude save failed: {e}")
        return {"ok": False, "error": str(e)[:200]}
    finally:
        st["lock"].release()


def _claude_watch(key: str, auto: bool) -> None:
    """링크 창: 결과물이 뜰 때까지(약 5분) 상자 주소를 찾고 저장 단추를 끼운다(화면이 다시 그려져 단추가 사라지면 다시). auto면 한 번 저장"""
    import claude_save
    st = _CLAUDE_LINKS.get(key)
    if not st:
        return
    w = st["window"]
    saved = False
    try:
        for i in range(240):
            time.sleep(0.5 if i < 120 else 2)
            if st["closed"]:
                return
            try:
                src = w.evaluate_js(claude_save.PROBE_JS) or ""
            except Exception:
                continue
            if not claude_save.is_frame_doc(src):
                continue
            st["frame"] = src
            try:
                w.evaluate_js(_CLAUDE_BTN_JS)
            except Exception:
                pass
            if auto and not saved:
                saved = True
                time.sleep(1.0)
                try:   # 단추를 눌러 저장 — 단추 글(⏳ → ✅)도 함께 바뀐다
                    w.evaluate_js("(function(){var b=document.getElementById('hearth-save');if(b)b.click();})()")
                except Exception:
                    _claude_save_now(st)
    finally:
        if st["closed"]:
            _CLAUDE_LINKS.pop(key, None)


@app.post("/api/open-link")
def open_link_window(request: Request, req: OpenLinkRequest):
    """🔗 claude.ai 결과물 링크를 Hearth 창(따로 띄운 창 — 앱 화면과 다른 출처라 노트·키 API를 못 읽음)으로 연다(2026-11-20, 사용자: "굳이 브라우저로 돌려야 하나").
    결과물이 뜨면 창 왼쪽 아래 [⬇ Hearth에 저장](save면 저절로) — 볼트 '받은 문서/'에 HTML로, 인터넷 없이 ▶ 실행해서 보기.
    창이 없으면(서버만 켠 경우) 기본 브라우저. 이 PC 화면에서만."""
    import webbrowser
    from urllib.parse import urlparse
    if mobile_link.needs_token(request.scope):
        raise HTTPException(403, "이 PC에서만")
    url = (req.url or "").strip()
    host = (urlparse(url).hostname or "").lower()
    if not url.startswith("https://") or not any(host == h or host.endswith("." + h) for h in ("claude.ai", "claude.com")):
        raise HTTPException(400, "claude.ai 링크만 Hearth 창으로 엽니다.")
    if WINDOW is not None:
        try:
            import webview
            key = uuid.uuid4().hex
            w = webview.create_window("🔗 Claude 결과물 — Hearth", url=url, width=1280, height=860, min_size=(480, 360),
                                      zoomable=True, js_api=_ClaudeLinkApi(key))
            win_titlebar.follow(w)
            st = _CLAUDE_LINKS[key] = {"window": w, "source": url, "frame": "", "lock": threading.Lock(), "closed": False}
            try:
                w.events.closed += lambda: st.update(closed=True)
            except Exception:
                pass
            RUN_WINDOWS.append(w)
            threading.Thread(target=_claude_watch, args=(key, req.save), daemon=True).start()
            return {"ok": True, "where": "window"}
        except Exception as e:
            print(f"[WARN] link window failed, opening in browser: {e}")
    if req.save:
        raise HTTPException(400, "결과물 저장은 Hearth 창에서만 됩니다(서버만 켠 상태).")
    webbrowser.open(url)
    return {"ok": True, "where": "browser"}


@app.post("/api/open-external")
def open_external(request: Request, req: OpenExternalRequest):
    """Windows 탐색기에서 '연결 프로그램 → Hearth'로 연 파일. 이 PC의 Hearth.exe만(휴대폰 ALLOWED에 없음 + loopback만)"""
    client = request.client.host if request.client else ""
    if mobile_link.needs_token(request.scope) or not mobile_link._is_loopback(client):
        raise HTTPException(403, "이 PC에서만")
    src = Path(req.path.strip().strip('"')).expanduser()
    if not src.is_file():
        raise HTTPException(404, f"파일을 찾을 수 없습니다: {src}")
    if src.suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise HTTPException(400, f"Hearth가 읽지 못하는 형식입니다: {src.suffix}")
    try:
        rel, copied = _external_rel(src, load_settings())
    except OSError as e:
        raise HTTPException(500, f"파일을 가져오지 못했습니다: {e}")
    OPEN_REQUEST.clear()
    OPEN_REQUEST.update({"id": uuid.uuid4().hex[:12], "path": rel, "name": src.name,
                         "copied": copied,
                         "ts": datetime.now().timestamp()})
    threading.Thread(target=_focus_window, args=(dict(OPEN_REQUEST),), daemon=True).start()
    return dict(OPEN_REQUEST)


@app.post("/api/notes/reveal")
def note_reveal(req: RevealRequest):
    """파일 위치 열기: Windows 탐색기로 그 폴더를 열고 파일을 골라 둔다. folder면 그 폴더를 연다(볼트·자료 소스 안만)"""
    import subprocess
    import sys as _sys
    try:
        vault = get_active_local_vault_dir(load_settings())
        if req.folder:   # 폴더 경로는 안쪽 가짜 파일로 안전 확인을 거친 뒤 그 부모(볼트·소스 밖으로 못 나가게)
            target = sync_manager._resolve_safe_note_path(req.path.rstrip("/") + "/_.md", vault).parent
        else:
            target = sync_manager._resolve_safe_note_path(req.path, vault)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=404, detail=str(e))
    if not target.exists():
        raise HTTPException(status_code=404, detail="파일을 찾을 수 없습니다.")
    try:
        if _sys.platform == "win32":
            subprocess.Popen(["explorer.exe", str(target)] if req.folder else ["explorer.exe", "/select,", str(target)])
        elif _sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target.parent)])
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"파일 위치를 열지 못했습니다: {e}")
    return {"ok": True, "folder": str(target if req.folder else target.parent)}


@app.get("/api/notes/original")
def note_original(path: str = Query(...)):
    """PDF 원본 그대로 — 노트 화면 '📄 원본 PDF' 보기(창 안의 PDF 보기 프로그램이 연다). 같은 앱 화면에서만 쓴다(CORS를 열지 않음)"""
    from urllib.parse import quote
    try:
        target = sync_manager._resolve_safe_note_path(path, get_active_local_vault_dir(load_settings()))
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=404, detail=str(e))
    if target.suffix.lower() != ".pdf" or not target.is_file():
        raise HTTPException(status_code=404, detail="원본을 볼 수 없는 문서입니다.")
    return FileResponse(target, media_type="application/pdf",
                        headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(target.name)}"})


# ---------- 🔔 업데이트 알림(GitHub main에 새 커밋) — updater.py. 데스크톱 화면만(휴대폰 ALLOWED에 없음) ----------
@app.get("/api/update/status")
def update_status():
    import updater
    return updater.status()


@app.post("/api/update/check")
def update_check():
    import updater
    return updater.check()


@app.post("/api/update/apply")
def update_apply():
    import updater
    try:
        return updater.apply()
    except Exception as e:
        raise HTTPException(status_code=409, detail=str(e))


@app.post("/api/update/restart")
def update_restart():
    import updater
    updater.restart()
    return {"ok": True}


_render_worker = None


@app.get("/api/notes/rendered")
def note_rendered(path: str = Query(...)):
    """서식 보기(DOCX·EPUB·FB2·HTML) — doc_render. 화면은 스크립트를 막은 상자에 넣는다"""
    import doc_render
    try:
        target = sync_manager._resolve_safe_note_path(path, get_active_local_vault_dir(load_settings()))
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(status_code=404, detail=str(e))
    if target.suffix.lower() not in doc_render.RICH_EXTS or not target.is_file():
        raise HTTPException(status_code=404, detail="서식 보기를 지원하지 않는 문서입니다.")
    try:   # 따로 도는 작업 프로세스에서 그리고(색인과 다투지 않게), 한 번 그린 건 파일로 기억해 다시 열면 바로
        global _render_worker
        if _render_worker is None:
            from extract_worker import ExtractWorker
            from config import LOGS_DIR
            _render_worker = ExtractWorker("render", DATA_DIR / "extracted_cache", LOGS_DIR)
        out = doc_render.render_cached(target, path, DATA_DIR / "render_cache", _render_worker)
        return Response(content=out.read_bytes(), media_type="application/json")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"서식을 그리지 못했습니다: {e}")


ASSET_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml",
               ".bmp": "image/bmp", ".ico": "image/x-icon", ".avif": "image/avif", ".css": "text/css", ".woff": "font/woff", ".woff2": "font/woff2",
               ".ttf": "font/ttf", ".otf": "font/otf", ".mp4": "video/mp4", ".webm": "video/webm", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav"}


@app.get("/api/notes/asset/{path:path}")
def note_asset_path(path: str):
    """서식 보기 HTML의 <base>가 가리키는 꼴(/api/notes/asset/폴더/…) — 상대 경로 그림·CSS가 그대로 풀린다"""
    return note_asset(path)


@app.get("/api/notes/asset")
def note_asset(path: str = Query(...)):
    """HTML 서식 보기 옆 파일(같은 폴더의 그림·CSS·글꼴) — 볼트·자료 소스 안의 것만, 그림·CSS·글꼴·소리·영상만"""
    from cloud_sync import split_source
    clean = (path or "").strip().replace("\\", "/").lstrip("/")
    root = get_active_local_vault_dir(load_settings())
    src, inner = split_source(clean)
    if src is not None:
        root = sync_manager._source_roots.get(src)
        if root is None:
            raise HTTPException(status_code=404, detail="자료 소스를 찾을 수 없습니다.")
        clean = inner
    target = (Path(root) / clean).resolve()
    if Path(root).resolve() not in target.parents:
        raise HTTPException(status_code=404, detail="볼트 밖 파일입니다.")
    mime = ASSET_TYPES.get(target.suffix.lower())
    if not mime or not target.is_file():
        raise HTTPException(status_code=404, detail="없는 파일입니다.")
    return FileResponse(target, media_type=mime)


# ---------- 🔖 북마크·💬 주석 (휴대폰 PC 연결 모드와 같은 데이터: data/marks.json) ----------
@app.get("/api/marks")
def marks_list(path: str = ""):
    import mark_store
    return {"marks": mark_store.list_marks(path)}


@app.post("/api/marks")
def marks_upsert(mark: Dict[str, Any]):
    import mark_store
    try:
        return {"mark": mark_store.upsert(mark)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/marks/{mark_id}")
def marks_delete(mark_id: str):
    import mark_store
    return {"ok": mark_store.delete(mark_id)}


# ---------- 고른 글·문서 전체에 묻기(데스크톱 고른 글 상자·휴대폰 PC 연결 모드) ----------
class PassageRequest(BaseModel):
    kind: str = "passage"          # passage | doc
    path: str = ""
    title: str = ""
    text: str = ""                 # 고른 글(passage) — doc이면 비워 두면 서버가 문서 글을 읽는다
    near: str = ""                 # 주변 글
    where: str = ""
    question: str
    history: List[Dict[str, str]] = []   # [{q, a}] — 이어서 묻기
    chat_id: str = ""              # 주면 그 대화에 남긴다
    label: str = ""                # 대화에 남길 때 질문 대신 보일 이름(💡 쉽게 설명 등)
    job_id: str = ""


@app.post("/api/passage/stream")
def passage_stream(req: PassageRequest):
    """NDJSON: start → chunk… → done. 멈춤은 /api/chat/stop {id: job_id}"""
    settings = load_settings()
    text = req.text
    title = req.title
    if req.kind == "doc" and not text and req.path:
        try:
            d = sync_manager.get_note_detail(req.path, settings)
            text, title = d.get("content") or "", title or d.get("title") or d.get("file_name")
        except Exception as e:
            raise HTTPException(status_code=404, detail=f"문서를 찾을 수 없습니다: {e}")
    client = rag_engine_module.make_llm(settings)
    cap = 6000 if settings.llm_provider == "ollama" else 30000
    if req.kind == "doc":
        head = f"문서 전체({len(text):,}자)" if len(text) <= cap else f"전체 {len(text):,}자 중 앞부분 {cap:,}자만 보냅니다(잘림 — 답 맨 위에 한 줄로 알려 주세요)"
        first = f"[문서] 「{title}」 — {head}\n\n{text[:cap]}\n\n[요청]\n"
        system = prompts.DOC_SYSTEM
    else:
        first = (f"[문서] 「{title}」{' · ' + req.where if req.where else ''}\n\n[주변 글]\n{req.near[:3600]}\n\n"
                 f"[고른 부분]\n\"\"\"\n{req.text[:4000]}\n\"\"\"\n\n[요청]\n")
        system = prompts.PASSAGE_SYSTEM
    hist, user = [], first + req.question
    if req.history:
        hist.append({"role": "user", "content": first + req.history[0].get("q", "")})
        hist.append({"role": "assistant", "content": req.history[0].get("a", "")})
        for h in req.history[1:]:
            hist += [{"role": "user", "content": h.get("q", "")}, {"role": "assistant", "content": h.get("a", "")}]
        user = req.question
    qid = req.job_id or uuid.uuid4().hex
    stop = chat_stops[qid] = threading.Event()

    def gen():
        answer, err = "", ""
        yield json.dumps({"type": "id", "id": qid}) + "\n"
        try:
            for piece in client.stream(system, user, max_tokens=3000, temperature=0.3, history=hist, stop=stop):
                answer += piece
                yield json.dumps({"type": "chunk", "text": piece}, ensure_ascii=False) + "\n"
        except Exception as e:
            err = str(e)
        answer = re.sub(r"<think>[\s\S]*?</think>", "", answer).strip()
        if req.chat_id and answer:
            try:
                if req.history:
                    q = req.question
                elif req.kind == "doc":
                    q = f"{req.label or req.question}\n\n— 📄 [[{title}]] 전체"
                else:
                    q = f"{req.label or req.question}\n\n" + "\n".join("> " + l for l in req.text.strip().split("\n")) + f"\n> — [[{title}]]{' ' + req.where if req.where else ''}"
                chat_store.append_messages(req.chat_id, [{"role": "user", "content": q, "mode": "rag"},
                                                         {"role": "assistant", "content": answer, "mode": "rag",
                                                          "sources": [{"rel_path": req.path, "title": title, "header_path": req.where}] if req.path else []}])
            except Exception:
                pass
        chat_stops.pop(qid, None)
        yield json.dumps({"type": "done", "answer": answer, "error": err, "stopped": stop.is_set()}, ensure_ascii=False) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson")


# ---------- 🎧 녹음 파일 → 받아쓰기 → 메모(데스크톱 '녹음 파일로 노트'·휴대폰 PC 연결 모드) ----------
@app.post("/api/notes/transcribe")
def note_transcribe(file: UploadFile = File(...), style: str = Form("clean")):
    import transcribe
    settings = load_settings()
    data = file.file.read()
    name = file.filename or "녹음.m4a"
    if not data:
        raise HTTPException(status_code=400, detail="빈 파일입니다.")
    try:
        raw, via = transcribe.transcribe(data, name, settings)
    except transcribe.TranscribeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"받아 적지 못했습니다: {e}")
    if not raw:
        raise HTTPException(status_code=422, detail="녹음에서 알아들은 말이 없습니다.")
    title, body, tidy_error = "", raw, ""
    try:
        title, body = transcribe.tidy(raw, style, rag_engine_module.make_llm(settings))
    except Exception as e:
        tidy_error = str(e)
        body = raw
    return {"raw": raw, "title": title, "body": body, "via": via, "tidy_error": tidy_error, "file_name": name}


@app.get("/api/notes/detail")
@app.get("/api/note-detail")
def get_note_detail(path: str = Query(..., description="노트 상대 경로 또는 위키링크 제목")):
    settings = load_settings()
    try:
        detail = sync_manager.get_note_detail(path, settings)
    except FileNotFoundError:
        # 위키링크 제목이나 파일명 스템으로 검색 폴백
        notes = sync_manager.list_local_notes(settings)
        q_lower = path.strip().lower()
        if q_lower.endswith(".md"):
            q_lower = q_lower[:-3]
        matched_rel = None
        for n in notes:
            stem = Path(n["file_name"]).stem
            if q_lower in (stem.lower(), n["title"].lower(), n["rel_path"].lower(), n["file_name"].lower()):
                matched_rel = n["rel_path"]
                break
        if not matched_rel:
            raise HTTPException(status_code=404, detail=f"노트를 찾을 수 없습니다: {path}")
        detail = sync_manager.get_note_detail(matched_rel, settings)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    chunks = rag_engine.get_chunks_for_file(detail["file_id"])
    if not chunks and detail.get("content"):
        # 아직 색인 전인 문서: 예전엔 여기서 바로 색인(임베딩)까지 끝낸 뒤에야 보여 줘서, 새 PC에선 문서 하나 여는 데
        # 수십 초씩 걸렸다. 이제 글은 바로 보여 주고, 색인은 뒤의 대기열 맨 앞에 넣는다
        sync_manager.priority.add(detail["rel_path"])
        request_sync(False)
        detail["indexing_pending"] = True
    detail["chunks"] = chunks
    detail["origin"] = note_origin(detail["rel_path"], detail.get("content") or "")
    return detail


# 📱/💻 문서 출처(사용자: "휴대폰에서 온 문서인지 데스크톱 문서인지 한눈에"): 휴대폰이 만든 것은 정해진 폴더에 들어간다
# (PC 연결 모드 메모 '모바일 메모/'·업로드 '모바일 업로드/', 휴대폰 모드 메모 'Hearth 메모/' — 휴대폰 폴더를 PC와 동기화해 쓰는 경우) + 메모 머리말 source: 모바일
PHONE_DIRS = {"모바일 메모", "모바일 업로드", "Hearth 메모", "휴대폰 문서"}


def note_origin(rel_path: str, content: str = "") -> str:
    parts = (rel_path or "").replace("\\", "/").split("/")[:-1]
    if any(p in PHONE_DIRS for p in parts):
        return "phone"
    head = content[:400] if content else ""
    if head.startswith("---") and re.search(r"^source:\s*['\"]?(모바일|휴대폰|mobile|phone)", head, re.M | re.I):
        return "phone"
    return "desktop"


@app.post("/api/notes")
def create_or_update_note(req: QuickNoteRequest):
    """UI나 모바일에서 즉시 마크다운 노트를 추가/수정(이름 변경 포함)하고 벡터 DB에 반영"""
    try:
        settings = load_settings()
        # 새로 생긴 링크·태그를 '최근 만든 링크'에 남기려고 저장 전 내용을 읽어 둔다
        old_content = ""
        for p in (req.previous_path, req.file_name):
            if not p:
                continue
            try:
                old_content = sync_manager.get_note_detail(p, settings).get("content", "")
                break
            except (FileNotFoundError, ValueError):
                continue
        events = sync_manager.save_local_note(
            req.file_name,
            req.content,
            settings,
            previous_path=req.previous_path,
        )
        try:
            link_store.log_note_save(events[-1].rel_path, old_content, req.content)
        except Exception as e:
            print(f"[Links] 링크 기록 실패(저장은 됨): {e}")
        stats = _apply_events(events)
        last_sync_summary.update(stats)
        last_sync_summary["note_count"] = len(sync_manager.list_local_notes(settings))
        last_sync_summary["last_sync_time"] = sync_manager.state.get("last_sync_time", "방금 전")
        saved_ev = events[-1]
        return {
            "status": "saved",
            "file_name": saved_ev.file_name,
            "rel_path": saved_ev.rel_path,
            "sync": last_sync_summary,
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/notes")
def delete_note(path: str = Query(..., description="삭제할 노트 상대 경로")):
    try:
        settings = load_settings()
        events = sync_manager.delete_document(path, settings)   # 휴지통으로(연결 메모도 함께)
        stats = _apply_events(events)
        last_sync_summary.update(stats)
        last_sync_summary["note_count"] = len(sync_manager.list_local_notes(settings))
        last_sync_summary["last_sync_time"] = sync_manager.state.get("last_sync_time", "방금 전")
        return {"status": "deleted", "rel_path": events[0].rel_path, "with_companion": len(events) > 1,
                "to_trash": True, "sync": last_sync_summary}
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class AnnotateRequest(BaseModel):
    path: str                       # 원본 문서 (PDF·HWP 등)
    text: Optional[str] = None      # 고른 글
    nth: Optional[int] = None       # 같은 글이 여러 번 나올 때 고른 것이 몇 번째인지(0부터)
    target: Optional[str] = None    # 링크할 노트 → [[target]]
    tag: Optional[str] = None       # 또는 태그 → #tag
    remove_index: Optional[int] = None   # 지울 연결 번호


class RelationsRequest(BaseModel):
    paths: List[str]


@app.post("/api/notes/relations")
def note_relations(req: RelationsRequest):
    """문서들 사이의 핵심어 겹침(답변 그래프의 문서끼리 선) — rag_engine.doc_relations"""
    return {"ok": True, "pairs": rag_engine.doc_relations(req.paths)}


@app.get("/api/notes/similar")
def similar_notes(path: str = Query(...), k: int = Query(15, ge=1, le=50)):
    """그래프 '이 문서 위주로 보기': 내용이 비슷한 문서들(색인된 벡터로)"""
    return {"ok": True, "results": rag_engine.similar_documents(path, k)}


@app.post("/api/notes/annotate")
def annotate_note(req: AnnotateRequest):
    """원본을 고칠 수 없는 문서의 글에 링크·태그를 건다 — 같은 폴더의 '파일 (연결).md'에 적는다"""
    settings = load_settings()
    items = sync_manager.read_annotations(req.path, settings)
    if req.remove_index is not None:
        if not 0 <= req.remove_index < len(items):
            raise HTTPException(status_code=400, detail="지울 연결을 찾을 수 없습니다.")
        items.pop(req.remove_index)
    else:
        text = " ".join((req.text or "").split())
        tag = (req.tag or "").strip().lstrip("#")
        target = (req.target or "").strip()
        if not text or not (target or tag):
            raise HTTPException(status_code=400, detail="고른 글과 링크(또는 태그)가 필요합니다.")
        items = [it for it in items if not (it["text"] == text and it.get("nth") == req.nth and it["target"] == target and it["tag"] == tag)]
        items.append({"text": text, "nth": req.nth, "target": target, "tag": tag})
    try:
        events = sync_manager.write_annotations(req.path, items, settings)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if req.remove_index is None:
        link_store.log_items(req.path, [items[-1]])
    if events:
        last_sync_summary.update(_apply_events(events))
    return {"ok": True, "annotations": items}


class UnlinkRequest(BaseModel):
    source: str                 # 링크가 있는 텍스트 노트(.md·.txt)
    kind: str                   # link | tag
    target: str = ""
    tag: str = ""
    text: str = ""
    occ: int = 0                # 같은 링크가 여럿이면 몇 번째(0부터)


@app.post("/api/links/remove")
def remove_link(req: UnlinkRequest):
    """🔗 링크 구역 우클릭 → 지우기 (텍스트 노트): 링크·태그 표시만 풀고 글은 남긴다"""
    settings = load_settings()
    vault = get_active_local_vault_dir(settings)
    try:
        path = sync_manager._resolve_safe_note_path(req.source, vault)
        content = read_document_content(path)
    except (FileNotFoundError, ValueError, OSError) as e:
        raise HTTPException(status_code=404, detail=f"노트를 찾을 수 없습니다: {e}")
    new = link_store.unlink(content, req.kind, req.target, req.tag, req.text, req.occ)
    if new is None:
        raise HTTPException(status_code=409, detail="노트가 바뀌어 그 링크를 찾지 못했습니다. 목록을 새로 고친 뒤 다시 해 보세요.")
    try:
        events = sync_manager.save_local_note(req.source, new, settings)
    except ValueError as e:   # 읽기 전용 자료 소스
        raise HTTPException(status_code=400, detail=str(e))
    last_sync_summary.update(_apply_events(events))
    return {"ok": True}


@app.post("/api/mobile-index/export")
def export_mobile_index():
    """설정의 [지금 내보내기] — 뒤에서 내보내고, 진행·결과는 /api/status의 mobile_index로 본다"""
    request_mobile_export()
    return {"ok": True, "target": str(mobile_index_path())}


@app.get("/api/links")
def list_links():
    """탐색기 🔗 링크 구역: 앱에서 만든 링크(최근 순) + 그 밖의 링크(문서별)"""
    settings = load_settings()
    notes = sync_manager.list_local_notes(settings)
    return {"ok": True, **link_store.collect(notes, sync_manager, settings)}


@app.get("/api/documents/formats")
def get_supported_formats():
    return {
        "extensions": sorted(list(SUPPORTED_EXTENSIONS)),
        "accept": ",".join(sorted(list(SUPPORTED_EXTENSIONS))),
    }


@app.post("/api/documents/upload")
async def upload_document(
    file: UploadFile = File(...),
    subfolder: str = Form(""),
    analyze_after_upload: bool = Form(False),
):
    """다양한 문서(md, txt, docx, hwp, hwpx, xlsx, xls, pdf, epub, mobi, pptx, csv 등)를 업로드하고 내용을 추출·인덱싱"""
    try:
        raw_bytes = await file.read()
        orig_name = (file.filename or "uploaded_document.txt").strip()
        clean_sub = subfolder.strip().strip("/\\")
        if clean_sub:
            rel_name = f"{clean_sub}/{orig_name}"
        else:
            rel_name = orig_name

        settings = load_settings()
        up_info = sync_manager.save_uploaded_document(rel_name, raw_bytes, settings)
        saved_ev = up_info["event"]
        stats = _apply_events([saved_ev])
        last_sync_summary.update(stats)
        last_sync_summary["note_count"] = len(sync_manager.list_local_notes(settings))
        last_sync_summary["last_sync_time"] = sync_manager.state.get("last_sync_time", "방금 전")

        extracted_preview = (saved_ev.content or "")[:600]
        result = {
            "status": "uploaded",
            "file_name": saved_ev.file_name,
            "rel_path": saved_ev.rel_path,
            "ext": up_info.get("ext", ""),
            "format": up_info.get("format", ""),
            "is_editable": up_info.get("is_editable", False),
            "is_binary": up_info.get("is_binary", True),
            "extracted_length": len(saved_ev.content or ""),
            "extracted_chars": up_info.get("extracted_chars", len(saved_ev.content or "")),
            "extracted_preview": extracted_preview,
            "sync": last_sync_summary,
        }

        if analyze_after_upload and saved_ev.content:
            analysis = rag_engine.analyze_document(
                file_name=saved_ev.file_name,
                rel_path=saved_ev.rel_path,
                content=saved_ev.content,
                mode="summary",
                settings=settings,
            )
            result["analysis"] = analysis

        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"문서 업로드 및 텍스트 추출 오류: {e}")


@app.post("/api/documents/analyze")
def analyze_document_endpoint(req: DocumentAnalyzeRequest):
    """볼트 내 특정 문서(PDF, DOCX, HWP, XLSX, EPUB, MOBI, TXT, MD 등)의 추출 텍스트를 분석·정리하고 선택적으로 마크다운 노트로 저장"""
    settings = load_settings()
    target_path = (req.path or req.rel_path or "").strip()
    if not target_path:
        raise HTTPException(status_code=400, detail="분석할 문서 경로(path)가 필요합니다.")
    try:
        detail = sync_manager.get_note_detail(target_path, settings)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"분석할 문서를 찾을 수 없습니다: {target_path}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    analysis = rag_engine.analyze_document(
        file_name=detail["file_name"],
        rel_path=detail["rel_path"],
        content=detail["content"],
        mode=req.mode or "summary",
        custom_prompt=req.custom_prompt or "",
        settings=settings,
    )

    if req.save_as_note and analysis.get("analysis_markdown"):
        note_path = analysis["suggested_note_path"]
        if note_path.startswith("@"):   # 읽기 전용 자료 소스의 문서 → 정리본은 기본 볼트에
            note_path = "Hearth 정리본/" + note_path[1:]
        events = sync_manager.save_local_note(
            note_path,
            analysis["analysis_markdown"],
            settings,
        )
        stats = _apply_events(events)
        last_sync_summary.update(stats)
        last_sync_summary["note_count"] = len(sync_manager.list_local_notes(settings))
        last_sync_summary["last_sync_time"] = sync_manager.state.get("last_sync_time", "방금 전")
        analysis["saved_note_path"] = events[-1].rel_path
        analysis["sync"] = last_sync_summary

    return analysis


@app.post("/api/documents/analyze/stream")
def analyze_document_stream(req: DocumentAnalyzeRequest):
    """문서 분석을 받는 대로(NDJSON): meta → chunk… → done. save_as_note면 다 받은 뒤 정리 노트로 저장(saved_note_path).
    멈춤은 /api/chat/stop {id: job_id}"""
    settings = load_settings()
    target_path = (req.path or req.rel_path or "").strip()
    if not target_path:
        raise HTTPException(status_code=400, detail="분석할 문서 경로(path)가 필요합니다.")
    try:
        detail = sync_manager.get_note_detail(target_path, settings)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"분석할 문서를 찾을 수 없습니다: {target_path}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    qid = req.job_id or uuid.uuid4().hex
    stop = chat_stops[qid] = threading.Event()

    def gen():
        try:
            for ev in rag_engine.stream_analysis(detail["file_name"], detail["rel_path"], detail["content"], req.mode or "summary",
                                                 req.custom_prompt or "", settings, stop):
                if ev["type"] == "done" and req.save_as_note and ev.get("analysis_markdown") and not ev.get("stopped"):
                    note_path = ev["suggested_note_path"]
                    if note_path.startswith("@"):   # 읽기 전용 자료 소스의 문서 → 정리본은 기본 볼트에
                        note_path = "Hearth 정리본/" + note_path[1:]
                    try:
                        events = sync_manager.save_local_note(note_path, ev["analysis_markdown"], settings)
                        last_sync_summary.update(_apply_events(events))
                        ev["saved_note_path"] = events[-1].rel_path
                    except Exception as e:
                        ev["save_error"] = str(e)
                yield json.dumps(ev, ensure_ascii=False) + "\n"
        finally:
            chat_stops.pop(qid, None)

    return StreamingResponse(gen(), media_type="application/x-ndjson")


@app.post("/api/chat")
def chat_with_vault(req: ChatRequest):
    return rag_engine.query(
        req.question,
        top_k=req.top_k,
        history=req.history,
        mode=req.mode,
        tag_filter=req.tag_filter,
    )


GRAPH_HINT = ("설정 → 🤖 에이전트·자동 실행에서 켠 뒤 앱을 다시 켜면 설치됩니다"
              "(직접 하려면 앱을 끄고 `uv sync --extra graph`).")


def graph_ready() -> bool:
    """LangGraph 패키지가 깔려 있나(에이전트·자동 실행이 쓴다)"""
    return importlib.util.find_spec("langgraph") is not None


def _agent_events(question: str, history, stop, tag_filter):
    """🤖 에이전트 모드: AI가 도구를 골라 가며 찾고 읽은 뒤 답한다(graph_rag/agent.py)"""
    if not graph_ready():
        text = "⚠️ 에이전트에 필요한 패키지(LangGraph)가 아직 없습니다. " + GRAPH_HINT
        yield {"type": "meta", "sources": [], "provider": "에이전트", "mode": "agent", "steps": []}
        yield {"type": "replace", "text": text}
        yield {"type": "done", "llm_error": True, "answer": text}
        return
    from graph_rag import agent
    yield from agent.stream(rag_engine, sync_manager, question, load_settings(), history=history, stop=stop, tag_filter=tag_filter)


class AgentConfig(BaseModel):
    agent_on: Optional[bool] = None
    agent_max_steps: Optional[int] = None


@app.post("/api/agent/config")
def agent_config(req: AgentConfig):
    """🤖 에이전트·자동 실행 켜기/도구 횟수 — 설정 화면의 [저장]과 따로 이 두 칸만 바꾼다(이 PC에서만)"""
    s = load_settings()
    if req.agent_on is not None:
        s.agent_on = bool(req.agent_on)
    if req.agent_max_steps is not None:
        s.agent_max_steps = max(1, min(12, int(req.agent_max_steps)))
    save_settings(s)
    if s.agent_on:
        _start_triggers()
    return triggers_status()


@app.get("/api/triggers")
def triggers_status():
    """⚡ 자동 실행 목록·기록(이 PC에서만 — 휴대폰 허용 목록에 없다)"""
    s = load_settings()
    base = {"ready": bool(triggers), "installed": graph_ready(), "agent_on": bool(s.agent_on), "hint": GRAPH_HINT,
            "agent_max_steps": s.agent_max_steps}
    return {**base, **(triggers.status() if triggers else {"items": [], "log": [], "scripts": []})}


@app.post("/api/triggers")
def triggers_put(item: Dict[str, Any]):
    if not triggers:
        raise HTTPException(status_code=409, detail="자동 실행에 필요한 패키지(LangGraph)가 아직 없습니다. " + GRAPH_HINT)
    fixed, err = triggers.put(item)
    if err:
        raise HTTPException(status_code=400, detail=err)
    return {"ok": True, "item": fixed}


@app.delete("/api/triggers/{tid}")
def triggers_delete(tid: str):
    if triggers:
        triggers.remove(tid)
    return {"ok": True}


@app.post("/api/triggers/{tid}/test")
def triggers_test(tid: str):
    """지금 한 번 돌려 본다(에이전트면 AI를 부른다 — 오래 걸릴 수 있다)"""
    if not triggers:
        raise HTTPException(status_code=409, detail="자동 실행에 필요한 패키지(LangGraph)가 아직 없습니다. " + GRAPH_HINT)
    rows = triggers.test(tid)
    if rows is None:
        raise HTTPException(status_code=404, detail="없는 자동 실행입니다.")
    return {"ok": True, "rows": rows}


class ChatStopRequest(BaseModel):
    id: str


@app.post("/api/chat/stream")
def chat_stream(req: ChatRequest):
    """답변을 받는 대로 한 줄씩(JSON) 보낸다: meta → chunk… → done. 첫 줄에 이 답변의 id(멈춤용)가 있다."""
    qid = uuid.uuid4().hex[:10]
    stop = chat_stops[qid] = threading.Event()

    history = req.history
    if req.chat_id and history is None:   # 이어 묻기 맥락: 저장된 대화에서 다시 조립
        try:
            history = [{"role": m["role"], "content": m["content"]}
                       for m in chat_store.get_chat(req.chat_id).get("messages", [])]
        except (FileNotFoundError, ValueError):
            history = None

    def lines():
        yield json.dumps({"type": "id", "id": qid}) + "\n"
        sources, parts = [], []
        try:
            events = (_agent_events(req.question, history, stop, req.tag_filter) if req.mode == "agent" else
                      rag_engine.stream_query(req.question, top_k=req.top_k, history=history,
                                              mode=req.mode, tag_filter=req.tag_filter, stop=stop,
                                              scope=req.scope, temperature=req.temperature))
            for ev in events:
                if ev["type"] == "meta":
                    sources = ev.get("sources") or []
                elif ev["type"] == "chunk":
                    parts.append(ev["text"])
                elif ev["type"] == "replace":
                    parts = [ev["text"]]
                yield json.dumps(ev, ensure_ascii=False) + "\n"
        finally:
            chat_stops.pop(qid, None)
            # 멈추거나 창을 닫아 끊겨도 받은 데까지는 대화에 남긴다
            if req.chat_id:
                try:
                    chat_store.append_messages(req.chat_id, [
                        {"role": "user", "content": req.question, "mode": req.mode},
                        {"role": "assistant", "content": "".join(parts) or "(답을 받지 못했습니다)",
                         "mode": req.mode, "sources": sources},
                    ])
                except (FileNotFoundError, ValueError, OSError) as e:
                    print(f"[Chat] 대화 저장 실패: {e}")

    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# ---------- ✨ 보기 좋게 정리(tidy.py): 내용은 그대로, 마크다운 모양만 ----------
class TidyRequest(BaseModel):
    path: str
    job_id: str = ""


class TidySaveRequest(BaseModel):
    path: str
    markdown: str
    overwrite: bool = False


tidy_stops: Dict[str, threading.Event] = {}


def _tidy_target(rel_path: str) -> str:
    """정리본 저장 자리: 같은 폴더 '이름 (정리).md'. 읽기 전용 자료 소스의 문서는 기본 볼트 'Hearth 정리본/소스/…'"""
    rp = rel_path.replace("\\", "/")
    if rp.startswith("@"):
        rp = "Hearth 정리본/" + rp[1:]
    folder, _, name = rp.rpartition("/")
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return (folder + "/" if folder else "") + f"{stem} (정리).md"


def _tidy_plan(settings: AppSettings):
    """(동시에 정리할 구역 수, 구역 크기) — 이 PC에서 도는 모델(Ollama·localhost)은 하나씩·작게"""
    cfg = settings.llm_config()
    host = re.sub(r"^https?://", "", cfg.get("openai_url") or "").split("/")[0].split(":")[0]
    on_this_pc = cfg.get("provider") == "ollama" or (cfg.get("provider") == "openai" and host in ("localhost", "127.0.0.1"))
    return (1, 1500) if on_this_pc else (3, 3000)


@app.get("/api/documents/tidy/status")
def tidy_status(path: str = Query(...)):
    """AI 정리본이 이미 있나(구역 수·정리해 둔 구역 수·예상 분) — AI를 부르지 않는다. 읽기 모드의 'AI 정리본' 보기가 쓴다"""
    import tidy
    settings = load_settings()
    try:
        detail = sync_manager.get_note_detail(path, settings)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"문서를 찾을 수 없습니다: {path}")
    if detail.get("language"):
        return {"total": 0, "cached": 0, "chars": 0, "minutes": 0}
    parallel, size = _tidy_plan(settings)
    st = tidy.status(detail.get("content") or "", size)
    # 구역 하나에 30~60초(생각하는 클라우드 모델 기준), parallel개씩
    st["minutes"] = max(1, round((st["total"] - st["cached"]) * 45 / parallel / 60)) if st["total"] > st["cached"] else 0
    return st


@app.post("/api/documents/tidy/stream")
def tidy_stream(req: TidyRequest):
    """구역마다 정리 결과를 NDJSON으로: start → section … → done. 멈춤은 /api/documents/tidy/stop"""
    import tidy
    settings = load_settings()
    try:
        detail = sync_manager.get_note_detail(req.path, settings)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"문서를 찾을 수 없습니다: {req.path}")
    if detail.get("language"):
        raise HTTPException(status_code=400, detail="코드 파일은 정리하지 않습니다.")
    content = detail.get("content") or ""
    if not content.strip():
        raise HTTPException(status_code=400, detail="정리할 글이 없습니다.")
    parallel, size = _tidy_plan(settings)
    stop = tidy_stops[req.job_id or uuid.uuid4().hex] = threading.Event()
    llm_client = rag_engine_module.make_llm(settings)

    def gen():
        try:
            for ev in tidy.run(content, llm_client, parallel=parallel, size=size, stop=stop):
                if ev["type"] == "start":
                    ev.update(target=_tidy_target(detail["rel_path"]), title=detail.get("title") or detail.get("file_name"))
                yield json.dumps(ev, ensure_ascii=False) + "\n"
        finally:
            stop.set()
            tidy_stops.pop(req.job_id, None)

    return StreamingResponse(gen(), media_type="application/x-ndjson")


@app.post("/api/documents/tidy/stop")
def tidy_stop(req: TidyRequest):
    ev = tidy_stops.get(req.job_id)
    if ev:
        ev.set()
    llm.wait_cancel()
    return {"ok": True}


@app.post("/api/documents/tidy/save")
def tidy_save(req: TidySaveRequest):
    """정리본을 따로 .md로 — 원본은 건드리지 않는다. 이미 있으면 overwrite일 때만 덮어쓴다(409로 물어봄)"""
    import tidy
    settings = load_settings()
    target = _tidy_target(req.path)
    try:
        exists = sync_manager._resolve_safe_note_path(target, get_active_local_vault_dir(settings)).exists()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if exists and not req.overwrite:
        raise HTTPException(status_code=409, detail=target)
    _, body = tidy.split_front(req.markdown)
    title = req.path.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
    link = req.path.rsplit(".", 1)[0] if req.path.lower().endswith(".md") else req.path
    md = f'---\ntitle: "{title} (정리)"\nsource: "[[{link}]]"\ntags: [정리본]\n---\n\n{body.strip()}\n'
    try:
        events = sync_manager.save_local_note(target, md, settings)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    stats = _apply_events(events)
    last_sync_summary.update(stats)
    return {"ok": True, "saved_note_path": events[-1].rel_path}


@app.post("/api/chat/stop")
def chat_stop(req: ChatStopRequest):
    ev = chat_stops.get(req.id)
    if ev:
        ev.set()
    llm.wait_cancel()   # 붐빔으로 다시 연결을 기다리는 중이었다면 그것도 그만둔다
    return {"ok": True}


class ChatCreate(BaseModel):
    title: str = ""


class ChatUpdate(BaseModel):
    title: Optional[str] = None
    pinned: Optional[bool] = None


class ChatAppend(BaseModel):
    messages: List[Dict]


@app.get("/api/chats")
def chats_list():
    return {"ok": True, "chats": chat_store.list_chats()}


@app.post("/api/chats")
def chats_create(req: ChatCreate):
    return {"ok": True, "chat": chat_store.create_chat(req.title)}


def _chat_or_404(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="대화를 찾을 수 없습니다.")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/chats/{chat_id}")
def chats_get(chat_id: str):
    return {"ok": True, "chat": _chat_or_404(chat_store.get_chat, chat_id)}


@app.patch("/api/chats/{chat_id}")
def chats_update(chat_id: str, req: ChatUpdate):
    return {"ok": True, "chat": _chat_or_404(chat_store.update_chat, chat_id, req.title, req.pinned)}


@app.delete("/api/chats/{chat_id}")
def chats_delete(chat_id: str):
    _chat_or_404(chat_store.delete_chat, chat_id)
    return {"ok": True}


@app.post("/api/chats/{chat_id}/messages")
def chats_append(chat_id: str, req: ChatAppend):
    """스트리밍이 아닌 결과(문서 분석 등)를 대화에 덧붙인다"""
    return {"ok": True, "chat": _chat_or_404(chat_store.append_messages, chat_id, req.messages)}


class UiState(BaseModel):
    last_note_path: Optional[str] = None


@app.post("/api/ui-state")
def save_ui_state(req: UiState):
    """화면 상태 한두 개만 저장(마지막으로 연 노트) — 설정 전체를 다시 보내지 않게"""
    s = load_settings()
    if req.last_note_path is not None and req.last_note_path != s.last_note_path:
        s.last_note_path = req.last_note_path
        save_settings(s)
    return {"ok": True}


@app.get("/api/ai/wait")
def ai_wait():
    """서버 붐빔(502·503·504·529)으로 다시 연결을 기다리는 요청들 — 화면이 주기적으로 물어 안내 + [취소]를 띄운다"""
    return {"ok": True, "waits": llm.wait_state()}


@app.post("/api/ai/wait-cancel")
def ai_wait_cancel(key: Optional[str] = None):
    llm.wait_cancel(key)
    return {"ok": True}


class KeyRequest(BaseModel):
    name: str
    value: str = ""


@app.get("/api/keys")
def get_keys():
    return {"ok": True, "keys": keystore.status(), "keyring": keystore.available()}


@app.post("/api/keys")
def set_key(req: KeyRequest):
    """API 키·토큰은 자격 증명 관리자에 저장한다(설정 파일에는 쓰지 않음). 빈 값이면 지운다."""
    try:
        if req.value.strip():
            keystore.put(req.name, req.value)
        else:
            keystore.delete(req.name)
    except keystore.KeyStoreError as e:
        return {"ok": False, "error": str(e), "keys": keystore.status()}
    s = load_settings()
    return {"ok": True, "keys": keystore.status(), "ai_label": provider_label(s)}


class ModelsRequest(BaseModel):
    provider: Optional[str] = None
    settings: Optional[AppSettings] = None


@app.post("/api/models")
def list_models(req: ModelsRequest):
    s = _with_saved_secrets(req.settings) if req.settings else load_settings()
    provider = req.provider or s.llm_config()["provider"]
    return rag_engine.list_models(provider, s)


@app.post("/api/settings")
def update_settings(new_settings: AppSettings):
    prev_settings = load_settings()
    new_settings = _with_saved_secrets(new_settings)
    # 키를 설정 화면에서 넣고 바로 저장했다면 자격 증명 관리자로 옮긴다(파일에는 쓰지 않음)
    for name in SECRET_FIELDS:
        v = (getattr(new_settings, name, "") or "").strip()
        if v and v != getattr(prev_settings, name, ""):
            try:
                keystore.put(name, v)
            except keystore.KeyStoreError:
                pass
    save_settings(new_settings)
    if scheduler.running:
        scheduler.reschedule_job(
            "cloud_sync_job",
            trigger="interval",
            seconds=max(15, new_settings.sync_interval_seconds),
        )

    embed_changed = (
        prev_settings.embedding_provider != new_settings.embedding_provider
        or prev_settings.ollama_embed_model != new_settings.ollama_embed_model
        or prev_settings.openai_embed_model != new_settings.openai_embed_model
        or rag_engine_module._embed_name(prev_settings) != rag_engine_module._embed_name(new_settings)   # GPU 켜고 끄기
    )
    vault_changed = (
        prev_settings.local_vault_path != new_settings.local_vault_path
        or prev_settings.sync_provider != new_settings.sync_provider
        or (prev_settings.extra_sources or []) != (new_settings.extra_sources or [])
    )
    sync_manager.refresh_sources(new_settings)
    # 색인은 뒤에서(저장은 바로 끝나고, 문서 목록은 곧바로 새 볼트로 보인다)
    if embed_changed:
        request_sync(True)
    elif vault_changed:
        request_sync(False)

    return {
        "status": "saved",
        "reindexed": embed_changed,
        "settings": new_settings.public_dump(),
        "sync": last_sync_summary,
        "vault_path": str(get_active_local_vault_dir(new_settings)),
        "ai_label": provider_label(new_settings),
        "keys": keystore.status(),
    }


@app.post("/api/test-source")
def test_source_connection(test_settings: Optional[AppSettings] = None):
    return sync_manager.test_source_connection(_with_saved_secrets(test_settings) if test_settings else load_settings())


@app.post("/api/test-llm")
def test_llm_connection(test_settings: Optional[AppSettings] = None):
    return rag_engine.test_llm_connection(_with_saved_secrets(test_settings) if test_settings else load_settings())


@app.post("/api/cloud-models")
def list_cloud_models(test_settings: Optional[AppSettings] = None):
    return rag_engine.list_cloud_models(_with_saved_secrets(test_settings) if test_settings else load_settings())


@app.post("/api/browse-folder")
def browse_local_folder():
    """데스크톱 모드에서 로컬 볼트 폴더 선택 다이얼로그 표시"""
    try:
        import webview
        if webview.windows:
            result = webview.windows[0].create_file_dialog(webview.FOLDER_DIALOG)
            if result and len(result) > 0:
                selected = str(result[0])
                return {"ok": True, "status": "ok", "path": selected}
            return {"ok": False, "status": "cancelled", "cancelled": True, "message": "폴더 선택이 취소되었습니다."}
    except Exception:
        pass

    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        folder = filedialog.askdirectory(title="Hearth 볼트 폴더 선택")
        root.destroy()
        if folder:
            selected = str(Path(folder).resolve())
            return {"ok": True, "status": "ok", "path": selected}
        return {"ok": False, "status": "cancelled", "cancelled": True, "message": "폴더 선택이 취소되었습니다."}
    except Exception as e:
        return {"ok": False, "status": "error", "cancelled": False, "message": f"폴더 선택 창을 열 수 없습니다: {e}"}


def run_server_only():
    """PC를 끄고 클라우드 서버(Oracle Cloud, NAS 등)에서 24시간 단독 실행할 때 사용하는 엔트리포인트"""
    uvicorn.run(app, host="0.0.0.0", port=8765, log_level="info")


if __name__ == "__main__":
    run_server_only()
