import argparse
import asyncio
from datetime import datetime
import logging
import socket
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

from config import APP_LOG_FILE, DATA_DIR, ERROR_LOG_FILE, LOGS_DIR

LOGS_DIR.mkdir(parents=True, exist_ok=True)


class _FileTeeStream:
    """터미널이 숨겨진 상태(pythonw 등)에서도 stdout/stderr 출력을 로그 파일에 안전하게 기록하는 스트림"""

    def __init__(self, log_path: Path, original_stream=None, mirror_path: Path | None = None):
        self.log_path = log_path
        self.original_stream = original_stream
        self.mirror_path = mirror_path
        self.encoding = "utf-8"
        self._lock = threading.Lock()

    def write(self, message: str) -> int:
        if not message:
            return 0
        with self._lock:
            try:
                with open(self.log_path, "a", encoding="utf-8", errors="replace") as f:
                    f.write(message)
            except Exception:
                pass
            if self.mirror_path:
                try:
                    with open(self.mirror_path, "a", encoding="utf-8", errors="replace") as ef:
                        ef.write(message)
                except Exception:
                    pass
            if self.original_stream is not None:
                try:
                    self.original_stream.write(message)
                    self.original_stream.flush()
                except Exception:
                    pass
        return len(message)

    def flush(self) -> None:
        if self.original_stream is not None:
            try:
                self.original_stream.flush()
            except Exception:
                pass

    def isatty(self) -> bool:
        return False


def setup_logging() -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    APP_LOG_FILE.touch(exist_ok=True)
    ERROR_LOG_FILE.touch(exist_ok=True)

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        for _stream in (sys.stdout, sys.stderr):
            if _stream is not None and hasattr(_stream, "reconfigure"):
                try:
                    _stream.reconfigure(encoding="utf-8", errors="replace")
                except Exception:
                    pass

    sys.stdout = _FileTeeStream(APP_LOG_FILE, getattr(sys, "__stdout__", None))
    sys.stderr = _FileTeeStream(APP_LOG_FILE, getattr(sys, "__stderr__", None), mirror_path=ERROR_LOG_FILE)

    log_formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    app_stream_handler = logging.StreamHandler(sys.stdout)
    app_stream_handler.setFormatter(log_formatter)

    error_file_handler = logging.FileHandler(ERROR_LOG_FILE, mode="a", encoding="utf-8")
    error_file_handler.setLevel(logging.ERROR)
    error_file_handler.setFormatter(log_formatter)

    logging.basicConfig(
        level=logging.INFO,
        handlers=[app_stream_handler, error_file_handler],
        force=True,
    )

    def _handle_exception(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            return
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        sys.stderr.write(f"\n[{ts}] [UNCAUGHT EXCEPTION]\n{tb_text}\n")

    def _handle_thread_exception(args):
        _handle_exception(args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = _handle_exception
    threading.excepthook = _handle_thread_exception


setup_logging()

import json
import os

import uvicorn
import webview

WEBVIEW_STORAGE_DIR = DATA_DIR / "webview_storage"
APP_NAME = "Hearth"
APP_ICON = Path(__file__).resolve().parent / "hearth.ico"   # ui/hearth.svg로 만든 창·작업 표시줄 아이콘


def _set_taskbar_identity() -> None:
    """작업 표시줄에 Python 아이콘 대신 Hearth 아이콘이 따로 보이게(pythonw로 실행돼도) 앱 ID를 정한다"""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Hearth.App")
        except Exception:
            pass
WEBVIEW_STORAGE_DIR.mkdir(parents=True, exist_ok=True)


def _ignore_win_connection_reset(loop: asyncio.AbstractEventLoop, context: dict) -> None:
    exc = context.get("exception")
    if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
        return
    if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054):
        return
    loop.default_exception_handler(context)


def find_available_port(host: str, preferred_port: int) -> int:
    check_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    for port in range(preferred_port, preferred_port + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sys.platform != "win32":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((check_host, port))
                return port
            except OSError:
                continue
    return preferred_port


SERVER_ERROR = {"text": ""}   # 서버가 못 뜬 이유(창에 보여 준다)


def start_background_server(host: str, port: int) -> None:
    try:
        from server import app   # 무거운 모듈 — 창이 먼저 뜬 뒤 여기서 불러온다
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.set_exception_handler(_ignore_win_connection_reset)
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="warning",
            loop="asyncio",
            use_colors=False,
        )
        server = uvicorn.Server(config)
        loop.run_until_complete(server.serve())
    except Exception as e:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        SERVER_ERROR["text"] = f"{type(e).__name__}: {e}"
        sys.stderr.write(f"\n[{ts}] [ERROR] Background server failed:\n{traceback.format_exc()}\n")


def existing_hearth(host: str, port: int) -> bool:
    """이 주소에서 이미 Hearth가 돌고 있나 — 그러면 새로 띄우지 않고 그 창을 연다(두 개가 같은 DB를 건드리면 꼬인다)"""
    check_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    try:
        with urllib.request.urlopen(f"http://{check_host}:{port}/api/status", timeout=1.5) as r:
            return r.status == 200 and "ai_label" in json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return False


def post_open_external(url: str, path: str) -> bool:
    """켜진 Hearth에 '이 파일을 열어라'(/api/open-external — 이 PC에서만 받는다)"""
    try:
        body = json.dumps({"path": str(Path(path).resolve())}).encode("utf-8")
        req = urllib.request.Request(f"{url.rstrip('/')}/api/open-external", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status == 200
    except Exception as e:
        print(f"[WARN] Could not open {path} in Hearth: {e}")
        return False


LOADING_HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;background:#1e1e1e;color:#dadada;
font-family:'Segoe UI','Malgun Gothic',sans-serif}
.b{text-align:center}.t{font-size:22px;font-weight:600;margin:14px 0 6px}.s{font-size:13px;color:#9a9a9a}
.sp{width:34px;height:34px;margin:18px auto 0;border:3px solid #333;border-top-color:#8a5cf5;border-radius:50%;animation:r 1s linear infinite}
@keyframes r{to{transform:rotate(360deg)}}</style></head><body><div class="b">
<div style="font-size:52px">🔥</div><div class="t">Hearth</div><div class="s" id="m">준비하고 있습니다… (처음 켤 때는 조금 더 걸립니다)</div>
<div class="sp"></div></div></body></html>"""


def error_html(msg: str) -> str:
    return f"""<!doctype html><html><head><meta charset="utf-8"></head>
<body style="margin:0;padding:40px;background:#1e1e1e;color:#dadada;font-family:'Segoe UI','Malgun Gothic',sans-serif">
<h2 style="color:#fb464c">Hearth를 시작하지 못했습니다</h2><p>{msg}</p>
<p style="color:#9a9a9a;font-size:13px">자세한 내용: <code>{ERROR_LOG_FILE}</code><br>
창을 닫고 run.bat으로 다시 실행해 보세요. 계속되면 이 파일 내용을 알려 주세요.</p></body></html>"""


def wait_for_server(url: str, timeout: float = 30.0) -> bool:
    status_url = f"{url.rstrip('/')}/api/status"
    start_time = time.time()
    while time.time() - start_time < timeout:
        if SERVER_ERROR["text"]:
            return False
        try:
            req = urllib.request.Request(status_url, headers={"Connection": "close"})
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                resp.read()
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def main():
    parser = argparse.ArgumentParser(description="Hearth — 내 노트에 묻는 AI")
    parser.add_argument(
        "--server-only",
        action="store_true",
        help="UI 없이 백엔드/동기화 서버만 단독 실행 (클라우드 서버 24시간 구동 및 모바일 연동용)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="바인딩 호스트 (서버 모드 시 0.0.0.0 권장)")
    parser.add_argument("--port", type=int, default=8765, help="서버 포트 번호")
    args, rest = parser.parse_known_args()
    # Windows '연결 프로그램 → Hearth'(Hearth.exe "파일")로 왔으면 그 파일을 연다
    open_file = next((a for a in rest if not a.startswith("-") and Path(a).is_file()), None)

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [INFO] Starting Hearth (app log: {APP_LOG_FILE}, error log: {ERROR_LOG_FILE})")

    if args.server_only:
        print(f"[Headless Server Mode] Starting RAG API server at http://{args.host}:{args.port} ...")
        from server import app
        if args.host not in ("127.0.0.1", "localhost", "::1"):
            # 이 PC 밖에서 오는 요청은 짝지은 기기 토큰이 있어야 한다(mobile_link) — 창이 없으니 코드를 여기 보여 준다
            import mobile_link
            pc = mobile_link.new_pair_code(1800)
            print(f"[Mobile] 휴대폰에서 http://<이 서버 주소>:{args.port}/m 을 열고 연결 코드 {pc['code']} 를 넣으세요 (30분).")
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.set_exception_handler(_ignore_win_connection_reset)
        config = uvicorn.Config(
            app,
            host=args.host,
            port=args.port,
            log_level="info",
            loop="asyncio",
            use_colors=False,
        )
        server = uvicorn.Server(config)
        loop.run_until_complete(server.serve())
        return

    _set_taskbar_identity()

    # WebView2가 없으면 pywebview가 조용히 IE 엔진으로 바뀌어 화면이 깨진다 → 먼저 확인·설치 제안
    from webview2 import require_webview2
    require_webview2(APP_NAME)

    reuse = existing_hearth(args.host, args.port)
    if reuse and open_file:
        # 이미 켜져 있으면 창을 하나 더 띄우지 않고, 켜진 Hearth가 그 파일을 열고 앞으로 나온다
        if post_open_external(f"http://127.0.0.1:{args.port}", open_file):
            print(f"[INFO] Sent {open_file} to the running Hearth.")
            return
    if sys.platform == "win32":
        import win_assoc   # 연결 프로그램 목록에 Hearth(HKCU, 관리자 권한 없이 — 켤 때마다 경로를 맞춤)
        win_assoc.register_in_background(Path(__file__).resolve().parent)
    if reuse:
        actual_port = args.port
        print(f"[INFO] Hearth is already running on port {actual_port}. Opening a window to it instead of starting another copy.")
    else:
        actual_port = find_available_port(args.host, args.port)
        if actual_port != args.port:
            print(f"[INFO] Port {args.port} is already in use. Using port {actual_port} instead.")
    target_url = f"http://{args.host}:{actual_port}"

    def boot(window):
        """창이 뜬 뒤: 서버를 켜고(이미 있으면 그대로) 준비되면 앱 화면으로 바꾼다"""
        if not reuse:
            threading.Thread(target=start_background_server, args=(args.host, actual_port), daemon=True).start()
        print(f"[INFO] Waiting for local RAG server at {target_url} ...")
        if wait_for_server(target_url, timeout=120):
            print("[INFO] Server is ready! Loading the app screen...")
            if not reuse:
                import server as _srv
                _srv.WINDOW = window
            window.load_url(target_url)
            if open_file:
                post_open_external(target_url, open_file)
        else:
            msg = SERVER_ERROR["text"] or "서버가 2분 안에 준비되지 않았습니다."
            print(f"[ERROR] Server not ready: {msg}")
            window.load_html(error_html(msg))

    try:
        # 창을 먼저 띄우고(준비 화면) 서버는 뒤에서 — 무거운 모듈을 불러오는 몇 초 동안 아무것도 안 보이던 문제
        window = webview.create_window(
            title=APP_NAME,
            html=LOADING_HTML,
            width=1360,
            height=860,
            min_size=(1024, 680),
            text_select=True,
            zoomable=True,
        )
        # 본 창을 닫으면 끝(▶ 실행해서 보기 창이 남아 있어도 — 남으면 webview.start가 안 끝나 보이지 않게 남는다)
        window.events.closed += lambda: os._exit(0)
        import win_titlebar   # 제목 줄 색을 화면 테마에 맞춤(Windows) — 화면이 테마를 바꾸면 /api/ui/titlebar
        win_titlebar.follow(window)
        webview.start(boot, window, private_mode=False, storage_path=str(WEBVIEW_STORAGE_DIR),
                      icon=str(APP_ICON) if APP_ICON.exists() else None)
    except Exception as e:
        import webbrowser

        print(f"[WARN] pywebview native window failed ({e}). Opening in default browser...")
        if not reuse:
            threading.Thread(target=start_background_server, args=(args.host, actual_port), daemon=True).start()
            wait_for_server(target_url, timeout=120)
        webbrowser.open(target_url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
    # 창을 닫으면 프로그램을 확실히 끝낸다 — 색인·모델 내려받기가 돌던 중이면 보이지 않는 채로 남아
    # 다음 실행과 같은 DB를 붙잡고 꼬이던 문제("실행이 안 되다가 한참 뒤 됨")
    print("[INFO] Window closed. Exiting.")
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        os._exit(0)


if __name__ == "__main__":
    main()