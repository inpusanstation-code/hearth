"""📱 휴대폰 연결 — 데스크톱 Hearth가 휴대폰 화면(/m, ui/mobile.html)을 직접 내보낸다.

- 휴대폰용 입구: 같은 앱(FastAPI)을 **두 번째 포트**(기본 8766, 0.0.0.0)로도 띄운다. 데스크톱 창은 예전처럼 127.0.0.1:8765.
- 그 포트로 들어온 요청과 이 PC 밖에서 온 요청은 늘 **기기 토큰**이 있어야 한다(`guard`). 토큰은 짝짓기로만 받는다:
  데스크톱 설정에서 [휴대폰 연결] → 6자리 코드(10분, 5번 틀리면 버림) + QR(주소#pair=코드) → 휴대폰이 /api/mobile/pair로 바꿔 받음.
- 휴대폰이 쓸 수 있는 API만 연다(`ALLOWED`): 묻기·대화·노트 읽기·메모 쓰기·업로드·동기화. 설정·키·삭제·폴더 열기는 막는다.
- 저장: data/mobile_link.json (켬/포트/기기 목록 — 토큰은 sha256만). settings.json에 두지 않는다
  (데스크톱 설정 화면은 설정 전체를 다시 보내므로, 따로 바꾼 값이 덮인다).
"""
import hashlib
import ipaddress
import json
import re
import secrets
import socket
import threading
import time
from pathlib import Path

from config import DATA_DIR

STORE = DATA_DIR / "mobile_link.json"
DEFAULT_PORT = 8766
PAIR_TTL = 600          # 짝짓기 코드 유효 시간(초)
PAIR_MAX_FAILS = 5      # 이만큼 틀리면 그 코드는 버린다(6자리 코드를 하나씩 대입해 보지 못하게)

_lock = threading.Lock()
_pair = {"code": "", "until": 0.0, "fails": 0}
_listener = {"server": None, "thread": None, "port": 0, "error": ""}

# 휴대폰(토큰)으로 쓸 수 있는 것: (메서드, 경로 정규식)
ALLOWED = [
    ("GET", r"/api/mobile/(me|status)"),
    ("GET|PUT|DELETE", r"/api/mobile/phone-files"),   # 📲 휴대폰 폴더 → PC '휴대폰 문서/<기기>/'
    ("POST", r"/api/mobile/phone-files/done"),
    ("POST", r"/api/mobile/unpair"),
    ("GET", r"/api/notes"),
    ("GET", r"/api/notes/(detail|original|sheet)"),
    ("GET", r"/api/note-detail"),
    ("POST", r"/api/notes"),                     # 메모 쓰기·고치기(읽기 전용 소스는 서버가 막는다)
    ("POST", r"/api/documents/upload"),          # 휴대폰 사진·파일을 볼트로
    ("POST", r"/api/chat"),
    ("POST", r"/api/chat/(stream|stop)"),
    ("GET", r"/api/chats"),
    ("POST", r"/api/chats"),
    ("GET|PATCH|DELETE", r"/api/chats/[A-Za-z0-9_-]+"),
    ("POST", r"/api/chats/[A-Za-z0-9_-]+/messages"),
    ("GET", r"/api/ai/wait"),
    ("POST", r"/api/sync"),
    ("GET", r"/api/notes/rendered"),             # 문서 모양 보기(DOCX·EPUB·FB2·HTML)
    ("GET|POST", r"/api/marks"),                 # 🔖 북마크·💬 주석 — 데스크톱과 같은 데이터
    ("DELETE", r"/api/marks/[A-Za-z0-9_-]+"),
    ("POST", r"/api/passage/stream"),            # 고른 글·문서 전체에 묻기
    ("POST", r"/api/notes/transcribe"),          # 🎧 녹음 파일로 메모(키는 PC에)
    ("POST", r"/api/notes/import-url"),          # 🔗 링크로 가져오기(PC가 받아 '받은 문서'에)
]
_ALLOWED_RE = [(set(m.split("|")), re.compile(p + r"/?")) for m, p in ALLOWED]
# 토큰 없이 열리는 것: 휴대폰 화면 자체·아이콘·짝짓기
PUBLIC_RE = re.compile(r"/m(/.*)?|/favicon\.ico|/hearth\.(svg|png)|/api/mobile/(pair|ping)")


# ---------- 저장 ----------
def _load() -> dict:
    try:
        d = json.loads(STORE.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    d.setdefault("enabled", False)
    d.setdefault("port", DEFAULT_PORT)
    d.setdefault("devices", [])
    return d


def _save(d: dict) -> None:
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STORE)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def config() -> dict:
    with _lock:
        return _load()


def set_config(enabled=None, port=None) -> dict:
    with _lock:
        d = _load()
        if enabled is not None:
            d["enabled"] = bool(enabled)
        if port is not None:
            p = int(port)
            if not 1024 <= p <= 65535:
                raise ValueError("포트는 1024~65535 사이여야 합니다.")
            d["port"] = p
        _save(d)
        return d


def devices() -> list:
    return [{k: v for k, v in dev.items() if k != "token_hash"} for dev in config()["devices"]]


def remove_device(dev_id: str) -> bool:
    with _lock:
        d = _load()
        before = len(d["devices"])
        d["devices"] = [x for x in d["devices"] if x.get("id") != dev_id]
        _save(d)
        return len(d["devices"]) != before


# ---------- 짝짓기 ----------
def new_pair_code(ttl: int = PAIR_TTL) -> dict:
    with _lock:
        _pair.update(code=f"{secrets.randbelow(10 ** 6):06d}", until=time.time() + ttl, fails=0)
        return {"code": _pair["code"], "expires_in": ttl}


def pair_state() -> dict:
    with _lock:
        left = int(_pair["until"] - time.time())
        return {"code": _pair["code"], "expires_in": left} if _pair["code"] and left > 0 else {"code": "", "expires_in": 0}


def cancel_pair() -> None:
    with _lock:
        _pair.update(code="", until=0.0, fails=0)


def pair(code: str, name: str) -> dict:
    """코드가 맞으면 새 기기 토큰(평문은 이때 한 번만)을 돌려준다. 틀리면 ValueError"""
    code = re.sub(r"\D", "", code or "")
    with _lock:
        if not _pair["code"] or time.time() > _pair["until"]:
            raise ValueError("연결 코드가 없거나 시간이 지났습니다. 데스크톱 Hearth에서 새 코드를 만드세요.")
        if not secrets.compare_digest(code, _pair["code"]):
            _pair["fails"] += 1
            if _pair["fails"] >= PAIR_MAX_FAILS:
                _pair.update(code="", until=0.0)
                raise ValueError("코드를 여러 번 틀려 이 코드는 버렸습니다. 데스크톱에서 새 코드를 만드세요.")
            raise ValueError("코드가 맞지 않습니다.")
        _pair.update(code="", until=0.0, fails=0)   # 한 번 쓰면 끝
        token = secrets.token_urlsafe(32)
        dev = {"id": secrets.token_hex(6), "name": (name or "휴대폰").strip()[:40] or "휴대폰",
               "token_hash": _hash(token), "created": time.strftime("%Y-%m-%d %H:%M"), "last_seen": ""}
        d = _load()
        d["devices"].append(dev)
        _save(d)
        return {"token": token, "device": {k: v for k, v in dev.items() if k != "token_hash"}}


_seen_written: dict = {}


def check_token(token: str):
    """맞는 기기면 그 기기(dict), 아니면 None. 마지막 접속 시각은 1분에 한 번만 파일에 쓴다"""
    if not token:
        return None
    h = _hash(token)
    with _lock:
        d = _load()
        for dev in d["devices"]:
            if secrets.compare_digest(dev.get("token_hash", ""), h):
                now = time.time()
                if now - _seen_written.get(dev["id"], 0) > 60:
                    _seen_written[dev["id"]] = now
                    dev["last_seen"] = time.strftime("%Y-%m-%d %H:%M")
                    _save(d)
                return {k: v for k, v in dev.items() if k != "token_hash"}
    return None


# ---------- 요청 검사 ----------
def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address((host or "").split("%")[0]).is_loopback
    except ValueError:
        return host in ("localhost", "testclient")


def needs_token(scope: dict) -> bool:
    """휴대폰용 포트로 왔거나 이 PC 밖에서 온 요청 — 데스크톱 창(127.0.0.1:8765)은 예전처럼 그대로"""
    server = scope.get("server") or ("", 0)
    client = scope.get("client") or ("", 0)
    if _listener["port"] and server[1] == _listener["port"]:
        return True
    return not _is_loopback(client[0])


def guard(method: str, path: str, headers, query: dict, scope: dict):
    """(None) = 통과, (상태 코드, 메시지) = 막음"""
    if not needs_token(scope):
        return None
    if path == "/":
        return (307, "/m")
    if PUBLIC_RE.fullmatch(path):
        return None
    auth = headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token and method == "GET" and path == "/api/notes/original":
        token = query.get("t", "")   # 원본 PDF는 새 창으로 여니 머리글을 못 붙인다
    if not check_token(token):
        return (401, "연결되지 않은 기기입니다. 데스크톱 Hearth의 설정 → 📱 휴대폰 연결에서 짝을 지으세요.")
    for methods, rx in _ALLOWED_RE:
        if method in methods and rx.fullmatch(path):
            return None
    return (403, "휴대폰에서는 쓸 수 없는 기능입니다(데스크톱에서 하세요).")


# ---------- 주소 ----------
def local_addresses() -> list:
    """휴대폰이 이 PC에 닿을 수 있는 IPv4 주소들 — Tailscale(100.64.0.0/10)을 먼저(밖에서도 되고 잘 안 바뀐다)"""
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    for probe in ("8.8.8.8", "100.100.100.100"):   # 패킷은 보내지 않는다(어느 카드로 나가는지만 묻기)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((probe, 80))
                ips.add(s.getsockname()[0])
        except OSError:
            pass
    out = []
    ts_net = ipaddress.ip_network("100.64.0.0/10")
    for ip in ips:
        a = ipaddress.ip_address(ip)
        if a.is_loopback or a.is_link_local:
            continue
        kind = "tailscale" if a in ts_net else ("lan" if a.is_private else "public")
        out.append({"ip": ip, "kind": kind})
    order = {"tailscale": 0, "lan": 1, "public": 2}
    out.sort(key=lambda x: (order[x["kind"]], x["ip"]))
    return out


# ---------- 휴대폰용 입구(두 번째 포트) ----------
def listener_state() -> dict:
    srv = _listener["server"]
    return {"running": bool(srv and _listener["thread"] and _listener["thread"].is_alive()),
            "port": _listener["port"], "error": _listener["error"]}


def start_listener(app, port: int) -> None:
    """같은 앱을 0.0.0.0:port로도 연다(lifespan 끔 — 색인 예약이 두 번 돌지 않게)"""
    import asyncio
    import sys
    import uvicorn
    stop_listener()
    # 바로 확인: 포트가 이미 쓰이면 오류로 알린다
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if sys.platform != "win32":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", port))
    except OSError as e:
        _listener.update(server=None, thread=None, port=0, error=f"포트 {port}를 열 수 없습니다: {e}")
        return
    cfg = uvicorn.Config(app, host="0.0.0.0", port=port, lifespan="off", log_level="warning",
                         loop="asyncio", use_colors=False)
    server = uvicorn.Server(cfg)
    server.install_signal_handlers = lambda: None   # 다른 스레드에서 돌린다

    def run():
        try:
            if sys.platform == "win32":
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(server.serve())
        except Exception as e:
            _listener["error"] = f"{type(e).__name__}: {e}"

    t = threading.Thread(target=run, name="mobile-listener", daemon=True)
    _listener.update(server=server, thread=t, port=port, error="")
    t.start()


def stop_listener() -> None:
    srv, t = _listener["server"], _listener["thread"]
    _listener.update(server=None, thread=None, port=0)
    if srv:
        srv.should_exit = True
        if t:
            t.join(timeout=5)


def apply(app) -> dict:
    """저장한 설정대로 켜거나 끈다"""
    d = config()
    st = listener_state()
    if d["enabled"] and not (st["running"] and st["port"] == d["port"]):
        start_listener(app, d["port"])
    elif not d["enabled"] and st["running"]:
        stop_listener()
    return listener_state()
