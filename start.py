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

import uvicorn
import webview

from server import app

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


def start_background_server(host: str, port: int) -> None:
    try:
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
    except Exception:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sys.stderr.write(f"\n[{ts}] [ERROR] Background server failed:\n{traceback.format_exc()}\n")


def wait_for_server(url: str, timeout: float = 30.0) -> bool:
    status_url = f"{url.rstrip('/')}/api/status"
    start_time = time.time()
    while time.time() - start_time < timeout:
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
    args, _ = parser.parse_known_args()

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [INFO] Starting Hearth (app log: {APP_LOG_FILE}, error log: {ERROR_LOG_FILE})")

    if args.server_only:
        print(f"[Headless Server Mode] Starting RAG API server at http://{args.host}:{args.port} ...")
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

    actual_port = find_available_port(args.host, args.port)
    if actual_port != args.port:
        print(f"[INFO] Port {args.port} is already in use. Using port {actual_port} instead.")

    server_thread = threading.Thread(
        target=start_background_server,
        args=(args.host, actual_port),
        daemon=True,
    )
    server_thread.start()
    target_url = f"http://{args.host}:{actual_port}"
    print(f"[INFO] Waiting for local RAG server at {target_url} ...")
    if not wait_for_server(target_url):
        print(f"[WARN] Server health check timed out at {target_url}, attempting to open window anyway...")
    else:
        print("[INFO] Server is ready! Opening pywebview window...")

    try:
        # pywebview 데스크톱 네이티브 창 실행 (private_mode=False 및 전용 storage_path 지정으로 종료 시 WinError 32 방지)
        webview.create_window(
            title=APP_NAME,
            url=target_url,
            width=1360,
            height=860,
            min_size=(1024, 680),
            text_select=True,
            zoomable=True,
        )
        webview.start(private_mode=False, storage_path=str(WEBVIEW_STORAGE_DIR),
                      icon=str(APP_ICON) if APP_ICON.exists() else None)
    except Exception as e:
        import webbrowser

        print(f"[WARN] pywebview native window failed ({e}). Opening in default browser...")
        webbrowser.open(target_url)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()